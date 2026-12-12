# SPDX-License-Identifier: Apache-2.0
"""Ownership, deployment drift and admission for FHIR decisions, all synthetic and offline."""

from __future__ import annotations

import json
import shutil
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.core import failpoints
from mendari.core.decision import Decision
from mendari.errors import StoreBusy
from mendari.providers.agent import AgentProvider
from mendari.server.app import create_app
from tests.conftest import DEMO_AGENT_DIR, TRIAGE_DIR, encrypted_store
from tests.support.log_http import KEY as SIGNING_KEY
from tests.support.log_http import integrated
from tests.support.log_tables import direct, verified
from tests.test_client_contract import kinds
from tests.test_decide_op import entries, load, outcome_of, parameters
from tests.test_fhir_decision_replay import (
    DEMO_PATH,
    JSON,
    KEY,
    OPERATION,
    REPLAYED,
    forbidden,
    payload,
    subject,
)
from tests.test_idempotency import decided, rows, set_row
from tests.test_limits import sign_in_on
from tests.test_no_text_in_fhir_answers import DEMO, MESSAGES, bundle
from tests.test_round_trips import LIVE_ANSWER, LIVE_URL
from tests.test_store_jobs import _author
from tests.test_store_promotion import _promote, _promoted, _report
from tests.test_store_uploads import ORG_A, ORG_B, Store, store_world


@pytest.fixture
def world(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from store_world(db_target, tmp_path, monkeypatch)


def test_replay_after_a_promotion_uses_the_original_organizations_retired_digest(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest, _, promotion = _promoted(world)
    agent = f"{ORG_A}/inbox-router"
    path = f"/api/agents/{agent}/fhir/decide"
    body = load("triage.json")
    headers = world.as_(ORG_A, "reviewer")
    first = world.client.post(path, json=body, headers=headers, params={"shadow": "1"})
    assert first.status_code == 200, first.text
    linked = {"after": first.json()["decision"]["id"], "shadow": "1"}
    original = world.client.post(path, json=body, headers={**headers, **KEY}, params=linked)
    assert original.status_code == 200, original.text
    decision = original.json()["decision"]
    assert decision["agent"]["digest"] == digest and decision["promotion"] == promotion
    assert decision["shadow"] and decision["workflow_run"]["after"] == [linked["after"]]
    op = parameters(agent, body)
    op_headers = {**headers, "Idempotency-Key": "promotion-op"}
    first_op = world.client.post(OPERATION, headers=op_headers, json=op)
    assert first_op.status_code == 200, first_op.text

    world.db.resolve_review(decision["id"], final_label="nurse", reviewer="a reviewer")
    state: Any = world.client.app
    versions = state.state.agent_store
    mapping = "fhir/mapping.yaml"
    old = versions.files(ORG_A, digest)[mapping].decode()
    changed = old.replace("Route a synthetic patient message", "New version only")
    assert old != changed
    edited = world.client.post(
        f"/api/store/versions/{digest}/edits",
        json={"files": [{"path": mapping, "content": changed}]},
        headers=_author(world),
    )
    assert edited.status_code == 201, edited.text
    new = edited.json()["digest"]
    assert _promote(world, new, [_report(world, new)]).status_code == 201
    fresh = world.client.post(path, json=body, headers=headers)
    assert fresh.json()["task"]["code"]["text"] == "New version only"
    assert versions.version(ORG_A, digest)["state"] == "retired"
    outcome_of(
        world.client.post(path, json=body, headers={**world.as_(ORG_B, "reviewer"), **KEY}), 404
    )
    outcome_of(
        world.client.post(path, json=body, headers={**world.as_(ORG_A, "viewer"), **KEY}), 403
    )
    monkeypatch.setattr(Decision, "decide_fhir", forbidden)
    again = world.client.post(path, json=body, headers={**headers, **KEY}, params=linked)
    assert again.status_code == 200 and again.headers[REPLAYED] == "true"
    assert again.json()["task"] == original.json()["task"]
    assert again.json()["decision"]["promotion"] == promotion
    assert again.json()["decision"]["agent"] == decision["agent"]
    assert "New version only" not in again.text
    op_again = world.client.post(OPERATION, headers=op_headers, json=op)
    assert op_again.headers[REPLAYED] == "true"
    sent, replayed = entries(first_op.json()), entries(op_again.json())
    for resource in ("Task", "RequestGroup", "Provenance"):
        assert replayed[resource] == sent[resource]
    assert "New version only" not in op_again.text
    assert world.db.verify()["ok"]


@pytest.mark.parametrize("path", [JSON, OPERATION])
def test_an_unavailable_mapping_never_offers_a_replacement_or_untargeted_task(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    folder = tmp_path / "different"
    shutil.copytree(TRIAGE_DIR, folder)
    with TestClient(create_app(db_path=db_target, agents_paths=[folder])) as first:
        answer = first.post(path, headers=KEY, json=payload(path))
        decision_id = subject(path, answer.json())
    mapping = folder / "fhir" / "mapping.yaml"
    mapping.write_text(mapping.read_text().replace("Route a synthetic patient message", "New task"))
    with TestClient(create_app(db_path=db_target, agents_paths=[folder])) as second:
        monkeypatch.setattr(Decision, "decide_fhir", forbidden)
        replay = second.post(path, headers=KEY, json=payload(path))
        assert replay.headers[REPLAYED] == "true" and "New task" not in replay.text
        assert "retry-after" not in replay.headers
        if path == OPERATION:
            issue = outcome_of(replay, 409)[0]
            assert decision_id in issue["diagnostics"] and issue["code"] == "incomplete"
        else:
            assert replay.status_code == 200 and replay.json()["decision"]["id"] == decision_id
            assert "task" not in replay.json()
            assert replay.json()["replay"]["unavailable"]["task"] == "not_kept"


@pytest.mark.parametrize("path", [JSON, OPERATION])
def test_live_claim_rejects_a_contender_then_lease_takeover_fences_the_old_writer(
    db_target: str, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    at_record, resume = threading.Event(), threading.Event()
    record = AuditStore.record

    def pause(self: AuditStore, *args: Any, **kwargs: Any) -> str:
        if not at_record.is_set():
            at_record.set()
            assert resume.wait(30)
        return record(self, *args, **kwargs)

    monkeypatch.setattr(AuditStore, "record", pause)
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])) as a,
        TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])) as b,
        AuditStore(db_target) as store,
        ThreadPoolExecutor(max_workers=1) as thread,
    ):
        old = thread.submit(a.post, path, json=payload(path), headers=KEY)
        try:
            assert at_record.wait(30)
            [reserved] = rows(store)
            assert reserved["state"] == "reserved" and decided(store) == 0
            conflict = b.post(path, headers=KEY, json=payload(path))
            outcome_of(conflict, 409)
            assert 1 <= int(conflict.headers["Retry-After"]) <= 30
            set_row(store, "lease_until = 0")
            winner = b.post(path, headers=KEY, json=payload(path))
            assert winner.status_code == 200 and REPLAYED not in winner.headers
        finally:
            resume.set()
        stale = old.result(timeout=30)
        assert stale.headers[REPLAYED] == "true"
        decision = subject(path, winner.json())
        assert subject(path, stale.json()) == decision == reserved["ids"].split()[0]
        [committed] = rows(store)
        assert committed["state"] == "committed" and committed["generation"] == 1
        assert committed["ids"] == reserved["ids"] and committed["claim"] != reserved["claim"]
        assert decided(store) == 1 and kinds(store, decision) == ["decision.created"]
        assert store.verify()["ok"]
    integrated(db_target)
    verified(db_target, SIGNING_KEY)


@pytest.mark.parametrize("path", [JSON, OPERATION])
def test_key_ownership_current_permission_and_daily_cap(
    db_target: str, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    sign_in_on(monkeypatch, "off")
    monkeypatch.setenv("MENDARI_PRINCIPAL_DAILY_LIMIT", "1")
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])) as client,
        encrypted_store(db_target) as store,
    ):
        answers = set()
        for org in ("synthetic-a", "synthetic-a", "synthetic-b"):
            caller = store.create_api_key(name="ehr", role="service", org=org, created_by="test")
            headers = {**KEY, "authorization": f"Bearer {caller['key']}"}
            first = client.post(path, json=payload(path), headers=headers)
            assert first.status_code == 200 and REPLAYED not in first.headers, first.text
            again = client.post(path, json=payload(path), headers=headers)
            assert again.status_code == 200 and again.headers[REPLAYED] == "true"
            ident = subject(path, first.json())
            answers.add(ident)
            assert subject(path, again.json()) == ident
            capped = client.post(
                path, json=payload(path), headers={**headers, "Idempotency-Key": "new"}
            )
            outcome_of(capped, 429)
            assert store.revoke_api_key(caller["id"], revoked_by="test")
            outcome_of(client.post(path, json=payload(path), headers=headers), 401)
        assert len(answers) == len(rows(store)) == decided(store) == 3
        assert store.verify()["ok"]


@pytest.mark.parametrize("path", [DEMO_PATH, OPERATION])
def test_restart_takes_the_same_work_and_upstream_key_but_never_repeats_a_commit(
    db_target: str, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    sent: list[tuple[str, bytes]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append((request.headers["idempotency-key"], request.content))
        return httpx.Response(200, json=LIVE_ANSWER)

    transport = httpx.MockTransport(answer)
    init = AgentProvider.__init__

    def provider(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = httpx.Client(transport=transport)
        init(self, *args, **kwargs)

    monkeypatch.setattr(AgentProvider, "__init__", provider)
    monkeypatch.setenv("MENDARI_AGENT_URL", LIVE_URL)
    data = bundle(MESSAGES["AUTO"])
    body = parameters(DEMO, data) if path == OPERATION else data
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as first,
        AuditStore(db_target) as store,
        failpoints.install({"decision.record.before": failpoints.fail(lambda: StoreBusy("lock"))}),
    ):
        busy = first.post(path, headers=KEY, json=body)
        outcome_of(busy, 503)
        assert int(busy.headers["Retry-After"]) >= 1
        [before] = rows(store)
        assert before["state"] == "released" and decided(store) == 0 and len(sent) == 1
        for marker in (LIVE_URL, MESSAGES["AUTO"], sent[0][0], *KEY.values()):
            assert marker not in json.dumps(before)
    monkeypatch.setenv("MENDARI_AGENT_URL", "https://changed.example.test/service")
    with TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as other:
        conflict = other.post(path, headers=KEY, json=body)
        outcome_of(conflict, 409)
        assert "retry-after" not in conflict.headers and len(sent) == 1
    monkeypatch.setenv("MENDARI_AGENT_URL", LIVE_URL)
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as second,
        AuditStore(db_target) as store,
    ):
        new = second.post(path, headers=KEY, json=body)
        assert new.status_code == 200 and REPLAYED not in new.headers
        assert subject(path, new.json()) == before["ids"].split()[0]
        assert len(sent) == 2 and sent[0] == sent[1]
        assert sent[0][0].startswith("mendari-up1-")
        ledger = store.usage_ledger()
        assert ledger and ledger[0]["calls"] >= 1
        monkeypatch.setattr(AgentProvider, "live", forbidden)
        replay = second.post(path, headers=KEY, json=body)
        assert replay.headers[REPLAYED] == "true"
        assert len(sent) == 2 and store.usage_ledger() == ledger
        assert decided(store) == 1 and store.verify()["ok"]


def test_a_changed_prefetch_order_cannot_retarget_a_task(db_target: str) -> None:
    data = load("triage.json")
    patient, message = [item["resource"] for item in data["entry"]]
    message.pop("subject")
    another = {**patient, "id": "synthetic-another"}
    first = {"first": patient, "second": another, "message": message}
    changed = dict(reversed(first.items()))
    with TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])) as client:
        one = client.post(JSON, headers=KEY, json=first)
        assert one.json()["task"]["for"]["reference"] == "Patient/tr-p1"
        outcome_of(client.post(JSON, headers=KEY, json=changed), 422)
        still = client.post(JSON, headers=KEY, json=first)
        assert still.json()["task"]["for"]["reference"] == "Patient/tr-p1"


@pytest.mark.parametrize("path", [JSON, OPERATION])
def test_a_different_valid_record_or_modified_creation_cannot_answer_this_key(
    db_target: str, path: str
) -> None:
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])) as client,
        AuditStore(db_target) as store,
    ):
        one = client.post(path, headers=KEY, json=payload(path))
        first = rows(store)[0]
        two = client.post(path, headers={"Idempotency-Key": "other-key"}, json=payload(path))
        second = next(row for row in rows(store) if row["key_hash"] != first["key_hash"])
        assert subject(path, one.json()) != subject(path, two.json())
        with direct(db_target) as db:
            sql = "UPDATE idempotency_keys SET ids = ? WHERE key_hash = ?"
            db.all(sql, (second["ids"], first["key_hash"]))
            outcome_of(client.post(path, headers=KEY, json=payload(path)), 410)
            db.all(sql, (first["ids"], first["key_hash"]))
            db.all(
                "UPDATE audit_events SET created_at = ? WHERE decision_id = ?",
                ("2025-01-01T00:00:00+00:00", subject(path, one.json())),
            )
            outcome_of(client.post(path, headers=KEY, json=payload(path)), 410)
            assert decided(store) == 2


def test_reservation_guard_and_unknown_abort(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Lost(Exception):
        pass

    def interrupted(*args: Any, **kwargs: Any) -> None:
        raise Lost

    with (
        TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])) as client,
        AuditStore(db_target) as store,
    ):
        with monkeypatch.context() as patch:
            patch.setattr(AuditStore, "record", interrupted)
            with pytest.raises(Lost):
                client.post(JSON, headers=KEY, json=payload(JSON))
        [row] = rows(store)
        assert row["state"] == "reserved" and decided(store) == 0
        outcome_of(client.post(JSON, headers=KEY, json=payload(JSON)), 409)
        set_row(store, "lease_until = 0")
        answer = client.post(JSON, headers=KEY, json=payload(JSON))
        assert subject(JSON, answer.json()) == row["ids"].split()[0]
        assert decided(store) == 1


@pytest.mark.parametrize("action", ["commit", "release", "forget"])
def test_a_new_owner_at_the_same_generation_fences_the_old_fhir_worker(
    db_target: str, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """Purge and reinsertion can start again at generation zero."""
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])) as client,
        AuditStore(db_target) as store,
    ):
        replaced: list[dict[str, Any]] = []

        def stolen(*args: Any, **kwargs: Any) -> None:
            if not replaced:
                # Another owner's transaction lives outside this request's
                # kept-work tracker, including on the two abort paths.
                with direct(db_target) as db:
                    db.all("UPDATE idempotency_keys SET claim = 'replacement'")
                replaced.extend(rows(store))
            if action == "release":
                raise StoreBusy("lock")

        if action == "forget":

            def refuse(self: Decision, *args: Any, **kwargs: Any) -> None:
                stolen()
                raise StoreBusy("lock")

            monkeypatch.setattr(Decision, "decide_fhir", refuse)
        with failpoints.install({"decision.record.before": stolen}):
            response = client.post(JSON, headers=KEY, json=payload(JSON))
        outcome_of(response, 409 if action == "commit" else 503)
        assert response.headers["Retry-After"]
        assert len(replaced) == 1 and rows(store) == replaced
        assert decided(store) == 0


def test_an_older_installed_digest_survives_a_restart_beside_a_newer_version(
    db_target: str, tmp_path: Path
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    shutil.copytree(TRIAGE_DIR, first)
    shutil.copytree(TRIAGE_DIR, second)
    manifest = second / "agent.yaml"
    manifest.write_text(manifest.read_text().replace("version: 1.0.0", "version: 2.0.0", 1))
    with TestClient(create_app(db_path=db_target, agents_paths=[first])) as a:
        original = a.post(OPERATION, headers=KEY, json=payload(OPERATION))
        assert original.status_code == 200
    with TestClient(create_app(db_path=db_target, agents_paths=[first, second])) as b:
        outcome_of(b.post(OPERATION, json=payload(OPERATION)), 404)
        replay = b.post(OPERATION, headers=KEY, json=payload(OPERATION))
        assert replay.status_code == 200 and replay.json() == original.json()
        assert replay.headers[REPLAYED] == "true"


@pytest.mark.parametrize("path", [JSON, OPERATION])
def test_one_busy_lookup_never_permits_an_unkeyed_repeat(
    db_target: str, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    from mendari.core.idempotency import IdempotencyKeys

    with (
        TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])) as client,
        AuditStore(db_target) as store,
    ):
        first = client.post(path, headers=KEY, json=payload(path))
        assert first.status_code == 200

        def busy(*args: Any, **kwargs: Any) -> None:
            raise StoreBusy("connection")

        with monkeypatch.context() as patched:
            patched.setattr(IdempotencyKeys, "look_up", busy)
            patched.setattr(Decision, "decide_fhir", forbidden)
            refused = client.post(path, headers=KEY, json=payload(path))
            outcome_of(refused, 503)
            assert 1 <= int(refused.headers["retry-after"]) <= 3
        assert decided(store) == 1
        set_row(store, "expires_at = 0")
        fresh = client.post(path, headers=KEY, json=payload(path))
        assert fresh.status_code == 200 and REPLAYED not in fresh.headers
        assert subject(path, fresh.json()) != subject(path, first.json())
        assert decided(store) == 2
