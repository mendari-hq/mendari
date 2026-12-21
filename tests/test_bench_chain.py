# SPDX-License-Identifier: Apache-2.0
"""The benchmark of the chain's lock (`scripts/bench_chain.py`): how a measurement is held to a
baseline, how runs are put together, and the baseline the repository keeps. The measuring
itself needs Postgres and real servers: CI's `round-trips` job runs it."""

from __future__ import annotations

import copy
import importlib
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mendari import settings
from mendari.server import capacity

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests" / "baselines" / "bench_chain.json"
CI_BASELINE = ROOT / "tests" / "baselines" / "bench_chain_ci.json"


# The one module of the process, as the load job imports it: a second copy registered under its
# name would leave the first's functions unable to be sent to a process they start.
sys.path.insert(0, str(ROOT / "scripts"))
bench: Any = importlib.import_module("bench_chain")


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


def test_measurements_taken_apart_are_put_together_as_runs_one_after_another() -> None:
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
    # A check's measurement is several runs (CI keeps one of each as its artifact): put together
    # with others, its runs count one by one, decisions a second their median over all of them.
    twice = bench.merge([merged, merged])
    assert twice["runs"] == 6
    assert twice["rows"][1]["callers"]["8"]["decisions_per_s_runs"] == [61.0, 59.0, 60.0] * 2
    assert twice["rows"][1]["callers"]["8"]["decisions_per_s"] == 60.0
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


def test_each_figure_is_held_to_its_own_runs_spread() -> None:
    """Re-check 8, N8-2: every figure was held to the widest spread of any (one caller at 1 ms,
    a fifth), so the eight-caller figures, which measure the chain's lock and whose runs agree
    within a few percent, could fall a fifth and pass. Each is held to its own runs' spread now,
    at least MIN_TOLERANCE, and one whose runs are not steady is reported only."""
    runs = [one_run(per_s) for per_s in (60.0, 61.0, 59.0, 62.0, 58.0)]
    for run, alone in zip(runs, (6.0, 7.2, 5.1, 6.3, 6.6), strict=True):
        run["rows"][3]["callers"]["1"]["decisions_per_s"] = alone  # one caller at 5 ms
        run["rows"][3]["callers"]["1"]["decisions_per_s_runs"] = [alone]
    merged = bench.merge(runs)
    bench.held_by(merged, None)
    at_1_ms = merged["rows"][1]["callers"]
    # 58 to 62 decisions a second about a median of 60: 6.7%, rounded up to the next percent.
    assert at_1_ms["8"]["tolerance"] == 0.07
    # 5.1 to 7.2 about 6.3: a third, not steady: reported only, and no other figure's tolerance.
    assert merged["rows"][3]["callers"]["1"]["tolerance"] is None
    assert merged["rows"][3]["callers"]["8"]["tolerance"] == bench.MIN_TOLERANCE
    # Runs that agree still allow the least tolerance; at 0 ms nothing is held.
    assert merged["rows"][2]["callers"]["8"]["tolerance"] == bench.MIN_TOLERANCE
    assert "tolerance" not in merged["rows"][0]["callers"]["8"]
    now = copy.deepcopy(merged)
    now["rows"][1]["callers"]["8"]["decisions_per_s"] = 60.0 * 0.92  # 8% below: past its 7%
    now["rows"][3]["callers"]["1"]["decisions_per_s"] = 6.3 * 0.5  # half: reported only
    assert bench.check(merged, now) == [
        "direct, 1 ms, 1 process(es), 8 caller(s): 55.2 decisions a second, more than 7% below "
        "the baseline's 60.0"
    ]
    assert bench.check(merged, now, tolerance=0.6) == []  # one given holds every figure to it
    # A runner's floor: no figure tighter than it.
    bench.held_by(merged, None, 0.13)
    assert merged["floor"] == 0.13
    assert merged["rows"][1]["callers"]["8"]["tolerance"] == 0.13
    assert merged["rows"][3]["callers"]["1"]["tolerance"] is None
    # Fewer runs than a baseline takes: no spread, and the baseline's own for every figure.
    four = bench.merge(runs[:4])
    bench.held_by(four, None)
    assert four["rows"][1]["callers"]["8"]["tolerance"] == bench.TOLERANCE


def test_one_caller_at_1_ms_is_reported_only_however_steady_its_runs() -> None:
    """ADR-0033's re-check, RC-18: one caller at 1 ms waits on its own work as long as on the
    delay, so it follows the machine's load (main's measurements of it spread 22% and 24%,
    stage 1's 3% to 22%): one measurement whose runs agreed does not hold a later check to their
    spread. It is reported only, and says why; one caller at 5 ms, where the delay dominates, is
    held."""
    runs = [one_run(per_s) for per_s in (60.0, 61.0, 59.0, 62.0, 58.0)]
    for run, alone in zip(runs, (20.0, 20.4, 19.8, 20.2, 20.6), strict=True):  # 4% apart
        for kept in (run["rows"][1], run["rows"][3]):  # 1 ms and 5 ms
            kept["callers"]["1"]["decisions_per_s"] = alone
            kept["callers"]["1"]["decisions_per_s_runs"] = [alone]
    merged = bench.merge(runs)
    bench.held_by(merged, None)
    assert merged["rows"][1]["callers"]["1"]["tolerance"] is None
    assert merged["rows"][3]["callers"]["1"]["tolerance"] == bench.MIN_TOLERANCE
    assert frozenset({(1.0, 1)}) == bench.REPORTED_ONLY
    now = copy.deepcopy(merged)
    now["rows"][1]["callers"]["1"]["decisions_per_s"] = 20.2 * 0.8  # a fifth below
    assert bench.check(merged, now) == []
    now["rows"][3]["callers"]["1"]["decisions_per_s"] = 20.2 * 0.8
    assert bench.check(merged, now) == [
        "direct, 5 ms, 1 process(es), 1 caller(s): 16.2 decisions a second, more than 5% below "
        "the baseline's 20.2"
    ]
    said = bench.holds(merged, None)
    assert "direct, 1 ms, 1 proc, 1 caller(s): reported only (it follows the machine's load)" in (
        said
    )
    assert "direct, 5 ms, 1 proc, 1 caller(s): held, a fall of 5% passes" in said


def test_a_figure_measured_once_has_no_spread(capsys: pytest.CaptureFixture[str]) -> None:
    """One run says nothing of how far a figure's runs spread: none is said of it, where a spread
    of nothing would read as runs that agree. Two runs have one."""
    taken = one_run(60.0)
    assert bench.spread(taken["rows"][1]["callers"]["8"]) is None
    bench.show(taken)
    assert "spread" not in capsys.readouterr().out
    two = bench.merge([one_run(60.0), one_run(54.0)])
    assert bench.spread(two["rows"][1]["callers"]["8"]) == pytest.approx(6.0 / 57.0)
    bench.show(two)
    said = capsys.readouterr().out
    assert "54.0 to     60.0 decisions/s (10.5% of the median)" in said


def test_the_eight_caller_figures_falling_a_fifth_no_longer_pass() -> None:
    """Re-check 8's reproduction, kept: the committed baseline, every eight-caller figure a fifth
    lower, everything else as it was. Held to the widest spread (24%), it passed; held each to
    its own, it fails at every one of them, 1 ms and 5 ms, straight and through PgBouncer."""
    held = json.loads(BASELINE.read_text(encoding="utf-8"))
    lower = copy.deepcopy(held)
    for kept in lower["rows"]:
        if float(kept["delay_ms"]) in bench.CHECKED_DELAYS_MS:
            kept["callers"]["8"]["decisions_per_s"] *= 0.8
    said = bench.check(held, lower)
    assert len(said) == 8 and all("8 caller(s)" in line for line in said), said


def test_a_check_measures_the_median_of_a_few_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--check` measures as a baseline is taken, the median of a few runs (CHECK_RUNS), so that
    one run's dip on a shared machine is not read as the code's (re-check 8, N8-2: one run here
    dipped 36% on an eight-caller figure); `--runs` says otherwise, and a measurement alone is
    one run."""
    asked: list[int] = []

    def measured(args: Any) -> dict[str, Any]:
        asked.append(args.runs)
        return json.loads(BASELINE.read_text(encoding="utf-8"))

    monkeypatch.setattr(bench, "measure", measured)
    url = ["--database-url", "postgresql://postgres@localhost/x"]
    assert bench.main([*url, "--check", str(BASELINE)]) == 0
    assert bench.main([*url, "--check", str(BASELINE), "--runs", "5"]) == 0
    assert bench.main(url) == 0
    assert asked == [bench.CHECK_RUNS, 5, 1] and bench.CHECK_RUNS == 3


def test_the_command_merges_runs_into_a_baseline_and_holds_a_run_to_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = []
    for number, per_s in enumerate((60.0, 61.0, 59.0, 62.0, 58.0)):
        runs.append(tmp_path / f"run-{number}.json")
        runs[-1].write_text(json.dumps(one_run(per_s)), encoding="utf-8")
    baseline = tmp_path / "baseline.json"
    assert bench.main(["--merge", *map(str, runs), "--json", str(baseline)]) == 0
    written = json.loads(baseline.read_text(encoding="utf-8"))
    assert written["rows"][1]["callers"]["8"]["tolerance"] == 0.07  # its own spread
    capsys.readouterr()
    arguments = ["--merge", *map(str, runs), "--tolerance", "0.1", "--json", str(baseline)]
    assert bench.main(arguments) == 0
    held = json.loads(baseline.read_text(encoding="utf-8"))
    assert (held["runs"], held["tolerance"]) == (5, 0.1)
    assert "tolerance" not in held["rows"][1]["callers"]["8"]  # one given holds every figure
    assert held["rows"][1]["callers"]["8"]["decisions_per_s"] == 60.0
    assert "58.0 to     62.0 decisions/s (6.7% of the median)" in capsys.readouterr().out
    # One more run, like the others: it holds. One 20% slower at 1 ms: it does not.
    again, slower = tmp_path / "again.json", tmp_path / "slower.json"
    again.write_text(json.dumps(one_run(57.0)), encoding="utf-8")
    slower.write_text(json.dumps(one_run(48.0)), encoding="utf-8")
    assert bench.main(["--merge", str(again), "--check", str(baseline)]) == 0
    out = capsys.readouterr().out
    assert f"holds to {baseline}" in out
    assert "held: direct, 1 ms, 1 proc, 8 caller(s): held, a fall of 10% passes" in out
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


@pytest.mark.parametrize("path", [BASELINE, CI_BASELINE], ids=["this-machine", "ci-runner"])
def test_the_repositorys_baselines_hold_every_setting_with_its_spread(path: Path) -> None:
    held = json.loads(path.read_text(encoding="utf-8"))
    assert held["format"] == bench.FORMAT and held["runs"] >= bench.BASELINE_RUNS
    # Each figure's tolerance is its own runs' spread, as the script takes it, never under the
    # baseline's floor (a runner's own, on CI's), or none where the figure is not steady.
    assert bench.MIN_TOLERANCE <= held["floor"] < bench.STEADY_SPREAD
    for kept in held["rows"]:
        for callers, got in kept["callers"].items():
            if float(kept["delay_ms"]) not in bench.CHECKED_DELAYS_MS:
                assert "tolerance" not in got
                continue
            own = bench.own_tolerance(held, kept["delay_ms"], int(callers), got)
            assert got["tolerance"] == own and (own is None or held["floor"] <= own < 1)
            if (float(kept["delay_ms"]), int(callers)) in bench.REPORTED_ONLY:
                assert own is None
    settings = {(r["target"], r["delay_ms"], r["processes"]) for r in held["rows"]}
    assert settings == {
        (target, delay, processes)
        for target in ("direct", "pooler")
        for delay in bench.DELAYS_MS
        for processes in bench.PROCESSES
    }
    for kept in held["rows"]:
        callers = {str(n) for n in bench.callers_of(kept["processes"], kept["delay_ms"])}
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


def keyed(measured: dict[str, Any], per_s: float = 50.0) -> dict[str, Any]:
    """A measurement taken with `--keyed`: every row with the figures of its keyed decisions."""
    for kept in measured["rows"]:
        kept["keyed"] = {"callers": {callers: caller(per_s) for callers in kept["callers"]}}
        if kept["processes"] == 1:
            kept["keyed"]["round_trips"] = {"decision": 37, "sessions": 7, "under_lock": 10}
    return measured


def test_keyed_figures_are_held_only_by_a_baseline_that_has_them() -> None:
    """The keyed figures of a measurement are reported beside a baseline without any (both kept
    baselines are), however slow or costly they are; a baseline with them holds them as it holds
    the others, and asks for them."""
    plain, now = measurement(), keyed(measurement(), per_s=0.1)
    now["rows"][1]["keyed"]["round_trips"] |= {"under_lock": 99, "wire": 12}
    assert bench.check(plain, now) == bench.lower(plain, now) == []
    assert not any("keyed" in line for line in bench.holds(plain, None))
    for path in (BASELINE, CI_BASELINE):
        kept = json.loads(path.read_text(encoding="utf-8"))
        assert not any("keyed" in each for each in kept["rows"])
        assert bench.check(kept, keyed(copy.deepcopy(kept), per_s=0.1)) == []

    holding = keyed(measurement())
    assert bench.check(holding, copy.deepcopy(holding)) == []
    worse = copy.deepcopy(holding)
    worse["rows"][0]["keyed"]["round_trips"]["decision"] = 38
    worse["rows"][1]["keyed"]["callers"]["8"]["decisions_per_s"] = 30.0
    worse["rows"][3]["keyed"]["round_trips"]["wire"] = 36
    assert bench.check(holding, worse) == [
        "direct, 0 ms, 1 process(es): keyed, round trips, decision, rose from 37 to 38",
        "direct, 1 ms, 1 process(es), keyed, 8 caller(s): 30.0 decisions a second, more than 15% "
        "below the baseline's 50.0",
        "direct, 5 ms: keyed, the server counted 37 round trips for a decision and the wire "
        "carried 36",
    ]
    assert "direct, 1 ms, 2 proc, keyed, 8 caller(s): held, a fall of 15% passes" in bench.holds(
        holding, None
    )
    assert bench.check(holding, measurement()) == [
        f"direct, {row['delay_ms']:g} ms, {row['processes']} process(es): keyed, in the baseline "
        "and not measured"
        for row in holding["rows"]
    ]


def test_keyed_runs_are_put_together_like_the_others() -> None:
    taken = []
    for per_s in (40.0, 44.0, 42.0, 43.0, 41.0):
        one = keyed(one_run(60.0), per_s)
        one["rows"] = [bench._median([kept]) for kept in one["rows"]]
        taken.append(one)
    merged = bench.merge(taken)
    bench.held_by(merged, None)
    got = merged["rows"][2]["keyed"]["callers"]["8"]
    assert got["decisions_per_s"] == 42.0
    assert got["decisions_per_s_runs"] == [40.0, 44.0, 42.0, 43.0, 41.0]
    assert got["tolerance"] == 0.1  # 40 to 44 about 42: its own spread, not the unkeyed one's
    assert merged["rows"][2]["callers"]["8"]["tolerance"] == bench.MIN_TOLERANCE


@pytest.mark.parametrize(
    "arguments",
    [["--replays", "3"], ["--keyed", "--replays", "-1"]],
    ids=["replays-without-keys", "negative"],
)
def test_replays_are_of_keyed_requests(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        bench.main(["--sqlite", *arguments])
    assert stop.value.code == 2


@pytest.mark.parametrize(
    ("sent", "replays", "sampled"),
    [(30, 200, range(30)), (4, 4, range(4)), (30, 3, (0, 10, 20)), (5, 3, (0, 1, 3)), (1, 9, (0,))],
)
def test_replays_are_spread_over_the_requests_sent_each_once(
    monkeypatch: pytest.MonkeyPatch, sent: int, replays: int, sampled: Sequence[int]
) -> None:
    again: list[str] = []

    class Caller:
        def __init__(self, *_: Any) -> None:
            pass

        def replay(self, name: str, decision_id: str) -> float:
            assert decision_id == f"decision of {name}"
            again.append(name)
            return 0.001

        def close(self) -> None:
            pass

    monkeypatch.setattr(bench, "KeyedCaller", Caller)
    nothing = {"round_trips": 0, "sessions": 0, "statements": []}
    server = SimpleNamespace(port=1, take=lambda: nothing)
    setting = SimpleNamespace(key="key", body=b"", counted=False, metered=lambda: 0)
    names = [(str(n), f"decision of {n}") for n in range(sent)]
    got = bench._replayed(setting, server, names, replays)
    assert again == [str(n) for n in sampled] and got["replays"] == len(sampled)


def test_the_one_machine_install_s_shape_is_what_the_install_admits_at_once() -> None:
    """ADR-0033, point 6, and its re-check, RC-19: one process and as many callers as the
    install's decide calls run at once with its defaults, the work at once less the slots CDS
    Hooks keep (28: the 29th is refused at once), at 0 ms only, beside the 1 and 8 callers every
    setting of one process measures. The servers are given nothing of the work at once: they run
    the install's own settings, not more slots or threads, nor one organization's share of all."""
    total = settings.DEFAULT_MAX_DECISIONS
    assert bench.INSTALL_CALLERS == total - capacity.cds_slots(total) == 28
    work = capacity.ModelWork(total, per_org=total // 2)  # the defaults, as the server makes it
    taken = [work.take("default", kind="work") for _ in range(bench.INSTALL_CALLERS)]
    assert all(isinstance(slot, capacity.Slot) for slot in taken)
    assert work.take("default", kind="work") == "slots"  # one more is refused at once
    given = bench.server_settings()
    assert not set(given) & {
        "MENDARI_MAX_DECISIONS",
        "MENDARI_THREADS",
        "MENDARI_MAX_DECISIONS_PER_ORG",
        "MENDARI_DECISIONS_AT_WORK",
    }
    # Every figure `--check` holds (the database 1 or 5 ms away) is of as many callers as may be at
    # work or fewer, so that limit makes none of them wait.
    assert max(bench.callers_of(1, 1.0)) <= settings.DEFAULT_DECISIONS_AT_WORK
    assert bench.callers_of(1, 0.0) == (1, 8, 28)
    assert bench.callers_of(1, 1.0) == bench.callers_of(1, 5.0) == (1, 8)
    assert bench.callers_of(2, 0.0) == bench.callers_of(2, 1.0) == (8,)


def test_both_baselines_hold_the_same_round_trips() -> None:
    """ADR-0033's re-check, RC-17: a decision's round trips are the same on any machine
    (tests/baselines/README.md), so the runner's baseline holds this machine's counts, row by
    row, and CI's check fails a round trip that comes back whatever its runner's decisions a
    second: neither baseline holds another code's counts."""
    mine, ci = (json.loads(path.read_text(encoding="utf-8")) for path in (BASELINE, CI_BASELINE))

    def counts(held: dict[str, Any]) -> dict[Any, Any]:
        return {bench._key(kept): kept.get("round_trips") for kept in held["rows"]}

    assert counts(ci) == counts(mine)


def test_a_measurement_says_whether_its_tree_was_its_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0033's re-check, RC-22: a measurement names the commit checked out, and whether the
    tree's tracked files differed from it (`dirty`), so a baseline never names code it did not
    measure; this machine's baseline was measured from its commit as it stands."""
    answers = {"rev-parse": "abc1234", "status": " M src/mendari/core/db.py"}

    def git(arguments: list[str], **kwargs: Any) -> Any:
        assert arguments[0] == "git" and kwargs["cwd"] == bench.ROOT
        return type("Done", (), {"stdout": answers[arguments[1]] + "\n"})()

    monkeypatch.setattr(bench.subprocess, "run", git)
    assert (bench._machine()["commit"], bench._machine()["dirty"]) == ("abc1234", True)
    answers["status"] = ""
    assert bench._machine()["dirty"] is False
    held = json.loads(BASELINE.read_text(encoding="utf-8"))
    assert held["machine"]["dirty"] is False


def test_ci_holds_its_runner_to_the_runner_s_own_baseline() -> None:
    """CI's `round-trips` job checks its runner against `bench_chain_ci.json`, each figure to its
    own tolerance there, and gives no tolerance of its own (re-check 8, N8-2: it held a runner
    to this machine's baseline at 40%)."""
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    step = workflow[workflow.index("uv run python scripts/bench_chain.py") :]
    step = step[: step.index("- name:")]
    assert "--check tests/baselines/bench_chain_ci.json" in step
    assert "--tolerance" not in step and "--runs" not in step  # the median of CHECK_RUNS
