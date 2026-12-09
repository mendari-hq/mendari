# SPDX-License-Identifier: Apache-2.0
"""The load job's own judgement (`tests/support/load_job.py`, CI's job `load`): each statement it
holds fails a run that breaks it, by the figure it names, and none fails one that keeps it. Fast:
no server and no database, only what the job reads from them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.support import load_job
from tests.support.load_job import (
    NOT_YET_HELD,
    SHAPES,
    Answer,
    capacity,
    due_times,
    isolation,
    judge_connections,
    judge_orgs,
    judge_overload,
    lock_share_by_second,
    misanswered,
    org_share,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _bounds_as_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """The job's bounds as written, even under coverage's tracer (which lifts them in a run it
    measures, `tests/support/timing.py`): these tests time nothing, they judge figures."""
    monkeypatch.setattr(load_job, "time_bound", lambda seconds: seconds)


def answer(status: int, took: float, retry_after: str | None = None) -> Answer:
    return Answer("default", 0.0, 0.0, took, status, retry_after)


def test_an_answer_is_a_success_or_a_quick_503_with_retry_after() -> None:
    fine = [answer(200, 3.0), answer(503, 0.099, "2"), answer(503, 0.1, "1")]
    assert misanswered(fine) == []
    slow, bare, failed, cut = (
        answer(503, 0.101, "2"),
        answer(503, 0.01),
        answer(500, 0.01),
        Answer("default", 0.0, 0.0, 0.01, 0, error="ReadTimeout"),
    )
    assert misanswered([*fine, slow, bare, failed, cut]) == [slow, bare, failed, cut]


def overload_found(**changed: Any) -> dict[str, Any]:
    probe = {"count": 10, "p99_s": 0.2, "failed": 0, "why": []}
    found: dict[str, Any] = {
        "misanswered": {"count": 0, "examples": []},
        "probes": {"live": dict(probe), "queue": dict(probe), "hold": dict(probe)},
        "unrecorded": 0,
        "verified": True,
        "successes": 100,
        "connections": {
            "budget": {"per_process": 11, "total": 11},
            "most_by_process": [8],
            "pooler": None,
        },
    }
    found.update(changed)
    return found


def test_an_overload_run_that_keeps_every_statement_passes() -> None:
    assert judge_overload(overload_found()) == []


@pytest.mark.parametrize(
    ("changed", "said"),
    [
        ({"misanswered": {"count": 2, "examples": ["503 in 140 ms"]}}, "2 answer(s) neither"),
        ({"unrecorded": 1}, "1 decision(s) answered and not recorded"),
        ({"verified": False}, "the chain does not verify"),
        ({"successes": 0}, "no decision succeeded"),
    ],
)
def test_an_overload_run_that_breaks_a_statement_fails_naming_it(
    changed: dict[str, Any], said: str
) -> None:
    failures = judge_overload(overload_found(**changed))
    assert len(failures) == 1 and said in failures[0]


@pytest.mark.parametrize("name", ["live", "queue", "hold"])
def test_a_probe_slower_than_half_a_second_or_failing_fails_the_run(name: str) -> None:
    found = overload_found()
    found["probes"][name]["p99_s"] = 0.501
    assert judge_overload(found) == [f"the probe {name}: p99 501 ms, over 500 ms"]
    found["probes"][name].update(p99_s=0.499, failed=1, why=["503"])
    assert judge_overload(found) == [f"the probe {name} failed 1 time(s): ['503']"]
    found["probes"][name].update(failed=0, count=0)
    assert judge_overload(found) == [f"the probe {name} never answered"]


def test_more_connections_than_the_budget_fail_the_run() -> None:
    connections = {"budget": {"per_process": 11, "total": 22}, "most_by_process": [11, 12]}
    assert judge_connections({**connections, "pooler": None}) == [
        "server 1 held 12 connections at once, over its budget of 11"
    ]
    pooled = {**connections, "most_by_process": [11, 11], "pooler": {"most_clients": 23}}
    assert judge_connections(pooled) == [
        "PgBouncer saw 23 client connections of the run's database, over the budget of 22"
    ]
    assert judge_connections({**pooled, "pooler": {"most_clients": 22}}) == []


def orgs_found(**changed: Any) -> dict[str, Any]:
    found: dict[str, Any] = {
        "b_p99_s": {"alone": 0.040, "beside": 0.047, "stopped": 0.050},
        "b_statuses": {"alone": {"200": 100}, "beside": {"200": 100}, "stopped": {"200": 100}},
        "longest_hold_stopped_s": 0.03,
        "a_recorded_stopped": 500,
        "misanswered": {"count": 0, "examples": []},
        "unrecorded": 0,
        "verified": True,
        "connections": {
            "budget": {"per_process": 11, "total": 11},
            "most_by_process": [9],
            "pooler": None,
        },
    }
    found.update(changed)
    return found


def test_organizations_that_keep_every_statement_pass() -> None:
    assert judge_orgs(orgs_found()) == []
    assert isolation(orgs_found()) == []


@pytest.mark.parametrize(
    ("changed", "said"),
    [
        (
            {"b_p99_s": {"alone": 0.040, "beside": 0.050, "stopped": 0.0601}},
            "B's p99 with A's ledger row's writer stopped 60.1 ms, over B's with A beside it "
            "50.0 ms by more than 20%",
        ),
        ({"longest_hold_stopped_s": 1.2}, "the chain's lock was held 1.20 s while A's"),
        ({"a_recorded_stopped": 0}, "no decision of A's was recorded while"),
        (
            {"b_statuses": {"alone": {"200": 99, "503": 1}, "beside": {}, "stopped": {}}},
            "B alone was refused 1 time(s)",
        ),
        ({"unrecorded": 3}, "3 decision(s) answered and not recorded"),
        ({"verified": False}, "the chain does not verify"),
    ],
)
def test_organizations_that_break_a_statement_fail_naming_it(
    changed: dict[str, Any], said: str
) -> None:
    failures = judge_orgs(orgs_found(**changed))
    assert len(failures) == 1 and failures[0].startswith(said)


def test_b_slowed_or_refused_beside_a_is_isolation_reported_while_not_yet_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slowed = orgs_found(
        b_p99_s={"alone": 0.040, "beside": 0.0481, "stopped": 0.050},
        b_statuses={"alone": {"200": 9}, "beside": {"200": 9, "503": 2}, "stopped": {"200": 9}},
    )
    said = [
        "B's p99 with A beside it 48.1 ms, over B's alone 40.0 ms by more than 20%",
        "B was refused 2 time(s) with A beside",
    ]
    assert isolation(slowed) == said
    assert NOT_YET_HELD.get("isolation")
    assert judge_orgs(slowed) == []  # reported, not held, while it is on the list
    monkeypatch.setattr(load_job, "NOT_YET_HELD", {})
    assert judge_orgs(slowed) == said  # held the day it leaves the list


def test_the_locks_share_of_each_second_is_what_the_holds_covered() -> None:
    holds = [(10.0, 10.25), (10.5, 11.5), (12.9, 13.0), (9.0, 10.1)]
    assert lock_share_by_second(holds, 10.0, 3) == [0.85, 0.5, 0.1]
    assert lock_share_by_second([(10.0, 14.0)], 10.0, 2) == [1.0, 1.0]
    assert lock_share_by_second([], 10.0, 0.5) == [0.0]


def test_the_capacity_is_the_benchs_row_for_the_shape() -> None:
    for name in ("bench_chain.json", "bench_chain_ci.json"):
        baseline = json.loads((ROOT / "tests" / "baselines" / name).read_text())
        for shape in SHAPES.values():
            assert capacity(baseline, shape, "direct") > 0
    local = json.loads((ROOT / "tests" / "baselines" / "bench_chain.json").read_text())
    assert capacity(local, SHAPES["install"], "direct") == pytest.approx(195.57)
    assert capacity(local, SHAPES["two"], "direct") == pytest.approx(218.54)
    with pytest.raises(SystemExit, match="no direct row"):
        capacity({"rows": []}, SHAPES["install"], "direct")


def test_an_organizations_share_is_its_slots_over_the_shared_ones() -> None:
    assert org_share(195.57, 32, 16, 4) == pytest.approx(195.57 * 16 / 28)
    assert org_share(100.0, 32, None, 4) == 100.0
    assert org_share(100.0, 32, 40, 4) == 100.0


def test_an_open_loop_schedule_is_due_at_each_segments_rate() -> None:
    due = list(due_times([(0.0, 4.0), (1.0, 0.0), (2.0, 2.0)], 3.0))
    assert due == [0.0, 0.25, 0.5, 0.75, 2.0, 2.5]
