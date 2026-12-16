# SPDX-License-Identifier: Apache-2.0
"""Offline capacity calculations against the real E7 schedule, with synthetic measurements."""

from __future__ import annotations

import io
import json
from collections import Counter
from fractions import Fraction
from typing import Any

import pytest
from scripts import plan_soak

from tests.support.e7_soak_plan import Plan


def control(hours: int = 6, jobs: bool = True) -> dict[str, Any]:
    return {
        "events": 10_000_000 if hours == 24 else 1_000_000,
        "path": "sqlite",
        "hours": hours,
        "jobs": jobs,
        "seed": 4101,
        "requests": 5,
        "elapsed_ns": 9_000_000_000,
    }


def test_campaign_counts_the_last_warmup_and_keeps_one_comparison_separate() -> None:
    summary = plan_soak.calendar()
    assert summary["qualifying"] is False and summary["measured"] is False
    assert summary["short_runs"] == 6
    assert summary["warmup_minutes"] == 105
    assert summary["endurance_minutes"] == 3705
    assert summary["comparison_cells"] == 336
    assert summary["comparison_minutes"] == 3360
    assert summary["minimum_minutes"] == 7065


@pytest.mark.parametrize("hours", [6, 24])
@pytest.mark.parametrize("jobs", [True, False])
def test_every_minute_is_counted_without_iterating_the_large_run(hours: int, jobs: bool) -> None:
    data = control(hours, jobs)
    plan = Plan(Fraction(5, 9), hours=hours, jobs=jobs, seed=4101)
    expected: Counter[str] = Counter()
    for i in range(plan.total_minutes):
        expected.update(o.operation for o in plan.offers(i))
        minute = plan.minute(i)
        expected.update(minute.jobs)
        if minute.fault:
            expected[minute.fault] += 1
    result = plan_soak.preflight(data)
    assert result["counts"] == expected
    assert result["minutes"] == 15 + hours * 60
    assert result["storage"] == "unmeasured" and not result["qualifying"]
    assert "required_bytes" not in result


def test_storage_includes_the_next_cycle_probes_jobs_and_audited_queue_reads() -> None:
    data = control()
    counts = plan_soak.preflight(data)["counts"]
    data["fixed_bytes"] = dict.fromkeys(plan_soak.FIXED, 1)
    data["free_bytes"] = 1
    data["increments"] = {
        name: {"engine": 1, "registry": 0, "input_reads": 0, "bytes": 5} for name in counts
    }
    data["increments"]["queue"] = {"engine": 50, "registry": 0, "input_reads": 50, "bytes": 251}
    data["increments"]["registry"] = {"engine": 0, "registry": 3, "input_reads": 0, "bytes": 9}
    result = plan_soak.preflight(data)
    assert result["qualifying"] is False and result["storage"] == "shortfall"
    assert result["input_reads"] == 50 * counts["queue"]
    assert (
        result["engine_events"] == sum(counts.values()) + 49 * counts["queue"] - counts["registry"]
    )
    assert result["registry_events"] == 3 * counts["registry"]
    growth = sum(counts.values()) * 5 + 246 * counts["queue"] + 4 * counts["registry"]
    assert result["growth_bytes"] == growth
    need = (5 * (growth + len(plan_soak.FIXED)) + 3) // 4
    assert result["required_bytes"] == need
    assert result["shortfall_bytes"] == need - 1
    data["free_bytes"] = need - 1
    assert plan_soak.preflight(data)["shortfall_bytes"] == 1
    data["free_bytes"] += 1
    enough = plan_soak.preflight(data)
    assert enough["storage"] == "fits_estimate" and enough["shortfall_bytes"] == 0
    assert enough["qualifying"] is False
    del data["increments"]["queue_probe"]
    with pytest.raises(ValueError):
        plan_soak.preflight(data)


def test_maximum_schedule_does_not_allocate_one_object_per_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*args: Any) -> None:
        raise AssertionError("enumerated offers")

    monkeypatch.setattr(Plan, "offers", forbidden)
    data = dict(control(24), requests=100_000, elapsed_ns=1_000_000_000)
    counts = plan_soak.preflight(data)["counts"]
    total = (15 * 36 + 24 * (59 * 36 + 120)) * 100_000
    assert counts["decision"] == 60 * total // 100 and counts["queue"] == 15 * total // 100
    assert counts["queue_probe"] == 24 * 60 * 4


@pytest.mark.parametrize(
    "change",
    [
        {"events": 100_000},
        {"hours": 24},
        {"jobs": 1},
        {"seed": False},
        {"path": "unknown"},
        {"requests": True},
        {"elapsed_ns": 0},
        {"free_bytes": 1000},
        {"fixed_bytes": {}},
        {"increments": {}},
        {"qualifying": True},
    ],
)
def test_incomplete_or_incompatible_controls_are_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        plan_soak.preflight({**control(), **change})


@pytest.mark.parametrize(
    "raw",
    [
        b'{"PRIVATE":true}',
        b'{"x":"PRIVATE","x":1}',
        b'["PRIVATE"]',
        b'{"x":NaN}',
        b"\xff",
        b" " * 65537,
        b"[" * 1500,
    ],
)
def test_the_planner_never_echoes_an_invalid_control(
    raw: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    assert plan_soak.main(["--control"], io.BytesIO(raw)) == 2
    out, err = capsys.readouterr()
    assert not out and err == "incomplete or invalid soak control\n"


def test_calendar_never_reads_a_control_implicitly(capsys: pytest.CaptureFixture[str]) -> None:
    assert plan_soak.main([], io.BytesIO(b"PRIVATE")) == 0
    assert json.loads(capsys.readouterr().out) == plan_soak.calendar()
    assert plan_soak.main(["--control"], io.BytesIO(json.dumps(control()).encode())) == 2
    assert json.loads(capsys.readouterr().out)["storage"] == "unmeasured"


def sized() -> dict[str, Any]:
    data = control()
    counts = plan_soak.preflight(data)["counts"]
    data["fixed_bytes"] = dict.fromkeys(plan_soak.FIXED, 8192)
    data["free_bytes"] = 2**38
    data["increments"] = {
        op: {"engine": 2, "registry": 1, "input_reads": 0, "bytes": 4096} for op in counts
    }
    return data


@pytest.mark.parametrize("free, code", [(0, 1), (2**38, 0)])
def test_only_a_complete_estimate_that_fits_returns_zero(
    free: int, code: int, capsys: pytest.CaptureFixture[str]
) -> None:
    data = dict(sized(), free_bytes=free)
    assert plan_soak.main(["--control"], io.BytesIO(json.dumps(data).encode())) == code
    report = json.loads(capsys.readouterr().out)
    assert (report["shortfall_bytes"] > 0) == bool(code)
    assert not report["qualifying"] and not report["measured"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("input_reads", 3),
        ("bytes", 0),
        ("engine", True),
        ("registry", -1),
        ("extra", 5),
        ("bytes", 1.5),
        ("input_reads", None),
    ],
)
def test_invalid_growth_can_never_reduce_the_disk_reserve(field: str, value: Any) -> None:
    data = sized()
    data["increments"]["queue"][field] = value
    with pytest.raises(ValueError):
        plan_soak.preflight(data)


def test_the_next_maintenance_cycle_cannot_be_omitted() -> None:
    data = sized()
    data["fixed_bytes"]["next_maintenance"] = 0
    with pytest.raises(ValueError):
        plan_soak.preflight(data)
    del data["fixed_bytes"]["next_maintenance"]
    with pytest.raises(ValueError):
        plan_soak.preflight(data)
