# SPDX-License-Identifier: Apache-2.0
"""The two FHIR decisions, retried against their real audit and reservation stores.

All resources, credentials, provider answers and deployments in these tests are synthetic.
"""

from __future__ import annotations

import copy
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.core import db as core_db
from mendari.core.decision import Decision
from mendari.core.idempotency import IdempotencyKeys
from mendari.errors import StoreBusy
from mendari.server.app import create_app
from mendari.standards import fhir_structure
from tests.conftest import CHART_DIR, DEMO_AGENT_DIR, HASH_KEY_B64, TRIAGE_DIR
from tests.support.log_http import FHIR_DECIDE, committed_to, created, salt_text
from tests.test_client_contract import kinds
from tests.test_decide_op import AGENTS, TRIAGE, entries, load, outcome_of, parameters, references
from tests.test_idempotency import decided, rows, set_row
from tests.test_log_answer_commitment import tokens_on
from tests.test_no_text_in_fhir_answers import DEMO, MARK, MESSAGES, bundle, marked_agents
from tests.test_replay_matrix import phi_env

JSON = f"/api/agents/{TRIAGE}/fhir/decide"
OPERATION = "/fhir/$decide"
DEMO_PATH = f"/api/agents/{DEMO}/fhir/decide"
KEY = {"Idempotency-Key": "synthetic-fhir-key"}
REPLAYED = "Idempotent-Replayed"
FHIR = "application/fhir+json"


def payload(path: str) -> dict[str, Any]:
    data = load("triage.json")
    if path == OPERATION:
        return parameters(TRIAGE, data, version="1.0.0", focus="Communication/tr-c1")
    return data


def subject(path: str, body: dict[str, Any]) -> str:
    if path == OPERATION:
        return str(entries(body)["GuidanceResponse"]["identifier"][0]["value"])
    return str(body["decision"]["id"])


def forbidden(*args: Any, **kwargs: Any) -> None:
    pytest.fail("a committed FHIR decision was run again or a privileged input was read")


@pytest.fixture
def served(db_target: str) -> Iterator[tuple[TestClient, AuditStore]]:
    app = create_app(db_path=db_target, agents_paths=[TRIAGE_DIR, CHART_DIR, DEMO_AGENT_DIR])
    with TestClient(app) as client, AuditStore(db_target) as store:
        yield client, store


@pytest.mark.parametrize("path", [JSON, OPERATION])
def test_replay_is_the_original_proposal_and_creation_after_review_and_outcome(
    served: tuple[TestClient, AuditStore], path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, store = served
    body = payload(path)
    if path == OPERATION:
        # The chosen resource is the second of its type, located by its own RESTful URL.
        data = body["parameter"][1]["resource"]
        another = copy.deepcopy(data["entry"][1])
        another["resource"]["id"] = "another"
        another["fullUrl"] = "http://example.org/fhir/Communication/another"
        data["entry"].insert(1, another)
    first = client.post(path, json=body, headers=KEY)
    assert first.status_code == 200 and REPLAYED not in first.headers, first.text
    initial = first.json()
    decision = subject(path, initial)
    [row] = rows(store)
    assert row["state"] == "committed" and row["status"] == 200
    assert row["ids"].split()[0] == decision and row["parts"] == 1
    assert row["lease_until"] - row["created_at"] > 120_000
    for marker in (*KEY.values(), "tr-p1", "tr-c1", "http://example.org", "pharmacy"):
        assert marker not in json.dumps(row)
    store.resolve_review(decision, final_label="nurse", reviewer="synthetic-reviewer")
    store.record_outcome(decision, final_label="billing", source="ehr", recorded_by="synthetic")
    history = kinds(store, decision)
    monkeypatch.setattr(Decision, "decide_fhir", forbidden)
    monkeypatch.setattr(AuditStore, "get", forbidden)
    monkeypatch.setattr(AuditStore, "reveal_inputs", forbidden)
    replay = client.post(path, json=dict(reversed(body.items())), headers=KEY)
    assert replay.status_code == 200 and replay.headers[REPLAYED] == "true", replay.text
    assert replay.headers["content-type"] == first.headers["content-type"]
    kept = replay.json()
    if path == OPERATION:
        assert first.headers["content-type"] == FHIR and kept == initial
        assert "replay" not in kept and "receipt" not in kept
        assert not fhir_structure.blocking(fhir_structure.check(kept))
        task = entries(kept)["Task"]
        assert task["focus"]["reference"] == "http://example.org/fhir/Communication/tr-c1"
        assert task["for"]["reference"] == "http://example.org/fhir/Patient/tr-p1"
        assert set(references(kept)) <= {
            *(e["fullUrl"] for e in kept["entry"]),
            task["focus"]["reference"],
            task["for"]["reference"],
        }
    else:
        assert first.headers["content-type"] == "application/json"
        assert kept.pop("replay") == {"complete": True, "unavailable": {}}
        initial["receipt"].pop("answer")
        assert kept == initial
        assert kept["task"]["focus"] == {"reference": "Communication/tr-c1"}
        assert kept["task"]["for"] == {"reference": "Patient/tr-p1"}
    assert kinds(store, decision) == history and "input.read" not in history
    assert decided(store) == 1 and rows(store) == [row] and store.verify()["ok"]


@pytest.mark.parametrize("path", [JSON, OPERATION])
def test_fhir_key_validates_request_and_protocol_on_every_attempt(
    served: tuple[TestClient, AuditStore], path: str
) -> None:
    client, store = served
    body = payload(path)
    first = client.post(path, headers=KEY, json=body)
    assert first.status_code == 200, first.text
    for headers, status in (
        ({**KEY, "accept": "text/plain"}, 406),
        ({**KEY, "content-type": "text/xml"}, 415),
        ({**KEY, "X-Mendari-Shadow": "1"}, 422),
        ({**KEY, "X-Mendari-After": str(uuid.uuid4())}, 422),
        ({"Idempotency-Key": '"bad"key"'}, 400),
        ([*KEY.items(), ("Idempotency-Key", "ambiguous-sentinel")], 400),
    ):
        refused = client.post(path, headers=headers, json=body)
        outcome_of(refused, status)
        assert "sentinel" not in refused.text and REPLAYED not in refused.headers
    changed = copy.deepcopy(body)
    changed["id"] = "different"
    outcome_of(client.post(path, headers=KEY, json=changed), 422)
    other = OPERATION if path == JSON else JSON
    outcome_of(client.post(other, headers=KEY, json=payload(other)), 422)
    if path == OPERATION:
        for index in (0, 2, 3):
            changed = copy.deepcopy(body)
            changed["parameter"][index]["valueString"] = "changed-sentinel"
            outcome_of(client.post(path, headers=KEY, json=changed), 422)
    else:
        outcome_of(client.post(DEMO_PATH, headers=KEY, json=body), 422)
        outcome_of(client.post(path, headers={**KEY, "Mendari-Answer-Salt": "bad"}, json=body), 400)
    assert decided(store) == 1
    for headers in ({"Idempotency-Key": "fresh-key"}, {}, {}):
        fresh = client.post(path, headers=headers, json=body)
        assert fresh.status_code == 200 and REPLAYED not in fresh.headers
    assert decided(store) == 4 and len(rows(store)) == 2


def test_linked_shadow_decision_keeps_its_view_and_the_order_of_its_links(
    served: tuple[TestClient, AuditStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, store = served
    data = payload(JSON)
    shadow = {"X-Mendari-Shadow": "1"}
    start = client.post(JSON, headers=shadow, json=data).json()["decision"]["id"]
    next_id = client.post(JSON, headers=shadow, params={"after": start}, json=data).json()[
        "decision"
    ]["id"]
    salt = bytes(range(32))
    headers = {**KEY, **shadow, "X-Mendari-After": f"{start},{next_id}"}
    first = client.post(
        JSON, headers={**headers, "Mendari-Answer-Salt": salt_text(salt)}, json=data
    )
    assert first.status_code == 200, first.text
    original = first.json()
    decision = original["decision"]
    assert decision["shadow"] and decision["workflow_run"]["after"] == [start, next_id]
    event = created(client, decision["id"])
    assert committed_to(FHIR_DECIDE, first.content, salt) == event["payload"]["answer_sha256"]
    store.resolve_review(decision["id"], final_label="nurse", reviewer="synthetic")
    monkeypatch.setattr(Decision, "decide", forbidden)
    replay = client.post(JSON, headers={**headers, "Prefer": "wait=1"}, json=data)
    assert replay.headers[REPLAYED] == "true" and replay.json()["replay"]["complete"]
    assert replay.json()["decision"] == decision and replay.json()["task"] == original["task"]
    assert replay.json()["notice"] == original["notice"]
    assert replay.json()["receipt"]["event_hash"] == event["hash"]
    assert "answer" not in replay.json()["receipt"]
    assert committed_to(FHIR_DECIDE, replay.content, salt) == event["payload"]["answer_sha256"]
    changed = {**headers, "X-Mendari-After": f"{next_id},{start}"}
    outcome_of(client.post(JSON, headers=changed, json=data), 422)
    assert decided(store) == 3


@pytest.mark.parametrize("path", [DEMO_PATH, OPERATION])
@pytest.mark.parametrize("mode", ["off", "encrypt", "hash"])
def test_no_drafts_tokens_or_private_material_in_a_fhir_replay(
    tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch, mode: str, path: str
) -> None:
    phi_env(monkeypatch, mode)
    tokens_on(monkeypatch)
    app = create_app(
        db_path=db_target, agents_paths=[marked_agents(tmp_path / "agents")], fhir_validation="off"
    )
    with TestClient(app) as client:
        data = bundle(MESSAGES["HUMAN_REVIEW"])
        body = data if path == DEMO_PATH else parameters(DEMO, data)
        first = client.post(path, headers=KEY, json=body)
        assert first.status_code == 200, first.text
        answer = client.post(path, headers=KEY, json=body)
        assert answer.status_code == 200 and answer.headers[REPLAYED] == "true"
        assert MARK not in first.text + answer.text
        for marker in ('"outputs"', '"release":', MESSAGES["HUMAN_REVIEW"]):
            assert marker not in answer.text
        replay = answer.json()
        if path == DEMO_PATH:
            assert replay.keys() == {"decision", "task", "notice", "receipt", "replay"}
            assert replay["decision"]["written"] == {"acknowledgement": {"state": "held"}}
            if mode == "off":
                assert replay["decision"] == first.json()["decision"]
                assert replay["replay"] == {"complete": True, "unavailable": {}}
            else:
                why = "sealed" if mode == "encrypt" else "not_kept"
                assert replay["replay"] == {
                    "complete": False,
                    "unavailable": {"decision.actions.arguments": why, "decision.evidence": why},
                }
                assert all(a["arguments"] == {} for a in replay["decision"]["actions"])
        elif mode == "off":
            assert replay == first.json()
        else:
            parts = entries(replay)
            assert any(
                i["code"] == "incomplete" and i["severity"] == "information"
                for i in parts["OperationOutcome"]["issue"]
            )
            assert parts["GuidanceResponse"]["evaluationMessage"][0]["reference"] == next(
                e["fullUrl"] for e in replay["entry"] if e["resource"] == parts["OperationOutcome"]
            )
            assert not fhir_structure.blocking(fhir_structure.check(replay))
        if mode != "off":
            assert "General clinic inquiry" not in answer.text


@pytest.mark.parametrize("path", [JSON, OPERATION])
@pytest.mark.parametrize("erasure", ["input.erased", "input.purged"])
def test_erasure_or_retention_ends_replay_without_repeating_it(
    db_target: str, monkeypatch: pytest.MonkeyPatch, erasure: str, path: str
) -> None:
    phi_env(monkeypatch, "encrypt")
    app = create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])
    with TestClient(app) as client, AuditStore(db_target) as store:
        first = client.post(path, headers=KEY, json=payload(path))
        assert first.status_code == 200, first.text
        decision = subject(path, first.json())
        if erasure == "input.erased":
            store.erase_input(decision, erased_by="synthetic", reason="request")
        else:
            assert store.purge_inputs(0) == 1
        monkeypatch.setattr(Decision, "decide", forbidden)
        gone = client.post(path, headers=KEY, json=payload(path))
        outcome_of(gone, 410)
        assert REPLAYED not in gone.headers and "retry-after" not in gone.headers
        assert decided(store) == 1 and kinds(store, decision) == ["decision.created", erasure]


@pytest.mark.parametrize("mode", ["hash", "encrypt"])
def test_an_earlier_plain_record_is_not_a_source_of_evidence_under_protection(
    db_target: str, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("MENDARI_INPUT_HASH_KEY", HASH_KEY_B64)
    data = payload(JSON)
    with TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])) as client:
        first = client.post(JSON, headers=KEY, json=data)
        assert first.status_code == 200 and "pharmacy:refill" in first.text
    phi_env(monkeypatch, mode)
    with TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])) as client:
        again = client.post(JSON, headers=KEY, json=data)
    assert again.headers[REPLAYED] == "true" and "pharmacy:refill" not in again.text
    assert again.json()["replay"]["unavailable"]["decision.evidence"] == "not_kept"


@pytest.mark.parametrize("schema", [False, True])
def test_refusal_findings_are_reproduced_but_a_rule_block_is_not_a_refusal(
    served: tuple[TestClient, AuditStore], schema: bool
) -> None:
    client, _ = served
    data = load("triage.json")
    text = " " if schema else "You are useless idiots"
    data["entry"][1]["resource"]["payload"] = [{"contentString": text}]
    body = parameters(TRIAGE, data)
    first = client.post(OPERATION, headers=KEY, json=body)
    assert first.status_code == 200, first.text
    again = client.post(OPERATION, headers=KEY, json=body)
    assert again.json() == first.json() and again.headers[REPLAYED] == "true"
    shown = entries(again.json())
    assert shown["GuidanceResponse"]["status"] == ("failure" if schema else "success")
    assert shown["Parameters"]["parameter"][0]["valueCoding"]["code"] == "BLOCK"
    if schema:
        assert "body is required" in shown["OperationOutcome"]["issue"][0]["diagnostics"]


def test_redacted_standard_findings_cannot_restore_the_input_id(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = load("invalid/chart.json")
    patient = data["entry"][0]["resource"]
    patient["id"] = "synthetic-finding-sentinel"
    app = create_app(db_path=db_target, agents_paths=[CHART_DIR], fhir_validation="enforce")
    with TestClient(app) as client:
        for path in (f"/api/agents/{AGENTS['chart.json']}/fhir/decide", OPERATION):
            body = data if path != OPERATION else parameters(AGENTS["chart.json"], data)
            headers = {"Idempotency-Key": str(uuid.uuid4())}
            first = client.post(path, headers=headers, json=body)
            assert first.status_code == 200, first.text
            replay = client.post(path, headers=headers, json=body).json()
            if path == OPERATION:
                found = entries(replay)
                assert found["GuidanceResponse"]["status"] == "failure"
                issues = found["OperationOutcome"]["issue"]
                assert any(i["code"] == "incomplete" for i in issues)
                assert any(i["severity"] == "error" for i in issues)
                assert "synthetic-finding-sentinel" not in json.dumps(issues)
                reasons = found["GuidanceResponse"]["note"]
            else:
                assert replay["decision"]["outcome"] == "BLOCK"
                assert (
                    replay["replay"]["unavailable"]["decision.input_issues.resource"] == "not_kept"
                )
                reasons = replay["decision"]["reasons"]
            assert "synthetic-finding-sentinel" not in json.dumps(reasons)


def test_busy_read_back_does_not_lose_the_bundle_or_run_another_decision(
    served: tuple[TestClient, AuditStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, store = served

    def busy(*args: Any, **kwargs: Any) -> None:
        raise StoreBusy("connection")

    monkeypatch.setattr(AuditStore, "get", busy)
    monkeypatch.setattr(core_db, "READ_BACK_S", 0.05)
    first = client.post(OPERATION, headers=KEY, json=payload(OPERATION))
    assert first.status_code == 200, first.text
    sent = entries(first.json())
    assert "Provenance" not in sent and sent["OperationOutcome"]["issue"][0]["code"] == "incomplete"
    again = client.post(OPERATION, headers=KEY, json=payload(OPERATION))
    assert again.status_code == 200 and again.headers[REPLAYED] == "true"
    replay = entries(again.json())
    assert replay["Provenance"]["activity"]["coding"][0]["code"] == "CREATE"
    assert replay["Task"] == sent["Task"] and decided(store) == 1


@pytest.mark.parametrize("path", [JSON, OPERATION])
def test_a_stale_guard_miss_must_settle_and_a_damaged_reference_never_executes(
    served: tuple[TestClient, AuditStore], path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, store = served
    first = client.post(path, headers=KEY, json=payload(path))
    assert first.status_code == 200, first.text
    monkeypatch.setattr(Decision, "decide", forbidden)
    with monkeypatch.context() as stale:
        stale.setattr(IdempotencyKeys, "look_up", lambda *args: None)
        answer = client.post(path, headers=KEY, json=payload(path))
        assert answer.headers[REPLAYED] == "true"
    for change in ("result_kind = 'hold'", "ids = 'malformed'", "status = 204"):
        [before] = rows(store)
        set_row(store, change)
        broken = client.post(path, headers=KEY, json=payload(path))
        outcome_of(broken, 410)
        assert "retry-after" not in broken.headers
        set_row(
            store,
            "result_kind = ?, ids = ?, status = ?",
            (before["result_kind"], before["ids"], before["status"]),
        )
    assert decided(store) == 1 and store.verify()["ok"]
