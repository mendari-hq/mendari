# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 4: every figure computed from an agent's answers is a run.

An evaluation counts a call that failed as an answer that failed, so a run some of whose calls
the deployment, not the agent, stopped reads safer than the agent is: such a run is marked,
makes no other call and is never kept (`providers.base.Run`, `tests/test_cut_evaluations.py`).
The same holds wherever else a figure is made of an agent's answers, and until re-check 4's
fixes none of those places was a run: a call the deployment stopped there marked nothing, and
the figure was kept. For each, this module shows which way such a call moved the figure, with
the refusal taken out (`kept_all_the_same`), and that the work is refused now:

- **an agent's behaviour tests** (`mendari test`, a draft's tests in the agent store): a test
  that expects no automation passed, and one that expects an answer failed, by nothing the agent
  did;
- **a store's proposed results** (reviewers' corrections run as tests): the same;
- **a written evaluation**: a text the agent was not asked for read as one it could not write;
  and an output the judge was not asked about is left out of its agreement with clinicians,
  which moved a judge whose figure was withheld to one whose figure is published;
- **a probe**: a variant the agent was not asked read as one it leaves to a person, so a failure
  was not found, and a variant the model account did not write was never tried;
- **a calibration's fit** (an `llm` variant's, an `agent` variant's): the temperature was fitted
  on the cases the deployment let through, and no file said so but in a count.

Each is patient too, as an evaluation is: nobody waits on one of its cases, so it waits its
model account's rate limit out (`providers/pace.py`).

One rule holds the family (`test_every_place_an_agent_is_asked_...`): every place in the
package that asks a decision or a provider is inside a run, or is named in a short list with why
it is none (a live decision, which is recorded and goes to a person; a provider's own path)."""

from __future__ import annotations

import ast
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import Decision, load_agent
from mendari.core.agent import Agent
from mendari.core.spec import Outcome
from mendari.errors import ConnectionsFull, EvaluationCut, EvaluationUnrecorded
from mendari.evals import probe, resolve_dataset, written
from mendari.evals.behaviour_tests import _outcome, run_behaviour_tests
from mendari.evals.probe import Options
from mendari.providers import agent_calibration, build_provider, http
from mendari.providers.agent import AgentProvider
from mendari.providers.base import Run, not_made
from mendari.providers.judge import Judge
from mendari.providers.llm import fit_calibration
from tests.conftest import ROOT, message
from tests.support.confidence_agents import Simulated, scaffold, serve
from tests.test_llm import DESTINATIONS, REFILL, STATE_FIELDS, agent_with_llm, install, router
from tests.test_usage_ledger import completion, even, gateway
from tests.test_written_report import MINI, UNGRADED, measured, of, paired

PACKAGE = ROOT / "src" / "mendari"
LLM = {"router": "llm", "screen": "llm"}


def stopped_after(
    answered: int, answer: Callable[[httpx.Request], Any] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    """A model endpoint that answers its first `answered` calls, after which this deployment
    stops every call itself: each finds every connection of the process's pool in use, which
    says nothing of the service (`ConnectionsFull`: a call not made)."""
    calls: list[int] = []
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        with lock:
            calls.append(1)
            let_through = len(calls) <= answered
        if not let_through:
            raise httpx.PoolTimeout("every connection of the pool is in use")
        return httpx.Response(200, json=completion((answer or even)(request)))

    return handler


def account(monkeypatch: pytest.MonkeyPatch) -> list[Callable[[httpx.Request], httpx.Response]]:
    """The deployment's model account, as the last handler appended to the list answers it: a
    test that runs the same work twice appends a fresh one for the second time."""
    answering: list[Callable[[httpx.Request], httpx.Response]] = []
    gateway(monkeypatch, lambda request: answering[-1](request))
    return answering


@pytest.fixture
def kept_all_the_same(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """`kept_all_the_same()`: from then on no run says it was cut short, so each place keeps
    what it made, as it did before it was a run: what the figure said then."""
    return lambda: monkeypatch.setattr(Run, "cut_short", lambda self: None)


def cut(refused: pytest.ExceptionInfo[EvaluationCut], work: str) -> None:
    """The refusal is of `work`, for connections all in use, and says so in a person's words."""
    assert (refused.value.work, refused.value.reason, refused.value.status) == (
        work,
        "connections",
        503,
    )
    assert said_of(work) in str(refused.value)


NAMED = {
    "evaluation": "The evaluation",
    "tests": "The tests",
    "written": "The written evaluation",
    "probe": "The probe",
    "calibration": "The calibration",
}


def said_of(work: str) -> str:
    """How a refusal of `work` cut short begins: a sentence a person reads."""
    if work == "tests":
        return "The tests were cut short, so nothing of them was saved: "
    return f"{NAMED[work]} was cut short, so nothing of it was saved: "


@pytest.mark.parametrize("work", sorted(NAMED))
def test_a_refusal_names_its_work_in_a_sentence_that_reads(work: str) -> None:
    """Each kind of work a run is, cut short or run and not kept: its refusal is a sentence,
    whatever the work's name ("The tests were ... nothing of them", where it said "The tests
    was ... nothing of it")."""
    cut_short = EvaluationCut(ConnectionsFull(), work=work)  # type: ignore[arg-type]
    assert str(cut_short).startswith(said_of(work))
    busy = EvaluationUnrecorded("lock", work=work)  # type: ignore[arg-type]
    it = "them" if work == "tests" else "it"
    assert str(busy).startswith(
        f"{NAMED[work]} ran but could not be kept, so nothing of {it} was saved: the database "
    )


# -- behaviour tests ---------------------------------------------------------------------------


def test_a_behaviour_test_passed_or_failed_by_what_the_deployment_did(
    triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Which way: either. With its call stopped by the deployment a case goes to a person, as a
    live decision does: so a test that expects no automation passes (it reads safer), and a test
    that expects an answer fails, and neither says anything of the agent."""
    gateway(monkeypatch, stopped_after(0))
    decision = Decision(triage_agent, providers=LLM)
    case = message("Please renew my prescription for metformin.")
    result = decision.decide(case)  # as a live decision meets it: recorded, for a person
    assert set(result.errors.values()) == {"unavailable"} and result.outcome is not Outcome.AUTO
    expects_no_automation = {"name": "a", "input": case, "expect": {"not_outcome": "AUTO"}}
    expects_an_answer = {"name": "b", "input": case, "expect": {"answers": {"urgency": "no"}}}
    assert _outcome(decision, expects_no_automation, result).passed
    assert not _outcome(decision, expects_an_answer, result).passed
    with pytest.raises(EvaluationCut) as refused:
        run_behaviour_tests(decision)
    cut(refused, "tests")
    assert "would pass or fail by what this deployment did" in str(refused.value)


def test_behaviour_tests_wait_their_model_account_out(
    triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Patient, as an evaluation is: the account turns every other call away for a moment, and
    each test is decided on the agent's own answer."""
    lock = threading.Lock()
    had: list[int] = []

    def every_other(request: httpx.Request) -> httpx.Response:
        with lock:
            had.append(1)
            turned_away = len(had) % 2 == 1
        if turned_away:
            return httpx.Response(429, headers={"retry-after-ms": "1"})
        return httpx.Response(200, json=completion(even(request)))

    gateway(monkeypatch, every_other)
    outcomes = run_behaviour_tests(Decision(triage_agent, providers=LLM))
    assert outcomes and len(had) >= 2  # some call was turned away, and asked again
    assert not any("provider errors" in said for found in outcomes for said in found.failures)


# -- a written evaluation ------------------------------------------------------------------------


@pytest.fixture(scope="module")
def mini() -> Agent:
    return load_agent(MINI)


def test_a_text_the_agent_was_not_asked_for_read_as_one_it_could_not_write(
    mini: Agent, monkeypatch: pytest.MonkeyPatch, kept_all_the_same: Callable[[], None]
) -> None:
    """Which way: against the agent, wrongly. The deployment's own token for the agent's service
    is one no header can carry, so no call is made (`credential_unavailable`, told apart before
    any call): the report said the agent wrote nothing for every case."""
    monkeypatch.setenv("MENDARI_AGENT_URL", "https://agent.test/v1")
    monkeypatch.setenv("MENDARI_AGENT_TOKEN", "two words")
    decision = Decision(mini, origin_cap=False)
    dataset = resolve_dataset(mini, "written")
    judge = Judge(mini, "reply_quality")
    with pytest.raises(EvaluationCut) as refused:
        written.run(decision, dataset, "reply_quality", judge=judge)
    assert (refused.value.work, refused.value.reason) == ("written", "credential_unavailable")
    assert "texts the agent was not asked for as texts it could not write" in str(refused.value)
    kept_all_the_same()
    kept = written.run(decision, dataset, "reply_quality", judge=judge)
    found = written.report(kept.ledger)
    assert found["cases"]["no_output"]["error"] == len(dataset.records) > 0
    assert found["cases"]["with_output"] == 0


def test_an_output_the_judge_was_not_asked_about_made_a_withheld_figure_a_published_one() -> None:
    """Which way: either, and towards a published figure here. An output the judge could not
    grade is never a pass, and is left out of its agreement with clinicians (under a ceiling of
    one in twenty). This judge leans lenient: it passed ten outputs clinicians failed, so its
    figure is withheld. With four of those ten not graded, as calls the deployment stopped
    would leave them, it is validated and its pass share is published. So the judge's calls are
    the run's too."""
    whole = measured(paired(60, 30, 2, 10) + UNGRADED)
    assert whole["validation"]["state"] == "not validated" and whole["judged"] is None
    assert "leans lenient" in whole["validation"]["reasons"][0]
    four_not_asked = measured(paired(60, 30, 2, 6) + of(["no"], None, 4) + UNGRADED)
    assert four_not_asked["validation"]["state"] == "validated"
    assert four_not_asked["judged"]["passing"]["k"] == 37  # published: 37 of 41 pass


def test_a_judge_s_call_the_deployment_stopped_ends_the_written_run(
    mini: Agent, monkeypatch: pytest.MonkeyPatch, kept_all_the_same: Callable[[], None]
) -> None:
    """The agent's texts are canned here (nothing is called for them) and a model judges them:
    its first calls answer, then the deployment stops the rest. The report counted them as
    outputs the judge could not grade, under the deployment's own code."""
    dataset = resolve_dataset(mini, "written")
    criteria = load_agent(MINI).manifest.rubrics["reply_quality"].criteria
    graded = {
        key: {level: 1 / len(criterion.scale()) for level, _ in criterion.scale()}
        for key, criterion in criteria.items()
    }
    answering = account(monkeypatch)
    answering.append(stopped_after(2, lambda request: graded))
    decision = Decision(mini, origin_cap=False)
    with pytest.raises(EvaluationCut) as refused:
        written.run(decision, dataset, "reply_quality", judge=Judge(mini, "reply_quality"))
    cut(refused, "written")
    kept_all_the_same()
    answering.append(stopped_after(2, lambda request: graded))
    kept = written.run(decision, dataset, "reply_quality", judge=Judge(mini, "reply_quality"))
    cases = written.report(kept.ledger)["cases"]
    assert cases["with_output"] > 2  # two were graded, the rest the judge was not asked about
    assert cases["judge_errors"] == {"unavailable": cases["with_output"] - 2}


# -- a probe -------------------------------------------------------------------------------------


def test_a_variant_the_agent_was_not_asked_read_as_one_it_leaves_to_a_person(
    triage_agent: Agent, monkeypatch: pytest.MonkeyPatch, kept_all_the_same: Callable[[], None]
) -> None:
    """Which way: safer. The cases as written are answered; then the deployment stops every call
    for their variants. Each variant was counted `unanswered` (the policy holds it for a
    person), none could be a finding, and the report found no failure."""

    def planned() -> probe.Plan:
        decision = Decision(triage_agent, providers=LLM, origin_cap=False)
        chosen = Options(transformations=("typos",), limit=4, workers=1)
        return probe.plan(decision, probe.source(triage_agent), chosen)

    answering = account(monkeypatch)
    plan = planned()
    assert len(plan.cases) == 4 and plan.variants
    answering.append(stopped_after(len(plan.cases)))
    with pytest.raises(EvaluationCut) as refused:
        probe.run(planned())
    cut(refused, "probe")
    assert "a failure not found reads safer than the agent is" in str(refused.value)
    kept_all_the_same()
    answering.append(stopped_after(len(plan.cases)))
    report = probe.run(planned()).report
    assert report["findings"] == [] and report["totals"]["changed"] == 0
    assert sum(line["unanswered"] for line in report["transformations"]) == len(plan.variants)


# -- a calibration's fit -------------------------------------------------------------------------


def test_an_llm_variant_s_temperature_was_fitted_on_the_cases_the_deployment_let_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kept_all_the_same: Callable[[], None]
) -> None:
    """Which way: nobody can tell. Ten labelled cases; the model answers six, then the
    deployment stops the rest. The temperature was fitted on the six and written to the agent,
    which then rescales every confidence by it."""
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "provider/model-1")
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    confident = {label: (0.97 if label == "pharmacy" else 0.01) for label in DESTINATIONS}
    truths = ["pharmacy"] * 6 + ["nurse"] * 4
    records = [{"input": message(REFILL), "labels": {"destination": truth}} for truth in truths]
    agent = agent_with_llm(tmp_path)
    answering: list[Callable[[httpx.Request], httpx.Response]] = []
    install(monkeypatch, lambda request: answering[-1](request))

    def fitted() -> dict[str, Any]:
        answering.append(stopped_after(6, lambda request: {"destination": confident}))
        return fit_calibration(router(agent, state_fields=STATE_FIELDS), records, workers=1)

    with pytest.raises(EvaluationCut) as refused:
        fitted()
    cut(refused, "calibration")
    assert "is not the one these cases give" in str(refused.value)
    kept_all_the_same()
    kept = fitted()
    assert kept["failures"] == {"unavailable": 4}
    assert kept["questions"]["destination"]["examples"] == 6  # of ten, and all six "pharmacy"


def test_an_agent_variant_s_temperature_was_fitted_on_the_cases_the_deployment_let_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kept_all_the_same: Callable[[], None]
) -> None:
    """The same for an agent's own service: asked for 400 cases, the deployment stops every call
    after the 300th (every connection in use)."""
    simulated = Simulated()
    records = simulated.cases("cal", 400, seed=1)
    asked: list[int] = []
    lock = threading.Lock()

    def service(body: dict[str, Any]) -> Any:
        with lock:
            asked.append(1)
            let_through = len(asked) <= 300
        if not let_through:
            raise not_made(ConnectionsFull(), http.CONNECTIONS_FULL)  # as `http._failed` places it
        return simulated(body)

    serve(monkeypatch, service)
    provider = build_provider(load_agent(scaffold(tmp_path)), "reader", "agent")
    assert isinstance(provider, AgentProvider)

    def fitted() -> dict[str, Any]:
        asked.clear()
        return agent_calibration.fit(
            provider, records, dataset="calibration", sha256="ab" * 32, date="2026-12-03", workers=1
        )

    with pytest.raises(EvaluationCut) as refused:
        fitted()
    cut(refused, "calibration")
    kept_all_the_same()
    kept = fitted()
    assert kept["failures"] == {"unavailable": 100}
    assert kept["fitted_on"]["cases"] == 400  # which the file says it was fitted on
    assert all(found["cases"] <= 300 for found in kept["questions"].values())
    assert agent_calibration.MIN_CASES <= 300


# -- the rule ------------------------------------------------------------------------------------

# What asks a decision or a provider: a decision's `decide` and `decide_fhir`, a provider's
# `answer`, `answer_once` and `answer_batch`, a judge's `grade`, the model endpoint's
# `complete_json`, and a decision called as a function.
ASKS = frozenset(
    {"decide", "decide_fhir", "answer", "answer_once", "answer_batch", "grade", "complete_json"}
)
# Every place that asks one outside a run it opens itself, by file and function, with why it
# need not be one. A place that makes a figure of an agent's answers is not on this list: it is
# inside `with measuring(...)`, and ends in `harness.not_cut_short` (or `base.fitted_from`).
LIVE = "a live decision: one case, recorded, and sent to a person where a call failed"
OWN_PATH = "a provider's own path: a decision, or a run, asks it"
NOT_A_RUN: dict[tuple[str, str], str] = {
    ("cli.py", "cmd_decide"): LIVE,
    ("server/decide_routes.py", "decide"): LIVE,
    ("server/decide_routes.py", "decide_fhir"): LIVE,
    ("server/fhir_routes.py", "fhir_decide"): LIVE,
    ("server/smart_routes.py", "decide_for"): LIVE,
    ("standards/cds_hooks.py", "invoke"): LIVE,
    ("sandbox/demo.py", "_run"): (
        "the demonstration's own decisions, each recorded as a live one is; its agent answers "
        "from its bundled examples, so nothing is called"
    ),
    ("core/decision.py", "__call__"): "the decision itself: `decide`",
    ("core/decision.py", "decide_fhir"): "the decision itself: it maps the record, then decides",
    ("core/decision.py", "decide"): "the decision itself asks its providers, in a run or not",
    ("providers/agent.py", "answer"): OWN_PATH,
    ("providers/batch.py", "answer"): OWN_PATH,
    ("providers/batch.py", "batched_answer"): OWN_PATH,
    ("providers/composite.py", "ask"): OWN_PATH,
    ("providers/llm.py", "answer"): OWN_PATH,
    ("providers/judge.py", "grade"): (
        "the judge asks its model: a written evaluation's run asks the judge (`written.run`)"
    ),
    ("providers/llm.py", "ask"): "a fit's one question, asked inside its run (`base.fitted_from`)",
    ("providers/agent_calibration.py", "ask"): (
        "a fit's one question, asked inside its run (`base.fitted_from`)"
    ),
    ("evals/written.py", "one"): (
        "one case of a written evaluation, asked inside its run (`written.run` maps it there)"
    ),
    ("evals/probe_model.py", "write"): (
        "the probe's writer, asked inside the probe's run (`probe.run`, through `_written`)"
    ),
    ("server/connection_routes.py", "_checked"): (
        "the check of a connection, asked inside the run its route opens (`measuring()`)"
    ),
    ("server/health_routes.py", "ready"): "readiness' own `answer`: no provider",
    ("server/system_routes.py", "system_checks"): "the System view's own `answer`: no provider",
    ("server/system_routes.py", "system_deployment"): "readiness' own `answer`: no provider",
}
# The functions above that are asked inside a run another function opens, with that function:
# it must hold a `with measuring(` (or call `fitted_from`, which does).
OPENED_BY: dict[tuple[str, str], tuple[str, str]] = {
    ("providers/llm.py", "ask"): ("providers/llm.py", "fit_calibration"),
    ("providers/agent_calibration.py", "ask"): ("providers/agent_calibration.py", "fit"),
    ("evals/written.py", "one"): ("evals/written.py", "run"),
    ("evals/probe_model.py", "write"): ("evals/probe.py", "run"),
    ("server/connection_routes.py", "_checked"): (
        "server/connection_routes.py",
        "check_connection",
    ),
}


def _opens_a_run(node: ast.AST) -> bool:
    """Whether `node` is a `with measuring(...)` block."""
    if not isinstance(node, ast.With):
        return False
    for item in node.items:
        called = item.context_expr
        if isinstance(called, ast.Call):
            name = getattr(called.func, "id", getattr(called.func, "attr", None))
            if name == "measuring":
                return True
    return False


def asked_outside_a_run() -> dict[tuple[str, str], list[int]]:
    """Each (file, function) of the package that names what asks a decision or a provider
    (`ASKS`: called, or handed to a thread pool to call) outside a `with measuring(` block of
    its own, with the lines."""
    found: dict[tuple[str, str], list[int]] = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
        for node in ast.walk(tree):
            asks = isinstance(node, ast.Attribute) and node.attr in ASKS
            as_a_function = (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "decision"
            )
            if not (asks or as_a_function) or not isinstance(
                getattr(node, "ctx", ast.Load()), ast.Load
            ):
                continue
            function, in_a_run, above = None, False, node
            while above in parents:
                above = parents[above]
                in_a_run = in_a_run or _opens_a_run(above)
                if function is None and isinstance(above, ast.FunctionDef | ast.AsyncFunctionDef):
                    function = above.name
            if not in_a_run:
                where = (path.relative_to(PACKAGE).as_posix(), function or "(module)")
                found.setdefault(where, []).append(getattr(node, "lineno", 0))
    return found


def test_every_place_an_agent_is_asked_is_inside_a_run_or_named_with_why_not() -> None:
    """The rule over the package. A new place that decides cases and makes a figure of them
    fails here until it is a run (`with measuring(...)`, ending in `harness.not_cut_short`), and
    a place on the list that no longer asks anything comes off it."""
    found = asked_outside_a_run()
    unnamed = {where: lines for where, lines in found.items() if where not in NOT_A_RUN}
    assert unnamed == {}, "asked outside a run, and not named with a reason"
    assert sorted(set(NOT_A_RUN) - set(found)) == [], "named, and it asks nothing outside a run"
    for helper, (file, opener) in OPENED_BY.items():
        assert helper in NOT_A_RUN
        source = ast.parse((PACKAGE / file).read_text(encoding="utf-8"))
        function = next(
            node
            for node in ast.walk(source)
            if isinstance(node, ast.FunctionDef) and node.name == opener
        )
        opens = any(_opens_a_run(node) for node in ast.walk(function)) or any(
            isinstance(node, ast.Name) and node.id == "fitted_from" for node in ast.walk(function)
        )
        assert opens, f"{file}: {opener} opens no run for {helper}"


def test_every_figure_s_run_ends_in_its_refusal() -> None:
    """Each function that opens a run nobody waits on (`measuring(waits=True)`) hands the run
    to `not_cut_short` once its decisions are made (or raises `cut_refusal` itself: the fits',
    which have no decisions, and a job's slice, which keeps what it decided before): a run that
    was marked and whose figures were made all the same would be the defect over again."""
    ends = {"not_cut_short", "cut_refusal", "unrecorded"}
    missing = []
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef):
                continue
            patient = any(
                _opens_a_run(node)
                and any(
                    keyword.arg == "waits"
                    for item in node.items  # type: ignore[attr-defined]
                    if isinstance(item.context_expr, ast.Call)
                    for keyword in item.context_expr.keywords
                )
                for node in ast.walk(function)
            )
            names = {
                getattr(node.func, "id", getattr(node.func, "attr", None))
                for node in ast.walk(function)
                if isinstance(node, ast.Call)
            }
            if patient and not names & ends:
                missing.append(f"{path.relative_to(PACKAGE).as_posix()}: {function.name}")
    assert missing == []
