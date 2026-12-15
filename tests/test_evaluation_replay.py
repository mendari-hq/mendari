# SPDX-License-Identifier: Apache-2.0
"""Synchronous evaluations under ADR-0037. Only synthetic cases and in-memory HTTP."""

from __future__ import annotations

import json
import threading
import uuid
from asyncio import CancelledError
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from mendari import retrying
from mendari.client import AnswerTooLarge, CallFailed, Client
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
    offline(monkeypatch, allow_test_db=True)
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
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request], triage: Decision
) -> None:
    original = harness.evaluate(triage, harness.declared_dataset(triage.agent, "test").head(4))
    monkeypatch.setattr(agent_routes, "benchmark", lambda _: original)
    with remote(db_target) as client, AuditStore(db_target) as store:
        first = client.post(EVALS, json=BODY, headers=KEY)
        assert first.status_code == 200 and "Idempotent-Replayed" not in first.headers, first.text
        report = first.json()
        assert report["comparison"]["baseline"]["dataset"]["name"] == "test"
        assert report["figures"]["comparison"] is not None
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
        for headers in (
            [*KEY.items(), *KEY.items()],
            [*KEY.items(), ("x-mendari-org", "a"), ("x-mendari-org", "b")],
            {"Idempotency-Key": '"invalid'},
        ):
            invalid = client.post(EVALS, json=BODY, headers=headers)
            assert invalid.status_code == 400 and "synthetic-evaluation-key" not in invalid.text
        assert client.post(EVALS, json={}, headers=KEY).status_code == 422
        assert client.post(EVALS, json={"dataset": "absent"}, headers=KEY).status_code == 404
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
        set_row(store, "expires_at = 0")
        renewed = client.post(EVALS, json=BODY, headers=KEY)
        assert renewed.json()["run"]["id"] != first.json()["run"]["id"]
        assert len(calls) == 32 and len({r.headers["idempotency-key"] for r in calls}) == 32
        counted(store, 32)


def test_current_permission_principal_org_and_browser_pin(
    monkeypatch: pytest.MonkeyPatch, db_target: str
) -> None:
    memberships(monkeypatch)
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR]), base_url=HTTPS) as app,
        encrypted_store(db_target) as store,
    ):
        ids = set()
        for sub, org in (("one", "org-a"), ("two", "org-a"), ("one", "org-b")):
            headers = {**KEY, **member(store, sub=sub, org=org, roles=["admin"])}
            first = app.post(EVALS, json=BODY, headers=headers)
            assert first.status_code == 200, first.text
            ids.add(first.json()["run"]["id"])
            same = app.post(EVALS, json=BODY, headers=headers)
            assert same.json() == {**first.json(), "replay": REPLAY}
        assert len(ids) == len(rows(store)) == 3
        with Client(
            HTTPS, session_cookie=headers["cookie"], organization="org-b", transport=Dropping(app)
        ) as caller:
            answer = caller.evaluate(AGENT, "examples", limit=2, key=KEY["Idempotency-Key"])
            assert answer.replayed and answer.body == same.json()
        wrong = app.post(EVALS, json=BODY, headers={**headers, "X-Mendari-Principal": "other"})
        assert wrong.status_code == 409 and "retry-after" not in wrong.headers
        membership = store.membership_in_force(person_id("https://idp.example.org", "one"), "org-b")
        assert membership
        member(store, sub="remaining-admin", org="org-b", roles=["admin"])
        store.set_membership_roles(membership["id"], ["viewer"], org="org-b", changed_by="test")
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


@pytest.mark.parametrize("fault", ["before", "after", "missing-counts", "busy-read", "lost-read"])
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

    if fault not in ("before", "after"):
        session = db.PostgresSession if db_target.startswith("postgres") else db.SqliteSession
        real = session.commit_with

        def no_counts(self: Any, *args: Any, **kwargs: Any) -> Any:
            saving = "audit_events" in self.staged and any(
                event["event"] == "eval.recorded" for event in self.staged["audit_events"][2]
            )
            found = real(self, *args, **kwargs)
            if saving:
                interrupted.append("committed")
                self.counts = None
            return found

        monkeypatch.setattr(session, "commit_with", no_counts)
    else:
        monkeypatch.setattr(AuditStore, "save_report", cutting)
    with remote(db_target) as client, AuditStore(db_target) as store:
        with monkeypatch.context() as patch:
            if fault in ("busy-read", "lost-read"):
                patch.setattr(
                    AuditStore,
                    "_saved_evaluation",
                    busy if fault == "busy-read" else lambda *args: None,
                )
            first = client.post(EVALS, json=BODY, headers=KEY)
        assert len(interrupted) == 1
        again = client.post(EVALS, json=BODY, headers=KEY)
        if fault in ("busy-read", "lost-read"):
            assert first.status_code == 503 and "retry-after" not in first.headers
            assert first.json()["error"] == "PartlyDone"
            assert again.status_code == 200 and again.json()["replay"] == REPLAY
        else:
            assert first.status_code == 200, first.text[:200]
            assert again.json() == {**first.json(), "replay": REPLAY}
        assert len(calls) == 8
        counted(store, 8)
        check_report(store, again.json())


@pytest.mark.parametrize("lost_counts", [False, True])
def test_a_fenced_worker_writes_only_its_own_usage_and_reads_the_winner(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request], lost_counts: bool
) -> None:
    ready, release = threading.Event(), threading.Event()
    save = AuditStore.save_report
    session = db.PostgresSession if db_target.startswith("postgres") else db.SqliteSession
    commit = session.commit_with
    fenced: list[bool] = []

    def lose_count(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = commit(self, *args, **kwargs)
        if self.fenced:
            fenced.append(True)
            if lost_counts:
                self.counts, self.fenced = None, False
        return result

    def pause(self: AuditStore, *args: Any, **kwargs: Any) -> None:
        if not ready.is_set():
            ready.set()
            assert release.wait(30)
        save(self, *args, **kwargs)

    monkeypatch.setattr(AuditStore, "save_report", pause)
    monkeypatch.setattr(session, "commit_with", lose_count)
    with (
        remote(db_target) as a,
        remote(db_target) as b,
        AuditStore(db_target) as store,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        slow = pool.submit(a.post, EVALS, json=BODY, headers=KEY)
        try:
            assert ready.wait(30)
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
        stale = slow.result(timeout=30)
        assert stale.headers["Idempotent-Replayed"] == "true"
        assert fenced == [True]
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


@pytest.mark.parametrize(
    "broken", ["ids", "status", "route", "kind", "report", "ledger", "event", "org", "dataset"]
)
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
            elif broken == "org":
                session.all("UPDATE eval_reports SET org = 'another'")
            elif broken == "dataset":
                session.all("UPDATE eval_reports SET dataset = 'another'")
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


@pytest.mark.parametrize("mode", ["open", "claims", "memberships", "registry"])
def test_contract_covers_replay_and_paid_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from tests.support.contract_world import World
    from tests.test_openapi_contract import request_for

    with World(mode, tmp_path, monkeypatch) as world:
        op = world.doc["paths"][TEMPLATE]["post"]
        assert any(p["name"] == "Idempotency-Key" for p in op["parameters"])
        if mode != "open":
            assert op["security"] == [{"session": []}]
            assert {"401", "403"} <= op["responses"].keys()
        responses = op["responses"]
        assert {"200", "400", "409", "410", "422", "429", "503"} <= responses.keys()
        assert "Idempotent-Replayed" in responses["200"]["headers"]
        success = responses["200"]["content"]["application/json"]["schema"]
        assert "complete" in success["properties"]["replay"]["required"]
        Draft202012Validator.check_schema(success)
        validate = Draft202012Validator(success)
        req = request_for(world, f"POST {TEMPLATE}", op)
        req["call"]["headers"] = {**req["call"]["headers"], **KEY}
        for replayed in (False, True):
            result = world.client.post(req["url"], **req["call"])
            assert result.status_code == 200, result.text[:200]
            assert ("replay" in result.json()) is replayed
            validate.validate(result.json())
        for status in ("409", "429", "503"):
            assert "Retry-After" in responses[status]["headers"]
        for status in ("409", "429", "503"):
            assert "paid_again" in json.dumps(responses[status])


@pytest.mark.parametrize("where", ["worker", "build", "before", "cancel", "after"])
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
        if where == "cancel":
            # Surface cancellation as a test exception only after the store handled it.
            with failpoints.install({"db.commit.before": failpoints.fail(CancelledError())}):
                try:
                    save(self, *args, **kwargs)
                except CancelledError:
                    interrupt()
            return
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


@pytest.mark.parametrize("late", ["case", "report"])
def test_the_run_has_one_wall_deadline_distinct_from_case_deadlines(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request], late: str
) -> None:
    from mendari.providers import deadline

    # The database and the absolute run deadline share the engine's monotonic epoch.
    now = [deadline.now()]
    monkeypatch.setattr(agent_routes, "EVAL_WORKERS", 1)
    monkeypatch.setattr(deadline, "_now", lambda: now[0])
    original: Any = Decision.decide if late == "case" else harness.build_evaluation

    def advance(*args: Any, **kwargs: Any) -> Any:
        answer = original(*args, **kwargs)
        now[0] += 300  # a stall longer than the entire lease
        return answer

    if late == "case":
        monkeypatch.setattr(Decision, "decide", advance)
    else:
        monkeypatch.setattr(harness, "build_evaluation", advance)
    with remote(db_target) as app, AuditStore(db_target) as store:
        ended = app.post(EVALS, json=BODY, headers=KEY)
        assert ended.status_code == 503 and "retry-after" not in ended.headers, ended.text
        assert ended.json()["paid_again"] and "limit" in ended.json()["detail"]
        assert len(calls) == (4 if late == "case" else 8) and not store.reports()
        counted(store, len(calls))


def test_a_lost_binding_or_a_busy_key_read_cannot_start_work(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request]
) -> None:
    from mendari.core.idempotency import IdempotencyKeys
    from mendari.server.capacity import ModelWork

    bind = IdempotencyKeys.bind_evaluation
    with remote(db_target) as app, AuditStore(db_target) as store:

        def stolen(self: IdempotencyKeys, claim: Any, work: str) -> bool:
            [reserved] = rows(store)
            assert reserved["state"] == "reserved" and reserved["claim"] == claim.owner
            assert not calls and not store.usage_ledger()
            set_row(store, "claim = 'different-owner'")
            return bind(self, claim, work)

        with monkeypatch.context() as patch:
            patch.setattr(IdempotencyKeys, "bind_evaluation", stolen)
            conflict = app.post(EVALS, json=BODY, headers=KEY)
            assert conflict.status_code == 409 and "retry-after" in conflict.headers
        assert not calls and not store.reports()
        [held] = rows(store)
        set_row(store, "lease_until = 0")
        first = app.post(EVALS, json=BODY, headers=KEY)
        assert first.status_code == 200 and first.json()["run"]["id"] == held["ids"]
        with monkeypatch.context() as patch:
            patch.setattr(ModelWork, "take", forbidden)
            patch.setattr(IdempotencyKeys, "look_up", busy)
            lost = app.post(EVALS, json=BODY, headers=KEY)
            assert lost.status_code == 503 and "retry-after" in lost.headers
        monkeypatch.setattr(ModelWork, "take", forbidden)
        assert app.post(EVALS, json=BODY, headers=KEY).json() == {**first.json(), "replay": REPLAY}
        counted(store, 8)


@pytest.mark.parametrize("same_timestamp", [False, True])
def test_all_workers_use_the_bound_connection_and_a_changed_revision_cannot_resume(
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    calls: list[httpx.Request],
    same_timestamp: bool,
) -> None:
    from mendari.core.connections import ConnectionStore
    from mendari.core.idempotency import IdempotencyKeys
    from tests.conftest import encrypt_mode

    encrypt_mode(monkeypatch)
    if same_timestamp:
        monkeypatch.setattr(
            "mendari.core.connections._now", lambda: "2026-10-18T16:00:00.456+00:00"
        )
    monkeypatch.setenv("MENDARI_PROVIDER_ALLOWED_ORIGINS", "https://agent.test")
    with remote(db_target) as app, encrypted_store(db_target) as store:
        connections = ConnectionStore(store)
        bind = IdempotencyKeys.bind_evaluation

        def change(which: str) -> None:
            connections.set(
                "default",
                AGENT,
                by="synthetic",
                endpoint="https://agent.test/reserved"
                if same_timestamp
                else f"https://agent.test/{which}",
                token=f"synthetic-{which}",
            )

        def changed(*args: Any, **kwargs: Any) -> bool:
            bound = bind(*args, **kwargs)
            assert bound and not calls
            with db.keeping():  # another administrator's request, with its own commits
                change("later")
            return bound

        change("reserved")
        monkeypatch.setattr(IdempotencyKeys, "bind_evaluation", changed)
        unsaved(app, monkeypatch, dict(BODY))
        assert len(calls) == 8
        assert all(
            r.url.path == "/reserved" and r.headers["authorization"] == "Bearer synthetic-reserved"
            for r in calls
        )
        moved = app.post(EVALS, json=BODY, headers=KEY)
        assert moved.status_code == 409 and "retry-after" not in moved.headers
        assert "synthetic-reserved" not in moved.text + json.dumps(rows(store))
        assert "agent.test" not in moved.text + json.dumps(rows(store))
        assert len(calls) == 8
        counted(store, 8)


@pytest.mark.parametrize("earlier", [False, True])
def test_a_rate_limit_distinguishes_a_first_refusal_from_a_previous_paid_call(
    db_target: str, monkeypatch: pytest.MonkeyPatch, earlier: bool
) -> None:
    from tests.test_usage_ledger import LLM, completion, even, gateway

    sent: list[httpx.Request] = []

    def mock(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if earlier and len(sent) == 1:
            return httpx.Response(200, json=completion(even(request)))
        return httpx.Response(429, headers={"retry-after": "120"})

    gateway(monkeypatch, mock)
    monkeypatch.setattr(agent_routes, "EVAL_WORKERS", 1)
    with steady(db_target, providers=LLM) as app, AuditStore(db_target) as store:
        stopped = app.post(EVALS, json=BODY, headers=KEY)
        assert stopped.status_code == 429, stopped.text[:200]
        assert stopped.json().get("paid_again", False) is earlier
        assert ("retry-after" not in stopped.headers) is earlier
        assert not store.reports() and len(sent) == int(earlier) + 1
        [row] = store.usage_ledger()
        assert row["calls"] == len(sent) and row["priced_calls"] == int(earlier)


def test_mixed_model_and_service_usage_and_missing_prices_survive_one_report(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request]
) -> None:
    from tests.test_usage_ledger import gateway

    sent: list[httpx.Request] = []

    def failed(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(500)

    gateway(monkeypatch, failed)
    providers = {"router": "llm", "screen": "agent"}
    with steady(db_target, providers=providers) as app, AuditStore(db_target) as store:
        first = app.post(EVALS, json=BODY, headers=KEY)
        assert first.status_code == 200, first.text[:200]
        assert app.post(EVALS, json=BODY, headers=KEY).json() == {**first.json(), "replay": REPLAY}
        assert len(sent) == len(calls) == 2
        assert [(r["provider_type"], r["calls"], r["cost_usd"]) for r in store.usage_ledger()] == [
            ("agent", 2, 0.25),
            ("llm", 2, None),
        ]
        check_report(store, first.json())


def test_service_calls_cannot_switch_target_after_binding(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request]
) -> None:
    from mendari.core.idempotency import IdempotencyKeys

    bind = IdempotencyKeys.bind_evaluation

    def change(*args: Any, **kwargs: Any) -> bool:
        bound = bind(*args, **kwargs)
        monkeypatch.setenv("MENDARI_AGENT_URL", "https://different.test/service")
        return bound

    with remote(db_target) as app, AuditStore(db_target) as store:
        monkeypatch.setattr(IdempotencyKeys, "bind_evaluation", change)
        stopped = app.post(EVALS, json=BODY, headers=KEY)
        assert stopped.status_code == 409 and "retry-after" not in stopped.headers
        assert not calls and not store.usage_ledger() and not store.reports()


def test_client_respects_a_shorter_deadline_and_caps_each_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mendari.client import _client

    monkeypatch.setattr(_client, "MAX_ANSWER_BYTES", 10)
    sent: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["idempotency-key"])
        if len(sent) == 1:
            return httpx.Response(409, headers={"retry-after": "30"}, json={})
        if len(sent) == 2:
            raise httpx.ReadError("reply lost")
        return httpx.Response(200, content=b"0" * 11)

    with Client(URL, transport=httpx.MockTransport(serve), deadline_s=2) as caller:
        with pytest.raises(ValueError):
            caller.evaluate(AGENT, "examples", key=" ")
        with pytest.raises(CallFailed):
            caller.evaluate(AGENT, "examples", key="deadline")
        with pytest.raises(AnswerTooLarge):
            caller.evaluate(AGENT, "examples", key="limit")
        assert sent == ["deadline", "limit", "limit"]


def test_an_expired_owner_cannot_restart_paid_work_inside_the_request(
    db_target: str, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request]
) -> None:
    save = AuditStore.save_report
    with remote(db_target) as app, AuditStore(db_target) as store:

        def expire(self: AuditStore, *args: Any, **kwargs: Any) -> None:
            with db.keeping():
                set_row(store, "lease_until = 0")
            save(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(AuditStore, "save_report", expire)
            result = app.post(EVALS, json=BODY, headers=KEY)
        assert result.status_code == 409 and "retry-after" not in result.headers
        assert result.json()["paid_again"] and "paid" in result.json()["detail"]
        assert len(calls) == 8 and not store.reports() and not events_of(store, "eval.recorded")
        counted(store, 8)
        [key] = rows(store)
        decided_again = app.post(EVALS, json=BODY, headers=KEY)
        assert decided_again.status_code == 200
        assert decided_again.json()["run"]["id"] == key["ids"].split()[0]
        counted(store, 16)
        check_report(store, decided_again.json())


def test_incomplete_and_misplaced_reservations_are_not_evaluation_results(
    store: AuditStore,
) -> None:
    from dataclasses import replace

    from mendari.core import tenancy
    from mendari.server.evaluation_replay import valid
    from tests.test_idempotency import SCOPE, claim_of

    keys = store.idempotency
    key, ours = keys.reserve(
        SCOPE,
        "a" * 64,
        fingerprint="b" * 64,
        route=f"POST {TEMPLATE}",
        result_kind="evaluation",
        ids=(str(uuid.uuid4()),),
        lease_s=60,
    )
    assert ours and valid(key)
    assert not valid(replace(key, parts=2))
    assert not valid(replace(key, ids=(*key.ids, "malformed")))
    assert not valid(replace(key, state="partial"))
    assert store.replay_evaluation(key) is None
    claim = claim_of(keys, key)
    with pytest.raises(ValueError, match="input commitment"):
        claim.evaluation_guard("c" * 64, "d" * 64)
    assert keys.bind_evaluation(claim, "c" * 64)
    bound = keys.look_up(claim.scope, claim.key_hash)
    assert bound is not None and valid(bound)
    with pytest.raises(ValueError, match="one reserved evaluation"):
        keys.bind_evaluation(claim_of(keys, bound), "d" * 64)
    with tenancy.acting_for("other"):
        assert store._saved_evaluation("default", key.ids[0], "d" * 64) is None


def test_a_slow_body_cannot_extend_the_work_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: list[httpx.Request]
) -> None:
    from mendari.providers import deadline
    from mendari.server import idempotency

    now = [deadline.now()]
    read = idempotency._body

    async def slowly(receive: Any) -> bytes:
        body = await read(receive)
        now[0] += 245  # inside the configured body timeout, outside the run's work budget
        return body

    monkeypatch.setenv("MENDARI_DECISION_DEADLINE_S", "270")
    monkeypatch.setattr(deadline, "_now", lambda: now[0])
    monkeypatch.setattr(idempotency, "_body", slowly)
    with remote(str(tmp_path / "slow.db")) as client:
        response = client.post(EVALS, json=BODY, headers=KEY)
        assert response.status_code == 503 and "retry-after" not in response.headers
        assert "paid_again" not in response.json()
        assert not calls and client.get("/api/evals").json() == []
