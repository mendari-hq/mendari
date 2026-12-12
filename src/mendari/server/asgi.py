# SPDX-License-Identifier: Apache-2.0
"""The engine's own middleware as plain ASGI (`Handled`): the guard (`server/guard.py`), the
security headers (`server/headers.py`) and the FHIR media types (`server/fhir_routes.py`).

Starlette's `@app.middleware("http")` runs the app behind it in a task of its own and hands
the answer back through a stream. A `Handled` middleware calls the app behind it directly, so
what it sets around the call (the organization a request acts for, what the route kept) is
what the route sees, and an answer it does not change passes through as it was sent, streamed
or not. One that refuses answers with its own response and never calls the app. (The guard
runs its request in one task of its own, with no stream, so that a request cut while its
thread runs ends with that thread: `server/guard.py` `to_its_threads_end`.)

What the three cost, measured on 2026-12-06 (a Mac, load 8 to 9): the CPU of one request
called straight over ASGI, in microseconds, the median of five rounds of a hundred, before and
after. Liveness, which passes the headers and the request log only, 285 and 49; the dashboard's
page 478 and 262; the review queue 1,909 and 1,672; a decision of the triage fixture 6,539 and
5,925 (its record also serialised once, `core/audit/_decisions.py`). About a quarter of a
millisecond a request, not the millisecond the survey estimated. `create_app` is unchanged (77
ms and 76).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TypeVar

import anyio.lowlevel
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Receive, Scope, Send

# What a middleware does with one HTTP request: `(app, scope, receive, send)`, `app` the one
# behind it, which it calls at most once.
Handler = Callable[[ASGIApp, Scope, Receive, Send], Awaitable[None]]


class Handled:
    """An HTTP request goes to `handle`; anything else (the lifespan, a websocket) goes to the
    app behind it untouched, as with Starlette's `@app.middleware("http")`."""

    def __init__(self, app: ASGIApp, *, handle: Handler) -> None:
        self.app = app
        self.handle = handle

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        await self.handle(self.app, scope, receive, send)


_T = TypeVar("_T")


async def on_a_thread(work: Callable[[], _T]) -> _T:
    """`work` on the thread pool, as a sync route's body runs, then a checkpoint: a request
    cancelled while the thread ran (`guard.to_its_threads_end`) ends there, before it answers,
    as a sync route's did. An async route that awaits a thread uses this, never
    `run_in_threadpool` alone."""
    done = await run_in_threadpool(work)
    await anyio.lowlevel.checkpoint()
    return done
