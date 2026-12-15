# SPDX-License-Identifier: Apache-2.0
"""The opt-in provider controls never change an evaluation's result (ADR-0032; the provider
plan, sections 5 and 6).

A deployment may turn on two controls for its served caller decisions: a second draw at once
(`MENDARI_PROVIDER_DRAW_WIDTH=2`) and a circuit breaker per upstream
(`MENDARI_PROVIDER_BREAKER=on`). An evaluation measures the agent, not the deployment's luck
with its upstream, so neither may touch one. Here each setting is held against the same
evaluation run with no control at all:

- off; width two; the breaker on; both; and the breaker on with the service's circuit already
  opened by three serving decisions that timed out;
- each at one worker and at eight;
- each on three configurations of the triage fixture, whose agent service a script answers
  (some answers invalid, some failing, each fixed by the case and the service, never by the
  order of the calls): one draw a slot, three repeated draws, and a check of two draws against
  three of a second service.

The evaluation is run on the Decision the server built for the agent, the one that carries the
deployment's controls (`Serving.decision_for`): its ledger, case order, outcomes, errors,
usage and cost, its report's result and its `result_sha256`, and its run's calibration, second
signal and operating point are those of the run with no control. Only the run's id, its time and
its measured latency may differ. No evaluation enters a circuit's window or a draw pool.

Last, a stored job with the breaker on, cut short in a slice and advanced again, ends in the
ledger and the result of the same job run uncut.

Scripted replies only: no network, no spend, and no wall-time assertion. Each runs on SQLite and,
where `MENDARI_TEST_DATABASE_URL` is set, on Postgres (`db_target`).
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import Decision, load_agent
from mendari.evals import store_jobs
from mendari.evals.harness import Dataset, Evaluation, declared_dataset, evaluation
from mendari.evals.ledger import Ledger
from mendari.evals.result import result_from_ledger, result_of, result_sha256
from mendari.providers import deadline, draws, http
from mendari.providers.availability import CircuitTable, Window
from mendari.providers.base import RUN
from mendari.providers.draws import Dispatcher
from mendari.server import app as server
from mendari.server.serving import Serving
from tests.support.confidence_agents import AGENT_URL
from tests.test_provider_availability import Body, Time
from tests.test_provider_circuits import tick as tick
from tests.test_provider_controls import SWITCH
from tests.test_provider_controls import observed as observed
from tests.test_provider_controls import served as served
from tests.test_store_jobs import _author, _copy, _dataset, _job, _ledger, _run
from tests.test_store_uploads import Store, store_world

WIDTH = "MENDARI_PROVIDER_DRAW_WIDTH"
# Each control setting by name: the environment it runs under, and whether the service's
# circuit is opened before the evaluations.
SETTINGS: dict[str, tuple[dict[str, str], bool]] = {
    "off": ({}, False),
    "width_two": ({WIDTH: "2"}, False),
    "breaker": ({SWITCH: "on"}, False),
    "width_two_and_breaker": ({WIDTH: "2", SWITCH: "on"}, False),
    "breaker_open": ({SWITCH: "on"}, True),
}
WORKERS = (1, 8)
# The three configurations, each a copy of the triage fixture under its own id, its screen slot
# answered once, three times, or by a check of two draws against three of a second service.
CONFIGURATIONS = {"single": "agent", "repeat": "repeated", "check": "checked"}
CASES = 20  # every case of the copy's `test` dataset (`agent_copy` keeps 20)
# What may differ between two runs of one evaluation: which run it was, when, and how long its
# calls took.
RUN_ONLY = {"id", "created_at", "latency_ms"}


def configuration(name: str, use: str) -> Callable[[dict[str, Any]], None]:
    def edit(manifest: dict[str, Any]) -> None:
        manifest["id"] = f"mendari-test/triage-{name}"
        providers = manifest["providers"]
        for slot in providers.values():
            for variant in slot["variants"].values():
                live(variant)
                for member in variant.get("members", {}).values():
                    live(member)
        checker = {
            "type": "agent",
            "service_id": "triage-screen-check",
            "state_fields": ["message.body"],
            "repeat": 3,
            "timeout_seconds": 1,
        }
        checked = providers["screen"]["variants"]["checked"]["members"]
        checked["agent"]["repeat"] = 2
        checked["second"] = checker
        providers["router"]["use"] = "agent"
        providers["screen"]["use"] = use

    return edit


def live(variant: dict[str, Any]) -> None:
    """An agent variant that asks the service and nothing canned, with a short timeout."""
    if variant.get("type") == "agent":
        variant.pop("mock_file", None)
        variant["timeout_seconds"] = 1


def scripted(request: httpx.Request) -> httpx.Response:
    """The agent service: its answer fixed by the service asked and the case's text alone. One
    case in seven fails (a 500), one in seven is answered with a label the question does not
    have, the rest with a label and a confidence of their own."""
    sent = json.loads(request.content)
    text = f"{sent['service_id']}|{sent['input']['message']['body']}"
    digest = hashlib.sha256(text.encode()).digest()
    if digest[0] % 7 == 0:
        return httpx.Response(500, json={"error": "synthetic failure"})
    answers = {}
    for n, question in enumerate(sent["questions"]):
        choices = question["choices"]
        answers[question["key"]] = {
            "value": choices[digest[1 + n] % len(choices)],
            "confidence": round(0.5 + (digest[4 + n] % 50) / 100, 2),
        }
    if digest[0] % 7 == 1:
        answers[sent["questions"][0]["key"]]["value"] = "not-one-of-its-choices"
    usage = {"input_tokens": 7, "output_tokens": 3, "cost_usd": 0.001}
    return httpx.Response(
        200, json={"service_version": "2.0.0", "answers": answers, "usage": usage}
    )


@contextmanager
def the_service(tick: Time, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """`scripted` for every call an evaluation makes; for a serving decision (no run), a reply
    that never comes within its timeout."""

    def answer(request: httpx.Request) -> httpx.Response:
        if RUN.get() is None:
            return httpx.Response(200, stream=Body(tick, 1))
        return scripted(request)

    monkeypatch.setenv("MENDARI_AGENT_URL", AGENT_URL)
    with httpx.Client(transport=httpx.MockTransport(answer)) as remote:
        monkeypatch.setattr(http, "_shared_client", lambda: remote)
        yield


def compared(run: Evaluation) -> dict[str, Any]:
    """Everything of a run that must not depend on the controls or the workers."""
    ledger = run.ledger
    report = run.report
    assert report["result_sha256"] == result_sha256(result_from_ledger(ledger))
    return {
        "ledger": ledger.dumps(),
        "order": [case["c"] for case in ledger.cases],
        "outcomes": [case["o"] for case in ledger.cases],
        "errors": report["errors"],
        "usage": run.usage,
        "cost": report["cost"],
        "result": result_of(report),
        "result_sha256": report["result_sha256"],
        "calibration": report["run"].get("calibration"),
        "second_signal": report["run"].get("second_signal"),
        "operating_point": report["run"].get("operating_point"),
        "run": {k: v for k, v in report["run"].items() if k not in RUN_ONLY},
    }


CASE = {"message": {"body": "Please refill my metformin."}}


def served_dataset(root: Path) -> Dataset:
    """The copy's `test` dataset, every case of it."""
    dataset = declared_dataset(load_agent(root), "test")
    assert len(dataset.records) == CASES
    return dataset


def errors_of(expected: dict[str, dict[str, Any]]) -> set[str]:
    """The error codes the ledgers of `expected`'s runs hold, without a member's name."""
    found = set()
    for compared_run in expected.values():
        for line in compared_run["ledger"].decode().splitlines()[1:]:
            for entry in json.loads(line)["q"].values():
                if entry[-1]:
                    found.add(str(entry[-1]).rpartition(":")[2])
    return found


@pytest.fixture
def pools(monkeypatch: pytest.MonkeyPatch) -> list[Dispatcher | None]:
    """Each draw pool a slot was given: None for every call no control may touch."""
    given: list[Dispatcher | None] = []
    original = draws.slot

    @contextmanager
    def record(pool: Dispatcher | None, provider: Any) -> Iterator[None]:
        given.append(pool)
        with original(pool, provider):
            yield

    monkeypatch.setattr(draws, "slot", record)
    return given


@pytest.mark.parametrize("setting", sorted(SETTINGS))
def test_an_evaluation_is_the_same_whatever_the_provider_controls_and_the_workers(
    setting: str,
    db_target: str,
    agent_copy: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    tick: Time,
    served: list[Serving],
    observed: list[tuple[CircuitTable, str, Window]],
    pools: list[Dispatcher | None],
) -> None:
    environment, opened = SETTINGS[setting]
    roots = {
        name: agent_copy(manifest=configuration(name, use)) for name, use in CONFIGURATIONS.items()
    }
    with the_service(tick, monkeypatch):
        # The reference: each configuration evaluated by a Decision with no control at all.
        expected = {}
        for name, root in roots.items():
            agent = load_agent(root)
            subject = Decision(agent)
            dataset = served_dataset(root)
            expected[name] = compared(evaluation(subject, dataset, workers=1))
        faults = {"invalid_response", "provider_unavailable"}
        assert faults <= errors_of(expected), "the script's faults are in the references"
        # The run's own figures are there to compare: a second signal where the check runs.
        assert all(run["calibration"] and run["operating_point"] for run in expected.values())
        assert expected["check"]["second_signal"] is not None
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        app = server.create_app(
            db_path=db_target, agents_paths=list(roots.values()), budget_limits={"agent": 10_000}
        )
        with TestClient(app) as api:
            serving = served[-1]
            single = "mendari-test/triage-single"
            built = serving.decision_for(single)
            assert (built._draws is not None) is (WIDTH in environment)
            assert (built._circuits is not None) is (SWITCH in environment)
            # The control: a serving decision is given the controls the setting turns on (its
            # reply never comes in time, so with the breaker it is a failure the window sees).
            windows, given = len(observed), len(pools)
            decided = api.post(f"/api/agents/{single}/decide", json=CASE)
            assert decided.status_code == 200, decided.text
            assert (len(observed) > windows) is (SWITCH in environment)
            assert any(pools[given:]) is (WIDTH in environment)
            if opened:
                for _ in range(2):
                    decided = api.post(f"/api/agents/{single}/decide", json=CASE)
                    assert decided.status_code == 200, decided.text
                # Each service's circuit (the router's and the screen's) is open.
                assert observed[-1][2].events == {"open": 2}
                refused = api.post(f"/api/agents/{single}/decide", json=CASE).json()
                assert set(refused["errors"].values()) == {"provider_unavailable"}
            windows, given = len(observed), len(pools)
            for name, root in roots.items():
                subject = serving.decision_for(f"mendari-test/triage-{name}")
                for workers in WORKERS:
                    run = evaluation(subject, served_dataset(root), workers=workers)
                    assert compared(run) == expected[name], (setting, name, workers)
            # No evaluation entered a circuit's window or drew from a pool.
            assert len(observed) == windows
            assert all(pool is None for pool in pools[given:])
            if opened:  # the circuit was open throughout: it still refuses a serving decision
                refused = api.post(f"/api/agents/{single}/decide", json=CASE).json()
                assert set(refused["errors"].values()) == {"provider_unavailable"}
                assert observed[-1][2].events == {"refused": 2}


JOB_CASES = 6
LIVE = {"router": "agent", "screen": "agent"}


@pytest.fixture
def world(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    """The agent store's server with the breaker on, its agent service the script."""
    monkeypatch.setenv(SWITCH, "on")
    monkeypatch.setenv("MENDARI_AGENT_URL", AGENT_URL)
    with httpx.Client(transport=httpx.MockTransport(scripted)) as remote:
        monkeypatch.setattr(http, "_shared_client", lambda: remote)
        yield from store_world(db_target, tmp_path, monkeypatch)


def saved_report(world: Store, report_id: str) -> dict[str, Any]:
    with world.db._db.session(exclusive=False) as db:
        row = db.one("SELECT report FROM eval_reports WHERE id = ?", (report_id,))
    assert row is not None
    report: dict[str, Any] = json.loads(row["report"])
    return report


def test_a_stored_job_cut_in_a_slice_and_resumed_with_the_breaker_on_is_the_uncut_one(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)  # one case a slice
    digest = _copy(world)
    dataset = _dataset(world, digest, n=JOB_CASES).json()["id"]

    def made() -> str:
        job = _job(world, version=digest, dataset={"id": dataset}, variants=LIVE)
        return str(job["id"])

    uncut = _run(world, made())
    cut = made()
    advance = f"/api/store/jobs/{cut}/advance"
    assert world.client.post(advance, headers=_author(world)).json()["done"] == 1
    monkeypatch.setattr(deadline, "_STOP", time.monotonic() + 30)  # told to stop: the slice is cut
    stopped = world.client.post(advance, headers=_author(world))
    assert stopped.status_code == 503, stopped.text
    monkeypatch.setattr(deadline, "_STOP", None)
    resumed = _run(world, cut)
    assert uncut["state"] == resumed["state"] == "done"
    ledgers = [Ledger.loads(_ledger(world, job["report_id"])) for job in (uncut, resumed)]
    assert ledgers[0].dumps() == ledgers[1].dumps()
    assert len(ledgers[0].cases) == JOB_CASES
    assert errors_of({"job": {"ledger": ledgers[0].dumps()}}), "the script's faults are in it"
    reports = [saved_report(world, job["report_id"]) for job in (uncut, resumed)]
    assert reports[0]["result_sha256"] == reports[1]["result_sha256"]
    assert result_of(reports[0]) == result_of(reports[1])
