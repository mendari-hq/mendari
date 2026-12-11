# SPDX-License-Identifier: Apache-2.0
"""The engine's own middleware is plain ASGI (`server/asgi.py`): the guard, the security headers
and the FHIR media types call the app behind them in the request's own task, never through
Starlette's `@app.middleware("http")`, which ran it in a task of its own and handed its answer
back through a stream. What that left implicit is held here: the order they stand in, an answer
streamed part by part with every header on its start, a start that names no headers, what a
request sets around its route left behind in nobody's context, and what is not HTTP passed by.
And when a slot for work that calls a model is given back (ADR-0029): as the route's answer
starts, not once a slow reader has taken its body; and, for a request the server cuts while its
route's thread runs, only once that thread has ended."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware

from mendari.core import db as core_db
from mendari.core import tenancy
from mendari.core.audit import AuditStore
from mendari.core.decision import Decision
from mendari.server.app import SECURITY_HEADERS, create_app
from mendari.server.asgi import Handled
from mendari.server.headers import add_security_headers
from tests.conftest import TRIAGE_DIR, message, run_async

DECIDE = "/api/agents/mendari-test/triage/decide"


def get_scope(path: str, method: str = "GET", body: bytes = b"") -> dict[str, Any]:
    """A GET of `path` from this machine (or `method` with a JSON `body`), as a server hands it
    to the app."""
    headers = [(b"host", b"127.0.0.1")]
    if body:
        headers += [(b"content-type", b"application/json"), (b"content-length", b"%d" % len(body))]
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "server": ("127.0.0.1", 80),
        "client": ("127.0.0.1", 50000),
    }


async def answer_to(app: Any, path: str) -> list[dict[str, Any]]:
    """GET `path` straight through ASGI: every message the app sent."""
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(get_scope(path), receive, send)
    return sent


def asgi_get(app: Any, path: str) -> list[dict[str, Any]]:
    """`answer_to`, run to its end."""
    return run_async(answer_to(app, path))


def headers_of(start: dict[str, Any]) -> dict[str, str]:
    return {name.decode().lower(): value.decode() for name, value in start["headers"]}


def test_the_engines_middleware_is_plain_asgi_in_its_order(tmp_path: Path) -> None:
    """Outermost first: the request log, the security headers, CORS, the guard, the FHIR media
    types, the body's limits and the idempotency keys (ADR-0037). None of them is Starlette's
    per-task middleware."""
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    stack = [
        f"Handled:{getattr(entry.kwargs['handle'], '__name__', '')}"
        if entry.cls is Handled
        else getattr(entry.cls, "__name__", "")
        for entry in app.user_middleware
    ]
    assert stack == [
        "RequestLog",
        "Handled:_security_headers",
        "Cors",
        "Handled:_guard",
        "Handled:_fhir_media_types",
        "BodyCap",
        "Idempotency",
    ]
    assert not any(entry.cls is BaseHTTPMiddleware for entry in app.user_middleware)


def test_a_streamed_answer_passes_part_by_part_with_every_header_on_its_start(
    tmp_path: Path,
) -> None:
    """The audit export streams its lines: each reaches the server as the route yields it, and
    the start of the answer carries every header the middleware sets (the security headers,
    `no-store` on the API, the request's id)."""
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    with TestClient(app) as client:
        for words in ("a refill please", "chest pain since this morning"):
            assert client.post(DECIDE, json=message(words)).status_code == 200
    sent = asgi_get(app, "/api/audit/export/fhir")
    start, *bodies = sent
    assert start["type"] == "http.response.start" and start["status"] == 200
    headers = headers_of(start)
    for name, value in SECURITY_HEADERS.items():
        assert headers[name.lower()] == value, name
    assert headers["cache-control"] == "no-store"
    assert headers["content-type"].startswith("application/fhir+ndjson")
    assert headers["x-request-id"]
    assert all(body["type"] == "http.response.body" for body in bodies)
    parts = [body["body"] for body in bodies if body["body"]]
    assert len(parts) > 2  # one line at a time, not the answer gathered whole
    assert [body.get("more_body", False) for body in bodies][-1] is False
    lines = b"".join(parts).decode().splitlines()
    assert len(lines) == len(parts)
    assert {json.loads(line)["resourceType"] for line in lines} <= {"AuditEvent", "Provenance"}


def test_what_a_request_sets_around_its_route_is_left_in_nobodys_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route runs in the request's own task now, inside what the guard sets around it (the
    record of what it keeps, the organization it acts for): the route sees them, and the caller
    of the app, in the same task, sees none of them once the request is answered."""
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    seen: list[Any] = []
    get = AuditStore.get

    def watched(self: AuditStore, *args: Any, **kwargs: Any) -> Any:
        seen.append(core_db._KEPT.get())
        return get(self, *args, **kwargs)

    monkeypatch.setattr(AuditStore, "get", watched)

    async def twice() -> list[Any]:
        left = []
        for _ in range(2):
            start, *_ = await answer_to(app, "/api/audit/nope")
            assert start["status"] == 404
            left.append((core_db._KEPT.get(), tenancy.current(), tenancy.requester()))
        return left

    assert run_async(twice()) == [(None, None, None), (None, None, None)]
    assert len(seen) == 2 and all(isinstance(kept, core_db.Kept) for kept in seen)
    assert seen[0] is not seen[1]  # each request keeps its own record


def test_an_answer_whose_start_names_no_headers_gets_every_one() -> None:
    """ASGI lets an app start its answer with no `headers` at all: the security headers are set
    on it all the same."""

    async def bare(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "body": b"ok"})

    app = FastAPI()
    app.mount("/bare", bare)
    add_security_headers(app, csp="default-src 'none'", registry_headers=None)
    start, body = asgi_get(app, "/bare/")
    headers = headers_of(start)
    for name, value in SECURITY_HEADERS.items():
        assert headers[name.lower()] == value, name
    assert headers["content-security-policy"] == "default-src 'none'"
    assert body["body"] == b"ok"


def test_what_is_not_http_reaches_the_app_untouched() -> None:
    """The lifespan (and a websocket) goes to the app behind: the handler is never asked."""
    reached: list[str] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        reached.append(scope["type"])

    async def handle(app: Any, scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("an HTTP request's handler was asked about something else")

    middleware = Handled(inner, handle=handle)

    async def nothing() -> dict[str, Any]:
        return {}

    async def ignore(message: Any) -> None:
        return None

    for kind in ("lifespan", "websocket"):
        run_async(middleware({"type": kind}, nothing, ignore))
    assert reached == ["lifespan", "websocket"]


def one_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The triage fixture served with one slot for work that calls a model, once warm."""
    monkeypatch.setenv("MENDARI_THREADS", "10")
    monkeypatch.setenv("MENDARI_MAX_DECISIONS", "1")
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    with TestClient(app) as client:
        assert client.post(DECIDE, json=message("warm")).status_code == 200
    assert app.state.model_work.held() == 0
    return app


def test_a_slot_is_given_back_as_the_answer_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route has answered once its answer starts: its slot is free then, before the body is
    sent, so a caller that stops reading the body holds no slot while the server waits to write
    it."""
    app = one_slot(tmp_path, monkeypatch)
    held: dict[str, int] = {}
    decide = Decision.decide

    def watched(self: Decision, *args: Any, **kwargs: Any) -> Any:
        held["route"] = app.state.model_work.held()
        return decide(self, *args, **kwargs)

    monkeypatch.setattr(Decision, "decide", watched)
    body = json.dumps(message("a refill please")).encode()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(sent: dict[str, Any]) -> None:
        held.setdefault(sent["type"], app.state.model_work.held())

    run_async(app(get_scope(DECIDE, "POST", body), receive, send))
    assert held == {"route": 1, "http.response.start": 0, "http.response.body": 0}


def test_a_request_cut_while_its_thread_runs_ends_with_its_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server cancels a request whose decision's thread is still running (uvicorn, at the
    end of a stop's drain): the request ends only once the thread has, keeping its slot until
    then, and the route answers nothing (the server answers a cut request), as when Starlette's
    task group waited for it."""
    app = one_slot(tmp_path, monkeypatch)
    started, release = threading.Event(), threading.Event()
    decide = Decision.decide

    def stalled(self: Decision, *args: Any, **kwargs: Any) -> Any:
        started.set()
        assert release.wait(30)
        return decide(self, *args, **kwargs)

    monkeypatch.setattr(Decision, "decide", stalled)
    body = json.dumps(message("a refill please")).encode()
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def cut() -> tuple[bool, int, int]:
        request = asyncio.ensure_future(app(get_scope(DECIDE, "POST", body), receive, send))
        while not started.is_set():
            await asyncio.sleep(0.01)
        request.cancel()
        await asyncio.sleep(0.2)
        waiting, held_while = not request.done(), app.state.model_work.held()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        return waiting, held_while, app.state.model_work.held()

    try:
        waiting, held_while, held_after = run_async(cut())
    finally:
        release.set()
    assert (waiting, held_while, held_after) == (True, 1, 0)
    assert sent == []


def test_a_body_trickled_past_its_bound_is_a_408_and_holds_no_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request's body arrives within its bound (`guard.body_within_s`: the decision deadline,
    120 s by default, or the body limit at 256 KiB/s if that is longer), or is a `408`: a client
    that sends a byte a little inside each read cannot hold the slot it took for work that calls
    a model. On the engine's clock moved by hand, a byte every 30 s: once the 4th has come
    (120 s), no further part is asked for, the decision is never made and the slot is given
    back."""
    from datetime import UTC, datetime

    from mendari.core import clock

    app = one_slot(tmp_path, monkeypatch)
    body = json.dumps(message("a refill please")).encode()
    now = [0.0]
    received: list[int] = []
    answered: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        now[0] += 30.0
        received.append(1)
        part = body[len(received) - 1 : len(received)]
        return {"type": "http.request", "body": part, "more_body": len(received) < len(body)}

    async def send(sent: dict[str, Any]) -> None:
        answered.append(sent)

    with clock.override(utc=lambda: datetime.now(UTC), monotonic=lambda: now[0], process_wide=True):
        run_async(app(get_scope(DECIDE, "POST", body), receive, send))
    assert answered[0]["status"] == 408
    assert len(received) == 4
    assert app.state.model_work.held() == 0


def test_a_body_that_stops_arriving_is_a_408_at_its_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client that sends part of a body, then nothing, is answered once the bound has passed
    (here made 0.2 s), not waited for while it holds its slot."""
    from mendari.server import app as app_module

    monkeypatch.setattr(app_module, "body_within_s", lambda limit: 0.2)
    app = one_slot(tmp_path, monkeypatch)
    answered: list[dict[str, Any]] = []
    first = [True]

    async def receive() -> dict[str, Any]:
        if first[0]:
            first[0] = False
            return {"type": "http.request", "body": b"{", "more_body": True}
        await asyncio.Event().wait()  # never more
        raise AssertionError

    async def send(sent: dict[str, Any]) -> None:
        answered.append(sent)

    async def run() -> None:
        await asyncio.wait_for(app(get_scope(DECIDE, "POST", b"{}"), receive, send), timeout=10)

    run_async(run())
    assert answered[0]["status"] == 408
    assert (b"connection", b"close") in answered[0]["headers"]  # the body's rest is never read
    assert app.state.model_work.held() == 0


def capped_app(route: Any, methods: list[str]) -> Any:
    """`route` served at `/route` behind `BodyCap` alone (64 bytes, within 1 s), its errors
    answered as Starlette does (`ExceptionMiddleware`)."""
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.routing import Route

    from mendari.server.guard import BodyCap

    return Starlette(
        routes=[Route("/route", route, methods=methods)],
        middleware=[Middleware(BodyCap, limit=64, within_s=1.0)],
    )


def test_a_stream_begun_before_its_body_is_read_ends_as_the_client_gone_not_an_error() -> None:
    """A route that streams its answer without reading its body meets the body's time in
    Starlette's wait for the client's going (ASGI 2.3, as uvicorn reports it): past it, once
    the answer has begun, the body is the client gone (`http.disconnect`), never a `408` raised
    after the status was sent (a `RuntimeError`, "response already started"). On the engine's
    clock moved by hand, a byte of the body every 0.1 s."""
    from datetime import UTC, datetime

    from starlette.requests import Request
    from starlette.responses import StreamingResponse

    from mendari.core import clock

    now = [0.0]
    answered: list[dict[str, Any]] = []

    async def lines() -> Any:
        for line in range(30):
            yield f"{line}\n".encode()
            await asyncio.sleep(0.01)

    async def route(request: Request) -> StreamingResponse:
        return StreamingResponse(lines())

    async def receive() -> dict[str, Any]:
        now[0] += 0.1
        await asyncio.sleep(0)
        return {"type": "http.request", "body": b"x", "more_body": True}

    async def send(message: dict[str, Any]) -> None:
        answered.append(message)

    scope = {**get_scope("/route", "POST"), "asgi": {"version": "3.0", "spec_version": "2.3"}}
    app = capped_app(route, ["POST"])
    with clock.override(utc=lambda: datetime.now(UTC), monotonic=lambda: now[0], process_wide=True):
        run_async(asyncio.wait_for(app(scope, receive, send), timeout=10))
    assert [m["status"] for m in answered if m["type"] == "http.response.start"] == [200]
    assert now[0] < 2.0  # the client gone at the body's time (1 s), before its size (64 bytes)


def test_each_part_of_a_body_is_waited_for_in_the_route_s_own_task() -> None:
    """Each part of a body is waited for in the task that reads it (`asyncio.timeout`), not in
    a task of its own for each part (`asyncio.wait_for` on Python 3.11: a task's cost a part,
    and a part taken just as the request is cut could be lost)."""
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    tasks: list[bool] = []
    reading: list[asyncio.Task[Any] | None] = []

    async def route(request: Request) -> JSONResponse:
        reading.append(asyncio.current_task())
        return JSONResponse({"size": len(await request.body())})

    parts = [b"{", b"}"]

    async def receive() -> dict[str, Any]:
        tasks.append(asyncio.current_task() is reading[0])
        return {"type": "http.request", "body": parts.pop(0), "more_body": bool(parts)}

    answered: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        answered.append(message)

    run_async(capped_app(route, ["POST"])(get_scope("/route", "POST", b"{}"), receive, send))
    assert answered[0]["status"] == 200
    assert tasks == [True, True]
