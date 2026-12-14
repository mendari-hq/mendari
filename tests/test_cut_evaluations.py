# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 4: an evaluation the deployment cut short is never kept (re-check 2, S1).

An evaluation counts a missing answer as wrong, and a case that does not automate as no
automated miss: a run some of whose calls the deployment, rather than the agent, refused or cut
reads safer than the agent is. A busy store was the first such way found
(`tests/test_busy_evaluations.py`). The others are held here to the same rule, by the same mark
(`providers.base.Run.cut`): a run so cut makes no call from then on and is never kept, what its
calls used is in the usage ledger, and a job's slice is given back.

- **A stop** (point 8). From the stop signal, the drain ends every call: those after it fail as
  `timeout`, and a call under way is cut at its end. Re-check 2's reproduction: the calm agent,
  which automates the triage fixture's 12 cases and misses its 4 urgent ones, was saved as 0
  automated and 0 missed. A run told to stop now makes no new call, and is not kept.
- **A daily count that runs out part-way**: the deployment's budget for a provider type
  (`budget_exhausted`) or an organization's quota (`quota_exhausted`, an evaluation's
  `eval_<type>`). The calls it had left are not made, which reads safer in the same way.

Where the line is: a failure of Mendari's own state at that moment (its store busy, its stop, a
count it keeps) is the deployment's; what the call met beyond it, as a live decision of the same
case would (the agent's service, its own time under the bounds it is served with), is the
agent's. So an agent that runs past the decision's deadline is measured as it is, and its report
kept; the same calls cut by a stop's drain are not.

Each runs on SQLite and Postgres (`db_target`)."""

from __future__ import annotations

import ast
import json
import threading
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from mendari import settings
from mendari.core import tenancy
from mendari.core.agent_store import StoreError
from mendari.core.audit import AuditStore
from mendari.core.db import within
from mendari.core.decision import CallBudget, Decision
from mendari.errors import EvaluationCut, JobPaused, Unavailable
from mendari.evals.store_jobs import JobStore
from mendari.providers import deadline
from mendari.providers.agent import AgentProvider
from mendari.server.capacity import EVAL_WORKERS
from tests.conftest import CALM_ANSWERS, CALM_URL, CALM_VERSION, ROOT, security_lines
from tests.test_store_busy import unhurried
from tests.test_store_jobs import _copy
from tests.test_store_uploads import ORG_A, Store, store_world

PACKAGE = ROOT / "src" / "mendari"
SPENT = ("budget_exhausted", "quota_exhausted")
EVALS = "/api/agents/mendari-test/triage/evals"
DATASET = {"dataset": "examples"}
CALM = {"screen": "agent", "router": "agent"}
# The calm agent's figures on the triage fixture's 12 examples: every case automated, every one
# of the 4 urgent ones missed (`tests/conftest.py`: urgency "no", confidently, on every case).
AGENTS_OWN = {"AUTO": 12, "auto_missed": 4}
URGENT = ("urgency", "yes")  # the fixture's critical label


def slow_calm_agent(monkeypatch: pytest.MonkeyPatch, seconds: float) -> list[float]:
    """The calm agent service, each call taking `seconds`: the list gets each call's start."""
    monkeypatch.setenv("MENDARI_AGENT_URL", CALM_URL)
    monkeypatch.delenv("MENDARI_AGENT_TOKEN", raising=False)
    calls: list[float] = []
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        with lock:
            calls.append(time.monotonic())
        time.sleep(seconds)
        asked = [question["key"] for question in json.loads(request.content)["questions"]]
        answers = {key: CALM_ANSWERS[key] for key in asked}
        body = {"model": "calm-agent", "service_version": CALM_VERSION, "answers": answers}
        return httpx.Response(200, json=body)

    original = AgentProvider.__init__

    def init(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = httpx.Client(transport=httpx.MockTransport(handler))
        original(self, *args, **kwargs)

    monkeypatch.setattr(AgentProvider, "__init__", init)
    return calls


def shown(report: dict[str, Any]) -> dict[str, Any]:
    """What a report says of the agent: its automated cases and its automated urgent misses."""
    decisions = report["decisions"]
    (urgent,) = [c for c in decisions["critical"] if (c["question"], c["label"]) == URGENT]
    return {"AUTO": decisions["outcome_counts"]["AUTO"], "auto_missed": urgent["auto_missed"]}


def usage(store: AuditStore) -> int:
    """The remote calls the usage ledger holds for evaluations."""
    return sum(int(row["calls"]) for row in store.usage_ledger() if row["purpose"] == "evaluation")


@pytest.fixture
def no_stop(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The process serves (its stop is the test's own), and serves again after."""
    monkeypatch.setattr(deadline, "_STOP", None)
    yield
    deadline._STOP = None


# -- a stop -------------------------------------------------------------------------------------


@pytest.mark.usefixtures("no_stop")
def test_an_evaluation_a_stop_cut_is_not_kept(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Re-check 2's reproduction, kept: the stop begun while an evaluation of 12 cases runs on 8
    threads, its first calls under way, each call taking 0.25 s, the drain 0.3 s. It was saved
    as 0 automated and 0 missed, answered `200`. It is a `503` with a `Retry-After` now,
    nothing saved, what its calls used counted, and the security log says why; after the stop,
    the same evaluation is the agent's own."""
    monkeypatch.setenv("MENDARI_DRAIN_S", "0.3")
    calls = slow_calm_agent(monkeypatch, 0.25)
    client = unhurried(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 1000})
    capsys.readouterr()
    answered: list[Any] = []
    asking = threading.Thread(target=lambda: answered.append(client.post(EVALS, json=DATASET)))
    asking.start()
    while not calls:  # its first calls under way, as in the re-check (0.05 s in)
        time.sleep(0.005)
    client.app.state.stop.begin()  # type: ignore[attr-defined]  # the drain ends 0.3 s from here
    asking.join(60)
    (answer,) = answered
    assert answer.status_code == 503, answer.text
    assert "retry-after" in answer.headers
    assert answer.json()["error"] == EvaluationCut.__name__
    assert "told to stop" in answer.json()["detail"]
    said = [line for line in security_lines(capsys.readouterr().out) if line["event"] != "request"]
    cut = [line for line in said if line["event"] == "eval.unrecorded"]
    assert [(line["reason"], line["count"]) for line in cut] == [("stop", 0)], said
    deadline._STOP = None  # served again: a server started after the stop
    assert client.get("/api/evals").json() == []  # nothing saved
    with AuditStore(db_target) as store:
        assert usage(store) > 0  # what its calls used, counted
    again = client.post(EVALS, json=DATASET)
    assert again.status_code == 200, again.text
    assert shown(again.json()) == AGENTS_OWN


@pytest.mark.usefixtures("no_stop")
def test_a_run_told_to_stop_makes_no_new_call(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run cut by the stop will not be kept, so it starts no call from the signal on: the
    calls under way end within the drain, and no case after them is sent. The stop comes as the
    first call reaches the service, each call taking 0.5 s: each of the eight threads has one
    call under way at most, so the run sends 8 calls at most of its 24 (12 cases, two calls
    each), where it sent all 24."""
    monkeypatch.setenv("MENDARI_DRAIN_S", "5")
    calls = slow_calm_agent(monkeypatch, 0.5)
    client = unhurried(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 1000})
    answered: list[Any] = []
    asking = threading.Thread(target=lambda: answered.append(client.post(EVALS, json=DATASET)))
    asking.start()
    while not calls:
        time.sleep(0.005)
    client.app.state.stop.begin()  # type: ignore[attr-defined]  # the first calls under way
    asking.join(60)
    assert answered[0].status_code == 503, answered[0].text
    assert len(calls) <= 8, len(calls)


@pytest.fixture
def world(db_target: str, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from store_world(db_target, tmp_path, monkeypatch)


def jobs_on(world: Store, monkeypatch: pytest.MonkeyPatch, budget: CallBudget) -> JobStore:
    """Jobs whose decisions ask the calm agent service, 0.1 s a call, under `budget`."""
    slow_calm_agent(monkeypatch, 0.1)
    return JobStore(
        world.client.app.state.agent_store,  # type: ignore[attr-defined]
        served=lambda: {},
        decision_for=lambda agent, variants: Decision(
            agent,
            providers=dict(variants),
            budget=budget.for_evaluation(),
            deadline_s=15,
            origin_cap=False,
        ),
    )


def a_job(jobs: JobStore, world: Store) -> str:
    made = jobs.create(
        ORG_A, by="user-1", digest=_copy(world), dataset={"name": "examples"}, variants=CALM
    )
    return str(made["id"])


def finished(jobs: JobStore, job_id: str, *, pay_again: bool = False) -> dict[str, Any]:
    """The job advanced until it ends, and its report."""
    confirm = pay_again
    with tenancy.acting_for(ORG_A):
        for _ in range(100):
            state = jobs.advance(ORG_A, job_id, pay_again=confirm)
            confirm = False
            if state["state"] in ("done", "failed"):
                break
        assert state["state"] == "done", state
        with jobs.store._db.session(exclusive=False) as db:
            row = db.one("SELECT report FROM eval_reports WHERE id = ?", (state["report_id"],))
    return dict(json.loads(row["report"]))


@pytest.mark.usefixtures("no_stop")
def test_a_job_slice_a_stop_cut_is_not_kept(world: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-check 2's reproduction for a job, kept: every slice inside the stop. Its report was
    kept with 1 automated and 1 missed. Told to stop before its first case, the slice decides
    none now and gives its claim back, so another instance takes it at once; there, the job's
    report is the agent's."""
    jobs = jobs_on(world, monkeypatch, CallBudget(world.db, {"agent": 1000}))
    job_id = a_job(jobs, world)
    # Told to stop: from the signal a slice makes no call, whatever is left of the drain; the drain
    # is long enough for its reads on a loaded machine, which a drain of 0.3 s was not.
    deadline.stop_by(time.monotonic() + 5.0)
    with tenancy.acting_for(ORG_A), pytest.raises(EvaluationCut) as cut:
        jobs.advance(ORG_A, job_id)
    assert cut.value.reason == "stop"
    # Another instance, serving, reads what the cut left: here, past the drain, every wait would
    # be given a millisecond, too little for a read on a loaded machine (re-check 3's sweep).
    deadline._STOP = None
    with jobs.store._db.session(exclusive=False) as db:
        row = db.one("SELECT state, done, claim, report_id FROM store_jobs WHERE id = ?", (job_id,))
    assert (row["state"], int(row["done"]), row["claim"], row["report_id"]) == (
        "running",
        0,
        None,
        None,
    )
    assert shown(finished(jobs, job_id)) == AGENTS_OWN


@pytest.mark.usefixtures("no_stop")
def test_a_slice_cut_as_the_drain_ends_still_gives_its_claim_back(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its calls cut at the drain's end, a slice gives its claim back after the drain has ended,
    when every wait that begins is given a millisecond: the claim's release is one of the last
    steps of work cut there, and has the record's first try (2 s), so another instance takes
    the slice at once. Behind another writer for 0.2 s it waited a millisecond, failed quietly,
    and the claim held the slice for its two minutes."""
    jobs = jobs_on(world, monkeypatch, CallBudget(world.db, {"agent": 1000}))
    job_id = a_job(jobs, world)
    real_slice, real_release = JobStore._slice, JobStore._release

    def cut_as_the_drain_ends(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        deadline.stop_by(time.monotonic() - 0.01)  # claimed; then the drain ends
        return real_slice(self, *args, **kwargs)

    def released_behind_a_writer(self: JobStore, *args: Any, **kwargs: Any) -> None:
        held = threading.Event()

        def another_writer() -> None:  # its own waits begun before the drain ended
            with within(time.monotonic() + 5), self.store._db.session(exclusive=True):
                held.set()
                time.sleep(0.2)

        writer = threading.Thread(target=another_writer)
        writer.start()
        assert held.wait(5)
        try:
            real_release(self, *args, **kwargs)
        finally:
            writer.join(5)

    monkeypatch.setattr(JobStore, "_slice", cut_as_the_drain_ends)
    monkeypatch.setattr(JobStore, "_release", released_behind_a_writer)
    # Its first read past the drain meets a millisecond's bound (`StoreBusy`), or its first call
    # the stop (`EvaluationCut`): either way it keeps nothing and gives its claim back.
    with tenancy.acting_for(ORG_A), pytest.raises(Unavailable):
        jobs.advance(ORG_A, job_id)
    deadline._STOP = None
    with jobs.store._db.session(exclusive=False) as db:
        row = db.one("SELECT claim, claimed_until FROM store_jobs WHERE id = ?", (job_id,))
    assert (row["claim"], row["claimed_until"]) == (None, None)


@pytest.mark.usefixtures("no_stop")
def test_a_slice_that_fails_as_the_drain_ends_still_writes_its_job_failed(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slice that fails for the job's own reason (its agent changed since the job was made) as
    the drain ends writes the job failed as a last step, as a claim given back is (re-check 3,
    n4): behind another writer for 0.2 s, it waited a millisecond, the write was refused, and the
    claim held the slice for its two minutes. It is answered from its write."""
    jobs = jobs_on(world, monkeypatch, CallBudget(world.db, {"agent": 1000}))
    job_id = a_job(jobs, world)
    real_fail = JobStore._fail

    def changed_as_the_drain_ends(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        deadline.stop_by(time.monotonic() - 0.01)  # claimed; then the drain ends
        raise StoreError("the agent this job runs is no longer the one it was created for")

    def failed_behind_a_writer(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        held = threading.Event()

        def another_writer() -> None:  # its own waits begun before the drain ended
            with within(time.monotonic() + 5), self.store._db.session(exclusive=True):
                held.set()
                time.sleep(0.2)

        writer = threading.Thread(target=another_writer)
        writer.start()
        assert held.wait(5)
        try:
            return real_fail(self, *args, **kwargs)
        finally:
            writer.join(5)

    monkeypatch.setattr(JobStore, "_slice", changed_as_the_drain_ends)
    monkeypatch.setattr(JobStore, "_fail", failed_behind_a_writer)
    with tenancy.acting_for(ORG_A):
        answered = jobs.advance(ORG_A, job_id)
    deadline._STOP = None
    assert (answered["state"], answered["error"]) == (
        "failed",
        "the agent this job runs is no longer the one it was created for",
    )
    with jobs.store._db.session(exclusive=False) as db:
        row = db.one("SELECT state, claim, claimed_until FROM store_jobs WHERE id = ?", (job_id,))
    assert (row["state"], row["claim"], row["claimed_until"]) == ("failed", None, None)
    assert jobs.job(ORG_A, job_id) == answered  # the answer is what was written


# -- a daily count that runs out part-way ------------------------------------------------------


@pytest.mark.usefixtures("no_stop")
def test_an_evaluation_whose_budget_runs_out_part_way_is_not_kept(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The deployment's daily budget for the agent's calls (9) runs out at the fifth case: the
    calls left are not made, so the run is not kept. A `429` until midnight, which says what to
    raise; the calls it made are counted in the usage ledger, each once, and none is made after
    the refusal: not even one whose own count had passed while another thread's was refused,
    since a marked run makes no call from then on (it would be billed for a run that is thrown
    away). So the budget may be ahead of the calls made, by one a worker at most: the eight
    workers' counts race, the one refused spent nothing, and each of the seven others had at
    most one count that passed and was then not sent."""
    calls = slow_calm_agent(monkeypatch, 0.0)
    client = unhurried(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 9})
    capsys.readouterr()
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 429, answer.text
    assert int(answer.headers["retry-after"]) > 0
    body = answer.json()
    assert body["error"] == EvaluationCut.__name__
    assert "daily budget" in body["detail"] and "raise" in body["detail"].lower()
    said = [line for line in security_lines(capsys.readouterr().out) if line["event"] != "request"]
    cut = [line for line in said if line["event"] == "eval.unrecorded"]
    assert [line["reason"] for line in cut] == ["budget_exhausted"], said
    assert client.get("/api/evals").json() == []
    with AuditStore(db_target) as store:
        counted = store.usage("agent")
        assert usage(store) == len(calls)  # each call made, in the usage ledger once
    assert counted == 9  # every call the budget let through, and none past it
    assert 9 - (EVAL_WORKERS - 1) <= len(calls) <= 9  # by logic, whatever the machine's load


@pytest.mark.usefixtures("no_stop")
def test_a_job_slice_whose_budget_runs_out_keeps_the_cases_before_and_runs_on_once_it_allows(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slice the budget cut keeps the cases it decided whole before the case under way, and
    gives its claim back (re-check 8, R8-2: it kept none). Each case is two calls of the agent's
    service; the budget of three admits the first case's and the second case's first: the
    first case is kept, the second dropped, its call counted, and the refusal, which would pay
    for that call again, carries no wait to send it again. Once the budget allows, the job runs
    on to the agent's figures."""
    jobs = jobs_on(world, monkeypatch, CallBudget(world.db, {"agent": 3}))
    job_id = a_job(jobs, world)
    with tenancy.acting_for(ORG_A), pytest.raises(EvaluationCut) as cut:
        jobs.advance(ORG_A, job_id)
    assert cut.value.reason == "budget_exhausted" and cut.value.status == 429
    assert cut.value.paid_again  # the second case's first call: paid for, and paid again
    shown_job = jobs.job(ORG_A, job_id)
    assert (shown_job["state"], shown_job["done"]) == ("running", 1)
    raised = jobs_on(world, monkeypatch, CallBudget(world.db, {"agent": 1000}))
    with tenancy.acting_for(ORG_A), pytest.raises(JobPaused) as paused:
        raised.advance(ORG_A, job_id)
    assert paused.value.status == 429 and paused.value.error == "EvaluationCut"
    assert shown(finished(raised, job_id, pay_again=True)) == AGENTS_OWN


# -- where the line is ---------------------------------------------------------------------------


@pytest.mark.usefixtures("no_stop")
def test_an_agent_past_the_decision_s_deadline_is_measured_as_it_is(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent's own time is the agent's: a service slower than the decision's deadline (0.2 s
    against 0.25 s) times out on every call, as a live decision's would, and the run is kept as
    it is, with its errors. The same calls cut by a stop's drain are not (above). (The setting
    takes whole seconds from 10: the deadline is given to the server as its setting would.)"""
    monkeypatch.setattr(settings, "decision_deadline_s", lambda: 0.2)
    slow_calm_agent(monkeypatch, 0.25)
    client = unhurried(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 1000})
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 200, answer.text
    report = answer.json()
    assert set(report["errors"]) == {"timeout"}, report["errors"]
    assert shown(report)["AUTO"] == 0
    assert len(client.get("/api/evals").json()) == 1  # kept


# -- every place a count refuses a call marks the run ---------------------------------------------


def _calls(tree: ast.AST, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (getattr(node.func, "id", None) == name or getattr(node.func, "attr", None) == name)
    ]


def test_every_count_that_refuses_a_call_marks_its_run() -> None:
    """A daily count's refusal (`budget_exhausted`, `quota_exhausted`) is made where the counts
    are kept (the store's `consume_call` and `consume_org`, and the decisions quota a live
    decision is admitted under), and reaches a call only through the budget's count
    (`CallBudget.acquire`), which passes every such refusal through `count_ran_out`: a run whose
    count ran out is marked there, as a busy store's call is in `store_busy`."""
    made = set()
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        owner: dict[int, str] = {}
        for function in ast.walk(tree):
            if isinstance(function, ast.FunctionDef):
                for node in ast.walk(function):
                    owner[id(node)] = function.name
        for call in _calls(tree, "ProviderError"):
            first = call.args[0] if call.args else None
            if isinstance(first, ast.Constant) and first.value in SPENT:
                made.add((path.relative_to(PACKAGE).as_posix(), owner.get(id(call), "")))
    assert made == {
        ("core/audit/_usage.py", "consume_call"),
        ("core/decision.py", "_charge_org"),
    }, made
    source = (PACKAGE / "core" / "decision.py").read_text()
    (acquire,) = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef) and node.name == "acquire"
    ]
    raised = [node for node in ast.walk(acquire) if isinstance(node, ast.Raise)]
    assert raised, "the budget's count raises"
    for node in raised:
        assert isinstance(node.exc, ast.Call), ast.unparse(node)
        assert getattr(node.exc.func, "id", None) in ("count_ran_out", "store_busy"), ast.unparse(
            node
        )


def test_a_live_decision_over_its_budget_is_recorded_as_before(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a run is cut: a live decision whose call the budget refuses records the failure and
    goes to a person, as before (its calls are not an agent's figures)."""
    slow_calm_agent(monkeypatch, 0.0)
    client = unhurried(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 0})
    decided = client.post(
        "/api/agents/mendari-test/triage/decide",
        json={"message": {"subject": "refill", "body": "a refill please"}},
    )
    assert decided.status_code == 200, decided.text
    assert set(decided.json()["errors"].values()) == {"budget_exhausted"}
    assert decided.json()["outcome"] != "AUTO"
