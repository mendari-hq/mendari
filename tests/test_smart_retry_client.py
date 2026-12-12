# SPDX-License-Identifier: Apache-2.0
"""The caller recovers one SMART decision under the original browser launch."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from mendari import AuditStore, retrying
from mendari.client import OPERATIONS, CallFailed, Client, LogTrust
from mendari.core import failpoints
from mendari.errors import StoreBusy
from tests.support.log_http import KEY as LOG_KEY
from tests.support.log_http import SMART_DECIDE, integrated, salt_text
from tests.support.log_tables import trusted
from tests.test_client_contract import Dropping
from tests.test_idempotency import decided, rows
from tests.test_smart import APP, CHART, DECIDE_BODY, FakeEhr
from tests.test_smart_decision_replay import KEY, PATH, PIN, SALT, opened
from tests.test_smart_sealing import SMART_COOKIE, smart_app

FOCUS = DECIDE_BODY["focus"]


@pytest.fixture
def launched_client(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, FakeEhr, str, str]]:
    monkeypatch.setattr(retrying, "_pause", lambda seconds: None)
    ehr = FakeEhr()
    with smart_app(db_target, ehr, monkeypatch) as app:
        pin = opened(app, ehr)
        yield app, ehr, pin, f"{SMART_COOKIE}={app.cookies[SMART_COOKIE]}"


def test_smart_documents_the_two_json_answers_and_retry_refusals(
    launched_client: tuple[TestClient, FakeEhr, str, str],
) -> None:
    app, _, pin, _ = launched_client
    doc = app.get("/openapi.json").json()
    route = doc["paths"][PATH]["post"]
    assert OPERATIONS["POST", PATH] == "smart_decide"
    fields = [p["name"] for p in route["parameters"] if p["in"] == "header"]
    for name in ("Idempotency-Key", PIN, SALT, "Prefer"):
        assert fields.count(name) == 1
    assert set(route["requestBody"]["content"]) == {"application/json"}
    responses = route["responses"]
    assert "Idempotent-Replayed" in responses["200"]["headers"]
    for status in ("200", "400", "401", "403", "409", "410", "413", "422", "503"):
        assert set(responses[status]["content"]) == {"application/json"}
    for status in ("409", "503"):
        assert "Retry-After" in responses[status]["headers"]
    success = responses["200"]["content"]["application/json"]["schema"]
    assert len(success["anyOf"]) == 2
    for headers in (
        KEY,
        KEY,
        {**KEY, PIN: "another"},
        {**KEY, SALT: "invalid"},
        {**KEY, "X-Mendari-Shadow": "1"},
    ):
        answer = app.post(PATH, json=DECIDE_BODY, headers=headers)
        schema = responses[str(answer.status_code)]["content"]["application/json"]["schema"]
        Draft202012Validator(doc).evolve(schema=schema).validate(answer.json())
    assert pin not in json.dumps(route)


@pytest.mark.parametrize("drop", ["before", "after", "middle", "expired", "revoked"])
def test_one_pinned_key_survives_a_lost_reply_and_cannot_renew_the_launch(
    db_target: str, launched_client: tuple[TestClient, FakeEhr, str, str], drop: str
) -> None:
    app, ehr, pin, cookie = launched_client
    sent: list[httpx.Request] = []
    engine = Dropping(app)

    def cut() -> Iterator[bytes]:
        yield b'{"decision":'
        raise httpx.ReadError("lost during the answer")

    def serve(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if len(sent) == 1 and drop == "before":
            raise httpx.ConnectError("before dispatch")
        response = engine.handle_request(request)
        if len(sent) == 1:
            assert response.status_code == 200 and ehr.requests
            ehr.requests.clear()
            if drop == "middle":
                return httpx.Response(200, content=cut())
            if drop == "revoked":
                assert app.post("/api/smart/logout").status_code == 204
            elif drop == "expired":
                with AuditStore(db_target) as store, store._db.session(exclusive=False) as db:
                    db.all("UPDATE smart_sessions SET expires_at = 0 WHERE kind = 'session'")
            raise httpx.ReadTimeout("reply lost")
        return response

    salt = salt_text(bytes(range(32)))
    with Client(APP, transport=httpx.MockTransport(serve)) as client:

        def ask() -> Any:
            return client.smart_decide(
                CHART, FOCUS, launch_cookie=cookie, launch_id=pin, salt=salt, wait=1
            )

        if drop in ("expired", "revoked"):
            with pytest.raises(CallFailed) as failure:
                ask()
            assert failure.value.answer.status == 401
        else:
            answer = ask()
            assert answer.replayed is (drop != "before")
            assert answer.log_route == SMART_DECIDE and answer.body["decision"]["id"]
            assert answer.key == sent[0].headers["idempotency-key"]
    assert len(sent) == 2
    key = sent[0].headers["idempotency-key"]
    assert uuid.UUID(key).version == 4
    for request in sent:
        assert request.headers["idempotency-key"] == key
        assert request.headers["cookie"] == cookie and request.headers[PIN] == pin
        assert request.headers[SALT] == salt and request.headers["prefer"] == "wait=1"
        assert request.headers["x-mendari-request"] == "1"
        assert "authorization" not in request.headers
        assert request.method == "POST" and request.url.path == PATH
        assert json.loads(request.content) == DECIDE_BODY
    assert bool(ehr.requests) == (drop == "before")
    with AuditStore(db_target) as store:
        assert decided(store) == 1 and rows(store)[0]["state"] == "committed"
        assert store.verify()["ok"]


@pytest.mark.parametrize("point", ["db.commit.before", "db.commit.after"])
def test_one_decision_across_a_cut_at_the_actual_guarded_commit(
    db_target: str,
    launched_client: tuple[TestClient, FakeEhr, str, str],
    monkeypatch: pytest.MonkeyPatch,
    point: str,
) -> None:
    app, _, pin, cookie = launched_client
    cut: list[str] = []
    record = AuditStore.record

    def once(name: str, context: Any) -> None:
        if not cut:
            cut.append(name)
            raise StoreBusy("statement")

    def cutting(self: AuditStore, *args: Any, **kwargs: Any) -> str:
        with failpoints.install({point: once}):
            return record(self, *args, **kwargs)

    monkeypatch.setattr(AuditStore, "record", cutting)
    with Client(APP, transport=Dropping(app)) as caller:
        answer = caller.smart_decide(CHART, FOCUS, launch_cookie=cookie, launch_id=pin)
    assert answer.status == 200 and cut == [point]
    with AuditStore(db_target) as store:
        assert (
            decided(store) == 1
            and rows(store)[0]["ids"].split()[0] == answer.body["decision"]["id"]
        )
        assert store.verify()["ok"]


def test_the_client_keeps_the_smart_commitment_and_never_sends_launch_credentials_to_the_log(
    db_target: str, launched_client: tuple[TestClient, FakeEhr, str, str], tmp_path: Path
) -> None:
    app, _, pin, cookie = launched_client
    assert app.post(PATH, json=DECIDE_BODY).status_code == 200
    integrated(db_target)
    trust = trusted(db_target, LOG_KEY)
    engine = Dropping(app)

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path != PATH:
            assert not {"cookie", "x-mendari-launch", "idempotency-key"} & set(request.headers)
        return engine.handle_request(request)

    with Client(
        APP,
        transport=httpx.MockTransport(serve),
        log=LogTrust(trust),
        log_state=tmp_path / "heads.json",
    ) as client:
        salt = bytes(range(32))

        def ask() -> Any:
            return client.smart_decide(
                CHART,
                FOCUS,
                launch_cookie=cookie,
                launch_id=pin,
                key="one-launch",
                salt=salt_text(salt),
            )

        first = ask()
        ident = first.body["decision"]["id"]
        assert first.log_failure is None
        pending = client.log_heads.pending(trust, ident)
        assert pending is not None and pending.answer_sha256 is not None
        second = ask()
        assert second.replayed and second.log_failure is None
        assert (
            "answer" not in second.body["receipt"]
            and client.log_heads.pending(trust, ident) == pending
        )
        integrated(db_target)
        full = ask()
        assert full.replayed and full.log_failure is None
        assert client.log_heads.pending(trust, ident) is None
        assert client.check_answer(full, receipt=full.body["receipt"], salt=salt).index > 0


@pytest.mark.parametrize("status", [400, 401, 403, 409, 410, 422, 503])
def test_terminal_refusals_are_never_retried_or_downgraded(status: int) -> None:
    sent: list[str] = []

    def deny(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["idempotency-key"])
        return httpx.Response(status, json={"detail": "refused"})

    with Client(APP, transport=httpx.MockTransport(deny)) as client, pytest.raises(CallFailed):
        client.smart_decide(
            CHART, FOCUS, launch_cookie=f"{SMART_COOKIE}={'x' * 43}", launch_id="0" * 16, key="one"
        )
    assert sent == ["one"]


def test_the_smart_call_only_uses_a_single_launch_credential_at_a_trusted_origin() -> None:
    def no_call(request: httpx.Request) -> httpx.Response:
        pytest.fail("an invalid call reached the transport")

    cookie = f"{SMART_COOKIE}={'x' * 43}"
    pin = "1" * 16
    for url, bearer, launch, sent_pin in (
        (APP, "another", cookie, pin),
        ("http://mendari.test", None, cookie, pin),
        ("https://user@mendari.test", None, cookie, pin),
        (APP, None, cookie + "; other=cookie", pin),
        (APP, None, cookie, "bad\r\npin"),
        (APP, None, cookie, ""),
        (APP, None, "mendari_smart=" + "x" * 43, pin),
    ):
        with (
            Client(url, token=bearer, transport=httpx.MockTransport(no_call)) as client,
            pytest.raises(ValueError),
        ):
            client.smart_decide(CHART, FOCUS, launch_cookie=launch, launch_id=sent_pin)
