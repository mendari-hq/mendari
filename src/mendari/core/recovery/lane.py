# SPDX-License-Identifier: Apache-2.0
"""The recovery journal's erasures, as a store writes and reads them (ADR-0042, layer 3).

**Writing one.** Around an erasure (`ErasureLane.recording`), never under the chain's lock: an
`intent` that names its targets as tags is durable at the custodian before the erasure's
transaction opens; the transaction erases only what the intent names; then `committed` says the
event it ended in, or `aborted` that it was refused and can never be made. An intent the journal
did not take refuses the erasure. One with neither end may have been made, and is read so, unless
the store's own row says that it was refused. "May have been" is a matter of time
(`ERASE_PREPARED_S`), which each engine reads on its own clock: they are to agree within it. Where
they do not, one makes another's erasure while it is under way; none is lost.

**Reading them.** `status` says whether a store may lack an erasure the journal has: its own
row is of an older generation, the generation is sealed, or an event the journal names is not in
the store's chain. `recover` is the one way out of a store that lacks one: seal the
generation (which stops every writer of it), erase again what is live, open the next generation at
the store's last event with every erasure carried into it, and, once all are, write the store's
row. A row of an older generation is never written over while anything the journal says was erased
is live, whatever events the store holds. Each step can be the last one before a stop: run again,
it goes on from what the custodian and the store hold.

**Beginning the next one while servers serve.** The same steps, where the store lacks nothing: a
lane nearly full (`renew`), or an intent left with no end (`settle`), whose erasure is then made.
No later word could end that intent in its own generation: a database put back meanwhile has
events of its own, and one that had nothing to erase cannot speak for a backup that has.
Erasures wait for the store's row. `finish` goes on with a change that was cut. Only a renewal
leaves out what is older than any backup, as the settings give it. The generations before are kept,
and an older database is judged and recovered by all since the one its row names (`_since`).

**Enrolment** (`enrol`) is a person's: the journal's first entry, then the store's row. From then
on a store with the row and no journal it can read is refused, never read as "nothing was erased".
So is one without the row where a journal is configured and its custodian has none: it may be a
copy from before the enrolment.

The journal holds tags, instants, counts and digests. Who has the tag key can try an id."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from itertools import pairwise
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari.core import clock, ids
from mendari.core.db import Delete, Insert, Read, chain_head
from mendari.core.recovery import custodian as custodians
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
    ERASURE_KINDS,
    INPUT_ERASED,
    INPUT_PURGED,
    NO_SETTINGS,
    NOTE_ERASED,
    REFUSED,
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

# How long an erasure may take from its intent to its end: past it, its own process can no longer
# make it (`Recorded.chained`), and an intent with neither is one whose process stopped, and is made
# wherever its targets are still kept.
ERASE_PREPARED_S = 120
TARGETS = 90  # an intent's, at most: an entry is at most 8 KiB
FULL = 3 * (journal.MAX_LANE_ENTRIES // 4)  # entries past which a lane is renewed
MAX_LANE_BYTES = 1 << 28  # read of one, at most
ROOM = 1024  # entries a lane keeps for the ends of what is under way, and for its seal
TRIES = 8  # a batch signed again at the lane's new end, when other writers were first
WAIT_S = 5.0  # between two of them, at most: an erasure has `ERASE_PREPARED_S` in all
EVENTS = 500  # looked up in the store's chain at a time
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
        if type(held["generation"]) is type(held["since"]) is int and all(
            isinstance(held[name], str) for name in ("deployment", "journal")
        ):
            return dict(held)
    except (ValueError, KeyError, TypeError):
        pass
    # A row nobody here wrote: no journal fits it.
    return {"deployment": "", "journal": "", "generation": 0, "since": 0}


def _own(row: Mapping[str, Any] | None, found: Followed) -> int:
    """The generation of this journal a store's row names, 0 for none: a copy from before its
    enrolment, or a backup from before the journal it was in was lost and this one begun. The keys
    can be the same two, and the generations' numbers say nothing across two journals."""
    if row is None or row["journal"] != found.start["journal"]:
        return 0
    return int(row["generation"])


def unrecorded(store: AuditStore) -> None:
    """Refuse to erase in an enrolled store with no journal configured, before anything is begun:
    nothing would keep the erasure past a restore, which is what the store's row says is kept. The
    erasure itself refuses it too (`Recorded.opened`)."""
    with store._db.snapshot() as db:
        if enrolment(db) is not None:
            raise JournalUnreachable(NO_SETTINGS)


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


@dataclass(frozen=True)
class _Judged:
    """The place a store's chain was at when it was judged, to tell later that it went on from
    there and was not put back: by its own events, each chained no earlier than `then`."""

    head: str
    then: datetime  # no event its snapshot lacks was chained before, on the chain's clock

    AFTER: ClassVar[str] = (
        "SELECT seq, hash, created_at FROM audit_events WHERE seq >= ? ORDER BY seq LIMIT 2"
    )

    @staticmethod
    @contextmanager
    def reading(store: AuditStore, *, long: bool = False) -> Iterator[tuple[Session, _Judged]]:
        """A snapshot to judge a store in, and its place. The time is read before it and under the
        chain's lock: whoever held the lock has committed, so every event stamped earlier is in the
        snapshot. Read in the snapshot, it would be later than an event another session had
        stamped and not committed, and a store that is written to would pass for one put back."""
        with store._db.session(exclusive=True, reads=()) as db:
            then = datetime.fromisoformat(chain_head(db, "audit_events")[1])
        with store._db.snapshot(long=long) as db:
            yield db, _Judged(_Chain.read(db).head, then)

    @property
    def seq(self) -> int:
        return int(self.head.partition(":")[0])

    def still(self, rows: Sequence[Mapping[str, Any]]) -> bool:
        """`rows`: `AFTER`'s, from `seq`."""
        events = [f"{row['seq']}:{row['hash']}" for row in rows]
        if self.seq and events[:1] != [self.head]:
            return False
        later = rows[1:] if self.seq else rows
        return not any(clock.before(row["created_at"], self.then) for row in later)


@dataclass(frozen=True)
class _Read:
    """A generation as last read: what the custodian said of it, what it holds, and what goes on
    reading it from there, over the same bytes."""

    held: Trusted
    found: Followed
    reading: journal.Following
    seen: dict[str, tuple[int, bytes]]  # each lane's bytes verified: how many, and their SHA-256


@dataclass(frozen=True)
class _Kept:
    """What a store keeps of what some operations erase, in one snapshot of it."""

    items: list[tuple[Operation, Erasure]]
    refused: frozenset[str]  # the operations it says were refused: none of their items is there
    judged: _Judged
    row: dict[str, Any] | None


@dataclass
class ErasureLane:
    """A deployment's hand on its journal. `key` is the Ed25519 seed that signs it and names the
    deployment; `tag_key` makes the tags."""

    custodian: Custodian
    key: bytes = field(repr=False)
    tag_key: bytes = field(repr=False)
    # How far back any backup can restore to, in days; 0: not known, and all is carried.
    horizon_days: int = 0
    _last: _Read | None = field(default=None, repr=False)
    # The journal's events found in a store's chain, and that chain's last event then: a chain
    # that has it still has them all.
    _there: tuple[frozenset[tuple[int, str]], str] = field(default=(frozenset(), "0:-"), repr=False)
    # The last event this process knows the journal to name: its generation, place and hash. A
    # store that lacks it was put back, which can be told with the custodian away.
    witness: tuple[int, int, str] | None = field(default=None, repr=False)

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

    def _bytes(self, generation: int, lane: str) -> bytes:
        """A lane as the custodian has it, a part at a time: it is only ever added to."""
        data = bytearray()
        while len(data) <= MAX_LANE_BYTES:
            part = self.custodian.lane(self.deployment, generation, lane, len(data))
            data += part
            if len(part) < custodians.PART_BYTES:
                return bytes(data)
        raise JournalUnreachable("the custodian's lane is too long")

    def follow(self, generation: int | None = None) -> Followed | None:
        """A generation, verified up to the custodian's marks; None where there is no journal, or
        one whose first entry was never kept. What was verified is not verified again while its
        bytes are the same. What other writers add after the marks are read is left for the next
        reading; what goes past marks that did not move is refused."""
        held = self._held(generation)
        if held is None or not _begun(held):
            return None
        last, self._last = self._last, None  # whoever else asks meanwhile reads it whole
        if last is not None and last.held == held:
            self._last = last
            return last.found
        data = {lane: self._bytes(held.generation, lane) for lane in LANES}
        if last is None or not _goes_on(last, held, data):
            reading, begins = journal.Following(held), dict.fromkeys(LANES, 0)
        else:
            reading, begins = last.reading, {lane: size for lane, (size, _) in last.seen.items()}
        rest = {lane: io.BytesIO(data[lane][begins[lane] :]) for lane in LANES}
        found = reading.upto(rest, held)
        ends = {lane: begins[lane] + rest[lane].tell() for lane in LANES}
        for lane in LANES:
            if ends[lane] < len(data[lane]) and self._held(held.generation) == held:
                raise JournalRefused(journal.FORK, lane, held.marks[lane].entries)
        seen = {
            lane: (ends[lane], hashlib.sha256(data[lane][: ends[lane]]).digest()) for lane in LANES
        }
        self._last = _Read(held, found, reading, seen)
        return found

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
        """`entries` at the end of `ordinary`, in one batch, wherever that end is by then: `Moved`
        where the generation ended, or is being ended."""
        for n in range(TRIES):
            began = clock.monotonic()
            held = self._held()
            if held is None or held.generation != generation:
                raise Moved
            try:
                return self._send(generation, self._batch(held, ORDINARY, held.fence, entries))
            except Moved:  # not together again, however long one try takes and however many try
                tried = clock.monotonic() - began
                clock.sleep(ids.jitter(min(tried * 2 ** (n + 1), WAIT_S)))
        raise Moved  # others were always first, or the lane is sealed

    # -- one erasure ---------------------------------------------------------------------------

    @contextmanager
    def recording(
        self, store: AuditStore, find: Callable[[Session], Sequence[Asked]]
    ) -> Iterator[Recorded]:
        """An erasure: what `find` reads it is to take, recorded first. Its transaction is the
        block; `Recorded.chained` is given its events."""
        with store._db.snapshot() as db:
            generation = self._enrolled(enrolment(db))
            asked = find(db)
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
        except (Moved, JournalRefused, JournalUnreachable) as error:
            self._keep_refused(store, intents)  # it may hold them, and only its answer be lost
            if isinstance(error, JournalUnreachable):
                raise
            why = "its generation is being ended, or other writers were always first"
            if isinstance(error, JournalRefused):
                why = f"the journal is refused: {error.code}"
            raise JournalUnreachable(why) from None
        said = Recorded(targets, until=intents[0]["payload"]["at"] + ERASE_PREPARED_S)
        try:
            yield said
        except MendariError:
            # Every one says nothing was committed: a COMMIT whose outcome is not known is the
            # driver's own error (`core/db.py`), and leaves the intent open.
            if not self._end(generation, intents, journal.ABORTED, {}):
                self._keep_refused(store, intents)
            raise
        if said.after is None:  # nothing was left to erase
            if not self._end(generation, intents, journal.ABORTED, {}):
                self._keep_refused(store, intents)
            return
        with store._db.snapshot() as db:
            row = db.one("SELECT seq, hash FROM audit_events WHERE prev_hash = ?", (said.after,))
            has = self._has_witness(db)
        if row is not None and has:
            self._witnessed(generation, int(row["seq"]), str(row["hash"]))
        ended = row is not None and self._end(
            generation, intents, journal.COMMITTED,
            {"witness": f"event:{row['hash']}", "seq": int(row["seq"])},
        )  # fmt: skip
        if not ended:
            raise ErasureUnconfirmed(intents[0]["operation"])

    def takes(self, store: AuditStore) -> None:
        """Refuse as an erasure asked for now would be, with nothing recorded."""
        with store._db.snapshot() as db:
            row = enrolment(db)
        self._enrolled(row)

    def _enrolled(self, row: dict[str, Any] | None) -> int:
        """The generation an erasure is recorded in, which the store and the custodian agree on."""
        try:
            held = self._held()
        except JournalRefused as refused:
            raise JournalUnreachable(f"the journal is refused: {refused.code}") from None
        if row is None and held is None:
            raise JournalUnreachable(UNKNOWN["not_enrolled"])
        if held is None:
            raise JournalUnreachable(UNKNOWN["no_journal"])
        if row is None or (row["deployment"], row["generation"]) != (
            self.deployment,
            held.generation,
        ):
            raise JournalUnreachable("the store and the journal are not of one generation")
        if _full(held):
            raise JournalUnreachable(UNKNOWN["full"])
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
        except Ended:  # another process told one of these first
            for one in said:
                with suppress(Ended):
                    try:
                        self._put(generation, [one])
                    except (Moved, JournalUnreachable, JournalRefused):
                        return False
        except (Moved, JournalUnreachable, JournalRefused):
            return False
        return True

    def _keep_refused(self, store: AuditStore, intents: Sequence[Entry]) -> None:
        """An erasure was refused and the journal was not told, or not heard: the store keeps
        that, so that nothing makes it later. Where this fails too, or the process stops before
        it, the intent is read as any other that may have been made."""
        at = str(int(clock.epoch_s()))
        rows = tuple((REFUSED + one["operation"], at) for one in intents)
        # Whatever fails here, the caller is told of the refusal and not of this.
        with suppress(Exception), store._db.unchained([]) as db:
            db.commit_with([Insert("settings", ("name", "value"), rows)], "")

    def _tell_refused(self, store: AuditStore, found: Followed) -> set[str]:
        """Tell the journal of the refusals it missed; the operations it ended. A generation that
        is sealed, or not whole yet, is told by the change under way (`_pairs`). The store's rows
        go once the journal has the end, or can have no intent of theirs any more."""
        if found.sealed or self._short(found):
            return set()
        with store._db.snapshot() as db:
            rows = _refusals(db)
        if not rows:
            return set()
        known = {one.operation: one for one in found.operations}
        if not rows.keys() <= known.keys():
            # `found` can be from before one was asked for: only what is read now says the journal
            # never had it.
            now = self.follow(found.generation)
            if now is None or now.sealed:
                return set()
            known = {one.operation: one for one in now.operations}
        waiting = {name for name in rows if name in known and known[name].state == "open"}
        for operation in sorted(waiting):
            said = _ending(operation, known[operation].intent, journal.ABORTED, {})
            with suppress(Ended):
                self._put(found.generation, [said])
        bound = clock.epoch_s() - ERASE_PREPARED_S
        gone = [REFUSED + name for name, at in rows.items() if name in known or at < bound]
        if gone:
            # Another process may be doing the same: one at a time, and what is left of them.
            there = Read("SELECT name FROM settings WHERE name LIKE ?", (REFUSED + "%",))
            with store._db.unchained([there], alone="recovery.refused") as db:
                left = {str(row["name"]) for row in db.found[0]}
                keys = tuple((name,) for name in gone if name in left)
                if keys:
                    db.commit_with([Delete("settings", ("name",), keys)], "")
        return waiting

    # -- what a store lacks --------------------------------------------------------------------

    def status(self, store: AuditStore) -> Status:
        """Whether `store` may lack an erasure the journal has."""
        return self._look(store)[0]

    def _look(self, store: AuditStore) -> tuple[Status, Followed | None]:
        with store._db.snapshot() as db:
            row, chain, has = enrolment(db), _Chain.read(db), self._has_witness(db)
        try:
            found = self.follow()
        except JournalRefused as refused:
            return Status("erasures_unknown", refused.code), None
        except JournalUnreachable as error:
            return Status("erasures_unknown", error.why), None
        if found is None:
            if row is None:
                return Status("erasures_unknown", "not_enrolled"), None
            return Status("erasures_unknown", "no_journal"), None

        def said(state: State, detail: str = "") -> tuple[Status, Followed]:
            return Status(state, detail, found.generation), found

        if has:
            self._witnessed(found.generation, *_last_event(found))
        if found.start["tags"] != self._tags:
            return said("erasures_unknown", "tag_key")
        if row is not None and row["deployment"] != self.deployment:
            return said("erasures_unknown", "another_deployment")
        own = _own(row, found)
        if own > found.generation:
            return said("erasures_unknown", "journal_older")
        if not chain.whole:
            return said("erasures_unknown", "chain")
        if own < found.generation:
            return said("erasures_pending", "generation")
        if found.sealed:
            return said("erasures_pending", "sealed")
        if self._short(found):
            return said("erasures_pending", "carried")
        if self._behind(store, found):
            return said("erasures_pending", "witness")
        return said("ok", "full" if _full(found) else "")

    def begun_after(self, store: AuditStore, end: str | None = None) -> bool | None:
        """Whether this journal was begun after the backup `store` was restored from was made: it
        then has nothing of what was erased between the two, and says `ok` of what it has. `end`,
        where it is known, is the backup's last event. Without it this is told only before the store
        is recovered: its row then says from which event on the journal is its own. The events the
        generations began at do not say it: one begun in a copy that had nothing to erase began at
        an event that backups from before the journal have too. None: a generation since cannot be
        read."""
        with store._db.snapshot() as db:
            row = enrolment(db)
        try:
            found = self.follow()
            if row is None or found is None or not _own(row, found):
                return True
            since = self._since(store, end)
        except (JournalRefused, JournalUnreachable):
            return None
        if None in since:
            return None
        return end is not None and erasures.placed(end)[0] < int(row["since"])

    def _since(self, store: AuditStore, end: str | None = None) -> list[Followed | None]:
        """The generations from this one back to the one `store`'s row is of and to the one its
        backup was made under, the newest first, None for one that cannot be read. A store lacked
        nothing when its row was written, so what a backup of it lacks is in these, what the
        renewals since left out too."""
        with store._db.snapshot() as db:
            row = enrolment(db)
        own = 0
        last = None if end is None else erasures.placed(end)[0]
        since: list[Followed | None] = []
        reached, held = False, self._held()
        for generation in range(0 if held is None else held.generation, 0, -1):
            try:
                found = self.follow(generation)
            except JournalRefused:
                found = None
            since.append(found)
            if found is not None:
                own = _own(row, found)  # as each says: they are of one journal
            began = None if found is None else str(found.start["anchor"])
            if began is not None and (last is None or erasures.placed(began)[0] <= last):
                with store._db.snapshot() as db:
                    reached = reached or _has(db, began)
            if reached and generation <= own:
                break
        return since

    @staticmethod
    def _named(since: Sequence[Followed | None]) -> list[Operation]:
        """What these generations hold. The newest to hold an operation says how it ended."""
        held = [one for found in reversed(since) if found is not None for one in found.operations]
        return list({one.operation: one for one in held}.values())

    def _has_witness(self, db: Session) -> bool:
        """Whether the store has the event `witness` names. No later one takes its place while it
        has not: the store was put back, and the guard is to find that."""
        return self.witness is None or _has(db, f"{self.witness[1]}:{self.witness[2]}")

    def _witnessed(self, generation: int, seq: int, digest: str) -> None:
        if seq:
            self.witness = max(self.witness or (0, 0, ""), (generation, seq, digest))

    def _behind(self, store: AuditStore, found: Followed) -> bool:
        """Whether an event the journal names is missing from the store's chain: the one its
        generation began at, or one an erasure ended in. Every one is looked for. The last alone
        would do for one history; two stores of one generation, a copy and the one it was taken
        from, each chain their own."""
        named = _events(found)
        with store._db.snapshot() as db:
            known, last = self._there
            if not _has(db, last):
                known = frozenset()
            new = sorted(named - known)
            for at in range(0, len(new), EVENTS):
                part = new[at : at + EVENTS]
                marks = ", ".join("?" for _ in part)
                rows = db.all(
                    f"SELECT seq, hash FROM audit_events WHERE seq IN ({marks})",
                    tuple(seq for seq, _ in part),
                )
                if {(int(row["seq"]), str(row["hash"])) for row in rows} != set(part):
                    return True
            self._there = named, _Chain.read(db).head
        return False

    @staticmethod
    def _holds(store: AuditStore, judged: _Judged) -> bool:
        """Whether the store is still the one that was judged."""
        with store._db.snapshot() as db:
            return judged.still(db.all(_Judged.AFTER, (judged.seq,)))

    def _live(self, store: AuditStore, operations: Iterable[Operation]) -> _Kept:
        """What these operations erase that the store still keeps, those aside that were
        refused. An item two of them name goes with one whose time has passed, if any."""
        with _Judged.reading(store, long=True) as (db, judged):
            refused = frozenset(_refusals(db))
            named: dict[str, Operation] = {}
            for one in sorted(operations, key=_waits, reverse=True):
                ended = one.state == journal.ABORTED or one.operation in refused
                if one.payload["restriction"] == "erase" and not ended:
                    named.update(dict.fromkeys(one.payload["targets"], one))
            facts = _Facts(self._facts)
            items = []
            for kind, key, subject in _kept(db) if named else ():
                operation = named.get(self._target((kind, key)))
                if operation is not None:
                    erasure = _erasure(kind, key, subject, *facts.of(operation))
                    items.append((operation, erasure))
            return _Kept(items, refused, judged, enrolment(db))

    def settle(self, store: AuditStore, found: Followed | None = None) -> int:
        """End the intents whose process stopped: how many. One the store says was refused is
        aborted. For the others the next generation is begun, which erases what they name that is
        still kept, as it was asked, and says that the history it begins at has them all. Only in
        a store `status` finds `ok`; ask it again after."""
        found = self.follow() if found is None else found
        if found is None:
            return 0
        refused = self._tell_refused(store, found)
        late = [
            one
            for one in found.operations
            if one.state == "open" and one.operation not in refused and not _waits(one)
        ]
        if late:
            self._next(store, found)
        return len(refused) + len(late)

    def _next(self, store: AuditStore, found: Followed, horizon: int = 0) -> bool:
        """The next generation, beside servers that serve: whether the store lacks nothing."""
        with suppress(Moved):
            self._roll(store, found, horizon)
        return self.finish(store)

    def renew(self, store: AuditStore, found: Followed | None = None) -> bool:
        """A lane three quarters full ended and the next begun with what is still carried, as a
        restore does, but with nothing to erase again. Only in a store `status` finds `ok`: an
        erasure asked for meanwhile is refused, and asked again. A lane that would be about as
        full again is left as it is, until what it holds is older than any backup."""
        found = self.follow() if found is None else found
        if found is None or found.marks[ORDINARY].entries < FULL:
            return False
        days = self.horizon_days
        horizon = int(clock.epoch_s()) - days * 86_400 if days else 0
        kept = 1 + 2 * len(self._carried(found, horizon))
        if found.marks[ORDINARY].entries - kept < FULL // 8:
            return False
        return self._next(store, found, horizon)

    def finish(self, store: AuditStore) -> bool:
        """Go on with a generation's change that was cut, beside servers that serve, where the
        store lacks no erasure: whether it lacks none. One that lacks any is `recover`'s, with
        every writer stopped. So is one of no generation of this journal, whatever it keeps, but
        one whose own enrolment was cut: it may hold what was erased before this one was begun,
        which no journal has, and a person is to be told so. In the generation the store is of, an
        erasure with no end is not one it lacks: it has its time to end, sealed or not, and is then
        made. Another process doing the same is let do it."""
        judged, kept = 0, None  # the generation the store was found to lack nothing of, and how
        for _ in range(TRIES):
            status, found = self._look(store)
            if status.state == "ok":
                return True
            if status.detail in ("unreachable", "token"):  # which says nothing of the store
                raise JournalUnreachable(UNKNOWN[status.detail], status.detail)
            if found is None or status.state == "erasures_unknown" or self._behind(store, found):
                return False
            try:
                if self._tell_refused(store, found):
                    continue
                if kept is None or judged != found.generation:
                    since = self._since(store)
                    if None in since:
                        return False
                    kept = self._live(store, self._named(since))
                    if not (_own(kept.row, found) or _enrolling(kept.row, found)) or any(
                        status.detail != "sealed" or one.state != "open" for one, _ in kept.items
                    ):
                        return False
                    judged = found.generation
                if self._short(found):
                    self._carry(store, found)
                elif not found.sealed:
                    self._mark(store, self._row(found, kept), kept.judged)
                elif self._roll(store, found) is None:
                    return True
            except Moved:
                if (
                    kept is not None
                    and judged == found.generation
                    and all(_waits(one) for one, _ in kept.items)
                    and self._holds(store, kept.judged)
                ):
                    return True
                # It was not judged in this generation yet, or another is in its place, or what
                # had its time is still there: who was first may have stopped.
                kept = None
        # Which says nothing of the store, nor that the custodian is away.
        raise JournalUnreachable(UNKNOWN["contended"], "contended")

    # -- after a restore ------------------------------------------------------------------------

    def recover(self, store: AuditStore) -> Recovered:
        """Erase again what the journal says was erased and `store` keeps, and take the journal to
        the generation that begins there. With every writer of the store stopped."""
        done = Recovered(Status("ok"))
        for _ in range(TRIES):
            status, found = self._look(store)
            if status.state == "erasures_unknown":
                raise ErasuresUnproven(refused_for(status.detail))
            assert found is not None  # what is not unknown was read
            try:
                if self._tell_refused(store, found):
                    continue
                unended = any(one.state == "open" for one in found.operations)
                if status.state == "ok" and not unended:
                    return Recovered(
                        status, done.erased, done.closed, done.withheld, status.generation,
                        done.rolled,
                    )  # fmt: skip
                if self._short(found):
                    self._carry(store, found)
                    continue
                # The event the generation began at can be one another backup has too, or none:
                # what the store keeps is what says whether it lacks an erasure.
                kept = None
                if not (unended or found.sealed or self._behind(store, found)):
                    kept = self._live(store, self._named(self._since(store)))
                if kept is not None and not kept.items:
                    # Only its row is missing.
                    self._mark(store, self._row(found, kept), kept.judged)
                    continue
                made = self._roll(store, found, stopped=True)
                assert made is not None  # nothing is waited for
                done = Recovered(
                    status,
                    done.erased + made.erased,
                    tuple(sorted({*done.closed, *made.closed})),
                    tuple(sorted({*done.withheld, *made.withheld})),
                    rolled=True,
                )
            except Moved:
                continue  # another controller was first: what it did is read again
            except JournalRefused as refused:
                raise ErasuresUnproven(refused_for(refused.code)) from None
        raise JournalUnreachable("another recovery is under way")

    @staticmethod
    def _short(found: Followed) -> bool:
        """Whether the generation does not hold yet all its start says it carries."""
        return len(found.operations) < int(found.start["carried"])

    def _roll(
        self, store: AuditStore, found: Followed, horizon: int = 0, *, stopped: bool = False
    ) -> erasures.Applied | None:
        """The generation sealed, what the store lacks of it erased, and the next one begun.
        None, with no next one, while an erasure may be under way that was asked for before the
        seal: its process may yet refuse it, and the store then says so. `stopped`: every writer
        is, and none is. `horizon`: a renewal's alone, and where it erases nothing. Any other
        carries all: what it erased again was live in this very database until now, and a backup of
        it can be from then."""
        if self._short(found):
            raise Moved  # read by one that judged the last: ended now, what is missing were lost
        self._seal(found)
        sealed = self.follow(found.generation)  # what landed before the seal is in it
        if sealed is None:
            raise Moved
        # A backup older than the horizon lacks what the renewals since left out, and the
        # generations that had it are still kept. None of it is carried: another such backup is
        # read with them again.
        operations = self._named(self._since(store)) if stopped else sealed.operations
        kept = self._live(store, operations)
        now = self._held()
        if now is None or now.generation != found.generation:
            raise Moved  # the next one says what was refused, and the store no longer does
        items = [erasure for one, erasure in kept.items if stopped or not _waits(one)]
        if kept.row is None:
            # A copy from before the enrolment says from here on whose it is, of no generation
            # yet: what is erased next, if this is cut, is then known for the journal's.
            self._mark(store, self._row(found), kept.judged)
        if kept.items:
            horizon = 0
        made = erasures.apply(store, items, recorded=True)
        if len(items) < len(kept.items):
            return None
        with store._db.snapshot() as db:
            anchor = _Chain.read(db).head
        carried = self._carried(sealed, horizon)
        start = self._start(
            anchor, len(carried), horizon, self._ended(found.generation), found.start["journal"]
        )
        held = self._held(found.generation)
        if held is None:
            raise Moved
        following = opened(held, found.generation + 1)
        first = next(_batches(self._pairs(carried, anchor, kept.refused)), [])
        self._send(
            following.generation, self._batch(following, ORDINARY, held.fence, [start, *first])
        )
        return made

    def _seal(self, found: Followed) -> None:
        """Both lanes' ends. The emergency lane's first, under a fence above every writer's: from
        then on the custodian takes nothing but the other's, which has that same fence."""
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

    def _start(
        self, anchor: str, carried: int, horizon: int, previous: str, journal_id: str
    ) -> Entry:
        payload = {
            "anchor": anchor,
            "carried": carried,
            "horizon": horizon,
            "journal": journal_id,
            "previous": previous,
            "tags": self._tags,
        }
        return {"type": journal.START, "operation": ids.token_hex(16), "payload": payload}

    @staticmethod
    def _carried(sealed: Followed, horizon: int) -> list[Operation]:
        """What the next generation holds of this one: every erasure but the ones refused, and
        those made so long ago that no backup is from before them. One that ended in this
        generation is as old as its intent: it had `ERASE_PREPARED_S` to. One this generation was
        begun with was made in this history by then at the latest, so it is as old as the first
        erasure asked for after. Of the journal alone, so that whoever goes on with a cut change
        reads the same."""

        def old(one: Operation) -> bool:
            return bool(one.payload["at"] + ERASE_PREPARED_S < horizon)

        count = int(sealed.start["carried"])
        before, asked = sealed.operations[:count], sealed.operations[count:]
        began = any(map(old, asked))
        return [
            *(one for one in before if one.state != journal.ABORTED and not began),
            *(
                one
                for one in asked
                if one.state == "open" or (one.state == journal.COMMITTED and not old(one))
            ),
        ]

    def _pairs(
        self, carried: Sequence[Operation], anchor: str, refused: frozenset[str]
    ) -> Iterator[list[Entry]]:
        """Each carried erasure again as it was, and that this history has made it: by its start,
        not by an event of its own. One the store says was refused is ended so."""
        for one in carried:
            intent = {
                "type": journal.INTENT, "operation": one.operation, "payload": one.payload
            }  # fmt: skip
            state = journal.canonical({"anchor": anchor, "intent": one.intent})
            how, more = journal.COMMITTED, {
                "witness": "state:" + journal.digest("mendari.recovery-state/1", state)
            }  # fmt: skip
            if one.state == "open" and one.operation in refused:
                how, more = journal.ABORTED, {}
            yield [intent, _ending(one.operation, one.intent, how, more)]

    def _left(self, found: Followed) -> list[Operation]:
        """What this generation's start said it carries and it does not hold yet, read from the
        one before."""
        if not self._short(found):
            return []
        before = self.follow(found.generation - 1) if found.generation > 1 else None
        carried = [] if before is None else self._carried(before, found.start["horizon"])
        if len(carried) != found.start["carried"]:
            raise ErasuresUnproven(UNKNOWN["carried"])
        there = {one.operation for one in found.operations}
        return [one for one in carried if one.operation not in there]

    def _carry(self, store: AuditStore, found: Followed) -> None:
        """The rest of what this generation's start said it carries. No erasure is recorded in
        it before: a store's row names it only once all is there."""
        mark = found.marks[ORDINARY]
        with store._db.snapshot() as db:
            refused = frozenset(_refusals(db))
        for part in _batches(self._pairs(self._left(found), found.start["anchor"], refused)):
            held = self._held()
            if held is None or held.generation != found.generation or held.marks[ORDINARY] != mark:
                raise Moved
            batch = self._batch(held, ORDINARY, held.fence, part)
            self._send(found.generation, batch)
            told = journal.check_batch(batch, held)
            mark = journal.Mark(told.end, told.head)

    def _row(self, found: Followed, kept: _Kept | None = None) -> dict[str, Any]:
        """What a store's row says once it lacks nothing of this generation: which journal it is
        of, and the place in its chain from which on that is so. One the journal did not know has it
        after all it had when it was judged. No `kept`: it is not recovered yet, of generation 0."""
        since = 0
        if kept is not None:
            since = kept.judged.seq + 1
            if kept.row is not None and _own(kept.row, found):
                since = kept.row["since"]
        return {
            "deployment": self.deployment,
            "journal": found.start["journal"],
            "generation": 0 if kept is None else found.generation,
            "since": since,
        }

    def _mark(self, store: AuditStore, row: dict[str, Any], judged: _Judged) -> None:
        """The store's own record of the journal's generation (`_row`), in the store that was
        judged and what it chained since: one put back meanwhile is judged again."""
        said = json.dumps(row, sort_keys=True)
        upsert = "ON CONFLICT (name) DO UPDATE SET value = excluded.value"
        there = Read(_Judged.AFTER, (judged.seq,))
        with store._db.unchained([there]) as db:
            if not judged.still(db.found[0]):
                raise Moved
            rows = ((ENROLMENT, said),)
            db.commit_with([Insert("settings", ("name", "value"), rows, upsert)], "")

    # -- a person's acts -------------------------------------------------------------------------

    def _acknowledged(self, state: str, by: str) -> Entry:
        """What could not be established, and who ended it."""
        return {
            "type": journal.ACKNOWLEDGED,
            "operation": ids.token_hex(16),
            "payload": {
                "state": "erasures_unknown",
                "listed": journal.digest("mendari.recovery-listed/1", state.encode()),
                "by": self._tag("mendari.recovery-person/1", self.deployment, by),
            },
        }

    def enrol(self, store: AuditStore, *, acknowledged: tuple[str, str] | None = None) -> Status:
        """Begin this store's journal, with every writer of the store stopped: the custodian
        first, then the journal's start at the store's last event, then the store's row. Cut
        anywhere, the same call goes on: there is a journal once it has its first entry.
        `acknowledged` (what could not be established, by whom) is a person's answer to a journal
        lost for good, and the one way a store with a row is enrolled again. Where this journal has
        begun already, the store is a backup of the one before it: it is then to be recovered, as a
        copy from before the enrolment is."""
        with _Judged.reading(store) as (db, judged):
            row, chain = enrolment(db), _Chain.read(db)
        if not chain.whole:
            raise ErasuresUnproven(UNKNOWN["chain"])
        ours = row is not None and row["deployment"] == self.deployment
        try:
            held = self._held()
        except JournalRefused as refused:
            raise MendariError(
                f"the journal there is refused ({refused.code}): for a new one set a new key or a "
                "new custodian first"
            ) from None
        if ours and held is not None and _begun(held):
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
        if not _begun(held):
            entries = [self._start(chain.head, 0, 0, "0" * 64, ids.token_hex(16))]
            if acknowledged is not None:
                entries.append(self._acknowledged(*acknowledged))
            try:
                self._send(1, self._batch(held, ORDINARY, held.fence, entries))
            except Moved:
                raise MendariError("another enrolment of this store was first: try again") from None
        found = self.follow()
        # A journal that has gone past its first entry is of a store that was enrolled: this one is
        # a copy from before, and what it lacks is looked for.
        begun = found is not None and (found.generation > 1 or found.operations or found.sealed)
        if found is None or begun or self._behind(store, found):
            if found is not None and row is not None and acknowledged is not None:
                if not found.sealed:  # else a recovery that was cut is gone on with first
                    self._put(found.generation, [self._acknowledged(*acknowledged)])
                self._mark(store, self._row(found), judged)
                return self.status(store)
            raise ErasuresUnproven(
                "this journal began on another history: recover the store instead"
            )
        if not ours:
            # Begun by an enrolment that was cut, or just now beside an engine still running.
            kinds = ", ".join("?" for _ in ERASURE_KINDS)
            began = erasures.placed(str(found.start["anchor"]))[0]
            with store._db.snapshot() as db:
                unheard = db.one(
                    f"SELECT seq FROM audit_events WHERE seq > ? AND event IN ({kinds}) LIMIT 1",
                    (began, *ERASURE_KINDS),
                )
            if unheard is not None:
                raise MendariError(
                    "something was erased since this journal was begun, and it does not have it: "
                    "stop every engine on this database, set another MENDARI_RECOVERY_KEY, and "
                    "enrol again"
                )
        try:
            # Its journal from its last event on: a backup that ends there has the same as it.
            row = self._row(found) | {"generation": found.generation, "since": judged.seq}
            self._mark(store, row, judged)
        except Moved:
            raise MendariError("the store was put back as it was enrolled: try again") from None
        return self.status(store)


def _enrolling(row: Mapping[str, Any] | None, found: Followed) -> bool:
    """Whether a store that has the event the journal began at, and no row, is the one whose
    enrolment was cut between the two. A journal that took a lost one's place, or that was
    recovered to another store since, says nothing of it."""
    return row is None and found.generation == 1 and not found.acknowledged


def _begun(held: Trusted) -> bool:
    """Whether the custodian has a journal, not only the deployment's name."""
    return held.generation > 1 or held.marks[ORDINARY].entries > 0


def _full(held: Trusted | Followed) -> bool:
    """Whether the lane takes no erasure more: what is left of it is for ends and its seal."""
    return held.marks[ORDINARY].entries > journal.MAX_LANE_ENTRIES - ROOM


def _goes_on(last: _Read, held: Trusted, data: dict[str, bytes]) -> bool:
    """Whether the lanes are the ones read last, and no shorter."""
    return last.held.generation == held.generation and all(
        held.marks[lane].entries >= last.held.marks[lane].entries
        and hashlib.sha256(data[lane][:size]).digest() == digest
        for lane, (size, digest) in last.seen.items()
    )


def _waits(one: Operation) -> bool:
    """Whether an erasure asked for may still be under way."""
    return one.state == "open" and bool(one.payload["at"] + ERASE_PREPARED_S >= clock.epoch_s())


def _has(db: Session, event: str) -> bool:
    """Whether the chain has this event (`SEQ:HASH`; `0:-` every chain has)."""
    seq, _, digest = event.partition(":")
    if not int(seq):
        return True
    row = db.one("SELECT hash FROM audit_events WHERE seq = ?", (int(seq),))
    return row is not None and row["hash"] == digest


def _refusals(db: Session) -> dict[str, int]:
    """The operations the store says were refused, and when each was."""
    rows = db.all("SELECT name, value FROM settings WHERE name LIKE ?", (REFUSED + "%",))
    return {str(row["name"]).removeprefix(REFUSED): int(row["value"]) for row in rows}


def _events(found: Followed) -> frozenset[tuple[int, str]]:
    """Every event of a store's chain that the journal names, with its place."""
    seq, _, digest = str(found.start["anchor"]).partition(":")
    made = {(one.seq, one.witness.removeprefix("event:")) for one in found.operations if one.seq}
    return frozenset(made | ({(int(seq), digest)} if int(seq) else set()))


def _last_event(found: Followed) -> tuple[int, str]:
    """The last of them; 0 for none."""
    return max(_events(found), default=(0, "-"))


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
        raise ErasuresUnproven("an erasure's reason in the journal is not readable")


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
        raise ErasuresUnproven("an erasure in the journal is of no kind there is")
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
    "not_enrolled": "a journal is configured, and neither this store nor its custodian knows of "
    "one: the store is not enrolled (mendari recovery enrol), or it is a copy from before its "
    "enrolment and the journal is lost (mendari recovery erasures --acknowledge not_enrolled)",
    "unreachable": "the journal's custodian does not answer",
    "token": "the journal's custodian answers, and refuses MENDARI_RECOVERY_TOKEN",
    "contended": "other processes were always first to begin the journal's next generation",
    "no_journal": "the store is enrolled and its custodian holds no journal of it. If it is lost "
    "for good, a person says so first (mendari recovery erasures --acknowledge no_journal), and "
    "then erases again by hand what was erased: where a site's restore is under way, only once it "
    "has ended",
    "no_settings": "the store is enrolled and no journal is configured here. An enrolment is for "
    "good: put the MENDARI_RECOVERY_* settings back. Where they or their custodian are gone for "
    "good, set up another custodian, set its address, with the same two keys if you have them, "
    "and acknowledge that this journal is lost (mendari recovery erasures --acknowledge "
    "no_journal --by <you>)",
    "full": "the journal is full of erasures a backup may still undo: set "
    "MENDARI_RECOVERY_HORIZON_DAYS, or begin another with new keys",
    "generation": "this database was restored, or another copy of it was recovered since and has "
    "the journal now. With every engine on it stopped, mendari recovery erasures --apply erases "
    "again what is missing and makes the journal this database's",
    "tag_key": "MENDARI_RECOVERY_TAG_KEY is not the journal's",
    "another_deployment": "MENDARI_RECOVERY_KEY is not the one the store was enrolled with. If it "
    "was changed since this backup, a person says so (mendari recovery erasures --acknowledge "
    "another_deployment --by <you>), and the journal there is now is then applied to it (--apply): "
    "what was erased before that one was begun is erased again by hand",
    "journal_older": "the journal is older than the store: it was put back",
    "chain": "the store's last events do not link: it is no copy of a whole database",
    "carried": "the generation before does not hold what this one says it carries",
}


def refused_for(detail: str) -> str:
    """What a person is told of a status' code, or of one the journal itself is refused with."""
    return UNKNOWN.get(detail, f"the journal is refused: {detail}")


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
    "refused_for",
    "status_of",
    "unrecorded",
]
