# SPDX-License-Identifier: Apache-2.0
"""What a caller is given of the log (ADR-0039, points 2, 5 and 7; docs/spec/log.md sections 8, 9
and 10.5): a decision's receipt, made from the tiles and the newest committed head, or pending while
no head covers its leaf; the newest head, the log's keys and a consistency proof between two heads;
an organization's stream, its own leaves with their payloads; and the tiles, cut to the newest head.

Each is read in one read session of its own, as whoever may read the decision's audit record, or
the organization's, may read it: scoped to the organization the request acts for
(`tenancy.current`; open mode reads every organization's). A receipt is checked before it is served
(its inclusion in the head it names), so a tile the database lost or altered is refused here
(`LogRefused`) rather than handed on.

**Waiting for the log** (`Signal`): an answer is never held back for the log (point 5). A caller
that asks to wait (`Prefer: wait`, at most `MOST_WAIT_S`) is answered once the integrator's thread
says a turn signed a head that covers its leaf, or when the wait runs out; the request integrates
nothing itself. The server's thread (phase 2b-2) calls `Signal.notify` after each turn that signed;
until it runs, a wait runs out and the receipt is pending."""

from __future__ import annotations

import base64
import json
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from mendari import log_format
from mendari.core import tenancy
from mendari.core.audit import LOG_ORIGIN, LOG_ROOT
from mendari.core.db import Session
from mendari.core.log.heads import NEWEST_HEAD, Trusted
from mendari.core.log.tiles import LEAVES, Tiles, before_log, entry_of
from mendari.log_format import ENGINE_LOG, HASH_BYTES, TILE_HEIGHT, TILE_WIDTH, Head, LogRefused

if TYPE_CHECKING:
    from mendari.core.audit import AuditStore

MOST_WAIT_S = 5  # `Prefer: wait=<seconds>`, an integer, 1 to 5 (section 9.2)
STREAM_PAGE = 256  # leaves of a stream served at a time, unless fewer are asked for
MOST_STREAM_PAGE = 1_024
_TILE = "SELECT hashes FROM log_tiles WHERE level = ? AND idx = ?"
_SETTING = "SELECT value FROM settings WHERE name = ?"
# An event of a decision with its leaf, where it has one (`LEAVES`, from the event's side; never
# the bridge, leaf 0, whose `seq` names the chain's last event when the log was opened), and that
# `seq` (`opened`): an event at or before it is never a leaf, and has no receipt.
_EVENT = (
    "SELECT l.leaf, e.seq, l.org, l.org_prev, l.nonce, l.introduction, e.decision_id, e.event, "
    "e.payload, e.created_at, e.prev_hash, e.hash, "
    "(SELECT b.seq FROM log_leaves b WHERE b.leaf = 0) AS opened "
    "FROM decisions d JOIN audit_events e ON e.decision_id = d.id "
    "LEFT JOIN log_leaves l ON l.seq = e.seq AND l.leaf > 0 "
)
_HASH = re.compile(r"\A[0-9a-f]{64}\Z")
_TILE_PATH = re.compile(r"\A(?:x[0-9]{3}/)*[0-9]{3}(?:\.p/[1-9][0-9]{0,2})?\Z")


class Signal:
    """Told when a turn of the integrator signed a head (`notify`), for the requests that wait for
    one (`wait`). The server's integrator thread notifies it; a request only waits."""

    def __init__(self) -> None:
        self._turned = threading.Condition()
        self._count = 0

    def notify(self) -> None:
        with self._turned:
            self._count += 1
            self._turned.notify_all()

    def seen(self) -> int:
        """How many turns have signed so far: taken before a read, so that a head signed after
        it, and before the wait, is not missed (`wait`)."""
        with self._turned:
            return self._count

    def wait(self, seen: int, timeout: float) -> bool:
        """Whether a head was signed since `seen` (`seen()`), within `timeout` seconds."""
        with self._turned:
            return self._turned.wait_for(lambda: self._count != seen, timeout=max(timeout, 0.0))


@dataclass(frozen=True)
class Found:
    """A receipt as the route serves it: `full` once a head covers the leaf, else the pending
    form (without `answer`, which Mendari does not keep)."""

    full: bool
    document: dict[str, Any]


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def salt_text(salt: bytes) -> str:
    """An answer's salt as a receipt carries it: base64url with no padding."""
    return base64.urlsafe_b64encode(salt).rstrip(b"=").decode()


def receipt_url(decision_id: str) -> str:
    return f"/api/log/receipts/{decision_id}"


def _head_of(row: Mapping[str, Any] | None) -> tuple[str, Head] | None:
    if row is None:
        return None
    note = str(row["note"])
    return note, log_format.read_head(log_format.read_note(note).text, ENGINE_LOG)


def tiles_at(db: Session, size: int) -> Tiles:
    """The tree of the first `size` leaves, from the stored tiles, each read once when it is asked
    for and cut to this tree's width: the tree may already be larger than the head that asks."""

    @lru_cache(maxsize=64)
    def source(level: int, number: int) -> bytes:
        row = db.one(_TILE, (level, number))
        if row is None or not isinstance(row["hashes"], bytes):
            raise LogRefused(log_format.TILES)
        return row["hashes"]

    return Tiles(size, source)


def _scoped(org_column: str) -> tuple[str, tuple[str, ...]]:
    """The condition that keeps a read to the organization this request acts for."""
    org = tenancy.current()
    return ("1 = 1", ()) if org is None else (f"{org_column} = ?", (org,))


class Receipts:
    """The log as callers read it, over the store's database."""

    def __init__(self, store: AuditStore):
        self._store = store
        self._origin: str | None = None

    def origin(self) -> str:
        """The log's origin, as the migration that opened it wrote it: read once."""
        if self._origin is None:
            with self._store._db.session(exclusive=False) as db:
                row = db.one(_SETTING, (LOG_ORIGIN,))
            if row is None:
                raise LogRefused(log_format.ORIGIN)
            self._origin = str(row["value"])
        return self._origin

    def pending(
        self, decision_id: str, event_hash: str, salt: bytes | None = None
    ) -> dict[str, Any]:
        """A pending receipt (section 9.2): with the answer's salt only in the answer itself."""
        document: dict[str, Any] = {
            "format": log_format.RECEIPT_FORMAT,
            "status": log_format.PENDING,
            "origin": self.origin(),
            "subject": decision_id,
            "event_hash": event_hash,
        }
        if salt is not None:
            document["answer"] = {"salt": salt_text(salt)}
        document["url"] = receipt_url(decision_id)
        return document

    def find(self, decision_id: str, event: str | None = None) -> Found | None:
        """The receipt of a decision's `decision.created`, or of its event whose hash is `event`:
        None where the request's organization has no such decision or event."""
        where, params = _scoped("d.org")
        kind = "e.event = ?" if event is None else "e.hash = ?"
        wanted = log_format.DECISION_CREATED if event is None else event
        origin = self.origin()  # read once, before this read's session
        with self._store._db.session(exclusive=False) as db:
            row = db.one(
                _EVENT + f"WHERE d.id = ? AND {kind} AND {where}", (decision_id, wanted, *params)
            )
            if row is None or before_log(row["seq"], row["leaf"], row["opened"]):
                return None
            pending = Found(False, self.pending(decision_id, str(row["hash"])))
            head = _head_of(db.one(NEWEST_HEAD))
            if row["leaf"] is None or head is None or head[1].size <= row["leaf"]:
                return pending
            note, said = head
            tree = tiles_at(db, said.size)
            index = int(row["leaf"])
            entry = entry_of(origin, row)
            proof = log_format.inclusion_proof(tree.levels, index, said.size)
        log_format.verify_inclusion(index, said.size, log_format.leaf_hash(entry), proof, said.root)
        document: dict[str, Any] = {
            "format": log_format.RECEIPT_FORMAT,
            "origin": said.origin,
            "index": index,
            "leaf": _b64(entry),
            "proof": [_b64(hashed) for hashed in proof],
            "head": note,
            "event": {"payload": str(row["payload"])},
        }
        if len(json.dumps(document).encode()) > log_format.MAX_RECEIPT_BYTES:
            del document["event"]  # a receipt is at most 32 KiB: the leaf still names the event
        return Found(True, document)

    def head(self) -> str | None:
        """The newest committed head's note."""
        with self._store._db.session(exclusive=False) as db:
            found = _head_of(db.one(NEWEST_HEAD))
        return None if found is None else found[0]

    def keys(self) -> bytes | None:
        """The log's keys document (`mendari.log-keys/1`, section 7.4): its first key and every
        introduction the log holds. None before the first head."""
        with self._store._db.session(exclusive=False) as db:
            root = db.one(_SETTING, (LOG_ROOT,))
            leaves = db.all(
                "SELECT leaf, introduction FROM log_leaves WHERE seq IS NULL AND leaf > 0 "
                "ORDER BY leaf"
            )
        if root is None:
            return None
        return Trusted.read(self.origin(), str(root["value"]), leaves).document()

    def consistency(self, first: int, second: int) -> list[bytes] | None:
        """The consistency proof from the tree of `first` leaves to that of `second` (section
        6.4), each the size of a tree a head covers: None past the newest head."""
        with self._store._db.session(exclusive=False) as db:
            head = _head_of(db.one(NEWEST_HEAD))
            if head is None or not 0 < first <= second <= head[1].size:
                return None
            return log_format.consistency_proof(tiles_at(db, second).levels, first, second)

    def stream(self, org: str, start: int, limit: int) -> dict[str, Any] | None:
        """An organization's leaves from the index `start` on, `limit` of them at most, each with
        its payload and its inclusion proof in the newest head (section 10.5). None before the
        first head."""
        origin = self.origin()
        with self._store._db.session(exclusive=False) as db:
            head = _head_of(db.one(NEWEST_HEAD))
            if head is None:
                return None
            note, said = head
            rows = db.all(
                LEAVES + "WHERE l.org = ? AND l.leaf >= ? AND l.leaf < ? ORDER BY l.leaf LIMIT ?",
                (org, start, said.size, limit),
            )
            tree = tiles_at(db, said.size)
            leaves = []
            for row in rows:
                index = int(row["leaf"])
                proof = log_format.inclusion_proof(tree.levels, index, said.size)
                leaves.append(
                    {
                        "index": index,
                        "leaf": _b64(entry_of(origin, row)),
                        "payload": str(row["payload"]),
                        "proof": [_b64(hashed) for hashed in proof],
                    }
                )
        return {"org": org, "head": note, "leaves": leaves}

    def tile(self, level: int, number: int, width: int) -> bytes | None:
        """A tile's hashes, as the newest head's tree has it: None for a tile, or a width, that
        tree does not call for (a wider partial, or the full tile, stands in for no other)."""
        with self._store._db.session(exclusive=False) as db:
            head = _head_of(db.one(NEWEST_HEAD))
            if head is None or width != _width(head[1].size >> TILE_HEIGHT * level, number):
                return None
            hashes = tiles_at(db, head[1].size).tile(level, number)
        if len(hashes) != width * HASH_BYTES:
            raise LogRefused(log_format.TILES)
        return hashes

    def entries(self, number: int, width: int) -> bytes | None:
        """The whole tree's entries of a tile's leaves (section 8.1): every organization's, so
        served only to a request that reads every organization's rows (open mode)."""
        if tenancy.current() is not None:
            return None
        with self._store._db.session(exclusive=False) as db:
            head = _head_of(db.one(NEWEST_HEAD))
            if head is None or width != _width(head[1].size, number):
                return None
            first = number * TILE_WIDTH
            rows = db.all(
                LEAVES + "WHERE l.leaf >= ? AND l.leaf < ? ORDER BY l.leaf", (first, first + width)
            )
        origin = self.origin()
        return log_format.entries_bundle(entry_of(origin, row) for row in rows)

    def org_bundle(self, number: int, width: int) -> bytes | None:
        """The organization's own event leaves under the newest head, numbered from 0 in index
        order, records `256N` to `256N + 255` (section 8.2's organization bundle): only the
        organization the request acts for (`default` in open mode)."""
        org = tenancy.current() or tenancy.DEFAULT_ORG
        with self._store._db.session(exclusive=False) as db:
            head = _head_of(db.one(NEWEST_HEAD))
            if head is None:
                return None
            count = db.one(
                "SELECT COUNT(*) AS n FROM log_leaves WHERE org = ? AND leaf < ?",
                (org, head[1].size),
            )
            if count is None or width != _width(int(count["n"]), number):
                return None
            rows = db.all(
                LEAVES + "WHERE l.org = ? AND l.leaf < ? ORDER BY l.leaf LIMIT ? OFFSET ?",
                (org, head[1].size, width, number * TILE_WIDTH),
            )
        origin = self.origin()
        return log_format.org_bundle((int(row["leaf"]), entry_of(origin, row)) for row in rows)


def _width(count: int, number: int) -> int:
    """The width of tile `number` over `count` things: 0 where it holds none."""
    return max(0, min(TILE_WIDTH, count - TILE_WIDTH * number))


def tile_named(path: str) -> tuple[int, int] | None:
    """A tile's number and width from its path's `<N>[.p/<W>]` (section 8.1), only in the form
    the specification writes it; None for any other."""
    if not _TILE_PATH.match(path):
        return None
    named, _, partial = path.partition(".p/")
    number = int(named.replace("x", "").replace("/", ""))
    width = int(partial) if partial else TILE_WIDTH
    if log_format.tile_path(0, number, width) != f"tile/0/{path}":
        return None
    return number, width


def wait_for(
    found: Callable[[], Found | None], signal: Signal, seconds: int, clock: Callable[[], float]
) -> Found | None:
    """The receipt once it is full, or as it stands when `seconds` have passed: read again each
    time `signal` says a head was signed, and once more at the end."""
    until = clock() + seconds
    while True:
        seen = signal.seen()  # before the read: a head signed during it wakes the wait at once
        held = found()
        left = until - clock()
        if held is None or held.full or left <= 0:
            return held
        signal.wait(seen, left)


def checked_hash(value: str) -> bool:
    """Whether `value` is an event's hash, in lowercase hex."""
    return _HASH.match(value) is not None
