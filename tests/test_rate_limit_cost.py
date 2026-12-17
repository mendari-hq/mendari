# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, "What it costs: Evaluations": what an evaluation costs on a model account at its
rate limit, by each road (re-check 4, R4-3, whose reproduction this is, with assertions).

The deployment's model account admits LIMIT calls a window and turns the rest away with an
honest time to the window's end (`Account`: a fraction of a second here, standing for the minute
providers count by, so the measurement takes seconds). The triage fixture's `examples` dataset is
12 cases, one model call each (its two slots share a call). Three roads:

  1. the server's route (`POST .../evals`, eight cases at once),
  2. `mendari eval` (`evaluation(..., workers=1)`, and eight workers),
  3. an evaluation job (`advance`, one case after another, a slice at a time).

Before, at 6 and at 11 calls a window each road was cut at the first call turned away, five
tries in five, with 30 and 55 calls billed for nothing kept; only at 12 did anything finish. Each
road finishes now, at 1 call a window as at 11, and the account answers 12 calls: none is billed
twice for a case that is kept. Then what bounds the waiting: a request's run waits about two
windows in all and says what the account answered; a job goes at the account's pace, pays for no
call twice unasked, and its claim covers a wait part-way through a case. And what a job at
its account's limit costs the day's budget and its organization's quota (re-check 5, R5-4): each
of its calls one count, as one run's, however its slices fall.

Nothing asserted here depends on the machine's speed: a slower machine meets fewer refusals, and
finishes the same; where a test needs a call turned away, the account does not open again
(`InAll`) or runs on the test's own clock (`ByTheMinute`, `minute`). That a run does wait, and
in turn, is `tests/test_account_pace.py`'s, on a clock of its own. Each runs on SQLite and
Postgres (`db_target`)."""

from __future__ import annotations

import json
import math
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from mendari.core import db, patterns, tenancy
from mendari.core import decision as decision_module
from mendari.core.agent import Agent
from mendari.core.audit import AuditStore
from mendari.core.decision import CallBudget, Decision
from mendari.errors import (
    EvaluationCut,
    EvaluationUnrecorded,
    JobCaseUnfinished,
    JobWaiting,
    StoreBusy,
    TurnedAway,
    Unavailable,
)
from mendari.evals import store_jobs
from mendari.evals.harness import REQUEST_PATIENCE_S, evaluation, resolve_dataset
from mendari.evals.store_jobs import JobStore
from mendari.providers import deadline, http, pace
from mendari.providers.llm import LlmProvider
from mendari.server import agent_routes
from tests.conftest import security_lines
from tests.test_account_pace import Clock, steadied
from tests.test_job_steps import always_busy
from tests.test_store_busy import unhurried
from tests.test_store_jobs import _copy
from tests.test_store_uploads import ORG_A, Store, store_world
from tests.test_usage_ledger import completion, even, gateway

EVALS = "/api/agents/mendari-test/triage/evals"
DATASET = {"dataset": "examples"}
LLM = {"router": "llm", "screen": "llm"}
CASES = 12
# The account's window: a minute, in a third of a second.
WINDOW_S = 0.3
# What ends within a wait's step, on a loaded machine: far under the wait it ended.
ENDED_WITHIN_S = 20.0
# What a store version's patterns and schema checks may take of the deciding thread's processor
# in one decision here (`as_it_comes`): far past any collection, and the budget still holds.
PROCESSOR_BUDGET_S = 600.0


def unhurried_patterns() -> AbstractContextManager[None]:
    return patterns.time_budget(PROCESSOR_BUDGET_S)


class Account:
    """A model account that admits `limit` calls each window of `WINDOW_S`, and turns the rest
    away naming the milliseconds to the window's end (`after`: another time, in seconds, named
    in their place)."""

    def __init__(self, limit: int, *, after: float | None = None) -> None:
        self.limit, self.after = limit, after
        self.lock = threading.Lock()
        self.opened = 0.0
        self.in_window = 0
        self.answered = 0  # the calls it answered, and bills
        self.refused = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            now = time.monotonic()
            if now - self.opened >= WINDOW_S:
                self.opened, self.in_window = now, 0
            if self.in_window >= self.limit:
                self.refused += 1
                if self.after is not None:
                    return httpx.Response(429, headers={"retry-after": str(self.after)})
                left = max(1, math.ceil((WINDOW_S - (now - self.opened)) * 1000))
                return httpx.Response(429, headers={"retry-after-ms": str(left)})
            self.in_window += 1
            self.answered += 1
        return httpx.Response(200, json=completion(even(request)))


@pytest.fixture(autouse=True)
def as_it_comes(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The window is a minute scaled to a third of a second, and so is what goes with it: the
    2 s a call that does not wait waits before its one try more (`http.MAX_RETRY_WAIT_S`: as
    2 s of a minute), so that what a road did before is what it does here without the fix; and
    the doubling that keeps a provider that names nothing from being asked at once (half a
    second: `tests/test_account_pace.py`), which would make each window a second. And the
    process serves.

    And a store version's patterns and schema checks have `PROCESSOR_BUDGET_S` of the deciding
    thread's processor time in each decision, not the second a deployment gives them
    (`core/patterns.py`): that clock counts a garbage collection that falls on the thread too,
    and a worker of the coverage run, holding the data of every test it ran, can collect for
    longer than the second inside one case's schema check. That case is then decided with no
    call, every slot failing with `time_budget`: the agent's figure, which is not what these
    tests measure (`test_the_property_holds_whatever_the_deciding_thread_s_processor_does`)."""
    monkeypatch.setattr(http, "MAX_RETRY_WAIT_S", WINDOW_S * 2 / 60)
    monkeypatch.setattr(pace, "BACKOFF_S", 0.001)
    monkeypatch.setattr(deadline, "_STOP", None)
    monkeypatch.setattr(decision_module, "time_budget", unhurried_patterns)
    yield
    deadline._STOP = None


def ledger(store: AuditStore) -> tuple[int, int]:
    """The evaluation calls the usage ledger holds: sent, and answered with a price."""
    rows = [row for row in store.usage_ledger() if row["purpose"] == "evaluation"]
    return sum(int(r["calls"]) for r in rows), sum(int(r["priced_calls"]) for r in rows)


class InAll(Account):
    """A model account that admits `limit` calls in all and then turns every call away, naming
    `after` seconds: a limit that does not open again while the test runs, whatever the machine's
    speed (a limit counted by the hour or the day, or the rest of a minute)."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            if self.answered >= self.limit:
                self.refused += 1
                return httpx.Response(429, headers={"retry-after": str(self.after)})
            self.answered += 1
        return httpx.Response(200, json=completion(even(request)))


@pytest.fixture
def minute(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Time that passes only where a wait is slept: the deadlines' clock, the pace's sleep and a
    job's own clock (`jobs_on(clock=)`). A minute's window then takes none of the test's time,
    so the figures are the real ones (a window of 60 s, a slice of 20 s, what a slice waits
    part-way through a case, 130 s) and no load on the machine changes what is measured: where
    a run decides eight cases at once (the route), the time passes only while each case being
    decided waits (`Steady`), so no minute passes under a call in flight."""
    made = steadied(monkeypatch)
    decide = Decision.decide

    def a_case(self: Decision, *args: Any, **kwargs: Any) -> Any:
        with made.under_way():
            return decide(self, *args, **kwargs)

    monkeypatch.setattr(Decision, "decide", a_case)
    return made


class ByTheMinute:
    """A model account that admits `limit` calls each minute of the test's clock, and turns the
    rest away naming the time to the minute's end."""

    def __init__(self, clock: Clock, limit: int) -> None:
        self.clock, self.limit = clock, limit
        self.lock = threading.Lock()
        self.opened = clock()
        self.in_window = 0
        self.answered = 0  # the calls it answered, and bills

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            now = self.clock()
            if now - self.opened >= 60:
                self.opened, self.in_window = now, 0
            if self.in_window >= self.limit:
                left = 60 - (now - self.opened)
                return httpx.Response(429, headers={"retry-after-ms": str(left * 1000)})
            self.in_window += 1
            self.answered += 1
        return httpx.Response(200, json=completion(even(request)))


# -- the route ----------------------------------------------------------------------------------


@pytest.mark.parametrize("limit", [1, 6, 11, 12])
def test_the_route_finishes_at_its_account_s_pace_and_no_call_is_billed_twice(
    db_target: str, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    account = Account(limit)
    gateway(monkeypatch, account)
    client = unhurried(db_target, monkeypatch, providers=LLM, budget_limits={"llm": 100_000})
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 200, answer.text
    report = answer.json()
    assert report["errors"] == {}  # no case counted as turned away
    assert sum(report["decisions"]["outcome_counts"].values()) == CASES
    assert account.answered == CASES  # each case's call, billed once
    assert len(client.get("/api/evals").json()) == 1
    with AuditStore(db_target) as store:
        assert ledger(store) == (CASES, CASES)  # each call counted once, whatever it waited


def test_the_route_waits_about_two_windows_in_all_then_says_what_the_account_answered(
    db_target: str, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """A request has a caller holding it open and a platform that may end it: its run waits for
    its model account a bounded time in all (`REQUEST_PATIENCE_S`: two waits of a window), and
    is then cut with the provider's own time and how many calls the account answered, so that a
    person can size `limit`. Nothing is saved, and what its calls used is counted, once. The
    account admits one call a minute, on the test's clock."""
    account = ByTheMinute(minute, 1)
    gateway(monkeypatch, account)
    client = unhurried(db_target, monkeypatch, providers=LLM, budget_limits={"llm": 100_000})
    began = minute()
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 429, answer.text
    assert answer.headers["retry-after"] == "60"  # the provider's own time: the minute's end
    said = answer.json()
    assert said["error"] == EvaluationCut.__name__
    detail = said["detail"]
    assert "waited for the account as long as it may (2 min 10 s in all)" in detail
    assert f"the account answered {account.answered} of its calls in 2 min" in detail
    assert "asked 8 cases at once" in detail and "starts it over" in detail
    assert "`limit`" in detail and "evaluation job" not in detail  # none is served here
    assert account.answered == 3  # the first minute's call, and one after each of its two waits
    assert minute.since(began) <= REQUEST_PATIENCE_S  # and it waited no longer than it may
    assert client.get("/api/evals").json() == []
    with AuditStore(db_target) as store:
        sent, priced = ledger(store)
    assert priced == account.answered and sent >= priced  # what was billed, counted once


@pytest.mark.parametrize("named", [3600, 86_400, 10 * 86_400])
def test_a_limit_counted_by_the_hour_or_the_day_is_not_waited_for_by_the_route(
    db_target: str, monkeypatch: pytest.MonkeyPatch, named: int
) -> None:
    """The refusal carries the provider's own time: in its words as the provider named it, and
    as its `Retry-After` for a day at the most, however long the provider named (ten days here:
    a caller that sleeps a header's seconds is not told to sleep ten days)."""
    account = InAll(4, after=named)
    gateway(monkeypatch, account)
    client = unhurried(db_target, monkeypatch, providers=LLM, budget_limits={"llm": 100_000})
    began = time.monotonic()
    answer = client.post(EVALS, json=DATASET)
    assert time.monotonic() - began < ENDED_WITHIN_S  # no hour was waited for
    assert answer.status_code == 429, answer.text
    assert answer.headers["retry-after"] == str(min(named, 86_400))  # the provider's own time
    detail = answer.json()["detail"]
    assert "a limit counted by the hour or the day" in detail
    said = {3600: "60 min", 86_400: "24 h", 10 * 86_400: "240 h"}[named]
    assert f"ask again in {said}" in detail
    assert account.answered == 4 and client.get("/api/evals").json() == []


def test_the_route_cut_at_its_account_s_limit_has_counted_a_call_for_each_worker(
    db_target: str, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """What a run its account's limit cut has counted beside the calls it made (ADR-0029, "Left
    as they are"; re-check 6, n2: the record said one count). A worker counts its call before
    it waits for the account's turn, so the evaluation route, cut past its 130 s with its eight
    cases each at a call, has counted one for each of them: eight calls the account never
    answered, against the day's budget. Nothing of such a run is kept, so nothing gives them
    back; they are billed by nobody."""
    account = ByTheMinute(minute, 1)
    gateway(monkeypatch, account)
    client = unhurried(db_target, monkeypatch, providers=LLM, budget_limits={"llm": 100_000})
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 429 and answer.json()["error"] == EvaluationCut.__name__
    with AuditStore(db_target) as store:
        counted = store.usage("llm")
    beside = counted - account.answered
    assert account.answered == 3 and 1 < beside <= agent_routes.EVAL_WORKERS == 8, beside


@pytest.mark.parametrize("workers", [1, 8])
def test_a_command_cut_at_its_account_s_limit_has_counted_a_call_a_worker_at_the_most(
    db_target: str, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch, workers: int
) -> None:
    """The same for `mendari eval` at a limit counted by the hour: one call beside those the
    account answered with one worker, and with eight, one for each worker that had counted its
    call when the first refusal cut the run (five in one run and eight in another, as measured)."""
    account = InAll(4, after=3600)
    gateway(monkeypatch, account)
    with AuditStore(db_target) as store:
        budget = CallBudget(store, {"llm": 100_000})
        decision = Decision(triage_agent, providers=LLM, budget=budget.for_evaluation())
        with pytest.raises(EvaluationCut):
            evaluation(decision, resolve_dataset(triage_agent, "examples"), workers=workers)
        counted = store.usage("llm")
    beside = counted - account.answered
    assert account.answered == 4 and 1 <= beside <= workers, (workers, beside)


def test_what_the_route_says_names_each_road_only_where_it_exists() -> None:
    """The refusal's words belong to the road. The route asked eight cases at once (or one,
    where no provider is remote), asking again starts it over, and fewer cases can be asked for.
    A job is named only where this deployment runs jobs on a model, and the command only for an
    agent a command can read: a store version lives in the database."""
    here = agent_routes._road(8, job=True, command=True)
    assert "asked 8 cases at once" in here and "starts it over" in here and "`limit`" in here
    assert "evaluation job (in the Agent store, under Results)" in here
    assert "goes on at the account's pace" in here and "`mendari eval`" in here
    no_job = agent_routes._road(8, job=False, command=True)
    assert "evaluation job" not in no_job and "`limit`" in no_job and "`mendari eval`" in no_job
    a_store_version = agent_routes._road(8, job=True, command=False)
    assert "evaluation job" in a_store_version and "mendari eval" not in a_store_version
    assert "asked one case at a time" in agent_routes._road(1, job=False, command=False)


def test_a_job_is_a_road_only_where_one_on_a_model_can_be_made() -> None:
    """A job on an `llm` variant needs the agent store on (which a deployment has only with
    sign-in, and only a person makes a job) and its organizations' evaluation quota (`eval_llm`).
    Where either is missing, making one is refused, so no refusal names it."""
    assert agent_routes.jobs_on_a_model(store_on=True, org_limits={"eval_llm": 20})
    assert not agent_routes.jobs_on_a_model(store_on=False, org_limits={"eval_llm": 20})
    assert not agent_routes.jobs_on_a_model(store_on=True, org_limits={"llm": 20, "decisions": 9})


# -- `mendari eval` ---------------------------------------------------------------------------


@pytest.mark.parametrize("workers", [1, 8])
@pytest.mark.parametrize("limit", [1, 6, 11, 12])
def test_mendari_eval_finishes_at_its_account_s_pace(
    triage_agent: Agent, monkeypatch: pytest.MonkeyPatch, limit: int, workers: int
) -> None:
    """The command has no platform over it and nobody's request open: it waits as long as a
    limit counted by the minute takes (`--workers 1` asked one case at a time, and was cut at
    the seventh all the same)."""
    account = Account(limit)
    gateway(monkeypatch, account)
    decision = Decision(triage_agent, providers=LLM)
    run = evaluation(decision, resolve_dataset(triage_agent, "examples"), workers=workers)
    assert run.report["errors"] == {}
    assert sum(run.report["decisions"]["outcome_counts"].values()) == CASES
    assert account.answered == CASES
    assert sum(used.calls for used in run.usage.values()) == CASES


def test_mendari_eval_stopped_by_hand_ends_its_waits_at_once(
    triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl-C, or an error on one thread, while others wait a minute for the account: each wait
    ends at the run's mark, where the command sat out the minute on each thread."""
    waiting = threading.Event()

    def a_minute(request: httpx.Request) -> httpx.Response:
        waiting.set()
        return httpx.Response(429, headers={"retry-after": "60"})

    gateway(monkeypatch, a_minute)
    decision = Decision(triage_agent, providers=LLM)
    decide = decision.decide
    first = threading.Lock()

    def stopped_by_hand(inputs: Any) -> Any:
        if first.acquire(blocking=False):  # the first case: Ctrl-C lands on its thread
            assert waiting.wait(60)
            raise KeyboardInterrupt
        return decide(inputs)

    monkeypatch.setattr(decision, "decide", stopped_by_hand)
    began = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        evaluation(decision, resolve_dataset(triage_agent, "examples"), workers=4)
    assert time.monotonic() - began < ENDED_WITHIN_S


# -- an evaluation job --------------------------------------------------------------------------


@pytest.fixture
def world(db_target: str, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from store_world(db_target, tmp_path, monkeypatch)


def jobs_on(
    world: Store,
    *,
    calls_a_case: int = 1,
    served: Agent | None = None,
    clock: Any = time.monotonic,
    quota: int = 100_000,
    on_quota: Callable[[str, str, int], None] | None = None,
    deadline_s: float = 15,
) -> JobStore:
    """Jobs whose decisions ask the model account: one call a case, or `calls_a_case` (the
    router asked that many times less one, `repeat`, and the screen once). `served`: an agent
    this deployment serves from disk, which a job may run by its id. `quota`: the evaluation
    calls of a model its organization may make a day (`eval_llm`), and `on_quota` hears when
    the call that reaches it is counted, as a server's alert does. `deadline_s`: a decision's
    deadline, which is also how long the save of a slice's cases is tried."""
    budget = CallBudget(
        world.db, {"llm": 100_000}, org_limits={"eval_llm": quota}, on_quota_reached=on_quota
    )

    def decision_for(agent: Agent, variants: Any) -> Decision:
        decision = Decision(
            agent,
            providers=dict(variants),
            budget=budget.for_evaluation(),
            deadline_s=deadline_s,
            origin_cap=False,
        )
        if calls_a_case > 1:
            router = decision.providers["router"]
            assert isinstance(router, LlmProvider)
            router.settings = router.settings.model_copy(update={"repeat": calls_a_case - 1})
        return decision

    return JobStore(
        world.client.app.state.agent_store,  # type: ignore[attr-defined]
        served=lambda: {} if served is None else {served.id: served},
        decision_for=decision_for,
        clock=clock,
    )


def a_job(jobs: JobStore, world: Store, *, served: Agent | None = None) -> str:
    """A job on a store version of clinic-a's, or on `served`, an agent served here."""
    target: dict[str, Any] = {"digest": _copy(world)} if served is None else {"agent": served.id}
    made = jobs.create(
        ORG_A,
        by="user-1",
        dataset={"name": "examples"},
        variants=LLM,
        limits={"eval_llm": 100_000},
        **target,
    )
    return str(made["id"])


def advanced(
    jobs: JobStore,
    job_id: str,
    *,
    tries: int = 400,
    sleep: Callable[[float], None] = time.sleep,
    at_once: bool = False,
    waited: list[TurnedAway] | None = None,
) -> tuple[dict[str, Any], list[Any]]:
    """The job advanced as the console advances it: again at once while it runs, again after the
    provider's own time where the job says to wait it out (a slice its account's limit ended
    with cases kept says so beside its progress, `turned`; one that kept none answers
    `JobWaiting`), and no further at any other refusal. The job as it is then, and each refusal
    met. `at_once`: as a caller that does not read the time beside the progress advances it;
    `waited` gets each such time."""
    refusals: list[Any] = []
    with tenancy.acting_for(ORG_A):
        for _ in range(tries):
            try:
                state = jobs.advance(ORG_A, job_id)
            except JobWaiting as waiting:
                refusals.append(waiting)
                sleep(waiting.turned.named_s or 0.0)
                continue
            except Unavailable as refused:
                refusals.append(refused)
                break
            if state["state"] in ("done", "failed"):
                break
            turned = state.get("turned")
            if turned is not None:
                if waited is not None:
                    waited.append(turned)
                if not at_once:
                    sleep(turned.named_s or 0.0)
        return jobs.job(ORG_A, job_id), refusals


def counts(world: Store) -> tuple[int, int]:
    """What is counted, every day's: of the deployment's `llm` budget, and of clinic-a's
    `eval_llm` quota. Each call is counted on the local day it is made, so a job that runs
    across the deployment's midnight (US Eastern unless set: 05:00 UTC in winter) counts its
    first calls on one day and the rest on the next; only today's, compared with the usage
    ledger's every day, would read as calls never counted (`tests/test_job_claim.py`,
    `local_midnight_in`). The store is the test's own, so every day's is the test's."""
    with world.db._db.session(exclusive=False) as db:
        budget = db.one(
            "SELECT COALESCE(SUM(calls), 0) AS n FROM provider_usage WHERE provider = ?", ("llm",)
        )
        quota = db.one(
            "SELECT COALESCE(SUM(count), 0) AS n FROM org_usage WHERE org = ? AND metric = ?",
            (ORG_A, "eval_llm"),
        )
    assert budget is not None and quota is not None
    return int(budget["n"]), int(quota["n"])


def report_of(jobs: JobStore, job: dict[str, Any]) -> dict[str, Any]:
    with jobs.store._db.session(exclusive=False) as db:
        row = db.one("SELECT report FROM eval_reports WHERE id = ?", (job["report_id"],))
    return dict(json.loads(row["report"]))


@pytest.mark.parametrize("limit", [1, 6, 11, 12])
def test_a_job_finishes_at_its_account_s_pace_and_no_call_is_billed_twice(
    world: Store, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """A wait that ends inside the slice's own time is waited, and the slice goes on."""
    account = Account(limit)
    gateway(monkeypatch, account)
    jobs = jobs_on(world)
    job, refusals = advanced(jobs, a_job(jobs, world))
    assert (job["state"], job["done"]) == ("done", CASES)
    # On a quiet machine every wait ends inside its slice; on a slow one a slice may run out of
    # its time first, and the job waits between slices instead: at its end either way.
    assert all(isinstance(refusal, JobWaiting) for refusal in refusals), refusals
    assert report_of(jobs, job)["errors"] == {}
    assert account.answered == CASES
    sent, priced = ledger(world.db)
    assert priced == CASES and sent >= CASES  # each call billed, counted once


@pytest.mark.parametrize("limit", [1, 5])
def test_a_wait_a_slice_has_not_the_time_for_ends_it_with_nothing_paid_and_the_job_goes_on(
    world: Store, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """The first call of a case, turned away with a wait the slice has not the time left for
    (here it has none): the slice ends there. The cases before it are kept, nothing was paid for
    the one turned away, and a slice with no case to keep answers `JobWaiting`: a `429` with the
    provider's own time, after which the job goes on. So the job goes at the account's pace,
    where each slice was thrown away whole."""
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    account = Account(limit)
    gateway(monkeypatch, account)
    jobs = jobs_on(world)
    job, refusals = advanced(jobs, a_job(jobs, world))
    assert (job["state"], job["done"]) == ("done", CASES)
    assert all(isinstance(refusal, JobWaiting) for refusal in refusals), refusals
    for waiting in refusals:
        assert waiting.status == 429 and 0 < waiting.turned.named_s <= WINDOW_S
        assert "Nothing was paid for that case" in str(waiting)
    assert report_of(jobs, job)["errors"] == {}
    assert account.answered == CASES  # no call billed twice
    sent, priced = ledger(world.db)
    assert priced == CASES and sent == CASES + len(refusals)  # each turned away, counted once


def test_a_job_waiting_says_how_far_it_is_and_when_to_advance_it(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """A refusal of a case's first call, with a wait the slice has not the time for: the slice
    ends there and then. It waits nothing itself (on the test's clock: not a second), since the
    request that asked for it would be held for the wait, and the answer says when to ask."""
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    account = InAll(1, after=30)  # then the provider names 30 s, which the slice has not
    gateway(monkeypatch, account)
    jobs = jobs_on(world, clock=minute)
    job_id = a_job(jobs, world)
    with tenancy.acting_for(ORG_A):
        first = jobs.advance(ORG_A, job_id)
        assert (first["state"], first["done"]) == ("running", 1)
        began, refused = minute(), account.refused
        with pytest.raises(JobWaiting) as waiting:
            jobs.advance(ORG_A, job_id)
    assert account.refused == refused + 1  # the case's first call, asked once
    assert minute.since(began) == 0  # and nothing waited: the slice ended there
    assert waiting.value.turned.named_s == 30
    assert "keeps the 1 of 12 cases" in str(waiting.value)
    assert "Advance it again in 30 s" in str(waiting.value)
    row = jobs.job(ORG_A, job_id)
    assert (row["state"], row["done"]) == ("running", 1)
    with jobs.store._db.session(exclusive=False) as db:
        claim = db.one("SELECT claim, claimed_until FROM store_jobs WHERE id = ?", (job_id,))
    assert (claim["claim"], claim["claimed_until"]) == (None, None)  # given back: taken at once


# -- a case of several calls: a job advances, or refuses without paying twice unasked ---------

CALLS_A_CASE = 4


@pytest.mark.parametrize("limit", [1, 2, 3, 4, 5])
def test_a_case_part_way_through_is_waited_out_and_the_job_advances_at_any_limit(
    world: Store, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """The property, where the account admits fewer calls a window than one case makes. A case
    whose first calls were answered and whose next is turned away has calls paid for: dropped,
    it would be decided again from its first call and pay for them twice, slice after slice,
    with the job never moving. So the slice waits it out, holding its claim for the wait. The
    job is done, and the account answered each case's four calls once: 48, never more."""
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)  # no wait ends inside a slice
    account = Account(limit)
    gateway(monkeypatch, account)
    jobs = jobs_on(world, calls_a_case=CALLS_A_CASE)
    job, refusals = advanced(jobs, a_job(jobs, world))
    assert (job["state"], job["done"]) == ("done", CASES)
    assert all(isinstance(refusal, JobWaiting) for refusal in refusals), refusals
    assert account.answered == CASES * CALLS_A_CASE  # paid for once
    sent, priced = ledger(world.db)
    assert priced == CASES * CALLS_A_CASE and sent == priced + len(refusals)


def test_a_slice_s_claim_covers_a_wait_part_way_through_a_case(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """A slice outlives its claim no sooner for having waited: its claim covers its whole time,
    every wait of it inside, and is never renewed, so another call that asks for the slice while
    it waits part-way through a case finds it held and does nothing (re-check 7, R7-1: renewed
    for such a wait only, a claim of two minutes ran out under a slow case all the same). One call
    a minute, two calls a case, on the test's clock: the second call waits the minute out."""
    account = ByTheMinute(minute, 1)
    gateway(monkeypatch, account)
    jobs = jobs_on(world, calls_a_case=2, clock=minute)
    job_id = a_job(jobs, world)
    turned_away = pace.Asking.turned_away
    seen: list[tuple[datetime, dict[str, Any], int]] = []

    def claimed_until(job: str) -> datetime | None:
        with jobs.store._db.session(exclusive=False) as db:
            row = db.one("SELECT claimed_until FROM store_jobs WHERE id = ?", (job,))
        return (
            None if row["claimed_until"] is None else datetime.fromisoformat(row["claimed_until"])
        )

    def watched(self: pace.Asking, *args: Any, **kwargs: Any) -> None:
        turned_away(self, *args, **kwargs)  # the wait is to be made: it fits
        held = claimed_until(job_id)
        assert held is not None
        with tenancy.acting_for(ORG_A):
            other = jobs.advance(ORG_A, job_id)  # another call, as this one is about to wait
        seen.append((held, other, account.answered))

    monkeypatch.setattr(pace.Asking, "turned_away", watched)
    assert claimed_until(job_id) is None
    began = datetime.now(UTC)
    with tenancy.acting_for(ORG_A):
        state = jobs.advance(ORG_A, job_id)
    assert state["done"] == 1 and account.answered == 2
    ((held, other, answered_then),) = seen
    # The claim this call took as it began, never renewed: the slice's own time.
    assert (
        timedelta(0)
        <= held - began - timedelta(seconds=store_jobs.SLICE_REQUEST_S)
        < timedelta(seconds=ENDED_WITHIN_S)
    )
    assert claimed_until(job_id) is None  # kept, and the claim given back
    # The other call did nothing: it decided no case, sent no call, and says how long the claim
    # still runs.
    assert (other["state"], other["done"], answered_then) == ("running", 0, 1)
    longest = store_jobs.SLICE_REQUEST_S
    assert longest - ENDED_WITHIN_S < other["held_s"] <= longest


def test_a_wait_longer_than_a_window_part_way_through_a_case_drops_it_and_says_so(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the provider names a time no run waits for (an hour here: a limit counted by the
    hour or the day), part-way through a case: the case is dropped with what it paid counted,
    and the answer is one nothing advances the job from by itself, since decided again the case
    would pay for its first call again. The words say what the limit is and when to go on."""
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    account = InAll(1, after=3600)
    gateway(monkeypatch, account)
    jobs = jobs_on(world, calls_a_case=2)
    job, refusals = advanced(jobs, a_job(jobs, world))
    (refused,) = refusals
    assert isinstance(refused, JobCaseUnfinished) and refused.status == 429
    assert (refused.why, refused.kept, refused.calls_unkept) == ("refusal", 0, 0)
    said = str(refused)
    assert "part-way through it and said to ask again in 60 min" in said
    assert "a slice waits no more than 65 s for one refusal" in said
    assert "a limit counted by the hour or the day: advance the job again once it allows" in said
    assert "pays for those calls again, so nothing advances it by itself" in said
    assert "one case of this job makes more calls" not in said  # nothing shows that
    assert (job["state"], job["done"]) == ("running", 0)
    assert account.answered == 1  # the case's first call, paid for once
    sent, priced = ledger(world.db)
    assert (sent, priced) == (2, 1)  # and counted: the call answered, the call turned away
    with jobs.store._db.session(exclusive=False) as db:
        claim = db.one("SELECT claim, claimed_until FROM store_jobs WHERE id = ?", (job["id"],))
    assert claim["claimed_until"] is None  # active claim given back
    assert str(claim["claim"]).startswith("paused:")  # pause marker blocks unconfirmed retry


def test_a_slice_waits_part_way_through_a_case_no_longer_than_a_request_may(
    world: Store, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """A slice is a request too: the waits it makes part-way through a case past its first 20 s
    are bounded in all, as a request's run's are (`REQUEST_PATIENCE_S`, 130 s). One call a
    minute and four calls a case,
    on the test's clock: two waits of a minute are made, the third would pass the bound, and the
    case is dropped, counted, and refused as above. A slice that kept no case then says that one
    case does not fit this account, and what to do: raise the limit, and, for a job on an agent
    served here, the command, which a store version has not (it lives in the database)."""
    said = {}
    accounts: list[ByTheMinute] = []
    gateway(monkeypatch, lambda request: accounts[-1](request))  # each job its own account
    for served in (None, triage_agent):
        account = ByTheMinute(minute, 1)
        accounts.append(account)
        jobs = jobs_on(world, calls_a_case=CALLS_A_CASE, served=served, clock=minute)
        before = ledger(world.db)
        job, refusals = advanced(jobs, a_job(jobs, world, served=served), sleep=minute.sleep)
        (refused,) = refusals
        assert isinstance(refused, JobCaseUnfinished)
        assert (refused.why, refused.kept) == ("patience", 0)
        assert (job["state"], job["done"]) == ("running", 0)
        sent, priced = (now - then for now, then in zip(ledger(world.db), before, strict=True))
        assert priced == account.answered == 3 and sent == 4  # paid once, counted once
        said[served is not None] = str(refused)
    for words in said.values():
        assert "part-way through a case no more than 2 min 10 s in all" in words
        assert "one case of this job makes more calls than the account answers" in words
        assert "Raise the account's limit" in words
    assert "`mendari eval`" in said[True] and "mendari eval" not in said[False]


class Told:
    """A model account that turns away the asks whose numbers it is given, each told to wait the
    seconds given for it (on the test's clock), and answers every other ask."""

    def __init__(self, waits: dict[int, float]) -> None:
        self.waits = dict(waits)
        self.lock = threading.Lock()
        self.asked = 0
        self.answered = 0  # the calls it answered, and bills

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.asked += 1
            wait = self.waits.pop(self.asked, None)
            if wait is not None:
                return httpx.Response(429, headers={"retry-after-ms": str(int(wait * 1000))})
            self.answered += 1
        return httpx.Response(200, json=completion(even(request)))


def test_a_wait_inside_a_slice_s_first_twenty_seconds_is_not_counted_against_its_patience(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """What a slice may wait part-way through a case (`REQUEST_PATIENCE_S`, 130 s) counts the
    waits it makes past its first 20 s (`SLICE_SECONDS`), as it did before re-check 7's rework
    of `fits`: a wait that ends inside them is in the time every slice has to start cases. The
    first case's first call is told 15 s (inside the 20 s), and two of its calls after it 60 s
    each, 120 s past them: the case is decided and the job goes on to its end, where counting
    the first wait too (135 s) would drop the case, its calls paid for, and refuse the job."""
    account = Told({1: 15.0, 3: 60.0, 5: 60.0})
    gateway(monkeypatch, account)
    jobs = jobs_on(world, calls_a_case=CALLS_A_CASE, clock=minute)
    began = minute()
    job, refusals = advanced(jobs, a_job(jobs, world), sleep=minute.sleep)
    assert refusals == []
    assert (job["state"], job["done"]) == ("done", CASES)
    assert account.answered == CASES * CALLS_A_CASE  # each call billed once
    assert minute.since(began) >= 15 + 60 + 60  # every wait it was told, made


def test_a_slice_s_cases_are_saved_while_its_claim_holds(
    world: Store, monkeypatch: pytest.MonkeyPatch, clock_override: Callable[..., None]
) -> None:
    """A slice's cases are paid for: their save, where it meets a busy store, is tried again
    while the claim holds and the deadline its decisions ran under allows, never past the claim
    (re-check 5, n7: the claim's end is the bound; re-check 7, R7-1: the claim is the slice's own
    time from its call's first look, and its cases left the save its room). The first look is
    made here as if 250 s ago, so that the claim's end, 40 s from the save, comes before the
    deadline's (100 s): the save's tries end by the claim's end, less the half second the pool's
    check of a connection may take past what it is given."""
    gateway(monkeypatch, Account(1000))
    jobs = jobs_on(world, deadline_s=100)
    job_id = a_job(jobs, world)
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    first_look = [True]

    def ago() -> float:
        """The engine's monotonic clock as the job store reads it: its first look, made 250 s
        ago."""
        if first_look[0]:
            first_look[0] = False
            return time.monotonic() - 250
        return time.monotonic()

    retried = store_jobs.retried
    saved_until: list[float] = []

    def watched(work: Any, *, until: Any, first_s: float = 0.0) -> Any:
        saved_until.append(until())
        return retried(work, until=until, first_s=first_s)

    clock_override(monotonic=ago)
    monkeypatch.setattr(store_jobs, "retried", watched)
    began = time.monotonic()
    with tenancy.acting_for(ORG_A):
        state = jobs.advance(ORG_A, job_id)
    ended = time.monotonic()
    assert state["done"] == 1
    (until,) = saved_until  # the one save of its case
    claim_ends = store_jobs.SLICE_REQUEST_S - 250 - db.CHECK_FLOOR_S  # from the first look
    assert began + claim_ends <= until <= ended + claim_ends


# -- the property, in a minute's own proportions --------------------------------------------------


@pytest.mark.parametrize("calls_a_case", [1, 2, 3, 4, 5])
@pytest.mark.parametrize("limit", [1, 2, 3])
def test_a_job_advances_or_refuses_and_never_pays_twice_unasked(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock, limit: int, calls_a_case: int
) -> None:
    """The property, where an account admits fewer calls a minute than one case makes: advanced
    as the console advances it, a job either gets to its end, each call of each case paid for
    once, or stops at a refusal nothing goes on from by itself, having paid for no call twice.
    Never the third thing, which dropping a case part-way through would be: each slice paying
    for the case's first calls, meeting the refusal, dropping the case, and the next slice the
    same, for ever.

    Which of the two is what a slice may wait part-way through a case, 130 s: at one call a
    minute a case of three calls waits two minutes and is decided, and a case of four would
    wait three and is not."""
    account = ByTheMinute(minute, limit)
    gateway(monkeypatch, account)
    jobs = jobs_on(world, calls_a_case=calls_a_case, clock=minute)
    job, refusals = advanced(jobs, a_job(jobs, world), sleep=minute.sleep)
    stopped = [refused for refused in refusals if not isinstance(refused, JobWaiting)]
    sent, priced = ledger(world.db)
    assert priced == account.answered and sent >= priced  # each call billed, counted once
    # And the day's budget and the organization's quota count the calls the account answered:
    # none is spent on a call it turned away and the job did not wait for (re-check 5, R5-4).
    assert counts(world) == (account.answered, account.answered)
    if not stopped:
        assert (job["state"], job["done"]) == ("done", CASES)
        # First what the report counts: a case decided with a slot that failed (`time_budget`,
        # `timeout`) is kept and makes fewer calls, and this names which.
        assert report_of(jobs, job)["errors"] == {}
        assert account.answered == CASES * calls_a_case  # and paid for once
    else:
        (refused,) = stopped  # the helper went no further, as the console does not
        assert isinstance(refused, JobCaseUnfinished)
        assert (refused.why, refused.kept, refused.status) == ("patience", 0, 429)
        assert (job["state"], job["done"]) == ("running", 0)
        assert 0 < account.answered < calls_a_case  # the calls of the one case, once
    assert bool(stopped) == (limit == 1 and calls_a_case >= 4)


def test_the_property_holds_whatever_the_deciding_thread_s_processor_does(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """What the property measures is the pace, never the machine. A job's agent here is a store
    version, on the bounded engine (`Agent.bounded`), whose patterns and schema checks share a
    budget of the deciding thread's processor time in each decision (`core/patterns.py`), and
    that clock counts all the thread does, a garbage collection that falls on it included. Spent
    before a case's schema check ends, every slot fails with `time_budget` and the case is
    decided with no call, the agent's own figure (CI, 2026-12-17: a worker of the coverage run,
    `[sqlite-1-2]`, done with 22 calls answered for 24). Here such a collection takes the
    thread's clock past the budget in one case's check, and the job still pays each call of each
    case once."""
    thread_time = time.thread_time
    taken = [0.0]  # what the collection took of the thread's clock
    checks = [0]
    validate = Decision.validate

    def collected(self: Decision, inputs: Any) -> list[str]:
        if patterns.budget_active():
            checks[0] += 1
            if checks[0] == 5:
                taken[0] += patterns.BOUNDED_TIME_BUDGET_S + 0.1
        return validate(self, inputs)

    monkeypatch.setattr(
        patterns, "time", SimpleNamespace(thread_time=lambda: thread_time() + taken[0])
    )
    monkeypatch.setattr(Decision, "validate", collected)
    test_a_job_advances_or_refuses_and_never_pays_twice_unasked(world, monkeypatch, minute, 1, 2)
    assert taken[0] > patterns.BOUNDED_TIME_BUDGET_S  # the collection fell inside a case


def test_a_case_dropped_after_cases_kept_still_stops_the_job_there(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slice that kept cases and then dropped one it had paid for keeps them, and still
    answers so that nothing goes on by itself: the next slice would begin with the dropped
    case and pay for its first call again."""
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 30.0)

    class Daily(Account):
        """Admits `limit` calls in all, then names an hour: a limit counted by the day."""

        def __call__(self, request: httpx.Request) -> httpx.Response:
            with self.lock:
                if self.answered >= self.limit:
                    self.refused += 1
                    return httpx.Response(429, headers={"retry-after": "3600"})
                self.answered += 1
            return httpx.Response(200, json=completion(even(request)))

    account = Daily(5)  # two cases of two calls, and the third case's first call
    gateway(monkeypatch, account)
    jobs = jobs_on(world, calls_a_case=2)
    job, refusals = advanced(jobs, a_job(jobs, world))
    (refused,) = refusals
    assert isinstance(refused, JobCaseUnfinished) and refused.kept == 2
    assert "The job keeps the 2 of 12 cases" in str(refused)
    assert "one case of this job makes more calls" not in str(refused)
    assert (job["state"], job["done"]) == ("running", 2)
    assert account.answered == 5
    assert ledger(world.db) == (6, 5)


# -- what a job at its account's limit costs the budget and the quota (re-check 5, R5-4) ---------


@pytest.mark.parametrize(
    "at_once", [False, True], ids=["as-the-console", "a-caller-that-does-not-wait"]
)
def test_a_quota_sized_to_a_job_s_calls_carries_it_through_its_account_s_rate_limit(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock, at_once: bool
) -> None:
    """Re-check 5's reproduction, kept. The fixture's 12 cases make 12 calls, its organization
    may make 12 evaluation calls of a model a day, and the account answers 5 a minute. A run
    that waits keeps a call's one count however often the account turns it away, and finishes
    on that quota. A job's slice that met the limit at a case's first call ended there with the
    count spent, and the next slice counted the same call again and was turned away again: two
    counts a window on calls never answered, so the quota ran out with 5 of 12 cases kept, and
    it took 16 to finish.

    A job counts each of its calls once now: the count of the call its account turned away,
    which the slice does not wait for, is given back, and the slice says when to advance again
    beside its progress, so the console waits that out and no call is turned away twice. A
    caller that does not wait costs itself a refused call each time, and no count."""
    account = ByTheMinute(minute, 5)
    gateway(monkeypatch, account)
    jobs = jobs_on(world, clock=minute, quota=CASES)
    waited: list[TurnedAway] = []
    job, refusals = advanced(
        jobs, a_job(jobs, world), sleep=minute.sleep, at_once=at_once, waited=waited
    )
    assert (job["state"], job["done"]) == ("done", CASES), refusals
    assert account.answered == CASES and counts(world) == (CASES, CASES)
    assert report_of(jobs, job)["errors"] == {}
    # Two windows met the limit: each time the slice said so beside the cases it kept.
    assert [turned.named_s for turned in waited] == [60, 60]
    assert all(isinstance(refusal, JobWaiting) for refusal in refusals)
    assert len(refusals) == (2 if at_once else 0)  # waited out, the next call is answered
    sent, priced = ledger(world.db)
    assert priced == CASES and sent == CASES + len(waited) + len(refusals)  # what was sent


def test_a_slice_its_account_s_limit_ended_says_when_to_advance_again_beside_its_progress(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """The account answers five calls and turns the sixth away naming 30 s, more than the slice
    has left: the slice keeps its five cases and ends there, waiting nothing itself, and says
    the provider's own time beside the job's progress. The call it gave up is counted nowhere.
    Advanced again before that time, the job is turned away again (`JobWaiting`), and that call
    is counted nowhere either."""
    account = InAll(5, after=30)
    gateway(monkeypatch, account)
    jobs = jobs_on(world, clock=minute)
    job_id = a_job(jobs, world)
    began = minute()
    with tenancy.acting_for(ORG_A):
        first = jobs.advance(ORG_A, job_id)
        assert (first["state"], first["done"]) == ("running", 5)
        turned = first["turned"]
        assert isinstance(turned, TurnedAway) and (turned.named_s, turned.mid_case) == (30, False)
        assert minute.since(began) == 0 and account.refused == 1
        assert counts(world) == (5, 5)  # the five answered: the sixth's count was given back
        assert "turned" not in jobs.job(ORG_A, job_id)  # said by the slice, not kept with the job
        with pytest.raises(JobWaiting) as waiting:
            jobs.advance(ORG_A, job_id)
    assert waiting.value.turned.named_s == 30 and account.refused == 2
    assert counts(world) == (5, 5) and account.answered == 5
    assert ledger(world.db) == (7, 5)  # what was sent is in the usage ledger: 5 answered, 2 not


def test_the_time_to_advance_again_is_said_whatever_a_read_after_the_save_would_meet(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """Re-check 6, n4's family. A slice that kept cases and then met the limit answered from a
    read made after its save. A busy store at that read refused the call ("Nothing was changed",
    of a call that kept five cases), and the provider's own time went with it: told to try again
    in a moment, the caller advanced into the closed account and was turned away for nothing.
    The slice answers the job as its save left it, the time beside it, and reads nothing."""
    account = InAll(5, after=30)
    gateway(monkeypatch, account)
    jobs = jobs_on(world, clock=minute)
    job_id = a_job(jobs, world)
    read: list[int] = []

    def busy(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        read.append(1)
        raise StoreBusy("lock")

    monkeypatch.setattr(JobStore, "job", busy)
    with tenancy.acting_for(ORG_A):
        first = jobs.advance(ORG_A, job_id)
    assert (first["state"], first["done"], first["total"]) == ("running", 5, CASES)
    assert first["turned"].named_s == 30 and not read
    assert account.refused == 1 and counts(world) == (5, 5)


def test_a_case_dropped_part_way_keeps_the_counts_of_the_calls_the_account_answered(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A case dropped part-way through had calls answered, which are paid for and stay counted;
    the call the account turned away, which ended it, is given back like any other."""
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    account = InAll(1, after=3600)
    gateway(monkeypatch, account)
    jobs = jobs_on(world, calls_a_case=2)
    _, refusals = advanced(jobs, a_job(jobs, world))
    (refused,) = refusals
    assert isinstance(refused, JobCaseUnfinished) and account.answered == 1
    assert counts(world) == (1, 1)


def test_a_store_too_busy_to_take_a_count_back_leaves_it_spent_and_the_slice_ends_as_it_would(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """A stated cost (ADR-0029, "Left as they are"). The count of the call a slice gave up is
    given back before its cases are saved. A store too busy for that leaves the count spent and
    takes nothing else from the slice: its five cases are kept, and it says when to advance
    again, as it would have."""
    account = InAll(5, after=30)
    gateway(monkeypatch, account)
    jobs = jobs_on(world, clock=minute)
    job_id = a_job(jobs, world)
    monkeypatch.setattr(AuditStore, "give_back_call", always_busy)
    with tenancy.acting_for(ORG_A):
        first = jobs.advance(ORG_A, job_id)
    assert (first["state"], first["done"]) == ("running", 5)
    assert first["turned"].named_s == 30
    assert counts(world) == (6, 6)  # the five answered, and the sixth's, left spent


def test_the_count_of_a_call_given_up_is_given_back_whatever_becomes_of_the_slice_s_cases(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """The count is given back once the slice's run has ended, before its cases are saved: it
    is no call's by then, whatever becomes of the slice. Here the save meets a busy store for
    as long as it is tried (a writer holds the chain's lock, which the give-back does not
    take): the slice is refused, its five cases will be decided again, and the sixth's count,
    the call the account turned away, is given back all the same."""
    account = InAll(5, after=30)
    gateway(monkeypatch, account)
    jobs = jobs_on(world, clock=minute, deadline_s=0.2)
    job_id = a_job(jobs, world)
    monkeypatch.setattr(JobStore, "_keep", always_busy)
    with tenancy.acting_for(ORG_A), pytest.raises(EvaluationUnrecorded) as refused:
        jobs.advance(ORG_A, job_id)
    assert refused.value.work == "slice" and account.answered == 5
    assert counts(world) == (5, 5)  # the five calls made; the sixth's was given back


def test_a_count_is_given_back_in_a_first_try_s_time_and_no_more(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock
) -> None:
    """The give-back comes before the save of the slice's cases, in the time that save has: its
    waits end as a first try's do (two seconds), whatever the slice had left, so a busy store
    costs the cases next to nothing of their own time."""
    account = InAll(5, after=30)
    gateway(monkeypatch, account)
    jobs = jobs_on(world, clock=minute)
    job_id = a_job(jobs, world)
    given_back = AuditStore.give_back_call
    had: list[float | None] = []

    def timed(self: AuditStore, counted: Any) -> None:
        had.append(db._left())  # how long a wait that begins now may last
        given_back(self, counted)

    monkeypatch.setattr(AuditStore, "give_back_call", timed)
    with tenancy.acting_for(ORG_A):
        jobs.advance(ORG_A, job_id)
    (left,) = had
    assert left is not None and 0 < left <= db.FIRST_TRY_S
    assert counts(world) == (5, 5)


@pytest.mark.parametrize(
    ("at_once", "said"), [(False, 2), (True, 3)], ids=["as-the-console", "advanced-too-soon"]
)
def test_a_quota_reached_by_a_count_given_back_is_said_again_each_time_it_is_reached(
    world: Store, monkeypatch: pytest.MonkeyPatch, minute: Clock, at_once: bool, said: int
) -> None:
    """A stated cost of giving a count back (ADR-0029, "Left as they are"). The quota's hook, a
    server's alert, hears when the call that reaches the quota is counted. Here 12 cases, a
    quota of 12 and an account that answers 11 a minute: the twelfth call reaches the quota as
    it is counted, the account turns it away, and its count is given back; made a window later
    it reaches the quota again, and the hook hears again. Twice as the console advances the
    job, and once more for each advance a caller sends before the time it was told, whose call
    is turned away, and its count given back, in the same way."""
    account = ByTheMinute(minute, CASES - 1)
    gateway(monkeypatch, account)
    reached: list[tuple[str, str, int]] = []
    jobs = jobs_on(world, clock=minute, quota=CASES, on_quota=lambda *named: reached.append(named))
    job, refusals = advanced(jobs, a_job(jobs, world), sleep=minute.sleep, at_once=at_once)
    assert (job["state"], job["done"]) == ("done", CASES), refusals
    assert counts(world) == (CASES, CASES)  # each call counted once, in the end
    assert reached == [(ORG_A, "eval_llm", CASES)] * said


@pytest.fixture
def model_world(db_target: str, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    """A server whose organizations may run jobs on a model: 100 evaluation calls a day."""
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "eval_llm=100")
    yield from store_world(db_target, tmp_path, monkeypatch)


def test_the_route_answers_such_a_slice_with_its_progress_and_the_seconds_to_wait(
    model_world: Store, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Through the route: `200` with the job's progress and `retry_after`, the provider's own
    time in whole seconds, as `JobWaiting`'s body carries it; the security log says the job
    waits (`eval.waiting`), as it does for a slice that kept nothing. Advanced again at once,
    `429 JobWaiting` with the same seconds. The quota counts the five calls answered."""
    world = model_world
    account = InAll(5, after=30)
    gateway(monkeypatch, account)
    author = world.as_(ORG_A, "agent_author")
    made = world.client.post(
        "/api/store/jobs",
        json={"version": _copy(world), "dataset": {"name": "examples"}, "variants": LLM},
        headers=author,
    )
    assert made.status_code == 201, made.text
    advance = f"/api/store/jobs/{made.json()['id']}/advance"
    capsys.readouterr()
    first = world.client.post(advance, headers=author)
    assert first.status_code == 200, first.text
    job = first.json()
    assert (job["state"], job["done"], job["total"]) == ("running", 5, CASES)
    assert job["retry_after"] == 30 and "turned" not in job
    assert "keeps the 5 of 12 cases" in job["detail"]  # as `JobWaiting` says it
    assert "Advance it again in 30 s" in job["detail"]
    waits = [
        line for line in security_lines(capsys.readouterr().out) if line["event"] == "eval.waiting"
    ]
    assert [(line["reason"], line["count"]) for line in waits] == [("rate_limited", 30)]
    again = world.client.post(advance, headers=author)
    assert again.status_code == 429 and again.json()["error"] == JobWaiting.__name__
    assert again.json()["retry_after"] == 30 and again.headers["retry-after"] == "30"
    assert again.json()["detail"] == job["detail"]  # one sentence, by either road
    assert world.db.org_usage(ORG_A).get("eval_llm") == 5 == account.answered
    shown = world.client.get(advance.removesuffix("/advance"), headers=author).json()
    assert "retry_after" not in shown and "detail" not in shown  # said by the slice alone


# -- a stop -------------------------------------------------------------------------------------


def test_a_stop_ends_an_evaluation_waiting_for_its_account_and_it_is_not_kept(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route's run is waiting a minute for its account when the server is told to stop: the
    wait ends with the signal, the answer is a `503` to send again, and nothing is kept."""
    monkeypatch.setenv("MENDARI_DRAIN_S", "5")
    waiting = threading.Event()
    calls: list[int] = []

    def a_minute(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        waiting.set()
        return httpx.Response(429, headers={"retry-after": "60"})

    gateway(monkeypatch, a_minute)
    client = unhurried(db_target, monkeypatch, providers=LLM, budget_limits={"llm": 100_000})
    answered: list[Any] = []
    asking = threading.Thread(target=lambda: answered.append(client.post(EVALS, json=DATASET)))
    began = time.monotonic()
    asking.start()
    assert waiting.wait(60)
    client.app.state.stop.begin()  # type: ignore[attr-defined]
    asking.join(120)
    assert time.monotonic() - began < ENDED_WITHIN_S  # not the minute
    (answer,) = answered
    assert answer.status_code == 503, answer.text
    assert answer.json()["error"] == EvaluationCut.__name__
    assert "told to stop" in answer.json()["detail"] and "retry-after" in answer.headers
    assert len(calls) <= 8  # those sent before the first was turned away, and none after
    deadline._STOP = None
    assert client.get("/api/evals").json() == []
