# SPDX-License-Identifier: Apache-2.0
"""The late cure trial (`tests/support/late_cure.py`): what one run records, how a job reads, each
condition at the smallest and the largest count it allows, the arm that is recommended, the reader
that says no result before enough slow machines were seen, the driver and the workflow. Every
figure here is written, none timed; the rule is held before any run."""

from __future__ import annotations

import argparse
import itertools
import json
import math
import re
import signal
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from mendari import settings
from tests.support import late_cure as trial
from tests.support import late_refusal as first
from tests.support import load_job as job
from tests.support import load_server
from tests.support.late_cure import AGENT, ARMS, BLOCKS, CURES, INSTALL, SHIPPED, TWO, Job
from tests.support.load_job import ROOT, Answer
from tests.test_matched_cap import overload_part as part_of

Found = dict[str, Any]
AZURE_FAST = "AMD EPYC 9V74 80-Core Processor"
AWS_ONE = "Intel(R) Xeon(R) 6975P-C"
SLOW_ONE = "AMD EPYC 7763 64-Core Processor"


@pytest.fixture(autouse=True)
def _bounds_as_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """The job's bounds as written, even under coverage's tracer: these tests judge figures."""
    monkeypatch.setattr(job, "time_bound", lambda seconds: seconds)


def said(arm: str, forced: int = 0) -> list[Found]:
    at_work = trial.AT_WORK[arm]
    waits = {"each": 0, "waited": {"start": 300} if at_work else {}, "forced": forced}
    return [{**waits, "alone": at_work} if at_work else waits]


def overload_part(arm: str = SHIPPED, block: str = INSTALL, **changed: Any) -> Found:
    wrong = {"count": 0, "examples": [], "late": 0, "latest_ms": 0.0, "neither": 0,
             "unanswered": 0, "errors": {}}  # fmt: skip
    found = part_of(
        misanswered={**wrong, **changed.pop("misanswered", {})},
        limits=[trial.LIMITS[arm]],
        turns=said(arm),
        shape=BLOCKS[block].shape,
        agent_delay_ms=BLOCKS[block].agent_delay_ms,
        seconds=60.0,
        outcomes={"AUTO": 6100},
    )
    return {**found, **changed}


def record(
    arm: str = SHIPPED, block: str = INSTALL, round_: int = 1, started: float = 1.0, **changed: Any
) -> Found:
    parts = {"overload": overload_part(arm, block, **changed)}
    return trial.run_found(parts, arm, started, block=block, round_=round_)


LATE: Found = {"misanswered": {"count": 30, "late": 30, "latest_ms": 180.0}}


@pytest.fixture(scope="module")
def templates() -> dict[tuple[str, str], Found]:
    """A clean record of each arm in each block, made once: a job copies them."""
    return {(arm, block): record(arm, block) for arm in ARMS for block in BLOCKS}


Change = Callable[[tuple[str, int, str]], Found | None]
Maker = Callable[..., Job]


@pytest.fixture(scope="module")
def made(templates: dict[tuple[str, str], Found]) -> Maker:
    """A whole job on a machine, each run as `change` alters it. An arm that cures: its refusals'
    p99 is a third of shipped's."""

    def job_of(
        repeat: int = 1, processor: str = SLOW_ONE, change: Change = lambda run: None
    ) -> Job:
        vendor = "Amazon EC2" if processor == AWS_ONE else "Microsoft Corporation"
        one = Job(repeat, {"processor": processor, "vendor": vendor})
        for at, run in enumerate(run for block in BLOCKS for run in trial.planned(repeat, block)):
            block, round_, arm = run
            one.runs[run] = {
                **templates[arm, block],
                "round": round_,
                "started": float(at),
                "refusal_p99_ms": 90.0 if arm == SHIPPED else 30.0,
                **(change(run) or {}),
            }
        return one

    return job_of


FAILED_LATE: Found = {"failed_late": True, "failed": ["30 answer(s) neither"]}


def late_where(*runs: tuple[int, str]) -> Change:
    """The late limit failed in these `install` runs (round, arm)."""
    return lambda run: FAILED_LATE if run[0] == INSTALL and run[1:] in runs else None


# -- one run -------------------------------------------------------------------------------------


def test_the_rule_reads_the_jobs_own_judgement() -> None:
    assert job.LATE_CURE_ARMS == ARMS and ARMS[1:] == trial.CURES
    assert job.LATE_SHARE == 0.001 and (job.SHED_S, job.SHED_MOST_S) == (0.1, 0.25)
    for block in BLOCKS.values():
        assert block.shape in job.SHAPES
    clean = record()
    assert (clean["harness"], clean["broken"], clean["failed"]) == ([], {}, [])
    assert clean["failed_late"] is False and clean["refusal_p99_ms"] == 40.0


@pytest.mark.parametrize("arm", ARMS)
def test_each_server_says_what_its_arm_gives(monkeypatch: pytest.MonkeyPatch, arm: str) -> None:
    names = ("MENDARI_THREADS", "MENDARI_MAX_DECISIONS", "MENDARI_MAX_DECISIONS_PER_ORG",
             "MENDARI_TURNS", "MENDARI_DECISIONS_AT_WORK")  # fmt: skip
    for name in names:
        monkeypatch.delenv(name, raising=False)
    for name, value in {**job.TRIAL_SETTINGS, **trial.SETTINGS[arm]}.items():
        monkeypatch.setenv(name, value)
    assert load_server._limits() == trial.LIMITS[arm]
    kept: list[str] = []
    turns = load_server.Turns(lambda _, name, __: kept.append(name)).found()
    assert (turns["each"], turns.get("alone", 0)) == (0, trial.AT_WORK[arm])
    assert record(arm, turns=[turns])["harness"] == []
    assert settings.DEFAULT_MAX_DECISIONS == 32  # the owner's: this trial changes no default


@pytest.mark.parametrize(
    ("answers", "late"),
    [
        # At most one refusal in 1,000 between 100 and 250 ms, and none past 250.
        ([0.02] * 1999 + [0.18] * 2, False),
        ([0.02] * 1998 + [0.18] * 3, True),
        ([0.02] * 5000 + [0.251], True),
    ],
)
def test_the_late_limit_is_the_jobs(answers: list[float], late: bool) -> None:
    refused = [Answer("o", 0, 0, took, 503, retry_after="1") for took in answers]
    # A request no answer came to, and a wrong answer, are no late refusal.
    others = [Answer("o", 0, 0, 0.01, 0, error="OSError: gone"), Answer("o", 0, 0, 0.01, 500)]
    found = record(misanswered=job.misanswered_summary([*refused, *others]))
    assert found["failed_late"] is late
    assert found["failed"] and found["broken"] == {"a wrong answer": 1}
    assert found["errors"] == {"OSError: gone": 1}


@pytest.mark.parametrize(
    ("arm", "block", "changed", "why"),
    [
        (SHIPPED, INSTALL, {"sent_per_s": 200.0}, "the harness sent"),
        (SHIPPED, INSTALL, {"client_lag_p99_ms": 60.0}, "the harness sent"),
        (SHIPPED, INSTALL, {"limits": [trial.LIMITS["cap12"]]}, "not the shipped arm's slots"),
        ("cap12", INSTALL, {"limits": [trial.LIMITS[SHIPPED]]}, "not the cap12 arm's slots"),
        ("cap12", INSTALL, {"limits": []}, "not the cap12 arm's slots"),
        ("atwork8", INSTALL, {"turns": said(SHIPPED)}, "not the atwork8 arm's"),
        (SHIPPED, INSTALL, {"turns": said("atwork8")}, "not the shipped arm's"),
        (SHIPPED, INSTALL, {"turns": [None]}, "not the shipped arm's"),
        (SHIPPED, INSTALL, {"latency_shed": {"count": 0, "p99_ms": 0.0}}, "it was no overload"),
        ("cap12", AGENT, {"agent_delay_ms": 0.0}, "not as agent300 does"),
        ("cap12", TWO, {"shape": "install"}, "not as two-5ms does"),
        (SHIPPED, INSTALL, {"seconds": 3.0}, "not as install does"),
    ],
)
def test_what_the_harness_failed_spoils_a_run_and_is_no_arms_failure(
    arm: str, block: str, changed: Found, why: str
) -> None:
    found = record(arm, block, **changed)
    assert len(found["harness"]) == 1 and why in found["harness"][0]
    assert found["failed"] == []


def test_an_arm_that_refused_nothing_spoils_nothing(made: Maker) -> None:
    found = record("cap12", latency_shed={"count": 0, "p99_ms": 0.0})
    assert found["harness"] == [] and found["refusal_p99_ms"] == 0.0
    one = made(change=lambda run: {"refusal_p99_ms": 0.0} if run[2] == "cap12" else None)
    assert trial.better(one, "cap12")


def test_what_was_broken_is_named_by_kind() -> None:
    found = record(
        unrecorded=2,
        verified=False,
        misanswered={"count": 1, "neither": 1},
        outcomes={"AUTO": 5, "HUMAN_REVIEW": 3},
    )
    assert found["broken"] == {
        "unrecorded": 2,
        "a chain that does not verify": 1,
        "a wrong answer": 1,
        "an outcome not AUTO": 3,
    }
    assert found["failed_late"] is False


# -- one job -------------------------------------------------------------------------------------


def test_each_repeat_starts_from_one_of_the_six_orders() -> None:
    starts = [trial.order(repeat, INSTALL, 1) for repeat in range(1, trial.JOBS_A_BATCH + 1)]
    assert {starts.count(each) for each in itertools.permutations(ARMS)} == {7}
    for repeat, start in enumerate(starts, 1):
        rounds = [trial.order(repeat, INSTALL, n) for n in (1, 2, 3)]
        for place in range(3):  # each arm once in each place
            assert {each[place] for each in rounds} == set(ARMS)
        assert trial.order(repeat, AGENT, 1) == start == trial.order(repeat, TWO, 1)[::-1]
    assert sum(len(trial.planned(1, block)) for block in BLOCKS) == 15
    assert list(BLOCKS)[-1] == TWO


@pytest.mark.parametrize(
    ("processor", "vendor", "group"),
    [
        (SLOW_ONE, "Microsoft Corporation", trial.SLOW),
        ("INTEL(R) XEON(R) PLATINUM 8573C", "Microsoft Corporation", trial.SLOW),
        ("Intel(R) Xeon(R) Platinum 8370C CPU @ 2.80GHz", None, trial.SLOW),
        (AZURE_FAST, "Microsoft Corporation", trial.AZURE),
        ("a processor not seen before", "Microsoft Corporation", trial.AZURE),
        ("AMD EPYC 7763", "Microsoft Corporation", trial.AZURE),  # the names are exact
        (AWS_ONE, "Amazon EC2", trial.AWS),
        # Nobody has seen what an AWS runner says there: its one known processor is enough.
        (AWS_ONE, "QEMU", trial.AWS),
        (AWS_ONE, None, trial.AWS),
        (AWS_ONE, "Microsoft Corporation", trial.AZURE),  # what the cloud says comes first
        ("a processor not seen before", "Amazon EC2", trial.AWS),
        ("a processor not seen before", "QEMU", None),
        (AZURE_FAST, None, None),
        (AZURE_FAST, "QEMU", None),
        (None, "Microsoft Corporation", trial.AZURE),
    ],
)
def test_a_machines_group_is_its_names_alone(
    processor: str | None, vendor: str | None, group: str | None
) -> None:
    assert trial.group({"processor": processor, "vendor": vendor}) == group


def test_a_block_is_lost_or_spoiled_on_its_own(made: Maker) -> None:
    whole = made()
    assert [whole.left_out(block) for block in BLOCKS] == [None] * 3
    cut = made()
    del cut.runs[TWO, 1, "cap12"]
    assert cut.left_out(INSTALL) is None and cut.left_out(AGENT) is None
    assert cut.left_out(TWO) == "lost: no report of two-5ms-1-cap12"
    harness = {"harness": ["the harness sent less"]}
    spoiled = made(change=lambda run: harness if run == (AGENT, 1, "atwork8") else None)
    assert spoiled.left_out(AGENT) == "spoiled: agent300-1-atwork8: the harness sent less"
    assert spoiled.left_out(INSTALL) is None
    unknown = made()
    unknown.machine = None
    assert all("lost" in str(unknown.left_out(block)) for block in BLOCKS)


@pytest.mark.parametrize("started", [0.0, 99.0])  # with the run before it, and after the next
def test_runs_out_of_their_order_spoil_the_block(made: Maker, started: float) -> None:
    second = trial.planned(1, INSTALL)[1]
    one = made(change=lambda run: {"started": started} if run == second else None)
    assert one.left_out(INSTALL) == "spoiled: its runs were not in their order"


def errored(run: tuple[str, int, str], started: float) -> Found:
    return trial.ended(run, started, 1)


def test_an_arms_run_that_ended_in_an_error_is_its_failure_and_shippeds_loses_the_block(
    made: Maker,
) -> None:
    one = made()
    of_arm = (INSTALL, 2, "cap12")
    one.runs[of_arm] = errored(of_arm, one.runs[of_arm]["started"])
    assert one.left_out(INSTALL) is None
    assert not trial.better(one, "cap12") and trial.better(one, "atwork8")
    runs = one.of(INSTALL, "cap12")
    assert trial._late(runs) == trial._failed(runs) == 1
    assert trial.accepted_log(one, INSTALL, "cap12") == 0.0  # over the two rounds it left
    single = (AGENT, 1, "cap12")
    one.runs[single] = errored(single, one.runs[single]["started"])
    assert trial.accepted_log(one, AGENT, "cap12") is None
    assert trial.alone([one], AGENT, "cap12") == (1, 0)
    of_shipped = (INSTALL, 1, SHIPPED)
    one.runs[of_shipped] = errored(of_shipped, one.runs[of_shipped]["started"])
    assert one.left_out(INSTALL) == "lost: a shipped run ended in an error"


def test_better_is_two_thirds_of_the_geometric_mean_exactly(made: Maker) -> None:
    def with_p99s(*p99s: float) -> Job:
        return made(
            change=lambda run: (
                {"refusal_p99_ms": p99s[run[1] - 1]} if run[0] == INSTALL and run[2] == "cap12"
                else None
            )
        )  # fmt: skip

    assert trial.better(with_p99s(60.0, 60.0, 60.0), "cap12")  # 2/3 of 90 each
    assert trial.better(with_p99s(120.0, 60.0, 30.0), "cap12")
    assert not trial.better(with_p99s(60.0, 60.0, 60.01), "cap12")


# -- each condition at its edges -----------------------------------------------------------------


SHIPPED_LATE = tuple((n, SHIPPED) for n in (1, 2, 3))


def slow_jobs(made: Maker, count: int = 11) -> list[Job]:
    """Slow jobs, shipped late in the first two: six slow runs."""
    return [
        made(n, SLOW_ONE, late_where(*(SHIPPED_LATE if n < 3 else ()))) for n in range(1, count + 1)
    ]


def fast_jobs(made: Maker, azure: int = 20, aws: int = 11) -> list[Job]:
    return [made(20 + n, AZURE_FAST if n < azure else AWS_ONE) for n in range(azure + aws)]


def read(jobs: list[Job], arm: str = "cap12") -> Found:
    return trial.judged(jobs, arm)


def test_an_arm_that_cures_holds_and_the_simpler_is_taken(made: Maker) -> None:
    jobs = [*slow_jobs(made), *fast_jobs(made)]
    found = trial.verdict([jobs])
    assert found["settled"] and (found["slow"], found["jobs"]) == (11, 42)
    for arm in CURES:
        assert found["arms"][arm]["verdict"] == "holds", found["arms"][arm]
        assert {x["said"] for x in found["arms"][arm]["smaller"].values()} == {"keeps"}
    assert found["recommended"] == "cap12"


@pytest.mark.parametrize(("late", "met"), [(4, False), (5, True)])
def test_c0_shipped_must_have_been_late(made: Maker, late: int, met: bool) -> None:
    runs = [(n, m) for n in range(1, 12) for m in (1, 2, 3)][:late]
    jobs = [
        made(n, SLOW_ONE, late_where(*((m, SHIPPED) for k, m in runs if k == n)))
        for n in range(1, 12)
    ]
    found = read(jobs)
    assert found["conditions"]["C0"][0] is met
    assert found["verdict"] == ("holds" if met else "undecided")
    # Without it, jobs that are not better are no evidence against the arm.
    for one in jobs:
        for each in one.runs.values():
            each["refusal_p99_ms"] = 90.0
    assert read(jobs)["verdict"] == ("does not hold" if met else "undecided")


@pytest.mark.parametrize(
    ("better", "of", "said"),
    [
        (10, 11, "holds"), (9, 11, "undecided"), (6, 11, "undecided"), (5, 11, "does not hold"),
        (12, 15, "holds"), (11, 15, "undecided"), (15, 20, "holds"), (14, 20, "undecided"),
        (10, 20, "does not hold"),
    ],
)  # fmt: skip
def test_c1_better_jobs_against_a_fair_coin(made: Maker, better: int, of: int, said: str) -> None:
    jobs = slow_jobs(made, of)
    for one in jobs[better:]:
        for each in one.of(INSTALL, "cap12"):
            each["refusal_p99_ms"] = 80.0
    found = read(jobs)
    assert found["verdict"] == said
    assert (("C1" in found["missed"]), read(jobs, "atwork8")["verdict"]) == (
        said != "holds",
        "holds",
    )


def test_a_slow_job_lost_or_spoiled_is_not_better_and_is_read_nowhere_else(made: Maker) -> None:
    jobs = slow_jobs(made)
    for run in list(jobs[-1].runs):
        jobs[-1].runs[run] = {**jobs[-1].runs[run], "broken": {"unrecorded": 1}, "accepted": 1}
        jobs[-1].runs[run]["harness"] = ["the harness sent less"]
    found = read(jobs)
    assert found["conditions"]["C1"][1] == "better in 10 of 11 slow jobs"
    assert "of 30 slow runs" in found["conditions"]["C2"][1] and found["verdict"] == "holds"
    jobs[-2].runs.clear()
    assert read(jobs)["missed"] == ["C1"]


@pytest.mark.parametrize(
    ("processor", "jobs", "late", "said"),
    [
        # 1 in 15 of the slow runs, and 1 in 7.
        (SLOW_ONE, 11, 2, "holds"), (SLOW_ONE, 11, 3, "undecided"),
        (SLOW_ONE, 11, 4, "undecided"), (SLOW_ONE, 11, 5, "does not hold"),
        (SLOW_ONE, 20, 4, "holds"), (SLOW_ONE, 20, 5, "undecided"),
        # 1 in 30 of the other Azure runs, and 1 in 10.
        (AZURE_FAST, 20, 2, "holds"), (AZURE_FAST, 20, 3, "undecided"),
        (AZURE_FAST, 20, 5, "undecided"), (AZURE_FAST, 20, 6, "does not hold"),
        # One on AWS.
        (AWS_ONE, 20, 1, "holds"), (AWS_ONE, 20, 2, "undecided"),
    ],
)  # fmt: skip
def test_c2_the_late_limit_has_a_bar_for_each_group(
    made: Maker, processor: str, jobs: int, late: int, said: str
) -> None:
    runs = [(n, m) for m in (1, 2, 3) for n in range(1, jobs + 1)][:late]

    def change(n: int) -> Change:
        late_here = [(m, "cap12") for k, m in runs if k == n]
        # Shipped is late as often: only the bar is tested here, and not C4's coin.
        return late_where(*late_here, *((m, SHIPPED) for m, _ in late_here))

    of = [made(n, processor, change(n)) for n in range(1, jobs + 1)]
    others = [] if processor == SLOW_ONE else slow_jobs(made)
    if processor == SLOW_ONE:  # C0 is met whatever the count
        for one in of[-2:]:
            for each in one.of(INSTALL, SHIPPED):
                each["failed_late"] = True
    found = read([*others, *of])
    assert found["verdict"] == said, found
    assert found["missed"] == ([] if said == "holds" else ["C2"])


def accepting(jobs: list[Job], shares: list[float], block: str = INSTALL) -> list[Job]:
    """The jobs with `cap12` accepting these shares of shipped's, in turn."""
    for one, share in zip(jobs, itertools.cycle(shares), strict=False):
        for each in one.of(block, SHIPPED):
            each["accepted"] = 100_000
        for each in one.of(block, "cap12"):
            each["accepted"] = round(100_000 * share)
    return jobs


@pytest.mark.parametrize(
    ("shares", "said"),
    [
        ([1.0], "holds"), ([0.9501], "holds"), ([0.9499], "does not hold"),
        # The mean is over the floor, and the interval is not: neither way.
        ([0.80, 1.14], "undecided"), ([0.92, 1.05], "holds"), ([0.70, 0.99], "does not hold"),
    ],
)  # fmt: skip
def test_c3_throughput_over_every_job(made: Maker, shares: list[float], said: str) -> None:
    found = read(accepting([*slow_jobs(made), *fast_jobs(made)], shares))
    assert found["verdict"] == said, found["conditions"]["C3"]


@pytest.mark.parametrize("group", ["slow", "rest"])
def test_c3_has_a_floor_on_slow_machines_and_on_the_rest(made: Maker, group: str) -> None:
    slow, rest = slow_jobs(made), fast_jobs(made)
    low, high = (slow, rest) if group == "slow" else (rest, slow)
    accepting(low, [0.94])
    accepting(high, [1.30 if group == "rest" else 1.05])
    found = read([*slow, *rest])
    assert found["missed"] == ["C3"] and found["verdict"] == "undecided"


def test_throughput_is_the_interval_the_rule_says(made: Maker) -> None:
    jobs = accepting([*slow_jobs(made), *fast_jobs(made)], [0.9, 1.0, 1.1])
    logs = [math.log(share) for share in itertools.islice(itertools.cycle([0.9, 1.0, 1.1]), 42)]
    mean = sum(logs) / 42
    error = math.sqrt(sum((x - mean) ** 2 for x in logs) / 41 / 42)
    assert trial.spread(trial._logs(jobs, INSTALL, "cap12")) == pytest.approx((mean, error))


@pytest.mark.parametrize("block", BLOCKS)
def test_c4_one_new_break_is_enough_in_any_shape(made: Maker, block: str) -> None:
    jobs = [*slow_jobs(made), *fast_jobs(made)]
    jobs[-1].of(block, "cap12")[0]["broken"] = {"unrecorded": 1}
    assert read(jobs)["missed"] == ["C4"] and read(jobs)["verdict"] == "does not hold"
    assert read(jobs, "atwork8")["verdict"] == "holds"
    # Shipped's own break of that kind, in that job and shape, excuses it; of another does not.
    jobs[-1].of(block, SHIPPED)[0]["broken"] = {"a wrong answer": 1}
    assert read(jobs)["missed"] == ["C4"]
    jobs[-1].of(block, SHIPPED)[0]["broken"] = {"unrecorded": 1}
    assert read(jobs)["verdict"] == "holds"


@pytest.mark.parametrize("block", BLOCKS)
@pytest.mark.parametrize(
    ("arm", "shipped", "held"), [(5, 0, True), (6, 0, False), (7, 1, True), (8, 1, False)]
)
def test_c4_the_arm_alone_worse_against_a_fair_coin(
    made: Maker, block: str, arm: int, shipped: int, held: bool
) -> None:
    jobs = fast_jobs(made)
    for of, some in (("cap12", jobs[:arm]), (SHIPPED, jobs[arm : arm + shipped])):
        for one in some:
            one.of(block, of)[0]["failed"] = ["the probe queue: p99 600 ms, over 500 ms"]
    slow = slow_jobs(made)
    for one in slow:  # late, to meet C0, and nothing that weighs in the coin
        for each in one.runs.values():
            each["failed"] = []
    found = read([*slow, *jobs])
    assert found["conditions"]["C4"][0] is held
    assert found["verdict"] == ("holds" if held else "does not hold")


@pytest.mark.parametrize(("forced", "said"), [(0.01, "holds"), (0.0101, "does not hold")])
def test_c5_forced_waits(made: Maker, forced: float, said: str) -> None:
    jobs = slow_jobs(made)
    runs = [each for one in jobs for each in one.of(INSTALL, "atwork8")]
    for each in runs:
        each["accepted"] = 10_000
    for one in jobs:
        for each in one.of(INSTALL, SHIPPED):
            each["accepted"] = 10_000
    runs[0]["forced"] = round(forced * 10_000 * len(runs))
    assert read(jobs, "atwork8")["verdict"] == said


@pytest.mark.parametrize(
    ("shares", "forced", "said"),
    [
        ([1.0], 0, "keeps"), ([0.9501], 0, "keeps"), ([0.94], 0, "loses"), ([1.0], 0.0101, "loses"),
        ([1.0], 0.01, "keeps"), ([0.6, 1.6], 0, "unsettled"), ([0.80, 1.10], 0, "unsettled"),
    ],
)  # fmt: skip
@pytest.mark.parametrize("block", trial.SMALLER)
def test_a_smaller_shape_keeps_loses_or_is_unsettled(
    made: Maker, block: str, shares: list[float], forced: float, said: str
) -> None:
    jobs = accepting([*slow_jobs(made), *fast_jobs(made)], shares, block)
    taken = sum(one.of(block, "cap12")[0]["accepted"] for one in jobs)
    jobs[0].of(block, "cap12")[0]["forced"] = round(forced * taken)
    assert trial.smaller(jobs, block, "cap12")["said"] == said
    assert read(jobs)["verdict"] == "holds"  # the smaller shapes bar only the recommendation


def test_one_job_alone_settles_no_smaller_shape(made: Maker) -> None:
    assert trial.smaller([made()], AGENT, "cap12")["said"] == "unsettled"
    assert trial.smaller([], AGENT, "cap12")["said"] == "unsettled"


# -- swapping the arms ---------------------------------------------------------------------------


def _swapped(one: Job, a: str, b: str) -> Job:
    """The same figures with two arms' names exchanged, each in the place the other ran in."""
    names = {a: b, b: a}
    runs = {
        (block, n, arm): {**one.runs[block, n, names.get(arm, arm)], "arm": arm}
        for block, n, arm in one.runs
    }
    starts = {run: each["started"] for run, each in one.runs.items()}
    return Job(one.repeat, one.machine, {r: {**x, "started": starts[r]} for r, x in runs.items()})


def test_swapping_the_two_cures_swaps_their_readings(made: Maker) -> None:
    jobs = accepting([*slow_jobs(made), *fast_jobs(made)], [0.9, 0.97])
    jobs[0].of(INSTALL, "cap12")[0].update(FAILED_LATE)
    jobs[3].of(TWO, "atwork8")[0]["broken"] = {"unrecorded": 1}
    jobs[4].of(AGENT, "atwork8")[0]["forced"] = 5000
    before = trial.verdict([jobs])["arms"]
    after = trial.verdict([[_swapped(one, "cap12", "atwork8") for one in jobs]])["arms"]
    assert before["cap12"] != before["atwork8"]
    assert (after["cap12"], after["atwork8"]) == (before["atwork8"], before["cap12"])


def test_swapping_an_arm_with_shipped_mirrors_what_a_job_shows(made: Maker) -> None:
    p99s, failures = (30.0, 60.0, 90.0, 135.0), itertools.product((0, 1, 2, 3), repeat=2)
    for (mine, theirs), (a, s) in itertools.product(itertools.product(p99s, p99s), failures):
        one = made()
        for arm, p99, failed in (("cap12", mine, a), (SHIPPED, theirs, s)):
            for n, each in enumerate(one.of(INSTALL, arm)):
                each.update(refusal_p99_ms=p99, accepted=round(p99 * 10))
                each["failed"] = ["a probe"] if n < failed else []
        back = _swapped(one, "cap12", SHIPPED)
        assert trial.alone([back], INSTALL, "cap12") == trial.alone([one], INSTALL, "cap12")[::-1]
        logs = [trial.accepted_log(x, INSTALL, "cap12") for x in (one, back)]
        assert logs[0] == pytest.approx(-(logs[1] or 0.0))
        assert not (trial.better(one, "cap12") and trial.better(back, "cap12"))
        assert trial.better(one, "cap12") is (mine * 3 <= theirs * 2)
        assert trial.better(back, "cap12") is (theirs * 3 <= mine * 2)


def test_arms_that_differ_in_nothing_never_hold(made: Maker) -> None:
    jobs = [*slow_jobs(made), *fast_jobs(made)]
    for one in jobs:
        for run, each in one.runs.items():
            each.update(refusal_p99_ms=90.0, failed_late=run[1] == 1, failed=[])
    found = trial.verdict([jobs])
    assert [found["arms"][arm]["verdict"] for arm in CURES] == ["does not hold"] * 2
    assert found["recommended"] is None and "neither arm holds" in found["why"]


# -- which arm -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cap12", "atwork8", "chosen"),
    [
        (("holds", "keeps", "keeps"), ("holds", "keeps", "keeps"), "cap12"),
        (("holds", "loses", "keeps"), ("holds", "keeps", "keeps"), "atwork8"),
        (("holds", "unsettled", "keeps"), ("holds", "keeps", "keeps"), "atwork8"),
        (("undecided", "keeps", "keeps"), ("holds", "keeps", "keeps"), "atwork8"),
        (("holds", "keeps", "keeps"), ("does not hold", "keeps", "keeps"), "cap12"),
        (("holds", "loses", "keeps"), ("holds", "keeps", "loses"), None),
        (("holds", "keeps", "unsettled"), ("undecided", "keeps", "keeps"), None),
        (("undecided", "keeps", "keeps"), ("does not hold", "keeps", "keeps"), None),
    ],
)
def test_only_an_arm_that_holds_and_keeps_both_shapes_is_recommended(
    cap12: tuple[str, str, str], atwork8: tuple[str, str, str], chosen: str | None
) -> None:
    arms = {
        arm: {
            "verdict": of[0],
            "smaller": {
                name: {"said": each, "why": "96%"}
                for name, each in zip(trial.SMALLER, of[1:], strict=True)
            },
        }
        for arm, of in zip(CURES, (cap12, atwork8), strict=True)
    }
    arm, why = trial.chosen(arms)
    assert arm == chosen
    if chosen is None:
        holds = "holds" in (cap12[0], atwork8[0])
        assert ("cures the load job" in why) is holds and ("neither arm" in why) is not holds
        assert ("loses at agent300" in why) is (cap12[:2] == ("holds", "loses"))


# -- how many jobs, and what is said before ------------------------------------------------------


def batch_of(made: Maker, slow: int, lost: int = 0) -> list[Job]:
    jobs = [*slow_jobs(made, slow), *fast_jobs(made, trial.JOBS_A_BATCH - slow, 0)]
    for one in jobs[trial.JOBS_A_BATCH - lost :]:
        del one.runs[TWO, 1, SHIPPED]
    return jobs


def test_the_batches_stop_by_the_count_of_slow_machines_alone(made: Maker) -> None:
    few, enough = batch_of(made, 10), batch_of(made, 11)
    assert trial.verdict([few]) == {"settled": False, "slow": 10}
    assert trial.verdict([]) == {"settled": False, "slow": 0}
    assert trial.verdict([enough])["batches_read"] == 1
    assert trial.verdict([enough, few])["jobs"] == 42  # the second was not wanted
    both = trial.verdict([few, few, enough])
    assert (both["batches_read"], both["jobs"], both["slow"]) == (2, 84, 20)
    five = trial.verdict([batch_of(made, 5)] * 2)
    assert five["slow"] == 10 and "under 11" in five["why"]
    assert {x["verdict"] for x in five["arms"].values()} == {"undecided"}
    assert five["recommended"] is None


@pytest.mark.parametrize(("lost", "said"), [(4, "holds"), (5, "undecided")])
def test_over_a_tenth_of_the_jobs_lost_or_spoiled_is_undecided(
    made: Maker, lost: int, said: str
) -> None:
    found = trial.verdict([batch_of(made, 11, lost)])
    assert found["lost_or_spoiled"] == lost and found["arms"]["cap12"]["verdict"] == said


# -- the reports and their reader ----------------------------------------------------------------


def keep(
    folder: Path, jobs: list[Job], run_id: int = 7, attempt: int = 1, commit: str = "abc1234"
) -> None:
    for one in jobs:
        of = {"run_id": run_id, "attempt": attempt, "repeat": one.repeat}
        at = folder / str(run_id) / f"late-cure-{attempt}-{one.repeat}"
        at.mkdir(parents=True)
        made_by = {"rule": trial.RULE, "reader": trial.reader_digest(), "dispatch": of}
        machine = {**made_by, "kind": "machine", **(one.machine or {})}
        (at / "machine.json").write_text(json.dumps({"commit": commit, trial.PART: machine}))
        for run, found in one.runs.items():
            report = {"commit": commit, "baseline": "b", trial.PART: {**found, **made_by}}
            (at / f"{trial.named(run)}.json").write_text(json.dumps(report))


def renumbered(jobs: list[Job]) -> list[Job]:
    """The jobs as a batch's repeats, their runs begun in the order of each."""
    out = []
    for repeat, one in enumerate(jobs, 1):
        plan = [run for block in BLOCKS for run in trial.planned(repeat, block)]
        runs = {
            run: {**one.runs[run], "started": float(at)}
            for at, run in enumerate(plan)
            if run in one.runs
        }
        out.append(Job(repeat, one.machine, runs))
    return out


def listing(folder: Path, *made: tuple[int, str], title: str = trial.TITLE) -> Path:
    path = folder / "dispatches.lst"
    path.write_text(
        json.dumps(
            [
                {"databaseId": run_id, "number": n, "displayTitle": title, "headSha": sha,
                 "event": "workflow_dispatch", "status": "completed"}
                for n, (run_id, sha) in enumerate(made)
            ]
        )
    )  # fmt: skip
    return path


FIGURES = re.compile(r"cap12|atwork8|late limit|p99|accepted|better|lost|spoiled|holds?\b")


@pytest.mark.parametrize("slow", [10, 11])
def test_no_result_is_printed_before_the_slow_count_is_settled(
    made: Maker, tmp_path: Path, capsys: pytest.CaptureFixture[str], slow: int
) -> None:
    keep(tmp_path, renumbered(batch_of(made, slow, lost=2)))
    summary = tmp_path / "summary.md"
    argv = ["read", str(tmp_path / "7")]
    # The workflow's own reader says the count alone, whatever it is.
    assert trial.main([*argv, "--this-dispatch", "--summary", str(summary)]) == 0
    told = capsys.readouterr().out
    assert f"{slow} jobs of this batch on slow machines" in told and not FIGURES.search(told)
    assert "0 of its 42 jobs are of no known group" in told
    assert summary.read_text() == told.rstrip("\n") + "\n"
    dispatches = listing(tmp_path, (7, "abc1234def"))
    assert trial.main([*argv, "--dispatches", str(dispatches)]) == 0
    told = capsys.readouterr().out
    if slow < 11:
        assert "10 jobs on slow machines, of 11" in told and not FIGURES.search(told)
    else:
        assert "cap12 recommended" in told and told.count("\n| 7, ") == 42


def test_the_count_says_how_many_machines_are_of_no_known_group(
    made: Maker, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """They are lost to the trial, so seen before a second batch is run: a cloud whose name
    is not known, and a job that left no word of its machine."""
    jobs = renumbered(batch_of(made, 8))
    for one in jobs[-7:]:
        one.machine = {"processor": "a new one", "vendor": "QEMU"}
    keep(tmp_path, jobs[1:])  # the first, a slow one, left nothing
    argv = ["read", str(tmp_path / "7")]
    assert trial.main([*argv, "--this-dispatch"]) == 0
    told = capsys.readouterr().out
    assert "7 jobs of this batch on slow machines" in told and not FIGURES.search(told)
    assert "8 of its 42 jobs are of no known group" in told
    listed = listing(tmp_path, (7, "abc1234def"))
    assert trial.main([*argv, "--dispatches", str(listed)]) == 0
    told = capsys.readouterr().out
    assert "8 of its 42 jobs are of no known group" in told and not FIGURES.search(told)


def test_a_batch_whose_reports_were_not_given_is_not_read_as_lost(
    made: Maker, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    few, enough = renumbered(batch_of(made, 8)), renumbered(batch_of(made, 11))
    listed = listing(tmp_path, (7, "abc1234d"), (8, "abc1234d"))

    def read(*folders: str) -> int:
        given = [str(tmp_path / each) for each in folders]
        return trial.main(["read", *given, "--dispatches", str(listed)])

    keep(tmp_path / "few", few, 7)
    keep(tmp_path / "second", few, 8)
    keep(tmp_path / "again", few[:1], 8, attempt=2)
    for folders, missing in ((["few"], 8), (["second"], 7), (["few", "again"], 8)):
        with pytest.raises(SystemExit, match=f"no report .* dispatch {missing}"):
            read(*folders)
        assert not capsys.readouterr().out
    assert read("few", "second") == 0
    assert "16 of 84 jobs on slow machines" in capsys.readouterr().out
    # With enough slow machines in the first, no second is read, so none is asked for.
    keep(tmp_path / "enough", enough, 7)
    assert read("enough") == 0
    assert "dispatched after the trial ended: 8" in capsys.readouterr().out


def test_two_batches_are_read_together_and_a_job_run_again_is_not(
    made: Maker, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    jobs = renumbered(batch_of(made, 8))
    keep(tmp_path / "r", jobs, 7)
    keep(tmp_path / "r", jobs, 8)
    keep(tmp_path / "r", jobs[:1], 8, attempt=2)
    listed = listing(tmp_path, (7, "abc1234d"), (8, "abc1234d"), (9, "abc1234d"))
    assert trial.main(["read", str(tmp_path / "r"), "--dispatches", str(listed)]) == 0
    told = capsys.readouterr().out
    assert "16 of 84 jobs on slow machines" in told and "**cap12: holds.**" in told
    assert "dispatched after the trial ended: 9" in told and "run again: [(8, 1)]" in told


def test_no_other_report_is_read(
    made: Maker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keep(tmp_path, [made(1)])
    path = tmp_path / "7" / "late-cure-1-1" / "install-1-cap12.json"
    good = json.loads(path.read_text())

    def refused(why: str, **changed: Any) -> None:
        path.write_text(json.dumps({**good, trial.PART: {**good[trial.PART], **changed}}))
        with pytest.raises(SystemExit, match=why):
            trial.reports([tmp_path])
        path.write_text(json.dumps(good))

    refused("no report of the rule", rule="mendari-matched-cap/1")
    refused("made with other code", reader="0" * 64)
    refused("made outside a dispatch", dispatch=None)
    refused("is repeat 43", dispatch={"run_id": 7, "attempt": 1, "repeat": 43})
    refused("the trial has none", arm="cap8")
    refused("the trial has none", round=4)
    refused("the trial has none", block="two")
    refused("given twice", round=2)
    path.write_text(json.dumps({**good, "commit": "other"}))
    with pytest.raises(SystemExit, match="one commit"):
        trial.reports([tmp_path])
    path.write_text(json.dumps({"commit": "abc1234", "parts": {}}))
    with pytest.raises(SystemExit, match="no report of the rule"):
        trial.reports([tmp_path])
    path.write_text(json.dumps(good))
    assert len(trial.reports([tmp_path])) == 16
    # The pilot's title, or a later commit's dispatch, makes none of the trial's.
    with pytest.raises(SystemExit, match="lists no dispatch"):
        trial.main(["read", str(tmp_path / "7"), "--dispatches",
                    str(listing(tmp_path, (7, "abc1234d"), title=trial.PILOT))])  # fmt: skip


def test_which_arm_is_which_is_in_the_hashed_code() -> None:
    read_by = {path.name for path in trial.READER}
    assert {"late_cure.py", "late_refusal_pairs.py", "late_refusal.py"} <= read_by
    text = Path(trial.__file__).read_text()
    assert '"MENDARI_MAX_DECISIONS": "12"' in text and '"MENDARI_DECISIONS_AT_WORK": "8"' in text


# -- the driver ----------------------------------------------------------------------------------


ONE = ["--part", "overload", "--late-cure", "cap12", "--block", INSTALL, "--round", "1"]


@pytest.mark.parametrize(
    "argv",
    [
        ["--part", "overload", "--late-cure", "cap12", "--json", "x"],
        [*ONE],
        [*ONE[:-1], "4", "--json", "x"],
        [*ONE[:-1], "0", "--json", "x"],
        ["--part", "orgs", *ONE, "--json", "x"],
        ["--part", "overload", "--block", INSTALL, "--round", "1", "--json", "x"],
        [*ONE, "--json", "x", "--shape", "two"],
        [*ONE, "--json", "x", "--factor", "0.5"],
        [*ONE, "--json", "x", "--setting", "MENDARI_TURNS=1"],
        [*ONE, "--json", "x", "--summary", "y"],
        [*ONE, "--json", "x", "--pooler"],
        [*ONE, "--json", "x", "--move-callers"],
        [*ONE, "--json", "x", "--tree", str(ROOT)],
        [*ONE, "--json", "x", "--diagnostics"],
    ],
)
def test_the_mode_is_one_fixed_experiment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    monkeypatch.setattr(job, "overload", lambda *_: pytest.fail("it ran"))
    with pytest.raises(SystemExit) as stopped:
        job.main(argv)
    assert stopped.value.code == 2 and "--late-cure is one fixed" in capsys.readouterr().err


@pytest.mark.parametrize("block", BLOCKS)
@pytest.mark.parametrize("arm", ARMS)
def test_a_run_gives_its_arm_and_block_and_judges_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arm: str, block: str
) -> None:
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    monkeypatch.setattr(job, "EXTRA_SETTINGS", {})
    monkeypatch.setattr(job, "_commit", lambda _: "unit")
    for name, value in (("GITHUB_RUN_ID", "7"), ("GITHUB_RUN_ATTEMPT", "1"), (trial.REPEAT, "4")):
        monkeypatch.setenv(name, value)

    def part(args: argparse.Namespace, *_: Any) -> Found:
        assert (args.shape, args.agent_delay_ms) == (
            BLOCKS[block].shape,
            BLOCKS[block].agent_delay_ms,
        )
        assert job.paired(args)
        assert {**job.TRIAL_SETTINGS, **trial.SETTINGS[arm]} == job.EXTRA_SETTINGS
        return {**overload_part(arm, block), "target": "direct", "failures": ["a late refusal"]}

    monkeypatch.setattr(job, "overload", part)
    monkeypatch.setattr(job, "orgs", lambda *_: pytest.fail("the overload part alone"))
    saved = tmp_path / "run.json"
    argv = ["--part", "overload", "--late-cure", arm, "--block", block, "--round", "1"]
    assert job.main([*argv, "--json", str(saved)]) == 0
    report = json.loads(saved.read_text())
    assert report["failures"] == [] and report["parts"]["overload"]["unjudged"]
    found = report[trial.PART]
    assert (found["block"], found["round"], found["arm"]) == (block, 1, arm)
    assert (found["harness"], found["ended"], found["reader"]) == ([], None, trial.reader_digest())
    assert found["dispatch"] == {"run_id": 7, "attempt": 1, "repeat": 4}


def ran(
    monkeypatch: pytest.MonkeyPatch, codes: dict[str, int], silent: str = ""
) -> list[list[str]]:
    """Have `make`'s processes end with these codes, by the run's name (0: with a report)."""
    seen: list[list[str]] = []

    def run(command: list[str], **given: Any) -> Any:
        seen.append(command)
        kept = Path(command[command.index("--json") + 1])
        assert (kept.parent / "machine.json").exists()  # before any arm ran
        assert given["stdout"] is given["stderr"] and given["stdout"].name.endswith(".log")
        code = codes.get(kept.stem, 0)
        if not code and kept.stem != silent:
            kept.write_text(json.dumps({"minutes": 1.2, trial.PART: record()}))
        return subprocess.CompletedProcess(command, code)

    monkeypatch.setattr(trial.job, "_commit", lambda _: "unit")
    monkeypatch.setattr(trial.subprocess, "run", run)
    return seen


def test_make_runs_every_run_in_its_order_whatever_one_did(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    failed, silent = "install-2-atwork8", "agent300-1-cap12"
    seen = ran(monkeypatch, {failed: 1}, silent)
    folder = tmp_path / "late-cure"
    assert trial.main(["make", "4", str(folder), INSTALL, AGENT]) == 1
    before = (folder / "machine.json").read_bytes()
    assert trial.main(["make", "4", str(folder), TWO]) == 0
    assert (folder / "machine.json").read_bytes() == before
    names = [Path(command[command.index("--json") + 1]).stem for command in seen]
    assert names == [trial.named(run) for block in BLOCKS for run in trial.planned(4, block)]
    for name in (failed, silent):
        found = json.loads((folder / f"{name}.json").read_text())[trial.PART]
        assert found["ended"] is not None and found["reader"] == trial.reader_digest()
    # The job's log is public: it says neither which run it was nor any figure.
    told = capsys.readouterr().out
    assert "ended in an error" in told and not FIGURES.search(told)


@pytest.mark.parametrize("code", [-signal.SIGINT, -signal.SIGTERM, 130, 143])
def test_a_run_a_signal_cut_is_lost_and_no_error_of_its_arm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: int
) -> None:
    second = trial.planned(4, INSTALL)[1]
    seen = ran(monkeypatch, {trial.named(second): code})
    assert trial.make(4, tmp_path, [INSTALL]) == 1
    assert len(seen) == 2 and not (tmp_path / f"{trial.named(second)}.json").exists()


def test_the_pilots_check_says_no_result(made: Maker, tmp_path: Path) -> None:
    one = made(change=late_where(*SHIPPED_LATE))
    del one.runs[TWO, 1, "cap12"]
    one.runs[AGENT, 1, "cap12"]["harness"] = ["its servers ran with other slots"]
    keep(tmp_path, [one])
    told = "\n".join(trial.pilot(tmp_path))
    assert "Reports: 14 of 15, none of two-5ms-1-cap12." in told
    assert f"Machine: {SLOW_ONE}, Microsoft Corporation; group slow." in told
    assert "- agent300-1-cap12: its servers ran with other slots" in told
    assert "- install-1-shipped: as planned" in told
    assert not re.search(r"late limit|p99|accepted|better|holds?\b|\d late", told)
    assert "none of" in "\n".join(trial.pilot(tmp_path / "nothing"))


@pytest.mark.parametrize(("given", "slept"), [((), []), ((300.0,), [0.3])])
def test_the_agent_answers_late_only_where_it_is_asked_to(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, given: tuple[float, ...], slept: list[float]
) -> None:
    import uvicorn

    from mendari import agent_kit

    made: list[Any] = []
    waited: list[float] = []
    monkeypatch.setattr(job.bench, "_own_settings", lambda *_: None)
    monkeypatch.setattr(uvicorn, "run", lambda *_, **__: None)
    monkeypatch.setattr(agent_kit, "create_app", lambda handler, **_: made.append(handler))
    monkeypatch.setattr(agent_kit, "respond", lambda *_, **__: {"answered": True})
    monkeypatch.setattr(job.bench.time, "sleep", waited.append)
    job.bench._agent(1, {}, str(tmp_path / "log"), *given)
    case = argparse.Namespace(input={"message": {"body": "a refill"}})
    assert made[0](case) == {"answered": True} and waited == slept


# -- the workflow --------------------------------------------------------------------------------


def _workflow() -> dict[Any, Any]:
    loaded = yaml.safe_load((ROOT / ".github/workflows/load.yml").read_text())
    assert isinstance(loaded, dict)
    return loaded


def test_the_runs_are_made_by_hand_beside_the_ordinary_job_on_its_site() -> None:
    workflow = _workflow()
    triggers = workflow["on"] if "on" in workflow else workflow[True]
    assert "late_cure" not in triggers["workflow_call"]["inputs"]
    asked = triggers["workflow_dispatch"]["inputs"]["late_cure"]
    assert (asked["default"], asked["options"]) == ("no", ["no", "pilot", "batch"])
    assert (
        f"|| inputs.late_cure == 'batch' && '{trial.TITLE}' "
        f"|| inputs.late_cure == 'pilot' && '{trial.PILOT}' ||" in workflow["run-name"]
    )
    jobs = workflow["jobs"]
    assert "late_cure" not in str(jobs["load"])  # the ordinary job is untouched
    runs, count = jobs["late-cure"], jobs["late-cure-count"]
    # Each choice by its name: `!= 'no'` is true of an input no caller gave, which ci.yml's own
    # dispatch, calling this workflow, does not give.
    when = (
        "github.event_name == 'workflow_dispatch' && (inputs.late_cure == 'pilot' || "
        "inputs.late_cure == 'batch') && !inputs.isolation_calibration && !inputs.matched_cap "
        "&& !inputs.org_isolation"
    )
    assert runs["if"] == when and count["if"] == f"always() && {when}"
    assert count["needs"] == "late-cure" and "permissions" not in runs
    assert runs["runs-on"] == count["runs-on"] == "ubuntu-latest"  # a standard runner, free here
    assert runs["timeout-minutes"] == 30 and runs["strategy"]["fail-fast"] is False
    pilot, batch = re.findall(r"'(\[[\d, ]+\])'", runs["strategy"]["matrix"]["repeat"])
    assert json.loads(pilot) == [1]
    assert json.loads(batch) == list(range(1, trial.JOBS_A_BATCH + 1))
    assert runs["env"][trial.REPEAT] == "${{ matrix.repeat }}"


def test_the_two_last_blocks_run_where_the_rule_says_and_nothing_is_said_in_the_log() -> None:
    jobs = _workflow()["jobs"]
    load, runs = jobs["load"]["steps"], jobs["late-cure"]["steps"]
    (at,) = [i for i, step in enumerate(load) if "--part overload" in step.get("run", "")]
    assert runs[:at] == load[:at]  # the same checkout, database and install
    step = runs[at]
    assert step["timeout-minutes"] == 26  # the reports are kept before the job's own limit
    pinned, _, free = step["run"].partition("unset MENDARI_TEST_LOAD_CPUS\n")
    bound = load[at]["run"]
    for line in bound[bound.index("cpus=$(") : bound.index("fi\n")].splitlines():
        assert line.strip() in pinned, line
    assert "install agent300 || status=1" in pinned and "two-5ms" not in pinned
    assert '--cpuset-cpus="$every" mendari-pg mendari-pgbouncer' in free
    assert free.index("docker update") < free.index("two-5ms || status=1")
    assert "nproc --all" in free and "SUMMARY" not in step["run"]
    (kept,) = [each for each in runs if "upload-artifact" in each.get("uses", "")]
    assert kept["if"] == "always()" and kept["with"]["path"] == "late-cure/"
    assert kept["with"]["name"] == "late-cure-${{ github.run_attempt }}-${{ matrix.repeat }}"
    others = [
        name
        for name, each in jobs.items()
        for step in each["steps"]
        if "upload-artifact" in step.get("uses", "")
        and step["with"]["name"].startswith("late-cure-")
    ]
    assert others == ["late-cure"]
    # What the database logged is kept in the artifact: the job's log is public.
    assert not [each for each in runs[at + 1 :] if "docker logs --tail" in each.get("run", "")]
    count = jobs["late-cure-count"]["steps"]
    (fetched,) = [each for each in count if "download-artifact" in each.get("uses", "")]
    assert fetched["with"]["pattern"] == "late-cure-*"
    told = count[-1]["run"]
    assert "late_cure pilot late-cure-reports" in told
    assert "late_cure read late-cure-reports --this-dispatch" in told


def test_the_rule_is_written_with_the_figures_the_reader_uses() -> None:
    note = " ".join((ROOT / "notes/plans/e3-trials/late-cure.md").read_text().split())
    assert trial.RULE in note
    for name in (*trial.SLOW_PROCESSORS, *trial.AWS_PROCESSORS):
        assert f"`{name}`" in note
    assert (trial.JOBS_A_BATCH, trial.ENOUGH_SLOW, trial.MOST_BATCHES) == (42, 11, 2)
    assert "Batch 1 is 42 jobs. If at least 11 are" in note
    assert (trial.SLOW_HELD, trial.AZURE_HELD, trial.AWS_MOST) == (15, 30, 1)
    assert (trial.SLOW_BROKEN, trial.AZURE_BROKEN, trial.SHIPPED_LATE_LEAST) == (7, 10, 5)
    assert (trial.ERRORS_WIDE, trial.USEFUL, trial.USEFUL_SMALLER) == (2.1, 0.95, 0.9)
    assert first.WINDOW_S  # the module whose dispatch reader this one uses is not changed by it
