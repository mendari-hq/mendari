# SPDX-License-Identifier: Apache-2.0
"""The recovery journal's erasures, as a store writes and reads them (ADR-0042, layer 3).

**Writing one.** Around an erasure (`ErasureLane.recording`), never under the chain's lock: an
`intent` that names its targets as tags is durable at the custodian before the erasure's
transaction opens; the transaction erases only what the intent names; then `committed` says the
event it ended in, or `aborted` that it was refused and can never be made. An intent the journal
did not take refuses the erasure. One with neither end may have been made, and is read so.

**Reading them.** `status` says whether a store may lack an erasure the journal has: its own
row is of an older generation, the generation is sealed, or the last event the journal knows of
is not in the store's chain. `recover` is the one way out: seal the generation (which stops every
writer of it), erase again what is live, open the next generation at the store's last event with
every erasure carried into it, and write the store's row. Each step can be the last one before a
stop: run again, it goes on from what the custodian and the store hold.

**Enrolment** (`enrol`) is a person's: the journal's first entry, then the store's row. From then
on a store with the row and no journal it can read is refused, never read as "nothing was erased".

The journal holds tags, instants, counts and digests. Who has the tag key can try an id."""

from __future__ import annotations

import base64
import io
import json
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from functools import cached_property
from itertools import pairwise
from typing import TYPE_CHECKING, Any, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari.core import clock, ids
from mendari.core.db import Insert
from mendari.core.recovery import erasures, journal
from mendari.core.recovery.custodian import (
    Custodian,
    Ended,
    HttpCustodian,
    Moved,
    opened,
    trusted_text,
)
from mendari.core.recovery.journal import (
    EMERGENCY,
    LANES,
    ORDINARY,
    Followed,
    JournalRefused,
    Operation,
    Trusted,
    TrustEntry,
)
from mendari.core.recovery.records import (
    CLOSING_A_ROUND,
    ENROLMENT,
    INPUT_ERASED,
    INPUT_PURGED,
    NOTE_ERASED,
    ROUND_CLOSED,
    WITHHELD,
    WRITTEN_ERASED,
    Asked,
    Erasure,
    Fact,
    Kind,
    Recorded,
    Target,
    What,
    aged,
    requested,
)
from mendari.errors import (
    ErasuresUnproven,
    ErasureUnconfirmed,
    JournalUnreachable,
    MendariError,
)

if TYPE_CHECKING:
    from mendari.core.audit import AuditStore
    from mendari.core.db import Session

# How long an erasure may take from its intent to its end: past it, an intent with neither is
# one whose process stopped, and is made again wherever its targets are still kept.
ERASE_PREPARED_S = 120
TARGETS = 90  # an intent's, at most: an entry is at most 8 KiB
FULL = 3 * (journal.MAX_LANE_ENTRIES // 4)  # entries past which a lane is renewed
TRIES = 8  # a batch signed again at the lane's new end, when other writers were first
MOST_DAYS = 36_500  # settings.MAX_RETENTION_DAYS
TAIL = 100  # the last events whose links are checked before any is looked up

State = Literal["off", "ok", "erasures_pending", "erasures_unknown"]
Entry = dict[str, Any]


@dataclass(frozen=True)
class Status:
    state: State
    detail: str = ""  # a fixed code: what a person is told it lacks
    generation: int = 0


@dataclass(frozen=True)
class Recovered:
    status: Status
    erased: int = 0
    closed: tuple[str, ...] = ()
    withheld: tuple[str, ...] = ()
    generation: int = 0
    rolled: bool = False  # a generation was sealed and the next opened


def enrolment(db: Session) -> dict[str, Any] | None:
    """The store's own record that a journal keeps its erasures; None where it has none."""
    row = db.one("SELECT value FROM settings WHERE name = ?", (ENROLMENT,))
    if row is None:
        return None
    try:
        held = json.loads(row["value"])
        if type(held["generation"]) is int and isinstance(held["deployment"], str):
            return dict(held)
    except (ValueError, KeyError, TypeError):
        pass
    return {"deployment": "", "generation": 0}  # a row nobody here wrote: no journal fits it


def unrecorded(store: AuditStore) -> None:
    """Refuse to erase in an enrolled store with no journal configured: nothing would keep the
    erasure past a restore, which is what the store's row says is kept."""
    with store._db.snapshot() as db:
        if enrolment(db) is not None:
            raise JournalUnreachable(
                "this store is enrolled in a recovery journal, and MENDARI_RECOVERY_CUSTODIAN is "
                "not set here"
            )


@dataclass
class _Chain:
    """A store's chain, as a check needs it."""

    head: str  # "SEQ:HASH", "0:-" for none
    whole: bool  # its last events link

    @staticmethod
    def read(db: Session) -> _Chain:
        rows = db.all(
            "SELECT seq, prev_hash, hash FROM audit_events ORDER BY seq DESC LIMIT ?", (TAIL,)
        )
        if not rows:
            return _Chain("0:-", True)
        linked = all(later["prev_hash"] == before["hash"] for later, before in pairwise(rows))
        return _Chain(f"{rows[0]['seq']}:{rows[0]['hash']}", linked)


@dataclass
class ErasureLane:
    """A deployment's hand on its journal. `key` is the Ed25519 seed that signs it and names the
    deployment; `tag_key` makes the tags."""

    custodian: Custodian
    key: bytes = field(repr=False)
    tag_key: bytes = field(repr=False)
    # How far back any backup can restore to, in days; 0: not known, and all is carried.
    horizon_days: int = 0
    _last: tuple[Trusted, Followed] | None = field(default=None, repr=False)

    # -- who this is ---------------------------------------------------------------------------

    @cached_property
    def _signer(self) -> Ed25519PrivateKey:
        return Ed25519PrivateKey.from_private_bytes(self.key)

    @cached_property
    def _root(self) -> TrustEntry:
        return TrustEntry(1, {journal.ED25519: self._signer.public_key().public_bytes_raw()})

    @cached_property
    def deployment(self) -> str:
        public = self._root.keys[journal.ED25519]
        return journal.digest("mendari.recovery-deployment/1", public)[:32]

    @cached_property
    def stores(self) -> dict[str, str]:
        return {"engine": journal.digest("mendari.recovery-store/1", self.deployment.encode())[:32]}

    def _tag(self, label: str, *fields: str) -> str:
        return journal.tag(self.tag_key, 1, label, [part.encode() for part in fields])

    def _target(self, target: Target) -> str:
        kind, key = target
        return self._tag("mendari.recovery-subject/1", self.deployment, "engine", kind, key)

    def _facts(self, operation: str, name: str, value: str) -> str:
        return self._tag("mendari.recovery-facts/1", operation, name, value)

    @cached_property
    def _tags(self) -> str:
        return self._tag("mendari.recovery-tag-key/1", self.deployment)

    # -- the custodian -------------------------------------------------------------------------

    def _held(self, generation: int | None = None) -> Trusted | None:
        """What the custodian says it holds of this deployment."""
        said = self.custodian.trusted(self.deployment, generation)
        if said is None:
            return None
        held = journal.read_trusted(said)
        if (held.deployment, held.stores, held.root) != (self.deployment, self.stores, self._root):
            raise JournalRefused(journal.DEPLOYMENT)
        return held

    def follow(self, generation: int | None = None) -> Followed | None:
        """A generation, verified up to the custodian's marks. Where a batch lands between the
        marks' reading and the lanes', they are read again."""
        refused: JournalRefused | None = None
        for _ in range(TRIES):
            held = self._held(generation)
            if held is None:
                return None
            if self._last is not None and self._last[0] == held:
                return self._last[1]
            lanes = {
                lane: io.BytesIO(self.custodian.lane(self.deployment, held.generation, lane))
                for lane in LANES
            }
            try:
                found = journal.follow(lanes, trusted_text(held))
                if generation is None:
                    self._last = held, found  # the same marks are the same bytes
                return found
            except JournalRefused as error:
                refused = error
                if self._held(generation) == held:
                    raise
        raise refused or JournalRefused(journal.FORK)

    def _batch(self, held: Trusted, lane: str, fence: int, entries: Sequence[Entry]) -> bytes:
        mark = held.marks[lane]
        statement = {
            "format": journal.JOURNAL,
            "deployment": self.deployment,
            "stores": self.stores,
            "generation": held.generation,
            "fence": fence,
            "lane": lane,
            "first": mark.entries,
            "count": len(entries),
            "predecessor": mark.head,
            "key_epoch": 1,
            "entries": list(entries),
        }
        signature = self._signer.sign(journal.canonical(statement))
        signed = [{"algorithm": journal.ED25519, "signature": base64.b64encode(signature).decode()}]
        return journal.canonical({"statement": statement, "signatures": signed}) + b"\n"

    def _send(self, generation: int, batch: bytes) -> None:
        """One batch, sent again as it is where its answer was lost: the custodian knows it."""
        for last in (False, False, True):
            try:
                return self.custodian.append(self.deployment, generation, batch)
            except JournalUnreachable:
                if last:
                    raise

    def _put(self, generation: int, entries: Sequence[Entry]) -> None:
        """`entries` at the end of `ordinary`, in one batch, wherever that end is by then."""
        for _ in range(TRIES):
            held = self._held()
            if held is None or held.generation != generation:
                raise Moved
            try:
                return self._send(generation, self._batch(held, ORDINARY, held.fence, entries))
            except Moved:
                continue
        raise JournalUnreachable("other writers were always first")

    # -- one erasure ---------------------------------------------------------------------------

    @contextmanager
    def recording(
        self, store: AuditStore, find: Callable[[Session], Sequence[Asked]]
    ) -> Iterator[Recorded]:
        """An erasure: what `find` reads it is to take, recorded first. Its transaction is the
        block; `Recorded.chained` is given its events."""
        with store._db.snapshot() as db:
            row = enrolment(db)
            generation = self._enrolled(row)
            asked = [] if generation is None else find(db)
        if generation is None:
            yield Recorded()
            return
        targets = [one for _, named in asked for one in named]
        if not targets:
            yield Recorded(())
            return
        intents = [
            self._intent(named[at : at + TARGETS], fact)
            for fact, named in asked
            for at in range(0, len(named), TARGETS)
        ]
        try:
            self._put(generation, intents)
        except Moved:
            raise JournalUnreachable("its generation ended meanwhile") from None
        except JournalRefused as refused:
            raise JournalUnreachable(f"the journal is refused: {refused.code}") from None
        said = Recorded(targets)
        try:
            yield said
        except MendariError:
            # Every one says nothing was committed: a COMMIT whose outcome is not known is the
            # driver's own error (`core/db.py`), and leaves the intent open.
            self._end(generation, intents, journal.ABORTED, {})
            raise
        if said.after is None:
            self._end(generation, intents, journal.ABORTED, {})  # nothing was left to erase
            return
        with store._db.snapshot() as db:
            row = db.one("SELECT seq, hash FROM audit_events WHERE prev_hash = ?", (said.after,))
        ended = row is not None and self._end(
            generation, intents, journal.COMMITTED,
            {"witness": f"event:{row['hash']}", "seq": int(row["seq"])},
        )  # fmt: skip
        if not ended:
            raise ErasureUnconfirmed(intents[0]["operation"])

    def _enrolled(self, row: dict[str, Any] | None) -> int | None:
        """The generation an erasure is recorded in; None for a store that is not enrolled, whose
        deployment the custodian does not know either."""
        try:
            held = self._held()
        except JournalRefused as refused:
            raise JournalUnreachable(f"the journal is refused: {refused.code}") from None
        if row is None and held is None:
            return None
        if held is None or row != {"deployment": self.deployment, "generation": held.generation}:
            raise JournalUnreachable("the store and the journal are not of one generation")
        return held.generation

    def _intent(self, targets: Sequence[Target], fact: Fact) -> Entry:
        operation = ids.token_hex(16)
        payload = {
            "store": "engine",
            "restriction": "erase",
            "targets": sorted({self._target(one) for one in targets}),
            "at": int(clock.epoch_s()),
            "facts": self._facts(operation, *fact),
        }
        return {"type": journal.INTENT, "operation": operation, "payload": payload}

    def _end(self, generation: int, intents: Sequence[Entry], how: str, more: Entry) -> bool:
        """Say how an erasure ended; False where the journal could not be told."""
        said = [_ending(one["operation"], journal.intent_digest(one), how, more) for one in intents]
        try:
            self._put(generation, said)
        except Ended:  # whoever settled the late ones was first with one of these
            for one in said:
                with suppress(Ended):
                    try:
                        self._put(generation, [one])
                    except (Moved, JournalUnreachable, JournalRefused):
                        return False
        except (Moved, JournalUnreachable, JournalRefused):
            return False
        return True

    # -- what a store lacks --------------------------------------------------------------------

    def status(self, store: AuditStore) -> Status:
        """Whether `store` may lack an erasure the journal has."""
        return self._look(store)[0]

    def _look(self, store: AuditStore) -> tuple[Status, Followed | None]:
        with store._db.snapshot() as db:
            row, chain = enrolment(db), _Chain.read(db)
        try:
            found = self.follow()
        except JournalRefused as refused:
            return Status("erasures_unknown", refused.code), None
        except JournalUnreachable:
            return Status("erasures_unknown", "unreachable"), None
        if found is None:
            if row is None:
                return Status("off", "not_enrolled"), None
            return Status("erasures_unknown", "no_journal"), None

        def said(state: State, detail: str = "") -> tuple[Status, Followed]:
            return Status(state, detail, found.generation), found

        if found.start["tags"] != self._tags:
            return said("erasures_unknown", "tag_key")
        if row is not None and row["deployment"] != self.deployment:
            return said("erasures_unknown", "another_deployment")
        if row is not None and row["generation"] > found.generation:
            return said("erasures_unknown", "journal_older")
        if not chain.whole:
            return said("erasures_unknown", "chain")
        if row is None or row["generation"] < found.generation:
            return said("erasures_pending", "generation")
        if found.sealed:
            return said("erasures_pending", "sealed")
        if len(found.operations) < found.start["carried"]:
            return said("erasures_pending", "carried")
        if self._behind(store, found):
            return said("erasures_pending", "witness")
        return said("ok")

    def _behind(self, store: AuditStore, found: Followed) -> bool:
        """Whether the last event the journal knows of is missing from the store's chain. A
        restored chain is the beginning of the one it was taken from: if it has that event, it
        has every one before it."""
        seq, _, digest = str(found.start["anchor"]).partition(":")
        last = (int(seq), digest)
        for one in found.operations:
            if one.seq:
                last = max(last, (one.seq, one.witness.removeprefix("event:")))
        if not last[0]:
            return False
        with store._db.snapshot() as db:
            row = db.one("SELECT hash FROM audit_events WHERE seq = ?", (last[0],))
        return row is None or row["hash"] != last[1]

    def _wanted(self, store: AuditStore, operations: Iterable[Operation]) -> list[Erasure]:
        """What these operations erase that the store still keeps."""
        named: dict[str, Operation] = {}
        for one in operations:
            if one.payload["restriction"] == "erase" and one.state != journal.ABORTED:
                named.update(dict.fromkeys(one.payload["targets"], one))
        if not named:
            return []
        facts = _Facts(self._facts)
        found = []
        with store._db.snapshot(long=True) as db:
            for kind, key, subject in _kept(db):
                operation = named.get(self._target((kind, key)))
                if operation is not None:
                    found.append(_erasure(kind, key, subject, *facts.of(operation)))
        return found

    def settle(
        self, store: AuditStore, found: Followed | None = None, *, stopped: bool = False
    ) -> int:
        """End the intents whose process stopped: what they name that is still kept is erased,
        as it was asked, and each is confirmed. How many it ended. Only in a store `status` finds
        `ok`; several at once end each one once, and one still under way finds its targets gone.
        `stopped`: every writer is, so an intent is not left its time."""
        found = self.follow() if found is None else found
        bound = float("inf") if stopped else clock.epoch_s() - ERASE_PREPARED_S
        late = [
            one
            for one in (() if found is None else found.operations)
            if one.state == "open" and one.payload["at"] < bound
        ]
        if found is None or not late:
            return 0
        erasures.apply(store, self._wanted(store, late), recorded=True)
        with store._db.snapshot() as db:
            seq, _, digest = _Chain.read(db).head.partition(":")
        # Any event at or after the erasure's last is one a restore that undoes it lacks.
        more = {"witness": f"event:{digest}", "seq": int(seq)}
        for one in late:
            said = _ending(one.operation, one.intent, journal.COMMITTED, more)
            with suppress(Ended):
                self._put(found.generation, [said])
        return len(late)

    def renew(self, store: AuditStore, found: Followed | None = None) -> bool:
        """A lane three quarters full ended and the next begun with what is still carried, as a
        restore does, but with nothing to erase again. Only in a store `status` finds `ok`: an
        erasure asked for meanwhile is refused, and asked again."""
        found = self.follow() if found is None else found
        if found is None or found.marks[ORDINARY].entries < FULL:
            return False
        with suppress(Moved):
            self._roll(store, found)
            self._mark(store, found.generation + 1)
            return True
        return False

    # -- after a restore ------------------------------------------------------------------------

    def recover(self, store: AuditStore) -> Recovered:
        """Erase again what the journal says was erased and `store` keeps, and take the journal to
        the generation that begins there. With every writer of the store stopped."""
        done = Recovered(Status("ok"))
        for _ in range(TRIES):
            status, found = self._look(store)
            if status.state == "erasures_unknown":
                raise ErasuresUnproven("unknown", UNKNOWN.get(status.detail, status.detail))
            if status.state in ("off", "ok") or found is None:
                if found is not None:
                    self.settle(store, found, stopped=True)
                return Recovered(
                    status, done.erased, done.closed, done.withheld, status.generation, done.rolled
                )
            try:
                if len(found.operations) < found.start["carried"]:
                    self._carry(found)
                elif found.sealed or self._behind(store, found):
                    made = self._roll(store, found)
                    done = Recovered(
                        status,
                        done.erased + made.erased,
                        tuple(sorted({*done.closed, *made.closed})),
                        tuple(sorted({*done.withheld, *made.withheld})),
                        rolled=True,
                    )
                else:  # the generation began here: only the store's row is missing or old
                    self._mark(store, found.generation)
            except Moved:
                continue  # another controller was first: what it did is read again
        raise JournalUnreachable("another recovery is under way")

    def _roll(self, store: AuditStore, found: Followed) -> erasures.Applied:
        days = self.horizon_days
        horizon = int(clock.epoch_s()) - days * 86_400 if days else 0
        self._seal(found)
        sealed = self.follow(found.generation)  # what landed before the seal is in it
        if sealed is None:
            raise Moved
        made = erasures.apply(store, self._wanted(store, sealed.operations), recorded=True)
        with store._db.snapshot() as db:
            anchor = _Chain.read(db).head
        carried = self._carried(sealed, horizon)
        start = self._start(anchor, len(carried), horizon, self._ended(found.generation))
        held = self._held(found.generation)
        if held is None:
            raise Moved
        following = opened(held, found.generation + 1)
        self._send(
            following.generation,
            self._batch(following, ORDINARY, held.fence, [start, *self._first(carried, anchor)]),
        )
        return made

    def _seal(self, found: Followed) -> None:
        """Both lanes' ends. The emergency lane's first, under a fence above every writer's: from
        then on the custodian takes no batch of theirs."""
        recovery = next(iter(found.sealed.values()), None) or ids.token_hex(16)
        for lane in (EMERGENCY, ORDINARY):
            if lane in found.sealed:
                continue
            held = self._held(found.generation)
            if held is None:
                raise Moved
            fence = held.fence + (EMERGENCY not in found.sealed and lane == EMERGENCY)
            entry = {
                "type": journal.SEAL,
                "operation": ids.token_hex(16),
                "payload": {"recovery": recovery},
            }
            self._send(found.generation, self._batch(held, lane, fence, [entry]))

    def _ended(self, generation: int) -> str:
        """A sealed generation's digest, which the next one's start names."""
        held = self._held(generation)
        if held is None:
            raise Moved
        return journal.digest("mendari.recovery-generation/1", trusted_text(held))

    def _start(self, anchor: str, carried: int, horizon: int, previous: str) -> Entry:
        payload = {
            "anchor": anchor,
            "carried": carried,
            "horizon": horizon,
            "previous": previous,
            "tags": self._tags,
        }
        return {"type": journal.START, "operation": ids.token_hex(16), "payload": payload}

    @staticmethod
    def _carried(sealed: Followed, horizon: int) -> list[Operation]:
        """What the next generation holds of this one: every erasure but the ones refused, and
        those so old that no backup is from before them."""
        return [
            one
            for one in sealed.operations
            if one.state != journal.ABORTED
            and not (
                one.state == journal.COMMITTED and one.payload["at"] + ERASE_PREPARED_S < horizon
            )
        ]

    def _pairs(self, carried: Sequence[Operation], anchor: str) -> Iterator[list[Entry]]:
        """Each carried erasure again as it was, and that this history has made it: by its start,
        not by an event of its own."""
        for one in carried:
            intent = {
                "type": journal.INTENT, "operation": one.operation, "payload": one.payload
            }  # fmt: skip
            state = journal.canonical({"anchor": anchor, "intent": one.intent})
            witness = "state:" + journal.digest("mendari.recovery-state/1", state)
            said = _ending(one.operation, one.intent, journal.COMMITTED, {"witness": witness})
            yield [intent, said]

    def _first(self, carried: Sequence[Operation], anchor: str) -> list[Entry]:
        """As many as one batch has room for beside the start."""
        return next(_batches(self._pairs(carried, anchor)), [])

    def _carry(self, found: Followed) -> None:
        """The rest of what this generation's start said it carries, read from the one before."""
        before = self.follow(found.generation - 1) if found.generation > 1 else None
        carried = [] if before is None else self._carried(before, found.start["horizon"])
        if len(carried) != found.start["carried"]:
            raise ErasuresUnproven("unknown", UNKNOWN["carried"])
        left = carried[len(found.operations) :]
        for part in _batches(self._pairs(left, found.start["anchor"])):
            held = self._held()
            if held is None or held.generation != found.generation:
                raise Moved
            if held.marks[ORDINARY] != found.marks[ORDINARY]:
                raise Moved
            self._send(found.generation, self._batch(held, ORDINARY, held.fence, part))
            again = self.follow()
            if again is None:
                raise Moved
            found = again

    def _mark(self, store: AuditStore, generation: int) -> None:
        """The store's own record of the journal's generation."""
        said = json.dumps({"deployment": self.deployment, "generation": generation}, sort_keys=True)
        upsert = "ON CONFLICT (name) DO UPDATE SET value = excluded.value"
        with store._db.unchained([]) as db:
            rows = ((ENROLMENT, said),)
            db.commit_with([Insert("settings", ("name", "value"), rows, upsert)], "")

    # -- a person's acts -------------------------------------------------------------------------

    def enrol(self, store: AuditStore, *, acknowledged: tuple[str, str] | None = None) -> Status:
        """Begin this store's journal, with every writer of the store stopped: the custodian
        first, then the journal's start at the store's last event, then the store's row. Cut
        anywhere, the same call goes on. `acknowledged` (what could not be established, by whom)
        is a person's answer to a journal lost for good, and the one way a store with a row is
        enrolled again."""
        with store._db.snapshot() as db:
            row, chain = enrolment(db), _Chain.read(db)
        if not chain.whole:
            raise ErasuresUnproven("unknown", UNKNOWN["chain"])
        ours = row is not None and row["deployment"] == self.deployment
        if ours and self._held() is not None:
            if acknowledged is not None:
                raise MendariError(
                    "this store's journal is there: it is recovered, not acknowledged away. For a "
                    "journal that is lost or refused, set a new key or a new custodian first"
                )
            return self.status(store)
        if row is not None and acknowledged is None:
            raise MendariError(
                "this store is enrolled in another journal: only an acknowledgement ends that one "
                "(mendari recovery erasures --acknowledge)"
            )
        blank = Trusted(self.deployment, self.stores, 1, 1, self._root, {})
        try:
            self.custodian.enrol(trusted_text(opened(blank, 1)))
        except Moved:
            raise JournalUnreachable("another key has this deployment's id") from None
        held = self._held()
        if held is None:
            raise JournalUnreachable("the custodian did not keep the enrolment")
        if held.generation == 1 and held.marks[ORDINARY].entries == 0:
            entries = [self._start(chain.head, 0, 0, "0" * 64)]
            if acknowledged is not None:
                state, by = acknowledged
                listed = journal.digest("mendari.recovery-listed/1", state.encode())
                entries.append(
                    {
                        "type": journal.ACKNOWLEDGED,
                        "operation": ids.token_hex(16),
                        "payload": {
                            "state": "erasures_unknown",
                            "listed": listed,
                            "by": self._tag("mendari.recovery-person/1", self.deployment, by),
                        },
                    }
                )
            self._send(1, self._batch(held, ORDINARY, held.fence, entries))
        found = self.follow()
        if found is None or self._behind(store, found):
            raise ErasuresUnproven(
                "unknown", "this journal began on another history: recover the store instead"
            )
        self._mark(store, found.generation)
        return self.status(store)


def _ending(operation: str, intent: str, how: str, more: Entry) -> Entry:
    return {"type": how, "operation": operation, "payload": {"intent": intent, **more}}


def _batches(pairs: Iterable[list[Entry]]) -> Iterator[list[Entry]]:
    """Pairs kept together, as many as fit a batch with room for its envelope and a start."""
    part: list[Entry] = []
    size = 0
    for pair in pairs:
        own = len(journal.canonical(pair))
        if part and (
            len(part) + len(pair) > journal.MAX_BATCH_ENTRIES - 1
            or size + own > journal.MAX_BATCH_BYTES - 8 * 1024
        ):
            yield part
            part, size = [], 0
        part += pair
        size += own
    if part:
        yield part


class _Facts:
    """An erasure's reason or retention days, read back by trying what they can be."""

    def __init__(self, facts: Callable[[str, str, str], str]):
        self._make = facts
        self._days: list[int] = []  # those found, tried first

    def of(self, one: Operation) -> Fact:
        said = one.payload["facts"]
        for fact in (requested("request"), requested("error"), CLOSING_A_ROUND):
            if self._make(one.operation, *fact) == said:
                return fact
        for days in (*self._days, *range(MOST_DAYS + 1)):
            if self._make(one.operation, *aged(days)) == said:
                if days not in self._days:
                    self._days.append(days)
                return aged(days)
        raise ErasuresUnproven("unknown", "an erasure's reason in the journal is not readable")


def _kept(db: Session) -> Iterator[tuple[Kind, str, str]]:
    """Every item an erasure can name that the store keeps, with the subject its event is on."""
    for page in erasures.live_rows(
        db, "SELECT decision_id AS id FROM decision_inputs WHERE", "decision_id"
    ):
        yield from (("input", str(row["id"]), str(row["id"])) for row in page)
    for page in erasures.live_rows(
        db, "SELECT id, decision_id FROM notes WHERE sealed IS NOT NULL AND"
    ):
        yield from (("note", str(row["id"]), str(row["decision_id"])) for row in page)
    for page in erasures.live_rows(
        db, "SELECT id, round_id FROM written_items WHERE body IS NOT NULL AND"
    ):
        yield from (("written_item", str(row["id"]), f"written:{row['round_id']}") for row in page)
    names = db.all("SELECT name FROM settings WHERE name LIKE ?", (WITHHELD + "%",))
    marked = {str(row["name"]).removeprefix(WITHHELD) for row in names}
    for page in erasures.live_rows(
        db, "SELECT id, state FROM written_rounds WHERE state <> 'closed' AND"
    ):
        for row in page:
            if row["state"] != "closing" or str(row["id"]) not in marked:
                yield "round", str(row["id"]), f"written:{row['id']}"


def _erasure(kind: Kind, key: str, subject: str, name: str, said: str) -> Erasure:
    """One item to erase again, as `core/recovery/erasures.py` `apply` takes it: a round to close
    again is named by its subject."""
    how = {
        ("input", "reason"): INPUT_ERASED,
        ("note", "reason"): NOTE_ERASED,
        ("input", "retention_days"): INPUT_PURGED,
        ("note", "retention_days"): NOTE_ERASED,
        ("written_item", "retention_days"): WRITTEN_ERASED,
        ("round", "round_closed"): ROUND_CLOSED,
    }.get((kind, name))
    if how is None:
        raise ErasuresUnproven("unknown", "an erasure in the journal is of no kind there is")
    what: What = "written_item" if kind == "round" else kind
    return Erasure(
        what,
        key,
        subject,
        how,
        said if name == "reason" else None,
        int(said) if name == "retention_days" else None,
    )


UNKNOWN = {
    "unreachable": "the journal's custodian does not answer",
    "no_journal": "the store is enrolled and its custodian holds no journal of it",
    "no_settings": "the store is enrolled and no journal is configured here",
    "tag_key": "MENDARI_RECOVERY_TAG_KEY is not the journal's",
    "another_deployment": "MENDARI_RECOVERY_KEY is not the one the store was enrolled with",
    "journal_older": "the journal is older than the store: it was put back",
    "chain": "the store's last events do not link: it is no copy of a whole database",
    "carried": "the generation before does not hold what this one says it carries",
}


def configured() -> ErasureLane | None:
    """The journal this process's settings name; None where none is set."""
    from mendari.settings import recovery_settings

    held = recovery_settings()
    if held is None:
        return None
    custodian = HttpCustodian(held.custodian, held.token, authority=held.authority)
    return ErasureLane(custodian, held.key, held.tag_key, held.horizon_days)


def status_of(store: AuditStore, lane: ErasureLane | None) -> Status:
    """The store's status, with its journal or without one configured."""
    if lane is not None:
        return lane.status(store)
    with store._db.snapshot() as db:
        row = enrolment(db)
    return Status("off") if row is None else Status("erasures_unknown", "no_settings")


__all__ = [
    "ERASE_PREPARED_S",
    "UNKNOWN",
    "ErasureLane",
    "Recovered",
    "Status",
    "enrolment",
    "status_of",
    "unrecorded",
]
