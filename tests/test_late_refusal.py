# SPDX-License-Identifier: Apache-2.0
"""The late refusal experiment (`tests/support/late_refusal.py`): the overload's schedule moved
to callers that never connected, and the rule that reads the two windows. Every figure here is
written, none timed."""

from __future__ import annotations

import argparse
import json
import threading
import time
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from tests.support import late_refusal as trial
from tests.support import load_job as job
from tests.support.load_job import ROOT, Answer
from tests.test_load_stalls import refusal, watched

Found = dict[str, Any]


def window(new: int = 120, late: int = 0, loop: float = 400.0, cause: str = "server_loop") -> Found:
    return {
        "loop_late_ms": loop,
        "new": {"refused": new, "late": late, "causes": {cause: late} if late else {}},
        "open": {"refused": 0, "late": 0, "causes": {}},
    }


def a_run(start: int = 40, moved: int = 0, **changed: Any) -> Found:
    """A slow run's record: `start` and `moved` late refusals of 120 in each window."""
    found = {
        "rule": trial.RULE,
        "loop_median_ms": 600.0,
        "allowed_late": 12.0,
        "harness": [],
        "windows": {
            "start": window(late=start),
            "steady": {**window(new=0), "open": {"refused": 6000, "late": 0, "causes": {}}},
            "moved": window(late=moved),
        },
    }
    return {**found, **changed}


def with_window(name: str, value: Found, **more: Any) -> Found:
    found = a_run(**more)
    found["windows"][name] = value
    return found


# -- the rule for one run ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("found", "vote", "why"),
    [
        (a_run(40, 40), "connections", "late in both"),
        (a_run(40, 20), "connections", "late in both"),  # half of the start's share
        (a_run(40, 19), "both", "under half"),
        (a_run(0, 40), "connections", "at 30 s"),  # the start is not needed
        (a_run(40, 0), "start", "none at 30 s"),
        # What the rule does not read as either, each for a reason named beforehand.
        (a_run(40, 1), None, "a few"),
        (a_run(40, 12), None, "a few"),  # as many as the job lets a whole run have
        (a_run(12, 0), None, "neither"),
        (a_run(40, 0, loop_median_ms=479.9), None, "not slow"),
        (a_run(40, 40, harness=["moved: late"]), None, "harness"),
        (with_window("moved", window(loop=335.0)), None, "less late"),
        (with_window("moved", window(loop=336.0)), "start", "none at 30 s"),
        (
            with_window("steady", {**window(0), "open": {"refused": 6000, "late": 7}}, moved=40),
            None,
            "steady",
        ),
        (
            with_window("steady", {**window(0), "open": {"refused": 6000, "late": 6}}, moved=40),
            "connections",
            "late in both",
        ),
    ],
)
def test_a_run_is_read_by_the_rule_written_before_it(found: Found, vote: str, why: str) -> None:
    read = trial.reading(found)
    assert read["vote"] == vote and why in read["why"], read


@pytest.mark.parametrize(
    ("cause", "counts"),
    [
        ("server_loop", True),
        ("runner+server_loop", True),  # a busy machine does not clear the server
        ("client", False),
        ("server_loop+client", False),
        ("server_gc", False),
        ("undetermined", False),
    ],
)
def test_only_what_the_servers_loop_held_up_counts_as_late(cause: str, counts: bool) -> None:
    """A client's stall or a collection is neither explanation; nor is it a window with none."""
    read = trial.reading(with_window("moved", window(late=40, cause=cause)))
    assert read["vote"] == ("connections" if counts else None)


# -- the rule for all of them ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("runs", "expected", "verdict"),
    [
        ([a_run(40, 40)] * 5, 10, "connections"),
        ([a_run(40, 0)] * 5, 10, "start"),
        ([a_run(40, 15)] * 5, 10, "both"),
        ([a_run(40, 40)] * 4 + [a_run(40, 0)], 10, "connections"),  # four in five
        ([a_run(40, 40)] * 3 + [a_run(40, 0)] * 2, 10, "undecided"),
        ([a_run(40, 40)] * 3 + [a_run(40, 15)] * 2, 10, "both"),
        # Fewer than five slow runs: not read yet, whatever they say, until the forty are made.
        ([a_run(40, 40)] * 4, 10, "undecided"),
        ([a_run(40, 40)] * 3, 40, "connections"),
        ([a_run(40, 40)] * 2, 40, "undecided"),
        # Slow runs that vote for nothing are not replaced by others.
        ([a_run(40, 40)] * 2 + [a_run(40, 3)] * 3, 10, "undecided"),
        # A slow run the harness spoiled counts against every conclusion.
        ([a_run(40, 40)] * 3 + [a_run(harness=["late"])] * 2, 10, "undecided"),
    ],
)
def test_the_verdict_needs_enough_slow_runs_that_agree(
    runs: list[Found], expected: int, verdict: str
) -> None:
    quick = [a_run(loop_median_ms=0.0)] * (expected - len(runs))
    assert trial.verdict([*runs, *quick], expected)["verdict"] == verdict


def test_a_lost_run_counts_against_every_conclusion() -> None:
    runs = [a_run(40, 40)] * 5
    assert trial.verdict(runs, 6)["verdict"] == "connections"  # five in six
    found = trial.verdict(runs, 7)  # five in seven
    assert found["verdict"] == "undecided" and found["lost"] == 2


def test_stopping_rests_on_how_many_runs_were_slow_never_on_what_they_showed() -> None:
    for runs in ([a_run(40, 40)] * 4, [a_run(40, 0)] * 4, [a_run(0, 0)] * 4):
        assert trial.verdict(runs, 4)["more_runs_wanted"] is True
    for runs in ([a_run(40, 40)] * 5, [a_run(40, 0)] * 5, [a_run(0, 0)] * 5):
        assert trial.verdict(runs, 5)["more_runs_wanted"] is False
    assert trial.verdict([], 40)["more_runs_wanted"] is False


# -- the command that reads a dispatch's reports -----------------------------------------------


def a_report(found: Found, commit: str = "abc1234", minutes: float = 1.0) -> str:
    part = {"late_refusal_trial": found}
    report = {"commit": commit, "baseline": "ci", "minutes": minutes, "parts": {"overload": part}}
    return json.dumps(report)


def test_the_reports_of_a_dispatch_are_read_together(tmp_path: Path) -> None:
    for index in range(5):
        (tmp_path / f"late-refusal-{index}").mkdir()
        (tmp_path / f"late-refusal-{index}" / "late-refusal.json").write_text(
            a_report(a_run(40, 40), minutes=index)
        )
    out = tmp_path / "summary.md"
    assert trial.main([str(tmp_path), "--expected", "5", "--summary", str(out)]) == 0
    said = out.read_text()
    assert "connections" in said and said.count("late in both") == 5


@pytest.mark.parametrize(
    ("second", "refused"),
    [
        (a_report(a_run()), "twice"),
        (a_report(a_run(), commit="other", minutes=2), "one commit"),
        (a_report({**a_run(), "rule": "another"}, minutes=2), "rule"),
        (json.dumps({"commit": "abc1234", "parts": {"overload": {}}}), "rule"),
    ],
)
def test_reports_that_do_not_belong_together_are_refused(
    tmp_path: Path, second: str, refused: str
) -> None:
    (tmp_path / "1.json").write_text(a_report(a_run()))
    (tmp_path / "2.json").write_text(second)
    with pytest.raises(SystemExit, match=refused):
        trial.main([str(tmp_path), "--expected", "10"])
    if refused == "twice":
        (tmp_path / "2.json").unlink()
        with pytest.raises(SystemExit, match="more reports"):
            trial.main([str(tmp_path), "--expected", "0"])


# -- what a run records ------------------------------------------------------------------------


def opened(sent: float, took: float, new: bool = True, keyed: bool = False) -> Answer:
    answer = refusal(sent, took)
    answer.intended, answer.opened, answer.keyed = sent, new, keyed
    return answer


def offered(first: float, late: int, new: bool = True) -> list[Answer]:
    """Ten refusals a second for 0.7 s from `first`, the first `late` of them late."""
    return [
        opened(first + i / 10, 0.15 if i < late else 0.01, new, keyed=i % 2 == 0) for i in range(7)
    ]


def test_each_window_says_what_was_late_on_which_connection_and_whose_time_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(job, "time_bound", lambda seconds: seconds)
    server = watched([(100.0, 100.35), (130.0, 130.5), (130.65, 130.95)], [(130.0, 130.02)])
    client = watched([(130.2, 130.36)])
    answers = [*offered(100.0, 2), *offered(130.0, 3), opened(110.0, 0.01, new=False)]
    found = trial.windows_found(answers, [server], [client], watched(), 100.0, 10.0, 500.0)
    start, steady, moved = (found["windows"][name] for name in ("start", "steady", "moved"))
    assert (start["sent"], steady["sent"], moved["sent"]) == (7, 1, 7)
    assert start["new"]["late"] == 2 and start["new"]["causes"] == {"server_loop": 2}
    assert start["new"]["late_keyed"] == 1 and start["open"]["refused"] == 0
    assert steady["open"] == {
        "refused": 1,
        "late": 0,
        "late_keyed": 0,
        "p50_ms": 10.0,
        "p99_ms": 10.0,
        "causes": {},
        "latest": [],
    }
    assert moved["new"]["causes"] == {"server_loop": 2, "server_loop+client": 1}
    # The loop's lateness inside the window only, and the collector's and the clients' apart.
    assert start["loop_late_ms"] == 350.0 and moved["loop_late_ms"] == 550.0
    assert moved["server_gc_ms"] == 20.0 and moved["client_late_ms"] == 160.0
    assert found["harness"] == [] and found["allowed_late"] == pytest.approx(0.015)
    assert found["loop_median_ms"] == 500.0 and found["rule"] == trial.RULE
    assert json.loads(json.dumps(found)) == found


def test_a_window_whose_callers_had_connected_before_is_the_harnesss_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(job, "time_bound", lambda seconds: seconds)

    def said(answers: list[Answer]) -> str:
        found = trial.windows_found(
            answers, [watched()], [watched()], watched(), 100.0, 10.0, 500.0
        )
        return "; ".join(found["harness"])

    assert "moved" in said([*offered(100.0, 0), *offered(130.0, 0, new=False)])
    assert "moved" in said(offered(100.0, 0))  # nothing sent there
    late = offered(130.0, 0)
    for each in late:
        each.intended -= 0.06
    assert "ms late" in said([*offered(100.0, 0), *late])


# -- the driver --------------------------------------------------------------------------------


def _sent(moved_after: float | None) -> tuple[list[tuple[int, bool]], list[Answer]]:
    """What a stream of three callers sends in 0.6 s to a server that tells connections apart."""
    seen: list[tuple[int, bool]] = []

    class Server(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_: Any) -> None: ...

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["content-length"]))
            seen.append((self.client_address[1], "idempotency-key" in self.headers))
            self.send_response(503)
            self.send_header("retry-after", "1")
            self.send_header("content-length", "0")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Server) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        now = time.perf_counter() + 0.1
        moved_at = None if moved_after is None else now + moved_after
        stream = job._Stream([server.server_address[1]], "synthetic", "org", b"{}")
        answers = stream.run([(now, 50.0)], now + 0.6, 3, moved_at=moved_at)
        server.shutdown()
    return seen, sorted(answers, key=lambda each: each.ordinal)


def test_the_schedule_moves_to_callers_that_never_connected_and_changes_in_nothing_else() -> None:
    """The same offers, at the same times, every other one keyed: only who sends them changes."""
    seen, answers = _sent(0.3)
    unmoved, plain = _sent(None)
    assert [each.ordinal for each in answers] == list(range(30))
    assert [each.ordinal for each in plain] == list(range(30))
    assert [each.keyed for each in answers] == [each.keyed for each in plain]
    gaps = [round(each.intended - answers[0].intended, 6) for each in answers]
    assert gaps == [round(each.intended - plain[0].intended, 6) for each in plain]
    moved = answers[0].intended + 0.3 - 1e-9
    before, after = (
        [a for a in answers if (a.intended >= moved) is late] for late in (False, True)
    )
    assert len(before) == len(after) == 15
    # The first offer moved opens a connection; none moved is sent on one opened before.
    assert after[0].opened and sum(each.opened for each in after) <= 3
    ports = {port for port, _ in seen}
    assert len(ports) == sum(each.opened for each in answers) <= 6
    assert len({port for port, _ in unmoved}) == sum(each.opened for each in plain) <= 3


def _overload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **asked: Any
) -> tuple[Found, dict[str, Any], tuple[Any, ...]]:
    """The overload part over stand-ins for its processes, and what it asked of the stream."""
    made: dict[str, Any] = {}
    positional: list[Any] = []

    class Offered:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            positional.extend(args)
            made.update(kwargs)
            self.stalls = [watched()]

        def collect(self) -> None: ...

        def between(self, began: float, end: float) -> list[Answer]:
            return [
                refusal(began + 0.1, 0.2),
                Answer("o", began, began, 0.01, 200, decision="lost"),
            ]

    def take() -> list[dict[str, Any]]:
        return [
            {
                "cursor_analysis": False,
                "sessions": {"queued": [0.0], "held": [(0.0, 0.1, "unit")]},
                "connections": {"most_total": 0, "most": {}, "pools": {}},
                "stalls": watched(),
            }
        ]

    class Idle:
        def collector(self) -> Idle:
            return self

        def on_thread(self) -> Idle:
            return self

        def stop(self) -> None: ...

        def take(self) -> Found:
            return watched()

    run = SimpleNamespace(ports=[1], admin="", env={}, take=take)
    setup = {"ok": True, "keys": {job.LOAD_ORG: "synthetic"}, "people": {}}
    stand_ins: dict[str, Any] = {
        "world": lambda *_: nullcontext(run),
        "servers": lambda *_: nullcontext(run),
        "run_in_tree": lambda *_: setup,
        "recorded_ids": lambda _: set(),
        "Probes": lambda *_: SimpleNamespace(summary=dict),
        "Offer": Offered,
        "sleep_until": lambda _: None,
        "Watch": Idle,
    }
    for name, stand_in in stand_ins.items():
        monkeypatch.setattr(job, name, stand_in)
    args = argparse.Namespace(
        tree=ROOT, shape="install", database_url="", seconds=60.0, factor=1.0, **asked
    )
    baseline = json.loads(job.CI_BASELINE.read_text())
    return job.overload(args, baseline, "direct", "", tmp_path), made, tuple(positional)


def test_the_mode_moves_the_stream_at_thirty_seconds_and_judges_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plain, ordinary, offers = _overload(monkeypatch, tmp_path)
    assert ordinary["moved_at"] is None
    assert any("not recorded" in line for line in plain["failures"])
    assert not {"late_refusal_trial", "unjudged"} & set(plain)
    moved, asked, moved_offers = _overload(monkeypatch, tmp_path, move_callers=True)
    (_, (began, rate)), ends = moved_offers[3], moved_offers[4]
    assert asked["moved_at"] == began + 30 and ends == began + 60
    assert rate == offers[3][1][1]  # the rate the ordinary job offers
    assert {k: v for k, v in asked.items() if k != "moved_at"} == {
        k: v for k, v in ordinary.items() if k != "moved_at"
    }
    # What the ordinary job would have failed is said, and fails nothing.
    assert moved["failures"] == [] and moved["unjudged"] == plain["failures"]
    assert moved["late_refusal_trial"]["windows"]["start"]["sent"] == 2
    assert {*moved} - {*plain} == {"late_refusal_trial", "unjudged"}
    report = {"minutes": 1, "load": [1], "tree": "t", "baseline": "b"}
    said = "\n".join(job.summary_lines({**report, "parts": {"overload": moved}}))
    assert "**overload** (direct, install): not judged" in said and "late refusal trial" in said
    said = "\n".join(job.summary_lines({**report, "parts": {"overload": plain}}))
    assert "**overload** (direct, install): FAILED" in said and "late refusal trial" not in said


@pytest.mark.parametrize(
    "more",
    [
        [],
        ["--part", "orgs"],
        ["--part", "overload", "--part", "orgs"],
        ["--part", "overload", "--shape", "two"],
        ["--part", "overload", "--pooler"],
        ["--part", "overload", "--seconds", "40"],
        ["--part", "overload", "--factor", "0.5"],
        ["--part", "overload", "--setting", "MENDARI_MAX_DECISIONS=12"],
        ["--part", "overload", "--tree", str(ROOT)],
        ["--part", "overload", "--diagnostics"],
    ],
)
def test_the_mode_is_one_fixed_experiment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], more: list[str]
) -> None:
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    monkeypatch.setattr(job, "overload", lambda *_: pytest.fail("it ran"))
    with pytest.raises(SystemExit) as stopped:
        job.main([*more, "--move-callers"])
    assert stopped.value.code == 2 and "--move-callers" in capsys.readouterr().err


# -- the workflow ------------------------------------------------------------------------------


def _workflow() -> dict[Any, Any]:
    loaded = yaml.safe_load((ROOT / ".github/workflows/load.yml").read_text())
    assert isinstance(loaded, dict)
    return loaded


def test_the_experiment_runs_by_hand_only_and_leaves_the_ordinary_job_alone() -> None:
    workflow = _workflow()
    triggers = workflow["on"] if "on" in workflow else workflow[True]
    assert "late_refusal" not in triggers["workflow_call"]["inputs"]
    assert triggers["workflow_dispatch"]["inputs"]["late_refusal"]["default"] is False
    load, repeats, verdict = (
        workflow["jobs"][name] for name in ("load", "late-refusal", "late-refusal-verdict")
    )
    assert "if" not in load and "strategy" not in load and "--move-callers" not in str(load)
    asked = "github.event_name == 'workflow_dispatch' && inputs.late_refusal"
    assert repeats["if"] == asked
    assert verdict["if"] == f"always() && {asked}" and verdict["needs"] == "late-refusal"
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in repeats and "permissions" not in verdict


def test_every_repeat_is_the_ordinary_jobs_site_and_each_report_is_kept_and_read() -> None:
    jobs = _workflow()["jobs"]
    load, repeats, verdict = (
        jobs[name]["steps"] for name in ("load", "late-refusal", "late-refusal-verdict")
    )
    matrix = jobs["late-refusal"]["strategy"]
    assert matrix["matrix"] == {"repeat": list(range(1, trial.RUNS_A_DISPATCH + 1))}
    assert matrix["fail-fast"] is False  # no run is dropped for what another did
    ordinary = [i for i, step in enumerate(load) if "--part overload" in step.get("run", "")]
    (at,) = ordinary
    assert repeats[:at] == load[:at]  # the same checkout, database and install
    bound, script = load[at]["run"], repeats[at]["run"]
    placement = bound[bound.index("cpus=$(") : bound.index("fi\n")]
    for line in placement.splitlines():
        assert line.strip() in script, line
    assert "--part overload --move-callers" in script and "--baseline" not in script
    (kept,) = [step for step in repeats if "upload-artifact" in step.get("uses", "")]
    assert kept["if"] == "always()"
    assert kept["with"]["name"] == "late-refusal-${{ matrix.repeat }}"
    (fetched,) = [step for step in verdict if "download-artifact" in step.get("uses", "")]
    assert fetched["with"]["pattern"] == "late-refusal-*"
    assert f"--expected {trial.RUNS_A_DISPATCH}" in verdict[-1]["run"]
