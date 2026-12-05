# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 4: in a run, a decision's deadline counts the agent's side only (re-check 4,
R4-9).

A decision's deadline is one wall clock over its remote calls (`providers/deadline.py`), which a
live decision needs: its caller, and its platform, wait on the whole. A run's figures are an
agent's (`providers.base.Run`: an evaluation, a job's slice), and nobody waits on one of its
cases: there, a wait of Mendari's own before a call (its store asked for the organization's
connection or for the daily budget's count) that the deadline counted would leave the service
less than its time, or none. Past the deadline the call that was never made failed as `timeout`,
the agent's code, and the run was kept: the calm agent's 12 automated cases and 4 urgent misses
read as 0 and 0, with the service asked nothing.

A wait there that runs out is `store_busy`, and marks the run. One that does not run out is a
block of Mendari's own (`deadline.ours`): in a run that waits, the deadline's instant moves by
what the block took, so the service always has the time a live decision gives it on a free
store, and a `timeout` in a kept run is the service's own. No threshold says how slow a store
may be: the block is timed, and that time is not counted.

The clock here is the deadlines' own (`deadline._now`), moved forward for the decision under way
alone (`took`): a count that "takes" 500 s takes none of the test's time, and no load on the
machine changes what is measured. The route tests run on SQLite and Postgres (`db_target`)."""

from __future__ import annotations

import ast
import json
import threading
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from mendari import alerts
from mendari.core import tenancy
from mendari.core.agent import Agent
from mendari.core.audit import AuditStore
from mendari.core.decision import CallBudget, Decision
from mendari.errors import EvaluationCut
from mendari.evals.harness import evaluation, resolve_dataset
from mendari.providers import deadline, llm
from mendari.providers.agent import AgentProvider, Connection
from mendari.providers.base import measuring
from mendari.server import app as app_module
from tests.conftest import CALM_ANSWERS, CALM_URL, CALM_VERSION, ROOT, message
from tests.test_cut_evaluations import AGENTS_OWN, CALM, DATASET, EVALS, shown, slow_calm_agent
from tests.test_store_busy import unhurried
from tests.test_usage_ledger import completion, even, gateway

PACKAGE = ROOT / "src" / "mendari"
# How long each wait of Mendari's own "takes" here: past the longest deadline a deployment may
# set (270 s), so that a deadline that counted one such wait has passed, whatever it is.
SLOW_S = 500.0
# The calm agent's 12 cases make 24 calls (two a case), and the fixture's `llm` variants 12 (its
# two slots share a call): an organization that may make just as many a day reaches its quota at
# the run's last call, which is made, and no call is refused after it.
CALLS = 24
LLM = {"router": "llm", "screen": "llm"}
LLM_CALLS = 12
# What the test's clock has been moved forward by, for the decision under way alone: each case
# of a run decides in a context of its own (`parallel_map`).
SKEW: ContextVar[float] = ContextVar("the_tests_clock_moved_by", default=0.0)


@pytest.fixture
def took(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """`took(seconds)`: that much time passes, on the deadlines' clock, for the decision that
    calls it and for no other."""
    monkeypatch.setattr(deadline, "_now", lambda: time.monotonic() + SKEW.get())
    return lambda seconds: SKEW.set(SKEW.get() + seconds) and None


@pytest.fixture
def no_stop(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(deadline, "_STOP", None)
    yield
    deadline._STOP = None


# -- the block -----------------------------------------------------------------------------------


def test_a_block_of_mendari_s_own_is_not_counted_where_only_the_agent_s_side_is(
    took: Callable[[float], None],
) -> None:
    with deadline.agents_side_only(), deadline.decision_deadline(10):
        with deadline.ours():
            took(7)  # the store, asked what the call needs
        left = deadline.remaining()
        assert left is not None and 9.9 < left <= 10  # none of the 7 s was the deadline's
        took(4)  # the service, answering
        left = deadline.remaining()
        assert left is not None and 5.9 < left <= 6
        with deadline.ours():
            took(SLOW_S)
        assert not deadline.past()
        took(7)
        assert deadline.past()  # its own 11 s of 10: the agent's


def test_a_live_decision_keeps_one_clock(took: Callable[[float], None]) -> None:
    """Outside a run that waits, a block of Mendari's own is the deadline's as before: a live
    decision's caller waits on the whole, and so does a person who checks a connection."""
    with deadline.decision_deadline(10):
        with deadline.ours():
            took(7)
        left = deadline.remaining()
        assert left is not None and 2.9 < left <= 3
    with measuring(), deadline.decision_deadline(10):  # a run that does not wait: the check
        with deadline.ours():
            took(7)
        left = deadline.remaining()
        assert left is not None and 2.9 < left <= 3


def test_a_block_inside_another_is_counted_once(took: Callable[[float], None]) -> None:
    with deadline.agents_side_only(), deadline.decision_deadline(10):
        with deadline.ours():
            took(3)
            with deadline.ours():
                took(4)
            deadline.not_the_agents(4)  # inside a block: the block's own, not counted again
        left = deadline.remaining()
        assert left is not None and 9.9 < left <= 10


def test_a_deadline_inside_another_carries_out_what_was_mendari_s_own(
    took: Callable[[float], None],
) -> None:
    with deadline.agents_side_only(), deadline.decision_deadline(20):
        with deadline.decision_deadline(10):
            with deadline.ours():
                took(7)
            left = deadline.remaining()
            assert left is not None and 9.9 < left <= 10
        left = deadline.remaining()
        assert left is not None and 19.9 < left <= 20  # the outer deadline did not count it either


def test_a_span_that_was_not_the_agent_s_is_taken_off_as_a_block_is(
    took: Callable[[float], None],
) -> None:
    """A try the deployment's own account turned away is known for one only once it ends: its
    time is taken off then (`not_the_agents`)."""
    with deadline.agents_side_only(), deadline.decision_deadline(10):
        took(6)
        deadline.not_the_agents(6)
        left = deadline.remaining()
        assert left is not None and 9.9 < left <= 10
    with deadline.decision_deadline(10):  # a live decision: one clock
        took(6)
        deadline.not_the_agents(6)
        left = deadline.remaining()
        assert left is not None and 3.9 < left <= 4


def test_a_stop_s_drain_still_ends_a_deadline_that_moved(
    took: Callable[[float], None], no_stop: None
) -> None:
    """What a block took moves the decision's deadline, never the process's stop."""
    with deadline.agents_side_only(), deadline.decision_deadline(10):
        deadline.stop_by(time.monotonic() + 5)
        with deadline.ours():
            took(7)
        assert deadline.past()  # the drain ended meanwhile


# -- a run: the budget's count and the connection's read -------------------------------------


def slow_counts(
    monkeypatch: pytest.MonkeyPatch, took: Callable[[float], None], seconds: float = SLOW_S
) -> list[int]:
    """Every count of a call's daily budget takes `seconds` and succeeds: a wait for a pooled
    connection, inside its bound, which no `StoreBusy` ends. The list gets one entry a count."""
    counted = AuditStore.consume_call
    counts: list[int] = []

    def slow(self: AuditStore, *args: Any, **kwargs: Any) -> Any:
        counts.append(1)
        took(seconds)
        return counted(self, *args, **kwargs)

    monkeypatch.setattr(AuditStore, "consume_call", slow)
    return counts


@pytest.mark.usefixtures("no_stop")
def test_a_slow_store_before_a_call_takes_none_of_the_service_s_time(
    db_target: str, monkeypatch: pytest.MonkeyPatch, took: Callable[[float], None]
) -> None:
    """Re-check 4's reproduction, kept: each count of the budget takes longer than the decision's
    deadline, and succeeds. The service was asked nothing, every call failed as its `timeout`,
    and the report was saved (AUTO 0, misses 0, 36 `timeout`). The service is asked every call
    now, and the report is the agent's own."""
    calls = slow_calm_agent(monkeypatch, 0.0)
    counts = slow_counts(monkeypatch, took)
    client = unhurried(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 1000})
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 200, answer.text
    assert len(counts) == 24  # two calls a case, each counted
    assert len(calls) == 24, "a call was not made: the deadline counted the store's own wait"
    report = answer.json()
    assert report["errors"] == {} and shown(report) == AGENTS_OWN
    assert len(client.get("/api/evals").json()) == 1


@pytest.mark.usefixtures("no_stop")
def test_a_slow_read_of_the_connection_takes_none_of_the_service_s_time(
    triage_agent: Agent, monkeypatch: pytest.MonkeyPatch, took: Callable[[float], None]
) -> None:
    """The organization's connection for the agent is read before each call, from the store: a
    read that takes longer than the deadline, and succeeds, left the call unmade."""
    calls = slow_calm_agent(monkeypatch, 0.0)
    reads: list[str] = []

    def slow_read(agent_id: str) -> Connection | None:
        reads.append(agent_id)
        took(SLOW_S)
        return None  # none is set: the deployment's own service answers

    decision = Decision(triage_agent, providers=CALM, connection_source=slow_read, deadline_s=20)
    run = evaluation(decision, resolve_dataset(triage_agent, "examples"), workers=8)
    assert reads and len(calls) == 24
    assert run.report["errors"] == {} and shown(run.report) == AGENTS_OWN


@pytest.mark.usefixtures("no_stop")
def test_a_slow_read_of_the_deployment_s_own_key_takes_none_of_the_model_s_time(
    triage_agent: Agent, monkeypatch: pytest.MonkeyPatch, took: Callable[[float], None]
) -> None:
    """The deployment's own key for its model endpoint is read before each call (a credential
    fetch, on some platforms: a token asked of the platform). That read is Mendari's own: one
    that takes longer than the deadline, and succeeds, left the call unmade and the case the
    agent's `timeout` (re-check 5, n7: the block was there, and no test held it)."""
    calls: list[int] = []

    def model(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json=completion(even(request)))

    gateway(monkeypatch, model)
    read = llm.bearer_token
    reads: list[str] = []

    def slow_key(base_url: str) -> str | None:
        reads.append(base_url)
        took(SLOW_S)
        return read(base_url)

    monkeypatch.setattr(llm, "bearer_token", slow_key)
    decision = Decision(triage_agent, providers=LLM, deadline_s=20)
    run = evaluation(decision, resolve_dataset(triage_agent, "examples"), workers=8)
    assert len(reads) == len(calls) == LLM_CALLS, "a call was not made: the key's read was counted"
    assert run.report["errors"] == {}
    assert 0 <= run.report["run"]["latency_ms"]["max"] < 60_000
    # A live decision keeps one clock: the same read leaves its call unmade.
    live = decision.decide(resolve_dataset(triage_agent, "examples").records[0]["input"])
    assert set(live.errors.values()) == {"timeout"} and len(calls) == LLM_CALLS


@pytest.mark.usefixtures("no_stop")
def test_a_case_that_waited_whose_service_then_ran_past_its_own_timeout_is_the_agent_s_timeout(
    store: AuditStore,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    took: Callable[[float], None],
) -> None:
    """The other side of the line. The count takes longer than the deadline, then the service
    takes longer than its own timeout (0.3 s against 0.2 s): `timeout`, the agent's, in a run
    that is kept. The service is shown to have had its whole time: each call was made, and with
    its own timeout, not what a deadline that counted the wait would have left it (nothing)."""
    monkeypatch.setenv("MENDARI_AGENT_URL", CALM_URL)
    monkeypatch.delenv("MENDARI_AGENT_TOKEN", raising=False)
    given: list[float] = []
    lock = threading.Lock()

    def late(request: httpx.Request) -> httpx.Response:
        with lock:
            given.append(request.extensions["timeout"]["read"])
        time.sleep(0.3)
        asked = [question["key"] for question in json.loads(request.content)["questions"]]
        answers = {key: CALM_ANSWERS[key] for key in asked}
        return httpx.Response(
            200, json={"model": "calm-agent", "service_version": CALM_VERSION, "answers": answers}
        )

    original = AgentProvider.__init__

    def init(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = httpx.Client(transport=httpx.MockTransport(late))
        original(self, *args, **kwargs)
        self.settings = self.settings.model_copy(update={"timeout_seconds": 0.2})

    monkeypatch.setattr(AgentProvider, "__init__", init)
    counts = slow_counts(monkeypatch, took)
    budget = CallBudget(store, {"agent": 1000})
    decision = Decision(triage_agent, providers=CALM, budget=budget, deadline_s=20)
    run = evaluation(decision, resolve_dataset(triage_agent, "examples"), workers=8)
    # Its router's call ran past its time, so no case reached its screen's: 12 calls, each given
    # the service's own 0.2 s whole.
    assert len(counts) == len(given) > 0, "a call was not made: the deadline counted the wait"
    assert set(given) == {0.2}, given
    assert set(run.report["errors"]) == {"timeout"}  # the agent's own, counted and kept
    assert shown(run.report)["AUTO"] == 0


@pytest.mark.usefixtures("no_stop")
def test_a_live_decision_whose_store_is_slow_still_ends_at_its_deadline(
    db_target: str, monkeypatch: pytest.MonkeyPatch, took: Callable[[float], None]
) -> None:
    """A live decision keeps one clock: its caller waits on the whole, so a count that outlasts
    the deadline leaves the call unmade (`timeout`), and the decision, recorded, goes to a
    person, as before."""
    calls = slow_calm_agent(monkeypatch, 0.0)
    slow_counts(monkeypatch, took)
    client = unhurried(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 1000})
    decided = client.post("/api/agents/mendari-test/triage/decide", json=message("a refill"))
    assert decided.status_code == 200, decided.text
    assert set(decided.json()["errors"].values()) == {"timeout"}
    assert decided.json()["outcome"] != "AUTO" and calls == []


# -- the alert a reached quota sends (re-check 5, R5-2) --------------------------------------------


class Webhook:
    """The deployment's own alert webhook, on this machine: it answers `200` at once, or reads
    the alert and says nothing (the client's own timeout ends the post)."""

    def __init__(self, answers: bool) -> None:
        self.answers, self.had = answers, 0
        self.release = threading.Event()
        hook = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("content-length", 0)))
                hook.had += 1
                if not hook.answers:
                    hook.release.wait(30)
                    return
                self.send_response(200)
                self.send_header("content-length", "0")
                self.end_headers()

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = False  # joined at the end, so no socket is left open
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/alerts"


@pytest.fixture(params=[True, False], ids=["webhook-answers", "webhook-says-nothing"])
def webhook(request: pytest.FixtureRequest) -> Iterator[Webhook]:
    made = Webhook(request.param)
    yield made
    made.release.set()
    made.server.shutdown()
    made.server.server_close()


@pytest.mark.usefixtures("no_stop")
def test_the_alert_of_a_quota_reached_takes_none_of_the_service_s_time(
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    took: Callable[[float], None],
    webhook: Webhook,
) -> None:
    """Re-check 5's reproduction, kept. The call that reaches an organization's quota is made,
    and what the deployment does on reaching it is done on that call's path, before it is sent:
    the alert is posted to its webhook and recorded in the store (`server/app.py`
    `quota_alert`). That is Mendari's own, as the count is. It was done after the count's block
    and counted by the deadline: with a webhook slow or silent, the call that reached the quota
    was cut as the agent's `timeout`, in a run that was kept (its last call reaches the quota
    exactly, so none is refused). Here the organization may make 12 evaluation calls of a model
    a day (`eval_llm`, the quota a job on a model needs set) and the fixture's 12 cases make 12;
    the post takes 500 s, on the deadlines' clock, to a webhook that answers or says nothing.
    The model is asked every call, and no case of the report fails."""
    calls: list[int] = []

    def model(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json=completion(even(request)))

    gateway(monkeypatch, model)
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", f"eval_llm={LLM_CALLS}")
    monkeypatch.setenv("MENDARI_ALERT_WEBHOOK", webhook.url)
    # A webhook that says nothing is given up at the post's own timeout: a moment, here.
    monkeypatch.setattr(app_module, "QUOTA_ALERT_TIMEOUT_S", 0.3)
    post = alerts._post
    posted: list[Any] = []

    def slow_post(*args: Any, **kwargs: Any) -> Any:
        try:
            posted.append(post(*args, **kwargs))
        finally:
            took(SLOW_S)
        return posted[-1]

    monkeypatch.setattr(alerts, "_post", slow_post)
    client = unhurried(db_target, monkeypatch, providers=LLM, budget_limits={"llm": 100_000})
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 200, answer.text
    assert webhook.had == 1 and len(posted) == 1  # the quota was reached, and said once
    assert (posted[0][1] is None) is webhook.answers  # delivered, or not: the run is the same
    assert len(calls) == LLM_CALLS, "a call was not made: the deadline counted the quota's alert"
    report = answer.json()
    assert report["errors"] == {}
    assert sum(report["decisions"]["outcome_counts"].values()) == LLM_CALLS
    assert 0 <= report["run"]["latency_ms"]["max"] < 60_000  # nor is it the case's latency
    assert len(client.get("/api/evals").json()) == 1


@pytest.mark.usefixtures("no_stop")
def test_whatever_a_reached_quota_s_hook_does_is_mendari_s_own_in_a_run_and_one_clock_live(
    store: AuditStore,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    took: Callable[[float], None],
) -> None:
    """The budget's whole hook is a block of Mendari's own, where a provider calls it
    (`Provider.charge`): the count, and whatever a reached quota's hook does. In a run that
    waits it takes nothing from the call it is for. A live decision keeps one clock: its caller
    waits on the whole, so a hook that outlasts the deadline leaves the call unmade (`timeout`),
    as before."""
    calls = slow_calm_agent(monkeypatch, 0.0)
    told: list[tuple[str, str, int]] = []

    def slow_hook(org: str, metric: str, limit: int) -> None:
        told.append((org, metric, limit))
        took(SLOW_S)

    limits = {"eval_agent": CALLS, "agent": 2}
    budget = CallBudget(store, {"agent": 1000}, org_limits=limits, on_quota_reached=slow_hook)
    examples = resolve_dataset(triage_agent, "examples")
    in_a_run = Decision(triage_agent, providers=CALM, budget=budget.for_evaluation(), deadline_s=20)
    run = evaluation(in_a_run, examples, workers=8)
    assert told == [(tenancy.DEFAULT_ORG, "eval_agent", CALLS)]
    assert len(calls) == CALLS and run.report["errors"] == {}
    assert shown(run.report) == AGENTS_OWN
    assert 0 <= run.report["run"]["latency_ms"]["max"] < 60_000
    # Live: its second call reaches the organization's own quota of two, and is not made.
    live = Decision(triage_agent, providers=CALM, budget=budget, deadline_s=20)
    decided = live.decide(examples.records[0]["input"])
    assert told[-1] == (tenancy.DEFAULT_ORG, "agent", 2) and len(calls) == CALLS + 1
    assert "timeout" in decided.errors.values() and decided.outcome.value != "AUTO"


# -- a case's latency ------------------------------------------------------------------------------


@pytest.mark.usefixtures("no_stop")
def test_a_case_s_latency_in_a_run_counts_the_agent_s_side_only(
    store: AuditStore,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    took: Callable[[float], None],
) -> None:
    """A run's report says how long the agent took (its latency's p50 and p95, which the
    leaderboard ranks variants by). Each count of the budget takes 500 s here, and succeeds: a
    case's latency counts none of it, as its deadline counts none, where it read 1,000 s a case
    (two calls, two counts). A live decision's latency is its caller's whole wait, as before."""
    slow_calm_agent(monkeypatch, 0.0)
    slow_counts(monkeypatch, took)
    budget = CallBudget(store, {"agent": 1000})
    decision = Decision(triage_agent, providers=CALM, budget=budget, deadline_s=20)
    examples = resolve_dataset(triage_agent, "examples")
    run = evaluation(decision, examples, workers=8)
    assert run.report["errors"] == {} and shown(run.report) == AGENTS_OWN
    # Under a minute on any machine, where one count alone is 500 s.
    assert 0 <= run.report["run"]["latency_ms"]["p95"] < 60_000
    with measuring(waits=True):
        in_a_run = decision.decide(examples.records[0]["input"])
    assert 0 <= in_a_run.latency_ms < 60_000
    live = Decision(triage_agent, providers=CALM, budget=budget, deadline_s=2000).decide(
        examples.records[0]["input"]
    )
    assert live.errors == {} and live.latency_ms >= 2 * SLOW_S * 1000  # one clock


# -- a stop during the store's wait ---------------------------------------------------------------


@pytest.mark.usefixtures("no_stop")
def test_a_stop_during_the_store_s_wait_ends_the_run_with_no_call_made(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process is told to stop while a call's budget is being counted. A run makes no new
    call from the signal: the count's own end is where it looks again, since the stop came
    after it last looked. The call went out after the signal, inside the drain. Nothing is kept,
    and the refusal says to send it again."""
    monkeypatch.setenv("MENDARI_DRAIN_S", "5")
    calls = slow_calm_agent(monkeypatch, 0.0)
    counted = AuditStore.consume_call
    one_at_a_time = threading.Lock()

    def stopped_meanwhile(self: AuditStore, *args: Any, **kwargs: Any) -> Any:
        with one_at_a_time:  # no count returns before the signal
            deadline.stop_by(time.monotonic() + 5)
            return counted(self, *args, **kwargs)

    monkeypatch.setattr(AuditStore, "consume_call", stopped_meanwhile)
    client = unhurried(db_target, monkeypatch, providers=CALM, budget_limits={"agent": 1000})
    answer = client.post(EVALS, json=DATASET)
    assert answer.status_code == 503, answer.text
    assert answer.json()["error"] == EvaluationCut.__name__
    assert "told to stop" in answer.json()["detail"] and "retry-after" in answer.headers
    assert calls == [], "a call was made after the signal"
    deadline._STOP = None
    assert client.get("/api/evals").json() == []


# -- the rule, held over the package ---------------------------------------------------------


def _inside_a_block_of_mendari_s_own(tree: ast.AST) -> set[int]:
    """The nodes that are lexically inside a `with deadline.ours():` block."""
    inside: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.With):
            continue
        for item in node.items:
            call = item.context_expr
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "ours"
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "deadline"
            ):
                for child in node.body:
                    inside.update(id(found) for found in ast.walk(child))
    return inside


def test_every_wait_a_busy_store_can_end_is_a_block_of_mendari_s_own() -> None:
    """A wait on the store before a call that runs out is `store_busy`; one that does not is the
    same wait, shorter. So every place the package makes that failure is inside a block of
    Mendari's own (`deadline.ours`): what the store took there, busy or only slow, is never the
    service's time. A new place that asks the store before a call fails here until it is."""
    outside = []
    found = 0
    for path in sorted(PACKAGE.rglob("*.py")):
        file = path.relative_to(PACKAGE).as_posix()
        tree = ast.parse(path.read_text(), filename=str(path))
        inside = _inside_a_block_of_mendari_s_own(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Raise)
                and isinstance(node.exc, ast.Call)
                and getattr(node.exc.func, "id", None) == "store_busy"
            ):
                found += 1
                if id(node) not in inside:
                    outside.append(f"src/mendari/{file}:{node.lineno}")
    assert found >= 4, "the rule no longer sees the places a busy store stops a call"
    assert not outside, (
        "a busy store stops a call here outside a block of Mendari's own, so a store that is "
        f"only slow there is counted as the service's time: {outside}"
    )


def test_the_budget_s_hook_runs_inside_a_block_of_mendari_s_own() -> None:
    """Everything a provider does for the deployment between "the call can be made" and "the
    call is sent" is Mendari's own. The budget's hook is all of it that is not a read of the
    store (`Provider._budget`: the count, the alert a quota it reaches sends, whatever the hook
    does later), so every place the package calls that hook is inside a block of Mendari's own
    (`deadline.ours`): covered by construction, whatever the hook comes to do (re-check 5,
    R5-2: the alert was sent after the count's own block, inside the call's deadline)."""
    outside = []
    found = 0
    for path in sorted(PACKAGE.rglob("*.py")):
        file = path.relative_to(PACKAGE).as_posix()
        tree = ast.parse(path.read_text(), filename=str(path))
        inside = _inside_a_block_of_mendari_s_own(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "_budget"
            ):
                found += 1
                if id(node) not in inside:
                    outside.append(f"src/mendari/{file}:{node.lineno}")
    assert found >= 1, "the rule no longer sees where a provider calls its budget's hook"
    assert not outside, (
        "a provider calls its budget's hook here outside a block of Mendari's own, so what the "
        f"hook does (a count, a quota's alert) is counted as the service's time: {outside}"
    )
