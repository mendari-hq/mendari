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

**The log's name** (`origin`) is read once when the app is made (`prime`), so that a pending
receipt, which every answer carries, costs the answer no read; and again with every read here (one
column more), so that a log reopened under another name (`mendari log reopen`) is named as it is.

**Waiting for the log** (`Signal`, `wait_for`): an answer is never held back for the log (point 5).
A caller that asks to wait (`Prefer: wait`, at most `MOST_WAIT_S`) is answered once the integrator's
thread says a turn saw a head that covers its leaf, or when the wait runs out; the request
integrates nothing itself, and waits on the event loop, holding no thread of the pool and no slot of
the model's work (`server/log_routes.py`). Each read it makes is optional: one the database does not
answer (`Unavailable`) or the log's rows do not hold (`LogRefused`) leaves the pending receipt."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from mendari import log_format
from mendari.core import tenancy
from mendari.core.audit import LOG_ORIGIN, LOG_ROOT
from mendari.core.db import Session
from mendari.core.log import ENGINE, Layout
from mendari.core.log.heads import NEWEST_HEAD, Trusted
from mendari.core.log.tiles import LEAVES, Tiles, before_log, entry_of
from mendari.log_format import ENGINE_LOG, HASH_BYTES, TILE_HEIGHT, TILE_WIDTH, Head, LogRefused

if TYPE_CHECKING:
    from mendari.core.audit import AuditStore

MOST_WAIT_S = 5  # `Prefer: wait=<seconds>`, an integer, 1 to 5 (section 9.2)
STREAM_PAGE = 256  # leaves of a stream served at a time, unless fewer are asked for
MOST_STREAM_PAGE = 1_024
# An organization's last event leaf under a head, by its index (organization, leaf).
_LAST_PLACE = "SELECT org_n FROM log_leaves WHERE org = ? AND leaf < ? ORDER BY leaf DESC LIMIT 1"
_SETTING = "SELECT value FROM settings WHERE name = ?"
# The log's name and its newest committed head (its columns None before the first), in one read.
_NEWEST = (
    "SELECT o.value AS log_origin, h.size, h.time, h.root, h.note FROM settings o "
    f"LEFT JOIN ({NEWEST_HEAD}) h ON 1 = 1 WHERE o.name = ?"
)
# An event of a decision with its leaf, where it has one (`LEAVES`, from the event's side; never
# the bridge, leaf 0, whose `seq` names the chain's last event when the log was opened), and that
# `seq` (`opened`): an event at or before it is never a leaf, and has no receipt.
_EVENT = (
    "SELECT l.leaf, e.seq, l.org, l.org_prev, l.nonce, l.introduction, e.decision_id, e.event, "
    "e.payload, e.created_at, e.prev_hash, e.hash, "
    "(SELECT b.seq FROM log_leaves b WHERE b.leaf = 0) AS opened, "
    "(SELECT o.value FROM settings o WHERE o.name = ?) AS log_origin "
    "FROM decisions d JOIN audit_events e ON e.decision_id = d.id "
    "LEFT JOIN log_leaves l ON l.seq = e.seq AND l.leaf > 0 "
)
_HASH = re.compile(r"\A[0-9a-f]{64}\Z")
_TILE_PATH = re.compile(r"\A(?:x[0-9]{3}/)*[0-9]{3}(?:\.p/[1-9][0-9]{0,2})?\Z")


class Signal:
    """Told when a turn of the integrator saw a newer committed head than it told of before, its own
    or another engine's (`notify`), for the requests that wait for one (`wait`, or `changed` on an
    event loop). The server's integrator thread notifies it; a request only waits."""

    def __init__(self) -> None:
        self._turned = threading.Condition()
        self._count = 0
        self._waiting: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()

    def notify(self) -> None:
        with self._turned:
            self._count += 1
            self._turned.notify_all()
            waiting = list(self._waiting)
        for loop, event in waiting:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:  # its loop has closed: nobody waits there any more
                continue

    def wake(self) -> None:
        """Wake every wait under way on an event loop (`changed`) without a newer head: the
        runner that would sign one stopped, and each wait looks again whether it is still to
        wait (`wait_for`). A thread's `wait` is woken only by a head."""
        with self._turned:
            waiting = list(self._waiting)
        for loop, event in waiting:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:  # its loop has closed: nobody waits there any more
                continue

    def seen(self) -> int:
        """How many turns have signed so far: taken before a read, so that a head signed after
        it, and before the wait, is not missed (`wait`)."""
        with self._turned:
            return self._count

    def wait(self, seen: int, timeout: float) -> bool:
        """Whether a head was signed since `seen` (`seen()`), within `timeout` seconds."""
        with self._turned:
            return self._turned.wait_for(lambda: self._count != seen, timeout=max(timeout, 0.0))

    async def changed(self, seen: int, timeout: float) -> bool:
        """`wait`, on the event loop: no thread is held while it waits."""
        waiting = (asyncio.get_running_loop(), asyncio.Event())
        with self._turned:
            if self._count != seen:
                return True
            self._waiting.add(waiting)
        try:
            await asyncio.wait_for(waiting[1].wait(), max(timeout, 0.0))
        except TimeoutError:
            pass
        finally:
            with self._turned:
                self._waiting.discard(waiting)
        return self.seen() != seen


@dataclass(frozen=True)
class Found:
    """A receipt as the route serves it: `full` once a head covers the leaf, else the pending
    form (without `answer`, which Mendari does not keep). `before_log`: the event was chained
    before this log was opened (at or before its bridge, or before `mendari log reopen`), so it
    is no leaf and has no receipt, though it is in the audit trail (`audit verify` proves it)."""

    full: bool
    document: dict[str, Any]
    before_log: bool = False


BEFORE_LOG = Found(False, {}, before_log=True)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def salt_text(salt: bytes) -> str:
    """An answer's salt as a receipt carries it: base64url with no padding."""
    return base64.urlsafe_b64encode(salt).rstrip(b"=").decode()


def receipt_url(decision_id: str) -> str:
    return f"/api/log/receipts/{decision_id}"


def _head_of(row: Mapping[str, Any] | None) -> tuple[str, Head] | None:
    if row is None or row["note"] is None:
        return None
    note = str(row["note"])
    return note, log_format.read_head(log_format.read_note(note).text, ENGINE_LOG)


def tiles_at(db: Session, size: int, *, layout: Layout = ENGINE) -> Tiles:
    """The tree of the first `size` leaves, from the stored tiles, each read once when it is asked
    for and cut to this tree's width: the tree may already be larger than the head that asks."""

    @lru_cache(maxsize=64)
    def source(level: int, number: int) -> bytes:
        row = db.one(
            f"SELECT hashes FROM {layout.tiles} WHERE level = ? AND idx = ?", (level, number)
        )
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

    def prime(self) -> None:
        """The log's name, read now, as the app is made: no answer reads it again. Nothing on a
        database whose schema this release refuses (its log is not open)."""
        if self._store._db.refusal is not None:
            return
        with self._store._db.session(exclusive=False) as db:
            self._named(db.one(_SETTING, (LOG_ORIGIN,)), "value")

    def _named(self, row: Mapping[str, Any] | None, column: str) -> str:
        """The log's name as a read found it, kept for the answers after it."""
        if row is None or row[column] is None:
            raise LogRefused(log_format.ORIGIN)
        self._origin = str(row[column])
        return self._origin

    def origin(self) -> str:
        """The log's name, as the last read here found it (`prime` first): read anew only where
        none has been."""
        if self._origin is None:
            with self._store._db.session(exclusive=False) as db:
                return self._named(db.one(_SETTING, (LOG_ORIGIN,)), "value")
        return self._origin

    def _newest(self, db: Session) -> tuple[str, tuple[str, Head] | None]:
        """The log's name and its newest committed head (None before the first), in one read."""
        row = db.one(_NEWEST, (LOG_ORIGIN,))
        return self._named(row, "log_origin"), _head_of(row)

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

    def find(
        self, decision_id: str, event: str | None = None, *, asker: str | None = None
    ) -> Found | None:
        """The receipt of a decision's `decision.created`, or of its event whose hash is `event`:
        None where the request's organization has no such decision or event, `BEFORE_LOG` for an
        event chained before this log was opened. `asker` (a caller who may not read the audit
        trail, but asked for decisions: a decide-scoped key, an EHR launch, a CDS client): only
        the `decision.created` of a decision it asked for, as the event's `requested_by` names
        it, and nothing else."""
        if asker is not None and event is not None:
            return None
        where, params = _scoped("d.org")
        kind = "e.event = ?" if event is None else "e.hash = ?"
        wanted = log_format.DECISION_CREATED if event is None else event
        with self._store._db.session(exclusive=False) as db:
            row = db.one(
                _EVENT + f"WHERE d.id = ? AND {kind} AND {where}",
                (LOG_ORIGIN, decision_id, wanted, *params),
            )
            if row is None or (asker is not None and _requested_by(row) != asker):
                return None
            origin = self._named(row, "log_origin")
            if before_log(row["seq"], row["leaf"], row["opened"]):
                return BEFORE_LOG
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

    def head(self) -> tuple[str, str] | None:
        """The log's name and its newest committed head's note: None before the first."""
        with self._store._db.session(exclusive=False) as db:
            origin, found = self._newest(db)
        return None if found is None else (origin, found[0])

    def keys(self) -> bytes | None:
        """The log's keys document (`mendari.log-keys/1`, section 7.4): its first key and every
        introduction the log holds. None before the first head."""
        with self._store._db.session(exclusive=False) as db:
            origin, _ = self._newest(db)
            root = db.one(_SETTING, (LOG_ROOT,))
            leaves = db.all(
                "SELECT leaf, introduction FROM log_leaves WHERE seq IS NULL AND leaf > 0 "
                "ORDER BY leaf"
            )
        if root is None:
            return None
        return Trusted.read(origin, str(root["value"]), leaves).document()

    def consistency(self, first: int, second: int) -> list[bytes] | None:
        """The consistency proof from the tree of `first` leaves to that of `second` (section
        6.4), each the size of a tree a head covers: None past the newest head."""
        with self._store._db.session(exclusive=False) as db:
            _, head = self._newest(db)
            if head is None or not 0 < first <= second <= head[1].size:
                return None
            return log_format.consistency_proof(tiles_at(db, second).levels, first, second)

    def stream(self, org: str, start: int, limit: int) -> dict[str, Any] | None:
        """An organization's leaves from the index `start` on, `limit` of them at most, each with
        its payload and its inclusion proof in the newest head (section 10.5). None before the
        first head."""
        with self._store._db.session(exclusive=False) as db:
            origin, head = self._newest(db)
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
            _, head = self._newest(db)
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
            origin, head = self._newest(db)
            if head is None or width != _width(head[1].size, number):
                return None
            first = number * TILE_WIDTH
            rows = db.all(
                LEAVES + "WHERE l.leaf >= ? AND l.leaf < ? ORDER BY l.leaf", (first, first + width)
            )
        return log_format.entries_bundle(entry_of(origin, row) for row in rows)

    def org_bundle(self, number: int, width: int) -> bytes | None:
        """The organization's own event leaves under the newest head, numbered from 0 in index
        order, records `256N` to `256N + 255` (section 8.2's organization bundle): only the
        organization the request acts for (`default` in open mode)."""
        org = tenancy.current() or tenancy.DEFAULT_ORG
        first = number * TILE_WIDTH
        with self._store._db.session(exclusive=False) as db:
            origin, head = self._newest(db)
            if head is None:
                return None
            # Each leaf's place in its stream (`org_n`), as the integrator wrote it: the last one
            # under the head says how many there are, and the bundle's are read by place, each in
            # a seek of the organization's index, whatever its history's length.
            last = db.one(_LAST_PLACE, (org, head[1].size))
            count = 0 if last is None else int(last["org_n"]) + 1
            if width != _width(count, number):
                return None
            rows = db.all(
                LEAVES + "WHERE l.org = ? AND l.org_n >= ? AND l.org_n < ? AND l.leaf < ? "
                "ORDER BY l.leaf",
                (org, first, first + width, head[1].size),
            )
        if [row["org_n"] for row in rows] != list(range(first, first + width)):
            raise LogRefused(log_format.TILES)  # the rows do not hold what their places say
        return log_format.org_bundle((int(row["leaf"]), entry_of(origin, row)) for row in rows)


def _requested_by(row: Mapping[str, Any]) -> str | None:
    """Who asked for the decision, as its `decision.created` payload names them."""
    try:
        said = json.loads(str(row["payload"]))
    except ValueError:
        return None
    asker = said.get("requested_by") if isinstance(said, dict) else None
    return asker if isinstance(asker, str) else None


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


async def wait_for(
    found: Callable[[], Awaitable[Found | None]],
    signal: Signal,
    seconds: int,
    clock: Callable[[], float],
    waits: Callable[[], bool] = lambda: True,
) -> Found | None:
    """The receipt once it is full, or as it stands when `seconds` have passed, or once a wait
    no longer ends in a full one here (`waits`, asked each time the wait wakes: the runner
    stopped, `Signal.wake`): read again each time `signal` says a head was seen, and once more
    at the end. It waits on the event loop."""
    until = clock() + seconds
    while True:
        seen = signal.seen()  # before the read: a head signed during it wakes the wait at once
        held = await found()
        left = until - clock()
        if held is None or held.full or left <= 0 or not waits():
            return held
        await signal.changed(seen, left)


def checked_hash(value: str) -> bool:
    """Whether `value` is an event's hash, in lowercase hex."""
    return _HASH.match(value) is not None
