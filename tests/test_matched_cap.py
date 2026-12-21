# SPDX-License-Identifier: Apache-2.0
"""The matched cap trial (`tests/support/matched_cap.py`): what one arm's run records, how a pair
of the shipped slots and of `MENDARI_MAX_DECISIONS=12` reads, the verdict over thirty pairs, the
reader that refuses every other report, the driver's mode and the workflow that makes the pairs.
Every figure here is written, none timed; the rule is held before any run."""

from __future__ import annotations

import argparse
import itertools
import json
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest
import yaml

from mendari import settings
from tests.support import isolation_calibration as aa
from tests.support import late_refusal as first
from tests.support import late_refusal_pairs as pairs
from tests.support import load_job as job
from tests.support import load_server
from tests.support import matched_cap as cap
from tests.support.load_job import ROOT, Answer

Found = dict[str, Any]


@pytest.fixture(autouse=True)
def _bounds_as_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """The job's bounds as written, even under coverage's tracer: these tests judge figures."""
    monkeypatch.setattr(job, "time_bound", lambda seconds: seconds)


BUDGET = {
    "per_process": 11,
    "total": 11,
    "direct": 1,
    "pools": {"readers": 4, "writers": 2, "counters": 2, "unchained": 2},
}
CONNECTIONS = {
    "budget": BUDGET,
    "most_by_process": [8],
    "most_by_pool": [{"mendari-engine-readers": 4, "direct": 1}],
    "pooler": None,
}
OFFERED = {"offered_per_s": 13.4, "sent_per_s": 13.4, "client_lag_p99_ms": 1.0}


def overload_part(arm: str = "default", **changed: Any) -> Found:
    probe = {"count": 240, "p99_s": 0.2, "failed": 0, "why": []}
    found: Found = {
        "capacity": 134.1,
        "misanswered": {
            "count": 0,
            "examples": [],
            "late": 0,
            "latest_ms": 0.0,
            "neither": 0,
            "unanswered": 0,
        },
        "probes": {name: dict(probe) for name in ("live", "queue", "hold", "lift")},
        "unrecorded": 0,
        "verified": True,
        "successes": 6000,
        "served_per_s": 100.0,
        "latency_shed": {"count": 9000, "p50_ms": 5.0, "p99_ms": 40.0},
        "offered_per_s": 268.2,
        "sent_per_s": 268.0,
        "client_lag_p99_ms": 2.0,
        "counter": {"sessions_by_process": [500], "holds_by_process": [100]},
        "connections": CONNECTIONS,
        "limits": [cap.LIMITS[arm]],
    }
    return {**found, **changed}


def orgs_part(arm: str = "default", **changed: Any) -> Found:
    found: Found = {
        "b_p99_s": {"alone": 0.040, "strangers": 0.045, "beside": 0.047, "stopped": 0.050},
        "b_statuses": {phase: {"200": 200} for phase in job.PHASES},
        "strangers_misanswered": {
            "count": 0,
            "examples": [],
            "late": 0,
            "neither": 0,
            "unanswered": 0,
        },
        "longest_hold_stopped_s": 0.03,
        "a_recorded_stopped": 500,
        "a_offered": {"offered_per_s": 153.3, "sent_per_s": 153.0, "client_lag_p99_ms": 3.0},
        "a_statuses": {"beside": {"200": 1500, "503": 800}, "stopped": {"200": 1400}},
        "phase_s": 15.0,
        "b_offered": {phase: dict(OFFERED) for phase in job.PHASES},
        "misanswered": {"count": 0, "examples": [], "late": 0, "neither": 0, "unanswered": 0},
        "unrecorded": 0,
        "verified": True,
        "connections": CONNECTIONS,
        "limits": [cap.LIMITS[arm]],
    }
    return {**found, **changed}


def record(
    arm: str, started: float, overload: Found | None = None, orgs: Found | None = None
) -> Found:
    parts = {"overload": overload or overload_part(arm), "orgs": orgs or orgs_part(arm)}
    found = cap.run_found(parts, arm, started)
    return {**found, "processor": "unit"}


def a_pair(repeat: int = 1, default: Found | None = None, cap12: Found | None = None) -> cap.Pair:
    """A pair in its repeat's order, each arm as given or as one that held everything."""
    first_arm, _ = cap.order(repeat)
    started = {arm: 1.0 if arm == first_arm else 2.0 for arm in cap.ARMS}
    return {
        "default": default or record("default", started["default"]),
        "cap12": cap12 or record("cap12", started["cap12"]),
    }


def arm_at(repeat: int, arm: str) -> float:
    return 1.0 if cap.order(repeat)[0] == arm else 2.0


def cap_with(repeat: int = 1, **parts: Found) -> Found:
    return record("cap12", arm_at(repeat, "cap12"), parts.get("overload"), parts.get("orgs"))


def default_with(repeat: int = 1, **parts: Found) -> Found:
    return record("default", arm_at(repeat, "default"), parts.get("overload"), parts.get("orgs"))


ISOLATED = orgs_part(b_p99_s={"alone": 0.040, "strangers": 0.04, "beside": 0.047, "stopped": 0.05})
NOT_ISOLATED = orgs_part(
    b_p99_s={"alone": 0.040, "strangers": 0.04, "beside": 0.090, "stopped": 0.1}
)
LATE = {
    "count": 40,
    "examples": ["503 in 130 ms"],
    "late": 40,
    "latest_ms": 130.0,
    "neither": 0,
    "unanswered": 0,
}


# -- the rule's constants: the job's own checks, an arm's settings, never a looser margin ------


def test_the_rule_reads_the_jobs_own_checks_and_margin() -> None:
    assert (job.ORG_MARGIN, job.SHED_S, job.PROBE_S) == (0.20, 0.100, 0.500)
    assert not any("MARGIN" in name or name.endswith("_S") for name in vars(cap))
    assert cap.RULE == "mendari-matched-cap/1" and cap.RULE in cap.TITLE
    assert cap.ARMS == job.MATCHED_CAP_ARMS == ("default", "cap12")
    assert cap.COMPARISONS == ("overload", "orgs", "isolation", "answered")
    assert (cap.PAIRS, cap.PAIRS_A_DISPATCH) == (30, 10)
    assert [str(cap.USEFUL_OVERLOAD), str(cap.USEFUL_BESIDE)] == ["19/20", "4/5"]
    assert pairs.CHANCE == 0.025


def test_the_arms_differ_in_one_setting_and_say_what_it_gives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default arm gives the servers nothing; 12 only `MENDARI_MAX_DECISIONS`, its share left
    to follow. What each must report is what the settings make of it."""
    assert cap.SETTINGS == {"default": {}, "cap12": {"MENDARI_MAX_DECISIONS": "12"}}
    for name in ("MENDARI_THREADS", "MENDARI_MAX_DECISIONS", "MENDARI_MAX_DECISIONS_PER_ORG"):
        monkeypatch.delenv(name, raising=False)
    for arm, given in cap.SETTINGS.items():
        with monkeypatch.context() as each:
            for name, value in given.items():
                each.setenv(name, value)
            assert load_server._limits() == cap.LIMITS[arm]
    assert settings.DEFAULT_MAX_DECISIONS == 32  # the trial changes no default


def test_a_verdict_changes_no_check_of_the_job() -> None:
    assert "isolation" in job.NOT_YET_HELD  # the owner's decision, not the trial's
    assert job.isolation({"b_p99_s": {"alone": 0.1, "beside": 0.13}})


@pytest.mark.parametrize(
    ("count", "of", "said"),
    [
        (6, 6, True),
        (5, 6, False),
        (9, 10, True),
        (8, 10, False),
        (12, 15, True),
        (11, 15, False),
        (21, 30, True),
        (20, 30, False),
        (0, 0, False),
    ],
)
def test_a_count_shows_something_by_the_exact_binomial(count: int, of: int, said: bool) -> None:
    assert cap.shown(count, of) is said


# -- what one arm's run records ------------------------------------------------------------------


def test_an_arm_that_held_everything_records_each_comparison_held() -> None:
    found = record("cap12", 1.0)
    assert found["rule"] == cap.RULE and found["arm"] == "cap12"
    assert found["harness"] == [] and found["broken"] == []
    assert found["failed"] == {"overload": [], "orgs": [], "isolation": [], "answered": []}
    assert (found["accepted"], found["a_beside"], found["late"]) == (6000, 1500, 0)


def test_each_comparison_is_the_jobs_reading() -> None:
    late = record("default", 1.0, overload_part(misanswered=LATE))
    assert late["failed"]["overload"] and not late["failed"]["orgs"]
    slow_queue = overload_part(
        probes={
            name: {"count": 240, "p99_s": 0.6 if name == "queue" else 0.2, "failed": 0, "why": []}
            for name in ("live", "queue", "hold", "lift")
        }
    )
    assert record("default", 1.0, slow_queue)["failed"]["overload"]
    # A refusal of B is a p99 never served (`p99_answered`): it fails both.
    refused = orgs_part(
        b_statuses={**orgs_part()["b_statuses"], "beside": {"200": 199, "503": 1}},
        b_p99_s={**orgs_part()["b_p99_s"], "beside": float("inf")},
    )
    both = record("default", 1.0, orgs=refused)["failed"]
    assert both["orgs"] and both["isolation"]
    over = record("default", 1.0, orgs=NOT_ISOLATED)["failed"]
    assert over["isolation"] and not over["orgs"]
    # 1.20 exactly holds, as the job's inclusive threshold does.
    edge = orgs_part(b_p99_s={"alone": 0.1, "strangers": 0.1, "beside": 0.12, "stopped": 0.12})
    assert record("default", 1.0, orgs=edge)["failed"]["isolation"] == []


def test_what_the_harness_failed_is_no_arms_failure() -> None:
    behind = record(
        "cap12",
        1.0,
        overload_part("cap12", sent_per_s=200.0),
        orgs_part(
            "cap12", a_offered={"offered_per_s": 153.3, "sent_per_s": 100.0, "client_lag_p99_ms": 3}
        ),
    )
    assert len(behind["harness"]) == 2
    assert behind["failed"] == {"overload": [], "orgs": [], "isolation": [], "answered": []}
    b_lagged = orgs_part(
        "cap12",
        b_offered={**orgs_part()["b_offered"], "alone": {**OFFERED, "client_lag_p99_ms": 80.0}},
    )
    assert record("cap12", 1.0, orgs=b_lagged)["harness"]
    untimed = overload_part("cap12", counter={"sessions_by_process": [0], "holds_by_process": [0]})
    assert record("cap12", 1.0, untimed)["harness"]
    nothing_refused = overload_part("cap12", latency_shed={"count": 0})
    assert "no overload" in record("cap12", 1.0, nothing_refused)["harness"][0]


@pytest.mark.parametrize(
    "limits",
    [[cap.LIMITS["default"]], [], [None], [cap.LIMITS["cap12"], cap.LIMITS["default"]]],
)
def test_a_server_that_ran_with_other_slots_than_its_arms_spoils_the_run(limits: list[Any]) -> None:
    found = record("cap12", 1.0, overload_part("cap12", limits=limits))
    assert any("not the cap12 arm's" in each for each in found["harness"])


def test_what_was_broken_is_named_apart() -> None:
    wrong = {**orgs_part()["misanswered"], "count": 1, "neither": 1}
    found = record(
        "cap12",
        1.0,
        overload_part("cap12", unrecorded=2),
        orgs_part("cap12", misanswered=wrong, verified=False),
    )
    assert found["broken"] == [
        "overload: 2 decision(s) answered and not recorded",
        "orgs: the chain does not verify",
        "orgs: 1 answer(s) neither expected nor a refusal with Retry-After",
    ]
    stranger = {"count": 1, "examples": [], "late": 0, "neither": 1, "unanswered": 0}
    assert record("cap12", 1.0, orgs=orgs_part("cap12", strangers_misanswered=stranger))["broken"]
    assert record("cap12", 1.0, overload_part("cap12", misanswered=LATE))["broken"] == []


# -- what one pair shows -------------------------------------------------------------------------


def test_a_pair_where_both_held_the_same_is_alike() -> None:
    read = cap.reading(1, a_pair())
    assert (read["outcome"], read["useful"]) == ("alike", True)


def test_12_holding_what_32_did_not_is_better() -> None:
    read = cap.reading(1, a_pair(default=default_with(orgs=NOT_ISOLATED)))
    assert read["outcome"] == "better" and "isolation" in read["why"]
    late = default_with(overload=overload_part(misanswered=LATE))
    assert cap.reading(1, a_pair(default=late))["outcome"] == "better"


def test_12_failing_what_32_held_is_worse_whatever_it_gained() -> None:
    lost = cap_with(orgs=orgs_part("cap12", b_p99_s=NOT_ISOLATED["b_p99_s"]))
    assert cap.reading(1, a_pair(cap12=lost))["outcome"] == "worse"
    # A trade: 12 held isolation and missed the overload's 100 ms, 32 the other way round.
    traded = cap.reading(
        1,
        a_pair(
            default=default_with(orgs=NOT_ISOLATED),
            cap12=cap_with(overload=overload_part("cap12", misanswered=LATE)),
        ),
    )
    assert traded["outcome"] == "worse" and "overload" in traded["why"]


@pytest.mark.parametrize(
    ("accepted", "beside", "useful"),
    [(5700, 1200, True), (5699, 1500, False), (6000, 1199, False), (7000, 2000, True)],
)
def test_useful_throughput_is_both_floors_of_the_pairs_own_default(
    accepted: int, beside: int, useful: bool
) -> None:
    """95% of what 32 accepted in the overload, 80% of what A had accepted beside B: exact."""
    a_statuses = {"beside": {"200": beside}, "stopped": {"200": 1}}
    better = cap_with(
        overload=overload_part("cap12", successes=accepted),
        orgs=orgs_part("cap12", a_statuses=a_statuses),
    )
    read = cap.reading(1, a_pair(default=default_with(orgs=NOT_ISOLATED), cap12=better))
    assert read["useful"] is useful
    assert read["outcome"] == ("better" if useful else "worse")


def test_the_order_alternates_by_repeat_and_a_pair_out_of_it_is_spoiled() -> None:
    assert cap.order(1) == ("default", "cap12") and cap.order(2) == ("cap12", "default")
    assert cap.reading(2, a_pair(2))["outcome"] == "alike"
    swapped = cap.reading(2, a_pair(1))
    assert swapped["outcome"] == "spoiled" and "order" in swapped["why"]


def test_two_processors_or_a_harness_failure_spoil_a_pair() -> None:
    elsewhere = {**cap_with(), "processor": "another"}
    assert "two processors" in cap.reading(1, a_pair(cap12=elsewhere))["why"]
    behind = default_with(overload=overload_part(sent_per_s=100.0))
    read = cap.reading(1, a_pair(default=behind))
    assert read["outcome"] == "spoiled" and "default" in read["why"]


def test_a_missing_report_is_lost_and_counts_against_12_only_when_it_is_12s() -> None:
    gone = cap.reading(1, {"default": default_with()})
    assert (gone["outcome"], gone["ended"]) == ("lost", True)
    other = cap.reading(1, {"cap12": cap_with()})
    assert (other["outcome"], other["ended"]) == ("lost", False)
    assert cap.reading(1, {})["outcome"] == "lost" and not cap.reading(1, {})["ended"]


def test_what_12_broke_is_counted_even_in_a_spoiled_pair() -> None:
    broken = {**cap_with(overload=overload_part("cap12", unrecorded=1)), "processor": "another"}
    read = cap.reading(1, a_pair(cap12=broken))
    assert read["outcome"] == "spoiled" and read["broke"]
    both = default_with(overload=overload_part(unrecorded=1))
    assert not cap.reading(
        1, a_pair(default=both, cap12=cap_with(overload=overload_part("cap12", unrecorded=1)))
    )["broke"]


# -- what all pairs show -------------------------------------------------------------------------


def made_as(kind: str, repeat: int) -> cap.Pair:
    """A pair of this kind in its repeat's order, `lost` for one with no report."""
    if kind == "better":
        return a_pair(repeat, default=default_with(repeat, orgs=NOT_ISOLATED))
    if kind == "worse":
        unisolated = orgs_part("cap12", b_p99_s=NOT_ISOLATED["b_p99_s"])
        return a_pair(repeat, cap12=cap_with(repeat, orgs=unisolated))
    return {} if kind == "lost" else a_pair(repeat)


def dispatch(*kinds: str) -> dict[int, cap.Pair]:
    """One dispatch's pairs by repeat, those not named alike."""
    named = [*kinds, *["alike"] * (cap.PAIRS_A_DISPATCH - len(kinds))]
    return {repeat: pair for repeat, kind in enumerate(named, 1) if (pair := made_as(kind, repeat))}


def of(better: int = 0, worse: int = 0, lost: int = 0) -> list[dict[int, cap.Pair]]:
    """Three dispatches: so many better, worse and lost pairs, the rest alike."""
    kinds = ["better"] * better + ["worse"] * worse + ["lost"] * lost
    kinds += ["alike"] * (cap.PAIRS - len(kinds))
    return [dispatch(*kinds[n : n + 10]) for n in range(0, cap.PAIRS, 10)]


@pytest.mark.parametrize(
    ("made", "said"),
    [
        (of(), "undecided"),
        (of(better=6), "shown"),
        (of(better=5), "undecided"),
        (of(better=9, worse=1), "shown"),
        (of(better=8, worse=2), "undecided"),
        (of(worse=6), "not shown"),
        (of(better=1, worse=8), "not shown"),
        # A lost or spoiled pair counts against `shown`: 6 of 7 is not shown.
        (of(better=6, lost=1), "undecided"),
    ],
)
def test_the_verdict(made: list[dict[int, cap.Pair]], said: str) -> None:
    assert cap.verdict(made)["verdict"] == said


def test_12_ended_in_an_error_counts_as_worse() -> None:
    gone = [{"default": default_with(n)} for n in range(1, 7)]
    made = of()
    made[0] = {**made[0], **dict(enumerate(gone, 1))}
    said = cap.verdict(made)
    assert said["ended"] == 6 and said["verdict"] == "not shown"


def test_one_break_by_12_alone_is_not_shown_whatever_else() -> None:
    made = of(better=12)
    made[2][10] = a_pair(10, cap12=cap_with(10, overload=overload_part("cap12", unrecorded=1)))
    said = cap.verdict(made)
    assert said["broke"] == 1 and said["verdict"] == "not shown"


def test_useful_throughput_is_read_in_each_pair() -> None:
    """A pair under a floor is worse, whatever 12 held: so `shown` needs most pairs that differ
    useful, and pairs under it in most of those are `not shown`."""
    made = of(better=6)
    for repeat in range(1, 7):
        slower = overload_part("cap12", successes=5000)
        made[2][repeat] = a_pair(repeat, cap12=cap_with(repeat, overload=slower))
    said = cap.verdict(made)
    assert (said["counted"]["worse"], said["useful"]) == (6, 24)
    assert said["verdict"] == "undecided"
    assert cap.verdict([made[2], made[2], made[2]])["verdict"] == "not shown"


def test_it_asks_for_more_until_thirty_pairs_were_made_and_reads_no_more() -> None:
    said = cap.verdict(of(better=20)[:2])
    assert said["more_pairs_wanted"] and said["verdict"] == "undecided"
    assert "dispatch again" in said["why"]
    full = cap.verdict([*of(better=6), dispatch(*["worse"] * 10)])
    assert full["verdict"] == "shown" and full["dispatches_read"] == 3


def test_the_verdict_names_no_margin_of_its_own() -> None:
    said = cap.verdict(of(better=6))
    assert not any("margin" in key for key in said)
    assert said["counted"] == {"better": 6, "alike": 24}


# -- the reports and the dispatches --------------------------------------------------------------


def keep(
    folder: Path, run_id: int, made: dict[int, cap.Pair], attempt: int = 1, commit: str = "c0ffee"
) -> None:
    for repeat, pair in made.items():
        for arm, found in pair.items():
            of_run = {"run_id": run_id, "attempt": attempt, "repeat": repeat}
            report = {
                "commit": commit,
                "baseline": "tests/baselines/bench_chain_ci.json",
                "parts": {"overload": {}, "orgs": {}},
                cap.PART: {**found, "dispatch": of_run},
            }
            path = folder / str(run_id) / f"matched-cap-{attempt}-{repeat}" / f"{arm}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report))


def listing(folder: Path, *made: tuple[int, str], title: str = cap.TITLE) -> Path:
    path = folder / "dispatches.json"
    listed = [
        {
            "databaseId": run_id,
            "displayTitle": title,
            "event": "workflow_dispatch",
            "headSha": commit + "0" * (40 - len(commit)),
            "number": n,
            "status": "completed",
        }
        for n, (run_id, commit) in enumerate(made, 1)
    ]
    path.write_text(json.dumps(listed))
    return path


def test_every_dispatch_is_read_in_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for run_id, made in zip((11, 12, 13), of(better=6), strict=True):
        keep(tmp_path / "reports", run_id, made)
    summary = tmp_path / "summary.md"
    told = listing(tmp_path, (11, "c0ffee"), (12, "c0ffee"), (13, "c0ffee"))
    argv = [str(tmp_path / "reports"), "--dispatches", str(told), "--summary", str(summary)]
    assert cap.main(argv) == 0
    said = capsys.readouterr().out
    assert "Matched cap pairs: shown" in said and said in summary.read_text() + "\n"
    assert "Isolation held by 32 in 24 run(s) and by 12 in 30" in said
    assert said.count("| better |") == 6 and said.count("| alike |") == 24


def test_a_dispatch_whose_reports_are_not_given_is_ten_lost_pairs(tmp_path: Path) -> None:
    for run_id, made in zip((11, 12), of(better=6)[:2], strict=True):
        keep(tmp_path / "reports", run_id, made)
    given = cap.reports([tmp_path / "reports"])
    told = listing(tmp_path, (11, "c0ffee"), (12, "c0ffee"), (13, "c0ffee"))
    made_ids, _ = aa.dispatches(told, given, cap.TITLE, cap.RULE)
    said = cap.verdict(cap.by_dispatch(given, made_ids))
    assert said["counted"]["lost"] == 10 and said["verdict"] == "undecided"


def test_a_repeat_run_again_is_not_read(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    keep(tmp_path / "reports", 11, dispatch())
    keep(tmp_path / "reports", 11, {3: dispatch("better")[1]}, attempt=2)
    given = cap.reports([tmp_path / "reports"])
    (made,) = cap.by_dispatch(given, [11])
    assert cap.reading(3, made[3])["outcome"] == "alike"
    cap.main([str(tmp_path / "reports"), "--this-dispatch"])
    said = capsys.readouterr().out
    assert "not read: attempt 2, a repeat run again" in said and "this dispatch alone" in said


def test_the_trial_is_the_commit_it_was_first_dispatched_at(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    keep(tmp_path / "reports", 11, dispatch())
    later = listing(tmp_path, (9, "beef"), (11, "c0ffee"))
    with pytest.raises(SystemExit, match=r"first dispatched at beef0+, .* unless mendari-matched"):
        cap.main([str(tmp_path / "reports"), "--dispatches", str(later)])
    keep(tmp_path / "reports", 12, dispatch(), commit="beef")
    with pytest.raises(SystemExit, match="one commit"):
        cap.reports([tmp_path / "reports"])
    capsys.readouterr()


def test_dispatches_at_a_second_commit_are_named_and_not_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    keep(tmp_path / "reports", 11, dispatch())
    told = listing(tmp_path, (11, "c0ffee"), (12, "beef"))
    cap.main([str(tmp_path / "reports"), "--dispatches", str(told)])
    said = capsys.readouterr().out
    assert "Not read, dispatches of it at other commits: 2." in said
    assert "10 of the 30 pairs made: dispatch again" in said


def test_another_trials_title_is_not_this_trials(tmp_path: Path) -> None:
    keep(tmp_path / "reports", 11, dispatch())
    given = cap.reports([tmp_path / "reports"])
    with pytest.raises(SystemExit, match="lists no dispatch titled"):
        aa.dispatches(listing(tmp_path, (11, "c0ffee"), title=aa.TITLE), given, cap.TITLE, cap.RULE)


def _report(path: Path, report: Found) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report))


@pytest.mark.parametrize(
    "report",
    [
        # A judged run of the job, the A/A calibration's run, a late refusal run, another rule.
        {"commit": "c", "baseline": "b", "parts": {"overload": {}, "orgs": {}}},
        {"commit": "c", "baseline": "b", "parts": {"orgs": {aa.PART: {"rule": aa.RULE}}}},
        {"commit": "c", "baseline": "b", "parts": {"overload": {"late_refusal_runs": {}}}},
        {
            "commit": "c",
            "baseline": "b",
            "parts": {"overload": {}, "orgs": {}},
            cap.PART: {"rule": "mendari-matched-cap/0"},
        },
        # One part alone is no arm of a pair.
        {"commit": "c", "baseline": "b", "parts": {"overload": {}}, cap.PART: {"rule": cap.RULE}},
    ],
)
def test_no_other_report_is_read(tmp_path: Path, report: Found) -> None:
    _report(tmp_path / "reports" / "other.json", report)
    with pytest.raises(SystemExit, match="no report of the rule"):
        cap.reports([tmp_path / "reports"])


def test_a_report_made_outside_a_dispatch_or_of_no_arm_is_refused(tmp_path: Path) -> None:
    made = {"commit": "c", "baseline": "b", "parts": {"overload": {}, "orgs": {}}}
    _report(tmp_path / "a" / "x.json", {**made, cap.PART: {**cap_with(), "dispatch": None}})
    with pytest.raises(SystemExit, match="outside a dispatch"):
        cap.reports([tmp_path / "a"])
    of_run = {"run_id": 1, "attempt": 1, "repeat": 1}
    _report(
        tmp_path / "b" / "x.json",
        {**made, cap.PART: {**cap_with(), "dispatch": of_run, "arm": "cap8"}},
    )
    with pytest.raises(SystemExit, match="arm 'cap8'"):
        cap.reports([tmp_path / "b"])
    _report(
        tmp_path / "c" / "x.json",
        {**made, cap.PART: {**cap_with(), "dispatch": {**of_run, "repeat": 11}}},
    )
    with pytest.raises(SystemExit, match="repeat 11"):
        cap.reports([tmp_path / "c"])


def test_this_trials_reports_are_read_by_no_other_reader(tmp_path: Path) -> None:
    keep(tmp_path / "reports", 11, dispatch())
    for reader in (aa.reports, lambda folders: first.reports(folders, pairs.PART, pairs.RULE)):
        with pytest.raises(SystemExit, match="no report of the rule"):
            reader([tmp_path / "reports"])


# -- the driver's mode ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "more",
    [
        [],
        ["--part", "overload"],
        ["--part", "orgs"],
        ["--part", "orgs", "--part", "overload"],
        ["--part", "overload", "--part", "orgs", "--shape", "two"],
        ["--part", "overload", "--part", "orgs", "--pooler"],
        ["--part", "overload", "--part", "orgs", "--seconds", "120"],
        ["--part", "overload", "--part", "orgs", "--factor", "0.5"],
        ["--part", "overload", "--part", "orgs", "--setting", "MENDARI_MAX_DECISIONS=8"],
        ["--part", "overload", "--part", "orgs", "--tree", str(ROOT)],
        ["--part", "overload", "--part", "orgs", "--diagnostics"],
    ],
)
def test_the_mode_is_one_fixed_experiment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], more: list[str]
) -> None:
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    monkeypatch.setattr(job, "overload", lambda *_: pytest.fail("it ran"))
    monkeypatch.setattr(job, "orgs", lambda *_: pytest.fail("it ran"))
    with pytest.raises(SystemExit) as stopped:
        job.main([*more, "--matched-cap", "cap12"])
    assert stopped.value.code == 2 and "--matched-cap" in capsys.readouterr().err


def test_an_unknown_arm_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    with pytest.raises(SystemExit):
        job.main(["--part", "overload", "--part", "orgs", "--matched-cap", "cap8"])


@pytest.mark.parametrize("arm", cap.ARMS)
def test_an_arm_gives_its_setting_and_judges_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arm: str
) -> None:
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    monkeypatch.setattr(job, "EXTRA_SETTINGS", {})
    monkeypatch.setattr(job, "_commit", lambda _: "unit")
    seen: list[dict[str, str]] = []

    def measured(name: str) -> Any:
        def part(args: argparse.Namespace, *_: Any) -> Found:
            assert args.matched_cap == arm
            seen.append(dict(job.EXTRA_SETTINGS))
            made = overload_part(arm) if name == "overload" else orgs_part(arm)
            return {**made, "target": "direct", "shape": "install", "failures": ["a late refusal"]}

        return part

    monkeypatch.setattr(job, "overload", measured("overload"))
    monkeypatch.setattr(job, "orgs", measured("orgs"))
    saved, summary = tmp_path / "arm.json", tmp_path / "summary.md"
    argv = ["--part", "overload", "--part", "orgs", "--matched-cap", arm]
    assert job.main([*argv, "--json", str(saved), "--summary", str(summary)]) == 0
    assert seen == [{**job.TRIAL_SETTINGS, **cap.SETTINGS[arm]}] * 2
    report = json.loads(saved.read_text())
    assert report["failures"] == []
    for found in report["parts"].values():
        assert found["failures"] == [] and found["unjudged"] == ["a late refusal"]
    found = report[cap.PART]
    assert found["rule"] == cap.RULE and found["arm"] == arm and found["harness"] == []
    assert found["dispatch"] is None  # made outside a dispatch: the reader refuses it
    told = summary.read_text()
    assert "**overload** (direct, install): not judged" in told and "matched cap arm" in told


def test_a_dispatch_names_its_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (("GITHUB_RUN_ID", "7"), ("GITHUB_RUN_ATTEMPT", "1"), (cap.REPEAT, "4")):
        monkeypatch.setenv(name, value)
    assert record("default", 1.0)["dispatch"] == {"run_id": 7, "attempt": 1, "repeat": 4}


def _orgs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arm: str | None
) -> tuple[Found, dict[str, list[tuple[float, float]]]]:
    """The orgs part over stand-ins for its processes: each stream answers every request it is
    due to send in 40 ms, each server says the limits of `arm`, and what each was asked to offer
    is kept."""
    schedules: dict[str, list[tuple[float, float]]] = {}
    clock = [0.0]

    class Offered:
        def __init__(self, ports: Any, key: str, org: str, schedule: Any, ends: float, **_: Any):
            schedules[org] = list(schedule)
            self.answers = [
                Answer(org, due, due, 0.04, 401 if org == job.STRANGERS else 200, decision=None)
                for due in job.due_times(schedule, ends)
            ]

        def collect(self) -> list[Answer]:
            return self.answers

        def between(self, start: float, end: float) -> list[Answer]:
            return [each for each in self.answers if start <= each.sent < end]

    def take() -> list[Found]:
        return [
            {
                "sessions": {"queued": [], "held": []},
                "connections": {"most_total": 1, "most": {}, "pools": {}},
                "lock_waits_apart": True,
                "limits": cap.LIMITS[arm or "default"],
            }
        ]

    def until(instant: float) -> None:
        clock[0] = max(clock[0], instant)

    run = argparse.Namespace(ports=[1], admin="", env={}, take=take, stop_confirmed=False)
    stand_ins: dict[str, Any] = {
        "world": lambda *_: nullcontext(run),
        "servers": lambda *_: nullcontext(run),
        "run_in_tree": lambda *_: {"ok": True, "keys": {job.ORG_A: "a", job.ORG_B: "b"}},
        "recorded_ids": lambda _: set(),
        "unrecorded": lambda *_: 0,
        "Offer": Offered,
        "sleep_until": until,
        "stopped_writer": lambda _: nullcontext(0.1),
        "pooler_watch": lambda *_: None,
        "time": argparse.Namespace(perf_counter=lambda: clock[0]),
    }
    for name, stand_in in stand_ins.items():
        monkeypatch.setattr(job, name, stand_in)
    args = argparse.Namespace(
        tree=ROOT, shape="install", database_url="", seconds=60.0, factor=1.0, matched_cap=arm
    )
    baseline = json.loads(job.CI_BASELINE.read_text())
    return job.orgs(args, baseline, "direct", "", tmp_path), schedules


def test_the_offers_are_the_jobs_in_both_arms_and_each_phase_of_b_is_counted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plain, offered = _orgs(monkeypatch, tmp_path, None)
    assert "limits" not in plain and "b_offered" not in plain
    assert "turns" in plain  # the ordinary job says the decisions at work its server ran
    for arm in cap.ARMS:
        found, schedules = _orgs(monkeypatch, tmp_path, arm)
        assert schedules == offered  # A, B and the strangers offered alike, whatever the slots
        assert found["limits"] == [cap.LIMITS[arm]]
        assert set(found["b_offered"]) == set(job.PHASES)
        assert all(not job.judge_offered("B", each) for each in found["b_offered"].values())


def test_misanswered_counts_wrong_answers_apart_from_late_refusals() -> None:
    late, bare, ok = (
        Answer("o", 0, 0, 0.13, 503, "1"),
        Answer("o", 0, 0, 0.01, 503),
        Answer("o", 0, 0, 0.01, 200),
    )
    said = job.misanswered_summary([ok] * 10 + [late, bare])
    assert (said["late"], said["neither"]) == (1, 1)
    assert job.misanswered_summary([Answer("s", 0, 0, 0.01, 401)], expected=401)["neither"] == 0


# -- the workflow --------------------------------------------------------------------------------


def _workflow() -> dict[Any, Any]:
    loaded = yaml.safe_load((ROOT / ".github/workflows/load.yml").read_text())
    assert isinstance(loaded, dict)
    return loaded


def test_the_pairs_run_by_hand_beside_the_ordinary_job_on_its_site() -> None:
    workflow = _workflow()
    triggers = workflow["on"] if "on" in workflow else workflow[True]
    assert "matched_cap" not in triggers["workflow_call"]["inputs"]
    assert triggers["workflow_dispatch"]["inputs"]["matched_cap"]["default"] is False
    # The calibration's title first, as it was: a dispatch of both is the calibration's, titled
    # and run as it, and no pair of this trial's (it runs none, and is listed under no title of it).
    assert (
        f"(inputs.isolation_calibration && '{aa.TITLE}' || inputs.matched_cap && '{cap.TITLE}' ||"
        in workflow["run-name"]
    )
    jobs = workflow["jobs"]
    assert "matched" not in str(jobs["load"])  # the ordinary job is untouched
    runs, verdict = jobs["matched-cap"], jobs["matched-cap-verdict"]
    asked = (
        "github.event_name == 'workflow_dispatch' && inputs.matched_cap"
        " && !inputs.isolation_calibration"
    )
    assert runs["if"] == asked and verdict["if"] == f"always() && {asked}"
    assert verdict["needs"] == "matched-cap" and "permissions" not in runs
    assert runs["env"][cap.REPEAT] == "${{ matrix.repeat }}"
    assert runs["strategy"] == {
        "fail-fast": False,
        "matrix": {"repeat": list(range(1, cap.PAIRS_A_DISPATCH + 1))},
    }
    load = jobs["load"]["steps"]
    (at,) = [i for i, step in enumerate(load) if "--part overload" in step.get("run", "")]
    assert runs["steps"][:at] == load[:at]  # the same checkout, database and install
    script = runs["steps"][at]["run"]
    bound = load[at]["run"]
    for line in bound[bound.index("cpus=$(") : bound.index("fi\n")].splitlines():
        assert line.strip() in script, line
    # Both arms, on this runner, in the order `matched_cap.order` reads.
    assert 'arms="default cap12"; else arms="cap12 default"' in script
    assert "$((MENDARI_MATCHED_CAP_REPEAT % 2)) -eq 1" in script
    assert '--part overload --part orgs --matched-cap "$arm"' in script
    assert '--json "matched-cap/$arm.json"' in script and "|| status=1" in script
    assert "--setting" not in script and "--baseline" not in script
    (kept,) = [step for step in runs["steps"] if "upload-artifact" in step.get("uses", "")]
    assert kept["if"] == "always()" and kept["with"]["path"] == "matched-cap/"
    assert kept["with"]["name"] == "matched-cap-${{ github.run_attempt }}-${{ matrix.repeat }}"
    (fetched,) = [step for step in verdict["steps"] if "download-artifact" in step.get("uses", "")]
    assert fetched["with"]["pattern"] == "matched-cap-*"
    assert "matched_cap matched-cap-reports --this-dispatch" in verdict["steps"][-1]["run"]


def test_no_other_job_keeps_an_artifact_this_pattern_takes() -> None:
    kept = [
        (name, step["with"]["name"])
        for name, each in _workflow()["jobs"].items()
        for step in each["steps"]
        if "upload-artifact" in step.get("uses", "")
    ]
    assert [name for name, artifact in kept if artifact.startswith("matched-cap-")] == [
        "matched-cap"
    ]


def test_what_12_broke_counts_when_32_left_no_report() -> None:
    """Whatever 32 would have shown is unknown, so 12's break is read at face value (review)."""
    broken = cap_with(overload=overload_part("cap12", unrecorded=3))
    read = cap.reading(1, {"cap12": broken})
    assert (read["outcome"], read["broke"]) == ("lost", True)
    assert not cap.reading(1, {"cap12": cap_with()})["broke"]
    made = of(better=22)
    made[0][1] = {"cap12": broken}
    said = cap.verdict(made)
    assert said["broke"] == 1 and said["verdict"] == "not shown"


def test_a_request_no_answer_came_to_is_no_wrong_answer() -> None:
    """A transport error (a reset, the client's timeout) has no status: it may be the runner's, so
    it is no break, which decides alone; it still fails the job's comparison, read in both arms."""
    reset = Answer("o", 0, 0, 60.0, 0, error="ConnectionResetError: reset")
    said = job.misanswered_summary([Answer("o", 0, 0, 0.01, 200)] * 10 + [reset])
    assert (said["neither"], said["unanswered"], said["count"]) == (0, 1, 1)
    unanswered = {**LATE, "count": 1, "late": 0, "neither": 0, "unanswered": 1}
    found = record("cap12", 1.0, overload_part("cap12", misanswered=unanswered))
    assert found["broken"] == [] and found["failed"]["overload"]


def test_the_test_against_12_weighs_each_way_alike() -> None:
    """A floor makes a pair `worse` for 12 alone; were the arms alike, noise in what they accepted
    would make it as often for 32. So 32 under the same floor of 12's (and 32's run that ended in
    an error) weighs for 12 in the test of `not shown`, never in `shown`: the coin stays fair."""
    slower = a_pair(default=default_with(overload=overload_part(successes=5000)))
    read = cap.reading(1, slower)
    assert (read["outcome"], read["ahead"], read["useful"]) == ("alike", True, True)
    assert not cap.reading(1, a_pair())["ahead"]
    assert cap.reading(1, made_as("better", 1))["ahead"]
    assert not cap.reading(1, made_as("worse", 1))["ahead"]
    gone = cap.reading(1, {"cap12": cap_with()})
    assert (gone["outcome"], gone["ahead"], gone["ended"]) == ("lost", True, False)
    short = a_pair(cap12=cap_with(overload=overload_part("cap12", successes=5000)))
    made = of()
    for repeat in range(1, 7):
        made[0][repeat] = a_pair(
            repeat, cap12=cap_with(repeat, overload=overload_part("cap12", successes=5000))
        )
        made[1][repeat] = a_pair(
            repeat, default=default_with(repeat, overload=overload_part(successes=5000))
        )
    said = cap.verdict(made)
    assert (said["counted"]["worse"], said["ahead"]) == (6, 6)
    assert said["verdict"] == "undecided"  # 6 of 12, no more than a coin; it was 6 of 6 before
    assert cap.reading(1, short)["outcome"] == "worse"
    assert cap.verdict([made[0]] * 3)["verdict"] == "not shown"
    assert cap.verdict([made[1]] * 3)["verdict"] == "undecided"  # never `shown` by a floor of 32's


def test_a_report_is_read_only_by_the_code_it_was_made_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule is pre-registered in the reader too: each run records the hash of the code that
    reads it, and a reader changed after (a floor lowered, a threshold moved) refuses it."""
    read_by = (Path(cap.__file__), Path(pairs.__file__), Path(aa.__file__), Path(first.__file__))
    assert read_by == cap.READER
    assert record("cap12", 1.0)["reader"] == cap.reader_digest()
    keep(tmp_path / "reports", 11, dispatch())
    assert len(cap.reports([tmp_path / "reports"])) == 20
    edited = tmp_path / "matched_cap.py"
    edited.write_bytes(cap.READER[0].read_bytes().replace(b'"0.80"', b'"0.75"'))
    monkeypatch.setattr(cap, "READER", (edited, *cap.READER[1:]))
    with pytest.raises(SystemExit, match=r"other code .* at its commit c0ffee"):
        cap.reports([tmp_path / "reports"])


@pytest.mark.parametrize("phase", job.PHASES)
def test_b_falling_behind_in_any_phase_spoils_the_run(phase: str) -> None:
    lagged = orgs_part(
        "cap12",
        b_offered={**orgs_part()["b_offered"], phase: {**OFFERED, "sent_per_s": 6.0}},
    )
    assert any(f"B {phase}" in each for each in record("cap12", 1.0, orgs=lagged)["harness"])


def test_phases_of_two_lengths_spoil_a_pair() -> None:
    longer = {**cap_with(), "phase_s": 30.0}
    read = cap.reading(1, a_pair(cap12=longer))
    assert read["outcome"] == "spoiled" and "one length" in read["why"]


# -- the second recheck: the coin each way alike, a request unanswered, the arms in the hash -----


TRADED = {
    # 12 failed the overload's 100 ms, which 32 held, and 32 failed isolation, which 12 held.
    "comparisons": (
        {"orgs": NOT_ISOLATED},
        {"overload": overload_part("cap12", misanswered=LATE)},
    ),
    # 12 under the overload's floor of 32's, 32 under the floor of A beside B of 12's.
    "floors": (
        {"orgs": orgs_part(a_statuses={"beside": {"200": 1000}, "stopped": {"200": 1400}})},
        {"overload": overload_part("cap12", successes=5000)},
    ),
    # 12 failed a comparison 32 held, and 32 accepted under a floor of 12's.
    "a_floor_and_a_comparison": (
        {"overload": overload_part(successes=5000)},
        {"orgs": orgs_part("cap12", b_p99_s=NOT_ISOLATED["b_p99_s"])},
    ),
}


def _arms_as(repeat: int, of_32: Found, of_12: Found) -> cap.Pair:
    """A pair in its repeat's order, each arm's parts as given (the arms' own limits kept)."""

    def parts(arm: str, given: Found) -> Found:
        made = {"overload": overload_part(arm), "orgs": orgs_part(arm), **given}
        for each in made.values():
            each["limits"] = [cap.LIMITS[arm]]
        return made

    return {
        arm: record(arm, arm_at(repeat, arm), **parts(arm, given))
        for arm, given in (("default", of_32), ("cap12", of_12))
    }


@pytest.mark.parametrize("kind", sorted(TRADED))
def test_a_pair_that_goes_both_ways_weighs_neither_way_in_the_coin(kind: str) -> None:
    """A pair where each arm is behind the other is `worse` (12 never trades a held check), but
    its arms swapped read the same way, so in the test of `not shown` it is neither: were the arms
    alike, the coin over the pairs that go one way alone is a fair one's (second recheck)."""
    of_32, of_12 = TRADED[kind]
    read = cap.reading(1, _arms_as(1, of_32, of_12))
    mirrored = cap.reading(1, _arms_as(1, of_12, of_32))
    assert read["outcome"] == "worse"
    for each in (read, mirrored):
        assert (each["behind"], each["ahead"], each["both"]) == (False, False, True)


def test_pairs_that_go_both_ways_do_not_tip_the_coin_against_12() -> None:
    """Eight pairs each way at once, two where 12 alone was behind, two where 32 alone was: the
    arms behave alike, and that is no `not shown` (it was, 10 of 12, before the second recheck)."""
    made = of()
    of_32, of_12 = TRADED["comparisons"]
    for n in range(8):
        dispatch_of, repeat = divmod(n, 10)
        made[dispatch_of][repeat + 1] = _arms_as(repeat + 1, of_32, of_12)
    made[1][1], made[1][2] = made_as("worse", 1), made_as("worse", 2)
    made[1][3], made[1][4] = made_as("better", 3), made_as("better", 4)
    said = cap.verdict(made)
    assert (said["behind"], said["ahead"], said["both"]) == (2, 2, 8)
    assert said["counted"]["worse"] == 10 and said["verdict"] == "undecided"


def test_a_12_that_left_requests_unanswered_is_behind_a_32_that_did_not() -> None:
    """A request no answer came to breaks nothing, but where 12 left some and 32 none, 12 failed
    a comparison 32 held, whatever else 32 failed (second recheck): `answered`, each way alike."""
    unanswered = {**LATE, "count": 1, "late": 0, "unanswered": 1}
    dropped = cap_with(overload=overload_part("cap12", misanswered=unanswered))
    assert dropped["unanswered"] == 1 and dropped["failed"]["answered"]
    late = default_with(overload=overload_part(misanswered=LATE))
    read = cap.reading(1, a_pair(default=late, cap12=dropped))
    assert read["outcome"] == "worse" and "answered" in read["why"]
    mirrored = cap.reading(
        1,
        a_pair(
            default=default_with(overload=overload_part(misanswered=unanswered)),
            cap12=cap_with(overload=overload_part("cap12", misanswered=LATE)),
        ),
    )
    assert mirrored["outcome"] == "better" and mirrored["ahead"]
    assert "unanswered" in cap.SHOWN


def test_which_arm_is_which_is_in_the_hashed_code() -> None:
    """`ARMS` decides which arm is 12: it is written in this module, whose bytes each run hashes,
    not taken from `load_job`, whose are not (second recheck)."""
    import ast

    tree = ast.parse(cap.READER[0].read_text())
    (given,) = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "ARMS" for t in node.targets)
    ]
    assert ast.literal_eval(given) == ("default", "cap12")
    assert all(Path(module.__file__ or "") not in cap.READER for module in (job, load_server))


# -- the arms swapped: what the reading owes each arm, and where it is one-sided on purpose ------
#
# A run is one arm's report (or none), made from the job's own report shapes: each comparison held
# or failed (the overload's late refusals, the orgs part's chain lock, isolation, a request no
# answer came to), what it accepted in either part at levels that put it above, at or under each
# floor of the other run's, a break or none, the harness's failure, or no report at all. A pair is
# two runs, one after the other at a repeat. Its mirror is the same two runs in the same order at
# a repeat of the other parity, so that the run that was `default` is now `cap12` and the other
# way round: the arms swapped and nothing else. Were the arms alike, a pair and its mirror would be
# made with equal chance (each order runs in half the repeats), so whatever the reading gives a
# pair it must give its mirror with the arms' roles swapped, or say why not.


def _run_parts(arm: str, run: tuple[Any, ...]) -> dict[str, Found]:
    fails, accepted, beside, broken, harness = run
    overload: Found = {"successes": accepted}
    orgs: Found = {"a_statuses": {"beside": {"200": beside, "503": 800}, "stopped": {"200": 1400}}}
    if "overload" in fails:
        overload["misanswered"] = LATE
    if "orgs" in fails:
        orgs["longest_hold_stopped_s"] = 10.0
    if "isolation" in fails:
        orgs["b_p99_s"] = NOT_ISOLATED["b_p99_s"]
    if "unanswered" in fails:
        one = {"count": 1, "examples": [], "late": 0, "neither": 0, "unanswered": 1}
        orgs["strangers_misanswered"] = one
    if broken:
        overload["unrecorded"] = 1
    if not harness:
        overload["sent_per_s"] = 100.0
    return {"overload": overload_part(arm, **overload), "orgs": orgs_part(arm, **orgs)}


def _all_runs() -> list[tuple[Any, ...] | None]:
    """Every run: 16 sets of comparisons failed, 3 by 3 accepted figures (6,000, 5,700 and 5,000
    decisions against the overload's 95%; 1,500, 1,200 and 1,000 of A's beside B against 80%: at,
    above and under each floor of each other), broken or not; one the harness failed; none."""
    fails = [
        frozenset(
            name
            for name, on in zip(("overload", "orgs", "isolation", "unanswered"), bits, strict=True)
            if on
        )
        for bits in itertools.product((False, True), repeat=4)
    ]
    runs: list[tuple[Any, ...] | None] = [
        (each, accepted, beside, broken, True)
        for each in fails
        for accepted in (6000, 5700, 5000)
        for beside in (1500, 1200, 1000)
        for broken in (False, True)
    ]
    return [*runs, (frozenset(), 6000, 1500, False, False), None]


RUNS = _all_runs()


@pytest.fixture(scope="module")
def made_runs() -> dict[tuple[int, str], Found]:
    """Each run as each arm's report, made once: `run_found` over the job's own report shapes."""
    return {
        (index, arm): cap.run_found(_run_parts(arm, run), arm, 0.0) | {"processor": "unit"}
        for index, run in enumerate(RUNS)
        if run is not None
        for arm in cap.ARMS
    }


def _pair_of(made: dict[tuple[int, str], Found], repeat: int, runs: tuple[int, ...]) -> cap.Pair:
    """The two runs in this repeat's order, the first at 1 s and the second at 2 s."""
    pair: cap.Pair = {}
    for index, arm, started in zip(runs, cap.order(repeat), (1.0, 2.0), strict=True):
        if RUNS[index] is not None:
            pair[arm] = made[index, arm] | {"started": started}
    return pair


def _mirror(repeat: int) -> int:
    """A repeat of the other parity: the other order, so the other arm runs first."""
    return repeat + 1 if repeat % 2 else repeat - 1


def _broke(run: tuple[Any, ...] | None) -> bool:
    return run is not None and run[3]


def _check_mirrored(read: Found, mirrored: Found, pair: cap.Pair, runs: tuple[Any, ...]) -> None:
    """What the reading owes a pair and its mirror (`runs`: the two runs in time order)."""
    # The coin of `not shown` is exchangeable: behind and ahead change places, both stays both.
    assert (mirrored["behind"], mirrored["ahead"], mirrored["both"]) == (
        read["ahead"],
        read["behind"],
        read["both"],
    )
    outcome, other = read["outcome"], mirrored["outcome"]
    # Spoiled and lost read the same each way: spoiled weighs neither way; a run that ended in an
    # error is behind for its arm, whichever arm it was (`ended` names 12's alone, for the table).
    if outcome in ("spoiled", "lost") or other in ("spoiled", "lost"):
        assert other == outcome
        assert not (read["both"] or mirrored["both"])
        if outcome == "lost":
            assert read["ended"] == read["behind"] and mirrored["ended"] == mirrored["behind"]
        else:
            assert not (read["behind"] or read["ahead"])
    # `better` mirrors to `worse` always, `worse` back to `better` only where 12 failed something
    # 32 held and nothing else: a floor is measured against 32 alone. 32 under a floor of 12's,
    # holding the same, is `alike` (and `ahead`), never `better`, and its mirror is `worse`.
    elif outcome == "better":
        assert (other, mirrored["behind"], mirrored["both"]) == ("worse", True, False)
    elif outcome == "worse" and read["both"]:
        assert other == "worse"
    elif outcome == "worse":
        # 12 alone behind: by a comparison 32 held (and maybe a floor too), whose mirror is
        # `better`, or by a floor alone, whose mirror is 32 under a floor of 12's: `alike`.
        held_32, held_12 = (cap._held(pair[arm]) for arm in cap.ARMS)
        assert read["behind"] and held_12 <= held_32
        assert other == ("better" if held_12 < held_32 else "alike") and mirrored["ahead"]
    elif read["ahead"]:
        # 32 under a floor of 12's, holding the same: `alike`, and its mirror `worse` by a floor.
        assert (outcome, read["useful"]) == ("alike", True)
        assert (other, mirrored["useful"]) == ("worse", False)
    else:
        assert (outcome, other) == ("alike", "alike")
        assert read["useful"] and mirrored["useful"]
    # Never `better` both ways: were the arms alike, `better` would come no more often than
    # `worse`, so `shown` (better among the pairs not alike) is no likelier than a coin allows.
    assert not (outcome == "better" and other == "better")
    # A break is one-sided on purpose: 12's counts, 32's never does, and it decides with no coin.
    # Of a pair and its mirror exactly one counts it where exactly one report shows a break, and
    # neither where none does: under arms that break nothing it is never set, and under arms
    # that do, the job fails either arm for it (the note: about 30 b(1 - b) more `not shown`).
    present = [run for run in runs if run is not None]
    assert read["broke"] + mirrored["broke"] == (sum(map(_broke, present)) == 1)
    if not any(map(_broke, present)):
        assert not (read["broke"] or mirrored["broke"])


def test_swapping_the_arms_swaps_behind_and_ahead_in_every_pair(
    made_runs: dict[tuple[int, str], Found],
) -> None:
    """Every pair of two runs (290 by 290, in both orders): its mirror reads behind for ahead,
    ahead for behind, both for both, spoiled for spoiled, lost for lost; `better` for `worse`, and
    back where the rule is not one-sided; and a break by 12 alone for one by 32 alone, which is
    not counted. So were the arms alike, behind and ahead come with equal chance pair by pair,
    and the test of `not shown` is a fair coin's over the pairs that go one way alone."""
    seen: Counter[tuple[str, str]] = Counter()
    for repeat in (1, 2):
        for runs in itertools.product(range(len(RUNS)), repeat=2):
            pair = _pair_of(made_runs, repeat, runs)
            read = cap.reading(repeat, pair)
            mirrored = cap.reading(_mirror(repeat), _pair_of(made_runs, _mirror(repeat), runs))
            _check_mirrored(read, mirrored, pair, tuple(RUNS[index] for index in runs))
            sides = [side for side in ("behind", "ahead", "both") if read[side]]
            seen[read["outcome"], *sides or ["neither"]] += 1
    # Every class the rule names was reached, the one-sided ones included.
    assert set(seen) == {
        ("alike", "neither"),
        ("alike", "ahead"),
        ("better", "ahead"),
        ("worse", "behind"),
        ("worse", "both"),
        ("spoiled", "neither"),
        ("lost", "behind"),
        ("lost", "ahead"),
        ("lost", "neither"),
    }
    # And the counts of each side mirror exactly: the reading is exchangeable as a whole.
    behind = sum(n for (_, side), n in seen.items() if side == "behind")
    ahead = sum(n for (_, side), n in seen.items() if side == "ahead")
    assert behind == ahead


def _ran_otherwise(pair: cap.Pair, how: str, arm: str) -> cap.Pair:
    """The pair with one thing of how it ran changed, in `arm`'s run or in the times of both."""
    first_arm, second = sorted(pair, key=lambda each: pair[each]["started"])
    options: dict[str, dict[str, Found]] = {
        "processor": {arm: {"processor": "another"}},
        "phase": {arm: {"phase_s": 30.0}},
        "reversed": {first_arm: {"started": 2.0}, second: {"started": 1.0}},
        "tie": {first_arm: {"started": 1.5}, second: {"started": 1.5}},
    }
    changed = options[how]
    return {each: found | changed.get(each, {}) for each, found in pair.items()}


@pytest.mark.parametrize("how", ["processor", "phase", "reversed", "tie"])
@pytest.mark.parametrize("arm", cap.ARMS)
def test_a_pair_spoiled_by_how_it_ran_is_spoiled_with_its_arms_swapped(
    made_runs: dict[tuple[int, str], Found], how: str, arm: str
) -> None:
    """Two processors, phases of two lengths, the other order, or two runs that started at one
    instant: each spoils the pair and its mirror alike, whichever arm's run it was, and keeps 12's
    break. (A tie was read as the order of `ARMS`: unspoiled in odd repeats and spoiled in even
    ones, so that a pair and its mirror read apart. It is spoiled in both now.)"""
    clean = RUNS.index((frozenset(), 6000, 1500, False, True))
    broken = RUNS.index((frozenset(), 6000, 1500, True, True))
    other_arm = cap.ARMS[1 - cap.ARMS.index(arm)]
    for repeat in (1, 2):
        for runs in ((clean, clean), (clean, broken), (broken, clean)):
            pair = _ran_otherwise(_pair_of(made_runs, repeat, runs), how, arm)
            mirror = _ran_otherwise(_pair_of(made_runs, _mirror(repeat), runs), how, other_arm)
            read, mirrored = cap.reading(repeat, pair), cap.reading(_mirror(repeat), mirror)
            assert (read["outcome"], mirrored["outcome"]) == ("spoiled", "spoiled")
            _check_mirrored(read, mirrored, pair, tuple(RUNS[index] for index in runs))


def test_the_verdict_over_mirrored_pairs_swaps_its_counts(
    made_runs: dict[tuple[int, str], Found],
) -> None:
    """Thirty pairs and their thirty mirrors: behind and ahead change places, both, spoiled and
    lost keep their counts, and where 12 is behind in enough of them to be `not shown`, 32 is in
    the mirror, which never reads `shown` for it (a floor of 32's never makes 12 better)."""
    clean = RUNS.index((frozenset(), 6000, 1500, False, True))
    short = RUNS.index((frozenset(), 5000, 1500, False, True))
    late = RUNS.index((frozenset({"overload"}), 6000, 1500, False, True))
    traded = RUNS.index((frozenset({"isolation"}), 6000, 1500, False, True))
    gone, spoiled = len(RUNS) - 1, len(RUNS) - 2
    kinds = [(clean, short)] * 9 + [(clean, late)] * 3 + [(late, traded)] * 3
    kinds += [(gone, clean), (clean, gone), (spoiled, clean)] + [(clean, clean)] * 12
    made, mirrored = [], []
    for start in range(0, cap.PAIRS, cap.PAIRS_A_DISPATCH):
        dispatch_of: dict[int, cap.Pair] = {}
        mirror_of: dict[int, cap.Pair] = {}
        for repeat in range(1, cap.PAIRS_A_DISPATCH + 1):
            runs = kinds[start + repeat - 1]
            # The mirror of repeat r is at the repeat of the other parity next to it.
            dispatch_of[repeat] = _pair_of(made_runs, repeat, runs)
            mirror_of[_mirror(repeat)] = _pair_of(made_runs, _mirror(repeat), runs)
        made.append(dispatch_of)
        mirrored.append(mirror_of)
    said, other = cap.verdict(made), cap.verdict(mirrored)
    assert (other["behind"], other["ahead"], other["both"]) == (
        said["ahead"],
        said["behind"],
        said["both"],
    )
    for name in ("spoiled", "lost"):
        assert other["counted"][name] == said["counted"][name]
    assert other["counted"]["better"] <= said["counted"]["worse"]
    assert said["counted"]["better"] <= other["counted"]["worse"]
