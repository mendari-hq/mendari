# SPDX-License-Identifier: Apache-2.0
"""Signed-in store pulls through the public client and published response schemas."""

from __future__ import annotations

import json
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
from tests.test_hub_client import hub as hub
from tests.test_hub_routes import ACME, Adopting, counting
from tests.test_hub_routes import world as world
from tests.test_store_admin_retry import COMPLETE, HEADER, KEY, REPLAY
from tests.test_store_pull_retry import PATH, one_pull
from tests.test_store_uploads import ORG_A


def test_one_signed_in_call_through_busy_lost_and_cut_answers(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert OPERATIONS["POST", PATH] == "pull_agent"
    route = ROUTES["POST", PATH]
    assert route.policy == "keyed" and route.store_source == "hub"
    app: Any = world.client.app
    operation = app.openapi()["paths"][PATH]["post"]
    assert operation["security"] == [{"session": []}]
    for name in (HEADER, "X-Mendari-Org", "X-Mendari-Principal"):
        assert sum(p["name"] == name for p in operation["parameters"]) == 1
    responses = operation["responses"]
    assert {
        "400",
        "401",
        "403",
        "404",
        "409",
        "410",
        "413",
        "422",
        "429",
        "502",
        "503",
    } <= responses.keys()
    assert REPLAY in responses["201"]["headers"]
    assert "key_changed" in responses["409"]["content"]["application/json"]["schema"]["properties"]
    schema = responses["201"]["content"]["application/json"]["schema"]
    Draft202012Validator.check_schema(schema)
    validate = Draft202012Validator(schema)
    world.publish()
    cookie = world.as_(ORG_A, "agent_author")["cookie"]
    archives = counting(monkeypatch, "archive")
    monkeypatch.setattr(retrying, "_pause", lambda _: None)
    attempts: list[tuple[str, bytes]] = []
    originals: list[dict[str, Any]] = []

    def relay(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == PATH
        assert request.headers["cookie"] == cookie and request.headers["x-mendari-org"] == ORG_A
        assert json.loads(request.content) == {"ref": ACME, "accept_new_key": False}
        attempts.append((request.headers[HEADER], request.content))
        if len(attempts) == 1:
            raise httpx.ConnectError("before dispatch", request=request)
        if len(attempts) < 5:
            return httpx.Response((409, 429, 503)[len(attempts) - 2], headers={"Retry-After": "1"})
        server: Any = world.client._transport
        response = server.handle_request(request)
        data = response.read()
        assert response.status_code == 201, response.text
        if not originals:
            originals.append(response.json())
            one_pull(world, response)
            raise httpx.ReadError("lost after commit", request=request)
        assert response.headers[REPLAY] == "true"
        if len(attempts) == 6:

            def truncated() -> Iterator[bytes]:
                yield data[:10]
                raise httpx.ReadError("cut answer", request=request)

            return httpx.Response(201, headers=response.headers, content=truncated())
        return httpx.Response(201, headers=response.headers, content=data)

    with Client(
        HTTPS, session_cookie=cookie, organization=ORG_A, transport=httpx.MockTransport(relay)
    ) as client:
        answer = client.pull_agent(ACME)
    assert answer.status == 201 and answer.replayed and not answer.unavailable
    assert answer.key == attempts[0][0] and UUID(answer.key).version == 4
    assert len(set(attempts)) == 1 and len(attempts) == 7 and len(archives) == 1
    (original,) = originals
    assert answer.body == {**original, "replay": COMPLETE}
    validate.validate(original)
    validate.validate(answer.body)
    assert not validate.is_valid({**original, "state": "promoted"})
    assert not validate.is_valid({**original, "pulled": {}})
    assert not validate.is_valid({k: v for k, v in original.items() if k != "pulled"})


@pytest.mark.parametrize("status", [400, 403, 409, 410, 422, 502])
def test_a_refused_pull_never_loses_its_key_or_accepts_another_signer(status: int) -> None:
    sent: list[str] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers[HEADER])
        assert json.loads(request.content) == {"ref": ACME, "accept_new_key": True}
        return httpx.Response(status, json={"detail": "check the key"})

    transport = httpx.MockTransport(refuse)
    with Client(HTTPS, transport=transport) as client, pytest.raises(ValueError):
        client.pull_agent(ACME)
    with (
        Client(
            HTTPS,
            session_cookie="__Host-mendari_session=" + "X" * 32,
            organization=ORG_A,
            transport=transport,
        ) as client,
        pytest.raises(CallFailed) as stopped,
    ):
        client.pull_agent(ACME, accept_new_key=True, key=KEY)
    assert stopped.value.answer.status == status and sent == [KEY]
