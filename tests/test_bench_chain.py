# SPDX-License-Identifier: Apache-2.0
"""The benchmark of the chain's lock (`scripts/bench_chain.py`): how a measurement is held to a
baseline, how runs are put together, and the baseline the repository keeps. The measuring
itself needs Postgres and real servers: CI's `round-trips` job runs it."""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests" / "baselines" / "bench_chain.json"


def _script() -> Any:
    spec = importlib.util.spec_from_file_location(
        "bench_chain", ROOT / "scripts" / "bench_chain.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look their own module up by name
    spec.loader.exec_module(module)
    return module


bench = _script()


def caller(per_s: float) -> dict[str, Any]:
    """What callers saw, as a measurement holds it."""
    spread = {"p50": 10.0, "p95": 20.0}
    return {
        "decisions_per_s": per_s,
        "p50_ms": 100.0,
        "p95_ms": 150.0,
        "lock_held_ms": spread,
        "lock_wait_ms": spread,
        "pool_wait_ms": spread,
    }


def row(target: str, delay_ms: float, processes: int, per_s: dict[str, float]) -> dict[str, Any]:
    made: dict[str, Any] = {
        "target": target,
        "delay_ms": delay_ms,
        "processes": processes,
        "round_trip_ms": delay_ms + 0.3,
        "callers": {callers: caller(value) for callers, value in per_s.items()},
    }
    if processes == 1:
        made["round_trips"] = {"decision": 30, "sessions": 5, "under_lock": 10}
    return made


def measurement(tolerance: float = 0.15) -> dict[str, Any]:
    return {
        "format": bench.FORMAT,
        "tolerance": tolerance,
        "rows": [
            row("direct", 0.0, 1, {"1": 90.0, "8": 180.0}),
            row("direct", 1.0, 1, {"1": 20.0, "8": 60.0}),
            row("direct", 1.0, 2, {"8": 62.0}),
            row("direct", 5.0, 1, {"1": 6.0, "8": 16.0}),
        ],
    }


def test_a_measurement_like_its_baseline_holds() -> None:
    baseline = measurement()
    assert bench.check(baseline, copy.deepcopy(baseline)) == []
    assert bench.lower(baseline, copy.deepcopy(baseline)) == []


def test_a_round_trip_count_that_rose_fails_whatever_the_delay() -> None:
    baseline, now = measurement(), measurement()
    now["rows"][0]["round_trips"]["decision"] = 31  # at 0 ms too: a count is no timing
    now["rows"][3]["round_trips"]["under_lock"] = 11
    assert bench.check(baseline, now) == [
        "direct, 0 ms, 1 process(es): round trips, decision, rose from 30 to 31",
        "direct, 5 ms, 1 process(es): round trips, under_lock, rose from 10 to 11",
    ]


def test_a_count_the_wire_does_not_carry_is_no_count() -> None:
    baseline, now = measurement(), measurement()
    now["rows"][1]["round_trips"]["wire"] = 30
    assert bench.check(baseline, now) == []
    now["rows"][1]["round_trips"]["wire"] = 31
    assert bench.check(baseline, now) == [
        "direct, 1 ms: the server counted 30 round trips for a decision and the wire carried 31"
    ]


def test_a_round_trip_count_that_fell_is_a_note_to_keep_the_gain() -> None:
    baseline, now = measurement(), measurement()
    now["rows"][1]["round_trips"]["under_lock"] = 7
    assert bench.check(baseline, now) == []
    [said] = bench.lower(baseline, now)
    assert "under_lock, fell from 10 to 7" in said and "write a new baseline" in said


def test_decisions_a_second_are_held_only_where_the_delay_dominates() -> None:
    baseline, now = measurement(), measurement()
    now["rows"][0]["callers"]["8"]["decisions_per_s"] = 60.0  # 0 ms: the machine's, reported only
    now["rows"][1]["callers"]["8"]["decisions_per_s"] = 51.5  # 1 ms: 14% below, within 15%
    assert bench.check(baseline, now) == []
    now["rows"][1]["callers"]["8"]["decisions_per_s"] = 50.0  # 17% below
    now["rows"][2]["callers"]["8"]["decisions_per_s"] = 40.0  # two processes: held too
    said = bench.check(baseline, now)
    assert said == [
        "direct, 1 ms, 1 process(es), 8 caller(s): 50.0 decisions a second, more than 15% "
        "below the baseline's 60.0",
        "direct, 1 ms, 2 process(es), 8 caller(s): 40.0 decisions a second, more than 15% "
        "below the baseline's 62.0",
    ]
    # Faster is never a failure, and a tolerance given replaces the baseline's own.
    now["rows"][3]["callers"]["1"]["decisions_per_s"] = 60.0
    assert bench.check(baseline, now, tolerance=0.5) == []
    assert len(bench.check(baseline, now, tolerance=0.01)) == 2


def test_a_slower_path_is_said_beside_what_it_may_explain() -> None:
    baseline, now = measurement(), measurement()
    assert bench.busier(baseline, now) == []
    now["rows"][1]["round_trip_ms"] = 2.6  # 1 ms away: 1.3 ms when the baseline was taken
    assert bench.busier(baseline, now) == [
        "direct, 1 ms, 1 process(es): a round trip took 2.60 ms, the baseline's 1.30 ms: the "
        "machine is busier or the path slower"
    ]


def test_a_setting_of_the_baseline_that_was_not_measured_fails() -> None:
    baseline, now = measurement(), measurement()
    del now["rows"][2]
    assert bench.check(baseline, now) == [
        "direct, 1 ms, 2 process(es): in the baseline and not measured"
    ]
    # A setting measured beside the baseline's is not held to anything.
    now = measurement()
    now["rows"].append(row("pooler", 1.0, 1, {"1": 1.0, "8": 1.0}))
    assert bench.check(baseline, now) == []


def test_runs_are_put_together_by_their_medians() -> None:
    runs = [
        row("direct", 1.0, 1, {"1": 20.0, "8": 61.0}),
        row("direct", 1.0, 1, {"1": 22.0, "8": 59.0}),
        row("direct", 1.0, 1, {"1": 21.0, "8": 60.0}),
    ]
    runs[1]["round_trip_ms"] = 1.5
    merged = bench._median(runs)
    assert merged["target"] == "direct" and merged["round_trip_ms"] == 1.3
    assert merged["round_trips"] == {"decision": 30, "sessions": 5, "under_lock": 10}
    assert merged["callers"]["8"]["decisions_per_s"] == 60.0
    assert merged["callers"]["8"]["decisions_per_s_runs"] == [61.0, 59.0, 60.0]
    assert merged["callers"]["8"]["lock_held_ms"] == {"p50": 10.0, "p95": 20.0}


def test_measurements_taken_apart_are_put_together_as_runs_of_one() -> None:
    taken = []
    for per_s, load in ((61.0, [1.0, 2.0]), (59.0, [3.0, 4.0]), (60.0, [5.0, 6.0])):
        one = {**measurement(), "runs": 1, "load": [load], "taken": f"at load {load[0]}"}
        one["rows"] = [bench._median([kept]) for kept in one["rows"]]  # as one run writes them
        one["rows"][1]["callers"]["8"]["decisions_per_s"] = per_s
        one["rows"][1]["callers"]["8"]["decisions_per_s_runs"] = [per_s]
        taken.append(one)
    merged = bench.merge(taken)
    assert merged["runs"] == 3 and merged["load"] == [[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]]
    assert merged["rows"][1]["callers"]["8"]["decisions_per_s"] == 60.0
    assert merged["rows"][1]["callers"]["8"]["decisions_per_s_runs"] == [61.0, 59.0, 60.0]
    assert merged["rows"][0]["round_trips"] == {"decision": 30, "sessions": 5, "under_lock": 10}
    assert bench.check(merged, merged) == []
    with pytest.raises(SystemExit, match="one run each"):
        bench.merge([merged, merged])
    del taken[1]["rows"][2]
    with pytest.raises(SystemExit, match="same settings"):
        bench.merge(taken)


def one_run(per_s: float) -> dict[str, Any]:
    """A measurement of one run, as `--json` writes it, with this many decisions a second
    where eight callers share one process, the database 1 ms away."""
    taken = {**measurement(), "runs": 1, "load": [[1.0, 1.0]], "seconds": 8.0, "machine": {}}
    taken["rows"] = [bench._median([kept]) for kept in taken["rows"]]
    taken["rows"][1]["callers"]["8"]["decisions_per_s"] = per_s
    taken["rows"][1]["callers"]["8"]["decisions_per_s_runs"] = [per_s]
    return taken


def test_a_baselines_tolerance_is_the_widest_spread_of_its_runs() -> None:
    runs = [one_run(per_s) for per_s in (60.0, 61.0, 59.0, 62.0, 58.0)]
    merged = bench.merge(runs)
    # 58 to 62 decisions a second about a median of 60: 6.7%, rounded up to the next percent.
    assert bench.spread_tolerance(merged) == 0.07
    assert bench.own_tolerance(merged, None) == 0.07 and bench.own_tolerance(merged, 0.2) == 0.2
    # Steadier runs still allow the least tolerance; at 0 ms nothing is held, so nothing counts.
    steady = bench.merge([one_run(60.0) for _ in range(5)])
    steady["rows"][0]["callers"]["8"]["decisions_per_s_runs"] = [10.0, 200.0, 60.0, 60.0, 60.0]
    assert bench.spread_tolerance(steady) == bench.MIN_TOLERANCE
    # Fewer runs than a baseline takes: no spread, and the fallback.
    four = bench.merge(runs[:4])
    assert bench.spread_tolerance(four) is None
    assert bench.own_tolerance(four, None) == bench.TOLERANCE


def test_the_command_merges_runs_into_a_baseline_and_holds_a_run_to_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = []
    for number, per_s in enumerate((60.0, 61.0, 59.0, 62.0, 58.0)):
        runs.append(tmp_path / f"run-{number}.json")
        runs[-1].write_text(json.dumps(one_run(per_s)), encoding="utf-8")
    baseline = tmp_path / "baseline.json"
    assert bench.main(["--merge", *map(str, runs), "--json", str(baseline)]) == 0
    assert json.loads(baseline.read_text(encoding="utf-8"))["tolerance"] == 0.07  # its spread
    capsys.readouterr()
    arguments = ["--merge", *map(str, runs), "--tolerance", "0.1", "--json", str(baseline)]
    assert bench.main(arguments) == 0
    held = json.loads(baseline.read_text(encoding="utf-8"))
    assert (held["runs"], held["tolerance"]) == (5, 0.1)
    assert held["rows"][1]["callers"]["8"]["decisions_per_s"] == 60.0
    assert "58.0 to     62.0 decisions/s (6.7% of the median)" in capsys.readouterr().out
    # One more run, like the others: it holds. One 20% slower at 1 ms: it does not.
    again, slower = tmp_path / "again.json", tmp_path / "slower.json"
    again.write_text(json.dumps(one_run(57.0)), encoding="utf-8")
    slower.write_text(json.dumps(one_run(48.0)), encoding="utf-8")
    assert bench.main(["--merge", str(again), "--check", str(baseline)]) == 0
    assert f"holds to {baseline}" in capsys.readouterr().out
    assert bench.main(["--merge", str(slower), "--check", str(baseline)]) == 1
    said = capsys.readouterr().out
    assert "FAIL: direct, 1 ms, 1 process(es), 8 caller(s): 48.0 decisions a second" in said
    assert "more than 10% below the baseline's 60.0" in said


def test_a_database_is_named_with_no_startup_option_and_no_tls() -> None:
    base = (
        "postgresql://postgres:mendari-test@localhost:5432/mendari_test?options=-csearch_path%3Dx"
    )
    assert bench._with_database(base, "bench_1") == (
        "postgresql://postgres:mendari-test@localhost:5432/bench_1?sslmode=disable"
    )
    assert bench._with_database(base, "bench_1", host="127.0.0.1", port=7001) == (
        "postgresql://postgres:mendari-test@127.0.0.1:7001/bench_1?sslmode=disable"
    )


def test_the_repositorys_baseline_holds_every_setting_with_its_spread() -> None:
    held = json.loads(BASELINE.read_text(encoding="utf-8"))
    assert held["format"] == bench.FORMAT and held["runs"] >= bench.BASELINE_RUNS
    # Its tolerance is the spread of its own runs, as the script takes it.
    assert held["tolerance"] == bench.spread_tolerance(held) and 0 < held["tolerance"] < 1
    settings = {(r["target"], r["delay_ms"], r["processes"]) for r in held["rows"]}
    assert settings == {
        (target, delay, processes)
        for target in ("direct", "pooler")
        for delay in bench.DELAYS_MS
        for processes in bench.PROCESSES
    }
    for kept in held["rows"]:
        callers = {"1", "8"} if kept["processes"] == 1 else {"8"}
        assert set(kept["callers"]) == callers
        assert kept["round_trip_ms"] > kept["delay_ms"]  # the real round trip, never the nominal
        for got in kept["callers"].values():
            assert got["decisions_per_s"] > 0 and len(got["decisions_per_s_runs"]) == held["runs"]
        if kept["processes"] == 1:
            counted = kept["round_trips"]
            assert counted["decision"] > counted["under_lock"] > 0
            # Through a proxy the wire carried what the server counted.
            assert counted.get("wire", counted["decision"]) == counted["decision"]
    assert bench.check(held, copy.deepcopy(held)) == []
