# SPDX-License-Identifier: Apache-2.0
"""The signed-in Python authoring calls, including a cut during a response body."""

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
from tests.test_store_admin_retry import COMPLETE, HEADER, KEY, REPLAY, business
from tests.test_store_admission_retry import CASES, admission, one_draft
from tests.test_store_uploads import ORG_A, Store
from tests.test_store_uploads import world as world


@pytest.mark.parametrize("operation", CASES)
def test_the_public_caller_resends_the_same_bytes_and_only_the_original_draft_is_answered(
    world: Store, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = admission(world, operation)
    template, source = CASES[operation]
    assert OPERATIONS["POST", template] == operation
    route = ROUTES["POST", template]
    assert route.policy == "keyed" and route.store_source == source and route.status == 201
    app: Any = world.client.app
    described = app.openapi()["paths"][template]["post"]
    assert described["security"] == [{"session": []}]
    for header in (HEADER, "X-Mendari-Org", "X-Mendari-Principal"):
        assert sum(p["name"] == header for p in described["parameters"]) == 1
    media = "application/octet-stream" if source == "upload" else "application/json"
    assert media in described["requestBody"]["content"]
    responses = described["responses"]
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
        "503",
    } <= responses.keys()
    for code in ("409", "429", "503"):
        assert "Retry-After" in responses[code]["headers"]
    assert REPLAY in responses["201"]["headers"]
    schema = responses["201"]["content"]["application/json"]["schema"]
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    before = len(business(world)["audit_events"])
    monkeypatch.setattr(retrying, "_pause", lambda _: None)
    attempts: list[tuple[str, bytes]] = []
    originals: list[dict[str, Any]] = []

    def transport(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == call.path
        assert request.headers["cookie"] == call.headers["cookie"]
        assert request.headers["x-mendari-org"] == ORG_A and "authorization" not in request.headers
        assert request.headers["content-type"] == media
        if source == "upload":
            assert request.content == call.args["archive"]
        else:
            assert json.loads(request.content) == {
                k: v for k, v in call.args.items() if k != "digest"
            }
        attempts.append((request.headers[HEADER], request.content))
        if len(attempts) == 1:
            raise httpx.ConnectError("lost before dispatch", request=request)
        if len(attempts) in (2, 3, 4):
            return httpx.Response((409, 429, 503)[len(attempts) - 2], headers={"Retry-After": "1"})
        server: Any = world.client._transport
        response = server.handle_request(request)
        data = response.read()
        assert response.status_code == 201, response.text
        if len(attempts) == 5:
            assert REPLAY not in response.headers
            originals.append(response.json())
            one_draft(world, call, before, response)
            raise httpx.ReadError("lost after commit", request=request)
        assert response.headers[REPLAY] == "true"
        if len(attempts) == 6:

            def truncated() -> Iterator[bytes]:
                yield data[:40]
                raise httpx.ReadError("cut response body", request=request)

            return httpx.Response(201, headers=response.headers, content=truncated())
        return httpx.Response(201, headers=response.headers, content=data)

    with Client(
        HTTPS,
        session_cookie=call.headers["cookie"],
        organization=ORG_A,
        transport=httpx.MockTransport(transport),
    ) as client:
        answer = getattr(client, operation)(**call.args)
    assert answer.replayed and answer.status == 201 and not answer.unavailable
    assert len(attempts) == 7 and len(set(attempts)) == 1
    assert answer.key == attempts[0][0] and UUID(answer.key).version == 4
    (original,) = originals
    assert answer.body == {**original, "replay": COMPLETE}
    validator.validate(original)
    validator.validate(answer.body)
    assert not validator.is_valid({**original, "state": "promoted"})
    assert not validator.is_valid({**original, "private": "not an answer"})
    assert not validator.is_valid({**original, "replay": {"complete": False}})
    assert not validator.is_valid({**original, "files": [{**original["files"][0], "body": "file"}]})
    assert len(business(world)["audit_events"]) == before + 1


def test_a_stream_or_an_unpinned_session_cannot_start_an_archive_and_a_refusal_stays_final() -> (
    None
):
    sent: list[str] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers[HEADER])
        return httpx.Response(400, json={"detail": "key unavailable"})

    transport = httpx.MockTransport(refuse)
    with (
        Client(HTTPS, token="ohk_synthetic", transport=transport) as client,
        pytest.raises(ValueError),
    ):
        client.upload_archive(b"synthetic")
    with Client(
        HTTPS,
        session_cookie="__Host-mendari_session=" + "X" * 32,
        organization=ORG_A,
        transport=transport,
    ) as client:
        stream: Any = iter((b"piece",))
        with pytest.raises(ValueError):
            client.upload_archive(stream)
        with pytest.raises(ValueError):
            client.edit_version("../other", [])
        with pytest.raises(ValueError):
            client.copy_agent("one/agent", "mine", key=" ")
        with pytest.raises(CallFailed) as stopped:
            client.upload_archive(b"example", key=KEY)
    assert stopped.value.answer.status == 400 and sent == [KEY]
