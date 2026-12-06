# SPDX-License-Identifier: Apache-2.0
"""The engine's own middleware is plain ASGI (`server/asgi.py`): the guard, the security headers
and the FHIR media types call the app behind them in the request's own task, never through
Starlette's `@app.middleware("http")`, which ran it in a task of its own and handed its answer
back through a stream. What that left implicit is held here: the order they stand in, an answer
streamed part by part with every header on its start, a start that names no headers, what a
request sets around its route left behind in nobody's context, and what is not HTTP passed by."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware

from mendari.core import db as core_db
from mendari.core import tenancy
from mendari.core.audit import AuditStore
from mendari.server.app import SECURITY_HEADERS, create_app
from mendari.server.asgi import Handled
from mendari.server.headers import add_security_headers
from tests.conftest import TRIAGE_DIR, message, run_async

DECIDE = "/api/agents/mendari-test/triage/decide"


def get_scope(path: str) -> dict[str, Any]:
    """A GET of `path` from this machine, as a server hands it to the app."""
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"127.0.0.1")],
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
    types and the body's limits. None of them is Starlette's per-task middleware."""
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
