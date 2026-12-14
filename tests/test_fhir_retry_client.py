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
        inputs = route["requestBody"]["content"]
        assert FHIR in inputs and inputs[FHIR] == inputs["application/json"]
        if template == OPERATION:
            schema = inputs[FHIR]["schema"]
            assert schema["properties"]["resourceType"]["const"] == "Parameters"
            assert "parameter" in schema["required"]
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


def test_the_client_exposes_fhir_omissions_as_data(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_replay_matrix import phi_env

    phi_env(monkeypatch, "hash")
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])) as engine,
        Client(URL, transport=Dropping(engine)) as client,
    ):
        first = client.fhir_decide(TRIAGE, load("triage.json"), key="not-kept")
        replay = client.fhir_decide(TRIAGE, load("triage.json"), key="not-kept")
        assert not first.replayed and replay.replayed
        assert replay.unavailable == {"evidence": "not_kept"}
        assert "replay" not in replay.body and "receipt" not in replay.body


def test_a_retryable_success_is_read_within_the_total_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    calls: list[str] = []
    monkeypatch.setattr(retrying, "_pause", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(retrying, "_now", lambda: now[0])
    monkeypatch.setattr(_client, "_monotonic", lambda: now[0])

    def trickle() -> Iterator[bytes]:
        for _ in range(10):
            now[0] += 1
            yield b"x"

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["Idempotency-Key"])
        return httpx.Response(200, content=trickle())

    with (
        Client(URL, transport=httpx.MockTransport(respond), deadline_s=5, timeout_s=3) as client,
        pytest.raises(httpx.ReadTimeout),
    ):
        client.decide_fhir(TRIAGE, load("triage.json"), key="late")
    # The final attempt gets just what remains of the five seconds.
    assert calls == ["late", "late"] and now[0] < 6


@pytest.mark.parametrize("lost_task", [False, True])
def test_sandbox_keys_only_the_engine_and_reconciles_a_lost_task(
    monkeypatch: pytest.MonkeyPatch, lost_task: bool
) -> None:
    from urllib.parse import parse_qs

    from mendari.sandbox.fhir_workflow import _process_batch
    from mendari.standards.fhir import DECISION_ID_SYSTEM
    from tests.test_sandbox import DECIDE, StaleFhir
    from tests.test_sandbox import FHIR as EHR

    monkeypatch.setattr(retrying, "_pause", lambda seconds: None)
    ehr = StaleFhir()
    keys = []
    decision_id = "49158625-37d8-48bc-9895-c6d7ad217891"

    def serve(request: httpx.Request) -> httpx.Response:
        if str(request.url) == DECIDE:
            keys.append(request.headers.get("idempotency-key"))
            if len(keys) == 1:
                raise httpx.ReadTimeout("lost after the engine committed")
            decision = {
                "id": decision_id,
                "outcome": "AUTO",
                "recommendation": "refill",
                "priority": "routine",
            }
            task = {
                "resourceType": "Task",
                "identifier": [{"system": DECISION_ID_SYSTEM, "value": decision_id}],
            }
            return httpx.Response(
                200,
                headers={"Idempotent-Replayed": "true"},
                json={"decision": decision, "task": task},
            )
        assert "idempotency-key" not in request.headers
        response = ehr(request)
        if request.url.path.endswith("/Task"):
            criteria = parse_qs(request.headers["if-none-exist"])
            assert criteria == {"identifier": [f"{DECISION_ID_SYSTEM}|{decision_id}"]}
            if lost_task:
                raise httpx.ReadTimeout("lost after the EHR accepted the Task")
        return response

    with httpx.Client(transport=retrying.Retrying(httpx.MockTransport(serve))) as permitted:
        if lost_task:
            with pytest.raises(httpx.ReadTimeout, match="the EHR"):
                _process_batch(permitted, EHR, DECIDE)
        else:
            assert _process_batch(permitted, EHR, DECIDE) == 1
        assert _process_batch(permitted, EHR, DECIDE) == 0
    assert len(keys) == 2 and keys[0] and keys[0] == keys[1]
    assert len(ehr.tasks) == 1 and ehr.communication["status"] == "completed"


def test_a_cut_with_a_declared_body_length_is_retried_and_ordered_links_are_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retrying, "_pause", lambda seconds: None)
    sent: list[httpx.Request] = []
    links = [str(uuid.uuid4()), str(uuid.uuid4())]

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if len(sent) == 1:
            return httpx.Response(200, headers={"content-length": "25"}, content=b'{"entry":')
        return httpx.Response(200, json={"resourceType": "Bundle"})

    with Client(URL, transport=httpx.MockTransport(handle)) as client:
        answer = client.fhir_decide(TRIAGE, load("triage.json"), key="recover", after=links)
    assert len(sent) == 2 and answer.body["resourceType"] == "Bundle"
    assert all(r.url.params.get_list("after") == links for r in sent)
    assert all(r.headers["Idempotency-Key"] == "recover" for r in sent)


def test_invalid_client_options_cannot_start_a_different_decision() -> None:
    def wrong(request: httpx.Request) -> httpx.Response:
        pytest.fail("a malformed option must not dispatch")

    with Client(URL, transport=httpx.MockTransport(wrong)) as client:
        for wait in (0, 6, True):
            with pytest.raises(ValueError, match="wait"):
                client.decide_fhir(TRIAGE, {}, wait=wait)
        with pytest.raises(ValueError, match="sequence"):
            client.fhir_decide(TRIAGE, {}, after="a-single-id")
        with pytest.raises(ValueError, match="key"):
            client.decide_fhir(TRIAGE, {}, key="")


def test_a_fhir_issue_never_promotes_arbitrary_diagnostics_to_omission_metadata() -> None:
    key = "should-not-be-a-field"
    missing = {"severity": "information", "code": "incomplete"}
    reason = {"text": "evidence", "coding": [{"code": "sealed"}]}
    issues = [
        {"severity": "error", "diagnostics": key},
        {**missing, "diagnostics": key},
        {**missing, "details": {**reason, "text": key}},
        {**missing, "details": {**reason, "coding": []}},
        {**missing, "details": {**reason, "coding": [{"code": key}]}},
        {**missing, "details": reason},
    ]
    bundle = {
        "resourceType": "Bundle",
        "entry": [
            {"resource": {"resourceType": "OperationOutcome", "issue": issues}},
        ],
    }

    def served(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Idempotent-Replayed": "true"}, json=bundle)

    with Client(URL, transport=httpx.MockTransport(served)) as client:
        assert client.fhir_decide(TRIAGE, {}).unavailable == {"evidence": "sealed"}


@pytest.mark.parametrize("refused", [True, False])
def test_sandbox_releases_a_refused_input_but_keeps_the_claim_when_no_task_is_safe(
    refused: bool,
) -> None:
    from mendari.errors import MendariError
    from mendari.sandbox.fhir_workflow import _process_batch
    from tests.test_sandbox import DECIDE, StaleFhir
    from tests.test_sandbox import FHIR as EHR

    ehr = StaleFhir()

    def serve(request: httpx.Request) -> httpx.Response:
        if str(request.url) == DECIDE:
            if refused:
                return httpx.Response(400, json={"resourceType": "OperationOutcome"})
            return httpx.Response(200, json={"decision": {"id": "synthetic"}})
        return ehr(request)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        if refused:
            with pytest.raises(httpx.HTTPStatusError):
                _process_batch(client, EHR, DECIDE)
        else:
            with pytest.raises(MendariError, match="reconcile"):
                _process_batch(client, EHR, DECIDE)
    assert not ehr.tasks
    assert ehr.communication["status"] == ("in-progress" if refused else "completed")


def test_an_opted_in_transport_without_the_client_hook_still_bounds_a_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    monkeypatch.setattr(retrying, "_now", lambda: now[0])
    taken: list[int] = []

    def slow() -> Iterator[bytes]:
        for i in range(20):
            taken.append(i)
            now[0] += 1
            yield b"x"

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=slow())

    transport = retrying.Retrying(httpx.MockTransport(answer), deadline_s=2)
    with httpx.Client(transport=transport) as client, pytest.raises(httpx.ReadTimeout):
        client.post(
            URL + OPERATION,
            headers={"Idempotency-Key": "synthetic-timeout"},
            json={},
            extensions={retrying.READ_KEYED_BYTES: 2**20},
        )
    assert taken == [0, 1, 2]


def test_a_callers_own_salt_checks_the_replay_after_the_first_answer_was_lost(
    served: TestClient, db_target: str, tmp_path: Path
) -> None:
    from mendari import log_format
    from mendari.client import LogCheckFailed

    data = load("triage.json")
    assert served.post(JSON, json=data).status_code == 200
    integrated(db_target)
    entry = trusted(db_target, KEY)
    salt = bytes(range(32))
    transport = Dropping(served, {("POST", JSON_TEMPLATE): ["after"]})
    with Client(
        URL, transport=transport, log=LogTrust(entry), log_state=tmp_path / "lost.json"
    ) as client:
        answer = client.decide_fhir(TRIAGE, data, key="lost-salted", salt=salt_text(salt))
        assert answer.replayed and answer.body["replay"]["complete"]
        assert "answer" not in answer.body["receipt"]
        decision_id = answer.body["decision"]["id"]
        integrated(db_target)
        receipt = client.log_receipt(decision_id)
        assert receipt and "answer" not in receipt
        assert client.check_answer(answer, receipt=receipt, salt=salt).index > 0
        with pytest.raises(LogCheckFailed) as error:
            client.check_answer(answer, receipt=receipt, salt=bytes(32))
        assert error.value.code == log_format.ANSWER
