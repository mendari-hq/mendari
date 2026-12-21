# SPDX-License-Identifier: Apache-2.0
"""The organization isolation trial (`tests/support/org_isolation.py`): what one arm's run
records, how a pair of the server as it ships and of `MENDARI_TURNS=1` reads, the verdict over
thirty pairs, the reader that refuses every other report, the driver's mode and the workflow that
makes the pairs. Every figure here is written, none timed; the rule is held before any run."""

from __future__ import annotations

import argparse
import ast
import itertools
import json
from math import comb
from pathlib import Path
from typing import Any

import pytest
import yaml

from mendari.core import turns
from tests.support import isolation_calibration as aa
from tests.support import late_refusal as first
from tests.support import late_refusal_pairs as pairs
from tests.support import load_job as job
from tests.support import load_server
from tests.support import matched_cap as cap
from tests.support import org_isolation as trial
from tests.support.load_job import ROOT
from tests.test_matched_cap import LATE, _orgs, listing
from tests.test_matched_cap import orgs_part as _orgs_part
from tests.test_matched_cap import overload_part as _overload_part

Found = dict[str, Any]
NOT_ISOLATED = {"alone": 0.040, "strangers": 0.045, "beside": 0.049, "stopped": 0.050}
# As the shipped server does: far over the margin, in every run of the matched cap trial.
AS_SHIPPED = {"alone": 0.040, "strangers": 0.045, "beside": 0.400, "stopped": 0.410}


@pytest.fixture(autouse=True)
def _bounds_as_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """The job's bounds as written, even under coverage's tracer: these tests judge figures."""
    monkeypatch.setattr(job, "time_bound", lambda seconds: seconds)


def said_turns(arm: str, waited: int = 300, forced: int = 0) -> list[Found]:
    each = trial.TURNS[arm]
    return [{"each": each, "waited": {"start": waited} if each else {}, "forced": forced}]


def overload_part(arm: str = "turns1", **changed: Any) -> Found:
    return _overload_part(**{"turns": said_turns(arm, 0), **changed})


def orgs_part(arm: str = "turns1", **changed: Any) -> Found:
    shipped = {"b_p99_s": AS_SHIPPED} if arm == "default" else {}
    return _orgs_part(**{"turns": said_turns(arm), **shipped, **changed})


def refusing_b(arm: str = "turns1", phase: str = "strangers") -> Found:
    part = orgs_part(arm)
    part["b_statuses"] = {**part["b_statuses"], phase: {"200": 199, "503": 1}}
    return part


def record(arm: str, started: float = 1.0, **parts: Found) -> Found:
    given = {"overload": overload_part(arm), "orgs": orgs_part(arm), **parts}
    return {**trial.run_found(given, arm, started), "processor": "unit"}


def a_pair(
    repeat: int = 1, default: Found | None = None, turns1: Found | None = None
) -> trial.Pair:
    """A pair in its repeat's order, each arm's parts as given or as ones that held everything."""
    return {
        arm: record(arm, float(trial.order(repeat).index(arm)), **(given or {}))
        for arm, given in (("default", default), ("turns1", turns1))
    }


# -- the rule's constants ------------------------------------------------------------------------


def test_the_rule_reads_the_jobs_own_checks_and_margin() -> None:
    assert (job.ORG_MARGIN, job.SHED_S, job.PROBE_S) == (0.20, 0.100, 0.500)
    assert not any("MARGIN" in name or name.endswith("_S") for name in vars(trial))
    assert trial.RULE == "mendari-org-isolation/1" and trial.RULE in trial.TITLE
    assert trial.ARMS == job.ORG_ISOLATION_ARMS == ("default", "turns1")
    assert trial.CANDIDATE in trial.ARMS
    assert (trial.PAIRS, trial.PAIRS_A_DISPATCH, trial.MISSED, trial.SPARE) == (30, 10, 5, 2)
    assert [str(trial.USEFUL_OVERLOAD), str(trial.USEFUL_BESIDE)] == ["19/20", "1/2"]
    assert pairs.CHANCE == 0.025
    assert "isolation" in job.NOT_YET_HELD  # the owner's decision, not the trial's


def test_the_counts_the_rule_asks_for_are_the_chances_it_says() -> None:
    def at_most(count: int, rate: float) -> float:
        of = trial.PAIRS
        return sum(comb(of, n) * rate**n * (1 - rate) ** (of - n) for n in range(count + 1))

    assert round(1 - at_most(trial.MISSED - 1, 0.05), 3) == 0.016
    assert round(at_most(trial.SPARE, 0.05), 2) == 0.81
    # With both readings: as often as one and the other fire, were they never together.
    assert round(1 - at_most(trial.MISSED - 1, 2 / 60), 3) == 0.003
    assert round(at_most(trial.SPARE, 0.05 + 2 / 60), 2) == 0.54
    assert at_most(trial.SPARE, 0.23) <= 0.025 < at_most(trial.SPARE, 0.22)


def test_the_arms_differ_in_one_setting_and_each_server_says_what_it_gives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert trial.SETTINGS == {"default": {}, "turns1": {"MENDARI_TURNS": "1"}}
    names = ("MENDARI_THREADS", "MENDARI_MAX_DECISIONS", "MENDARI_MAX_DECISIONS_PER_ORG")
    for name in (*names, "MENDARI_TURNS", "MENDARI_DECISIONS_AT_WORK"):
        monkeypatch.delenv(name, raising=False)
    for arm, given in trial.SETTINGS.items():
        with monkeypatch.context() as each:
            for name, value in {**job.TRIAL_SETTINGS, **given}.items():
                each.setenv(name, value)
            patched: list[str] = []
            said = load_server.Turns(lambda _, name, __: patched.append(name)).found()  # noqa: B023
            assert said == {"each": trial.TURNS[arm], "waited": {}, "forced": 0}
            assert patched == (["turn_waited"] if said["each"] else [])  # with neither, untouched
            assert load_server._limits() == trial.LIMITS


def test_a_server_counts_its_waits_for_a_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENDARI_TURNS", "1")
    monkeypatch.setenv("MENDARI_DECISIONS_AT_WORK", "0")
    told: list[tuple[str, bool]] = []
    monkeypatch.setattr(turns, "turn_waited", lambda at, _, *, forced: told.append((at, forced)))
    counted = load_server.Turns(monkeypatch.setattr)
    turns.turn_waited("start", 0.1, forced=False)
    turns.turn_waited("session", 1.0, forced=True)
    turns.turn_waited("start", 0.1, forced=False)
    assert counted.found() == {"each": 1, "waited": {"start": 2, "session": 1}, "forced": 1}
    assert told == [("start", False), ("session", True), ("start", False)]


# -- what one arm's run records ------------------------------------------------------------------


@pytest.mark.parametrize("arm", trial.ARMS)
def test_an_arm_that_held_everything_records_it(arm: str) -> None:
    found = record(arm)
    assert (found["rule"], found["arm"], found["harness"]) == (trial.RULE, arm, [])
    assert found["broken"] == [] and found["broke"] == found["refused"] == {}
    assert bool(found["isolation"]) is (arm == "default")
    assert found["failed"] == {"overload": [], "orgs": [], "answered": []}
    assert (found["accepted"], found["a_beside"]) == (6000, 1500)
    assert found["waits"]["orgs"]["waited"] == (300 if arm == "turns1" else 0)


def test_each_comparison_is_the_jobs_reading() -> None:
    assert record("turns1", overload=overload_part(misanswered=LATE))["failed"]["overload"]
    over = record("turns1", orgs=orgs_part(b_p99_s=NOT_ISOLATED))
    assert over["isolation"] and not over["failed"]["orgs"]
    # 1.20 exactly holds, as the job's inclusive threshold does.
    edge = {"alone": 0.1, "strangers": 0.1, "beside": 0.12, "stopped": 0.12}
    assert record("turns1", orgs=orgs_part(b_p99_s=edge))["isolation"] == []
    held = record("turns1", orgs=orgs_part(longest_hold_stopped_s=10.0))
    assert held["failed"]["orgs"] and not held["isolation"]


@pytest.mark.parametrize("phase", job.PHASES)
def test_b_refused_in_any_phase_is_kept_by_phase(phase: str) -> None:
    found = record("turns1", orgs=refusing_b(phase=phase))
    assert found["refused"] == {phase: 1} and found["failed"]["orgs"]
    unanswered = orgs_part()
    unanswered["b_statuses"] = {**unanswered["b_statuses"], phase: {"200": 199, "0": 1}}
    assert record("turns1", orgs=unanswered)["refused"] == {}  # no answer is no refusal


@pytest.mark.parametrize(
    ("parts", "why"),
    [
        ({"overload": overload_part(sent_per_s=200.0)}, "the load"),
        ({"overload": overload_part(latency_shed={"count": 0})}, "no overload"),
        ({"overload": overload_part(limits=[cap.LIMITS["cap12"]])}, "not the shipped slots"),
        ({"overload": overload_part(limits=[])}, "not the shipped slots"),
        ({"orgs": orgs_part(turns=said_turns("default"))}, "not the turns1 arm's"),
        ({"orgs": orgs_part(turns=[None])}, "not the turns1 arm's"),
        ({"orgs": orgs_part(turns=[])}, "not the turns1 arm's"),
        ({"orgs": orgs_part(turns=said_turns("turns1", 0))}, "no decision waited for a turn"),
    ],
)
def test_what_the_harness_failed_spoils_the_run(parts: dict[str, Found], why: str) -> None:
    found = record("turns1", 1.0, **parts)
    assert any(why in each for each in found["harness"]), found["harness"]
    read = trial.reading(1, a_pair(turns1=parts))
    assert read["outcome"] == "spoiled" and why in read["why"]


def test_a_shipped_server_with_turns_spoils_the_run() -> None:
    parts = {"orgs": orgs_part("default", turns=said_turns("turns1"))}
    assert "not the default arm's" in record("default", 1.0, **parts)["harness"][0]


# -- what one pair shows -------------------------------------------------------------------------


def test_the_order_alternates_by_repeat_and_a_pair_out_of_it_is_spoiled() -> None:
    assert [trial.order(n) for n in (1, 2)] == [("default", "turns1"), ("turns1", "default")]
    assert trial.reading(2, a_pair(2))["outcome"] == "held"
    assert trial.reading(2, a_pair(1))["outcome"] == "spoiled"
    for changed in ({"processor": "another"}, {"phase_s": 30.0}, {"started": 0.0}):
        pair = a_pair()
        pair["turns1"] = {**pair["turns1"], **changed}
        assert trial.reading(1, pair)["outcome"] == "spoiled"


def b_p99(alone: float, beside: float) -> Found:
    return {"alone": alone, "strangers": alone, "beside": beside, "stopped": beside}


def b_at(alone: float, beside: float, arm: str = "turns1") -> dict[str, Found]:
    return {"orgs": orgs_part(arm, b_p99_s=b_p99(alone, beside))}


def test_a_pair_misses_where_the_candidate_did_not_isolate_b() -> None:
    held = trial.reading(1, a_pair())
    assert (held["outcome"], held["behind"], held["ahead"]) == ("held", False, False)
    missed = trial.reading(1, a_pair(turns1={"orgs": orgs_part(b_p99_s=NOT_ISOLATED)}))
    assert missed["outcome"] == "missed" and missed["isolated"] is False
    assert "over B's alone" in missed["why"]


def test_a_slow_b_alone_hides_no_slow_b_beside_a() -> None:
    """The ratio inside one run passes where turns slowed B alone: B beside A is read against B
    alone as shipped too, by the job's own margin, which 1.20 exactly holds."""
    shipped = b_at(0.020, 0.200, "default")
    read = trial.reading(1, a_pair(default=shipped, turns1=b_at(0.200, 0.230)))
    assert (read["outcome"], read["isolated"], read["as_quick_as_shipped"]) == (
        "missed",
        True,
        False,
    )
    assert "as shipped: B's p99 with A beside it 230.0 ms, over B's alone 20.0 ms" in read["why"]
    for alone, beside, outcome in (
        (0.020, 0.024, "held"),
        (0.023, 0.0241, "missed"),
        (0.200, 0.017, "held"),  # B alone slow by itself, and no slower beside A
    ):
        pair = a_pair(default=shipped, turns1=b_at(alone, beside))
        assert trial.reading(1, pair)["outcome"] == outcome


def test_a_pair_where_the_shipped_server_isolated_b_tested_nothing() -> None:
    quiet = trial.reading(1, a_pair(default=b_at(0.060, 0.050, "default")))
    assert quiet["outcome"] == "spoiled" and "nothing to show" in quiet["why"]


def breaking(arm: str, part: str = "overload", **changed: Any) -> dict[str, Found]:
    return {part: {"overload": overload_part, "orgs": orgs_part}[part](arm, **changed)}


ODD: dict[str, Any] = {"misanswered": {**LATE, "late": 0, "neither": 1}}


@pytest.mark.parametrize(
    ("default", "turns1", "broke"),
    [
        ({}, breaking("turns1", unrecorded=1), True),
        (breaking("default", unrecorded=1), breaking("turns1", unrecorded=500), True),
        (breaking("default", **ODD), breaking("turns1", unrecorded=500), True),
        (breaking("default", **ODD), breaking("turns1", verified=False), True),
        (breaking("default", "orgs", unrecorded=1), breaking("turns1", unrecorded=1), True),
        (breaking("default", unrecorded=1), breaking("turns1", unrecorded=1), False),
        (breaking("default", unrecorded=2), breaking("turns1", unrecorded=1), False),
    ],
)
def test_what_the_shipped_server_broke_excuses_no_other_break(
    default: dict[str, Found], turns1: dict[str, Found], broke: bool
) -> None:
    read = trial.reading(1, a_pair(default=default, turns1=turns1))
    assert (read["outcome"], read["broke"], read["broken"]) == ("missed", broke, True)
    assert not trial.reading(1, a_pair(default=default))["broken"]


def test_every_break_of_the_matched_cap_trials_is_counted() -> None:
    every: dict[str, Any] = {
        "unrecorded": 2,
        "verified": False,
        **ODD,
        "strangers_misanswered": ODD["misanswered"],
    }
    found = record("turns1", orgs=orgs_part(**every))
    assert len(found["broke"]) == len(found["broken"]) == 4


FAILS: dict[str, dict[str, Found]] = {
    "overload": {"overload": overload_part(misanswered=LATE)},
    "orgs": {"orgs": orgs_part(longest_hold_stopped_s=10.0)},
    "answered": {"overload": overload_part(misanswered={**LATE, "late": 0, "unanswered": 1})},
    "a floor of the overload": {"overload": overload_part(successes=5699)},
    "a floor beside B": {
        "orgs": orgs_part(a_statuses={"beside": {"200": 749}, "stopped": {"200": 1}})
    },
}


def as_default(parts: dict[str, Found]) -> dict[str, Found]:
    """The same parts, made by the shipped server."""
    shipped = {"overload": {}, "orgs": {"b_p99_s": AS_SHIPPED}}
    return {
        name: {**part, "turns": said_turns("default", 0), **shipped[name]}
        for name, part in parts.items()
    }


@pytest.mark.parametrize("kind", FAILS)
def test_an_arm_is_behind_where_it_failed_what_the_other_held_each_way_alike(kind: str) -> None:
    ours = trial.reading(1, a_pair(turns1=FAILS[kind]))
    theirs = trial.reading(1, a_pair(default=as_default(FAILS[kind])))
    both = trial.reading(1, a_pair(default=as_default(FAILS[kind]), turns1=FAILS[kind]))
    assert [(x["behind"], x["ahead"]) for x in (ours, theirs, both)] == [
        (True, False),
        (False, True),
        (False, False),
    ]
    assert {x["outcome"] for x in (ours, theirs, both)} == {"held"}  # isolation is read apart


def test_a_pair_that_goes_both_ways_weighs_neither_way() -> None:
    read = trial.reading(
        1, a_pair(default=as_default(FAILS["orgs"]), turns1=FAILS["a floor of the overload"])
    )
    assert (read["behind"], read["ahead"]) == (False, False)


def test_the_floors_are_exact() -> None:
    met = {
        "overload": overload_part(successes=5700),
        "orgs": orgs_part(a_statuses={"beside": {"200": 750}, "stopped": {"200": 1}}),
    }
    assert not trial.reading(1, a_pair(turns1=met))["behind"]


def test_a_missing_report_is_lost_and_is_behind_for_its_arm() -> None:
    whole = a_pair()
    gone = {arm: {arm: whole[arm]} for arm in trial.ARMS}
    assert trial.reading(1, gone["default"])["behind"]
    assert trial.reading(1, gone["turns1"])["ahead"]
    for pair in (*gone.values(), {}):
        assert trial.reading(1, pair)["outcome"] == "lost"


# -- the verdict ---------------------------------------------------------------------------------


KINDS: dict[str, dict[str, Any]] = {
    "held": {},
    "missed": {"turns1": {"orgs": orgs_part(b_p99_s=NOT_ISOLATED)}},
    "spoiled": {"turns1": {"overload": overload_part(sent_per_s=1.0)}},
    "behind": {"turns1": FAILS["overload"]},
    "ahead": {"default": as_default(FAILS["overload"])},
    "refused": {"turns1": {"orgs": refusing_b()}},
    "spoiled and refused": {
        "turns1": {"overload": overload_part(sent_per_s=1.0), "orgs": refusing_b()}
    },
    "broke": {"turns1": {"overload": overload_part(unrecorded=1)}},
    "both broke": {
        "default": as_default({"overload": overload_part(unrecorded=1)}),
        "turns1": {"overload": overload_part(unrecorded=1)},
    },
    "slow alone": {"turns1": b_at(0.200, 0.230)},
    "quiet": {"default": b_at(0.060, 0.050, "default")},
    "slow": {"turns1": {"overload": overload_part(successes=5000)}},
}


def of(**kinds: int) -> list[dict[int, trial.Pair]]:
    """Three dispatches: so many pairs of each kind (its name's spaces as underscores), the rest
    held."""
    named = [kind.replace("_", " ") for kind, count in kinds.items() for _ in range(count)]
    named += ["held"] * (trial.PAIRS - len(named))
    made: list[dict[int, trial.Pair]] = [{}, {}, {}]
    for n, kind in enumerate(named):
        if kind != "lost":
            made[n // 10][n % 10 + 1] = a_pair(n % 10 + 1, **KINDS[kind])
    return made


@pytest.mark.parametrize(
    ("kinds", "said"),
    [
        ({}, "shown"),
        ({"missed": 2}, "shown"),
        ({"missed": 3}, "undecided"),
        ({"missed": 4}, "undecided"),
        ({"missed": 5}, "not shown"),
        ({"missed": 1, "spoiled": 1}, "shown"),
        ({"missed": 1, "spoiled": 1, "lost": 1}, "undecided"),
        ({"spoiled": 30}, "undecided"),
        ({"lost": 30}, "undecided"),
        ({"refused": 1}, "not shown"),
        ({"spoiled_and_refused": 1}, "not shown"),
        ({"broke": 1}, "not shown"),
        ({"both_broke": 1}, "undecided"),
        ({"slow_alone": 2}, "shown"),
        ({"slow_alone": 1, "missed": 2}, "undecided"),
        ({"slow_alone": 5}, "not shown"),
        ({"slow_alone": 30}, "not shown"),
        ({"quiet": 2}, "shown"),
        ({"quiet": 30}, "undecided"),
        ({"behind": 2}, "shown"),
        ({"behind": 3}, "undecided"),
        ({"behind": 5, "ahead": 3}, "shown"),
        ({"behind": 6}, "not shown"),
        ({"behind": 12, "ahead": 3}, "not shown"),
    ],
)
def test_the_verdict(kinds: dict[str, int], said: str) -> None:
    read = trial.verdict(of(**kinds))
    assert read["verdict"] == said, read["why"]
    assert sum(read["counted"].values()) == 30


def test_the_floors_are_read_over_all_the_pairs() -> None:
    """One run 17% down is noise the sum absorbs; a candidate 6% down in every pair is under the
    floor, and one 4% down is not, though any one of its pairs could be."""
    assert trial.verdict(of(slow=1))["verdict"] == "shown"
    for accepted, said in ((5640, "not shown"), (5760, "shown")):
        every = [
            {n: a_pair(n, turns1={"overload": overload_part(successes=accepted)}) for n in pairs_of}
            for pairs_of in [range(1, 11)] * 3
        ]
        read = trial.verdict(every)
        assert read["verdict"] == said and read["useful"]["accepted"]["share"] == accepted / 6000
    beside = {"beside": {"200": 740}, "stopped": {"200": 1}}
    half = [{n: a_pair(n, turns1={"orgs": orgs_part(a_statuses=beside)}) for n in range(1, 11)}] * 3
    read = trial.verdict(half)
    assert read["verdict"] == "not shown" and "under a floor over all the pairs" in read["why"]


def test_it_asks_for_more_until_thirty_pairs_were_made_and_reads_no_more() -> None:
    said = trial.verdict(of(refused=1)[:2])
    assert said["more_pairs_wanted"] and said["verdict"] == "undecided"  # no other stopping
    assert "dispatch again" in said["why"]
    full = trial.verdict([*of(), of(missed=10)[0]])
    assert full["verdict"] == "shown" and full["dispatches_read"] == 3


def test_the_test_against_the_candidate_is_a_fair_coins() -> None:
    """Every pair of two runs, each failing any of the comparisons or a floor, and its arms
    swapped: behind for ahead, and ahead for behind."""
    runs = [dict(x) for n in range(3) for x in itertools.combinations(list(FAILS.items())[:3], n)]
    made = [{name: part for parts in run.values() for name, part in parts.items()} for run in runs]
    for one, two in itertools.product(made, repeat=2):
        read = trial.reading(1, a_pair(default=as_default(one), turns1=two))
        swapped = trial.reading(1, a_pair(default=as_default(two), turns1=one))
        assert (read["behind"], read["ahead"]) == (swapped["ahead"], swapped["behind"])


# -- the reports and the dispatches --------------------------------------------------------------


def keep(
    folder: Path, run_id: int, made: dict[int, trial.Pair], attempt: int = 1, commit: str = "c0ffee"
) -> None:
    for repeat, pair in made.items():
        for arm, found in pair.items():
            of_run = {"run_id": run_id, "attempt": attempt, "repeat": repeat}
            report = {
                "commit": commit,
                "baseline": "tests/baselines/bench_chain_ci.json",
                "parts": {"overload": {}, "orgs": {}},
                trial.PART: {**found, "dispatch": of_run},
            }
            path = folder / str(run_id) / f"org-isolation-{attempt}-{repeat}" / f"{arm}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report))


def test_every_dispatch_is_read_in_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for run_id, made in zip((11, 12, 13), of(missed=1, ahead=1), strict=True):
        keep(tmp_path / "reports", run_id, made)
    summary = tmp_path / "summary.md"
    told = listing(tmp_path, (11, "c0ffee"), (12, "c0ffee"), (13, "c0ffee"), title=trial.TITLE)
    argv = [str(tmp_path / "reports"), "--dispatches", str(told), "--summary", str(summary)]
    assert trial.main(argv) == 0
    said = capsys.readouterr().out
    assert "Organization isolation pairs: shown" in said and said in summary.read_text() + "\n"
    assert "Isolation held by the shipped server in 0 run(s) and with turns in 29" in said
    assert said.count("| held |") == 29 and said.count("| missed |") == 1
    assert (
        "| 40.0 / 40.0 | 400.0 / 49.0 | 10.00 / 1.23 | 1.12 / 1.12 |" in said
        and "0 (0) / 300 (0)" in said
    )


def test_one_dispatch_alone_says_it_is_no_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    keep(tmp_path / "reports", 11, of()[0])
    keep(tmp_path / "reports", 11, {3: of(missed=3)[0][3]}, attempt=2)
    trial.main([str(tmp_path / "reports"), "--this-dispatch"])
    said = capsys.readouterr().out
    assert "this dispatch alone: undecided" in said and "this is no verdict" in said
    assert "not read: attempt 2, run again" in said and "missed |" not in said


def test_the_trial_is_the_commit_and_title_it_was_first_dispatched_at(tmp_path: Path) -> None:
    keep(tmp_path / "reports", 11, of()[0])
    later = listing(tmp_path, (9, "beef"), (11, "c0ffee"), title=trial.TITLE)
    with pytest.raises(SystemExit, match=r"first dispatched at beef0+, .* unless mendari-org"):
        trial.main([str(tmp_path / "reports"), "--dispatches", str(later)])
    others = listing(tmp_path, (11, "c0ffee"), title=cap.TITLE)
    with pytest.raises(SystemExit, match="lists no dispatch titled"):
        trial.main([str(tmp_path / "reports"), "--dispatches", str(others)])
    keep(tmp_path / "reports", 12, of()[1], commit="beef")
    with pytest.raises(SystemExit, match="one commit"):
        trial.reports([tmp_path / "reports"])


MADE = {"commit": "c", "baseline": "b", "parts": {"overload": {}, "orgs": {}}}
OF_RUN = {"run_id": 1, "attempt": 1, "repeat": 1}


@pytest.mark.parametrize(
    ("report", "why"),
    [
        (MADE, "no report of the rule"),  # a judged run of the job
        ({**MADE, cap.PART: {"rule": cap.RULE}}, "no report of the rule"),
        ({**MADE, trial.PART: {"rule": "mendari-org-isolation/0"}}, "no report of the rule"),
        (
            {**MADE, "parts": {"orgs": {}}, trial.PART: {"rule": trial.RULE}},
            "no report of the rule",
        ),
        ({**MADE, trial.PART: {"rule": trial.RULE, "reader": "other"}}, "other code"),
        ({**MADE, trial.PART: {**record("turns1"), "dispatch": None}}, "outside a dispatch"),
        (
            {**MADE, trial.PART: {**record("turns1"), "dispatch": OF_RUN, "arm": "turns2"}},
            "arm 'turns2'",
        ),
        (
            {**MADE, trial.PART: {**record("turns1"), "dispatch": {**OF_RUN, "repeat": 11}}},
            "repeat 11",
        ),
    ],
)
def test_no_other_report_is_read(tmp_path: Path, report: Found, why: str) -> None:
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "one.json").write_text(json.dumps(report))
    with pytest.raises(SystemExit, match=why):
        trial.reports([tmp_path / "reports"])


def test_a_report_given_twice_or_to_another_reader_is_refused(tmp_path: Path) -> None:
    for name in ("a", "b"):
        keep(tmp_path / "reports" / name, 11, {1: a_pair()})
    with pytest.raises(SystemExit, match="given twice"):
        trial.reports([tmp_path / "reports"])
    for reader in (
        cap.reports,
        aa.reports,
        lambda folders: first.reports(folders, pairs.PART, pairs.RULE),
    ):
        with pytest.raises(SystemExit, match="no report of the rule"):
            reader([tmp_path / "reports" / "a"])


def test_a_report_is_read_only_by_the_code_it_was_made_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_by = [Path(x.__file__ or "") for x in (trial, cap, pairs, aa, first)]
    assert list(trial.READER) == read_by
    keep(tmp_path / "reports", 11, {1: a_pair()})
    assert len(trial.reports([tmp_path / "reports"])) == 2
    edited = tmp_path / "org_isolation.py"
    edited.write_bytes(read_by[0].read_bytes().replace(b"MISSED = 5", b"MISSED = 9"))
    assert edited.read_bytes() != read_by[0].read_bytes()
    monkeypatch.setattr(trial, "READER", (edited, *read_by[1:]))
    with pytest.raises(SystemExit, match=r"other code .* at its commit c0ffee"):
        trial.reports([tmp_path / "reports"])


def test_which_arm_is_which_is_in_the_hashed_code() -> None:
    tree = ast.parse(trial.READER[0].read_text())
    (given,) = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "ARMS" for t in node.targets)
    ]
    assert ast.literal_eval(given) == ("default", "turns1")


# -- the driver's mode ---------------------------------------------------------------------------

BOTH = ["--part", "overload", "--part", "orgs"]


@pytest.mark.parametrize(
    "more",
    [
        [],
        ["--part", "orgs"],
        ["--part", "orgs", "--part", "overload"],
        [*BOTH, "--shape", "two"],
        [*BOTH, "--pooler"],
        [*BOTH, "--seconds", "120"],
        [*BOTH, "--factor", "0.5"],
        [*BOTH, "--setting", "MENDARI_TURNS=2"],
        [*BOTH, "--tree", str(ROOT)],
        [*BOTH, "--diagnostics"],
        [*BOTH, "--matched-cap", "cap12"],
    ],
)
def test_the_mode_is_one_fixed_experiment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], more: list[str]
) -> None:
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    monkeypatch.setattr(job, "overload", lambda *_: pytest.fail("it ran"))
    monkeypatch.setattr(job, "orgs", lambda *_: pytest.fail("it ran"))
    with pytest.raises(SystemExit) as stopped:
        job.main([*more, "--org-isolation", "turns1"])
    assert stopped.value.code == 2 and "--org-isolation is" in capsys.readouterr().err.replace(
        "--org-isolation are two", "--org-isolation is"
    )


@pytest.mark.parametrize("arm", trial.ARMS)
def test_an_arm_gives_its_setting_and_judges_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arm: str
) -> None:
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    monkeypatch.setattr(job, "EXTRA_SETTINGS", {})
    monkeypatch.setattr(job, "_commit", lambda _: "unit")
    for name, value in (("GITHUB_RUN_ID", "7"), ("GITHUB_RUN_ATTEMPT", "1"), (trial.REPEAT, "4")):
        monkeypatch.setenv(name, value)
    seen: list[dict[str, str]] = []

    def measured(made: Found) -> Any:
        def part(args: argparse.Namespace, *_: Any) -> Found:
            assert args.org_isolation == arm and args.matched_cap is None and job.paired(args)
            seen.append(dict(job.EXTRA_SETTINGS))
            return {**made, "target": "direct", "shape": "install", "failures": ["a late refusal"]}

        return part

    monkeypatch.setattr(job, "overload", measured(overload_part(arm)))
    monkeypatch.setattr(job, "orgs", measured(orgs_part(arm)))
    saved, summary = tmp_path / "arm.json", tmp_path / "summary.md"
    argv = [*BOTH, "--org-isolation", arm, "--json", str(saved), "--summary", str(summary)]
    assert job.main(argv) == 0
    assert seen == [{**job.TRIAL_SETTINGS, **trial.SETTINGS[arm]}] * 2
    report = json.loads(saved.read_text())
    assert report["failures"] == [] and cap.PART not in report
    for found in report["parts"].values():
        assert found["failures"] == [] and found["unjudged"] == ["a late refusal"]
    found = report[trial.PART]
    assert (found["rule"], found["arm"], found["harness"]) == (trial.RULE, arm, [])
    assert found["dispatch"] == {"run_id": 7, "attempt": 1, "repeat": 4}
    told = summary.read_text()
    assert "**overload** (direct, install): not judged" in told
    assert "org isolation arm (not judged)" in told


def test_the_ordinary_job_reports_its_turns_and_a_pairs_arm_its_slots_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plain, offered = _orgs(monkeypatch, tmp_path, None)
    assert not {"limits", "b_offered"} & set(plain) and plain["turns"] == [None]
    found, schedules = _orgs(monkeypatch, tmp_path, "default")
    assert schedules == offered and found["turns"] == [None]  # that stand-in says none
    assert not job.paired(argparse.Namespace())


# -- the workflow --------------------------------------------------------------------------------


def _workflow() -> dict[Any, Any]:
    loaded = yaml.safe_load((ROOT / ".github/workflows/load.yml").read_text())
    assert isinstance(loaded, dict)
    return loaded


def test_the_pairs_run_by_hand_beside_the_ordinary_job_on_its_site() -> None:
    workflow = _workflow()
    triggers = workflow["on"] if "on" in workflow else workflow[True]
    assert "org_isolation" not in triggers["workflow_call"]["inputs"]
    assert triggers["workflow_dispatch"]["inputs"]["org_isolation"]["default"] is False
    # After the two others' titles, and run by neither's dispatch: no pair is made under a title
    # that is not this trial's.
    assert (
        f"inputs.matched_cap && '{cap.TITLE}' || inputs.org_isolation && '{trial.TITLE}' ||"
        in workflow["run-name"]
    )
    jobs = workflow["jobs"]
    assert "isolation" not in str(jobs["load"])  # the ordinary job is untouched
    runs, verdict = jobs["org-isolation"], jobs["org-isolation-verdict"]
    asked = (
        "github.event_name == 'workflow_dispatch' && inputs.org_isolation"
        " && !inputs.isolation_calibration && !inputs.matched_cap"
    )
    assert runs["if"] == asked and verdict["if"] == f"always() && {asked}"
    assert verdict["needs"] == "org-isolation" and "permissions" not in runs
    assert runs["env"][trial.REPEAT] == "${{ matrix.repeat }}"
    assert runs["strategy"] == {
        "fail-fast": False,
        "matrix": {"repeat": list(range(1, trial.PAIRS_A_DISPATCH + 1))},
    }
    # The matched cap trial's job but for its names: the same checkout, database, processors.
    of_cap = json.dumps(jobs["matched-cap"]["steps"])
    for old, new in (
        ("MENDARI_MATCHED_CAP_REPEAT", trial.REPEAT),
        ("the shipped slots first, even ones 12", "the shipped server first, even ones turns"),
        ("matched_cap", "org_isolation"),
        ("matched-cap", "org-isolation"),
        ("cap12", "turns1"),
    ):
        of_cap = of_cap.replace(old, new)
    assert json.loads(of_cap) == runs["steps"]
    script = " ".join(step.get("run", "") for step in runs["steps"])
    assert 'arms="default turns1"; else arms="turns1 default"' in script
    assert '--part overload --part orgs --org-isolation "$arm"' in script
    assert "org_isolation org-isolation-reports --this-dispatch" in verdict["steps"][-1]["run"]
    (fetched,) = [step for step in verdict["steps"] if "download-artifact" in step.get("uses", "")]
    assert fetched["with"]["pattern"] == "org-isolation-*"
    kept = [
        (name, step["with"]["name"])
        for name, each in jobs.items()
        for step in each["steps"]
        if "upload-artifact" in step.get("uses", "")
    ]
    assert [name for name, artifact in kept if artifact.startswith("org-isolation-")] == [
        "org-isolation"
    ]
