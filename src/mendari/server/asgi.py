# SPDX-License-Identifier: Apache-2.0
"""The engine's own middleware as plain ASGI (`Handled`): the guard (`server/guard.py`), the
security headers (`server/headers.py`) and the FHIR media types (`server/fhir_routes.py`).

Starlette's `@app.middleware("http")` runs the app behind it in a task of its own and hands
the answer back through a stream: a request passing three of them cost about a millisecond of
CPU before its route ran. A `Handled` middleware calls the app behind it directly, in the same
task, so what it sets around the call (the organization a request acts for, what the route
kept) is what the route sees, and an answer it does not change passes through as it was sent,
streamed or not. One that refuses answers with its own response and never calls the app.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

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
