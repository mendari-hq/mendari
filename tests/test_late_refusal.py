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
from tests.support import late_refusal_pairs as pairs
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
    ("start", "moved", "vote"),
    [
        # (late, the loop's lateness in ms) in each window, of 120 refusals and of 700 ms.
        ((100, 680.0), (20, 60.0), None),  # a quicker moment at 30 s is no smaller effect
        ((30, 200.0), (30, 690.0), None),  # nor a slower one an equal effect
        ((40, 680.0), (0, 336.0), None),
        ((0, 200.0), (40, 690.0), None),
        # At four fifths of the other window's, or more, they are comparable.
        ((100, 600.0), (20, 480.0), "both"),
        ((100, 600.0), (20, 479.0), None),
        ((40, 600.0), (0, 480.0), "start"),
        ((40, 600.0), (0, 479.0), None),
        ((40, 480.0), (40, 600.0), "connections"),
        ((40, 479.0), (40, 600.0), None),
        # A difference that works against what is said takes nothing from it.
        ((40, 680.0), (40, 100.0), "connections"),
        ((100, 100.0), (20, 680.0), "both"),
        ((40, 100.0), (0, 680.0), "start"),
    ],
)
def test_no_vote_rests_on_a_loop_later_in_the_window_it_speaks_against(
    start: tuple[int, float], moved: tuple[int, float], vote: str | None
) -> None:
    found = a_run()
    found["windows"].update(
        {
            name: window(late=late, loop=loop)
            for name, (late, loop) in (("start", start), ("moved", moved))
        }
    )
    read = trial.reading(found)
    assert read["vote"] == vote, read
    assert (read["withheld"] is None) is (vote is not None)
    assert vote or "loop" in read["why"]


@pytest.mark.parametrize(
    ("start", "moved", "vote", "why"),
    [
        # Late at the start, put down to nothing: neither "not late there" nor a smaller effect.
        ({"undetermined": 100}, {"server_loop": 13}, None, "something else"),
        ({"undetermined": 100}, {"server_loop": 50}, "connections", "100 at the start"),
        ({"undetermined": 1}, {"server_loop": 13}, "connections", "1 at the start"),
        ({}, {"server_loop": 13}, "connections", "none at the start"),
        # The same the other way: the rest at 30 s could make it as late as the start.
        ({"server_loop": 60}, {"server_loop": 13}, "both", "under half"),
        ({"server_loop": 60}, {"server_loop": 13, "client": 17}, None, "something else"),
    ],
)
def test_what_the_loop_did_not_hold_up_never_makes_a_window_look_less_late(
    start: dict[str, int], moved: dict[str, int], vote: str | None, why: str
) -> None:
    found = a_run()
    for name, causes in (("start", start), ("moved", moved)):
        found["windows"][name]["new"].update(causes=causes, late=sum(causes.values()))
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


def dispatched(*runs: Found, lost: int = 0) -> list[Found]:
    """One dispatch's reports: `runs`, and runs that were not slow for the rest of the ten."""
    quick = a_run(loop_median_ms=0.0)
    return [*runs, *[quick] * (trial.RUNS_A_DISPATCH - lost - len(runs))]


CONNECTIONS, START, BOTH = a_run(40, 40), a_run(40, 0), a_run(40, 15)
QUICKER = with_window("moved", window(late=0, loop=100.0))  # would have said the start
SLOWER = with_window("start", window(late=40, loop=100.0), moved=40)  # ... the connections


@pytest.mark.parametrize(
    ("runs", "verdict"),
    [
        ([CONNECTIONS] * 5, "connections"),
        ([START] * 5, "start"),
        ([BOTH] * 5, "both"),
        ([CONNECTIONS] * 4 + [START], "connections"),  # four in five
        ([CONNECTIONS] * 3 + [START] * 2, "undecided"),
        ([CONNECTIONS] * 3 + [BOTH] * 2, "both"),
        # Slow runs that vote for nothing are not replaced by others.
        ([CONNECTIONS] * 2 + [a_run(40, 3)] * 3, "undecided"),
        # A slow run the harness spoiled counts against every conclusion.
        ([CONNECTIONS] * 3 + [a_run(harness=["late"])] * 2, "undecided"),
        # A vote the loop's lateness withholds supports nothing, and opposes the others.
        ([CONNECTIONS] * 3 + [QUICKER] * 2, "undecided"),
        ([START] * 3 + [QUICKER] * 2, "start"),
        ([START] * 3 + [SLOWER] * 2, "undecided"),
        ([BOTH] * 3 + [SLOWER] * 2, "both"),
        ([START] * 2 + [QUICKER] * 3, "undecided"),
    ],
)
def test_the_verdict_needs_enough_slow_runs_that_agree(runs: list[Found], verdict: str) -> None:
    said = trial.verdict([dispatched(*runs)])
    assert said["verdict"] == verdict and said["more_runs_wanted"] is False


def test_fewer_than_five_slow_runs_are_not_read_until_the_forty_are_made() -> None:
    first = dispatched(*[CONNECTIONS] * 3)
    for more in range(3):
        said = trial.verdict([first, *[dispatched()] * more])
        assert said["verdict"] == "undecided" and said["more_runs_wanted"] is True
    said = trial.verdict([first, *[dispatched()] * 3])
    assert said["verdict"] == "connections" and said["more_runs_wanted"] is False
    two = trial.verdict([dispatched(*[CONNECTIONS] * 2), *[dispatched()] * 3])
    assert two["verdict"] == "undecided" and two["more_runs_wanted"] is False


def test_a_lost_run_counts_against_every_conclusion() -> None:
    assert trial.verdict([dispatched(*[CONNECTIONS] * 5, lost=1)])["verdict"] == "connections"
    found = trial.verdict([dispatched(*[CONNECTIONS] * 5, lost=2)])  # five in seven
    assert found["verdict"] == "undecided" and found["lost"] == 2


@pytest.mark.parametrize("run", [CONNECTIONS, START, a_run(0, 0)])
def test_stopping_rests_on_how_many_runs_were_slow_never_on_what_they_showed(run: Found) -> None:
    assert trial.verdict([dispatched(*[run] * 4)])["more_runs_wanted"] is True
    assert trial.verdict([dispatched(*[run] * 5)])["more_runs_wanted"] is False


def test_nothing_dispatched_after_the_trial_stopped_changes_its_verdict() -> None:
    """Five slow runs that did not agree: one more vote, read with them, would make four in five."""
    stopped = dispatched(*[CONNECTIONS] * 3, START, a_run(0, 0))
    one_more = dispatched(CONNECTIONS)
    said = trial.verdict([stopped])
    assert said["verdict"] == "undecided" and said["dispatches_read"] == 1
    assert trial.verdict([stopped, one_more]) == said
    forty = [dispatched(CONNECTIONS)] * 2 + [dispatched()] * 2
    assert trial.verdict([*forty, dispatched(*[CONNECTIONS] * 5)]) == trial.verdict(forty)


# -- the command that reads the trial's reports ------------------------------------------------

SHA = "abc1234" + "0" * 33


def keep(
    folder: Path, found: Found, run_id: int = 1, repeat: int = 1, attempt: int = 1, **changed: Any
) -> None:
    """One report where `gh run download` puts it."""
    of = {"run_id": run_id, "attempt": attempt, "repeat": repeat}
    part = {"late_refusal_trial": {"dispatch": of, **found}}
    report = {"commit": SHA[:7], "baseline": "ci", "parts": {"overload": part}, **changed}
    path = folder / str(run_id) / f"late-refusal-{attempt}-{repeat}" / "late-refusal.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(report))


def listing(tmp_path: Path, *run_ids: int, **changed: Any) -> str:
    """What `gh run list` says of these dispatches of the trial, newest first as it does."""
    entry = {
        "displayTitle": trial.TITLE,
        "event": "workflow_dispatch",
        "headSha": SHA,
        "status": "completed",
    }
    runs = [{**entry, "databaseId": each, "number": 100 + each, **changed} for each in run_ids]
    other = {**entry, "databaseId": 99, "number": 199, "displayTitle": "load"}
    path = tmp_path / "dispatches.json"
    path.write_text(json.dumps([other, *reversed(runs)]))
    return str(path)


def said_of(tmp_path: Path, *asked: str) -> str:
    out = tmp_path / "summary.md"
    out.unlink(missing_ok=True)
    assert trial.main([str(tmp_path / "reports"), *asked, "--summary", str(out)]) == 0
    return out.read_text()


def test_the_reports_of_a_dispatch_are_read_together(tmp_path: Path) -> None:
    for index, run in enumerate(dispatched(*[CONNECTIONS] * 5), 1):
        keep(tmp_path / "reports", run, repeat=index)
    said = said_of(tmp_path, "--this-dispatch")
    assert "this dispatch alone: connections" in said and said.count("late in both") == 5
    assert "no verdict" in said  # if another came before it
    said = said_of(tmp_path, "--dispatches", listing(tmp_path, 1))
    assert "### Late refusals: connections" in said and "no verdict" not in said


def test_dispatches_are_read_in_order_up_to_where_the_rule_stops(tmp_path: Path) -> None:
    """Their number's order, not their folders' (10 sorts before 9)."""
    for run_id, runs in ((9, [CONNECTIONS] * 3 + [START] * 2), (10, [CONNECTIONS] * 10)):
        for index, run in enumerate(dispatched(*runs), 1):
            keep(tmp_path / "reports", run, run_id, index)
    said = said_of(tmp_path, "--dispatches", listing(tmp_path, 9, 10))
    assert "### Late refusals: undecided" in said and "10 of 10 reports" in said
    assert said.count("dispatched after the trial stopped") == 10


def test_a_dispatch_left_out_is_ten_lost_runs(tmp_path: Path) -> None:
    for index, run in enumerate(dispatched(*[CONNECTIONS] * 5), 1):
        keep(tmp_path / "reports", run, 2, index)
    said = said_of(tmp_path, "--dispatches", listing(tmp_path, 1, 2))
    assert "### Late refusals: undecided" in said and "10 of 20 reports" in said


def test_a_repeat_run_again_is_still_lost(tmp_path: Path) -> None:
    runs = dispatched(*[CONNECTIONS] * 5)
    for index, run in enumerate(runs, 1):
        keep(tmp_path / "reports", run, repeat=index, attempt=2 if index <= 2 else 1)
    said = said_of(tmp_path, "--this-dispatch")
    assert "undecided" in said and "8 of 10 reports, 3 slow" in said
    assert said.count("run again") == 2


def test_the_trials_dispatches_at_other_commits_are_said(tmp_path: Path) -> None:
    keep(tmp_path / "reports", CONNECTIONS)
    path = Path(listing(tmp_path, 1))
    runs = json.loads(path.read_text())
    path.write_text(json.dumps([*runs, {**runs[-1], "number": 55, "headSha": "f" * 40}]))
    assert "other commits: 55" in said_of(tmp_path, "--dispatches", str(path))


@pytest.mark.parametrize(
    ("second", "refused"),
    [
        ({"commit": "other"}, "one commit"),
        ({"baseline": "other"}, "one commit"),
        ({"parts": {"overload": {}}}, "rule"),
        ({"found": {**a_run(), "rule": "mendari-late-refusal/1"}}, "rule"),
        ({"found": {**a_run(), "dispatch": None}}, "outside a dispatch"),
        ({"repeat": 11}, "repeat 11"),
        ({"run_id": 2}, "not one dispatch's"),
    ],
)
def test_reports_that_do_not_belong_together_are_refused(
    tmp_path: Path, second: dict[str, Any], refused: str
) -> None:
    keep(tmp_path / "reports", a_run())
    keep(tmp_path / "reports", **{"found": a_run(), "repeat": 2, **second})
    with pytest.raises(SystemExit, match=refused):
        trial.main([str(tmp_path / "reports"), "--this-dispatch"])


def test_a_report_given_twice_is_refused(tmp_path: Path) -> None:
    for folder in ("a", "b"):
        keep(tmp_path / "reports" / folder, a_run())
    with pytest.raises(SystemExit, match="twice"):
        trial.main([str(tmp_path / "reports"), "--this-dispatch"])


@pytest.mark.parametrize(
    ("listed", "changed", "refused"),
    [
        ((2,), {}, "not in"),  # the report's own dispatch is not listed
        ((1,), {"displayTitle": "load"}, "not in"),
        ((1,), {"headSha": "f" * 40}, "not in"),
        ((1, 2), {"status": "in_progress"}, "not finished"),
    ],
)
def test_a_listing_that_does_not_fit_the_reports_is_refused(
    tmp_path: Path, listed: tuple[int, ...], changed: dict[str, Any], refused: str
) -> None:
    keep(tmp_path / "reports", a_run())
    with pytest.raises(SystemExit, match=refused):
        trial.main(
            [str(tmp_path / "reports"), "--dispatches", listing(tmp_path, *listed, **changed)]
        )


def test_a_listing_cannot_be_read_without_a_report_to_name_the_commit(tmp_path: Path) -> None:
    listed = listing(tmp_path, 1)
    with pytest.raises(SystemExit, match="no report given"):
        trial.main([str(tmp_path / "reports"), "--dispatches", listed])
    with pytest.raises(SystemExit, match=r"dispatches\.json is no report of the rule"):
        trial.main([str(tmp_path), "--dispatches", listed])  # kept among the reports


def test_a_report_names_its_dispatch_only_where_one_made_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    told = {"GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": "2", trial.REPEAT: "10"}
    for name, value in told.items():
        monkeypatch.setenv(name, value)
    found = trial.windows_found([], [], [], watched(), 100.0, 10.0, 500.0)
    assert found["dispatch"] == {"run_id": 7, "attempt": 2, "repeat": 10}
    monkeypatch.delenv(trial.REPEAT)
    found = trial.windows_found([], [], [], watched(), 100.0, 10.0, 500.0)
    assert found["dispatch"] is None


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


def _sent(
    moved_after: float | None, rate: float = 50.0, callers: int = 3
) -> tuple[list[tuple[int, bool]], list[Answer]]:
    """What a stream of `callers` sends in 0.6 s to a server that tells connections apart."""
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
        answers = stream.run([(now, rate)], now + 0.6, callers, moved_at=moved_at)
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


def test_no_caller_takes_a_second_offer_while_another_of_its_set_has_had_none() -> None:
    """Else how many of a window's requests are on new connections rests on who wakes first."""
    _, answers = _sent(0.3, rate=1000.0, callers=40)
    for first in (0, 300):
        assert [each.opened for each in answers[first : first + 41]] == [True] * 40 + [False]
    _, few = _sent(0.3, rate=20.0, callers=40)  # the callers no offer reached end all the same
    assert len(few) == 12 and all(each.opened for each in few)


def _overload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, log: Found | None = None, **asked: Any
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
                **({"log": log} if log else {}),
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
        ["--part", "orgs", "--log-writes", "turn"],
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
    # The title the listing of every dispatch is read by: no dispatch of it can be left out, and
    # none is the first trial's, which is over.
    assert workflow["run-name"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.late_refusal"
        f" && '{pairs.TITLE}' || 'load' }}}}"
    )
    assert trial.TITLE not in str(workflow)
    load, repeats, verdict = (
        workflow["jobs"][name] for name in ("load", "late-refusal", "late-refusal-verdict")
    )
    assert "if" not in load and "strategy" not in load and "--move-callers" not in str(load)
    asked = "github.event_name == 'workflow_dispatch' && inputs.late_refusal"
    assert repeats["if"] == asked
    assert verdict["if"] == f"always() && {asked}" and verdict["needs"] == "late-refusal"
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in repeats and "permissions" not in verdict


def test_every_pair_is_the_ordinary_jobs_site_and_each_report_is_kept_and_read() -> None:
    jobs = _workflow()["jobs"]
    load, repeats, verdict = (
        jobs[name]["steps"] for name in ("load", "late-refusal", "late-refusal-verdict")
    )
    matrix = jobs["late-refusal"]["strategy"]
    assert jobs["late-refusal"]["env"][trial.REPEAT] == "${{ matrix.repeat }}"
    assert matrix["matrix"] == {"repeat": list(range(1, pairs.PAIRS_A_DISPATCH + 1))}
    assert matrix["fail-fast"] is False  # no run is dropped for what another did
    ordinary = [i for i, step in enumerate(load) if "--part overload" in step.get("run", "")]
    (at,) = ordinary
    assert repeats[:at] == load[:at]  # the same checkout, database and install
    bound, script = load[at]["run"], repeats[at]["run"]
    placement = bound[bound.index("cpus=$(") : bound.index("fi\n")]
    for line in placement.splitlines():
        assert line.strip() in script, line
    assert "--part overload --move-callers" in script and "--baseline" not in script
    # Both arms on this runner, in the order the rule holds the pair to.
    assert "late_refusal_pairs as pairs; print(*pairs.order(int(os.environ" in script
    assert "for arm in $arms; do" in script and script.count("--part overload") == 1
    assert '--log-writes "$arm" --json "late-refusal-$arm.json"' in script
    # An arm that ends in an error keeps the other from neither running nor being reported.
    assert '--summary "$GITHUB_STEP_SUMMARY" || failed=1' in script
    assert script.rstrip().endswith('exit "$failed"')
    (kept,) = [step for step in repeats if "upload-artifact" in step.get("uses", "")]
    assert kept["if"] == "always()"
    assert kept["with"]["name"] == "late-refusal-${{ github.run_attempt }}-${{ matrix.repeat }}"
    assert kept["with"]["path"] == "late-refusal-*.json"
    (fetched,) = [step for step in verdict if "download-artifact" in step.get("uses", "")]
    assert fetched["with"]["pattern"] == "late-refusal-*"
    assert "late_refusal_pairs late-refusal-reports" in verdict[-1]["run"]
    assert "--this-dispatch" in verdict[-1]["run"]
