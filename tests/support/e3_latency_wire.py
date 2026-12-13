# SPDX-License-Identifier: Apache-2.0
"""Optional second partition of the load observer's wall clock by database caller and turn.

A chain wait or hold overlaps the opening or writing turn. Reconstitute the full transaction
before splitting it, and publish the two views separately. No SQL, ids or dynamic labels cross
the wire. Times of a pipeline include client preparation through its one Sync.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import statistics
import struct
import time
from collections import Counter
from collections.abc import Callable
from contextvars import ContextVar
from functools import lru_cache
from typing import Any

from tests.support import load_observer as spy
from tests.support.round_trips import RoundTrips, SessionTrips

_CALLERS = {
    "mendari.core.audit._machines:_Machines.api_key": "credential",
    "mendari.core.idempotency:IdempotencyKeys.look_up": "lookup",
    "mendari.core.rate_buckets:RateBuckets.rate_take": "rate",
    "mendari.core.rate_buckets:RateBuckets.rate_purge": "purge",
    "mendari.core.idempotency:IdempotencyKeys.reserve": "reservation",
    "mendari.core.audit._base:_Base.ready_to_keep": "retirement",
    "mendari.core.audit._governance:_Governance.active_approval": "approval",
    "mendari.core.audit._governance:_Governance.hold_for": "refresh",
    "mendari.core.connections:ConnectionStore.resolve": "refresh",
    "mendari.core.audit._decisions:_Decisions.record": "record",
}
SITES = (*dict.fromkeys(_CALLERS.values()), "other")
TURNS = ("entry", "statement", "finish", "write_commit", "read_transaction")
COSTS = ("pool", "check", *TURNS)
EXTRA = ("provider", "preparation", "thread_return")
TRANSACTION = ("transaction", "chain_wait", "chain_held")

# v1, stage, reason, inclusive guard/auth (us), the original disjoint clocks (ns), then
# attempts, turns and six durations (us) per site, provider attempts, extra times and CPU (us).
# Exactly 384 bytes before base64. struct.pack rejects out-of-range fields instead of clipping.
_PREFIX = f"!BBBII{len(spy.PARTS)}Q"
_HEADER = _PREFIX + "BB6I" * len(SITES) + "B4I"
_SIZE = struct.calcsize(_HEADER)


@lru_cache(maxsize=128)
def _layout(masks: bytes) -> tuple[str, tuple[tuple[str, ...], ...]]:
    """v2 follows the version with one presence byte per site. Omit only zero
    durations, so even a site with both kinds of combined turn keeps them separate."""
    if not masks:
        return _HEADER, (COSTS[:-1],) * len(SITES)
    if (
        len(masks) != len(SITES)
        or any(mask >> len(COSTS) for mask in masks)
        or not any(mask & (1 << COSTS.index("read_transaction")) for mask in masks)
    ):
        raise ValueError("invalid site masks")
    labels = tuple(tuple(k for i, k in enumerate(COSTS) if mask & (1 << i)) for mask in masks)
    return _PREFIX + "".join(f"BB{len(row)}I" for row in labels) + "B4I", labels


class Meter(spy.Meter):
    def __init__(self, now: Callable[[], int]) -> None:
        super().__init__(now)
        self.sites: dict[str, Counter[str]] = {}
        self.extra: Counter[str] = Counter()
        self.cpu_ns = self.providers = 0
        self.pending: Counter[str] = Counter()
        self.previous = (0, 0, 0)
        self.last_answer = 0.0

    def begin(self, name: str) -> None:
        self.valid &= self.switch(name) == "server_other" and name in EXTRA
        self.providers += int(name == "provider")

    def end(self, name: str) -> None:
        self.valid &= self.switch("server_other") == name
        elapsed = self.ns.pop(name, 0)
        self.extra[name] += elapsed
        self.ns["server_other"] += elapsed

    def trip(self, phase: str, sent: float, answered: float) -> None:
        """The connection check is already timed inside checkout by the base observer."""
        self.valid &= self.last_answer <= sent <= answered and phase in TURNS
        self.last_answer = answered
        self.pending["trips"] += 1
        if self.active == "check":
            self.valid &= phase == "entry"
        else:
            self.valid &= self.active == "transaction"
            self.pending[phase] += round((answered - sent) * spy.NS)

    def _totals(self) -> tuple[int, int, int]:
        pool = sum(self.ns[p] for p in spy.POOLS)
        return pool, self.ns["check"], sum(self.ns[p] for p in TRANSACTION)

    def session(self, session: SessionTrips) -> None:
        """The session listener runs after _transaction has finished, on the same thread."""
        totals = self._totals()
        pool, check, wall = (t - prev for t, prev in zip(totals, self.previous, strict=True))
        self.previous = totals
        self.valid &= (
            self.active in ("server_other", "auth")
            and self.pending["trips"] == session.round_trips
            and sum(self.pending[t] for t in TURNS) <= wall
            and min(pool, check) >= 0
        )
        site = _CALLERS.get(session.site, "other")
        row = self.sites.setdefault(site, Counter())
        row.update(self.pending)
        row.update(attempts=1, pool=pool, check=check)
        self.pending.clear()

    def header(self) -> str:
        if super().header() == "invalid" or self.pending or self.previous != self._totals():
            return "invalid"
        empty: Counter[str] = Counter()
        rows = [self.sites.get(site, empty) for site in SITES]
        masks = b""
        if any(row["read_transaction"] for row in self.sites.values()):
            masks = bytes(sum(1 << i for i, k in enumerate(COSTS) if row[k]) for row in rows)
        layout, labels = _layout(masks)
        values = [
            2 if masks else 1,
            spy.STAGES.index(self.stage),
            spy.REASONS.index(self.reason),
            self.guard_ns // 1000,
            self.auth_ns // 1000,
            *(self.ns[p] for p in spy.PARTS),
        ]
        for row, keys in zip(rows, labels, strict=True):
            values.extend([row["attempts"], row["trips"], *(row[p] // 1000 for p in keys)])
        values.extend(
            [self.providers, *(self.extra[p] // 1000 for p in EXTRA), self.cpu_ns // 1000]
        )
        try:
            raw = struct.pack(layout, *values)
            if masks:
                # Keep response sizes equal between controls and D5. Never truncate.
                raw = (raw[:1] + masks + raw[1:]).ljust(_SIZE, b"\0")
            encoded = base64.b64encode(raw)
        except struct.error:
            return "invalid"
        return encoded.decode("ascii") if len(encoded) <= spy.MAX_HEADER else "invalid"


def decode(header: str | None, took: float) -> dict[str, Any] | None:
    if not header or len(header) > spy.MAX_HEADER or not math.isfinite(took):
        return None
    try:
        raw = base64.b64decode(header, validate=True)
        if len(raw) != _SIZE:
            return None
        masks = raw[1 : 1 + len(SITES)] if raw[0] == 2 else b""
        layout, labels = _layout(masks)
        if masks:
            raw = raw[:1] + raw[1 + len(masks) :]
            if any(raw[struct.calcsize(layout) :]):
                return None
        version, stage, reason, guard, auth, *values = struct.unpack_from(layout, raw)
        base = [spy.STAGES[stage], spy.REASONS[reason], guard * 1000, auth * 1000]
    except (ValueError, binascii.Error, struct.error, IndexError):
        return None
    if version not in (1, 2):
        return None
    clocks = values[: len(spy.PARTS)]
    data = spy.decode(json.dumps([*base, *clocks]), took)
    if data is None:
        return None
    ns = dict(zip(spy.PARTS, clocks, strict=True))
    offset = len(spy.PARTS)
    sites = {}
    used: Counter[str] = Counter()
    for site, keys in zip(SITES, labels, strict=True):
        width = 2 + len(keys)
        attempts, turns, *times = values[offset : offset + width]
        offset += width
        if not attempts:
            if turns or any(times) or (masks and keys):
                return None
            continue
        costs = dict.fromkeys(COSTS if masks else keys, 0)
        costs.update(zip(keys, times, strict=True))
        if not turns and any(costs.get(k) for k in TURNS):
            return None
        used.update(costs)
        sites[site] = {
            "attempts": attempts,
            "trips": turns,
            "ms": {k: v / 1000 for k, v in costs.items()},
        }
    providers, *other, cpu = values[offset:]
    if not providers and other[0]:
        return None
    # Floor only the compact durations. Attribute fractions of microseconds to the residual.
    pool = sum(ns[p] for p in spy.POOLS) - 1000 * used["pool"]
    check = ns["check"] - 1000 * used["check"]
    transaction = sum(ns[k] for k in TRANSACTION) - 1000 * sum(used[t] for t in TURNS)
    server = ns["server_other"] - 1000 * sum(other)
    if min(pool, check, transaction, server) < 0 or max(pool, check) >= 1000 * max(1, len(sites)):
        return None
    data["wire"] = {
        "sites": sites,
        "provider_attempts": providers,
        "worker_cpu_ms": cpu / 1000,
        "ms": {
            "server_other": server / 1e6,
            "db_other": (pool + check + transaction) / 1e6,
            **{p: data["ms"][p] for p in ("guard_thread", "later_thread", "auth", "outside")},
            **{p: v / 1000 for p, v in zip(EXTRA, other, strict=True)},
        },
    }
    return data


def install(
    path: str,
    counter: RoundTrips,
    patch: Callable[[Any, str, Any], None] = setattr,
    now: Callable[[], int] = time.perf_counter_ns,
    cpu: Callable[[], int] = time.thread_time_ns,
) -> None:
    """Install only in this disposable server, after its existing session listener."""
    import anyio.to_thread

    from mendari.core.audit._decisions import _Decisions
    from mendari.providers import http
    from mendari.server import security_log

    current: ContextVar[Meter | None] = ContextVar("load_wire", default=None)

    def fresh(clock: Callable[[], int]) -> Meter:
        meter = Meter(clock)
        current.set(meter)
        return meter

    def completed(session: SessionTrips) -> None:
        if (meter := current.get()) is not None:
            meter.session(session)

    def turned(phase: str, sent: float, answered: float) -> None:
        if (meter := current.get()) is not None:
            meter.trip(phase, sent, answered)

    counter.listen_wire(turned)
    counter.listen(completed)

    def timed(fn: Any, name: str) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            meter = current.get()
            if meter is None:
                return fn(*args, **kwargs)
            meter.begin(name)
            try:
                return fn(*args, **kwargs)
            finally:
                meter.end(name)

        return call

    original = anyio.to_thread.run_sync

    async def dispatched(fn: Any, *args: Any, **kwargs: Any) -> Any:
        meter = current.get()
        if meter is None:
            return await original(fn, *args, **kwargs)
        returned = False

        def work(*given: Any) -> Any:
            nonlocal returned
            started = cpu()
            try:
                return fn(*given)
            finally:
                meter.cpu_ns += cpu() - started
                meter.begin("thread_return")
                returned = True

        try:
            return await original(work, *args, **kwargs)
        finally:
            if returned:
                meter.end("thread_return")
            else:
                meter.valid = False

    patch(http, "_post_once", timed(http._post_once, "provider"))
    patch(_Decisions, "_prepared", timed(_Decisions._prepared, "preparation"))
    # The base observer measures dispatch until worker entry. Install inside its dispatch
    # wrapper, so the return clock runs from that same worker's exit to the await resuming.
    patch(anyio.to_thread, "run_sync", dispatched)
    patch(spy, "Meter", fresh)
    spy.install(path, patch, now)
    request = security_log.RequestLog.__call__

    async def scoped(self: Any, scope: Any, receive: Any, send: Any) -> None:
        token = current.set(None)
        try:
            await request(self, scope, receive, send)
        finally:
            current.reset(token)

    patch(security_log.RequestLog, "__call__", scoped)


def summarize(samples: list[dict[str, Any]], tail: list[dict[str, Any]]) -> dict[str, Any]:
    """Site counts on this population. Absent sites cost zero on the SAME end-to-end tail."""
    sites = {}
    for name in SITES:
        active = [s["sites"][name] for s in samples if name in s["sites"]]
        if not active:
            continue
        slow = [s["sites"][name] for s in tail if name in s["sites"]]
        sites[name] = {
            "responses": len(active),
            "attempts": sum(s["attempts"] for s in active),
            "trips": sum(s["trips"] for s in active),
            "tail_responses": len(slow),
            "tail_mean_ms": {
                k: round(sum(s["ms"].get(k, 0) for s in slow) / len(tail), 4) for k in COSTS
            },
        }
    return {
        "sites": sites,
        "provider_attempts": sum(s["provider_attempts"] for s in samples),
        "tail_worker_cpu_mean_ms": round(statistics.fmean(s["worker_cpu_ms"] for s in tail), 4),
        "tail_mean_ms": {
            k: round(statistics.fmean(s["ms"][k] for s in tail), 4) for k in tail[0]["ms"]
        },
    }
