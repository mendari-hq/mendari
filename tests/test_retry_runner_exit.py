# SPDX-License-Identifier: Apache-2.0
"""Read the debris of a real worker exit before opening a replacement application.

The observer is pytest, outside the dead process. Only the two lease clocks are
advanced, after the live conflict. The peer's receipts are in another SQLite file.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.client import CallFailed, Client
from mendari.core import clock
from mendari.providers.upstream import derive
from mendari.server.app import create_app
from tests.conftest import encrypted_store, postgres_target
from tests.support import retry_runner_exit as worker
from tests.support.registry import HTTPS
from tests.test_client_contract import Dropping, events_of
from tests.test_effect_receipts import AGENT, BASE, named
from tests.test_idempotency import decided, pooled_database, rows, set_row
from tests.test_store_jobs import _author, _copy, _dataset, _job
from tests.test_store_uploads import ORG_A, store_world
from tests.test_usage_ledger import LLM


@pytest.fixture(params=["sqlite", "postgres", "pooler"])
def target(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[str]:
    if request.param == "sqlite":
        yield str(tmp_path / "audit.db")
    else:
        with postgres_target() if request.param == "postgres" else pooled_database() as url:
            yield url


@pytest.fixture
def peer(tmp_path: Path) -> worker.Peer:
    return worker.Peer.create(tmp_path)


def charged(store: AuditStore, provider: str) -> int:
    # The two processes can run on different sides of local midnight.
    with store._db.snapshot() as db:
        return sum(
            int(row["calls"])
            for row in db.all("SELECT calls FROM provider_usage WHERE provider=?", (provider,))
        )


@pytest.mark.parametrize("stage", ["reserved", "metered"])
def test_a_dead_decision_keeps_its_id_and_draw_keys(
    target: str,
    peer: worker.Peer,
    stage: str,
    monkeypatch: pytest.MonkeyPatch,
    prepare_child_store: Callable[[str | Path], None],
) -> None:
    peer.prepare_agent()
    prepare_child_store(target)
    worker.exit_at(stage, target, peer)
    with AuditStore(target) as store:
        (before,) = rows(store)
        assert before["state"] == "reserved" and before["generation"] == 0 and before["claim"]
        assert before["result_kind"] == "decision" and before["lease_until"] > 0
        assert (
            before["status"] is None
            and before["route"] == "POST /api/agents/{namespace}/{name}/decide"
        )
        decision = before["ids"]
        assert decision and " " not in decision
        draws = [derive(decision, "reader", "answer", run, 0) for run in range(3)]
        assert len(set(draws)) == 3
        sent = draws if stage == "metered" else []
        assert peer.calls("agent") == sent
        assert peer.calls("reserved") == ([] if sent else [decision])
        assert peer.calls("metered") == ([decision] if sent else [])
        assert charged(store, "agent") == len(sent)
        assert not store.usage_ledger()
        assert decided(store) == events_of(store, "decision.created") == 0

        with worker.application(target, peer, monkeypatch) as app:
            headers = {"Idempotency-Key": worker.KEY}
            live = app.post(f"{BASE}/decide", json=worker.CASE, headers=headers)
            assert live.status_code == 409 and 1 <= int(live.headers["retry-after"]) <= 30
            assert not live.json().get("paid_again")
            assert rows(store) == [before] and peer.calls("agent") == sent
            set_row(store, "lease_until=0")
            with Client(str(app.base_url), transport=Dropping(app)) as client:
                made = client.decide(AGENT, worker.CASE, key=worker.KEY)
                assert not made.replayed and made.body["id"] == decision
                assert made.body["outcome"] == "AUTO"
                again = client.decide(AGENT, worker.CASE, key=worker.KEY)
                assert again.replayed and again.body["id"] == decision
        (after,) = rows(store)
        assert after["generation"] == 1 and after["claim"] != before["claim"]
        assert after["state"] == "committed" and after["ids"] == decision
        assert after["status"] == 200
        for field in ("key_hash", "fingerprint", "org", "principal", "route"):
            assert after[field] == before[field]
        assert peer.calls("agent") == sent + draws
        assert charged(store, "agent") == len(sent) + 3
        # The first process's meter never reached the record transaction.
        (usage,) = store.usage_ledger()
        assert (usage["purpose"], usage["provider_type"]) == ("decision", "agent")
        assert (usage["calls"], usage["priced_calls"]) == (3, 3)
        assert (usage["input_tokens"], usage["output_tokens"], usage["cost_usd"]) == (21, 9, 0.375)
        assert decided(store) == events_of(store, "decision.created") == 1
        assert store.verify(notes=True)["ok"]


def test_an_interrupted_paid_job_needs_fresh_consent(
    target: str, peer: worker.Peer, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker.model(peer, monkeypatch)
    with contextmanager(store_world)(target, peer.root, monkeypatch) as site:
        version = _copy(site)
        dataset = _dataset(site, version, n=1).json()["id"]
        job = _job(site, version=version, dataset={"id": dataset}, variants=LLM)["id"]
        cookie = _author(site)["cookie"]
    worker.exit_at("job", target, peer, job=job, cookie=cookie)
    with encrypted_store(target) as store:
        (step,) = rows(store)
        assert step["state"] == "reserved" and step["generation"] == 0
        assert step["org"] == ORG_A and step["status"] is None
        assert step["result_kind"] == "store_job.advance/1"
        # Phase, job, offset, size, case source and the original lack of consent.
        assert step["ids"].split()[1:7] == ["working", job, "0", "1", "ordinary", "0"]
        with store._db.snapshot() as db:
            (row,) = db.all("SELECT * FROM store_jobs WHERE id=?", (job,))
            assert not db.all("SELECT id FROM eval_reports")
        assert row["state"] == "running" and row["claim"].startswith("step:")
        assert peer.calls("claim") == [row["claim"]]
        assert row["claimed_until"] and row["done"] == 0 and not row["report_id"]
        (request,) = peer.calls("model")
        assert peer.calls("job") == [job] and charged(store, "llm") == 1
        assert not store.usage_ledger() and events_of(store, "eval.recorded") == 0
        with TestClient(
            create_app(db_path=target, budget_limits={"llm": 200}), base_url=HTTPS
        ) as app:
            live = app.post(
                f"/api/store/jobs/{job}/advance",
                headers={"cookie": cookie, "x-mendari-request": "1", "Idempotency-Key": worker.KEY},
                json={},
            )
            assert live.status_code == 409 and "retry-after" in live.headers
            assert rows(store) == [step] and peer.calls("model") == [request]
            set_row(store, "lease_until=0")
            with store._db.session(exclusive=False) as db:
                db.all(
                    "UPDATE store_jobs SET claimed_until='2000-01-01T00:00:00+00:00' WHERE id=?",
                    (job,),
                )
            with Client(
                HTTPS, session_cookie=cookie, organization=ORG_A, transport=Dropping(app)
            ) as client:
                pauses = []
                for key in (worker.KEY, "check-again"):
                    with pytest.raises(CallFailed) as refused:
                        client.advance_job(job, key=key)
                    answer = refused.value.answer
                    assert answer.status == 503 and answer.body["paid_again"] is True
                    assert answer.retry_after_s is None
                    pauses.append(answer.body["pause"])
                pause = pauses[0]
                assert pause and pauses == [pause, pause]
                with pytest.raises(CallFailed) as changed:
                    client.advance_job(job, key="stale", pay_again=True, pause="0" * 64)
                assert changed.value.answer.status == 409
                assert peer.calls("model") == [request] and charged(store, "llm") == 1
                assert not store.usage_ledger()
                done = client.advance_job(job, key="confirmed", pay_again=True, pause=pause)
                assert done.body["state"] == "done" and done.body["done"] == 1
                again = client.advance_job(job, key="confirmed", pay_again=True, pause=pause)
                assert again.replayed and again.body["report_id"] == done.body["report_id"]
        assert peer.calls("model") == [request, request] and charged(store, "llm") == 2
        with store._db.snapshot() as db:
            assert db.all("SELECT id FROM eval_reports") == [{"id": done.body["report_id"]}]
            quotas = db.all(
                "SELECT count FROM org_usage WHERE org=? AND metric='eval_llm'", (ORG_A,)
            )
        assert sum(row["count"] for row in quotas) == 2
        (usage,) = store.usage_ledger()
        assert (usage["purpose"], usage["calls"], usage["priced_calls"]) == ("evaluation", 1, 1)
        assert events_of(store, "eval.recorded") == 1 and store.verify(notes=True)["ok"]


def receipts(store: AuditStore, decision: str, action: str, start: str) -> list[str]:
    item = store.get(decision)
    assert item is not None
    outcomes = []
    for event in item["events"]:
        if event["event"] == "action.effected":
            payload = event["payload"]
            assert (payload["action_id"], payload["start_id"]) == (action, start)
            outcomes.append(payload["outcome"])
    return outcomes


@pytest.mark.parametrize("stage", ["start", "effect", "receipt"])
def test_the_runner_cannot_start_again_and_only_reports_known_work(
    target: str,
    peer: worker.Peer,
    stage: str,
    monkeypatch: pytest.MonkeyPatch,
    prepare_child_store: Callable[[str | Path], None],
) -> None:
    peer.prepare_agent()
    prepare_child_store(target)
    worker.exit_at(stage, target, peer)
    with AuditStore(target) as store:
        assert decided(store) == events_of(store, "action.started") == 1
        (decision,) = [row["ids"] for row in rows(store) if row["result_kind"] == "decision"]
        item = store.get(decision)
        assert item is not None
        contact = named(item, "send_template")
        action, start = contact["id"], contact["start"]["start_id"]
        assert (
            action and start and contact["state"] == ("done" if stage == "receipt" else "started")
        )
        (start_key,) = peer.calls("start")
        assert len(peer.calls("receipt")) == int(stage == "receipt")
        executed = [] if stage == "start" else [action]
        assert peer.calls("effect") == peer.effects() == executed
        expected = ["done"] if stage == "receipt" else []
        assert receipts(store, decision, action, start) == expected
        later = clock.utc_now() + timedelta(hours=2)
        unresolved = store.unresolved_effects(now=later)["started"]
        assert [(r["decision_id"], r["action_id"], r["start_id"]) for r in unresolved] == (
            [] if expected else [(decision, action, start)]
        )

        with (
            worker.application(target, peer, monkeypatch) as app,
            Client(str(app.base_url), transport=Dropping(app)) as client,
        ):
            replay = client.decide(AGENT, worker.CASE, key=worker.KEY)
            assert replay.replayed and replay.body["id"] == decision
            original = client.start(action, decision_id=decision, key=start_key)
            assert original.replayed and original.body["start_id"] == start
            refused = client.run_action(
                replay.body, "send_template", peer.effect, arguments={"template": "received"}
            )
            assert not refused.ran and refused.action_id == action
            assert (refused.disposition, refused.reason) == ("not_started", "started")
            conflict = client.start(action, decision_id=decision)
            assert conflict.status == 409 and conflict.body["start_id"] == start
            assert receipts(store, decision, action, start) == expected
            if executed:
                if stage == "effect":
                    client.receipt(action, decision_id=decision, start_id=start, outcome="unknown")
                    expected = ["unknown", "done"]
                key = peer.calls("receipt")[0] if stage == "receipt" else "late"
                done = client.receipt(
                    action, decision_id=decision, start_id=start, outcome="done", key=key
                )
                assert done.replayed is (stage == "receipt")
                again = client.receipt(
                    action, decision_id=decision, start_id=start, outcome="done", key=key
                )
                assert again.replayed and again.body["receipt_id"] == done.body["receipt_id"]
                with pytest.raises(CallFailed) as failed:
                    client.receipt(action, decision_id=decision, start_id=start, outcome="failed")
                assert failed.value.answer.status == 409
        assert peer.calls("effect") == peer.effects() == executed
        assert events_of(store, "action.started") == 1
        assert receipts(store, decision, action, start) == expected
        assert store.unresolved_effects(now=later)["started"] == ([] if executed else unresolved)
        assert store.verify(notes=True)["ok"]
