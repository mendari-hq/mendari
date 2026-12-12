# SPDX-License-Identifier: Apache-2.0
"""The SDK makes a single advance even across a lost or incomplete reply."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import httpx
import pytest
from jsonschema import Draft202012Validator

from mendari import retrying
from mendari.client import OPERATIONS, CallFailed, Client
from mendari.errors import AccountRefused, OutOfTime
from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore
from mendari.server.idempotency import ROUTES
from tests.support.registry import HTTPS
from tests.test_job_advance_replay import PAID, PATH, WAIT, advance, job, stored, usage
from tests.test_job_held import given_back, held_by_another_call
from tests.test_store_admin_retry import COMPLETE, HEADER, KEY, REPLAY
from tests.test_store_jobs import _author
from tests.test_store_uploads import ORG_A, Store
from tests.test_store_uploads import world as world


def test_retrying_the_lost_reply_and_a_cut_json_body_with_one_key(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retrying, "_pause", lambda _: None)
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    ident = job(world)
    path = PATH.format(job_id=ident)
    attempts: list[tuple[str, bytes]] = []
    first = []
    cookie = _author(world)["cookie"]

    def transport(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == path
        assert request.headers["cookie"] == cookie and request.headers["x-mendari-org"] == ORG_A
        attempts.append((request.headers[HEADER], request.content))
        if len(attempts) == 1:
            raise httpx.ConnectError("not delivered", request=request)
        app: Any = world.client._transport
        reply = app.handle_request(request)
        data = reply.read()
        assert reply.status_code == 200, reply.text
        if len(attempts) == 2:
            first.append(reply.json())
            raise httpx.ReadTimeout("not received", request=request)
        if len(attempts) == 3:
            return httpx.Response(200, content=data[: len(data) // 2])
        return httpx.Response(200, headers=reply.headers, content=data)

    with Client(
        HTTPS, session_cookie=cookie, organization=ORG_A, transport=httpx.MockTransport(transport)
    ) as client:
        one = client.advance_job(ident)
        assert one.replayed and one.key and UUID(one.key).version == 4
        assert attempts == [(one.key, b"{}")] * 4
        assert one.body == {**first[0], "replay": COMPLETE}
        assert stored(world, ident)["done"] == 1
        two = client.advance_job(ident)
        assert two.key != one.key and two.body["state"] == "done" and not two.replayed
        assert len(attempts) == 5


@pytest.mark.parametrize("paid", [True, False])
def test_a_settled_refusal_does_not_send_the_same_step_forever_or_confirm_payment(
    world: Store, monkeypatch: pytest.MonkeyPatch, paid: bool
) -> None:
    ident = job(world, 1)

    def stopped(*args: Any, **kwargs: Any) -> Any:
        reason = OutOfTime("row") if paid else AccountRefused("rate_limited", turned=WAIT)
        return store_jobs._Slice(
            None, PAID if paid else {}, 30, ended=reason, under_way=True, paid=paid
        )

    sent = []

    def transport(request: httpx.Request) -> httpx.Response:
        sent.append((request.headers[HEADER], request.content))
        assert len(sent) <= 3
        app: Any = world.client._transport
        reply = app.handle_request(request)
        return httpx.Response(reply.status_code, headers=reply.headers, content=reply.read())

    def no_retry(_: float) -> None:
        pytest.fail("retried a committed refusal")

    monkeypatch.setattr(retrying, "_pause", no_retry)
    with Client(
        HTTPS,
        session_cookie=_author(world)["cookie"],
        organization=ORG_A,
        transport=httpx.MockTransport(transport),
    ) as client:
        with monkeypatch.context() as patch:
            patch.setattr(JobStore, "_slice", stopped)
            for replay in (False, True):
                with pytest.raises(CallFailed) as failed:
                    client.advance_job(ident, key=KEY)
                answer = failed.value.answer
                assert answer.replayed is replay and answer.key == KEY
                assert answer.status == (503 if paid else 429)
                assert answer.body.get("paid_again", False) is paid
                if not paid:
                    assert answer.body["retry_after"] == 18
            assert usage(world) == int(paid)
        assert sent == [(KEY, b"{}")] * 2
        done = client.advance_job(ident, key="new", pay_again=paid, pause=answer.body.get("pause"))
        assert done.body["state"] == "done"
        assert sent[-1] == ("new", b'{"pay_again":true}' if paid else b"{}")


def test_the_sdk_requires_one_job_and_a_real_boolean_consent() -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("an invalid advance reached the transport")

    transport = httpx.MockTransport(unexpected)
    with Client(HTTPS, token="synthetic", transport=transport) as client, pytest.raises(ValueError):
        client.advance_job("a")
    cookie = "__Host-mendari_session=" + "X" * 32
    with Client(HTTPS, session_cookie=cookie, organization=ORG_A, transport=transport) as client:
        with pytest.raises(ValueError):
            client.advance_job("../elsewhere")
        with pytest.raises(ValueError):
            client.advance_job("a", key=" ")
        bad: Any = "yes"
        with pytest.raises(ValueError):
            client.advance_job("a", pay_again=bad)
        with pytest.raises(ValueError):
            client.advance_job("a", pause="0" * 64)
        with pytest.raises(ValueError):
            client.advance_job("a", pay_again=True, pause="bad")


def test_openapi_describes_held_progress_pause_and_terminal_answers(world: Store) -> None:
    rule = ROUTES["POST", PATH]
    assert rule.policy == "keyed" and OPERATIONS["POST", PATH] == "advance_job"
    app: Any = world.client.app
    operation = app.openapi()["paths"][PATH]["post"]
    assert operation["security"] == [{"session": []}]
    assert "read_input" in operation["description"]
    for header in (HEADER, "X-Mendari-Org", "X-Mendari-Principal"):
        assert sum(param["name"] == header for param in operation["parameters"]) == 1
    responses = operation["responses"]
    assert {"200", "400", "403", "404", "409", "410", "422", "429", "503"} <= responses.keys()
    for code in ("200", "429", "503"):
        assert REPLAY in responses[code]["headers"]
        schema = responses[code]["content"]["application/json"]["schema"]
        Draft202012Validator.check_schema(schema)
        if code != "200":
            assert "paid_again" in schema["properties"]
    validator = Draft202012Validator(responses["200"]["content"]["application/json"]["schema"])
    ident = job(world, 1)
    held_by_another_call(world, ident)
    for _ in range(2):
        validator.validate(advance(world, ident).json())
    given_back(world, ident)
    for _ in range(2):
        record = advance(world, ident, "completed").json()
        validator.validate(record)
        assert not validator.is_valid({**record, "lines": []})
        assert not validator.is_valid({**record, "done": True})


def test_losing_the_middle_of_a_paid_refusal_keeps_the_same_consent_and_key(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world, 1)
    attempts = []

    def dropped(*args: Any, **kwargs: Any) -> Any:
        return store_jobs._Slice(None, PAID, 30, ended=OutOfTime("row"), paid=True, under_way=True)

    monkeypatch.setattr(JobStore, "_slice", dropped)
    monkeypatch.setattr(retrying, "_pause", lambda _: None)
    pause = advance(world, ident).json()["pause"]

    def transport(request: httpx.Request) -> httpx.Response:
        attempts.append(
            (request.headers[HEADER], request.content, request.headers["X-Mendari-Job-Pause"])
        )
        assert len(attempts) <= 2
        app: Any = world.client._transport
        reply = app.handle_request(request)
        data = reply.read()
        assert reply.status_code == 503 and "retry-after" not in reply.headers
        if len(attempts) == 1:
            data = data[: len(data) // 2]
        return httpx.Response(503, headers=reply.headers, content=data)

    with (
        Client(
            HTTPS,
            session_cookie=_author(world)["cookie"],
            organization=ORG_A,
            transport=httpx.MockTransport(transport),
        ) as client,
        pytest.raises(CallFailed) as failed,
    ):
        client.advance_job(ident, key="confirm", pay_again=True, pause=pause)
    assert failed.value.answer.replayed
    assert failed.value.answer.body["pause"] != pause
    assert attempts == [("confirm", b'{"pay_again":true}', pause)] * 2
    assert usage(world) == 2


@pytest.mark.parametrize("deadline", [None, 10.0])
def test_an_unsettled_sdk_request_waits_with_the_same_headers_and_body(
    monkeypatch: pytest.MonkeyPatch, deadline: float | None
) -> None:
    held: list[tuple[bytes, str, str]] = []
    waited: list[float] = []
    monkeypatch.setattr(retrying, "_pause", waited.append)
    pause = "1" * 64

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.extensions[retrying.KEYED_DEADLINE_S] == (deadline or 600.0)
        held.append(
            (request.content, request.headers[HEADER], request.headers["X-Mendari-Job-Pause"])
        )
        if len(held) <= 3:
            return httpx.Response([409, 429, 503][len(held) - 1], headers={"Retry-After": "1"})
        assert len(held) == 4
        return httpx.Response(409, json={"detail": "the pause changed"})

    with (
        Client(
            HTTPS,
            session_cookie="__Host-mendari_session=" + "X" * 32,
            organization=ORG_A,
            transport=httpx.MockTransport(answer),
            deadline_s=deadline,
        ) as client,
        pytest.raises(CallFailed) as refused,
    ):
        client.advance_job("job", key=KEY, pay_again=True, pause=pause)
    assert refused.value.answer.status == 409 and waited == [1, 1, 1]
    assert held == [(b'{"pay_again":true}', KEY, pause)] * 4
