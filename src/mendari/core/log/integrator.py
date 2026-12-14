# SPDX-License-Identifier: Apache-2.0
"""The integrator (ADR-0039, points 1 to 5): it makes the chain's committed events into the log's
leaves, in order and each once, grows the tiles over them, and signs a head over the whole, outside
the chain's lock. No decision waits for it, and it waits for none.

**A turn** (`Integrator.turn`) reads at most `MAX_EVENTS` events past the last leaf, with the last
leaf, the last head, the right edge of the tree and the store's mark; checks them; builds and signs
in memory; and writes leaves, tiles and head together with its `COMMIT`, or nothing.

- **On Postgres** it is one transaction of the unchained pool, whose opening tries a lock of the
  log's own and waits for nothing: an integrator that does not get it reads nothing more and does
  nothing this turn (each read past the lock is conditioned on it).
- **On SQLite**, where a write holds the one lock every chained write takes, it reads in a snapshot,
  builds and signs in no transaction, and then writes in a short one that first finds the mark, the
  last leaf and the last head as they were read, else starts again. The head is in it for a
  heartbeat, which adds no leaf: a batch that read the head before one would sign an earlier time
  after it.

**The mark is read with what is written** (ADR-0028): the chain's fence is on its own table, and the
log is written outside it. On Postgres the opening reads the mark `FOR SHARE`, so a migration's
raise of it waits for the turn and a turn after it finds it; on SQLite the write's guard reads it.
A mark not this release's is `WriterFenced` (or `NotMigrated`), and nothing is written.

**An event is a leaf only where it follows the one before** (`Walk`): an event not visible yet
leaves one after it that does not link. Nothing is then written, not even what came before the hole;
the turn reads again a few times, and then says so (`log.order`). An event that links but is not one
the engine chains (its hash not its own, a time earlier than the one before it, an organization no
leaf can hold) is no question of time: `log.untrusted`, at once, with its leaf's index.

**Nothing is signed over what was not checked** (`log.untrusted`): whoever can write the database
and holds no key could alter it and have an honest signer sign their history. So the integrator
walks the log once (`tiles.walked`: each leaf made again from its event, held to the one before it
and to the stored tiles), at most `CHECKED_A_TURN` leaves a turn, before it makes any leaf: from the
checkpoint an earlier walk left (`walked`, under a key derived from the log's, at most about
`CHECKED_A_TURN` leaves behind the tip) where one holds, else from leaf 0 (no key, none kept, or one
under the key before a rotation). It keeps what it walked in memory (`tiles.Checked`): the last
event, the last leaf of each stream, the keys' leaves and the tree's right edge. Each turn after
that it walks only the leaves another integrator added, and builds every new leaf, tile and root
from that memory, never from a row's word. The last head must verify by the key in force, the tiles
must give its root and the root the memory holds, and the tree must extend the newest head known
outside the database: the last one this integrator read or wrote there, and the export's
(`exported`).

**A head's time** is the latest of this clock, its newest event's and the last head's. One more than
five minutes past this clock would be refused by every client, so it is not signed (`log.clock`):
the tree is built, and the first head once the clock is near enough covers everything since.

**A head is given to nobody here.** A turn says what it did, never what it signed: a head is read
back from the database once committed (`heads.newest_head`)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from mendari import log_format
from mendari.core import clock, failpoints, ids
from mendari.core.audit import LOG_ORIGIN, LOG_ROOT
from mendari.core.db import (
    LOG_IDENTITY_LOCK,
    SCHEMA_ROW,
    TRY_LOG_IDENTITY,
    Backend,
    Insert,
    PostgresBackend,
    Read,
    Session,
    Write,
    _alone_keys,
)
from mendari.core.log import ENGINE, REGISTRY, Layout, identity
from mendari.core.log import walked as checkpoint
from mendari.core.log.heads import REGISTRY_HEAD, Anchor, Trusted, check_registry_time, verifier_key
from mendari.core.log.tiles import (
    Checked,
    Tiles,
    Walk,
    entry_hash,
    right_edge,
    stored_tiles,
    stream_of,
    walked,
)
from mendari.errors import MendariError
from mendari.log_format import NONCE_BYTES, TILE_HEIGHT, Head, LogRefused, VerifierKey

# What a turn may say is wrong, as an alert names it.
ORDER = "log.order"
UNTRUSTED = "log.untrusted"
CLOCK = "log.clock"
ROOT_NOTE = identity.INTRODUCTION

MAX_EVENTS = 4_096  # in one turn: what its write holds SQLite's lock for
# Leaves of the log walked in one turn, at most, before the integrator makes any (about 20 µs a
# leaf: a million leaves are walked in some 16 turns, about 21 s on Postgres at a load of 10).
CHECKED_A_TURN = 65_536
# How often a turn reads again, and what it waits between two reads, for an event not visible yet or
# after a race it lost.
TRIES = 5
PAUSE_S = 0.05
EXPORT_READ_S = 60.0  # how long the export's head is kept before it is read again

# Set in the opening on Postgres to whether this transaction holds the log's lock: every read after
# it is conditioned on it, so an integrator that lost the lock reads no event, tile or head.
_HELD = "current_setting('mendari.log_turn') = 'on'"
_LOCK = (
    "SELECT set_config('mendari.log_turn', CASE WHEN pg_try_advisory_xact_lock(?::int, ?::int) "
    "THEN 'on' ELSE 'off' END, true) AS held"
)


def _reads(held: str, layout: Layout = ENGINE) -> tuple[Read, ...]:
    """What a turn reads first, each read only where `held` (the log's lock, on Postgres). The tiles
    are the right edge of the stored tree and of the last head's: in each level the partial tile a
    root of that size is made of."""
    heads = (
        REGISTRY_HEAD
        if layout is REGISTRY
        else f"SELECT size, time, root, note FROM {layout.heads}"
    )
    settings = (SCHEMA_ROW, LOG_ORIGIN, LOG_ROOT)
    names = (
        (*settings, identity.EXPECTED, ROOT_NOTE, identity.ACCEPTANCE)
        if layout is REGISTRY
        else settings
    )
    marks = ", ".join("?" for _ in names)
    return (
        Read(
            f"SELECT {layout.key} AS name, value FROM {layout.settings} "
            f"WHERE {layout.key} IN ({marks}) AND {held} ORDER BY {layout.key}",
            names,
            lock=True,
            share=True,  # a migration raises the mark only once the turn is over
        ),
        Read(f"SELECT MAX(leaf) AS leaf FROM {layout.leaves} WHERE {held}"),
        Read(f"{heads} WHERE {held} ORDER BY size DESC, time DESC LIMIT 1"),
        Read(
            "WITH levels(level) AS (VALUES (0), (1), (2), (3), (4), (5), (6)), "
            # Each MAX a select of its own: SQLite reads the whole index for one in an
            # expression or a compound select.
            f"sizes(size) AS (SELECT (SELECT MAX(leaf) FROM {layout.leaves}) + 1 "
            f"UNION SELECT (SELECT MAX(size) FROM {layout.heads})) "
            "SELECT t.level, t.idx, t.width, t.hashes FROM levels CROSS JOIN sizes "
            f"JOIN {layout.tiles} t ON t.level = levels.level "
            f"AND t.idx = sizes.size >> (8 * (levels.level + 1)) WHERE {held}"
        ),
        Read(
            f"SELECT seq, {layout.subject} AS decision_id, event, payload, "
            "created_at, prev_hash, hash "
            f"FROM {layout.events} WHERE seq > (SELECT MAX(seq) FROM {layout.leaves}) "
            f"AND {held} ORDER BY seq LIMIT ?",
            (MAX_EVENTS,),
        ),
    )


_SQLITE_READS = _reads("1 = 1")


class ChainStore(Protocol):
    """Both stores expose their own backend and schema mark."""

    _db: Backend


@dataclass(frozen=True)
class Turn:
    """What one turn did: the leaves it made (a key's among them), whether it signed a head and
    whether it introduced the next key; what is wrong, as an alert names it, and why, in the
    specification's words; whether more waits than one turn does (events past `MAX_EVENTS`, or
    leaves still to walk past `CHECKED_A_TURN`); whether it ran at all (another integrator was
    at it); and the size of the newest committed head this process has seen after it, its own or
    another engine's on the same database (0: none yet), by which a wait for a receipt is told
    that a head may cover it (`core/log/runner.py`)."""

    leaves: int = 0
    signed: bool = False
    introduced: bool = False
    alert: str | None = None
    why: str | None = None
    more: bool = False
    ran: bool = True
    seen: int = field(default=0, compare=False)  # what a turn did is the rest
    # Only a registry turn that committed this exact head can report it to the scheduler.
    head_sha256: str | None = field(default=None, compare=False)


class _Late(Exception):
    """The events read do not follow the last leaf: one may not be visible yet."""


class _Lost(Exception):
    """Another integrator wrote first: what this one built is dropped."""


Rows = Sequence[Mapping[str, Any]]


@dataclass(frozen=True)
class _State:
    """The log and the events past it, as a turn read and checked them."""

    origin: str
    size: int  # its leaves, the bridge among them
    begun: bool  # whether the tiles hold any of them: before its first turn the log has none
    checked: Checked  # the whole log, walked
    trusted: Trusted | None  # None: no head was ever signed, and there is no key
    rooted: bool  # whether the first key is written down, as it is with the first head
    registered: bool  # the registry may enable signing after the migration
    head: Head | None
    # each with its stream, the leaf before it there, and its place there (`org_n`)
    events: list[tuple[Mapping[str, Any], str, int, int]]
    walk: Walk  # past these events
    saved: int  # the size of the checkpoint stored, as this process knows it (0: none that holds)


@dataclass(frozen=True)
class _Signing:
    """Whether this turn signs a head, at what time, and whether it introduces the next key."""

    time: int | None = None
    introduce: bool = False
    held: str | None = None  # why the clock holds one that would be signed


@dataclass(frozen=True)
class _Built:
    """What a turn writes, the head in it, what the turn says once it is committed, and what the
    integrator holds then: the log walked to its end, and the newest head it knows committed (None:
    what it knew stands)."""

    writes: list[Write]
    head: Head | None
    turn: Turn
    checked: Checked | None = None
    known: Head | None = None
    saved: int | None = None  # the size of the checkpoint stored once this is committed


class _AsRead:
    """The log's name as this process first reads it from the database: what a tool or a test that
    drives a turn on a database it holds is given, never a server (`origin`)."""


AS_READ = _AsRead()
# Why a turn refuses a log of another name than the one it is held to.
NAMED_OTHERWISE = (
    "origin: the database names its log otherwise than MENDARI_LOG_ORIGIN, or that setting is "
    "unset: a head is signed only for the log the settings name (after `mendari log reopen`, set "
    "MENDARI_LOG_ORIGIN to the name it printed on every instance and restart them)"
)


class Integrator:
    """The log's writer, a turn at a time on the thread that runs it; any number of them, in any
    process, may race.

    `key` and `next_key` are Ed25519 seeds (`settings.log_settings`): without one the tree is built
    and nothing is signed. `origin` is the log's name held outside the database
    (`MENDARI_LOG_ORIGIN`): with a key, a turn writes nothing to a log of another name, or where
    it is None (which the settings never give beside a key, `settings.log_settings`: a caller
    that builds one without them), and says `log.untrusted` (`NAMED_OTHERWISE`); whoever writes
    the database alone cannot so have this key sign a log under a name of their choosing
    (ADR-0039, point 12; a log wiped under the name in force is the rollback window of point 4).
    `AS_READ`: the name this process first read. `exported` reads the newest head published
    outside the database, None where none was: asked on the first turn and once a
    minute. What it raises ends the turn, which signed nothing, and the next turn asks again; so
    does `WriterFenced` (or `NotMigrated`) where the store's mark is not this release's."""

    def __init__(
        self,
        store: ChainStore,
        key: bytes | None,
        next_key: bytes | None = None,
        *,
        origin: str | _AsRead | None = AS_READ,
        exported: Callable[[], str | None] = lambda: None,
        anchor: Callable[[], Anchor] | None = None,
        introduce_root: Callable[[VerifierKey, int], str] | None = None,
        acceptance_key: bytes | None = None,
    ):
        self._db = store._db
        layout = REGISTRY if self._db.baseline.name == "mendari-registry" else ENGINE
        self._layout = layout
        self._postgres_reads = _reads(_HELD, layout)
        self._sqlite_reads = _SQLITE_READS if layout is ENGINE else _reads("1 = 1", layout)
        self._idle_read = (
            f"SELECT (SELECT COALESCE(MAX(seq), 0) FROM {layout.events}) AS chained, "
            f"(SELECT MAX(seq) FROM {layout.leaves}) AS leafed, "
            f"(SELECT MAX(leaf) FROM {layout.leaves}) AS leaf, "
            f"(SELECT MAX(size) FROM {layout.heads}) AS signed"
        )
        self._key, self._next = key, next_key
        self._named = origin
        self._seeds = [seed for seed in (key, next_key) if seed is not None]
        self._exported = exported
        self._anchor = anchor
        self._held: Anchor | None = None
        self._introduce_root = introduce_root
        self._acceptance_key = acceptance_key
        self._published: str | None = None
        self._read_at: float | None = None
        self._known: Head | None = None  # the newest head this process saw committed
        self._checked: Checked | None = None  # the log as this process walked it
        self._walk_key = None if key is None else checkpoint.mac_key(key)
        self._saved = 0  # the size of the checkpoint stored, as this process knows it
        self._trust: tuple[tuple[str, str, int], Trusted] | None = None
        self._idle = False  # whether the last turn found nothing to do
        self._origin: str | None = None  # the log's name, as this process first read it

    def turn(self, *, heartbeat: bool = False, introduce: bool = False) -> Turn:
        """One turn. `heartbeat`: a head even where there is no new leaf, if its time is later than
        the last one's. `introduce`: the next key's introduction as the last leaf, and the head over
        it signed by that key; nothing more where that key is in force already. A process that has
        not yet walked to the tip introduces nothing that turn (`Turn(more=True)`, `introduced`
        false): a rotation turns until `introduced`, never taking `more` for done."""
        if introduce and (self._key is None or self._next is None):
            raise MendariError(
                "a rotation needs the log's key and the next one (MENDARI_LOG_KEY, "
                "MENDARI_LOG_NEXT_KEY)"
            )
        self._read_export()  # before the database, which held it before it was published
        ended = Turn(ran=False)
        for attempt in range(TRIES):
            if attempt:
                clock.sleep(PAUSE_S)
            try:
                said = self._tried(heartbeat, introduce)
            except _Lost:
                ended = Turn(ran=False)
            except _Late as late:
                ended = Turn(alert=ORDER, why=str(late))
            except LogRefused as refused:
                why = NAMED_OTHERWISE if refused.code == log_format.ORIGIN else str(refused)
                ended = Turn(alert=UNTRUSTED, why=why)
                break
            else:
                self._idle = said == Turn()
                return said
        self._idle = False
        return ended

    def _read_export(self) -> None:
        if self._anchor is not None:
            # Every signing turn, before the first SQL transaction, including rotation.
            self._held = self._anchor()
            self._published = self._held.note
            return
        now = clock.monotonic()
        if self._read_at is None or now - self._read_at >= EXPORT_READ_S:
            self._published = self._exported()
            self._read_at = now

    def _resting(self, heartbeat: bool, introduce: bool) -> bool:
        """Whether there is nothing to do, read after a turn that found nothing, with no
        transaction of the log's: on Postgres an idle turn then takes no transaction id."""
        if heartbeat or introduce or not self._idle or self._checked is None:
            return False
        with self._db.session(exclusive=False) as db:
            row = db.one(self._idle_read)
        if row is None or row["leaf"] is None or row["chained"] != row["leafed"]:
            return False
        signed = self._key is None or row["signed"] == self._checked.size
        return bool(row["leaf"] + 1 == self._checked.size and signed)

    def _tried(self, heartbeat: bool, introduce: bool) -> Turn:
        backend = self._db
        if backend.refusal is not None:  # an older schema has no log to read
            raise backend.refusal
        if self._resting(heartbeat, introduce):
            return Turn()
        if isinstance(backend, PostgresBackend):
            lock = Read(_LOCK, _alone_keys(backend.lock_key, "log"))
            with backend.unchained((lock, *self._postgres_reads)) as db:
                if db.found[0][0]["held"] != "on":
                    return Turn(ran=False)
                built = self._planned(db, db.found[1:], heartbeat, introduce)
                if built.writes:
                    db.commit_with(built.writes, "")
        else:
            with backend.snapshot() as db:
                found = [db.all(read.sql, read.params) for read in self._sqlite_reads]
                built = self._planned(db, found, heartbeat, introduce)
            if built.writes:
                # Guard the mark, the last leaf and the last head before writing.
                with backend.unchained(self._sqlite_reads[:3]) as db:
                    if db.found != found[:3]:
                        raise _Lost
                    if built.head is not None and (not found[2] or built.turn.introduced):
                        # An independent signer may have committed since our snapshot.
                        # BEGIN IMMEDIATE serializes this final check with both logs.
                        self._separate(db, built.head.origin)
                    db.commit_with(built.writes, "")
        if built.checked is not None:
            self._checked = built.checked
        if built.known is not None:
            self._known = built.known
        if built.saved is not None:
            self._saved = built.saved
        return replace(built.turn, seen=0 if self._known is None else self._known.size)

    def _separate(self, db: Session, origin: str) -> None:
        """Serialize the two stores' first signatures and rotations, never ordinary turns."""
        if isinstance(self._db, PostgresBackend):
            held = db.one(f"SELECT {TRY_LOG_IDENTITY} AS held", LOG_IDENTITY_LOCK)
            if not held or not held["held"]:
                raise _Lost
        try:
            identity.separate(
                db, self._layout, origin, self._seeds, acceptance=self._acceptance_key
            )
        except identity.IdentityError:
            raise LogRefused(log_format.KEYS) from None

    def _planned(
        self, db: Session, found: Sequence[Rows], heartbeat: bool, introduce: bool
    ) -> _Built:
        """What this turn does, from what it read: walks what it has not walked of the log yet, and
        where that is all of it, what it writes."""
        if failpoints.ENABLED:
            failpoints.hit("log.integrate.read")
        settings, newest, heads, tiles, events = found
        said = {row["name"]: str(row["value"]) for row in settings}
        self._db.judge_mark(said.get(SCHEMA_ROW, ""))
        if LOG_ORIGIN not in said or not newest or not isinstance(newest[0]["leaf"], int):
            raise LogRefused(log_format.BRIDGE)
        origin, size = said[LOG_ORIGIN], newest[0]["leaf"] + 1
        # A log of another name since (`mendari log reopen`): this process held the old one. With
        # a key, a log of another name than the settings hold (or none) is signed by no one here.
        if self._origin not in (None, origin):
            raise LogRefused(log_format.ORIGIN)
        if self._key is not None and not isinstance(self._named, _AsRead) and self._named != origin:
            raise LogRefused(log_format.ORIGIN)
        self._origin = origin
        # The migration wrote the bridge and no tile: the first turn puts it in the tree.
        begun = size > 1 or bool(tiles) or bool(heads)
        stored = stored_tiles(db, size if begun else 0, tiles, layout=self._layout)
        checked, saved = self._checked, self._saved
        if checked is not None and checked.size > size:  # leaves this process checked are gone
            raise LogRefused(log_format.ROLLED_BACK, checked.size)
        if checked is None and begun and self._walk_key is not None:
            checked = checkpoint.resumed(db, origin, stored, self._walk_key, layout=self._layout)
            saved = 0 if checked is None else checked.size
        if checked is None or checked.size < size:
            checked = walked(db, origin, stored, size, checked, CHECKED_A_TURN, layout=self._layout)
            if checked.size < size:
                # A hosted registry can exhaust a scheduled run rechecking a prefix after
                # rotation. Save authenticated progress independently of publishing a head.
                if (
                    self._layout is REGISTRY or self._anchor is not None
                ) and self._walk_key is not None:
                    progress = checkpoint.written(origin, checked, self._walk_key)
                    return _Built(
                        [progress], None, Turn(more=True), checked=checked, saved=checked.size
                    )
                return _Built([], None, Turn(more=True), checked=checked, saved=saved)
        if begun and Tiles(size, stored.tile).root() != checked.tree.root():
            raise LogRefused(log_format.TILES, size)
        state = self._state(origin, size, begun, checked, said, heads, stored, events, saved)
        if self._held is not None:
            held = self._held
            if (
                state.trusted is None
                or state.trusted.root != held.root
                or state.trusted.introductions[: len(held.introductions)] != held.introductions
            ):
                raise LogRefused(log_format.KEYS)
            if held.note is not None:
                # A consistency proof alone cannot distinguish histories that have lost
                # an intermediate signed heartbeat or a prepared note.
                expected = state.trusted.head(held.note)
                found_note = db.one(
                    "SELECT note, root FROM log_heads WHERE size = ? AND time = ?",
                    (expected.size, expected.time),
                )
                if not found_note or (found_note["note"], found_note["root"]) != (
                    held.note,
                    expected.root,
                ):
                    raise LogRefused(log_format.ROLLED_BACK, expected.size)
        signing = self._signing(state, heartbeat, introduce)
        # A retry may affirm that a rotation is complete without writing a
        # new head. It requires exactly the evidence a new signature needs.
        if self._layout is REGISTRY and self._key is not None:
            if self._introduce_root is None or self._acceptance_key is None:
                raise LogRefused(log_format.KEYS)
            pair = identity.bound(said)
            if identity.acceptance_key(said) not in (None, self._acceptance_key):
                raise LogRefused(log_format.KEYS)
            if pair is not None:
                first, signer = pair
                if (
                    state.trusted is None
                    or state.trusted.root.keys != (first,)
                    or self._acceptance_key != signer
                ):
                    raise LogRefused(log_format.KEYS)
        if signing.time is not None and (not state.rooted or signing.introduce):
            self._separate(db, state.origin)
        if self._layout is REGISTRY and signing.time is not None:
            from mendari.hub.publications import withdrawals_match

            if not withdrawals_match(db, set(state.walk.recalls)):
                # A writer may have committed after the opening read. Retry that case with
                # the new events. Never sign when the chain itself lacks the withdrawal.
                later = db.one(
                    "SELECT 1 AS pending FROM hub_events WHERE seq > ? LIMIT 1", (state.walk.seq,)
                )
                if later:
                    raise _Lost
                raise LogRefused(log_format.RECALLS, state.size)
        return self._built(state, signing)

    # -- what was read, checked ----------------------------------------------------------------

    def _state(
        self,
        origin: str,
        size: int,
        begun: bool,
        checked: Checked,
        said: Mapping[str, str],
        heads: Rows,
        stored: Tiles,
        events: Rows,
        saved: int,
    ) -> _State:
        """What was read, checked against the log as this process walked it: `LogRefused` where
        the database is not to be trusted, `_Late` where the events do not follow the last leaf."""
        trusted = self._trusted(origin, said.get(LOG_ROOT), checked.walk.keys)
        head = self._checked_head(trusted, heads, stored, size)
        if head is not None and head.recalls != checked.walk.recall_hash(head.size):
            raise LogRefused(log_format.RECALLS, head.size)
        if (head is None) != (LOG_ROOT not in said):  # one write makes both
            raise LogRefused(log_format.KEYS)
        walk = checked.walk.copy()
        placed = []
        for index, event in enumerate(events, size):
            try:
                org = stream_of(event, self._layout)
                place = walk.counts.get(org, 0)  # its record in the organization's bundles
                placed.append((event, org, walk.follow(index, event, org), place))
            except LogRefused as refused:
                if refused.code == log_format.CHAIN:  # the one an event not yet visible leaves
                    raise _Late(str(refused)) from None
                raise LogRefused(refused.code, index) from None
        return _State(
            origin=origin,
            size=size,
            begun=begun,
            checked=checked,
            trusted=trusted,
            rooted=LOG_ROOT in said,
            registered=identity.EXPECTED in said,
            head=head,
            events=placed,
            walk=walk,
            saved=saved,
        )

    def _trusted(
        self, origin: str, root: str | None, keys: Sequence[tuple[int, str]]
    ) -> Trusted | None:
        """The keys in force: the first key written down and the keys' leaves this process walked,
        each introduction checked once (`Trusted.read`) and kept while neither changes."""
        if root is not None:
            kept = (origin, root, len(keys))
            if self._trust is None or self._trust[0] != kept:
                rows = [{"leaf": leaf, "introduction": note} for leaf, note in keys]
                self._trust = (kept, Trusted.read(origin, root, rows, kind=self._layout.kind))
            return self._trust[1]
        if keys:
            raise LogRefused(log_format.KEYS)
        return (
            None
            if self._key is None
            else Trusted.first(verifier_key(origin, self._key), kind=self._layout.kind)
        )

    def _checked_head(
        self, trusted: Trusted | None, rows: Rows, stored: Tiles, size: int
    ) -> Head | None:
        """The last committed head: it verifies, its row says what its note says, the stored tiles
        give its root, and it extends each head known outside the database."""
        head = None
        if rows and trusted is not None:
            head = trusted.head(str(rows[0]["note"]))
            if [rows[0][name] for name in ("size", "time", "root")] != [
                head.size,
                head.time,
                head.root,
            ]:
                raise LogRefused(log_format.FORK, head.size)
            if self._layout is REGISTRY:
                check_registry_time(head, rows[0])
            if head.size > size or Tiles(head.size, stored.tile).root() != head.root:
                raise LogRefused(log_format.TILES, head.size)
        outside = [] if self._known is None else [self._known]
        if self._published is not None:
            if trusted is None:
                raise LogRefused(log_format.ROLLED_BACK)
            outside.append(trusted.head(self._published))
        for known in outside:
            if head is None or known.size > head.size or known.time > head.time:
                raise LogRefused(log_format.ROLLED_BACK, known.size)
            proof = log_format.consistency_proof(stored.levels, known.size, head.size)
            log_format.verify_consistency(known.size, head.size, proof, known.root, head.root)
        return head

    # -- whether it signs --------------------------------------------------------------------

    def _signing(self, state: _State, heartbeat: bool, introduce: bool) -> _Signing:
        """What this turn signs: a head where there is a leaf past the last one, or a heartbeat at a
        later time; nothing with no key, nor while the clock holds. Every leaf it covers was walked
        (`tiles.walked`) or is made here."""
        if self._key is None or state.trusted is None:
            return _Signing()
        # A partial batch may have a withdrawal just beyond it, including at migration or
        # claim approval. Finish the visible prefix before signing even a heartbeat.
        if self._layout is REGISTRY and len(state.events) == MAX_EVENTS:
            return _Signing()
        if introduce:
            assert self._next is not None  # `turn` asked
            following = verifier_key(state.origin, self._next)
            introduce = state.trusted.entry.keys != (following,)
        before = state.head
        signed = 0 if before is None else before.size
        new = introduce or state.size + len(state.events) > signed
        if not new and not heartbeat:
            return _Signing()
        now = clock.epoch_ms()
        previous = None if before is None else before.time
        time = log_format.head_time(now, state.walk.newest, previous)
        if log_format.signer_holds(time, now):
            return _Signing(held=f"a head's time would be {time - now} ms ahead of this clock")
        if not new and previous is not None and not log_format.heartbeat_allowed(time, previous):
            return _Signing()
        return _Signing(time, introduce)

    # -- what it makes of them, in memory ------------------------------------------------------

    def _built(self, state: _State, signing: _Signing) -> _Built:
        size, trusted, time = state.size, state.trusted, signing.time
        walk = state.walk
        rows: list[dict[str, Any]] = []
        hashes: list[bytes] = []
        for index, (event, org, org_prev, org_n) in enumerate(state.events, size):
            nonce = ids.token_bytes(NONCE_BYTES)
            placed = {
                "leaf": index,
                "org": org,
                "org_prev": org_prev,
                "nonce": nonce,
                "org_n": org_n,
            }
            rows.append({**event, **placed, "introduction": None})
            hashes.append(entry_hash(state.origin, rows[-1], self._layout))
        if signing.introduce:
            assert trusted is not None and time is not None and self._next is not None
            index = size + len(rows)
            trusted = trusted.introducing(self._seeds, self._next, index + 1, time)
            note = trusted.introductions[-1].note
            rows.append({"leaf": index, "seq": None, "introduction": note})
            hashes.append(entry_hash(state.origin, rows[-1], self._layout))
            walk.keys.append((index, note))
        checked, changed = state.checked.grown(hashes, walk)
        if not state.begun:  # the bridge, in the tree since the walk, in no tile until now
            changed = {**_edge_tiles(state.checked.tree), **changed}
        writes: list[Write] = []
        if rows:
            columns = ("leaf", "seq", "org", "org_prev", "org_n", "nonce", "introduction")
            values = tuple(tuple(row.get(name) for name in columns) for row in rows)
            writes.append(Insert(self._layout.leaves, columns, values))
        if changed:
            width = log_format.HASH_BYTES
            writes.append(
                Insert(
                    self._layout.tiles,
                    ("level", "idx", "width", "hashes"),
                    tuple((*at, len(tile) // width, tile) for at, tile in changed.items()),
                    # A partial tile's row, widened: the write of its leaves, each once, is its own.
                    "ON CONFLICT (level, idx) DO UPDATE SET width = excluded.width, "
                    "hashes = excluded.hashes",
                )
            )
        head = None
        head_sha256 = None
        if time is not None and trusted is not None:
            head = Head(
                state.origin,
                checked.size,
                checked.tree.root(),
                time,
                walk.recall_hash(checked.size, signing_for=state.origin),
            )
            note = trusted.signed(head, self._seeds)
            if self._layout is REGISTRY:
                head_sha256 = hashlib.sha256(note.encode()).hexdigest()
            if failpoints.ENABLED:
                failpoints.hit("log.sign", note=note)
            said = (head.size, head.time, head.root, note)
            writes.append(Insert(self._layout.heads, ("size", "time", "root", "note"), (said,)))
            if not state.rooted:
                root_key = trusted.root.keys[0]
                first = log_format.key_text(root_key)
                roots = [(LOG_ROOT, first)]
                if self._layout is REGISTRY and self._introduce_root is not None:
                    # Bind the locally generated root at creation. Never ask an acceptance
                    # signer to introduce a key read from a database it does not trust.
                    roots.append((ROOT_NOTE, self._introduce_root(root_key, time)))
                    if not state.registered and self._acceptance_key is not None:
                        # Signing was enabled after creation. Publish both public
                        # identities, the introduction and first head atomically.
                        roots.append(
                            (identity.EXPECTED, identity.expected(root_key, self._acceptance_key))
                        )
                writes.append(
                    Insert(self._layout.settings, (self._layout.key, "value"), tuple(roots))
                )
        saved = state.saved
        # With a head, once the walk is a turn past the one stored: a process that starts walks no
        # more than about that many leaves.
        key = self._walk_key
        # A registry rotation invalidates the old checkpoint's MAC. Save the final short
        # piece of a cold walk too, even if the clock did not permit a new heartbeat.
        # Ordinary appends by a warm signer still checkpoint at the normal interval.
        finished_walk = (
            self._layout is REGISTRY
            and state.begun
            and state.checked.size > saved
            and (self._checked is None or self._checked.size < state.checked.size)
        )
        if key is not None and (
            finished_walk
            or (
                checked.size - saved >= CHECKED_A_TURN
                and (head is not None or self._layout is REGISTRY)
            )
        ):
            writes.append(checkpoint.written(state.origin, checked, key))
            saved = checked.size
        turn = Turn(
            leaves=len(rows),
            signed=head is not None,
            head_sha256=head_sha256,
            introduced=signing.introduce,
            alert=None if signing.held is None else CLOCK,
            why=signing.held,
            more=len(state.events) == MAX_EVENTS,
        )
        if not writes:
            return _Built([], None, turn, state.checked, state.head, state.saved)
        if failpoints.ENABLED:
            failpoints.hit("log.integrate.write", nonces=[row.get("nonce") for row in rows])
        return _Built(writes, head, turn, checked, head or state.head, saved)


def _edge_tiles(tree: Tiles) -> dict[tuple[int, int], bytes]:
    """The partial tiles of a tree's right edge, by level and number: what a log not begun writes
    of the leaves it walked."""
    return {
        (level, tree.size >> TILE_HEIGHT * (level + 1)): tile
        for level, tile in enumerate(right_edge(tree))
        if tile
    }
