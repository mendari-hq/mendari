# SPDX-License-Identifier: Apache-2.0
"""A FHIR caller losing its answer before dispatch, after dispatch and partway through it."""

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
from mendari.client import OPERATIONS, AnswerTooLarge, CallFailed, Client, LogTrust, _client
from mendari.core import failpoints
from mendari.errors import StoreBusy
from mendari.server.app import create_app
from tests.conftest import TRIAGE_DIR
from tests.support.log_http import FHIR_DECIDE, KEY, integrated, salt_text
from tests.support.log_tables import trusted
from tests.test_client_contract import URL, Dropping
from tests.test_decide_op import TRIAGE, entries, load
from tests.test_fhir_decision_replay import FHIR, JSON, OPERATION, payload, subject
from tests.test_idempotency import decided, rows

JSON_TEMPLATE = "/api/agents/{namespace}/{name}/fhir/decide"
CALLS = {JSON_TEMPLATE: "decide_fhir", OPERATION: "fhir_decide"}


@pytest.fixture
def served(db_target: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(retrying, "_pause", lambda seconds: None)
    with TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])) as app:
        yield app


def test_the_two_contracts_name_their_actual_success_and_error_media(served: TestClient) -> None:
    doc = served.get("/openapi.json").json()
    for template, name in CALLS.items():
        assert OPERATIONS["POST", template] == name
        route = doc["paths"][template]["post"]
        assert sum(p["name"] == "Idempotency-Key" for p in route["parameters"]) == 1
        assert FHIR in route["requestBody"]["content"]
        responses = route["responses"]
        assert "Idempotent-Replayed" in responses["200"]["headers"]
        assert "Retry-After" in responses["409"]["headers"]
        for status in ("400", "409", "410", "422", "503"):
            assert set(responses[status]["content"]) == {FHIR}
        path = OPERATION if template == OPERATION else JSON
        media = FHIR if path == OPERATION else "application/json"
        assert set(responses["200"]["content"]) == {media}
        schema = responses["200"]["content"][media]["schema"]
        validator = Draft202012Validator(doc).evolve(schema=schema)
        key = {"Idempotency-Key": str(uuid.uuid4())}
        for _ in range(2):
            response = served.post(path, headers=key, json=payload(path))
            assert response.status_code == 200
            validator.validate(response.json())


@pytest.mark.parametrize("path", [JSON, OPERATION])
@pytest.mark.parametrize("drop", ["before", "after", "middle"])
def test_one_logical_call_across_transport_cuts(
    db_target: str, served: TestClient, path: str, drop: str
) -> None:
    sent: list[httpx.Request] = []
    engine = Dropping(served)

    def cut() -> Iterator[bytes]:
        yield b'{"partial":'
        raise httpx.ReadError("lost during the body")

    def dropping(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if len(sent) == 1 and drop == "before":
            raise httpx.ConnectError("before sending", request=request)
        done = engine.handle_request(request)
        if len(sent) == 1 and drop == "after":
            raise httpx.ReadTimeout("after sending", request=request)
        if len(sent) == 1 and drop == "middle":
            return httpx.Response(200, content=cut())
        return done

    data = load("triage.json")
    with Client(URL, transport=httpx.MockTransport(dropping)) as client:
        if path == JSON:
            answer = client.decide_fhir(
                TRIAGE, data, shadow=True, salt=salt_text(bytes(range(32))), wait=1
            )
        else:
            answer = client.fhir_decide(
                TRIAGE, data, version="1.0.0", focus="Communication/tr-c1", shadow=True
            )
    assert answer.replayed is (drop != "before")
    assert len(sent) == 2 and answer.key and uuid.UUID(answer.key).version == 4
    assert all(s.headers["idempotency-key"] == answer.key for s in sent)
    assert all(s.headers["content-type"] == FHIR for s in sent)
    assert all(
        s.headers["accept"] == (FHIR if path == OPERATION else "application/json") for s in sent
    )
    assert all(s.url.path == path and s.url.params["shadow"] == "true" for s in sent)
    assert all(json.loads(s.content) == payload(path) for s in sent)
    if path == JSON:
        assert all(s.headers["mendari-answer-salt"] == salt_text(bytes(range(32))) for s in sent)
        assert all(s.headers["prefer"] == "wait=1" for s in sent)
    else:
        assert all("mendari-answer-salt" not in s.headers for s in sent)
        assert entries(answer.body)["Task"]["focus"]["reference"].endswith("Communication/tr-c1")
    with AuditStore(db_target) as store:
        assert decided(store) == 1
        assert rows(store)[0]["ids"].split()[0] == subject(path, answer.body)
        assert store.verify()["ok"]


@pytest.mark.parametrize("path", [JSON, OPERATION])
@pytest.mark.parametrize("point", ["db.commit.before", "db.commit.after"])
def test_a_cut_at_the_decision_commit_not_the_reservation_is_recovered(
    served: TestClient, db_target: str, monkeypatch: pytest.MonkeyPatch, point: str, path: str
) -> None:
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
    transport = Dropping(served)
    with Client(URL, transport=transport) as client:
        call = client.decide_fhir if path == JSON else client.fhir_decide
        answer = call(TRIAGE, load("triage.json"), key="synthetic-cut")
    assert answer.status == 200 and cut == [point]
    with AuditStore(db_target) as store:
        assert decided(store) == 1 and rows(store)[0]["state"] == "committed"
        assert store.verify()["ok"]


def test_a_nested_receipt_keeps_its_first_commitment_through_pending_and_full_replays(
    db_target: str, tmp_path: Path, served: TestClient
) -> None:
    data = load("triage.json")
    # A first head, then integrate the decision only when its pending replay has arrived.
    assert served.post(JSON, json=data).status_code == 200
    integrated(db_target)
    trust = trusted(db_target, KEY)
    with Client(
        URL, transport=Dropping(served), log=LogTrust(trust), log_state=tmp_path / "heads.json"
    ) as client:
        first = client.decide_fhir(TRIAGE, data, key="nested")
        decision_id = first.body["decision"]["id"]
        assert first.log_failure is None
        pending = client.log_heads.pending(trust, decision_id)
        assert pending is not None and pending.answer_sha256 is not None
        replay = client.decide_fhir(TRIAGE, data, key="nested")
        assert replay.replayed and replay.log_failure is None
        assert "answer" not in replay.body["receipt"]
        assert client.log_heads.pending(trust, decision_id) == pending
        integrated(db_target)
        full = client.decide_fhir(TRIAGE, data, key="nested")
        assert full.replayed and full.log_failure is None
        assert "answer" not in full.body["receipt"] and "status" not in full.body["receipt"]
        assert client.log_heads.pending(trust, decision_id) is None
        receipt = {**full.body["receipt"], "answer": first.body["receipt"]["answer"]}
        assert client.check_answer(first, receipt=receipt, route=FHIR_DECIDE).index > 0


@pytest.mark.parametrize("status", [400, 401, 403, 409, 410, 422, 503])
def test_terminal_fhir_answers_are_not_retried_or_sent_unkeyed(status: int) -> None:
    sent: list[str] = []

    def refused(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["idempotency-key"])
        return httpx.Response(status, json={"resourceType": "OperationOutcome"})

    with Client(URL, transport=httpx.MockTransport(refused)) as client, pytest.raises(CallFailed):
        client.fhir_decide(TRIAGE, load("triage.json"), key="terminal")
    assert sent == ["terminal"]


def test_a_cut_resend_still_bounds_the_next_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_client, "MAX_ANSWER_BYTES", 10)
    monkeypatch.setattr(retrying, "_pause", lambda seconds: None)
    sent: list[str] = []

    def stream() -> Iterator[bytes]:
        yield b"12345678"
        if len(sent) == 1:
            raise httpx.RemoteProtocolError("cut")
        yield b"123"
        pytest.fail("read past the answer cap")

    def serve(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["idempotency-key"])
        return httpx.Response(200, content=stream())

    with Client(URL, transport=httpx.MockTransport(serve)) as client, pytest.raises(AnswerTooLarge):
        client.decide_fhir(TRIAGE, load("triage.json"), key="bounded")
    assert sent == ["bounded", "bounded"]
