# SPDX-License-Identifier: Apache-2.0
"""The paired late refusal trial (`tests/support/late_refusal_pairs.py`): its rule, its stopping
rule and the command that holds to both, each held before any run."""

from __future__ import annotations

import http.client
import json
import time
from contextlib import closing
from math import comb
from pathlib import Path
from typing import Any

import pytest

from tests.support import late_refusal as first
from tests.support import late_refusal_pairs as trial
from tests.support import load_job as job
from tests.support import load_server
from tests.support.load_job import ROOT, Answer
from tests.test_late_refusal import SHA, _overload
from tests.test_load_job import POSTGRES
from tests.test_load_stalls import refusal

Found = dict[str, Any]


def a_run(arm: str, late: int = 0, accepted: int = 4000, **changed: Any) -> Found:
    """One arm's record, its refusals 12,000 and 12 of them allowed to be late."""
    return {
        "rule": trial.RULE,
        "arm": arm,
        "started": 1.0 if arm == "line" else 2.0,
        "processor": "unit",
        "harness": [],
        "other_failures": [],
        "log": [{"by_turns": arm == "turn", "writes": 10, "lines": 20}],
        "accepted": accepted,
        "accepted_per_s": round(accepted / 60, 1),
        "refused": 12_000,
        "late": late,
        "latest_ms": 120.0 if late else 0.0,
        "too_late_for_the_job": late > 12,
        **changed,
    }


def a_pair(line: int = 0, turn: int = 0, accepted: int = 4000, **of_turn: Any) -> trial.Pair:
    """`line` and `turn` late refusals, `turn` accepting `accepted` against 4,000."""
    return {"line": a_run("line", line), "turn": a_run("turn", turn, accepted, **of_turn)}


FEWER, MORE, ALIKE, QUIET = a_pair(60, 10), a_pair(10, 60), a_pair(60, 50), a_pair(0, 3)


def in_order(repeat: int, pair: trial.Pair) -> trial.Pair:
    """The pair as its repeat runs it."""
    arms = trial.order(repeat)
    return {arm: {**found, "started": float(arms.index(arm))} for arm, found in pair.items()}


def dispatched(*pairs: trial.Pair, rest: trial.Pair = QUIET) -> list[dict[int, trial.Pair]]:
    """Whole dispatches: `pairs`, and the last filled with `rest`."""
    each = trial.PAIRS_A_DISPATCH
    filled = [*pairs, *[rest] * (-len(pairs) % each)]
    return [
        {n: in_order(n, pair) for n, pair in enumerate(filled[at : at + each], 1)}
        for at in range(0, len(filled), each)
    ]


# -- the rule for one pair ---------------------------------------------------------------------


def test_the_arms_alternate_and_each_dispatch_has_as_many_of_each_order() -> None:
    orders = [trial.order(repeat) for repeat in range(1, trial.PAIRS_A_DISPATCH + 1)]
    assert orders == [("line", "turn"), ("turn", "line")] * 5


@pytest.mark.parametrize(
    ("line", "turn", "vote"),
    [
        (60, 30, "fewer"),
        (60, 31, "alike"),
        (31, 60, "alike"),
        (30, 60, "more"),
        (13, 0, "fewer"),
        (0, 13, "more"),
        (12, 12, None),  # the job would pass both
        (0, 0, None),
    ],
)
def test_a_telling_pair_votes_by_the_share_of_each_runs_late_refusals(
    line: int, turn: int, vote: str | None
) -> None:
    read = trial.reading(1, a_pair(line, turn))
    assert (read["vote"], read["telling"], read["spoiled"]) == (vote, vote is not None, False)
    assert read["ratio"] == 1.0


def test_late_refusals_are_compared_as_shares_of_the_refusals() -> None:
    assert trial.reading(1, a_pair(60, 20, refused=3_000))["vote"] == "alike"


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        ({"harness": ["its client processes fell behind"]}, "turn: its client"),
        ({"other_failures": ["1 decision(s) answered and not recorded"]}, "not recorded"),
        ({"started": 0.0}, "not in their order"),
        ({"processor": "another"}, "two processors"),
        ({"accepted": 0}, "accepted or refused nothing"),
    ],
)
def test_a_pair_that_did_not_do_what_it_says_votes_for_nothing(
    changed: dict[str, Any], why: str
) -> None:
    read = trial.reading(1, {"line": a_run("line", 60), "turn": a_run("turn", **changed)})
    assert read["spoiled"] and why in read["why"]
    assert (read["vote"], read["telling"], read["ratio"]) == (None, False, None)


def test_an_even_repeat_runs_the_other_way_round() -> None:
    assert trial.reading(2, FEWER)["spoiled"]
    assert trial.reading(2, in_order(2, FEWER))["vote"] == "fewer"


def test_a_pair_with_one_report_is_lost() -> None:
    for pair in ({}, {"turn": a_run("turn")}):
        read = trial.reading(1, pair)
        assert read["lost"] and "line" in read["why"] and read["vote"] is None


# -- the rule for all of them ------------------------------------------------------------------


def test_a_count_is_shown_when_a_coin_would_rarely_give_it() -> None:
    least = {of: min((k for k in range(of + 1) if trial.shown(k, of)), default=None)
             for of in (5, 6, 10, 15, 20, 60)}  # fmt: skip
    assert least == {5: None, 6: 6, 10: 9, 15: 12, 20: 15, 60: 39}
    assert sum(comb(15, k) for k in range(12, 16)) / 2**15 <= trial.CHANCE
    assert not trial.shown(0, 0)


@pytest.mark.parametrize(
    ("pairs", "said"),
    [
        ([FEWER] * 15, "helps"),
        ([FEWER] * 12 + [MORE] * 3, "helps"),
        ([FEWER] * 11 + [ALIKE] * 4, "undecided"),
        ([ALIKE] * 15, "undecided"),
        ([MORE] * 12 + [FEWER] * 3, "hurts"),
        # One that is spoiled or lost counts against, as one that votes the other way does.
        ([FEWER] * 15 + [{"line": a_run("line", 60)}] * 5, "helps"),
        ([FEWER] * 15 + [a_pair(60, 0, harness=["behind"])] * 5, "helps"),
        ([FEWER] * 14 + [ALIKE] + [{"line": a_run("line", 60)}] * 5, "undecided"),
        ([FEWER] * 14 + [ALIKE] + [a_pair(60, 0, harness=["behind"])] * 5, "undecided"),
    ],
)
def test_fewer_late_refusals_are_to_be_shown(pairs: list[trial.Pair], said: str) -> None:
    found = trial.verdict(dispatched(*pairs))
    assert found["verdict"] == said and not found["more_pairs_wanted"], found["why"]


def slower(pair: trial.Pair, accepted: int) -> trial.Pair:
    return {**pair, "turn": {**pair["turn"], "accepted": accepted}}


@pytest.mark.parametrize(
    ("telling", "rest", "said"),
    [
        (4000, 4000, "helps"),
        (3960, 3960, "hurts"),  # 1% fewer in every pair: within `HELD`, and a fall all the same
        (3900, 3900, "hurts"),
        (3900, 4000, "hurts"),  # it fell where refusals are late, in 15 pairs of 20
    ],
)
def test_it_never_helps_where_accepted_decisions_fell(telling: int, rest: int, said: str) -> None:
    pairs = dispatched(*[slower(FEWER, telling)] * 15, rest=slower(QUIET, rest))
    assert trial.verdict(pairs)["verdict"] == said


def test_accepted_decisions_are_to_be_shown_to_have_held() -> None:
    """20 of 30 pairs held: a coin gives that too often, and 21 not."""
    for slow, said in ((10, "undecided"), (9, "helps")):
        quiet = [slower(QUIET, 3900)] * slow + [QUIET] * (15 - slow)
        assert trial.verdict(dispatched(*quiet, *[FEWER] * 15))["verdict"] == said


def test_the_telling_pairs_are_to_have_held_by_themselves() -> None:
    """Eight of the 15 telling pairs a tenth slower among 60 pairs that held otherwise."""
    quiet, slow = [QUIET] * 45, slower(FEWER, 3600)
    found = trial.verdict(dispatched(*quiet, *[slow] * 8, *[FEWER] * 7))
    assert found["votes"] == {"fewer": 15} and trial.shown(52, 60)
    assert found["verdict"] == "undecided"
    assert trial.verdict(dispatched(*quiet, *[slow] * 7, *[FEWER] * 8))["verdict"] == "helps"


def test_it_is_read_until_enough_pairs_are_telling_or_sixty_were_made() -> None:
    few = trial.verdict(dispatched(*[FEWER] * 10))
    assert few["more_pairs_wanted"] and few["verdict"] == "undecided"
    assert "dispatch again" in few["why"]
    for pairs, read in ((50, 5), (60, 6), (70, 6)):
        found = trial.verdict(dispatched(*[FEWER] * 7, *[QUIET] * (pairs - 7)))
        assert (found["dispatches_read"], found["more_pairs_wanted"]) == (read, pairs < 60)
        assert found["verdict"] == ("undecided" if pairs < 60 else "helps")


@pytest.mark.parametrize("vote", [FEWER, MORE, ALIKE])
def test_stopping_rests_on_how_many_pairs_are_telling_never_on_their_votes(
    vote: trial.Pair,
) -> None:
    for telling, stops in ((14, False), (15, True)):
        assert trial.verdict(dispatched(*[vote] * telling))["more_pairs_wanted"] is not stops


def test_nothing_dispatched_after_the_trial_stopped_changes_its_verdict() -> None:
    until = dispatched(*[FEWER] * 11, *[ALIKE] * 4)
    found = trial.verdict([*until, *dispatched(*[FEWER] * 30)])
    assert found == trial.verdict(until) and found["verdict"] == "undecided"


# -- the command that reads the trial's reports ------------------------------------------------


def keep(tmp_path: Path, run_id: int, pairs: dict[int, trial.Pair], attempt: int = 1) -> None:
    """Each pair's two reports where `gh run download` puts them."""
    for repeat, pair in pairs.items():
        folder = tmp_path / "reports" / str(run_id) / f"late-refusal-{attempt}-{repeat}"
        folder.mkdir(parents=True)
        of = {"run_id": run_id, "attempt": attempt, "repeat": repeat}
        for arm, found in pair.items():
            part = {trial.PART: {**found, "dispatch": of}}
            report = {"commit": SHA[:7], "baseline": "ci", "parts": {"overload": part}}
            (folder / f"late-refusal-{arm}.json").write_text(json.dumps(report))


def listing(tmp_path: Path, *run_ids: int, title: str = trial.TITLE) -> str:
    entry = {"event": "workflow_dispatch", "headSha": SHA, "status": "completed"}
    runs = [
        {**entry, "databaseId": each, "number": 100 + each, "displayTitle": title}
        for each in run_ids
    ]
    path = tmp_path / "dispatches.json"
    path.write_text(json.dumps(runs[::-1]))
    return str(path)


def said_of(tmp_path: Path, *asked: str) -> str:
    out = tmp_path / "summary.md"
    out.unlink(missing_ok=True)
    assert trial.main([str(tmp_path / "reports"), *asked, "--summary", str(out)]) == 0
    return out.read_text()


def test_every_dispatch_is_read_in_order_up_to_where_the_rule_stops(tmp_path: Path) -> None:
    runs = [*dispatched(*[FEWER] * 15), *dispatched(*[MORE] * 10)]
    for run_id, pairs in zip((9, 10, 11), runs, strict=True):
        keep(tmp_path, run_id, pairs)
    said = said_of(tmp_path, "--dispatches", listing(tmp_path, 9, 10, 11))
    assert "### Late refusal pairs: helps" in said
    assert "failed 15 run(s) by the line and 0 by the turn" in said
    assert said.count("dispatched after the trial stopped") == 10
    assert "| 10 of 12000 | 66.7 / 66.7 | 2.0 / 2.0 | fewer |" in said


def test_one_dispatch_alone_says_it_is_no_verdict(tmp_path: Path) -> None:
    keep(tmp_path, 1, dispatched(*[FEWER] * 10)[0])
    said = said_of(tmp_path, "--this-dispatch")
    assert "this dispatch alone: undecided" in said and "this is no verdict" in said


def test_what_is_missing_or_run_again_is_lost(tmp_path: Path) -> None:
    """A dispatch left out, a pair run again, and one of whose runs one left no report."""
    for run_id, pairs in zip((2, 3), dispatched(*[FEWER] * 15), strict=True):
        if run_id == 2:
            del pairs[1]["turn"]
            keep(tmp_path, run_id, {2: pairs.pop(2)}, attempt=2)
        keep(tmp_path, run_id, pairs)
    said = said_of(tmp_path, "--dispatches", listing(tmp_path, 1, 2, 3))
    assert "0 spoiled and 12 lost" in said and "undecided" in said
    assert "a repeat run again" in said and "lost: no report of turn" in said


def test_neither_trial_reads_the_others_reports(tmp_path: Path) -> None:
    keep(tmp_path, 1, dispatched(FEWER)[0])
    folder = str(tmp_path / "reports")
    with pytest.raises(SystemExit, match="no report of the rule mendari-late-refusal/2"):
        first.main([folder, "--this-dispatch"])
    listed = listing(tmp_path, 1, title=first.TITLE)
    with pytest.raises(SystemExit, match="not in"):
        trial.main([folder, "--dispatches", listed])
    path = next((tmp_path / "reports").rglob("*.json"))
    of_first = {"late_refusal_trial": {"rule": first.RULE}}
    path.write_text(json.dumps({"parts": {"overload": of_first}}))
    with pytest.raises(SystemExit, match="no report of the rule mendari-late-refusal-pairs/1"):
        trial.main([folder, "--this-dispatch"])


def test_an_arm_given_twice_or_unknown_is_refused(tmp_path: Path) -> None:
    keep(tmp_path, 1, {1: FEWER})
    (path,) = (tmp_path / "reports").rglob("*-line.json")
    copy = path.with_name("copy.json")
    copy.write_text(path.read_text())
    with pytest.raises(SystemExit, match="twice"):
        trial.main([str(tmp_path / "reports"), "--this-dispatch"])
    copy.write_text(path.read_text().replace('"arm": "line"', '"arm": "other"'))
    with pytest.raises(SystemExit, match="no arm"):
        trial.main([str(tmp_path / "reports"), "--this-dispatch"])


# -- what a run records ------------------------------------------------------------------------


@pytest.mark.parametrize(("arm", "by_turns"), [("turn", True), ("line", False)])
def test_a_run_records_its_arm_and_what_the_rule_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arm: str, by_turns: bool
) -> None:
    log = {"by_turns": by_turns, "writes": 3, "lines": 6}
    found, _, _ = _overload(monkeypatch, tmp_path, log=log, move_callers=True, log_writes=arm)
    assert "late_refusal_trial" not in found and found["failures"] == []
    run = found[trial.PART]
    assert (run["rule"], run["arm"], run["log"]) == (trial.RULE, arm, [log])
    assert (run["accepted"], run["refused"], run["late"]) == (1, 1, 1)
    assert run["too_late_for_the_job"]  # one of one
    assert not any("write its log" in each for each in run["harness"])
    # The late refusal is what is compared. The decision nobody recorded spoils the run.
    assert any("not recorded" in each for each in run["other_failures"])
    assert not any("Retry-After" in each for each in run["other_failures"])
    report = {"minutes": 1, "load": [1], "tree": "t", "baseline": "b"}
    said = "\n".join(job.summary_lines({**report, "parts": {"overload": found}}))
    assert "not judged" in said and "late refusal trial" in said


def test_a_server_that_wrote_its_log_as_the_other_arm_spoils_its_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log = {"by_turns": True, "writes": 3, "lines": 6}
    found, _, _ = _overload(monkeypatch, tmp_path, log=log, move_callers=True, log_writes="line")
    assert "a server did not write its log by the line" in found[trial.PART]["harness"]


def test_an_answer_that_is_no_refusal_is_another_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log = {"by_turns": True, "writes": 3, "lines": 6}
    found, _, _ = _overload(monkeypatch, tmp_path, log=log, move_callers=True, log_writes="turn")
    answers = [refusal(100.0, 0.01), Answer("o", 100.0, 100.0, 0.01, 500)]
    run = trial.run_found(found[trial.PART], found, answers, "turn", 1.0, [log])
    assert not run["too_late_for_the_job"]
    assert any(each.startswith("1 answer(s) neither") for each in run["other_failures"])


@pytest.mark.skipif(not POSTGRES, reason="set MENDARI_TEST_DATABASE_URL for Postgres")
@pytest.mark.parametrize("arm", trial.ARMS)
def test_the_real_server_writes_its_log_as_its_arm_says(tmp_path: Path, arm: str) -> None:
    """The driver's own server process, refusing eight requests for a key it never gave, each
    with two lines. Those are made in turns of their own here, for a key's look-up takes a thread:
    how many go as one write is `tests/test_log_turns.py`'s."""
    with job.world(ROOT, POSTGRES, POSTGRES, 0, tmp_path, "log") as run:
        run.lightweight, run.log_by = True, arm
        orgs = json.dumps({"orgs": [job.LOAD_ORG], "people": job.PROBES_ORG})
        job.run_in_tree(run, "setup", run.admin, orgs)
        with job.servers(run, 1):
            run.take()
            unknown = {"authorization": "Bearer mendari-never-given"}
            for _ in range(8):
                caller = http.client.HTTPConnection("127.0.0.1", run.ports[0], timeout=60)
                with closing(caller):
                    caller.request("GET", "/api/agents", headers=unknown)
                    assert caller.getresponse().status == 401
            log, until = {"writes": 0, "lines": 0}, time.monotonic() + 30
            while log["lines"] < 16:  # an access line is written after its answer
                assert time.monotonic() < until, log
                (server,) = run.take()
                assert server["log"]["by_turns"] is (arm == "turn")
                log = {name: log[name] + server["log"][name] for name in log}
    assert log["lines"] == 16
    assert log["writes"] <= 16 if arm == "turn" else log["writes"] == 16


def test_a_servers_stdout_is_counted_and_still_written(tmp_path: Path) -> None:
    with (tmp_path / "out").open("w") as out:
        counted = load_server.Counted(out)
        print("one", file=counted)
        counted.write("two\nthree\n")
        counted.flush()
        assert counted.fileno() == out.fileno()
        assert counted.take() == {"writes": 3, "lines": 3}  # print writes its newline apart
        assert counted.take() == {"writes": 0, "lines": 0}
    assert (tmp_path / "out").read_text() == "one\ntwo\nthree\n"
