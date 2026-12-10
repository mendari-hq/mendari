# SPDX-License-Identifier: Apache-2.0
"""The log's leaves and the tiles over them (docs/spec/log.md sections 5, 6 and 8), as the database
holds them: a leaf made from its event and the leaves before it (`Walk`), and the tree read from its
tiles and grown by appending (`Tiles`). What does not hold raises `LogRefused`, with the
specification's code: the integrator signs nothing over it, and `audit verify` fails on it."""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, cast

from mendari import log_format
from mendari.core.db import Session
from mendari.log_format import (
    ENGINE_LOG,
    HASH_BYTES,
    TILE_HEIGHT,
    TILE_WIDTH,
    Bridge,
    EventLeaf,
    KeyLeaf,
    LogRefused,
)

NO_HASH = "0" * 64  # a chain's, before its first event
# A leaf's row with its event's, for a `WHERE` on either (`l`, `e`).
LEAVES = (
    "SELECT l.leaf, l.seq, l.org, l.org_prev, l.nonce, l.introduction, e.decision_id, e.event, "
    "e.payload, e.created_at, e.prev_hash, e.hash "
    "FROM log_leaves l LEFT JOIN audit_events e ON e.seq = l.seq "
)
PAGE = 4_096  # leaves read at a time
_TILE = "SELECT level, idx, width, hashes FROM log_tiles WHERE level = ? AND idx = ?"


# -- leaves ---------------------------------------------------------------------------------------


def stream_of(event: Mapping[str, Any]) -> str:
    """The stream an event is in (section 4): its payload's organization, empty for the
    deployment's own."""
    try:
        payload = json.loads(event["payload"])
    except (TypeError, ValueError, RecursionError):
        raise LogRefused(log_format.MALFORMED) from None
    return log_format.stream_key(ENGINE_LOG, payload, event["decision_id"])


def streams_before(db: Session, orgs: Collection[str], leaf: int) -> dict[str, int]:
    """The last leaf before `leaf` of each stream of `orgs`, 0 for one that has none."""
    if not orgs:
        return {}
    named = ", ".join("(?)" for _ in orgs)
    rows = db.all(
        f"WITH named(org) AS (VALUES {named}) SELECT org, (SELECT MAX(l.leaf) FROM log_leaves l "
        "WHERE l.org = named.org AND l.leaf < ?) AS leaf FROM named",
        (*orgs, leaf),
    )
    return {row["org"]: int(row["leaf"] or 0) for row in rows}


def _is_event(row: Mapping[str, Any]) -> bool:
    """Whether a row holds an event, each column of the kind the chain writes (SQLite keeps
    whatever it is given)."""
    texts = ("created_at", "decision_id", "event", "prev_hash", "hash")
    return isinstance(row["seq"], int) and all(isinstance(row[name], str) for name in texts)


def entry_hash(origin: str, row: Mapping[str, Any]) -> bytes:
    """The hash of the leaf a row and its event (`LEAVES`) say, or the code of what it lacks: leaf 0
    the bridge, which names the chain's last event when the log was opened, still there, or none
    (`seq` 0); a row with no `seq` a key's introduction; any other its event's."""
    index, seq = row["leaf"], row["seq"]
    leaf: Bridge | EventLeaf | KeyLeaf
    if index == 0:
        if seq == 0 and row.get("hash") is None:
            leaf = Bridge(origin, 0, "", NO_HASH)
        elif seq and _is_event(row):
            leaf = Bridge(origin, seq, row["created_at"], row["hash"])
        else:
            raise LogRefused(log_format.BRIDGE, 0)
    elif seq is None:
        if not isinstance(row["introduction"], str):
            raise LogRefused(log_format.LEAF, index)
        leaf = KeyLeaf(row["introduction"])
    else:
        org, org_prev, nonce = row["org"], row["org_prev"], row["nonce"]
        typed = isinstance(org, str) and isinstance(org_prev, int) and isinstance(nonce, bytes)
        if not typed or row["introduction"] is not None or not _is_event(row):
            raise LogRefused(log_format.LEAF, index)
        leaf = EventLeaf(
            ENGINE_LOG,
            seq,
            row["created_at"],
            org,
            row["decision_id"],
            row["event"],
            org_prev,
            row["prev_hash"],
            row["hash"],
            nonce,
        )
    return log_format.leaf_hash(log_format.encoded(leaf))


@dataclass
class Walk:
    """The chain as the leaves so far have it: the last event (its `seq`, its hash, and its time in
    milliseconds, None where the log was opened on an empty chain), and the last leaf of each stream
    (a stream it does not name has none)."""

    seq: int
    chained: str
    time: int | None
    streams: dict[str, int] = field(default_factory=dict)

    @classmethod
    def after(cls, row: Mapping[str, Any]) -> Walk:
        """From the bridge's row, or an event leaf's (`LEAVES`)."""
        time = None if row["created_at"] is None else log_format.ms(row["created_at"])
        return cls(row["seq"], row["hash"] or NO_HASH, time)

    def follow(self, index: int, event: Mapping[str, Any], org: str) -> int:
        """`event`, in the stream `org`, is the leaf at `index`: the leaf before it in its stream.
        It links to the event before it (`chain`), with a later `seq` (`order`) and a time no
        earlier (`time`), as whoever verifies the log will ask of it (section 10.4)."""
        if event["prev_hash"] != self.chained:
            raise LogRefused(log_format.CHAIN, index)
        if event["seq"] <= self.seq:
            raise LogRefused(log_format.ORDER, index)
        time = log_format.ms(event["created_at"])
        if self.time is not None and time < self.time:
            raise LogRefused(log_format.TIME, index)
        before = self.streams.get(org, 0)
        self.seq, self.chained, self.time = event["seq"], event["hash"], time
        self.streams[org] = index
        return before

    def kept(self, index: int, origin: str, row: Mapping[str, Any]) -> bytes:
        """The hash of the leaf a row (`LEAVES`) says is at `index`, where it is the one its event
        makes there, after those before it."""
        if row["leaf"] != index:
            raise LogRefused(log_format.LEAF, index)
        hashed = entry_hash(origin, row)
        if row["seq"] is not None:
            org = stream_of(row)
            if (row["org"], row["org_prev"]) != (org, self.follow(index, row, org)):
                raise LogRefused(log_format.ORG_WALK, index)
        return hashed


# -- tiles ----------------------------------------------------------------------------------------


def _split(hashes: bytes) -> list[bytes]:
    return [hashes[at : at + HASH_BYTES] for at in range(0, len(hashes), HASH_BYTES)]


class Tiles:
    """The tree of the first `size` leaves, over tiles `source` gives (by level and number, at least
    as wide as this tree's). `levels` is the tree as `mendari.log_format` reads one, each node taken
    from its tile when it is asked for: a root or a proof reads the few tiles on its way."""

    def __init__(self, size: int, source: Callable[[int, int], bytes]):
        self.size = size
        self._source = source

    def tile(self, level: int, number: int) -> bytes:
        """A tile's hashes, as wide as this tree has it."""
        width = min(TILE_WIDTH, (self.size >> TILE_HEIGHT * level) - TILE_WIDTH * number)
        return self._source(level, number)[: width * HASH_BYTES] if width > 0 else b""

    def node(self, height: int, number: int) -> bytes:
        """The root of the whole subtree of `2 ** height` leaves, the `number`th of its height."""
        level, up = divmod(height, TILE_HEIGHT)
        tile, at = divmod(number << up, TILE_WIDTH)
        under = _split(self.tile(level, tile))[at : at + (1 << up)]
        if len(under) != 1 << up:
            raise LogRefused(log_format.TILES)
        return log_format.tree_levels(under)[-1][0]

    @property
    def levels(self) -> Sequence[Sequence[bytes]]:
        return cast(Sequence[Sequence[bytes]], _Levels(self))

    def root(self) -> bytes:
        return log_format.root_at(self.levels, self.size)

    def appended(self, hashes: Sequence[bytes]) -> dict[tuple[int, int], bytes]:
        """The tiles that `hashes`, leaves after this tree's, make or widen, by level and number:
        each tile that became full is one hash more of the level above."""
        changed: dict[tuple[int, int], bytes] = {}
        level, new = 0, list(hashes)
        while new:
            first, within = divmod(self.size >> TILE_HEIGHT * level, TILE_WIDTH)
            before = _split(self.tile(level, first)) if within else []
            if len(before) != within:
                raise LogRefused(log_format.TILES)
            held = before + new
            new = []
            for at in range(0, len(held), TILE_WIDTH):
                tile = held[at : at + TILE_WIDTH]
                changed[level, first + at // TILE_WIDTH] = b"".join(tile)
                if len(tile) == TILE_WIDTH:
                    new.append(log_format.tree_levels(tile)[-1][0])
            level += 1
        return changed

    def grown(self, count: int, changed: Mapping[tuple[int, int], bytes]) -> Tiles:
        """The tree with `count` leaves more, `changed` being what they made of its tiles."""
        return Tiles(
            self.size + count,
            lambda level, number: changed.get((level, number)) or self.tile(level, number),
        )

    def check_holds(self, first: int, hashes: Sequence[bytes]) -> None:
        """These tiles hold `hashes` as the leaves from `first` on, at every level, or `tiles`."""
        made = Tiles(first, self.tile).appended(hashes)
        for (level, number), tile in made.items():
            if self.tile(level, number)[: len(tile)] != tile:
                raise LogRefused(log_format.TILES, first)


class _Levels:
    def __init__(self, tiles: Tiles):
        self.tiles = tiles

    def __getitem__(self, height: int) -> _Level:
        return _Level(self.tiles, height)


class _Level:
    def __init__(self, tiles: Tiles, height: int):
        self.tiles, self.height = tiles, height

    def __getitem__(self, number: int) -> bytes:
        return self.tiles.node(self.height, number)


def stored_tiles(db: Session, size: int, rows: Sequence[Mapping[str, Any]] = ()) -> Tiles:
    """The tree of `size` leaves as `log_tiles` holds it: `rows` are those read already, and any
    other is read from `db` when it is asked for. Each is as wide as that tree has it, or `tiles`:
    a partial tile's row is replaced by the write that widens it."""
    read = {(row["level"], row["idx"]): row for row in rows}

    @lru_cache(maxsize=64)
    def source(level: int, number: int) -> bytes:
        row = read.get((level, number)) or db.one(_TILE, (level, number))
        width = min(TILE_WIDTH, (size >> TILE_HEIGHT * level) - TILE_WIDTH * number)
        if row is None or row["width"] != width or not isinstance(row["hashes"], bytes):
            raise LogRefused(log_format.TILES)
        if len(row["hashes"]) != width * HASH_BYTES:
            raise LogRefused(log_format.TILES)
        return row["hashes"]

    return Tiles(size, source)


# -- the leaves stored, held to their events and to the tiles -------------------------------------


def check_leaves(db: Session, origin: str, stored: Tiles, first: int) -> None:
    """The leaves stored from `first` to the end of `stored` are the ones their events make, each
    after the one before and no event passed over, and the tiles hold them, or `LogRefused`. A page
    at a time."""
    at = max(first, 1)
    before = db.one(
        LEAVES + "WHERE l.seq = (SELECT MAX(seq) FROM log_leaves WHERE leaf < ?)", (at,)
    )
    if before is None:
        raise LogRefused(log_format.BRIDGE)
    hashed = entry_hash(origin, before)
    if first == 0:
        if before["leaf"] != 0:
            raise LogRefused(log_format.BRIDGE)
        stored.check_holds(0, [hashed])
    walk = Walk.after(before)
    while at < stored.size:
        rows = db.all(LEAVES + "WHERE l.leaf >= ? ORDER BY l.leaf LIMIT ?", (at, PAGE))
        if not rows:
            raise LogRefused(log_format.LEAF, at)
        orgs = {stream_of(row) for row in rows if row["hash"] is not None}
        walk.streams |= streams_before(db, orgs - walk.streams.keys(), at)
        stored.check_holds(at, [walk.kept(at + n, origin, row) for n, row in enumerate(rows)])
        at += len(rows)


def check_log(db: Session, origin: str | None, after: int | None) -> None:
    """What `audit verify` asks of the log, in its snapshot and once the chain holds: each leaf of
    an event past the `seq` `after` (None: every leaf, the bridge and the keys' among them) is its
    event's (`check_leaves`), or `LogRefused`. Events past the last leaf are the integrator's still
    to take. A schema from before the log has nothing to check."""
    if "log_leaves" not in db.relations(["log_leaves"]):
        return
    last = db.one("SELECT MAX(leaf) AS leaf FROM log_leaves")
    if origin is None or last is None or not isinstance(last["leaf"], int):
        raise LogRefused(log_format.BRIDGE)
    size = last["leaf"] + 1
    if size == 1 and db.one("SELECT 1 AS held FROM log_tiles LIMIT 1") is None:
        # Opened by the migration, and no integrator's turn since: the bridge, in no tree yet.
        bridge = db.one(LEAVES + "WHERE l.leaf = 0")
        if bridge is None:
            raise LogRefused(log_format.BRIDGE)
        entry_hash(origin, bridge)
        return
    stored = stored_tiles(db, size)
    stored.root()  # the right edge is there, as wide as the leaves make it
    first: int | None = 0
    if after is not None:
        found = db.one("SELECT MIN(leaf) AS leaf FROM log_leaves WHERE seq > ?", (after,))
        first = None if found is None else found["leaf"]
    if first is not None:
        check_leaves(db, origin, stored, first)
