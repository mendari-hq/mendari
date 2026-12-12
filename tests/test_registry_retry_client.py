# SPDX-License-Identifier: Apache-2.0
"""People-only registry calls over a real app with synthetic transport cuts."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from uuid import UUID

import httpx
import pytest
from jsonschema import Draft202012Validator
from starlette.routing import compile_path

from mendari import retrying
from mendari.client import OPERATIONS, CallFailed, Client
from mendari.server.idempotency import ROUTES
from tests.test_registry_mount import APP, World
from tests.test_registry_retries import CASES, HEADER, KEY, REPLAY, Call, prepare, rows, verified
from tests.test_registry_review import REVIEW, REVIEW_ORG
from tests.test_registry_review import world as world


class LostReplies(httpx.BaseTransport):
    def __init__(self, world: World, call: Call, org: str) -> None:
        self.world, self.call, self.org = world, call, org
        self.sent: list[str] = []
        self.first: Any = None

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert request.method == self.call.method and request.url.path == self.call.path
        assert request.headers["cookie"] == self.call.headers["cookie"]
        assert request.headers["x-mendari-org"] == self.org
        assert "authorization" not in request.headers
        self.sent.append(request.headers[HEADER])
        if len(self.sent) == 1:
            raise httpx.ConnectError("not sent", request=request)
        transport: Any = self.world.http._transport
        response = transport.handle_request(request)
        data = response.read()
        assert response.is_success, response.text
        if len(self.sent) == 2:
            assert REPLAY not in response.headers
            self.first = response.json() if data else None
            raise httpx.ReadError("lost after commit", request=request)
        assert response.headers[REPLAY] == "true"
        if len(self.sent) == 3:

            def partial() -> Iterator[bytes]:
                if data:
                    yield data[: len(data) // 2]
                raise httpx.ReadError("lost during body", request=request)

            return httpx.Response(response.status_code, headers=response.headers, content=partial())
        assert len(self.sent) == 4
        return httpx.Response(response.status_code, headers=response.headers, content=data)


def arguments(operation: str, call: Call) -> dict[str, Any]:
    (template,) = [
        path
        for (method, path), name in OPERATIONS.items()
        if name == operation and method == call.method
    ]
    match = compile_path(template)[0].fullmatch(call.path)
    assert match is not None
    params = match.groupdict()
    if operation.endswith("_version"):
        params["agent_id"] = params.pop("namespace") + "/" + params.pop("name")
    return {**params, **(call.body or {})}


@pytest.mark.parametrize("operation", CASES)
def test_registry_client_recovers_before_after_and_mid_body(
    world: World, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retrying, "_pause", lambda _: None)
    call = prepare(world, operation, monkeypatch)
    org = REVIEW_ORG if call.path.startswith(REVIEW) else "acme"
    lost = LostReplies(world, call, org)
    before = len(world.events())
    status, expected = CASES[operation]
    with Client(
        APP, session_cookie=call.headers["cookie"], organization=org, transport=lost
    ) as client:
        answer = getattr(client, operation)(**arguments(operation, call))
    assert len(lost.sent) == 4 and set(lost.sent) == {answer.key}
    assert UUID(answer.key).version == 4
    assert answer.status == status and answer.replayed
    assert [e["event"] for e in world.events()[before:]] == expected
    assert len(rows(world)) == 1
    if status == 204:
        assert answer.body is None and answer.content == b""
    else:
        if operation == "mint_publisher_token":
            assert lost.first.pop("token").startswith("ohr_")
            assert answer.unavailable == {"token": "shown_once"}
            assert b"ohr_" not in answer.content
        assert {k: v for k, v in answer.body.items() if k != "replay"} == lost.first
    verified(world)


def test_registry_inventory_and_schema_match(world: World) -> None:
    doc = world.app.openapi()
    routes = {
        route: rule for route, rule in ROUTES.items() if route[1].startswith("/api/registry/")
    }
    assert len(routes) == len(CASES) == 13
    assert {k for k in OPERATIONS if k[1].startswith("/api/registry/")} == set(routes)
    assert {OPERATIONS[k] for k in routes} == set(CASES)
    for (method, path), rule in routes.items():
        assert rule.policy == "in_write"
        assert callable(getattr(Client, OPERATIONS[method, path]))
        operation = doc["paths"][path][method.lower()]
        assert operation["security"] == [{"session": []}]
        assert sum(p["name"] == HEADER for p in operation["parameters"]) == 1
        responses = operation["responses"]
        assert {"400", "409", "410", "422", "429", "503"} <= responses.keys()
        for code in ("409", "429", "503"):
            assert "Retry-After" in responses[code]["headers"]
        success = responses[str(rule.status)]
        assert REPLAY in success["headers"]
        if rule.status == 204:
            assert not success.get("content")
        else:
            schema = success["content"]["application/json"]["schema"]
            Draft202012Validator.check_schema(schema)
            assert "replay" in schema["properties"]
            if path == "/api/registry/tokens":
                validator = Draft202012Validator(schema)
                assert not validator.is_valid(
                    {
                        "id": "id",
                        "token": "no",
                        "replay": {"complete": False, "unavailable": {"token": "shown_once"}},
                    }
                )
    for path, operations in doc["paths"].items():
        if path.startswith("/registry/v1/"):
            assert all(
                p.get("name") != HEADER
                for op in operations.values()
                for p in op.get("parameters", [])
            )


@pytest.mark.parametrize("status", [400, 401, 403, 409, 410, 422, 429, 503])
def test_refusals_never_downgrade_to_unkeyed(status: int) -> None:
    seen = []

    def refused(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers[HEADER])
        return httpx.Response(status, json={"detail": "stop"})

    with Client(
        APP,
        session_cookie="__Host-mendari_session=" + "X" * 32,
        organization="acme",
        transport=httpx.MockTransport(refused),
    ) as client, pytest.raises(CallFailed) as error:
        client.register_site("Synthetic", key=KEY)
    assert seen == [KEY] and error.value.answer.status == status
