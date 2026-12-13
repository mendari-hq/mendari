# SPDX-License-Identifier: Apache-2.0
"""Opt-in entry point for the load server. Even meter-off responses confirm their routing."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch as replace


def install(
    path: str, worker: int, meter: str, patch: Callable[[Any, str, Any], None] = setattr
) -> dict[str, Any]:
    """Read actual slot state. Only an explicit fixture setting changes admission."""
    from mendari import settings
    from mendari.server import security_log
    from tests.support import e3_pressure, round_trips
    from tests.support.e3_latency_routing import ROUTE_HEADER

    counter = round_trips.installed()
    if counter is not None:
        # Use the same lock interval in the meter-off and instrumented controls.
        patch(counter, "time_pipelines", True)
    if meter == "wire":
        from tests.support import e3_latency_wire

        if counter is None:
            raise RuntimeError("the session listener must be installed before the wire meter")
        e3_latency_wire.install(path, counter, patch)
    elif meter == "on":
        from tests.support import load_observer

        load_observer.install(path, patch)
    elif meter != "off":
        raise ValueError("unknown meter")
    request = security_log.RequestLog.__call__
    threads = settings.threads()
    total = settings.max_decisions(threads)
    limits: dict[str, Any] = {
        "threads": threads,
        "total": total,
        "per_org": settings.max_decisions_per_org(total, threads),
    }
    e3_pressure.install(meter, counter, limits, patch)

    async def routed(self: Any, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"] != path or scope["method"] != "POST":
            await request(self, scope, receive, send)
            return
        work = scope["app"].state.model_work
        keyed = any(k == b"idempotency-key" for k, _ in scope["headers"])
        prime = (b"x-load-prime", b"1") in scope["headers"]

        async def answered(message: Any) -> None:
            if message["type"] == "http.response.start":
                # The guard has returned this slot. The mixed bit is monotone for the
                # process's lifetime. Read the held count only during serial priming.
                mixed = work._several
                if prime:
                    shared = work.total - work.kept if work.total else None
                    caps = [n for n in (shared, work.per_org if mixed else None) if n is not None]
                    limits.update(
                        total=work.total,
                        per_org=work.per_org,
                        mixed=mixed,
                        held=work.held(),
                        effective_share=min(caps, default=None),
                    )
                code = f"{worker}{'K' if keyed else 'U'}{int(mixed)}"
                header = (ROUTE_HEADER.encode(), code.encode())
                message = {**message, "headers": [*message.get("headers", []), header]}
            await send(message)

        await request(self, scope, receive, answered)

    patch(security_log.RequestLog, "__call__", routed)
    return limits


def main(tree: str, worker: str, meter: str, path: str, *args: str) -> None:
    # -P keeps tests/support/platform.py off sys.path. Use this driver's fixture and the
    # selected product tree. Install at the existing seam, after tally and round_trips.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(0, str(Path(tree) / "src"))
    from tests.support import load_server

    def observe(decide: str) -> dict[str, Any]:
        return install(decide, int(worker), meter)

    lightweight = args[0] == "--lightweight"
    port, database, control, authkey, log = args[1:] if lightweight else args
    with replace.object(load_server, "_observe", observe):
        load_server.serve(port, database, control, authkey, log, path, lightweight=lightweight)


if __name__ == "__main__":
    main(*sys.argv[1:])
