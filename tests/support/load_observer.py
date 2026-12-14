# SPDX-License-Identifier: Apache-2.0
"""Optional probes in load_server's disposable process. No exporter or request-id join.

A single fixed-size record follows a decision through its ASGI task and AnyIO threads.
The fixture sends just the elapsed counters and closed labels back on that response,
including refusals before sign-in. Only the load driver sees this private header.
"""

from __future__ import annotations

import json
import math
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

HEADER = "x-load-timing"
POOLS = ("readers", "writers", "counters", "unchained")
PARTS = (
    "server_other",
    "guard_thread",
    "later_thread",
    "auth",
    *POOLS,
    "check",
    "transaction",
    "chain_wait",
    "chain_held",
)
STAGES = ("pre_auth", "auth", "post_auth", "admitted")
REASONS = ("other", "slots", "org_share", "connection", "row", "statement", "idle", "lock")
NS = 1_000_000_000
MAX_HEADER = 512


class Meter:
    """Charge elapsed time to the innermost operation only. The fixture's decide path
    dispatches sequentially. Overlapping dispatches or a broken nesting fail the sample."""

    def __init__(self, now: Callable[[], int]) -> None:
        self.now = now
        self.start = self.last = now()
        self.active = "server_other"
        self.ns: Counter[str] = Counter()
        self.stage, self.reason = "pre_auth", "other"
        self.auth_ns = self.guard_ns = 0
        self.valid = True
        self.lock_seen = False
        self.chain_seen = False
        self.dispatching = False

    def switch(self, name: str) -> str:
        previous, end = self.active, self.now()
        self.ns[previous] += end - self.last
        self.active, self.last = name, end
        return previous

    @contextmanager
    def section(self, name: str) -> Iterator[None]:
        previous = self.switch(name)
        before = self.ns[name]
        if name == "transaction":
            self.valid &= previous in ("server_other", "auth")
            self.lock_seen = False
        elif name in POOLS:
            self.valid &= previous == "transaction"
        elif name == "check":
            self.valid &= previous in POOLS
        else:
            self.valid &= name == "auth" and previous == "server_other"
        began = self.last
        try:
            yield
        finally:
            self.valid &= self.switch(previous) == name and self.ns[name] >= before
            if name == "auth":
                self.auth_ns += self.last - began

    def lock(self, wait: float, held: float | None) -> None:
        """The engine's chain times are inside the transaction. Count this signal once,
        never also the session counter's opening round trip or the E2 hold histogram."""
        self.valid &= self.active == "transaction" and not self.lock_seen
        self.lock_seen = True
        self.chain_seen = True
        for name, value in (("chain_wait", wait), ("chain_held", held or 0.0)):
            elapsed = round(max(0.0, value) * NS)
            self.ns[name] += elapsed
            self.ns["transaction"] -= elapsed

    def header(self) -> str:
        self.valid &= self.switch("server_other") == "server_other"
        if self.stage == "pre_auth":  # refused before the guard's thread dispatch
            self.guard_ns = self.last - self.start
        values = [self.ns[name] for name in PARTS]
        if (
            not self.valid
            or self.dispatching
            or min(values) < 0
            or sum(values) != self.last - self.start
        ):
            return "invalid"
        return json.dumps([self.stage, self.reason, self.guard_ns, self.auth_ns, *values])


def decode(header: str | None, took: float) -> dict[str, Any] | None:
    """Only fixed labels and nonnegative times fitting inside the client's full response."""
    if not header or len(header) > MAX_HEADER or not math.isfinite(took):
        return None
    try:
        record = json.loads(header)
    except ValueError:
        return None
    if not isinstance(record, list) or len(record) != 4 + len(PARTS):
        return None
    stage, reason, guard, auth, *values = record
    if stage not in STAGES or reason not in REASONS:
        return None
    if any(type(n) is not int or n < 0 for n in record[2:]):
        return None
    duration = sum(values)
    if duration > round(took * NS) or not auth <= guard <= duration:
        return None
    ms = {name: n / 1e6 for name, n in zip(PARTS, values, strict=True)}
    ms["outside"] = (round(took * NS) - duration) / 1e6
    return {
        "stage": stage,
        "reason": reason,
        "ms": ms,
        "guard_ms": guard / 1e6,
        "auth_ms": auth / 1e6,
    }


def install(
    path: str,
    patch: Callable[[Any, str, Any], None] = setattr,
    now: Callable[[], int] = time.perf_counter_ns,
) -> None:
    """Install after the connection tally, before creating the app and its pools."""
    import anyio.to_thread
    import psycopg_pool

    from mendari.core import db
    from mendari.server import auth, capacity, guard, security_log

    current: ContextVar[Meter | None] = ContextVar("load_meter", default=None)
    request = security_log.RequestLog.__call__
    run_sync = anyio.to_thread.run_sync
    admit = guard.run_in_threadpool
    authenticate = auth.Auth.check
    transaction = db.PostgresBackend._transaction
    getconn = psycopg_pool.ConnectionPool.getconn
    checked = db._checked
    lock_timed = db._lock_timed
    shed = capacity.count_shed
    event = security_log.event

    async def measured(self: Any, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"] != path or scope["method"] != "POST":
            await request(self, scope, receive, send)
            return
        meter = Meter(now)
        token = current.set(meter)

        async def answered(message: Any) -> None:
            if message["type"] == "http.response.start":
                # Every successful fresh metered decision signs in, checks out a
                # writer and takes the chain lock. A missing hook is not zero wait.
                if message["status"] == 200:
                    meter.valid &= (
                        meter.auth_ns > 0
                        and meter.ns["writers"] > 0
                        and meter.ns["check"] > 0
                        and meter.chain_seen
                    )
                header = (HEADER.encode(), meter.header().encode())
                message = {**message, "headers": [*message.get("headers", []), header]}
            await send(message)

        try:
            await request(self, scope, receive, answered)
        finally:
            current.reset(token)

    async def dispatched(func: Any, *args: Any, **kwargs: Any) -> Any:
        meter = current.get()
        if meter is None:
            return await run_sync(func, *args, **kwargs)
        queue = "guard_thread" if meter.stage == "pre_auth" else "later_thread"
        meter.valid &= not meter.dispatching
        meter.dispatching = True
        meter.valid &= meter.switch(queue) == "server_other"

        def started(*given: Any) -> Any:
            meter.valid &= meter.switch("server_other") == queue
            return func(*given)

        try:
            return await run_sync(started, *args, **kwargs)
        finally:
            meter.dispatching = False

    async def admitted(*args: Any, **kwargs: Any) -> Any:
        meter = current.get()
        try:
            refusal = await admit(*args, **kwargs)
            if meter is not None and refusal is None:
                meter.stage = "admitted"
            return refusal
        finally:
            if meter is not None:
                meter.guard_ns = now() - meter.start

    def sign_in(*args: Any, **kwargs: Any) -> Any:
        meter = current.get()
        if meter is None:
            return authenticate(*args, **kwargs)
        meter.stage = "auth"
        with meter.section("auth"):
            refusal = authenticate(*args, **kwargs)
        if refusal is None:
            meter.stage = "post_auth"
        return refusal

    @contextmanager
    def timed_transaction(*args: Any, **kwargs: Any) -> Iterator[Any]:
        meter = current.get()
        if meter is None:
            with transaction(*args, **kwargs) as session:
                yield session
            return
        with meter.section("transaction"), transaction(*args, **kwargs) as session:
            yield session

    def checkout(self: Any, *args: Any, **kwargs: Any) -> Any:
        meter = current.get()
        if meter is None:
            return getconn(self, *args, **kwargs)
        name = self.name.rsplit("-", 1)[-1]
        if name not in POOLS:
            meter.valid = False
            return getconn(self, *args, **kwargs)
        with meter.section(name):
            return getconn(self, *args, **kwargs)

    def check(connection: Any) -> None:
        meter = current.get()
        if meter is None:
            return checked(connection)
        with meter.section("check"):
            checked(connection)

    def chain(kind: str, wait_s: float, held_s: float | None) -> None:
        if (meter := current.get()) is not None:
            meter.lock(wait_s, held_s)
        lock_timed(kind, wait_s, held_s)

    def counted(reason: Any) -> None:
        if (meter := current.get()) is not None and reason in ("slots", "org_share"):
            meter.reason = reason
        shed(reason)

    def logged(name: str, **kwargs: Any) -> None:
        if name in ("store.busy", "decide.unrecorded") and (meter := current.get()) is not None:
            reason = kwargs.get("reason")
            if reason in REASONS:
                meter.reason = reason
        event(name, **kwargs)

    patch(security_log.RequestLog, "__call__", measured)
    patch(anyio.to_thread, "run_sync", dispatched)
    patch(guard, "run_in_threadpool", admitted)
    patch(auth.Auth, "check", sign_in)
    patch(db.PostgresBackend, "_transaction", timed_transaction)
    patch(psycopg_pool.ConnectionPool, "getconn", checkout)
    patch(db, "_checked", check)
    patch(db, "_lock_timed", chain)
    patch(capacity, "count_shed", counted)
    patch(security_log, "event", logged)
