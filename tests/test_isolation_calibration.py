# SPDX-License-Identifier: Apache-2.0
"""The A/A calibration of the organization isolation check (`tests/support/
isolation_calibration.py`): B beside nobody in both of the phases the 1.20 check compares, the
rule that reads such runs, and the workflow that makes them. Every figure here is written, none
timed; the rule is held before any run."""

from __future__ import annotations

import argparse
import json
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.support import isolation_calibration as aa
from tests.support import late_refusal as first
from tests.support import load_job as job
from tests.support.load_job import ROOT, Answer

Found = dict[str, Any]


def a_run(alone: float = 0.100, beside: float = 0.105, **changed: Any) -> Found:
    """One run's record: B's p99 alone and 'beside' nobody, in seconds."""
    found: Found = {
        "rule": aa.RULE,
        "dispatch": None,
        "processor": "unit",
        "alone_p99_s": alone,
        "beside_p99_s": beside,
        "over": job._over_limit(beside, alone),
        "harness": [],
        "failed": [],
    }
    return {**found, **changed}


QUIET, OVER = a_run(), a_run(0.100, 0.130)
SPOILED = a_run(harness=["A or the strangers sent 3 request(s): B was not beside nobody"])


def dispatch(*runs: Found | None, rest: Found = QUIET) -> dict[int, Found]:
    """One dispatch's runs by repeat, `None` for a run that left no report."""
    filled = [*runs, *[rest] * (aa.RUNS_A_DISPATCH - len(runs))]
    return {n: run for n, run in enumerate(filled, 1) if run is not None}


# -- the rule's constants are the check's own, and never looser --------------------------------


def test_the_rule_reads_the_ordinary_checks_own_margin() -> None:
    """The calibration measures the 1.20 check as the job applies it: it has no margin of its
    own, so it can never be read as a reason to widen it."""
    assert job.ORG_MARGIN == 0.20
    assert "ORG_MARGIN" not in vars(aa) and "MARGIN" not in vars(aa)
    run = aa.reading(a_run(0.100, 0.120))
    assert run["counted"] == "under"  # 1.20 exactly: the job's inclusive threshold
    assert aa.reading(a_run(0.100, 0.1201))["counted"] == "over"
    assert (aa.RUNS, aa.RUNS_A_DISPATCH, aa.QUIET_MOST, aa.NOISY_LEAST) == (20, 10, 1, 2)
    assert aa.RULE == "mendari-isolation-aa/1"


def test_the_calibration_leaves_the_judged_job_untouched() -> None:
    assert "isolation" in job.NOT_YET_HELD  # the owner's decision, not the calibration's
    found = {"b_p99_s": {"alone": 0.1, "beside": 0.13}}
    assert job.isolation(found)  # 1.30: still over, as before


# -- what one run says -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("run", "counted"),
    [
        (QUIET, "under"),
        (OVER, "over"),
        (SPOILED, "spoiled"),
        (a_run(failed=["B was refused 2 time(s) alone"]), "spoiled"),
        (a_run(0.0, 0.0), "under"),
        (a_run(float("inf"), float("inf")), "spoiled"),
    ],
)
def test_a_run_counts_over_under_or_spoiled(run: Found, counted: str) -> None:
    assert aa.reading(run)["counted"] == counted


def test_a_run_of_another_rule_is_refused() -> None:
    with pytest.raises(SystemExit, match="rule"):
        aa.reading(a_run(rule="mendari-isolation-aa/0"))


# -- what all runs say -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dispatches", "said"),
    [
        ([dispatch(), dispatch()], "quiet"),
        ([dispatch(OVER), dispatch()], "quiet"),
        ([dispatch(OVER), dispatch(OVER)], "noisy"),
        ([dispatch(OVER, OVER, OVER), dispatch(None, None)], "noisy"),
        # A lost or spoiled run counts against `quiet` and for nothing else.
        ([dispatch(OVER), dispatch(None)], "undecided"),
        ([dispatch(SPOILED), dispatch(OVER)], "undecided"),
        ([dispatch(SPOILED, None), dispatch()], "undecided"),
        ([dispatch()], "undecided"),  # ten of the twenty: dispatch again
    ],
)
def test_the_verdict(dispatches: list[dict[int, Found]], said: str) -> None:
    assert aa.verdict(dispatches)["verdict"] == said


def test_it_asks_for_more_until_twenty_runs_were_made() -> None:
    said = aa.verdict([dispatch(OVER, OVER)])
    assert said["more_runs_wanted"] and said["verdict"] == "undecided"
    assert "dispatch again" in said["why"]


def test_nothing_dispatched_after_twenty_runs_changes_the_verdict() -> None:
    quiet = aa.verdict([dispatch(), dispatch()])
    later = aa.verdict([dispatch(), dispatch(), dispatch(OVER, OVER, OVER)])
    assert later["verdict"] == quiet["verdict"] == "quiet"
    assert later["dispatches_read"] == 2 and later["expected"] == aa.RUNS


def test_the_verdict_says_the_ratios_and_never_a_margin() -> None:
    said = aa.verdict([dispatch(OVER), dispatch()])
    assert (said["over"], said["lost"], said["spoiled"]) == (1, 0, 0)
    assert said["ratios"]["most"] == 1.3 and said["ratios"]["median"] == 1.05
    assert not any("margin" in key for key in said)


# -- the reports and the dispatches --------------------------------------------------------------


def keep(folder: Path, run_id: int, runs: dict[int, Found], attempt: int = 1) -> None:
    for repeat, found in runs.items():
        of = {"run_id": run_id, "attempt": attempt, "repeat": repeat}
        report = {
            "commit": "c0ffee",
            "baseline": "tests/baselines/bench_chain_ci.json",
            "parts": {"orgs": {aa.PART: {**found, "dispatch": of}}},
        }
        path = folder / str(run_id) / f"isolation-aa-{attempt}-{repeat}" / "isolation-aa.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report))


def listing(folder: Path, *run_ids: int, title: str = aa.TITLE) -> Path:
    path = folder / "dispatches.json"
    made = [
        {
            "databaseId": run_id,
            "displayTitle": title,
            "event": "workflow_dispatch",
            "headSha": "c0ffee" + "0" * 34,
            "number": n,
            "status": "completed",
        }
        for n, run_id in enumerate(run_ids, 1)
    ]
    path.write_text(json.dumps(made))
    return path


def test_every_dispatch_is_read_in_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    keep(tmp_path / "reports", 11, dispatch(OVER))
    keep(tmp_path / "reports", 12, dispatch(OVER))
    summary = tmp_path / "summary.md"
    argv = [str(tmp_path / "reports"), "--dispatches", str(listing(tmp_path, 11, 12))]
    assert aa.main([*argv, "--summary", str(summary)]) == 0
    said = capsys.readouterr().out
    assert "noisy" in said and said in summary.read_text() + "\n"


def test_a_dispatch_whose_reports_are_not_given_is_ten_lost_runs(tmp_path: Path) -> None:
    keep(tmp_path / "reports", 11, dispatch())
    argv = [str(tmp_path / "reports"), "--dispatches", str(listing(tmp_path, 11, 12))]
    aa.main(argv)
    given = aa.reports([tmp_path / "reports"])
    made, _ = first.dispatches(listing(tmp_path, 11, 12), given, aa.TITLE)
    said = aa.verdict(aa.by_dispatch(given, made))
    assert (said["verdict"], said["lost"]) == ("undecided", 10)


def test_a_repeat_run_again_is_not_read(tmp_path: Path) -> None:
    keep(tmp_path / "reports", 11, dispatch())
    keep(tmp_path / "reports", 11, {3: OVER}, attempt=2)
    given = aa.reports([tmp_path / "reports"])
    (runs,) = aa.by_dispatch(given, [11])
    assert runs[3] == {**QUIET, "dispatch": {"run_id": 11, "attempt": 1, "repeat": 3}}


def at_commits(folder: Path, *made: tuple[int, str]) -> Path:
    """GitHub's listing of the calibration's dispatches, each `(run_id, commit)` in the order
    made."""
    path = folder / "dispatches.json"
    listed = [
        {
            "databaseId": run_id,
            "displayTitle": aa.TITLE,
            "event": "workflow_dispatch",
            "headSha": commit + "0" * (40 - len(commit)),
            "number": n,
            "status": "completed",
        }
        for n, (run_id, commit) in enumerate(made, 1)
    ]
    path.write_text(json.dumps(listed))
    return path


def test_the_calibration_is_the_first_commits_it_was_dispatched_at(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Dispatching again at a new commit is no second try: the calibration belongs to the commit
    it was first dispatched at, and its verdict there stands (here undecided: ten runs lost)."""
    keep(tmp_path / "reports", 11, dispatch())  # at c0ffee
    later = at_commits(tmp_path, (9, "beef"), (11, "c0ffee"), (12, "c0ffee"))
    with pytest.raises(SystemExit, match=r"first dispatched at beef0+, .* unless mendari-iso"):
        aa.main([str(tmp_path / "reports"), "--dispatches", str(later)])
    capsys.readouterr()


def test_dispatches_at_a_second_commit_change_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    keep(tmp_path / "reports", 11, dispatch())
    alone = at_commits(tmp_path, (11, "c0ffee"))
    aa.main([str(tmp_path / "reports"), "--dispatches", str(alone)])
    before = capsys.readouterr().out
    after = at_commits(tmp_path, (11, "c0ffee"), (12, "beef"), (13, "beef"))
    aa.main([str(tmp_path / "reports"), "--dispatches", str(after)])
    said = capsys.readouterr().out
    assert "undecided" in said and "10 of the 20 runs made" in said
    assert said.replace("Not read, dispatches of it at other commits: 2, 3.\n\n", "") == before


def test_the_title_names_the_rule_so_a_raised_rule_starts_afresh() -> None:
    assert aa.RULE in aa.TITLE


def test_one_dispatch_alone_says_it_is_no_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    keep(tmp_path / "reports", 11, dispatch())
    aa.main([str(tmp_path / "reports"), "--this-dispatch"])
    said = capsys.readouterr().out
    assert "this dispatch alone" in said and "undecided" in said


@pytest.mark.parametrize("part", ["late_refusal_runs", "late_refusal_trial", "gil_sampling"])
def test_no_other_runs_report_is_read(tmp_path: Path, part: str) -> None:
    """A run of another experiment, a judged run or a sampled one, is never pooled with these."""
    path = tmp_path / "reports" / "other.json"
    path.parent.mkdir(parents=True)
    found = {**QUIET, "dispatch": {"run_id": 1, "attempt": 1, "repeat": 1}}
    path.write_text(
        json.dumps({"commit": "c", "baseline": "b", "parts": {"overload": {part: found}}})
    )
    with pytest.raises(SystemExit, match="no report of the rule"):
        aa.reports([tmp_path / "reports"])


def test_a_judged_orgs_part_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "reports" / "load.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"commit": "c", "baseline": "b", "parts": {"orgs": {}}}))
    with pytest.raises(SystemExit, match="no report of the rule"):
        aa.reports([tmp_path / "reports"])


# -- what a run records ------------------------------------------------------------------------


def _orgs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, calibrate: bool
) -> tuple[Found, dict[str, list[tuple[float, float]]]]:
    """The orgs part over stand-ins for its processes: each stream answers every request it is
    due to send in 40 ms, and what each was asked to offer is kept."""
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
        tree=ROOT,
        shape="install",
        database_url="",
        seconds=60.0,
        factor=1.0,
        calibrate_isolation=calibrate,
    )
    baseline = json.loads(job.CI_BASELINE.read_text())
    return job.orgs(args, baseline, "direct", "", tmp_path), schedules


def test_the_mode_offers_b_alone_in_every_phase_and_judges_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plain, offered = _orgs(monkeypatch, tmp_path, calibrate=False)
    assert aa.PART not in plain and "unjudged" not in plain
    assert any(rate > 0 for _, rate in offered[job.ORG_A])
    found, schedules = _orgs(monkeypatch, tmp_path, calibrate=True)
    # B's own schedule is the ordinary job's; A and the strangers offer nothing at all.
    assert schedules[job.ORG_B] == offered[job.ORG_B]
    assert all(rate == 0 for _, rate in schedules[job.ORG_A] + schedules[job.STRANGERS])
    assert found["failures"] == [] and "unjudged" in found
    run = found[aa.PART]
    assert run["rule"] == aa.RULE and run["harness"] == [] and run["failed"] == []
    assert (run["alone_p99_s"], run["beside_p99_s"]) == (0.04, 0.04)
    assert aa.reading(run)["counted"] == "under"
    report = {"minutes": 1, "load": [1], "tree": "t", "baseline": "b"}
    said = "\n".join(job.summary_lines({**report, "parts": {"orgs": found}}))
    assert "**orgs** (direct, install): not judged" in said and "isolation calibration" in said


def test_a_run_where_anyone_else_sent_is_spoiled() -> None:
    offered = {"offered_per_s": 7.0, "sent_per_s": 7.0, "client_lag_p99_ms": 1.0}
    orgs = {
        "b_p99_s": {"alone": 0.1, "beside": 0.1},
        "b_statuses": {"alone": {"200": 9}, "beside": {"200": 9, "503": 1}},
        "misanswered": {"count": 0},
        "unrecorded": 0,
        "verified": True,
    }
    run = aa.run_found(orgs, {"alone": offered, "beside": offered}, others_sent=3)
    assert any("beside nobody" in each for each in run["harness"])
    assert run["failed"] == ["B was refused 1 time(s) in the phase beside"]
    assert aa.reading(run)["counted"] == "spoiled"


@pytest.mark.parametrize(
    "more",
    [
        [],
        ["--part", "overload"],
        ["--part", "overload", "--part", "orgs"],
        ["--part", "orgs", "--shape", "two"],
        ["--part", "orgs", "--pooler"],
        ["--part", "orgs", "--seconds", "120"],
        ["--part", "orgs", "--factor", "0.5"],
        ["--part", "orgs", "--setting", "MENDARI_MAX_DECISIONS=12"],
        ["--part", "orgs", "--tree", str(ROOT)],
        ["--part", "orgs", "--diagnostics"],
        ["--part", "orgs", "--observe"],
    ],
)
def test_the_mode_is_one_fixed_experiment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], more: list[str]
) -> None:
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    monkeypatch.setattr(job, "orgs", lambda *_: pytest.fail("it ran"))
    with pytest.raises(SystemExit) as stopped:
        job.main([*more, "--calibrate-isolation"])
    assert stopped.value.code == 2 and "--calibrate-isolation" in capsys.readouterr().err


# -- the workflow ------------------------------------------------------------------------------


def _workflow() -> dict[Any, Any]:
    loaded = yaml.safe_load((ROOT / ".github/workflows/load.yml").read_text())
    assert isinstance(loaded, dict)
    return loaded


def test_the_calibration_runs_by_hand_beside_the_ordinary_job_on_its_site() -> None:
    workflow = _workflow()
    triggers = workflow["on"] if "on" in workflow else workflow[True]
    assert "isolation_calibration" not in triggers["workflow_call"]["inputs"]
    assert triggers["workflow_dispatch"]["inputs"]["isolation_calibration"]["default"] is False
    assert f"inputs.isolation_calibration && '{aa.TITLE}'" in workflow["run-name"]
    jobs = workflow["jobs"]
    runs, verdict = jobs["isolation-calibration"], jobs["isolation-calibration-verdict"]
    asked = "github.event_name == 'workflow_dispatch' && inputs.isolation_calibration"
    assert runs["if"] == asked and verdict["if"] == f"always() && {asked}"
    assert verdict["needs"] == "isolation-calibration"
    assert runs["env"][aa.REPEAT] == "${{ matrix.repeat }}"
    assert runs["strategy"] == {
        "fail-fast": False,
        "matrix": {"repeat": list(range(1, aa.RUNS_A_DISPATCH + 1))},
    }
    load = jobs["load"]["steps"]
    (at,) = [i for i, step in enumerate(load) if "--part overload" in step.get("run", "")]
    assert runs["steps"][:at] == load[:at]  # the same checkout, database and install
    script = runs["steps"][at]["run"]
    bound = load[at]["run"]
    for line in bound[bound.index("cpus=$(") : bound.index("fi\n")].splitlines():
        assert line.strip() in script, line
    assert "--part orgs --calibrate-isolation --json isolation-aa.json" in script
    (kept,) = [step for step in runs["steps"] if "upload-artifact" in step.get("uses", "")]
    assert kept["with"]["name"] == "isolation-aa-${{ github.run_attempt }}-${{ matrix.repeat }}"
    (fetched,) = [step for step in verdict["steps"] if "download-artifact" in step.get("uses", "")]
    assert fetched["with"]["pattern"] == "isolation-aa-*"
    assert (
        "isolation_calibration isolation-aa-reports --this-dispatch" in verdict["steps"][-1]["run"]
    )
