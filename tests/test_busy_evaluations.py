# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 4, for evaluations: an evaluation that was paid for is not thrown away, and
one whose remote calls could not be counted is never kept.

- **A call whose budget cannot be counted is not made** (a busy store), as in a decision. A
  decision then goes to a person, recorded. An evaluation counts a missing answer as wrong, and
  a case that does not automate cannot be an automated miss, so a report of such a run would
  read safer than the agent is (review B, finding 1: a calm agent that missed every urgent
  case read 0 automated misses). So an evaluation that could not count a call makes no more
  calls, and is never kept: the route answers `503` and saves nothing, a job's slice keeps
  the cases it decided whole before the case it stopped (none, where that is its first:
  `tests/test_slice_ends.py` holds the rest) and is tried again, and what the calls made used
  is in the usage ledger.
  Once the store answers, the same evaluation's figures are the free store's.
- **A report that meets a busy store is tried again,** as a decision's record is, until its
  deadline (the deployment's decision deadline, from the end of the run), and a job's slice's
  cases likewise: their calls are paid for. Still refused, what the calls used is written to
  the usage ledger anyway, the answer is a `503` that says the evaluation was not kept, and
  the security log says `eval.unrecorded`.
- **A job's remote calls are in the usage ledger,** each slice's with its cases, as an
  evaluation's: before, a job's were in its quota and the daily budget but never in the ledger.
- **Every way a busy store stops a call is the same** (re-check, R1): an `agent` variant reads
  its organization's connection before its budget is counted, and a busy store there stopped
  the call as well, with nothing marking the run, so the report was kept as the agent's. A
  call a busy store stops, wherever, marks the run (`providers.base.store_busy`), and a marked
  run makes no call from then on and is never kept.

Each runs on SQLite and Postgres (`db_target`)."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari.core import db, tenancy
from mendari.core.audit import AuditStore
from mendari.core.connections import ConnectionStore
from mendari.core.decision import CallBudget, Decision
from mendari.errors import EvaluationUnrecorded, StoreBusy
from mendari.evals import harness, store_jobs
from mendari.evals.harness import declared_dataset, evaluation
from mendari.evals.store_jobs import JobStore
from mendari.providers.agent import AgentProvider
from mendari.server import serving
from mendari.server.app import create_app
from mendari.server.serving import kept_connections
from tests.conftest import (
    CALM_ANSWERS,
    CALM_VERSION,
    TRIAGE_DIR,
    calm_agent,
    message,
    security_lines,
)
from tests.test_bounds import budget_row_held
from tests.test_store_busy import DECIDE, chain_lock_held, refusing, server
from tests.test_store_jobs import _copy
from tests.test_store_uploads import ORG_A, Store, store_world

EVALS = "/api/agents/mendari-test/triage/evals"
DATASET = {"dataset": "examples"}
# The most a loaded machine may add between a thread's waking and what it does next, in a test
# that must not take load for a defect: far over what was seen (milliseconds at load 32), far
# under what a retry that did not stop at its deadline would run.
WAKING_S = 5.0


def steady(db_target: str, **options: Any) -> TestClient:
    """An open-mode server on the triage fixture with the database's own bounds, for what runs
    on a store nothing holds: an evaluation's eight workers count their calls at once, and on
    SQLite each waits for the one writer, which the 0.3 s of `server`'s lock bound did not leave
    a loaded runner (re-check 3, G2: CI's third run of a test answered `503`, reason `lock`. Of
    a thousand runs probed at load 120 to 145, five did, each with its own eight workers alone
    behind the lock: no thread, and no count, of the run before it was left)."""
    return TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR], **options))


def figures(report: dict[str, Any]) -> dict[str, Any]:
    """What a report says of the agent: its result (from its ledger), and its errors."""
    return {"result_sha256": report["result_sha256"], "errors": report["errors"]}


def ledgered(store: AuditStore) -> list[tuple[str, str, int]]:
    return [(row["provider_type"], row["purpose"], row["calls"]) for row in store.usage_ledger()]


# -- the evaluation route ---------------------------------------------------------------------


def test_an_evaluation_whose_calls_cannot_be_counted_saves_nothing_and_its_figures_hold(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another writer holds today's row of the `agent` budget, stalled (on SQLite, the whole
    database): the evaluation's first call cannot be counted, so it is not made, nor is any
    after it, and the route answers `503` with nothing saved. Let go, the same evaluation
    reads as it did on a free store."""
    providers = calm_agent(monkeypatch)
    client = steady(db_target, providers=providers, budget_limits={"agent": 1000})
    free = client.post(EVALS, json=DATASET)
    assert free.status_code == 200, free.text
    assert free.json()["errors"] == {}
    # Another instance, whose waits for the held row end at 0.3 s. The agent's first use in it
    # records its deployment, a chained write of its own: made here, before the row is held.
    bounded = server(db_target, monkeypatch, providers=providers, budget_limits={"agent": 1000})
    assert bounded.post(DECIDE, json=message("hello")).status_code == 200
    with AuditStore(db_target) as store:
        counted = store.usage("agent")
        with budget_row_held(store, db_target, "agent"):
            busy = bounded.post(EVALS, json=DATASET)
        assert store.usage("agent") == counted + 1  # the helper's own count: no call's
    assert busy.status_code == 503, busy.text
    assert busy.json()["error"] == "EvaluationUnrecorded"
    assert "nothing of it was saved" in busy.json()["detail"]
    assert 1 <= int(busy.headers["retry-after"]) <= 3
    assert len(client.get("/api/evals").json()) == 1  # the free run's, and no other
    again = client.post(EVALS, json=DATASET)
    assert again.status_code == 200, again.text
    assert figures(again.json()) == figures(free.json())


def test_an_evaluation_s_report_that_meets_a_busy_store_is_tried_again_and_saved(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another instance holds the chain's lock four times the lock's bound while the report is
    saved: the save is refused and tried again until the lock is let go, then kept once."""
    providers = calm_agent(monkeypatch)
    client = server(db_target, monkeypatch, providers=providers)  # no budget: no counts
    # The agent's first use in the process records its deployment, a chained write of its own:
    # made here, before the lock is taken.
    assert client.post(DECIDE, json=message("hello")).status_code == 200
    with chain_lock_held(db_target, 1.2):
        started = time.monotonic()
        saved = client.post(EVALS, json=DATASET)
        took = time.monotonic() - started
    assert saved.status_code == 200, saved.text
    assert took >= 1.0, took  # it waited for the lock to be let go
    assert [report["run"]["id"] for report in client.get("/api/evals").json()] == [
        saved.json()["run"]["id"]
    ]


@pytest.mark.parametrize("ledger", ["kept", "busy too"])
def test_an_evaluation_never_saved_is_a_503_its_usage_kept_and_said(
    ledger: str,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    providers = calm_agent(monkeypatch)
    client = steady(db_target, providers=providers, budget_limits={"agent": 1000})
    deadlines: list[float] = []

    def in_a_second(_: Any) -> float:  # the save's deadline, as `harness.keep` asks for it
        deadlines.append(time.monotonic() + 1.0)
        return deadlines[-1]

    monkeypatch.setattr(harness, "due", in_a_second)
    # Each try of the save: when it was seen, and the instant its own waits end by (`db.within`).
    tried: list[tuple[float, float]] = []

    def busy(self: AuditStore, *args: Any, **kwargs: Any) -> Any:
        ends = db._UNTIL.get()
        assert ends is not None, "a try of the save runs with no bound on its waits"
        tried.append((time.monotonic(), ends()))
        raise StoreBusy("lock")

    monkeypatch.setattr(AuditStore, "save_report", busy)
    if ledger == "busy too":
        refusing(monkeypatch, "add_usage")
    refused = client.post(EVALS, json=DATASET)
    assert refused.status_code == 503, refused.text
    assert refused.json()["error"] == "EvaluationUnrecorded"
    # What it says of its usage is what was counted (re-check 2: it always said "is counted").
    detail = refused.json()["detail"]
    assert ("What its model calls used is counted." in detail) is (ledger == "kept"), detail
    assert ("could not be counted either" in detail) is (ledger != "kept"), detail
    assert len(tried) >= 3, tried  # tried again, with waits between
    # Until its deadline, no longer (the run's own time, before the save, is the run's). What
    # the store promises is exact, and held exactly: every wait of a try ends by the deadline,
    # the first given 2 s at the least so that a save that reaches it late is still tried once.
    # A try is begun only where the wait before it ends ahead of the deadline, so the tries
    # stop there: when one is seen to begin is that, and what a loaded machine adds to a
    # thread's waking (a millisecond past the deadline, once, at load 32), never seconds.
    (deadline,) = deadlines
    assert tried[0][1] >= deadline, tried[0][1] - deadline
    assert all(ends == deadline for _, ends in tried[1:]), [ends - deadline for _, ends in tried]
    assert tried[-1][0] < deadline + WAKING_S, [round(at - deadline, 3) for at, _ in tried]
    assert client.get("/api/evals").json() == []
    with AuditStore(db_target) as store:
        calls = store.usage("agent")  # the budget's count: each call made, once
        assert calls > 0
        assert ledgered(store) == ([("agent", "evaluation", calls)] if ledger == "kept" else [])
    said = security_lines(capsys.readouterr().out)
    (line,) = [line for line in said if line["event"] == "eval.unrecorded"]
    assert (line["outcome"], line["reason"]) == ("error", "lock")
    assert line["count"] == (0 if ledger == "kept" else calls)


# -- a store's evaluation job -----------------------------------------------------------------


@pytest.fixture
def world(db_target: str, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from store_world(db_target, tmp_path, monkeypatch)


def jobs_on_the_service(world: Store, monkeypatch: pytest.MonkeyPatch) -> JobStore:
    """Jobs whose decisions ask the calm agent service, under a daily budget for its calls."""
    calm_agent(monkeypatch)
    deployment = CallBudget(world.db, {"agent": 1000})
    return JobStore(
        world.client.app.state.agent_store,  # type: ignore[attr-defined]
        served=lambda: {},
        decision_for=lambda agent, variants: Decision(
            agent,
            providers=dict(variants),
            budget=deployment.for_evaluation(),
            origin_cap=False,
        ),
    )


def ran(jobs: JobStore, job_id: str) -> dict[str, Any]:
    """The job advanced until it ends, and its report."""
    with tenancy.acting_for(ORG_A):
        for _ in range(100):
            shown = jobs.advance(ORG_A, job_id)
            if shown["state"] in ("done", "failed"):
                break
        assert shown["state"] == "done", shown
        with jobs.store._db.session(exclusive=False) as db:
            row = db.one("SELECT report FROM eval_reports WHERE id = ?", (shown["report_id"],))
    return dict(json.loads(row["report"]))


def a_job(jobs: JobStore, digest: str) -> str:
    made = jobs.create(
        ORG_A,
        by="user-1",
        digest=digest,
        dataset={"name": "examples"},
        variants={"screen": "agent", "router": "agent"},
    )
    return str(made["id"])


def test_a_job_s_slice_whose_calls_cannot_be_counted_keeps_nothing_and_is_tried_again(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store refuses the budget's count of the slice's first call (the busy store a
    decision meets): the slice, which decided no case before it, keeps none and says so
    (`503`), and the next call takes the slice again at once. The job's report then reads as a
    free store's run does."""
    jobs = jobs_on_the_service(world, monkeypatch)
    digest = _copy(world)
    free = ran(jobs, a_job(jobs, digest))
    job_id = a_job(jobs, digest)
    real = AuditStore.consume_call
    refusals = {"left": 1}

    def busy_once(self: AuditStore, *args: Any, **kwargs: Any) -> Any:
        if refusals["left"]:
            refusals["left"] -= 1
            raise StoreBusy("lock")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(AuditStore, "consume_call", busy_once)
    with tenancy.acting_for(ORG_A), pytest.raises(EvaluationUnrecorded) as refused:
        jobs.advance(ORG_A, job_id)
    said = str(refused.value)
    assert "It had decided no case before that one." in said
    assert "Nothing of that case was paid for." in said and not refused.value.paid_again
    shown = jobs.job(ORG_A, job_id)
    assert shown["done"] == 0  # none of its cases kept
    assert figures(ran(jobs, job_id)) == figures(free)  # taken again at once, and the same


def test_a_job_s_cases_that_meet_a_busy_store_are_tried_again_and_kept(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slice's cases are paid for: their save, refused twice, is tried again and kept."""
    jobs = jobs_on_the_service(world, monkeypatch)
    job_id = a_job(jobs, _copy(world))
    real = JobStore._keep
    tried: list[float] = []

    def busy_twice(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        tried.append(time.monotonic())
        if len(tried) <= 2:
            raise StoreBusy("lock")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(JobStore, "_keep", busy_twice)
    report = ran(jobs, job_id)
    assert len(tried) >= 3 and report["errors"] == {}


def test_a_job_s_remote_calls_are_in_the_usage_ledger(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = jobs_on_the_service(world, monkeypatch)
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)  # a case a slice: every slice counts
    ran(jobs, a_job(jobs, _copy(world)))
    made = world.db.usage("agent")  # the budget's count: each call made, once
    assert made > 0
    with tenancy.acting_for(ORG_A):
        assert ledgered(world.db) == [("agent", "evaluation", made)]


# -- every way a busy store stops one of its calls (re-check, R1) ----------------------------


def connection_busy(monkeypatch: pytest.MonkeyPatch, times: int | None = None) -> list[float]:
    """The organization's connection meets a busy store when it is read (the read an `agent`
    variant makes before its budget is counted): `times` times, then it answers (None:
    always). The list gets each read's time."""
    real = ConnectionStore.resolve
    reads: list[float] = []

    def resolve(self: ConnectionStore, org: str, agent_id: str) -> Any:
        reads.append(time.monotonic())
        if times is None or len(reads) <= times:
            raise StoreBusy("connection")
        return real(self, org, agent_id)

    monkeypatch.setattr(ConnectionStore, "resolve", resolve)
    return reads


def counted_service(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The calm agent service (`calm_agent`), each call it gets counted: the list gets each
    call's time."""
    calm_agent(monkeypatch)
    calls: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(time.monotonic())
        asked = [question["key"] for question in json.loads(request.content)["questions"]]
        answers = {key: CALM_ANSWERS[key] for key in asked}
        body = {"model": "calm-agent", "service_version": CALM_VERSION, "answers": answers}
        return httpx.Response(200, json=body)

    original = AgentProvider.__init__

    def init(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        self._client = httpx.Client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(AgentProvider, "__init__", init)
    return calls


def test_an_evaluation_whose_connection_cannot_be_read_saves_nothing_and_its_figures_hold(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each case's `agent` variant reads the organization's connection first: the store is too
    busy to answer, so no call is made, and the run is never kept. It was kept as the agent's:
    twelve cases abstained and the calm agent's four automated misses of urgent cases were not
    in the report. Let go, the same evaluation reads as it did on a free store."""
    providers = calm_agent(monkeypatch)
    monkeypatch.setattr(serving, "HOLD_SECONDS", 0.0)  # every case reads the connection
    client = steady(db_target, providers=providers, budget_limits={"agent": 1000})
    free = client.post(EVALS, json=DATASET)
    assert free.status_code == 200, free.text
    with AuditStore(db_target) as store:
        counted = store.usage("agent")
    with monkeypatch.context() as busy:
        reads = connection_busy(busy)
        refused = client.post(EVALS, json=DATASET)
    assert reads, "the connection was read"
    assert refused.status_code == 503, refused.text[:300]
    assert refused.json()["error"] == "EvaluationUnrecorded"
    assert 1 <= int(refused.headers["retry-after"]) <= 3
    with AuditStore(db_target) as store:
        assert store.usage("agent") == counted  # no call made
    assert len(client.get("/api/evals").json()) == 1  # the free run's, and no other
    again = client.post(EVALS, json=DATASET)
    assert again.status_code == 200, again.text
    assert figures(again.json()) == figures(free.json())


def test_an_evaluation_a_busy_store_stopped_makes_no_call_after_it(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first case's connection meets a busy store and every later read answers: no case
    after it calls the service, though each could, since the run will never be kept. Its
    store is read for no case after it either."""
    calls = counted_service(monkeypatch)
    with AuditStore(db_target) as store:
        _, connection_for = kept_connections(ConnectionStore(store), connections_on=True)
        decision = Decision.from_path(
            TRIAGE_DIR,
            providers={"screen": "agent", "router": "agent"},
            origin_cap=False,
            connection_source=connection_for,
        )
        reads = connection_busy(monkeypatch, times=1)
        with pytest.raises(EvaluationUnrecorded) as refused:
            evaluation(decision, declared_dataset(decision.agent, "examples"), store=store)
    assert refused.value.wait == "connection"
    assert len(reads) == 1, reads  # the store is not asked again either
    assert calls == []


def test_an_evaluation_running_on_threads_makes_no_call_once_stopped(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its cases asked at once on eight threads: a case that has not been sent when one of them
    meets a busy store is never sent."""
    calls = counted_service(monkeypatch)
    with AuditStore(db_target) as store:
        _, connection_for = kept_connections(ConnectionStore(store), connections_on=True)
        decision = Decision.from_path(
            TRIAGE_DIR,
            providers={"screen": "agent", "router": "agent"},
            origin_cap=False,
            connection_source=connection_for,
        )
        reads = connection_busy(monkeypatch, times=1)
        with pytest.raises(EvaluationUnrecorded):
            evaluation(decision, declared_dataset(decision.agent, "examples"), workers=8)
    stopped = reads[0]
    assert all(sent <= stopped + 0.5 for sent in calls), (stopped, calls)
    assert len(calls) < 2 * 12, calls  # the run stopped short of its every call


@contextmanager
def table_locked(target: str, table: str) -> Iterator[None]:
    """Another transaction holds `table` whole (Postgres, ACCESS EXCLUSIVE), as a migration's
    `ALTER TABLE` does: every read of it waits the lock's bound and is refused as busy."""
    import psycopg

    with psycopg.connect(target, autocommit=True) as holder:
        holder.execute("BEGIN")
        holder.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
        try:
            yield
        finally:
            holder.execute("ROLLBACK")


def test_an_evaluation_behind_a_held_connections_table_saves_nothing(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-check's reproduction, with nothing injected: another transaction holds the
    organizations' connections whole while the evaluation runs."""
    if not db_target.startswith("postgres"):
        pytest.skip("a table held whole by another transaction: Postgres")
    providers = calm_agent(monkeypatch)
    client = server(db_target, monkeypatch, providers=providers, budget_limits={"agent": 1000})
    with table_locked(db_target, "agent_connections"):
        refused = client.post(EVALS, json=DATASET)
    assert refused.status_code == 503, refused.text[:300]
    assert refused.json()["error"] == "EvaluationUnrecorded"
    assert client.get("/api/evals").json() == []


def jobs_with_connections(world: Store, monkeypatch: pytest.MonkeyPatch) -> JobStore:
    """Jobs as `server/app.py` makes them (`job_decision`): the calm agent service, a daily
    budget, and each organization's connection read for its decisions."""
    calm_agent(monkeypatch)
    deployment = CallBudget(world.db, {"agent": 1000})
    _, connection_for = kept_connections(ConnectionStore(world.db), connections_on=True)
    return JobStore(
        world.client.app.state.agent_store,  # type: ignore[attr-defined]
        served=lambda: {},
        decision_for=lambda agent, variants: Decision(
            agent,
            providers=dict(variants),
            budget=deployment.for_evaluation(),
            origin_cap=False,
            connection_source=connection_for,
        ),
    )


def test_a_job_s_slice_whose_connection_cannot_be_read_keeps_nothing_and_is_tried_again(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slice's first connection read meets a busy store: it decided no case before it, so
    it keeps none and says so (`503`), and the next call takes the slice again. The job's
    report then reads as a free store's run does. It used to finish, every case abstaining, its
    report kept."""
    monkeypatch.setattr(serving, "HOLD_SECONDS", 0.0)  # every case reads the connection
    jobs = jobs_with_connections(world, monkeypatch)
    digest = _copy(world)
    free = ran(jobs, a_job(jobs, digest))
    job_id = a_job(jobs, digest)
    with monkeypatch.context() as busy:
        connection_busy(busy, times=1)
        with tenancy.acting_for(ORG_A), pytest.raises(EvaluationUnrecorded):
            jobs.advance(ORG_A, job_id)
    assert jobs.job(ORG_A, job_id)["done"] == 0  # none of its cases kept
    assert figures(ran(jobs, job_id)) == figures(free)
