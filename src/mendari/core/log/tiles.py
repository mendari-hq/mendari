# SPDX-License-Identifier: Apache-2.0
"""The log's leaves and the tiles over them (docs/spec/log.md sections 5, 6 and 8), as the database
holds them: a leaf made from its event and the leaves before it (`Walk`), and the tree read from its
tiles and grown by appending (`Tiles`). What does not hold raises `LogRefused`, with the
specification's code: the integrator signs nothing over it, and `audit verify` fails on it."""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any, cast

from mendari import log_format
from mendari.core.db import Session
from mendari.core.log import ENGINE, REGISTRY, Layout
from mendari.core.log.heads import NEWEST_HEAD, Trusted
from mendari.log_format import (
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
LEAVES = ENGINE.joined
PAGE = 4_096  # leaves read at a time


# -- leaves ---------------------------------------------------------------------------------------


def before_log(seq: int, leaf: int | None, opened: int | None) -> bool:
    """Whether an event was chained before the log was opened (at or before the bridge's `seq`,
    `opened`): it is never a leaf, and has no receipt (`audit verify` proves its chain, and the
    bridge's `head_hash` names its end)."""
    return leaf is None and opened is not None and seq <= opened


def stream_of(event: Mapping[str, Any], layout: Layout = ENGINE) -> str:
    """Section 4 selects the engine's organization or the registry's namespace."""
    try:
        payload = json.loads(event["payload"])
    except (TypeError, ValueError, RecursionError):
        raise LogRefused(log_format.MALFORMED) from None
    return log_format.stream_key(layout.kind, payload, event["decision_id"])


def streams_before(db: Session, orgs: Collection[str], leaf: int) -> dict[str, int]:
    """The last leaf before `leaf` of each stream of `orgs`, 0 for one that has none, as the rows
    say: only `audit verify` from a checkpoint asks, which checks the leaves past it against what
    the rows before it say. The integrator walks the log from its leaf 0 instead (`walked`)."""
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
    texts = ("created_at", "decision_id", "event", "payload", "prev_hash", "hash")
    return isinstance(row["seq"], int) and all(isinstance(row[name], str) for name in texts)


def _none_of(row: Mapping[str, Any], names: Sequence[str]) -> bool:
    """Whether a leaf's row leaves empty the columns its kind of entry has no field for: a value
    there would be read by nothing that checks it."""
    return all(row.get(name) is None for name in names)


def entry_hash(origin: str, row: Mapping[str, Any], layout: Layout = ENGINE) -> bytes:
    """The hash of the leaf a row and its event say (`entry_of`)."""
    return log_format.leaf_hash(entry_of(origin, row, layout))


def entry_of(origin: str, row: Mapping[str, Any], layout: Layout = ENGINE) -> bytes:
    """The entry of the leaf a row and its event (`LEAVES`) say, or the code of what it lacks:
    leaf 0 the bridge, which names the chain's last event when the log was opened, still there,
    or none (`seq` 0); a row with no `seq` a key's introduction; any other its event's. A bridge
    holds no organization, walk, nonce or introduction, and a key's leaf no organization, walk or
    nonce."""
    index, seq = row["leaf"], row["seq"]
    leaf: Bridge | EventLeaf | KeyLeaf
    if index == 0:
        if not _none_of(row, ("org", "org_prev", "nonce", "introduction")):
            raise LogRefused(log_format.BRIDGE, 0)
        if seq == 0 and row.get("hash") is None:
            leaf = Bridge(origin, 0, "", NO_HASH)
        elif seq and _is_event(row):
            leaf = Bridge(origin, seq, row["created_at"], row["hash"])
        else:
            raise LogRefused(log_format.BRIDGE, 0)
    elif seq is None:
        if not isinstance(row["introduction"], str) or not _none_of(row, _EVENT_ONLY):
            raise LogRefused(log_format.LEAF, index)
        leaf = KeyLeaf(row["introduction"])
    else:
        org, org_prev, nonce = row["org"], row["org_prev"], row["nonce"]
        typed = isinstance(org, str) and isinstance(org_prev, int) and isinstance(nonce, bytes)
        if not typed or row.get("introduction") is not None or not _is_event(row):
            raise LogRefused(log_format.LEAF, index)
        leaf = EventLeaf(
            layout.kind,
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
    try:
        return log_format.encoded(leaf)
    except LogRefused as refused:
        raise LogRefused(refused.code, index) from None


# What only an event's leaf has a field for.
_EVENT_ONLY = ("org", "org_prev", "nonce")


def recall_document(origin: str, size: int, items: Sequence[log_format.Recall]) -> bytes:
    """The exact document a pull needs. Refuse an unservable head before signing it."""
    document = json.dumps(
        {
            "format": log_format.RECALLS_FORMAT,
            "origin": origin,
            "size": size,
            "recalls": [
                {"version": item.version, "index": item.index, "event_hash": item.event_hash}
                for item in items
            ],
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    if len(document) > log_format.MAX_RECALLS_BYTES:
        raise LogRefused(log_format.TOO_LARGE, size)
    return document


@dataclass
class Walk:
    """The chain as the leaves so far have it: the last event (its `seq`, its hash, and its time in
    milliseconds, None where the log was opened on an empty chain), the time of the newest event
    leaf (None while there is none: the bridge is no event leaf), the last leaf of each stream (a
    stream it does not name has none), the keys' leaves, `(index, introduction)`, in order, and how
    many leaves each stream has (`counts`: where its next leaf is in an organization bundle,
    section 8.2, written beside it as `org_n`, an index for serving that no check rests on)."""

    seq: int
    chained: str
    time: int | None
    newest: int | None = None
    streams: dict[str, int] = field(default_factory=dict)
    keys: list[tuple[int, str]] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    layout: Layout = ENGINE
    # These come only from events the walk checked, never from a mutable list in the database.
    recalls: dict[str, log_format.Recall] = field(default_factory=dict)

    @classmethod
    def after(cls, row: Mapping[str, Any], layout: Layout = ENGINE) -> Walk:
        """From the bridge's row, or an event leaf's (`LEAVES`)."""
        time = None if row["created_at"] is None else log_format.ms(row["created_at"])
        return cls(row["seq"], row["hash"] or NO_HASH, time, layout=layout)

    def copy(self) -> Walk:
        """A walk of its own, from where this one is."""
        return replace(
            self,
            streams=dict(self.streams),
            keys=list(self.keys),
            counts=dict(self.counts),
            recalls=dict(self.recalls),
        )

    def recall_hash(self, size: int, *, signing_for: str | None = None) -> bytes | None:
        """The commitment to withdrawals strictly before this head, in UTF-8 order (§10.6)."""
        if self.layout is ENGINE:
            return None
        items = [
            self.recalls[name] for name in sorted(self.recalls) if self.recalls[name].index < size
        ]
        if signing_for is not None:
            recall_document(signing_for, size, items)
        return log_format.recalls_hash(items)

    def follow(self, index: int, event: Mapping[str, Any], org: str) -> int:
        """`event`, in the stream `org`, is the leaf at `index`: the leaf before it in its stream.
        It links to the event before it (`chain`), with a later `seq` (`order`) and a time no
        earlier (`time`), as whoever verifies the log will ask of it (section 10.4), and its hash
        is its own (`event_hash`): a payload altered without it would give a leaf labels no payload
        gives."""
        if event["prev_hash"] != self.chained:
            raise LogRefused(log_format.CHAIN, index)
        if event["seq"] <= self.seq:
            raise LogRefused(log_format.ORDER, index)
        time = _ms_at(event["created_at"], index)
        if self.time is not None and time < self.time:
            raise LogRefused(log_format.TIME, index)
        made = log_format.event_hash(
            event["prev_hash"],
            event["decision_id"],
            event["event"],
            event["payload"],
            event["created_at"],
        )
        if made != event["hash"]:
            raise LogRefused(log_format.EVENT_HASH, index)
        if self.layout is REGISTRY and event["event"] == log_format.AGENT_YANKED:
            subject = event["decision_id"]
            if subject in self.recalls or not log_format._VERSION.fullmatch(subject):
                raise LogRefused(log_format.LEAF, index)
            self.recalls[subject] = log_format.Recall(subject, index, made)
        before = self.streams.get(org, 0)
        self.seq, self.chained, self.time, self.newest = event["seq"], event["hash"], time, time
        self.streams[org] = index
        self.counts[org] = self.counts.get(org, 0) + 1
        return before

    def kept(self, index: int, origin: str, row: Mapping[str, Any]) -> bytes:
        """The hash of the leaf a row (`LEAVES`) says is at `index`, where it is the one its event
        makes there, after those before it; a key's leaf is kept among the keys."""
        if row["leaf"] != index:
            raise LogRefused(log_format.LEAF, index)
        hashed = entry_hash(origin, row, self.layout)
        if row["seq"] is None:
            self.keys.append((index, row["introduction"]))
            return hashed
        org = _stream_at(row, index, self.layout)
        if (row["org"], row["org_prev"]) != (org, self.follow(index, row, org)):
            raise LogRefused(log_format.ORG_WALK, index)
        return hashed


def _ms_at(time: Any, index: int) -> int:
    if not isinstance(time, str):
        raise LogRefused(log_format.TIME, index)
    try:
        return log_format.ms(time)
    except LogRefused:
        raise LogRefused(log_format.TIME, index) from None


def _stream_at(event: Mapping[str, Any], index: int, layout: Layout = ENGINE) -> str:
    """`stream_of`, its refusal placed at the leaf `index`."""
    try:
        return stream_of(event, layout)
    except LogRefused as refused:
        raise LogRefused(refused.code, index) from None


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

    def linked_tile(self, level: int, number: int) -> bytes:
        """A complete tile must hash to its parent, even when every entry matches it.

        A root computed from the stored upper levels does not read the complete tiles
        beneath them. Check each changed level when exporting. The signed root already
        covers the partial tile at each right edge.
        """
        data = self.tile(level, number)
        width = min(TILE_WIDTH, (self.size >> TILE_HEIGHT * level) - TILE_WIDTH * number)
        if width <= 0 or len(data) != width * HASH_BYTES:
            raise LogRefused(log_format.TILES, number * TILE_WIDTH << TILE_HEIGHT * level)
        if width == TILE_WIDTH:
            digest = log_format.tree_levels(_split(data))[-1][0]
            if self.node((level + 1) * TILE_HEIGHT, number) != digest:
                raise LogRefused(log_format.TILES, number * TILE_WIDTH << TILE_HEIGHT * level)
        return data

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


def stored_tiles(
    db: Session, size: int, rows: Sequence[Mapping[str, Any]] = (), *, layout: Layout = ENGINE
) -> Tiles:
    """The tree of `size` leaves as `log_tiles` holds it: `rows` are those read already, and any
    other is read from `db` when it is asked for. Each is as wide as that tree has it, or `tiles`:
    a partial tile's row is replaced by the write that widens it."""
    read = {(row["level"], row["idx"]): row for row in rows}
    query = f"SELECT level, idx, width, hashes FROM {layout.tiles} WHERE level = ? AND idx = ?"

    @lru_cache(maxsize=64)
    def source(level: int, number: int) -> bytes:
        row = read.get((level, number)) or db.one(query, (level, number))
        width = min(TILE_WIDTH, (size >> TILE_HEIGHT * level) - TILE_WIDTH * number)
        if row is None or row["width"] != width or not isinstance(row["hashes"], bytes):
            raise LogRefused(log_format.TILES)
        if len(row["hashes"]) != width * HASH_BYTES:
            raise LogRefused(log_format.TILES)
        return row["hashes"]

    return Tiles(size, source)


def edge_of(tree: Tiles) -> Tiles:
    """The tree `tree` holds, kept in memory as its right edge alone: in each level the partial
    tile its root and whatever is appended to it read (`Tiles.root`, `Tiles.appended`). Any other
    tile asked of it is `tiles`."""
    return edge_from(tree.size, right_edge(tree))


def right_edge(tree: Tiles) -> list[bytes]:
    """The partial tile of each level of a tree's right edge, from level 0 up, as wide as the tree
    has it (empty where the level's tiles are all full)."""
    return [
        tree.tile(level, tree.size >> TILE_HEIGHT * (level + 1))
        for level in range(_levels(tree.size))
    ]


def edge_from(size: int, edge: Sequence[bytes]) -> Tiles:
    """The tree of `size` leaves whose right edge is `edge` (`right_edge`), or `tiles` where a
    tile of it is not as wide as that tree has it."""
    if len(edge) != _levels(size):
        raise LogRefused(log_format.TILES)
    for level, tile in enumerate(edge):
        width = (size >> TILE_HEIGHT * level) % TILE_WIDTH
        if len(tile) != width * HASH_BYTES:
            raise LogRefused(log_format.TILES)
    held = dict(enumerate(edge))

    def source(level: int, number: int) -> bytes:
        if level not in held or number != size >> TILE_HEIGHT * (level + 1):
            raise LogRefused(log_format.TILES)
        return held[level]

    return Tiles(size, source)


def _levels(size: int) -> int:
    """How many levels a tree of `size` leaves has tiles in."""
    level = 0
    while size >> TILE_HEIGHT * level:
        level += 1
    return level


NO_TREE = Tiles(0, lambda level, number: b"")


# -- the leaves stored, held to their events and to the tiles -------------------------------------


@dataclass(frozen=True)
class Checked:
    """A prefix of the log as it was checked, kept in memory: the walk past its last leaf, and its
    tree, as its right edge (`edge_of`). Nothing a row says later changes it."""

    walk: Walk
    tree: Tiles

    @property
    def size(self) -> int:
        return self.tree.size

    def grown(
        self, hashes: Sequence[bytes], walk: Walk
    ) -> tuple[Checked, dict[tuple[int, int], bytes]]:
        """With `hashes` more leaves, which `walk` walked, and the tiles they make or widen."""
        changed = self.tree.appended(hashes)
        return Checked(walk, edge_of(self.tree.grown(len(hashes), changed))), changed


def walked(
    db: Session,
    origin: str,
    stored: Tiles,
    size: int,
    checked: Checked | None,
    most: int,
    *,
    layout: Layout = ENGINE,
    checkpoint_leaf: int | None = None,
) -> Checked:
    """The log's first `size` leaves checked, from where `checked` ended (None: from leaf 0, the
    bridge), `most` of them at most: each is the one its event makes, after the one before and no
    event passed over, and the stored tiles hold it (where they hold any: before its first turn the
    log has none). A page at a time. A checkpoint suffix may encounter an
    organization for the first time on any page. Resolve its predecessor just
    once against the fixed start of the suffix, in the same snapshot."""
    if checked is None:
        bridge = db.one(layout.joined + "WHERE l.leaf = 0")
        if bridge is None:
            raise LogRefused(log_format.BRIDGE)
        hashed = entry_hash(origin, bridge, layout)
        start = Walk.after(bridge, layout)
        checked = _held(Checked(start, NO_TREE), [hashed], start, stored)
        most -= 1
    end = min(size, checked.size + most)
    while checked.size < end:
        at = checked.size
        rows = db.all(
            layout.joined + "WHERE l.leaf >= ? AND l.leaf < ? ORDER BY l.leaf LIMIT ?",
            (at, end, PAGE),
        )
        if not rows:
            raise LogRefused(log_format.LEAF, at)
        walk = checked.walk.copy()
        if checkpoint_leaf is not None:
            unseen = {
                row["org"]
                for row in rows
                if row["seq"] is not None
                and isinstance(row["org"], str)
                and row["org"] not in walk.streams
            }
            # A leaf's own organization and predecessor are still checked
            # against its event and the computed walk in kept() below.
            walk.streams.update(streams_before(db, unseen, checkpoint_leaf))
        hashes = [walk.kept(at + n, origin, row) for n, row in enumerate(rows)]
        checked = _held(checked, hashes, walk, stored)
    return checked


def _held(checked: Checked, hashes: Sequence[bytes], walk: Walk, stored: Tiles) -> Checked:
    """`checked` with `hashes` more, where the stored tiles hold them as this tree makes them, at
    every level, or `tiles`. A log not begun has no tile yet: nothing to hold them to."""
    grown, changed = checked.grown(hashes, walk)
    if stored.size:
        for (level, number), tile in changed.items():
            if stored.tile(level, number)[: len(tile)] != tile:
                raise LogRefused(log_format.TILES, checked.size)
    return grown


def started_at(db: Session, origin: str, stored: Tiles, first: int) -> Checked:
    """A walk from the leaf `first`, for `audit verify` from a checkpoint: the last event leaf
    before it, held to the stored tree by its inclusion proof, and the tree up to it as the
    stored tiles have it. The walk initializes each stream on the first page that needs it."""
    before = db.one(
        LEAVES + "WHERE l.seq = (SELECT MAX(seq) FROM log_leaves WHERE leaf < ?)", (first,)
    )
    if before is None or not isinstance(before["leaf"], int) or not 0 <= before["leaf"] < first:
        raise LogRefused(log_format.BRIDGE)
    hashed = entry_hash(origin, before)
    proof = log_format.inclusion_proof(stored.levels, before["leaf"], stored.size)
    log_format.verify_inclusion(before["leaf"], stored.size, hashed, proof, stored.root())
    walk = Walk.after(before)
    return Checked(walk, edge_of(Tiles(first, stored.tile)))


def check_log(db: Session, origin: str | None, root: str | None, after: int | None) -> None:
    """What `audit verify` asks of the log, in its snapshot and once the chain holds: each leaf of
    an event past the `seq` `after` (None: every leaf, the bridge and the keys' among them) is its
    event's (`walked`), and the newest head verifies by the first key (`root`) and the keys the log
    introduced since, and the tiles give its root; or `LogRefused`. Events past the last leaf are
    the integrator's still to take. A schema from before the log has nothing to check."""
    if "log_leaves" not in db.relations(["log_leaves"]):
        return
    last = db.one("SELECT MAX(leaf) AS leaf FROM log_leaves")
    if origin is None or last is None or not isinstance(last["leaf"], int):
        raise LogRefused(log_format.BRIDGE)
    size = last["leaf"] + 1
    head = db.one(NEWEST_HEAD)
    if (head is None) != (root is None):  # one write makes both
        raise LogRefused(log_format.KEYS)
    if size == 1 and db.one("SELECT 1 AS held FROM log_tiles LIMIT 1") is None:
        # Opened by the migration, and no integrator's turn since: the bridge, in no tree yet.
        bridge = db.one(LEAVES + "WHERE l.leaf = 0")
        if bridge is None or head is not None:
            raise LogRefused(log_format.BRIDGE)
        entry_hash(origin, bridge)
        return
    stored = stored_tiles(db, size)
    stored.root()  # the right edge is there, as wide as the leaves make it
    if after is None:
        keys = walked(db, origin, stored, size, None, size).walk.keys
    else:
        found = db.one("SELECT MIN(leaf) AS leaf FROM log_leaves WHERE seq > ?", (after,))
        if found is not None and found["leaf"] is not None:
            first = found["leaf"]
            walked(
                db,
                origin,
                stored,
                size,
                started_at(db, origin, stored, first),
                size,
                checkpoint_leaf=first,
            )
        keys = _keys_held(db, origin, stored)
    if head is not None and root is not None:
        trusted = Trusted.read(
            origin, root, [{"leaf": at, "introduction": note} for at, note in keys]
        )
        said = trusted.head(str(head["note"]))
        if [head[name] for name in ("size", "time", "root")] != [said.size, said.time, said.root]:
            raise LogRefused(log_format.FORK, said.size)
        if said.size > size or Tiles(said.size, stored.tile).root() != said.root:
            raise LogRefused(log_format.TILES, said.size)


def _keys_held(db: Session, origin: str, stored: Tiles) -> list[tuple[int, str]]:
    """The keys' leaves, each held to the stored tree by its inclusion proof."""
    keys = []
    for row in db.all(LEAVES + "WHERE l.seq IS NULL ORDER BY l.leaf"):
        if not isinstance(row["leaf"], int) or not 0 < row["leaf"] < stored.size:
            raise LogRefused(log_format.KEYS)
        hashed = entry_hash(origin, row)
        proof = log_format.inclusion_proof(stored.levels, row["leaf"], stored.size)
        log_format.verify_inclusion(row["leaf"], stored.size, hashed, proof, stored.root())
        keys.append((row["leaf"], row["introduction"]))
    return keys
