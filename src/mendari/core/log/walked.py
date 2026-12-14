# SPDX-License-Identifier: Apache-2.0
"""The checkpoint of the integrator's walk (ADR-0039, point 4): what a process checked of the log at
a size, kept in one row (`log_walked`), so that a process that starts walks the log from there and
not from its leaf 0. At ten million leaves a walk from leaf 0 takes minutes, before anything is
signed, after every restart of a site and in every run of a scheduled integration.

**What it holds** is `tiles.Checked` at a size N: the last event (its `seq`, hash and time), the
newest event leaf's time, each stream's last leaf and its count of leaves, the keys' leaves and the
tree's right edge at N,
with the log's origin and N, as canonical bytes (`mendari.log-walked/1`), under an HMAC-SHA256 of a
key derived from the log's key's seed by HKDF-SHA256 with a label of its own (`LABEL`). The log's
key never signs it: a key does one job, and a head is a statement to the world, this a note to the
integrator itself.

**A process takes it** where its MAC holds under the key it holds, it names this log's origin, N is
no more than the log's size, and the stored tiles hold its right edge at N; it then walks the log
from N, as it walks from leaf 0 (`tiles.walked`). Otherwise, or with no key, it walks from leaf 0,
as it did without one. It is written with a head (one write: no round trip more), once the walk is
`CHECKED_A_TURN` leaves past the one stored, so that a process that starts walks at most about that
many leaves to a turn that signs.

**What it lets whoever writes the database, holding no key, do: nothing but cost.** They cannot make
one (the MAC), nor alter one (the MAC covers every byte, the origin among them). What they can do:

- delete it, or alter it: the next process walks from leaf 0, as before the checkpoint was;
- replay an older one of this log: its MAC holds, and it is what an honest walk held at its size M.
  It is taken only if the stored tiles hold its right edge at M, so (the hash being collision
  resistant) that edge is the walked tree's: its streams, keys and last event are that tree's, and
  every head signed after it extends that tree. The walk from M then checks every leaf after it,
  each against its event, the one before it and the stored tiles, as a walk from leaf 0 does, and
  ends with the same memory. It costs the leaves from M walked again, about 20 µs each. What lies
  left of the edge below M (full tiles, leaf rows) is not read again: an alteration there after
  the walk is `audit verify`'s to find, and a resumed process signs on over it (its heads verify
  once it is undone), where a walk from leaf 0 would raise `log.untrusted`;
- bring one from another database under the same key: its origin is not this log's (each log's own
  by default, `settings.log_origin`), or, with one origin set for both, the stored tiles do not hold
  its right edge (another log's leaves, or this one's made again after a rollback, hash otherwise:
  each leaf has a nonce of its own); one of a size past this log is not taken. Each costs a walk
  from leaf 0.

After a rotation the key the process holds is another, the MAC of the checkpoint before it does not
hold, and the next process walks from leaf 0 once, then writes its own. A keyless deployment signs
nothing and writes none: it walks from leaf 0 before its first head, as it always did."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from mendari.core.canonical import canonical
from mendari.core.db import Insert, Session
from mendari.core.log import ENGINE, REGISTRY, Layout
from mendari.core.log.tiles import Checked, Tiles, Walk, edge_from, right_edge
from mendari.log_format import TILE_HEIGHT, LogRefused, Recall

FORMAT = "mendari.log-walked/1"
# The HKDF label of the MAC's key: no other key of Mendari is derived under it.
LABEL = b"mendari.log-walked/1 mac"
READ = "SELECT walk, mac FROM log_walked WHERE one = 1"


def mac_key(seed: bytes) -> bytes:
    """The key of the checkpoint's MAC, from the log's key's seed."""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=LABEL).derive(seed)


def _mac(key: bytes, walk: bytes) -> bytes:
    return hmac.new(key, walk, hashlib.sha256).digest()


def written(origin: str, checked: Checked, key: bytes) -> Insert:
    """The write of `checked` as the checkpoint, over the one stored."""
    walk = checked.walk
    said = {
        "format": FORMAT,
        "origin": origin,
        "size": checked.size,
        "seq": walk.seq,
        "chained": walk.chained,
        "time": walk.time,
        "newest": walk.newest,
        "streams": walk.streams,
        "counts": walk.counts,
        "keys": [[leaf, note] for leaf, note in walk.keys],
        "edge": [base64.b64encode(tile).decode() for tile in right_edge(checked.tree)],
    }
    if walk.layout is REGISTRY:
        # An engine's existing checkpoint stays byte-compatible. A registry cannot resume
        # from one, even if the two logs were given the same origin and key by mistake.
        said["recalls"] = [
            [item.version, item.index, item.event_hash] for item in walk.recalls.values()
        ]
    data = canonical(said).encode()
    return Insert(
        walk.layout.walked,
        ("one", "walk", "mac"),
        ((1, data, _mac(key, data)),),
        "ON CONFLICT (one) DO UPDATE SET walk = excluded.walk, mac = excluded.mac",
    )


def resumed(
    db: Session, origin: str, stored: Tiles, key: bytes, *, layout: Layout = ENGINE
) -> Checked | None:
    """The log as the stored checkpoint has it checked, where it may be taken (the module's
    docstring); None where the walk starts from leaf 0."""
    row = db.one(f"SELECT walk, mac FROM {layout.walked} WHERE one = 1")
    if row is None or not isinstance(row["walk"], bytes) or not isinstance(row["mac"], bytes):
        return None
    if not hmac.compare_digest(_mac(key, row["walk"]), row["mac"]):
        return None
    try:
        checked = _read(json.loads(row["walk"]), origin, layout=layout)
        if checked is None or not 0 < checked.size <= stored.size:
            return None
        below = Tiles(checked.size, stored.tile)
        for level, tile in enumerate(right_edge(checked.tree)):
            if below.tile(level, checked.size >> TILE_HEIGHT * (level + 1)) != tile:
                return None
    except (LogRefused, ValueError, TypeError, KeyError):
        return None
    return checked


def _read(said: Any, origin: str, *, layout: Layout = ENGINE) -> Checked | None:
    """The memory a checkpoint's text holds, where it is of this log and in its form."""
    if not isinstance(said, Mapping) or said.get("format") != FORMAT:
        return None
    if said.get("origin") != origin:
        return None
    if ("recalls" in said) != (layout is REGISTRY):
        return None
    size, streams, keys, edge = said["size"], said["streams"], said["keys"], said["edge"]
    counts = said["counts"]
    whole = (int, type(None))
    if not (
        _count(size)
        and _count(said["seq"])
        and isinstance(said["chained"], str)
        and isinstance(said["time"], whole)
        and isinstance(said["newest"], whole)
        and isinstance(streams, Mapping)
        and all(isinstance(org, str) and _count(leaf) for org, leaf in streams.items())
        and isinstance(counts, Mapping)
        and all(isinstance(org, str) and _count(count) for org, count in counts.items())
        and isinstance(keys, list)
        and all(_key(entry) for entry in keys)
        and isinstance(edge, list)
        and all(isinstance(tile, str) for tile in edge)
    ):
        return None
    tiles = [base64.b64decode(tile, validate=True) for tile in edge]  # as wide as `edge_from` asks
    recalled: dict[str, Recall] = {}
    for version, index, digest in said.get("recalls", []):
        if not (
            isinstance(version, str)
            and version not in recalled
            and _count(index)
            and 0 < index < size
            and isinstance(digest, str)
            and len(bytes.fromhex(digest)) == 32
        ):
            return None
        recalled[version] = Recall(version, index, digest)
    walk = Walk(
        said["seq"],
        said["chained"],
        said["time"],
        said["newest"],
        dict(streams),
        [(leaf, note) for leaf, note in keys],
        dict(counts),
        layout,
        recalled,
    )
    return Checked(walk, edge_from(size, tiles))


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _key(entry: Any) -> bool:
    return (
        isinstance(entry, list)
        and len(entry) == 2
        and _count(entry[0])
        and isinstance(entry[1], str)
    )
