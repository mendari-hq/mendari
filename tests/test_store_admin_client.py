# SPDX-License-Identifier: Apache-2.0
"""The public agent-store client and contract through losses at each transport boundary."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from uuid import UUID

import httpx
import pytest
from jsonschema import Draft202012Validator

from mendari import retrying
from mendari.client import OPERATIONS, CallFailed, Client
from mendari.server.idempotency import ROUTES
from tests.support.registry import HTTPS
from tests.test_store_admin_retry import (
    CASES,
    COMPLETE,
    HEADER,
    KEY,
    REPLAY,
    business,
    committed,
    prepare,
)
from tests.test_store_uploads import ORG_A, Store
from tests.test_store_uploads import world as world


@pytest.mark.parametrize("operation", CASES)
def test_store_client_retries_on_the_same_session_and_validates_both_answers(
    world: Store, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retrying, "_pause", lambda _: None)
    call = prepare(world, operation)
    before = len(business(world)["audit_events"])
    method, path, status, _ = CASES[operation]
    sent: list[str] = []
    first: list[dict[str, Any]] = []

    def transport(request: httpx.Request) -> httpx.Response:
        assert request.method == method and request.url.path == call.path
        assert request.headers["cookie"] == call.headers["cookie"]
        assert request.headers["x-mendari-org"] == ORG_A
        assert "authorization" not in request.headers
        sent.append(request.headers[HEADER])
        if len(sent) == 1:
            raise httpx.ConnectError("lost before dispatch", request=request)
        app: Any = world.client._transport
        reply = app.handle_request(request)
        data = reply.read()
        assert reply.status_code == status, reply.text
        if len(sent) == 2:
            first.append(reply.json())
            assert REPLAY not in reply.headers
            raise httpx.ReadError("lost after commit", request=request)
        assert reply.headers[REPLAY] == "true"
        if len(sent) == 3:

            def broken() -> Iterator[bytes]:
                yield data[: len(data) // 2]
                raise httpx.ReadError("lost mid-body", request=request)

            return httpx.Response(status, headers=reply.headers, content=broken())
        assert len(sent) == 4
        return httpx.Response(status, headers=reply.headers, content=data)

    with Client(
        HTTPS,
        session_cookie=call.headers["cookie"],
        organization=ORG_A,
        transport=httpx.MockTransport(transport),
    ) as client:
        reply = getattr(client, operation)(**call.params, **(call.body or {}))
    assert sent == [reply.key] * 4 and UUID(reply.key).version == 4
    assert reply.status == status and reply.replayed and not reply.unavailable
    assert reply.body == {**first[0], "replay": COMPLETE}
    committed(world, before, operation)

    server: Any = world.client.app
    assert ROUTES[method, path].policy == "in_write" and OPERATIONS[method, path] == operation
    op = server.openapi()["paths"][path][method.lower()]
    assert op["security"] == [{"session": []}]
    for header in (HEADER, "X-Mendari-Principal", "X-Mendari-Org"):
        assert sum(p["name"] == header for p in op["parameters"]) == 1
    responses = op["responses"]
    assert {"400", "401", "403", "409", "410", "422", "429", "503"} <= responses.keys()
    for code in ("409", "429", "503"):
        assert "Retry-After" in responses[code]["headers"]
    success = responses[str(status)]
    assert REPLAY in success["headers"]
    schema = success["content"]["application/json"]["schema"]
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    validator.validate(first[0])
    validator.validate(reply.body)
    assert not validator.is_valid({**reply.body, "private": "not a public field"})
    assert not validator.is_valid({**reply.body, "replay": {"complete": False}})


def test_store_client_requires_a_session_and_safe_identifiers() -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("an invalid caller or path reached the transport")

    transport = httpx.MockTransport(unexpected)
    cookie = "__Host-mendari_session=" + "X" * 32
    for token in ("ohk_synthetic", None):
        with Client(HTTPS, token=token, transport=transport) as client, pytest.raises(ValueError):
            client.add_store_key("synthetic")
    with Client(HTTPS, session_cookie=cookie, organization=ORG_A, transport=transport) as client:
        for value in ("..", "a/b", "a\\b", "", "a\tb"):
            with pytest.raises(ValueError):
                client.withdraw_version(value)
        with pytest.raises(ValueError):
            client.retire_promotion("example", key="")


@pytest.mark.parametrize("status", [400, 401, 403, 409, 410, 422, 429, 503])
def test_a_terminal_store_response_does_not_trigger_an_unkeyed_fallback(status: int) -> None:
    sent: list[str] = []

    def refusal(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers[HEADER])
        return httpx.Response(status, json={"detail": "refused"})

    with (
        Client(
            HTTPS,
            session_cookie="__Host-mendari_session=" + "X" * 32,
            organization=ORG_A,
            transport=httpx.MockTransport(refusal),
        ) as client,
        pytest.raises(CallFailed) as refused,
    ):
        client.revoke_store_key("id", key=KEY)
    assert sent == [KEY] and refused.value.answer.status == status
