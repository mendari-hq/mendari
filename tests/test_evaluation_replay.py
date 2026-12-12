# SPDX-License-Identifier: Apache-2.0
"""Synchronous evaluations under ADR-0037. Only synthetic cases and in-memory HTTP."""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import retrying
from mendari.client import CallFailed, Client
from mendari.core import db, failpoints
from mendari.core.audit import AuditStore
from mendari.core.decision import Decision
from mendari.errors import StoreBusy
from mendari.evals import harness
from mendari.evals.ledger import Ledger
from mendari.evals.result import result_from_ledger, result_of, result_sha256
from mendari.providers import upstream
from mendari.providers.agent import AgentProvider
from mendari.server import agent_routes
from mendari.server.app import create_app
from mendari.server.auth import person_id
from tests.conftest import (
    CALM_ANSWERS,
    CALM_URL,
    CALM_VERSION,
    TRIAGE_DIR,
    encrypted_store,
    member,
)
from tests.support.registry import HTTPS
from tests.test_busy_evaluations import EVALS, steady
from tests.test_client_contract import URL, Dropping, events_of
from tests.test_idempotency import decided, pooled_database, rows, set_row
from tests.test_idempotency_routes import offline
from tests.test_record_write import cut
from tests.test_written_routes import memberships

AGENT = "mendari-test/triage"
TEMPLATE = "/api/agents/{namespace}/{name}/evals"
KEY = {"Idempotency-Key": "synthetic-evaluation-key"}
BODY = {"dataset": "examples", "limit": 2}
REMOTE = {"router": "agent", "screen": "repeated"}
REPLAY = {"complete": True, "unavailable": {}}
USAGE = {"input_tokens": 12, "output_tokens": 7, "cost_usd": 0.125}


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    offline(monkeypatch)
    monkeypatch.setattr(retrying, "_pause", lambda seconds: None)


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Four paid sends per case, with independent slot and repeat coordinates."""
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        questions = json.loads(request.content)["questions"]
        answers = {q["key"]: CALM_ANSWERS[q["key"]] for q in questions}
        return httpx.Response(
            200,
            json={
                "answers": answers,
                "model": "calm-agent",
                "service_version": CALM_VERSION,
                "usage": USAGE,
            },
        )

    init = AgentProvider.__init__

    def local(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = httpx.Client(transport=httpx.MockTransport(answer))
        init(self, *args, **kwargs)

    monkeypatch.setenv("MENDARI_AGENT_URL", CALM_URL)
    monkeypatch.setattr(AgentProvider, "__init__", local)
    return sent


def remote(target: str, *, budget: int = 100, **options: Any) -> TestClient:
    return steady(target, providers=REMOTE, budget_limits={"agent": budget}, **options)


def counted(store: AuditStore, n: int) -> None:
    assert store.usage("agent") == n
    [usage] = store.usage_ledger()
    assert (usage["purpose"], usage["provider_type"]) == ("evaluation", "agent")
    assert usage["calls"] == usage["priced_calls"] == n
    for name, unit in USAGE.items():
        assert usage[name] == unit * n


def check_report(store: AuditStore, answer: dict[str, Any]) -> None:
    assert decided(store) == 0
    assert events_of(store, "eval.recorded") == 1
    with store._db.session(exclusive=False) as session:
        [saved] = session.all("SELECT * FROM eval_reports")
    assert saved["id"] == answer["run"]["id"]
    report = json.loads(saved["report"])
    assert report == {k: v for k, v in answer.items() if k not in ("figures", "replay")}
    ledger = Ledger.loads(saved["ledger"].encode("ascii"))
    assert ledger.id == report["ledger"]["id"]
    result = result_from_ledger(ledger)
    assert result == result_of(report)
    assert result_sha256(result) == report["result_sha256"]
    assert store.verify()["ok"]


def forbidden(*args: Any, **kwargs: Any) -> Any:
    pytest.fail("a committed or refused request did new work")


def test_history_survives_a_changed_benchmark_and_a_restart(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request]
) -> None:
    original = {"dataset": {"name": "reference"}, "questions": {}}
    monkeypatch.setattr(agent_routes, "benchmark", lambda _: original)
    with remote(db_target) as client, AuditStore(db_target) as store:
        first = client.post(EVALS, json=BODY, headers=KEY)
        assert first.status_code == 200 and "Idempotent-Replayed" not in first.headers, first.text
        report = first.json()
        assert report["comparison"] and report["figures"]
        check_report(store, report)
        [row] = rows(store)
        run_id = report["run"]["id"]
        assert uuid.UUID(run_id).version == 4 and row["ids"].split()[0] == run_id
        assert row["state"] == "committed" and row["status"] == 200
        assert all(value not in json.dumps(row) for value in (*KEY.values(), "examples", CALM_URL))
        assert len(calls) == 8
        expected = {
            upstream.derive(upstream.case_scope(run_id, case), slot, "answer", repeat, 0)
            for case in range(2)
            for slot, repeats in (("router", 1), ("screen", 3))
            for repeat in range(repeats)
        }
        assert {r.headers["idempotency-key"] for r in calls} == expected
        counted(store, 8)
    # Reopen the same database after the active configuration and benchmark changed.
    with steady(db_target) as second, AuditStore(db_target) as store:
        monkeypatch.setattr(Decision, "decide", forbidden)
        monkeypatch.setattr(agent_routes, "benchmark", forbidden)
        again = second.post(
            EVALS,
            json=dict(reversed(list(BODY.items()))),
            headers={"Idempotency-Key": '"synthetic-evaluation-key"'},
        )
        assert again.status_code == 200 and again.headers["Idempotent-Replayed"] == "true"
        assert again.json() == {**report, "replay": REPLAY}
        assert len(calls) == 8 and rows(store) == [row]
        counted(store, 8)
        check_report(store, report)


def test_key_is_optional_and_binds_body_path_and_operation(
    db_target: str, calls: list[httpx.Request]
) -> None:
    with remote(db_target) as client, AuditStore(db_target) as store:
        for headers in ([*KEY.items(), *KEY.items()], {"Idempotency-Key": '"invalid'}):
            invalid = client.post(EVALS, json=BODY, headers=headers)
            assert invalid.status_code == 400 and "synthetic-evaluation-key" not in invalid.text
        assert client.post(EVALS, json={}, headers=KEY).status_code == 422
        assert not rows(store) and not calls
        first = client.post(EVALS, json=BODY, headers=KEY)
        assert first.status_code == 200, first.text
        for path, body in (
            (EVALS, {**BODY, "limit": 1}),
            (EVALS, {**BODY, "providers": {"router": "rules"}}),
            (EVALS + "?changed=1", BODY),
            (EVALS.replace("triage", "changed"), BODY),
            (EVALS.replace("evals", "decide"), BODY),
        ):
            mismatch = client.post(path, json=body, headers=KEY)
            assert mismatch.status_code == 422 and "retry-after" not in mismatch.headers
        assert len(calls) == 8
        fresh = [client.post(EVALS, json=BODY, headers=h) for h in ({}, {"Idempotency-Key": "b"})]
        assert len({r.json()["run"]["id"] for r in (first, *fresh)}) == 3
        assert len(rows(store)) == 2 and len(calls) == 24
        counted(store, 24)


def test_current_permission_principal_org_and_browser_pin(
    monkeypatch: pytest.MonkeyPatch, db_target: str
) -> None:
    memberships(monkeypatch)
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR]), base_url=HTTPS) as app,
        encrypted_store(db_target) as store,
    ):
        ids = set()
        for sub, org in (("one", "a"), ("two", "a"), ("one", "b")):
            headers = {**KEY, **member(store, sub=sub, org=org, roles=["admin"])}
            first = app.post(EVALS, json=BODY, headers=headers)
            assert first.status_code == 200, first.text
            ids.add(first.json()["run"]["id"])
            same = app.post(EVALS, json=BODY, headers=headers)
            assert same.json() == {**first.json(), "replay": REPLAY}
        assert len(ids) == len(rows(store)) == 3
        wrong = app.post(EVALS, json=BODY, headers={**headers, "X-Mendari-Principal": "other"})
        assert wrong.status_code == 409 and "retry-after" not in wrong.headers
        membership = store.membership_in_force(person_id("https://idp.example.org", "one"), "b")
        assert membership
        store.set_membership_roles(membership["id"], ["viewer"], org="b", changed_by="test")
        assert app.post(EVALS, json=BODY, headers=headers).status_code == 403
        nobody = {**KEY, **member(store, sub="none", org=None)}
        assert app.post(EVALS, json=BODY, headers=nobody).status_code == 403
        assert events_of(store, "eval.recorded") == 3


def busy(*args: Any, **kwargs: Any) -> Any:
    raise StoreBusy("lock")


def unsaved(client: TestClient, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(AuditStore, "save_report", busy)
        patch.setattr(harness, "due", lambda seconds: 0.0)
        result = client.post(EVALS, json=body, headers=KEY)
    assert result.status_code == 503 and result.json()["error"] == "EvaluationUnrecorded", (
        result.text
    )
    assert "retry-after" not in result.headers and result.json()["paid_again"]
    assert "paid" in result.json()["detail"] and "again" in result.json()["detail"]


def test_interrupted_save_restarts_same_cases_even_after_an_unsuccessful_takeover(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request], tmp_path: Path
) -> None:
    local = tmp_path / "site.jsonl"
    data = (TRIAGE_DIR / "data" / "examples.jsonl").read_bytes()
    local.write_bytes(data)
    body = {**BODY, "dataset": "site"}
    with remote(db_target, datasets_dir=tmp_path) as client, AuditStore(db_target) as store:
        unsaved(client, monkeypatch, body)
        [row] = rows(store)
        assert row["state"] == "released" and len(row["ids"].split()) >= 2
        assert not store.reports() and not events_of(store, "eval.recorded")
        counted(store, 8)
        # Even a change after the limit changes the identity of the whole dataset.
        for changed in (data + b"\n", None):
            if changed is None:
                local.unlink()
            else:
                local.write_bytes(changed)
            moved = client.post(EVALS, json=body, headers=KEY)
            assert moved.status_code == 409 and "retry-after" not in moved.headers, moved.text
            assert rows(store)[0]["ids"] == row["ids"]
        local.write_bytes(data)
        with steady(db_target, datasets_dir=tmp_path) as other:
            moved = other.post(EVALS, json=body, headers=KEY)
            assert moved.status_code == 409 and "retry-after" not in moved.headers
        assert len(calls) == 8
        again = client.post(EVALS, json=body, headers=KEY)
        assert again.status_code == 200 and again.json()["run"]["id"] == row["ids"].split()[0]
        assert len(calls) == 16
        batches = [
            sorted((r.headers["idempotency-key"], r.content) for r in group)
            for group in (calls[:8], calls[8:])
        ]
        assert batches[0] == batches[1]
        counted(store, 16)
        check_report(store, again.json())


def test_a_cut_run_charges_only_sends_and_is_never_automatically_paid_again(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request]
) -> None:
    monkeypatch.setattr(agent_routes, "EVAL_WORKERS", 1)
    with remote(db_target, budget=3) as client, AuditStore(db_target) as store:
        stopped = client.post(EVALS, json=BODY, headers=KEY)
        assert stopped.status_code == 429, stopped.text
        assert stopped.json()["error"] == "EvaluationCut"
        assert stopped.json()["paid_again"] and "retry-after" not in stopped.headers
        assert len(calls) == 3 and not store.reports() and not events_of(store, "eval.recorded")
        counted(store, 3)
        [released] = rows(store)
        assert released["state"] == "released"
    with remote(db_target) as client, AuditStore(db_target) as store:
        again = client.post(EVALS, json=BODY, headers=KEY)
        assert again.status_code == 200 and len(calls) == 11
        assert again.json()["run"]["id"] == released["ids"].split()[0]
        assert [r.headers["idempotency-key"] for r in calls[:3]] == [
            r.headers["idempotency-key"] for r in calls[3:6]
        ]
        counted(store, 11)
        check_report(store, again.json())


@pytest.mark.parametrize("fault", ["before", "after", "missing-counts"])
def test_only_the_report_commit_is_cut_and_its_usage_is_not_added_twice(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request], fault: str
) -> None:
    interrupted: list[str] = []
    save = AuditStore.save_report

    def cut_once(name: str, context: Any) -> None:
        if not interrupted:
            interrupted.append(name)
            raise StoreBusy("statement")

    def cutting(self: AuditStore, *args: Any, **kwargs: Any) -> None:
        with failpoints.install({f"db.commit.{fault}": cut_once}):
            save(self, *args, **kwargs)

    if fault == "missing-counts":
        session = db.PostgresSession if db_target.startswith("postgres") else db.SqliteSession
        real = session.commit_with

        def no_counts(self: Any, *args: Any, **kwargs: Any) -> Any:
            found = real(self, *args, **kwargs)
            if "audit_events" in self.staged and any(
                event["event"] == "eval.recorded" for event in self.staged["audit_events"][2]
            ):
                interrupted.append("committed")
                self.counts = None
            return found

        monkeypatch.setattr(session, "commit_with", no_counts)
    else:
        monkeypatch.setattr(AuditStore, "save_report", cutting)
    with remote(db_target) as client, AuditStore(db_target) as store:
        first = client.post(EVALS, json=BODY, headers=KEY)
        assert first.status_code == 200 and len(interrupted) == 1, first.text
        again = client.post(EVALS, json=BODY, headers=KEY)
        assert again.json() == {**first.json(), "replay": REPLAY}
        assert len(calls) == 8
        counted(store, 8)
        check_report(store, again.json())


def test_a_fenced_worker_writes_only_its_own_usage_and_reads_the_winner(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request]
) -> None:
    ready, release = threading.Event(), threading.Event()
    save = AuditStore.save_report

    def pause(self: AuditStore, *args: Any, **kwargs: Any) -> None:
        if not ready.is_set():
            ready.set()
            assert release.wait(10)
        save(self, *args, **kwargs)

    monkeypatch.setattr(AuditStore, "save_report", pause)
    with (
        remote(db_target) as a,
        remote(db_target) as b,
        AuditStore(db_target) as store,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        slow = pool.submit(a.post, EVALS, json=BODY, headers=KEY)
        try:
            assert ready.wait(10) or slow.done()
            [first] = rows(store)
            assert first["state"] == "reserved" and len(first["ids"].split()) >= 2
            assert 120000 < first["lease_until"] - first["created_at"] < 300000
            held = b.post(EVALS, json=BODY, headers=KEY)
            assert held.status_code == 409 and 1 <= int(held.headers["retry-after"]) <= 30
            assert len(calls) == 8
            set_row(store, "lease_until = 0")
            winner = b.post(EVALS, json=BODY, headers=KEY)
            assert winner.status_code == 200 and "Idempotent-Replayed" not in winner.headers
        finally:
            release.set()
        stale = slow.result(timeout=10)
        assert stale.headers["Idempotent-Replayed"] == "true"
        assert stale.json() == {**winner.json(), "replay": REPLAY}
        assert len(calls) == 16 and len({r.headers["idempotency-key"] for r in calls}) == 8
        counted(store, 16)
        check_report(store, winner.json())


@pytest.mark.parametrize("pooled", [False, True])
def test_lost_postgres_commit_reply(
    pooled: bool, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request]
) -> None:
    from tests.conftest import postgres_target

    save = AuditStore.save_report
    pids: list[int] = []
    with pooled_database() if pooled else postgres_target() as target:

        def cutting(self: AuditStore, *args: Any, **kwargs: Any) -> None:
            with failpoints.install({"db.commit.sent": cut(completed=True, url=target, pids=pids)}):
                save(self, *args, **kwargs)

        monkeypatch.setattr(AuditStore, "save_report", cutting)
        with remote(target) as client, AuditStore(target) as store:
            result = client.post(EVALS, json=BODY, headers=KEY)
            assert result.status_code == 200 and len(pids) == 1, result.text
            assert len(calls) == 8
            counted(store, 8)
            check_report(store, result.json())


@pytest.mark.parametrize("broken", ["ids", "status", "route", "kind", "report", "ledger", "event"])
def test_bad_history_never_substitutes_a_new_run(
    db_target: str, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    with steady(db_target) as client, AuditStore(db_target) as store:
        first = client.post(EVALS, json=BODY, headers=KEY)
        assert first.status_code == 200
        with store._db.session(exclusive=False) as session:
            if broken == "report":
                changed = {**first.json(), "comparison": {"status": "synthetic-substitute"}}
                session.all("UPDATE eval_reports SET report = ?", (json.dumps(changed),))
            elif broken == "ledger":
                session.all("UPDATE eval_reports SET ledger = 'broken'")
            elif broken == "event":
                session.all("UPDATE audit_events SET payload = '{}' WHERE event = 'eval.recorded'")
            else:
                session.all(
                    "UPDATE idempotency_keys SET "
                    + {
                        "ids": "ids = 'bogus'",
                        "status": "status = 201",
                        "route": "route = 'POST /other'",
                        "kind": "result_kind = 'notice'",
                    }[broken]
                )
        monkeypatch.setattr(Decision, "decide", forbidden)
        gone = client.post(EVALS, json=BODY, headers=KEY)
        assert gone.status_code == 410 and "retry-after" not in gone.headers, gone.text
        assert "synthetic-substitute" not in gone.text and "broken" not in gone.text


@pytest.mark.parametrize("drop", ["before", "after", "body"])
def test_client_retries_one_logical_evaluation(
    db_target: str, calls: list[httpx.Request], drop: str
) -> None:
    with remote(db_target) as app, AuditStore(db_target) as store:
        engine = Dropping(app)
        sent: list[httpx.Request] = []

        def cut_body() -> Iterator[bytes]:
            yield b'{"run":'
            raise httpx.ReadError("cut during body")

        def serve(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            if len(sent) == 1 and drop == "before":
                raise httpx.ConnectError("lost before dispatch")
            response = engine.handle_request(request)
            if len(sent) == 1:
                if drop == "after":
                    raise httpx.ReadTimeout("lost after commit")
                return httpx.Response(200, content=cut_body())
            return response

        with Client(URL, transport=httpx.MockTransport(serve)) as caller:
            answer = caller.evaluate(AGENT, "examples", limit=2, providers=REMOTE)
        assert answer.status == 200 and answer.replayed is (drop != "before")
        assert answer.key and uuid.UUID(answer.key).version == 4
        assert len(sent) == 2 and all(r.headers["idempotency-key"] == answer.key for r in sent)
        assert all(json.loads(r.content) == {**BODY, "providers": REMOTE} for r in sent)
        assert not answer.unavailable and len(calls) == 8
        check_report(store, answer.body)
        counted(store, 8)


@pytest.mark.parametrize("status", [400, 401, 403, 409, 410, 422, 429, 503])
def test_client_never_retries_terminal_or_paid_work(status: int) -> None:
    sent: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["idempotency-key"])
        return httpx.Response(
            status, json={"detail": "refused", "paid_again": status in (429, 503)}
        )

    with Client(URL, transport=httpx.MockTransport(serve)) as caller, pytest.raises(CallFailed):
        caller.evaluate(AGENT, "examples", key="one-request")
    assert sent == ["one-request"]


def test_contract_covers_replay_and_paid_refusal(tmp_path: Path) -> None:
    with steady(str(tmp_path / "api.db")) as client:
        op = client.get("/openapi.json").json()["paths"][TEMPLATE]["post"]
        assert any(p["name"] == "Idempotency-Key" for p in op["parameters"])
        responses = op["responses"]
        assert {"200", "400", "409", "410", "422", "429", "503"} <= responses.keys()
        assert "Idempotent-Replayed" in responses["200"]["headers"]
        success = responses["200"]["content"]["application/json"]["schema"]
        assert "replay" in json.dumps(success) and "complete" in json.dumps(success)
        for status in ("409", "429", "503"):
            assert "Retry-After" in responses[status]["headers"]
        for status in ("429", "503"):
            assert "paid_again" in json.dumps(responses[status])


@pytest.mark.parametrize("where", ["worker", "build", "before", "after"])
def test_a_bug_does_not_drop_or_duplicate_any_completed_sends(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request], where: str
) -> None:
    monkeypatch.setattr(agent_routes, "EVAL_WORKERS", 1)
    save = AuditStore.save_report
    answered = AgentProvider.answer_once

    def interrupt(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("synthetic interruption")

    def worker(self: AgentProvider, *args: Any, **kwargs: Any) -> Any:
        result = answered(self, *args, **kwargs)
        if len(calls) == 5:  # one complete case + the first send of the next
            interrupt()
        return result

    def cutting(self: AuditStore, *args: Any, **kwargs: Any) -> None:
        with failpoints.install({f"db.commit.{where}": interrupt}):
            save(self, *args, **kwargs)

    with remote(db_target) as app, AuditStore(db_target) as store:
        with monkeypatch.context() as patch:
            if where == "worker":
                patch.setattr(AgentProvider, "answer_once", worker)
            elif where == "build":
                patch.setattr(harness, "build_evaluation", interrupt)
            else:
                patch.setattr(AuditStore, "save_report", cutting)
            with pytest.raises(RuntimeError, match="synthetic interruption"):
                app.post(EVALS, json=BODY, headers=KEY)
        assert len(calls) == (5 if where == "worker" else 8)
        counted(store, len(calls))
        assert len(store.reports()) == (1 if where == "after" else 0)
        if where == "after":
            replay = app.post(EVALS, json=BODY, headers=KEY)
            assert replay.headers["idempotent-replayed"] == "true" and len(calls) == 8
            counted(store, 8)


def test_a_known_save_that_later_raises_busy_is_not_charged_again(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request]
) -> None:
    save = AuditStore.save_report

    def lost(self: AuditStore, *args: Any, **kwargs: Any) -> None:
        save(self, *args, **kwargs)
        raise StoreBusy("connection")

    with remote(db_target) as app, AuditStore(db_target) as store:
        monkeypatch.setattr(AuditStore, "save_report", lost)
        monkeypatch.setattr(harness, "due", lambda _: 0.0)
        response = app.post(EVALS, json=BODY, headers=KEY)
        assert response.status_code == 200, response.text
        assert len(calls) == 8
        counted(store, 8)
        check_report(store, response.json())


def test_an_unresolved_submission_holds_its_lease_and_never_assumes_rollback(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request]
) -> None:
    session = db.PostgresSession if db_target.startswith("postgres") else db.SqliteSession
    real = session.commit_with

    def unknown(self: Any, *args: Any, **kwargs: Any) -> Any:
        if any(
            e["event"] == "eval.recorded" for e in self.staged.get("audit_events", ((), (), ()))[2]
        ):
            self.commit_started = True
            raise RuntimeError("unknown outcome")
        return real(self, *args, **kwargs)

    with remote(db_target) as app, AuditStore(db_target) as store:
        with monkeypatch.context() as patch:
            patch.setattr(session, "commit_with", unknown)
            patch.setattr(AuditStore, "add_usage", forbidden)
            with pytest.raises(RuntimeError, match="unknown outcome"):
                app.post(EVALS, json=BODY, headers=KEY)
        [row] = rows(store)
        assert row["state"] == "reserved" and not store.reports()
        busy_answer = app.post(EVALS, json=BODY, headers=KEY)
        assert busy_answer.status_code == 409 and int(busy_answer.headers["retry-after"]) > 0
        assert len(calls) == 8


def test_the_run_has_one_wall_deadline_distinct_from_case_deadlines(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request]
) -> None:
    from mendari.providers import deadline

    now = [100.0]
    monkeypatch.setattr(agent_routes, "EVAL_WORKERS", 1)
    monkeypatch.setattr(deadline, "_now", lambda: now[0])
    original = Decision.decide

    def advance(self: Decision, *args: Any, **kwargs: Any) -> Any:
        answer = original(self, *args, **kwargs)
        now[0] += 300  # a stall between cases, longer than the entire lease
        return answer

    monkeypatch.setattr(Decision, "decide", advance)
    with remote(db_target) as app, AuditStore(db_target) as store:
        ended = app.post(EVALS, json=BODY, headers=KEY)
        assert ended.status_code == 503 and "retry-after" not in ended.headers, ended.text
        assert ended.json()["paid_again"] and "limit" in ended.json()["detail"]
        assert len(calls) == 4 and not store.reports()
        counted(store, 4)
