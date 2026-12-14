# SPDX-License-Identifier: Apache-2.0
"""Read one bounded piece of a signed engine tree before contacting the archive.

A page starts at a cursor held by the independent archive. Every page proves its
own part of the same immutable head, even on a cold start in a later invocation.
Neither an organization name nor an event payload leaves this module as metadata.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from mendari import log_format as fmt
from mendari.core.audit import LOG_ORIGIN, LOG_ROOT, AuditStore
from mendari.core.db import Session
from mendari.core.log.heads import Trusted
from mendari.core.log.receipts import tiles_at
from mendari.core.log.tiles import LEAVES, NO_HASH, Tiles, Walk, entry_of, stream_of
from mendari.log_format import HASH_BYTES, TILE_HEIGHT, TILE_WIDTH, LogRefused

# Limit both database work and the number of existing partial bundles a page may touch.
PAGE = 4096
READ = 256
TOUCHED = 256
INTERNAL = "internal"  # bridge and key leaves
DEPLOYMENT = "deployment"  # the empty event stream
_HEAD = "SELECT size, time, root, note FROM log_heads "
_FIRST = "ORDER BY size, time LIMIT 1"
_NEXT = "WHERE size > ? OR (size = ? AND time > ?) " + _FIRST


@dataclass(frozen=True)
class Target:
    note: str
    head: fmt.Head
    trusted: Trusted
    proof: tuple[bytes, ...]

    @property
    def path(self) -> str:
        return f"heads/{self.head.size:020d}-{self.head.time:020d}"

    def follows(self, previous: Target | None) -> None:
        """The same root and key history, an extending tree and a later signed note."""
        if self.trusted.entry.start > self.head.size:
            raise LogRefused(fmt.KEYS)
        if previous is None:
            if self.proof:
                raise LogRefused(fmt.FORK)
            return
        before, after = previous.head, self.head
        if after.size < before.size or after.time < before.time or self.path == previous.path:
            raise LogRefused(fmt.ROLLED_BACK, before.size)
        old = previous.trusted.introductions
        if (
            self.trusted.root != previous.trusted.root
            or self.trusted.introductions[: len(old)] != old
        ):
            raise LogRefused(fmt.KEYS)
        fmt.verify_consistency(before.size, after.size, self.proof, before.root, after.root)


@dataclass(frozen=True)
class Stream:
    """An opaque bundle name, verified stream length, last global leaf and partial bundle hash."""

    bundle: str = ""
    count: int = 0
    last: int = 0
    tail: str = ""


@dataclass(frozen=True)
class Cursor:
    through: int = 0
    seq: int = 0
    chained: str = NO_HASH
    time: int | None = None
    newest: int | None = None
    streams: dict[str, Stream] = field(default_factory=dict)


@dataclass(frozen=True)
class Page:
    target: Target
    cursor: Cursor
    tiles: dict[str, bytes]
    records: dict[str, list[tuple[int, bytes]]]


def _select(db: Session, previous: Target | None, root: fmt.TrustEntry) -> Mapping[str, Any] | None:
    """Hold the database to the independently retained root and the exact last note."""
    meta = {
        row["name"]: row["value"]
        for row in db.all(
            "SELECT name, value FROM settings WHERE name IN (?, ?)", (LOG_ORIGIN, LOG_ROOT)
        )
    }
    if meta.get(LOG_ORIGIN) != root.origin:
        raise LogRefused(fmt.ORIGIN)
    if previous is None:
        row = db.one(_HEAD + _FIRST)
    else:
        last = previous.head
        found = db.one(_HEAD + "WHERE size = ? AND time = ?", (last.size, last.time))
        if not found or (found["note"], found["root"]) != (previous.note, last.root):
            raise LogRefused(fmt.ROLLED_BACK, last.size)
        row = db.one(_HEAD + _NEXT, (last.size, last.size, last.time))
    if row or previous or LOG_ROOT in meta:
        if meta.get(LOG_ROOT) != fmt.key_text(root.keys[0]):
            raise LogRefused(fmt.KEYS)
        if not row and not previous:
            raise LogRefused(fmt.ROLLED_BACK)
    return row


def _signed(
    db: Session, row: Mapping[str, Any], root: fmt.TrustEntry, previous: Target | None
) -> tuple[Target, Tiles]:
    size = row["size"]
    if type(size) is not int or not 1 <= size <= fmt.MAX_WHOLE:
        raise LogRefused(fmt.MALFORMED)
    leaves = db.all(
        "SELECT leaf, introduction FROM log_leaves WHERE seq IS NULL AND leaf > 0 "
        "AND leaf < ? ORDER BY leaf LIMIT ?",
        (size, fmt.MAX_INTRODUCTIONS + 1),
    )
    if len(leaves) > fmt.MAX_INTRODUCTIONS:
        raise LogRefused(fmt.TOO_LARGE)
    trusted = Trusted.read(root.origin, fmt.key_text(root.keys[0]), leaves)
    fmt.checked_keys(trusted.document(), root)
    note = row["note"]
    head = trusted.head(note)
    if (size, row["time"], row["root"]) != (head.size, head.time, head.root):
        raise LogRefused(fmt.FORK, size)
    tree = tiles_at(db, size)
    if tree.root() != head.root:
        raise LogRefused(fmt.TILES, size)
    proof = (
        ()
        if previous is None
        else tuple(fmt.consistency_proof(tree.levels, previous.head.size, size))
    )
    target = Target(note, head, trusted, proof)
    target.follows(previous)
    return target, tree


def _tiles(tree: Tiles, start: int, end: int) -> dict[str, bytes]:
    """Prove every touched tile all the way to the root, including complete ancestors.

    Only release a tile once every leaf it covers is in a checked page. Earlier pages
    of this same head may have checked a prefix of the tile.
    """
    out: dict[str, bytes] = {}
    level = 0
    covered = end
    while start < end:
        count = tree.size >> (level * TILE_HEIGHT)
        for number in range(start // TILE_WIDTH, (end - 1) // TILE_WIDTH + 1):
            hashes = tree.linked_tile(level, number)
            width = min(TILE_WIDTH, count - number * TILE_WIDTH)
            if number * TILE_WIDTH + width <= covered:
                out[fmt.tile_path(level, number, width)] = hashes
        # A complete tile that extends into the next page must still lead to the
        # signed root now. Its parent can be published only when its leaves are done.
        start, end = start // TILE_WIDTH, min(count // TILE_WIDTH, -(-end // TILE_WIDTH))
        covered //= TILE_WIDTH
        level += 1
    return out


def _page(
    db: Session,
    target: Target,
    tree: Tiles,
    cursor: Cursor,
    tag: Callable[[str], str],
    through: int | None,
) -> Page:
    origin = target.head.origin
    walk = Walk(cursor.seq, cursor.chained, cursor.time, newest=cursor.newest)
    streams = dict(cursor.streams)
    records: dict[str, list[tuple[int, bytes]]] = {}
    at = cursor.through
    end = min(at + PAGE, tree.size)
    if through is not None:
        # A surviving next receipt fixes the missing page's exact end. It
        # can shorten this read, never enlarge the page or stream limits.
        if not at < through <= end:
            raise LogRefused(fmt.FORK)
        end = through
    if at > end:
        raise LogRefused(fmt.ROLLED_BACK)
    while at < end:
        rows = db.all(
            LEAVES + "WHERE l.leaf >= ? AND l.leaf < ? ORDER BY l.leaf LIMIT ?",
            (at, end, READ),
        )
        if not rows:
            raise LogRefused(fmt.LEAF, at)
        for row in rows:
            if row["leaf"] != at:
                raise LogRefused(fmt.LEAF, at)
            event = at != 0 and row["seq"] is not None
            org = stream_of(row) if event else ""
            code = (tag(org) if org else DEPLOYMENT) if event else INTERNAL
            if code not in records and len(records) >= TOUCHED:
                end = at
                break
            old = streams.get(code, Stream())
            entry = entry_of(origin, row)
            number, offset = divmod(at, TILE_WIDTH)
            hashes = tree.tile(0, number)
            if hashes[offset * HASH_BYTES : (offset + 1) * HASH_BYTES] != fmt.leaf_hash(entry):
                raise LogRefused(fmt.TILES, at)
            if not at:
                walk = Walk.after(row)
            elif event:
                if row["org_n"] != old.count or row["org"] != org:
                    raise LogRefused(fmt.ORG_WALK, at)
                walk.streams[org] = old.last
                if walk.follow(at, row, org) != row["org_prev"]:
                    raise LogRefused(fmt.ORG_WALK, at)
            elif not any(
                i.start == at + 1 and i.note == row["introduction"]
                for i in target.trusted.introductions
            ):
                raise LogRefused(fmt.KEYS, at)
            if not event and row["org_n"] is not None:
                raise LogRefused(fmt.ORG_WALK, at)
            streams[code] = replace(old, count=old.count + 1, last=at)
            records.setdefault(code, []).append((at, entry))
            at += 1
    if through is not None and at != through:
        raise LogRefused(fmt.FORK)
    if walk.newest is not None and target.head.time < walk.newest:
        raise LogRefused(fmt.TIME, at)
    result = Cursor(at, walk.seq, walk.chained, walk.time, walk.newest, streams)
    return Page(target, result, _tiles(tree, cursor.through, at), records)


def stage(
    store: AuditStore,
    root: fmt.TrustEntry,
    previous: Target | None,
    pending: Target | None,
    cursor: Cursor,
    tag: Callable[[str], str],
    through: int | None = None,
) -> Page | None:
    """Check the next page in one snapshot. There is no storage I/O in the snapshot."""
    with store._db.snapshot() as db:
        row = _select(db, previous, root)
        if not row:
            if pending is not None:
                raise LogRefused(fmt.ROLLED_BACK)
            return None
        target, tree = _signed(db, row, root, previous)
        if pending is not None and target != pending:
            raise LogRefused(fmt.FORK)
        return _page(db, target, tree, cursor, tag, through)
