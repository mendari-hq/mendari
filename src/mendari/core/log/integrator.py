# SPDX-License-Identifier: Apache-2.0
"""The integrator (ADR-0039, points 1 to 5): it makes the chain's committed events into the log's
leaves, in order and each once, grows the tiles over them, and signs a head over the whole, outside
the chain's lock. No decision waits for it, and it waits for none.

**A turn** (`Integrator.turn`) reads at most `MAX_EVENTS` events past the last leaf, with the last
leaf, the last head and the right edge of the tree; checks them; builds and signs in memory; and
writes leaves, tiles and head together with its `COMMIT`, or nothing.

- **On Postgres** it is one transaction of the unchained pool, whose opening tries a lock of the
  log's own and waits for nothing: an integrator that does not get it does nothing this turn.
- **On SQLite**, where a write holds the one lock every chained write takes, it reads in a snapshot,
  builds and signs in no transaction, and then writes in a short one that first finds the last leaf
  and the last head as they were read, else starts again. The head is in it for a heartbeat, which
  adds no leaf: a batch that read the head before one would sign an earlier time after it.

**An event is a leaf only where it follows the one before** (`Walk`): an event not visible yet
leaves one after it that does not link. Nothing is then written, not even what came before the hole;
the turn reads again a few times, and then says so (`log.order`).

**Nothing is signed over what was not checked** (`log.untrusted`): whoever can write the database
and holds no key could alter it and have an honest signer sign their history. So the last head must
verify by the key in force, the tiles must give its root, the last leaf must be its event's and in
the tree, and the tree must extend the newest head known outside the database: the last one this
integrator read or wrote there, and the export's (`exported`). Leaves past the last head, made with
no key or while the clock held, are made again from their events and held to the tiles before the
first head that covers them.

**A head's time** is the latest of this clock, its newest event's and the last head's. One more than
five minutes past this clock would be refused by every client, so it is not signed (`log.clock`):
the tree is built, and the first head once the clock is near enough covers everything since.

**A head is given to nobody here.** A turn says what it did, never what it signed: a head is read
back from the database once committed (`heads.newest_head`)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mendari import log_format
from mendari.core import clock, failpoints, ids
from mendari.core.audit import LOG_ORIGIN, LOG_ROOT, AuditStore
from mendari.core.db import Insert, PostgresBackend, Read, Session, Write, _alone_keys
from mendari.core.log.heads import NEWEST_HEAD, Trusted, verifier_key
from mendari.core.log.tiles import (
    LEAVES,
    Tiles,
    Walk,
    check_leaves,
    entry_hash,
    stored_tiles,
    stream_of,
    streams_before,
)
from mendari.errors import MendariError
from mendari.log_format import NONCE_BYTES, Head, LogRefused

# What a turn may say is wrong, as an alert names it.
ORDER = "log.order"
UNTRUSTED = "log.untrusted"
CLOCK = "log.clock"

MAX_EVENTS = 4_096  # in one turn: what its write holds SQLite's lock for
# How often a turn reads again, and what it waits between two reads, for an event not visible yet or
# after a race it lost.
TRIES = 5
PAUSE_S = 0.05
EXPORT_READ_S = 60.0  # how long the export's head is kept before it is read again

# What a turn reads first. The tiles are the right edge of the stored tree and of the last head's:
# in each level the partial tile a root of that size is made of.
_READS = (
    Read("SELECT name, value FROM settings WHERE name IN (?, ?)", (LOG_ORIGIN, LOG_ROOT)),
    Read("SELECT MAX(leaf) AS leaf FROM log_leaves"),
    Read(LEAVES + "WHERE l.seq = (SELECT MAX(seq) FROM log_leaves)"),
    Read("SELECT leaf, introduction FROM log_leaves WHERE seq IS NULL ORDER BY leaf"),
    Read(NEWEST_HEAD),
    Read(
        "WITH levels(level) AS (VALUES (0), (1), (2), (3), (4), (5), (6)), "
        "sizes(size) AS (SELECT MAX(leaf) + 1 FROM log_leaves "
        "UNION SELECT MAX(size) FROM log_heads) "
        "SELECT t.level, t.idx, t.width, t.hashes FROM levels CROSS JOIN sizes JOIN log_tiles t "
        "ON t.level = levels.level AND t.idx = sizes.size >> (8 * (levels.level + 1))"
    ),
    Read(
        "SELECT seq, decision_id, event, payload, created_at, prev_hash, hash FROM audit_events "
        "WHERE seq > (SELECT MAX(seq) FROM log_leaves) ORDER BY seq LIMIT ?",
        (MAX_EVENTS,),
    ),
)
# What a write on SQLite finds as it was read, or drops.
_GUARD = (Read("SELECT MAX(leaf) AS leaf FROM log_leaves"), Read(NEWEST_HEAD))
_LOCK = "SELECT pg_try_advisory_xact_lock(?::int, ?::int) AS held"


@dataclass(frozen=True)
class Turn:
    """What one turn did: the leaves it made (a key's among them), whether it signed a head and
    whether it introduced the next key; what is wrong, as an alert names it, and why, in the
    specification's words; whether more events may wait than one turn takes; and whether it ran at
    all (another integrator was at it)."""

    leaves: int = 0
    signed: bool = False
    introduced: bool = False
    alert: str | None = None
    why: str | None = None
    more: bool = False
    ran: bool = True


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
    tiles: Tiles  # over all of them, or over none before its first turn
    unplaced: list[bytes]  # the bridge's hash before that turn, when no tile holds it
    trusted: Trusted | None  # None: no head was ever signed, and there is no key
    rooted: bool  # whether the first key is written down, as it is with the first head
    head: Head | None
    events: list[tuple[Mapping[str, Any], str, int]]  # each with its stream and the leaf before
    newest: int | None  # the time of the newest event leaf, these events among them


@dataclass(frozen=True)
class _Signing:
    """Whether this turn signs a head, at what time, and whether it introduces the next key."""

    time: int | None = None
    introduce: bool = False
    held: str | None = None  # why the clock holds one that would be signed


@dataclass(frozen=True)
class _Built:
    """What a turn writes, the head in it, and what the turn says once it is committed."""

    writes: list[Write]
    head: Head | None
    turn: Turn


class Integrator:
    """The log's writer, a turn at a time on the thread that runs it; any number of them, in any
    process, may race.

    `key` and `next_key` are Ed25519 seeds (`settings.log_settings`): without one the tree is built
    and nothing is signed. `exported` reads the newest head published outside the database, None
    where none was: asked on the first turn and once a minute. What it raises ends the turn, which
    signed nothing, and the next turn asks again."""

    def __init__(
        self,
        store: AuditStore,
        key: bytes | None,
        next_key: bytes | None = None,
        *,
        exported: Callable[[], str | None] = lambda: None,
    ):
        self._db = store._db
        self._key, self._next = key, next_key
        self._seeds = [seed for seed in (key, next_key) if seed is not None]
        self._exported = exported
        self._published: str | None = None
        self._read_at: float | None = None
        self._known: Head | None = None  # the newest head this process saw committed

    def turn(self, *, heartbeat: bool = False, introduce: bool = False) -> Turn:
        """One turn. `heartbeat`: a head even where there is no new leaf, if its time is later than
        the last one's. `introduce`: the next key's introduction as the last leaf, and the head over
        it signed by that key; nothing more where that key is in force already."""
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
                return self._tried(heartbeat, introduce)
            except _Lost:
                ended = Turn(ran=False)
            except _Late as late:
                ended = Turn(alert=ORDER, why=str(late))
            except LogRefused as refused:
                return Turn(alert=UNTRUSTED, why=str(refused))
        return ended

    def _read_export(self) -> None:
        now = clock.monotonic()
        if self._read_at is None or now - self._read_at >= EXPORT_READ_S:
            self._published = self._exported()
            self._read_at = now

    def _tried(self, heartbeat: bool, introduce: bool) -> Turn:
        backend = self._db
        if backend.refusal is not None:  # an older schema has no log to read
            raise backend.refusal
        if isinstance(backend, PostgresBackend):
            lock = Read(_LOCK, _alone_keys(backend.lock_key, "log"))
            with backend.unchained((lock, *_READS)) as db:
                if not db.found[0][0]["held"]:
                    return Turn(ran=False)
                state = self._state(db, db.found[1:])
                signing = self._signing(db, state, heartbeat, introduce)
                built = self._built(state, signing)
                if built.writes:
                    db.commit_with(built.writes, "")
        else:
            with backend.snapshot() as db:
                found = [db.all(read.sql, read.params) for read in _READS]
                state = self._state(db, found)
                signing = self._signing(db, state, heartbeat, introduce)
            built = self._built(state, signing)
            if built.writes:
                with backend.unchained(_GUARD) as db:
                    if db.found != [found[1], found[4]]:
                        raise _Lost
                    db.commit_with(built.writes, "")
        self._known = built.head or state.head
        return built.turn

    # -- what was read, checked ----------------------------------------------------------------

    def _state(self, db: Session, found: Sequence[Rows]) -> _State:
        """What `_READS` found, checked: `LogRefused` where the database is not to be trusted,
        `_Late` where the events do not follow the last leaf."""
        if failpoints.ENABLED:
            failpoints.hit("log.integrate.read")
        settings, newest, lasts, keys, heads, tiles, events = found
        said = {row["name"]: str(row["value"]) for row in settings}
        if LOG_ORIGIN not in said or not lasts:
            raise LogRefused(log_format.BRIDGE)
        origin, last, size = said[LOG_ORIGIN], lasts[0], newest[0]["leaf"] + 1
        hashed = entry_hash(origin, last)
        # The migration wrote the bridge and no tile: the first turn puts it in the tree.
        begun = size > 1 or bool(tiles) or bool(heads)
        stored = stored_tiles(db, size if begun else 0, tiles)
        if begun:
            proof = log_format.inclusion_proof(stored.levels, last["leaf"], size)
            log_format.verify_inclusion(last["leaf"], size, hashed, proof, stored.root())
        trusted = self._trusted(origin, said.get(LOG_ROOT), keys)
        head = self._checked_head(trusted, heads, stored)
        if (head is None) != (LOG_ROOT not in said):  # one write makes both
            raise LogRefused(log_format.KEYS)
        walk = Walk.after(last)
        opened = last["leaf"] == 0  # the bridge is no event leaf: a head's time passes it over
        try:
            orgs = [stream_of(event) for event in events]
            walk.streams = streams_before(db, set(orgs), size)
            placed = [
                (event, org, walk.follow(index, event, org))
                for index, (event, org) in enumerate(zip(events, orgs, strict=True), size)
            ]
        except LogRefused as refused:
            raise _Late(str(refused)) from None
        return _State(
            origin=origin,
            size=size,
            tiles=stored,
            unplaced=[] if begun else [hashed],
            trusted=trusted,
            rooted=LOG_ROOT in said,
            head=head,
            events=placed,
            newest=None if opened and not events else walk.time,
        )

    def _trusted(self, origin: str, root: str | None, keys: Rows) -> Trusted | None:
        if root is not None:
            return Trusted.read(origin, root, keys)
        if keys:
            raise LogRefused(log_format.KEYS)
        return None if self._key is None else Trusted.first(verifier_key(origin, self._key))

    def _checked_head(self, trusted: Trusted | None, rows: Rows, stored: Tiles) -> Head | None:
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
            if Tiles(head.size, stored.tile).root() != head.root:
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

    def _signing(self, db: Session, state: _State, heartbeat: bool, introduce: bool) -> _Signing:
        """What this turn signs: a head where there is a leaf past the last one, or a heartbeat at a
        later time; nothing with no key, nor while the clock holds. The leaves past the last head
        are checked first (`check_leaves`): nothing vouches for them."""
        if self._key is None or state.trusted is None:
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
        time = log_format.head_time(now, state.newest, previous)
        if log_format.signer_holds(time, now):
            return _Signing(held=f"a head's time would be {time - now} ms ahead of this clock")
        if not new and previous is not None and not log_format.heartbeat_allowed(time, previous):
            return _Signing()
        state.trusted.signers(self._seeds)  # the key in force is this deployment's
        if signed < state.tiles.size:  # made with no key, or while the clock held
            check_leaves(db, state.origin, state.tiles, signed)
        return _Signing(time, introduce)

    # -- what it makes of them, in memory ------------------------------------------------------

    def _built(self, state: _State, signing: _Signing) -> _Built:
        size, trusted, time = state.size, state.trusted, signing.time
        rows: list[dict[str, Any]] = []
        hashes = list(state.unplaced)
        try:
            for index, (event, org, org_prev) in enumerate(state.events, size):
                nonce = ids.token_bytes(NONCE_BYTES)
                placed = {"leaf": index, "org": org, "org_prev": org_prev, "nonce": nonce}
                rows.append({**event, **placed, "introduction": None})
                hashes.append(entry_hash(state.origin, rows[-1]))
        except LogRefused as refused:  # an event no leaf can hold
            raise _Late(str(refused)) from None
        if signing.introduce:
            assert trusted is not None and time is not None and self._next is not None
            index = size + len(rows)
            trusted = trusted.introducing(self._seeds, self._next, index + 1, time)
            note = trusted.introductions[-1].note
            rows.append({"leaf": index, "seq": None, "introduction": note})
            hashes.append(entry_hash(state.origin, rows[-1]))
        changed = state.tiles.appended(hashes)
        writes: list[Write] = []
        if rows:
            columns = ("leaf", "seq", "org", "org_prev", "nonce", "introduction")
            values = tuple(tuple(row.get(name) for name in columns) for row in rows)
            writes.append(Insert("log_leaves", columns, values))
        if changed:
            width = log_format.HASH_BYTES
            writes.append(
                Insert(
                    "log_tiles",
                    ("level", "idx", "width", "hashes"),
                    tuple((*at, len(tile) // width, tile) for at, tile in changed.items()),
                    # A partial tile's row, widened: the write of its leaves, each once, is its own.
                    "ON CONFLICT (level, idx) DO UPDATE SET width = excluded.width, "
                    "hashes = excluded.hashes",
                )
            )
        head = None
        if time is not None and trusted is not None:
            root = state.tiles.grown(len(hashes), changed).root()
            head = Head(state.origin, size + len(rows), root, time)
            note = trusted.signed(head, self._seeds)
            if failpoints.ENABLED:
                failpoints.hit("log.sign", note=note)
            said = (head.size, head.time, head.root, note)
            writes.append(Insert("log_heads", ("size", "time", "root", "note"), (said,)))
            if not state.rooted:
                first = log_format.key_text(trusted.root.keys[0])
                writes.append(Insert("settings", ("name", "value"), ((LOG_ROOT, first),)))
        turn = Turn(
            leaves=len(rows),
            signed=head is not None,
            introduced=signing.introduce,
            alert=None if signing.held is None else CLOCK,
            why=signing.held,
            more=len(state.events) == MAX_EVENTS,
        )
        if not writes:
            return _Built([], None, turn)
        if failpoints.ENABLED:
            failpoints.hit("log.integrate.write", nonces=[row.get("nonce") for row in rows])
        return _Built(writes, head, turn)
