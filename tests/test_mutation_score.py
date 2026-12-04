# SPDX-License-Identifier: Apache-2.0
"""The gate code's mutation score (`scripts/check_mutants.py`, `tests/baselines/mutation.json`):
how a mutant is named so that an edit elsewhere renames nothing, how mutmut's verdicts are held to
the file, how a record is tied to the code its reason rests on, mutmut's own settings, the file
the repository keeps, and that its floor is not lower than the merge base held, nor a record
new for code that did not change. mutmut itself runs in CI's job `mutation`."""

from __future__ import annotations

import ast
import contextlib
import functools
import importlib.metadata
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tokenize
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from packaging.version import Version

from tests.support.git_repo import git_in
from tests.support.merge_base import merge_bases, text_at, texts_at_merge_bases

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests" / "baselines" / "mutation.json"
GATE = ("src/mendari/core/policy.py", "src/mendari/core/spec.py")


def _script() -> Any:
    spec = importlib.util.spec_from_file_location(
        "check_mutants", ROOT / "scripts" / "check_mutants.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look their own module up by name
    spec.loader.exec_module(module)
    return module


check = _script()
CLICK = "\N{LATIN LETTER LATERAL CLICK}"  # mutmut's separator of a class and its method


def mutant(name: str, before: str, after: str, code: int | None) -> Any:
    """One of mutmut's mutants, with the report a session that gave `code` writes."""
    function = check.function_of(name)
    if code not in check.FROM_A_SESSION:
        return check.Mutant(name, function, before, after, code)
    failed = 1 if code in check.KILLED else 0
    report = check.Report(code, failed, 0 if code == 5 else 3, 1.0)
    return check.Mutant(name, function, before, after, code, report=report)


def ran(seconds: float, exitstatus: int = 0) -> Any:
    """A session the check ran alone, `seconds` long, and the report it wrote: its tests passed,
    or (exit 1 or 3) one failed."""
    failed = 1 if exitstatus in check.KILLED else 0
    return check.Session(check.Report(exitstatus, failed, 3, seconds * 0.9), seconds)


def equivalent(function: str, before: str, after: str, reason: str = "x" * 30) -> Any:
    return check.Equivalent(function, before, after, reason)


def test_a_mutant_is_named_by_its_function_and_its_mutation_not_its_number() -> None:
    assert check.function_of("mendari.core.policy.x_apply_policy__mutmut_17") == (
        "mendari.core.policy.apply_policy"
    )
    assert check.function_of(f"mendari.core.spec.x{CLICK}Question{CLICK}labels__mutmut_2") == (
        "mendari.core.spec.Question.labels"
    )
    diff = "\n".join(
        [
            "--- src/mendari/core/policy.py",
            "+++ src/mendari/core/policy.py",
            "@@ -1,4 +1,4 @@",
            " def stricter(one: Gate, other: Gate) -> Gate:",
            '     """The stricter of two gates."""',
            "-    return max(one, other, key=GATES.index)",
            "+    return max(one, other, key=None)",
        ]
    )
    assert check.mutation_of(diff) == (
        "return max(one, other, key=GATES.index)",
        "return max(one, other, key=None)",
    )
    # Indented again, as a function moved into a class would be: the same mutation.
    assert check.mutation_of(diff.replace("-    return", "-        return")) == (
        check.mutation_of(diff)
    )
    one = mutant("mendari.core.policy.x_stricter__mutmut_1", "a", "b", 1)
    two = mutant("mendari.core.policy.x_stricter__mutmut_9", "a", "b", 1)
    assert one.key == two.key  # renumbered by an edit above it: still the same mutant
    # A line is what mutmut ends at a newline: a form feed or U+0085 in a string ends none
    # (`str.splitlines` ended one there, and a mutation's words after it were lost).
    for separator in ("\x0c", "\x85", "\u2028"):
        split = diff.replace("GATES.index", f"'a{separator}b'")
        assert check.mutation_of(split) == (
            f"return max(one, other, key='a{separator}b')",
            "return max(one, other, key=None)",
        ), repr(separator)


def test_identical_mutations_of_one_function_are_told_apart_by_their_order() -> None:
    """The same mutation of the same text, at two places of one function (an `outcome = ...`
    written twice): each is named by which it is, in the function's order, which mutmut's
    numbers follow (compared as numbers: 2 before 10)."""
    found = check.counted(
        [
            mutant("m.x_f__mutmut_10", "x = 1", "x = None", 0),
            mutant("m.x_f__mutmut_2", "x = 1", "x = None", 1),
            mutant("m.x_g__mutmut_1", "x = 1", "x = None", 1),
        ]
    )
    assert [(m.name, m.occurrence, m.of) for m in found] == [
        ("m.x_f__mutmut_2", 1, 2),
        ("m.x_f__mutmut_10", 2, 2),
        ("m.x_g__mutmut_1", 1, 1),
    ]
    assert found[1].said() == "m.f: x = 1 -> x = None (2 of 2)"
    held = check.Baseline(floor=100.0, equivalent=[equivalent("m.f", "x = 1", "x = None")])
    held.equivalent[0].occurrence = 2  # the second survives, and is the one recorded
    verdict = check.judge(found, held)
    assert (verdict.killed, verdict.equivalent, verdict.failures(held.floor)) == (2, 1, [])


def test_each_verdict_is_counted_and_only_killed_or_survived_holds() -> None:
    mutants = [
        mutant("m.x_f__mutmut_1", "a > b", "a >= b", 1),  # killed
        mutant("m.x_f__mutmut_2", "a and b", "a or b", 3),  # pytest's internal error: killed
        mutant("m.x_f__mutmut_3", "x = 1", "x = 2", 0),  # survived, recorded
        mutant("m.x_g__mutmut_1", "return 1", "return 2", 33),  # no test reaches it, recorded
    ]
    held = check.Baseline(
        floor=100.0,
        equivalent=[
            equivalent("m.f", "x = 1", "x = 2"),
            equivalent("m.g", "return 1", "return 2"),
        ],
    )
    verdict = check.judge(mutants, held)
    assert (verdict.mutants, verdict.killed, verdict.equivalent) == (4, 2, 2)
    assert verdict.score == 100.0
    assert verdict.failures(held.floor) == []


def test_a_survivor_not_recorded_fails_named_by_its_function_and_mutation() -> None:
    mutants = [
        mutant("m.x_f__mutmut_1", "a > b", "a >= b", 1),
        mutant("m.x_f__mutmut_2", "return a", "return None", 0),
        mutant(f"m.x{CLICK}C{CLICK}h__mutmut_4", "if x:\nreturn 1", "if not x:\nreturn 1", 5),
    ]
    held = check.Baseline(floor=30.0, equivalent=[])
    verdict = check.judge(mutants, held)
    assert verdict.score == pytest.approx(100 / 3)
    assert verdict.failures(held.floor) == [
        "survives: m.f: return a -> return None (survived)",
        "survives: m.C.h: if x: / return 1 -> if not x: / return 1 (no tests)",
    ]
    assert verdict.failures(50.0)[-1] == "the score, 33.33%, is under its floor 50.00%"


def test_a_record_that_a_test_kills_or_that_matches_nothing_fails() -> None:
    mutants = [mutant("m.x_f__mutmut_1", "a > b", "a >= b", 1)]
    held = check.Baseline(
        floor=0.0,
        equivalent=[
            equivalent("m.f", "a > b", "a >= b"),  # a test kills it: not equivalent
            equivalent("m.f", "gone", "since"),  # the code it named changed
            equivalent("m.f", "a > b", "a >= b", reason="same"),  # no reason worth the name
        ],
    )
    failures = check.judge(mutants, held).failures(held.floor)
    assert "recorded as equivalent, and a test kills it: m.f: a > b -> a >= b" in failures
    assert "recorded as equivalent, and no mutant is: m.f: gone -> since" in failures
    assert "recorded as equivalent with no reason: m.f: a > b -> a >= b" in failures


def test_a_mutant_mutmut_stopped_is_judged_only_by_its_tests_run_again_alone() -> None:
    """mutmut stops a mutant's tests at 15 times what they take plus 15 s, and a busy machine
    stops a survivor's first: they all run, where a killed mutant's stop at the first failure.
    Counted as a kill, three real survivors passed at 100% (the re-check's finding 1). A mutant
    mutmut stopped is now no verdict until its tests run again alone; one not run again fails,
    and so does a crash of mutmut's own runner (255), whatever mutmut's table calls it."""
    held = check.Baseline(floor=100.0, equivalent=[])
    for code in (-24, 24, 36, 152):
        stopped = [mutant("m.x_f__mutmut_1", "position += 2", "position -= 2", code)]
        assert check.judge(stopped, held).failures(held.floor) == [
            "mutmut stopped its tests at its limits, and they were not run again alone: "
            "m.f: position += 2 -> position -= 2",
            "the score, 0.00%, is under its floor 100.00%",
        ]
    crashed = [mutant("m.x_f__mutmut_1", "a", "b", 255)]
    assert check.judge(crashed, held).failures(held.floor)[0] == (
        "no verdict that holds on any machine: m.f: a -> b (crashed)"
    )


def scripted(*sessions: Any) -> tuple[Any, list[tuple[str, float]]]:
    """A runner that gives `sessions` in turn, and what it was asked: each run's mutant ("" for
    the code as it is) and limit."""
    asked: list[tuple[str, float]] = []
    queue = list(sessions)

    def run(name: str, tests: Any, limit: float) -> Any:
        asked.append((name, limit))
        return queue.pop(0)

    return run, asked


STOPPED = "m.x_f__mutmut_1"


def test_a_stopped_survivor_run_again_alone_is_a_survivor() -> None:
    """The re-check's case: a survivor stopped on a busy machine runs again alone, after the
    same tests on the code as it is set its limit, and survives: not recorded, it fails as a
    survivor; recorded as equivalent, it is one."""
    run, asked = scripted(ran(7.5), ran(7.9))
    found = check.rerun(mutant(STOPPED, "a", "b", -24), ["t1", "t2"], run)
    assert (found.code, found.hangs, found.verdict) == (0, False, "survived")
    assert found.alone == (
        "run again alone: survived in 7.9 s (its tests on the code as it is: 7.5 s)"
    )
    assert asked == [("", check.CLEAN_LIMIT_S), (STOPPED, 60.0)]  # 5 times 7.5 s: the floor
    unheld = check.Baseline(floor=100.0, equivalent=[])
    assert check.judge([found], unheld).survivors == [
        "m.f: a -> b (survived; run again alone: survived in 7.9 s (its tests on the code as it "
        "is: 7.5 s))"
    ]
    recorded = check.Baseline(floor=100.0, equivalent=[equivalent("m.f", "a", "b")])
    verdict = check.judge([found], recorded)
    assert (verdict.equivalent, verdict.failures(recorded.floor)) == (1, [])
    killed = check.rerun(
        mutant(STOPPED, "a", "b", -24),
        ["t1"],
        scripted(ran(1.0), ran(0.4, 1))[0],
    )
    assert (killed.verdict, check.judge([killed], unheld).killed) == ("killed", 1)


def test_a_mutant_that_hangs_alone_too_is_detected_and_named() -> None:
    """Stopped at its own limit too, alone, while the same tests on the code as it is, run once
    more, end within half as much again as before: the machine was no slower, the mutant made a
    loop endless. Recorded
    as hanging (`hangs`), it is detected, as PIT and Stryker count a timeout, and named in the
    summary."""
    run, asked = scripted(ran(2.0), check.Session(None, 60.0, True), ran(2.1))
    found = check.rerun(mutant(STOPPED, "position += 2", "position -= 2", -24), ["t"], run)
    assert (found.hangs, found.verdict) == (True, "hangs")
    assert asked == [("", check.CLEAN_LIMIT_S), (STOPPED, 60.0), ("", check.CLEAN_LIMIT_S)]
    loop = "the loop over the tokens never advances: position only falls"
    held = check.Baseline(
        floor=100.0,
        equivalent=[],
        hangs=[check.Hang("m.f", "position += 2", "position -= 2", loop)],
    )
    verdict = check.judge([found], held)
    assert (verdict.killed, verdict.hung, verdict.failures(held.floor)) == (
        1,
        ["m.f: position += 2 -> position -= 2"],
        [],
    )
    text = check.summary(verdict, held, [])
    assert (
        "1 mutants mutmut stopped at its limits, or whose verdict nothing confirmed, were to be "
        "run again alone"
    ) in text
    assert (
        "Of those that hang there too, 1 are recorded with the loop each makes endless (`hangs`), "
        "and detected as a kill is, and 0 are not, and fail:"
    ) in text
    assert (
        "- m.f: position += 2 -> position -= 2: run again alone, stopped at 60 s, 5 times what "
        "its tests take on the code as it is (2.0 s before, 2.1 s after)"
    ) in text


def test_a_mutant_that_hangs_fails_unless_a_record_names_it_with_its_loop() -> None:
    """A mutant whose tests ran past their limit alone too, the machine no slower, was counted a
    kill on timing alone, no test having failed: a session given no time at all read as a hang,
    and so as killed, at 100% (the second re-check's finding 4). None of the gate code's
    mutants hangs (2,134 on 2026-12-03, `hangs` empty), so a hang is held as an equivalent is:
    it fails unless `hangs` in the file names it, with its reason (the loop it makes endless),
    and no kill rests on time. A record of a hang whose tests end, or that matches no mutant,
    fails too."""
    run, _ = scripted(ran(2.0), check.Session(None, 60.0, True), ran(2.1))
    found = check.rerun(mutant(STOPPED, "position += 2", "position -= 2", -24), ["t"], run)
    assert found.verdict == "hangs"
    unheld = check.Baseline(floor=0.0, equivalent=[])
    verdict = check.judge([found], unheld)
    assert verdict.killed == 0
    failures = verdict.failures(unheld.floor)
    assert failures == [
        f"hangs, and no record names it: m.f: position += 2 -> position -= 2 ({found.alone}): "
        "record it under `hangs`, with the loop it makes endless, or make its tests end"
    ]
    assert (
        "Of those that hang there too, 0 are recorded with the loop each makes endless (`hangs`), "
        "and detected as a kill is, and 1 are not, and fail:"
    ) in check.summary(verdict, unheld, failures)
    loop = "the loop over the tokens never advances: position only falls"
    hang = check.Hang("m.f", "position += 2", "position -= 2", loop)
    held = check.Baseline(floor=100.0, equivalent=[], hangs=[hang])
    verdict = check.judge([found], held)
    assert (verdict.killed, verdict.hung, verdict.failures(held.floor)) == (
        1,
        ["m.f: position += 2 -> position -= 2"],
        [],
    )
    ends = mutant(STOPPED, "position += 2", "position -= 2", 1)  # killed by a test, at once
    gone = check.Hang("m.f", "gone", "since", loop)
    held = check.Baseline(floor=0.0, equivalent=[], hangs=[hang, gone])
    assert check.judge([ends], held).failures(0.0) == [
        "recorded as hanging, and its tests end: m.f: position += 2 -> position -= 2 (killed)",
        "recorded as hanging, and no mutant is: m.f: gone -> since",
    ]


def test_a_recorded_hang_is_said_to_end_only_where_its_tests_ran_to_a_verdict() -> None:
    """ "Recorded as hanging, and its tests end" was said of every mutant under `hangs` whose
    verdict was not a hang: of one mutmut stopped that was not run again too (the budget spent,
    or more than `MOST_RUN_AGAIN` to run again), where nothing ran (the third re-check's finding
    5). It is said only where a run ended with a verdict (killed, survived, no tests); a mutant
    not run again, or whose run again gave no verdict, fails as that, and only as that."""
    loop = "the loop over the tokens never advances: position only falls"
    held = check.Baseline(floor=100.0, equivalent=[], hangs=[check.Hang("m.f", "a", "b", loop)])
    clock = Clock()
    spent = check.Budget(0.0, clock=clock)
    (not_run,) = check.run_again(
        [mutant(STOPPED, "a", "b", -24)], lambda name: ["t"], scripted()[0], spent
    )
    assert check.judge([not_run], held).failures(held.floor) == [
        "mutmut stopped its tests at its limits, and they were not run again alone: m.f: a -> b "
        "(not run again: the budget for running again, 0 s, was spent)",
        "the score, 0.00%, is under its floor 100.00%",
    ]
    # Nor does the summary say of it that it is "judged by that run": it did not run again.
    text = check.summary(check.judge([not_run], held), held, [])
    assert "are judged by that run" not in text
    assert (
        "1 mutants mutmut stopped at its limits, or whose verdict nothing confirmed, were to be "
        "run again alone: each that ran again to its end is judged by that run, and each that did "
        "not fails, named with why."
    ) in text
    most = check.MOST_RUN_AGAIN
    many = [
        mutant(f"m.x_f__mutmut_{n}", "a" if n == 1 else f"a{n}", "b", -24)
        for n in range(1, most + 3)
    ]
    failures = check.judge(check.run_again(many, lambda name: ["t"]), held).failures(0.0)
    assert not [line for line in failures if line.startswith("recorded as hanging")]
    assert failures[0].startswith(f"{most + 2} mutants to run again alone, more than {most}")
    no_verdict = check.rerun(mutant(STOPPED, "a", "b", -24), ["t"], scripted(ran(3.0, 1))[0])
    assert check.judge([no_verdict], held).failures(0.0) == [
        "no verdict that holds on any machine: m.f: a -> b (not run; run again alone, its tests "
        "on the code as it is did not pass (pytest's exit 1, 1 failed): no verdict)"
    ]
    for code, said in ((1, "killed"), (0, "survived"), (5, "no tests")):
        ended = check.judge([mutant(STOPPED, "a", "b", code)], held).failures(0.0)
        assert f"recorded as hanging, and its tests end: m.f: a -> b ({said})" in ended, code


def test_a_machine_that_slows_runs_the_mutant_again_and_never_makes_a_hang() -> None:
    """Stopped while the tests on the code as it is then take longer than its limit allows: the
    machine slowed, so the mutant runs again with the limit they now give; it then ends, and its
    verdict is the tests'. A machine that keeps slowing gives no verdict, which fails."""
    run, asked = scripted(
        ran(14.0),
        check.Session(None, 70.0, True),  # stopped at 70 s
        ran(30.0),  # more than half as much again as 14 s: the machine slowed
        ran(12.0),  # alone again, at 150 s: it survives
    )
    found = check.rerun(mutant(STOPPED, "a", "b", -24), ["t"], run)
    assert (found.verdict, [limit for _, limit in asked]) == (
        "survived",
        [check.CLEAN_LIMIT_S, 70.0, check.CLEAN_LIMIT_S, 150.0],
    )
    slowing = [ran(4.0)]
    for after in (10.0, 20.0, 40.0):  # each more than half as much again as the one before
        slowing += [check.Session(None, 1.0, True), ran(after)]
    found = check.rerun(mutant(STOPPED, "a", "b", -24), ["t"], scripted(*slowing)[0])
    assert (found.verdict, found.alone) == (
        "not run",
        "run again alone 3 times, each stopped as the machine slowed: no verdict",
    )
    assert check.judge([found], check.Baseline(floor=0.0, equivalent=[])).failures(0.0) == [
        "no verdict that holds on any machine: m.f: a -> b (not run; run again alone 3 times, "
        "each stopped as the machine slowed: no verdict)"
    ]


@pytest.mark.parametrize(
    ("clean", "said"),
    [
        (ran(3.0, 1), "did not pass (pytest's exit 1, 1 failed)"),  # on the code as it is
        (check.Session(None, 3.0), "wrote no report"),
        (check.Session(None, 900.0, True), "ran past 900 s"),
    ],
)
def test_a_mutant_whose_tests_fail_on_the_code_as_it_is_alone_has_no_verdict(
    clean: Any, said: str
) -> None:
    found = check.rerun(mutant(STOPPED, "a", "b", -24), ["t"], scripted(clean)[0])
    assert (found.verdict, found.alone) == (
        "not run",
        f"run again alone, its tests on the code as it is {said}: no verdict",
    )
    alone = check.rerun(mutant(STOPPED, "a", "b", -24), [], scripted()[0])
    assert alone.alone == "mutmut records no test that reaches it"


def test_a_hang_is_read_with_a_tolerance_and_a_lower_multiple() -> None:
    """The run after a stopped mutant had to be no slower at all than the run before, so a
    clean run a fiftieth slower sent a mutant that truly hangs round again, and three in a row
    left it with no verdict (4.3% of the time, 8.5 minutes each on CI's scale: the second
    re-check's finding 5). The run after may now take half as much again as the run before, and
    a mutant is given 5 times what its tests take on the code as it is, not 20: mutmut has
    already given it 15 times what they take, and a hang is now held only by its record."""
    sessions = [ran(14.0)]
    for after in (14.2, 14.3, 14.4):
        sessions += [check.Session(None, 70.0, True), ran(after)]
    run, asked = scripted(*sessions)
    found = check.rerun(mutant(STOPPED, "position += 2", "position -= 2", -24), ["t"], run)
    assert (found.verdict, [limit for _, limit in asked]) == (
        "hangs",
        [check.CLEAN_LIMIT_S, 70.0, check.CLEAN_LIMIT_S],
    )
    assert found.alone == (
        "run again alone, stopped at 70 s, 5 times what its tests take on the code as it is "
        "(14.0 s before, 14.2 s after)"
    )
    slowed = [ran(14.0), check.Session(None, 70.0, True), ran(21.1)]
    slowed += [ran(20.0)]  # half as much again and more: the machine slowed
    run, asked = scripted(*slowed)
    found = check.rerun(mutant(STOPPED, "a", "b", -24), ["t"], run)
    assert (found.verdict, [limit for _, limit in asked]) == (
        "survived",
        [check.CLEAN_LIMIT_S, 70.0, check.CLEAN_LIMIT_S, 105.5],
    )


class Clock:
    """A clock a scripted runner moves on by each session's seconds."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def timed(clock: Clock, *sessions: Any) -> tuple[Any, list[tuple[str, float]]]:
    """`scripted`, each session moving `clock` on by its seconds."""
    run, asked = scripted(*sessions)

    def moving(name: str, tests: Any, limit: float) -> Any:
        done = run(name, tests, limit)
        clock.now += done.seconds
        return done

    return moving, asked


def test_the_runs_again_have_a_budget_and_name_each_mutant_they_did_not_run() -> None:
    """Nothing bounded the time the runs again took, and the job's 30 minutes ended them
    without a word: three mutants that hang took 25 minutes (the second re-check's finding 5).
    They now share a budget (CI's job gives what is left of its own time, `--budget`): a
    session's limit is cut to what is left of it, and a mutant whose run again the budget did
    not hold is not run again, and fails, named, with why."""
    clock = Clock()
    budget = check.Budget(100.0, clock=clock)
    stopped = [mutant(f"m.x_f__mutmut_{n}", f"a{n}", "b", -24) for n in (1, 2, 3, 4)]
    run, asked = timed(
        clock,
        *[ran(14.0), ran(14.0)] * 2,  # two run again: 56 s
        ran(14.0),  # the third's clean run: 70 s, and 30 s left
        check.Session(None, 30.0, True),  # stopped at 30 s, the budget's, not its own 70
    )
    found = check.run_again(stopped, lambda name: ["t"], run, budget)
    assert [limit for _, limit in asked][-1] == 30.0
    assert [m.verdict for m in found] == ["survived", "survived", "timed out", "timed out"]
    said = "not run again in full: the budget for running again, 100 s, was spent"
    assert [m.alone for m in found[2:]] == [
        said,
        "not run again: the budget for running again, 100 s, was spent",
    ]
    failures = check.judge(found, check.Baseline(floor=0.0, equivalent=[])).failures(0.0)
    assert failures == [
        "survives: m.f: a1 -> b (survived; run again alone: survived in 14.0 s (its tests on the "
        "code as it is: 14.0 s))",
        "survives: m.f: a2 -> b (survived; run again alone: survived in 14.0 s (its tests on the "
        "code as it is: 14.0 s))",
        "mutmut stopped its tests at its limits, and they were not run again alone: m.f: a3 -> b "
        f"({said})",
        "mutmut stopped its tests at its limits, and they were not run again alone: m.f: a4 -> b "
        "(not run again: the budget for running again, 100 s, was spent)",
    ]


def test_only_the_mutants_mutmut_stopped_run_again_and_too_many_run_none() -> None:
    mutants = [
        mutant("m.x_f__mutmut_1", "a", "b", 1),
        mutant("m.x_f__mutmut_2", "c", "d", -24),
        mutant("m.x_f__mutmut_3", "e", "f", 0),
    ]
    run, asked = scripted(ran(1.0), ran(0.5, 1))
    found = check.run_again(mutants, lambda name: [f"{name}::test"], run)
    assert [m.verdict for m in found] == ["killed", "killed", "survived"]
    assert [name for name, _ in asked] == ["", "m.x_f__mutmut_2"]
    most = check.MOST_RUN_AGAIN
    many = [mutant(f"m.x_f__mutmut_{n}", f"a{n}", "b", -24) for n in range(1, most + 2)]
    assert check.run_again(many, lambda name: ["t"], scripted()[0]) == many  # none run
    held = check.Baseline(floor=0.0, equivalent=[])
    assert check.judge(many, held).failures(0.0) == [
        f"{most + 1} mutants to run again alone, more than {most}, and none was run again: "
        f"{most + 1} mutmut stopped at its limits (its limits or the machine were wrong), 0 whose "
        "verdict no report of this run of mutmut confirms (`mutants/` holds another run's): run "
        "mutmut again, on a fresh `mutants/` and a quieter machine",
        *(
            "mutmut stopped its tests at its limits, and they were not run again alone: "
            f"m.f: a{n} -> b"
            for n in range(1, most + 2)
        ),
    ]


def test_a_session_s_verdict_is_what_it_wrote_and_its_limit_stops_all_it_started(
    tmp_path: Path,
) -> None:
    """A mutant's tests run alone in a process group of their own: what they say is the report
    the session wrote where `MENDARI_MUTANT_REPORT` names, for the mutant it was run for, never
    the process's exit (mutmut's runner raising exits 1, a kill); at its limit the whole group is
    stopped, what its tests started too."""
    result = tmp_path / "report.json"
    said = {"format": check.REPORT_FORMAT, "mutant": "m.x_f__mutmut_1", "exitstatus": 1}
    said |= {"failed": 2, "collected": 3, "seconds": 0.01}
    writes = (
        "import json, os\n"
        f"open(os.environ['MENDARI_MUTANT_REPORT'], 'w').write(json.dumps({said!r}))\n"
        "raise SystemExit(0)\n"
    )
    wrote = [sys.executable, "-c", writes]
    found = check.session(wrote, result, 30.0, "m.x_f__mutmut_1", cwd=tmp_path)
    assert found.report == check.Report(1, 2, 3, 0.01) and found.code == 1
    assert check.session(wrote, result, 30.0, "m.x_f__mutmut_2", cwd=tmp_path).code is None
    result.unlink()
    exited = [sys.executable, "-c", "raise SystemExit(1)"]
    assert check.session(exited, result, 30.0, cwd=tmp_path).code is None  # wrote nothing
    child = tmp_path / "child.pid"
    started = [
        sys.executable,
        "-c",
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(child)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n",
    ]
    stopped = check.session(started, result, 3.0, cwd=tmp_path)
    assert (stopped.code, stopped.stopped) == (None, True) and 3.0 <= stopped.seconds < 30
    pid = int(child.read_text())
    for _ in range(300):  # the stopped child is reaped by init, a moment after (30 s at most)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail(f"the session's child {pid} was left running")


def test_a_kill_is_counted_only_where_the_session_s_own_report_says_a_test_failed() -> None:
    """mutmut reads a kill from the exit code of the process it forks for a mutant, 1 or 3, and
    its own code raising in that process before any test runs exits 1 too: under a CPU-time
    limit lower than the one mutmut asks for, `resource.setrlimit` raised there, and a survivor
    read as killed with no test run, at 100% (the second re-check's finding 2). Every verdict a
    session gives is now taken from the session's own report of this run of mutmut (`tests/
    support/mutant_sessions.py`: pytest's exit status, how many tests failed and were collected,
    how long it ran), and only where it confirms mutmut's code: the same exit status, a test
    failed for a kill, and none for a survivor. Anything else is unconfirmed, and is run again
    alone, as a stop is."""
    held = check.Baseline(floor=100.0, equivalent=[])
    child = check.Mutant("m.x_f__mutmut_1", "m.f", "a", "b", 1)  # exited 1; no session's report
    assert check.judge([child], held).killed == 0
    assert child.verdict == "unconfirmed"
    assert check.judge([child], held).failures(held.floor)[0] == (
        "mutmut's verdict is not confirmed, and it was not run again alone: m.f: a -> b (exit 1, "
        "and no report of its session from this run of mutmut)"
    )

    def judged(code: int, report: Any) -> str:
        return check.Mutant("m.x_f__mutmut_1", "m.f", "a", "b", code, report=report).verdict

    said = check.Report
    assert judged(1, said(1, 1, 3, 2.0)) == "killed"
    assert judged(3, said(3, 1, 3, 2.0)) == "killed"  # a test failed, then pytest's own error
    assert judged(0, said(0, 0, 3, 2.0)) == "survived"
    assert judged(5, said(5, 0, 0, 2.0)) == "no tests"
    unconfirmed = [
        judged(1, said(1, 0, 3, 2.0)),  # pytest's exit 1, and no test failed (a hook's)
        judged(3, said(3, 0, 3, 2.0)),  # pytest's internal error, no test failed
        judged(1, said(0, 0, 3, 2.0)),  # the session passed, and its process exited 1
        judged(0, said(1, 1, 3, 2.0)),
        judged(0, said(0, 0, 0, 2.0)),  # passed, and nothing collected
        judged(5, said(5, 0, 2, 2.0)),
    ]
    assert unconfirmed == ["unconfirmed"] * len(unconfirmed)


def test_an_unconfirmed_verdict_is_run_again_alone_and_judged_by_that_run() -> None:
    """The second re-check's reproduction, as the check now reads it: a survivor whose process
    exited 1 before its tests ran has no report of this run of mutmut (the one its folder holds
    is the run before's, which another name ties to that run). Unconfirmed, it is run again
    alone; it survives there, and fails as a survivor. One run again whose own report still
    confirms nothing gives no verdict, and fails."""
    child = check.Mutant("m.x_f__mutmut_3", "m.f", "a", "b", 1)
    run, asked = scripted(ran(7.5), ran(7.9))
    (found,) = check.run_again([child], lambda name: ["t1", "t2"], run)
    assert [name for name, _ in asked] == ["", "m.x_f__mutmut_3"]
    assert (found.verdict, found.again) == ("survived", True)
    held = check.Baseline(floor=100.0, equivalent=[])
    assert (
        check.judge([found], held)
        .failures(held.floor)[0]
        .startswith("survives: m.f: a -> b (survived; run again alone: survived in 7.9 s")
    )
    hooked = check.Session(check.Report(1, 0, 2, 1.0), 1.5)  # exit 1, and no test failed
    run, _ = scripted(ran(7.5), hooked)
    (found,) = check.run_again([child], lambda name: ["t1"], run)
    assert check.judge([found], held).failures(held.floor)[0] == (
        "no verdict that holds on any machine: m.f: a -> b (unconfirmed; run again alone: "
        "unconfirmed in 1.5 s (its tests on the code as it is: 7.5 s))"
    )


def test_mutmut_s_no_tests_is_confirmed_by_its_own_record_of_tests() -> None:
    """mutmut's "no tests" (33) comes from no session: its record of which tests reach a
    function lists none. A cached 33 that the record, read now, contradicts (it lists tests, as
    after new tests reached the function) is unconfirmed, and run again alone."""
    unreached = check.Mutant("m.x_f__mutmut_1", "m.f", "a", "b", 33, tests=0)
    assert unreached.verdict == "no tests"
    reached = check.Mutant("m.x_f__mutmut_1", "m.f", "a", "b", 33, tests=2)
    assert reached.verdict == "unconfirmed"
    held = check.Baseline(floor=0.0, equivalent=[])
    assert check.judge([reached], held).failures(0.0) == [
        "mutmut's verdict is not confirmed, and it was not run again alone: m.f: a -> b "
        "(mutmut's own record lists 2 tests that reach its function)"
    ]
    run, asked = scripted(ran(3.0), ran(1.0, 1))
    (found,) = check.run_again([reached], lambda name: ["t1", "t2"], run)
    assert (found.verdict, len(asked)) == ("killed", 2)


def under_a_mutant(
    folder: Path, *arguments: str, mutant: str = "m.x_f__mutmut_1", report: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """pytest run on `folder` (its root folder) under `mutant`, as mutmut runs a mutant's tests,
    with only the plugin that writes a session's report: where `report` names, or mutmut's."""
    environment = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("MENDARI_", "PYTEST_", "MUTANT_UNDER_TEST"))
    }
    environment["MUTANT_UNDER_TEST"] = mutant
    if report is not None:
        environment["MENDARI_MUTANT_REPORT"] = str(report)
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    plugin = ["-p", "tests.support.mutant_sessions", "--rootdir", str(folder)]
    return subprocess.run(
        [*command, *plugin, *arguments, str(folder)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
    )


def test_a_session_under_a_mutant_reports_what_pytest_says_of_it(tmp_path: Path) -> None:
    """Under mutmut, each session of a mutant's tests writes, as it ends, pytest's own word on
    it to `mendari-sessions/<mutant>.json` in its root folder (mutmut's `mutants/`): the exit
    status pytest returns (after every other hook of the session's end, one of which may set
    it), how many tests failed (an error in a fixture is a failure) and were collected, and how
    long it ran. A session that only collects, or that is not a mutant's, writes nothing; the
    check's own sessions write where `MENDARI_MUTANT_REPORT` names."""
    from tests.support import mutant_sessions

    assert (check.REPORTS, check.REPORT_FORMAT, check.REPORTS_RUN) == (
        mutant_sessions.FOLDER,
        mutant_sessions.FORMAT,
        mutant_sessions.RUN,
    )
    mixed = tmp_path / "mixed"
    mixed.mkdir()
    (mixed / "test_mixed.py").write_text(
        "import pytest\n"
        "def test_passes():\n    pass\n"
        "def test_fails():\n    assert False\n"
        "@pytest.fixture\n"
        "def broken():\n    raise RuntimeError('in its setup')\n"
        "def test_errors(broken):\n    pass\n"
    )
    ran = under_a_mutant(mixed)
    path = mixed / "mendari-sessions" / "m.x_f__mutmut_1.json"
    found = check.read_report(path, "m.x_f__mutmut_1")
    assert found is not None and ran.returncode == 1, ran.stdout + ran.stderr
    assert (found.exitstatus, found.failed, found.collected) == (1, 2, 3)
    assert 0 < found.seconds < 60
    assert check.read_report(path, "m.x_f__mutmut_2") is None  # another mutant's: none
    passing = tmp_path / "passing"
    passing.mkdir()
    (passing / "test_passing.py").write_text("def test_passes():\n    pass\n")
    report = tmp_path / "report.json"
    ran = under_a_mutant(passing, "--collect-only", report=report)
    assert ran.returncode == 0 and not report.exists()  # it tested nothing
    ran = under_a_mutant(passing, report=report)
    found = check.read_report(report, "m.x_f__mutmut_1")
    assert found is not None and (found.exitstatus, found.failed, found.collected) == (0, 0, 1)
    assert ran.returncode == 0 and not (passing / "mendari-sessions").exists()
    ran = under_a_mutant(passing, mutant="stats")  # mutmut's own session, not a mutant's
    assert ran.returncode == 0 and not (passing / "mendari-sessions").exists()
    (passing / "conftest.py").write_text(  # as the pin of what a writer writes can
        "import pytest\n"
        "@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_sessionfinish(session):\n"
        "    session.exitstatus = pytest.ExitCode.TESTS_FAILED\n"
    )
    ran = under_a_mutant(passing, report=report)
    found = check.read_report(report, "m.x_f__mutmut_1")
    assert found is not None and (found.exitstatus, found.failed) == (1, 0) == (ran.returncode, 0)
    assert not check.confirms(found, 1)  # exit 1, and no test failed


# mutmut's own run, as its fork runner makes it (mutmut 3.8.1, `workers/isolation.py`): the
# forced-fail session in mutmut's process, then a process forked from it for a mutant, whose
# session runs the mutant's tests (`crash` makes it exit 1 before any test, as mutmut's own code
# raising there did).
MUTMUT_RUN = """
import os, sys, pytest
folder, crash = sys.argv[1], sys.argv[2] == "crash"
arguments = ["-q", "-p", "no:cacheprovider", "-p", "tests.support.mutant_sessions"]
arguments += ["--rootdir", folder, folder]
os.environ["MUTANT_UNDER_TEST"] = "fail"
pytest.main(arguments)
os.environ["MUTANT_UNDER_TEST"] = ""
child = os.fork()
if child == 0:
    os.environ["MUTANT_UNDER_TEST"] = "m.x_f__mutmut_1"
    os._exit(1 if crash else int(pytest.main(arguments)))
print(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]))
"""


def test_a_report_is_tied_to_its_run_of_mutmut_by_a_name_not_a_time(tmp_path: Path) -> None:
    """mutmut keeps `mutants/` from one run to the next, so the report of an earlier run of a
    mutant is there when the process of a later run exits before any session (the re-check's
    reproduction ran one mutant again so). A report is tied to its run by a name: mutmut's
    forced-fail session, run once a run in mutmut's own process before it forks any mutant's,
    names the run (`run.json`); each process forked after it inherits the name, and its report
    carries it. A report of another run confirms nothing, whatever it says."""
    mutants = tmp_path / "mutants"  # mutmut's folder, from which it runs a mutant's tests
    mutants.mkdir()
    (mutants / "test_kills.py").write_text("def test_kills():\n    assert False\n")
    environment = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("MENDARI_", "PYTEST_", "MUTANT_UNDER_TEST"))
    }

    def mutmut_run(crash: bool) -> int:
        ran = subprocess.run(
            [sys.executable, "-c", MUTMUT_RUN, str(mutants), "crash" if crash else "run"],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
        )
        assert ran.returncode == 0, ran.stdout + ran.stderr
        return int(ran.stdout.split()[-1])  # the mutant's process's exit, as mutmut reads it

    assert mutmut_run(crash=False) == 1
    first = check.read_run(tmp_path)
    report = mutants / check.REPORTS / "m.x_f__mutmut_1.json"
    found = check.read_report(report, "m.x_f__mutmut_1", first)
    assert first is not None and found is not None and (found.exitstatus, found.failed) == (1, 1)
    assert mutmut_run(crash=True) == 1  # exits 1 too, and no session ran: no report written
    second = check.read_run(tmp_path)
    assert second is not None and second != first
    assert check.read_report(report, "m.x_f__mutmut_1", second) is None  # the first run's
    assert check.read_report(report, "m.x_f__mutmut_1") is not None  # it is there, of another


def test_a_skipped_mutant_fails_as_every_verdict_but_killed_or_survived_does() -> None:
    """mutmut's "skipped" (34) was counted out of the score and failed nothing (the second
    re-check's finding 8). mutmut 3.8.1 never gives it (its source holds only a wish to mark a
    skipped line so), and nothing legitimate makes one, so it fails as every verdict that is not
    killed or survived does, and stays in the score, not killed."""
    held = check.Baseline(floor=0.0, equivalent=[])
    verdict = check.judge([mutant("m.x_g__mutmut_2", "y", "z", 34)], held)
    assert verdict.failures(held.floor) == [
        "no verdict that holds on any machine: m.g: y -> z (skipped)"
    ]
    assert (verdict.mutants, verdict.killed, verdict.score) == (1, 0, 0.0)


def test_a_verdict_that_could_depend_on_the_machine_fails() -> None:
    mutants = [
        mutant("m.x_f__mutmut_2", "a", "b", -11),  # crashed
        mutant("m.x_f__mutmut_3", "c", "d", None),  # never run
        mutant("m.x_f__mutmut_4", "e", "f", 35),  # mutmut's own "suspicious"
    ]
    failures = check.judge(mutants, check.Baseline(floor=0.0, equivalent=[])).failures(0.0)
    assert failures == [
        "no verdict that holds on any machine: m.f: a -> b (exit code -11)",
        "no verdict that holds on any machine: m.f: c -> d (not run)",
        "no verdict that holds on any machine: m.f: e -> f (exit code 35)",
    ]


def test_the_summary_says_the_score_and_what_failed() -> None:
    mutants = [
        mutant("m.x_f__mutmut_1", "a", "b", 1),
        mutant("m.x_f__mutmut_2", "c", "d", 0),
    ]
    held = check.Baseline(floor=100.0, equivalent=[])
    verdict = check.judge(mutants, held)
    text = check.summary(verdict, held, verdict.failures(held.floor))
    assert "**50.00%** (floor 100.00%): 1 of the 2 mutants" in text
    assert "- survives: m.f: c -> d (survived)" in text


# -- the code a record rests on --------------------------------------------------------------------


SOURCE = {
    "src/pkg/mod.py": (
        '"""A module."""\n'
        "LIMIT = 3\n"
        "\n"
        "def f(x):\n"
        '    """What f does."""\n'
        "    return x < LIMIT\n"
        "\n"
        "class C:\n"
        "    def m(self, y):\n"
        "        return f(y) and y > 0\n"
    )
}


def reader(files: dict[str, str]) -> Any:
    return files.get


def test_a_record_s_code_is_named_as_a_mutant_s_function_is_and_hashed_together() -> None:
    parts = check.parts_of(SOURCE["src/pkg/mod.py"], "pkg.mod")
    assert {name: kind for name, (kind, _) in parts.items()} == {
        "pkg.mod.LIMIT": "name",
        "pkg.mod.f": "function",
        "pkg.mod.C": "class",
        "pkg.mod.C.m": "function",
    }
    assert check.functions_of(["src/pkg/mod.py"], reader(SOURCE)) == {"pkg.mod.f", "pkg.mod.C.m"}
    read = reader(SOURCE)
    one = check.code_hash(["pkg.mod.C.m", "pkg.mod.f"], read)
    assert one is not None and len(one) == 12
    assert check.code_hash(["pkg.mod.f", "pkg.mod.C.m", "pkg.mod.f"], read) == one  # a set
    assert check.code_hash(["pkg.mod.f"], read) != one
    assert check.code_hash(["pkg.mod.g"], read) is None  # not there
    assert check.code_hash(["other.mod.f"], read) is None  # no such module


@pytest.mark.parametrize(
    ("edit", "same"),
    [
        (("What f does.", "What f does, said again."), True),  # a docstring
        (("    return x < LIMIT\n", "    return x < LIMIT  # a comment\n"), True),
        (("    return x < LIMIT\n", "    return (x\n            < LIMIT)\n"), True),  # a layout
        (('"""A module."""\n', '"""A module."""\n\n\n'), True),  # f moved down
        (("    return x < LIMIT\n", "    return x <= LIMIT\n"), False),  # what f does
        (("def f(x):", "def f(x, z=1):"), False),
        (("LIMIT = 3", "LIMIT = 4"), False),  # a name it reads, when the record names it
    ],
)
def test_only_a_change_to_what_the_code_does_changes_its_hash(
    edit: tuple[str, str], same: bool
) -> None:
    names = ["pkg.mod.f", "pkg.mod.LIMIT"]
    edited = {"src/pkg/mod.py": SOURCE["src/pkg/mod.py"].replace(*edit)}
    assert edited != SOURCE
    before = check.code_hash(names, reader(SOURCE))
    assert (check.code_hash(names, reader(edited)) == before) is same


def test_python_versions_read_the_same_code_the_same() -> None:
    """A field a newer Python adds to a node (3.12's `type_params`), empty in code that does not
    use it, is not part of what is hashed: 3.11, 3.12 and 3.13 hash the same code the same."""
    shape = check._shape(ast.parse("def f(x):\n    return x\n"))
    assert "type_params" not in json.dumps(shape) and "lineno" not in json.dumps(shape)


def test_a_record_whose_code_changed_is_reopened_and_says_the_hash_it_has_now() -> None:
    read = reader(SOURCE)
    record = check.Equivalent("pkg.mod.C.m", "a", "b", "x" * 30, rests_on=["pkg.mod.f"])
    record.hash = check.code_hash(record.names(), read) or ""
    function = check.Unmutated("pkg.mod.f", "x" * 30, check.code_hash(["pkg.mod.f"], read) or "")
    held = check.Baseline(floor=100.0, equivalent=[record], unmutated=[function])
    assert check.stale(held, read) == []
    edited = {"src/pkg/mod.py": SOURCE["src/pkg/mod.py"].replace("x < LIMIT", "x <= LIMIT")}
    now = check.code_hash(record.names(), reader(edited))
    said = check.stale(held, reader(edited))
    assert said[0] == (
        "recorded as equivalent, and the code its reason rests on changed since it was checked: "
        "pkg.mod.C.m: a -> b (rests on pkg.mod.C.m, pkg.mod.f): check the reason against the "
        f"code as it is, then record its hash, {now}"
    )
    assert said[1].startswith("recorded as unmutated, and the code its reason rests on changed")
    record.rests_on = ["pkg.mod.gone"]
    assert check.stale(held, read)[0] == (
        "recorded as equivalent, and it rests on code that is not there: pkg.mod.C.m: a -> b "
        "(pkg.mod.gone)"
    )


def test_a_record_is_new_only_for_code_that_changed_since_the_merge_base() -> None:
    """A record the merge base did not hold, whose code is as the merge base held it, fails:
    the mutant was a mutant there too, killed or recorded, so the record would stand for a test
    that got weaker. One whose code this change made stands."""
    read = reader(SOURCE)
    record = check.Equivalent("pkg.mod.C.m", "a", "b", "x" * 30, rests_on=["pkg.mod.f"])
    function = check.Unmutated("pkg.mod.f", "x" * 30)
    before = check.Baseline(floor=100.0, equivalent=[])
    now = check.Baseline(floor=100.0, equivalent=[record], unmutated=[function])
    assert check.unfounded(before, now, then=read, read=read) == [
        "recorded as equivalent since the merge base, and the code it rests on is as the merge "
        "base holds it: pkg.mod.C.m: a -> b (rests on pkg.mod.C.m, pkg.mod.f)",
        "recorded as unmutated since the merge base, and the code it rests on is as the merge "
        "base holds it: pkg.mod.f (rests on pkg.mod.f)",
    ]
    assert check.unfounded(now, now, then=read, read=read) == []  # held there already
    changed = {"src/pkg/mod.py": SOURCE["src/pkg/mod.py"].replace("x < LIMIT", "x <= LIMIT")}
    assert check.unfounded(before, now, then=read, read=reader(changed)) == []
    assert check.unfounded(before, now, then=reader({}), read=read) == []  # all of it is new


HIDDEN = (
    "LIMIT = 3\n"
    "if True:\n"
    "    def in_an_if(x):\n"
    "        return x < LIMIT\n"
    "    MAX_A, (MAX_B, *REST) = 3, (4, 5)\n"
    "try:\n"
    "    def in_a_try(x):\n"
    "        return x\n"
    "except ImportError:\n"
    "    def in_a_handler(x):\n"
    "        return x\n"
    "else:\n"
    "    ORELSE = 1\n"
    "finally:\n"
    "    FINALLY = 2\n"
    "with open(__file__) as handle:\n"
    "    def in_a_with(x):\n"
    "        return x\n"
    "class C:\n"
    "    if True:\n"
    "        def method_in_an_if(self):\n"
    "            return 1\n"
    "def outer():\n"
    "    def inner():\n"
    "        return 2\n"
    "    LOCAL = 1\n"
    "    return inner\n"
)


def test_a_function_or_a_value_is_seen_wherever_it_sits_at_its_level() -> None:
    """mutmut makes no mutant of a function inside a module-level `if`, `try` or `with`, and the
    check, reading the module's top level only, did not list it either: such a function had no
    mutant and no record, and nothing failed (the re-check's finding 3). The check now lists
    every function and class wherever it sits at a module's or a class's level, and every name
    bound at module level, by an unpacking too; a function's own body is its own (`inner`)."""
    parts = check.parts_of(HIDDEN, "m")
    functions = {name for name, (kind, _) in parts.items() if kind == "function"}
    assert functions == {
        "m.in_an_if", "m.in_a_try", "m.in_a_handler", "m.in_a_with", "m.C.method_in_an_if",
        "m.outer",
    }  # fmt: skip
    names = {name for name, (kind, _) in parts.items() if kind == "name"}
    assert names == {
        "m.LIMIT", "m.MAX_A", "m.MAX_B", "m.REST", "m.ORELSE", "m.FINALLY",
    }  # fmt: skip
    # Such a function has no mutant, and now fails unless it is recorded.
    verdict = check.judge([], check.Baseline(floor=0.0, equivalent=[]), functions)
    assert "m.in_an_if" in verdict.unrecorded and "m.C.method_in_an_if" in verdict.unrecorded
    # A name bound twice is held whole: a change to either binding changes its hash.
    twice = "if True:\n    LIMIT = 3\nelse:\n    LIMIT = 4\n"
    read = {"src/m.py": twice}.get
    edited = {"src/m.py": twice.replace("LIMIT = 4", "LIMIT = 5")}.get
    assert check.code_hash(["m.LIMIT"], read) != check.code_hash(["m.LIMIT"], edited)


def outside_the_shape(source: str) -> list[str]:
    """Each statement of a module that is not where mutmut mutates and both checks look: at the
    top level, anything but a docstring, an import, an assignment of one name, a function or a
    class; in a class's body, anything but a docstring, an assignment of one name, a field or a
    function."""
    found = []

    def docstring(node: ast.stmt) -> bool:
        return (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )

    def plain(node: ast.stmt, in_class: bool) -> bool:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            return True
        if isinstance(node, ast.Assign):
            return len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
        if isinstance(node, ast.AnnAssign):
            return isinstance(node.target, ast.Name) and (in_class or node.value is not None)
        return not in_class and isinstance(node, ast.Import | ast.ImportFrom | ast.ClassDef)

    tree = ast.parse(source)
    for index, node in enumerate(tree.body):
        if not (index == 0 and docstring(node)) and not plain(node, in_class=False):
            found.append(f"line {node.lineno}: {type(node).__name__} at module level")
        if isinstance(node, ast.ClassDef):
            for at, item in enumerate(node.body):
                if not (at == 0 and docstring(item)) and not plain(item, in_class=True):
                    found.append(f"line {item.lineno}: {type(item).__name__} in {node.name}")
    found += [f"line {line}: a lambda outside a function's body" for line in lambdas(tree)]
    found += in_function_bodies(tree)
    found += [
        f"line {line}: a triple-quoted string in a function, not its docstring"
        for line in triple_quoted(source)
    ]
    return found


def triple_quoted(source: str) -> list[int]:
    """The line of each triple-quoted string in a function (its signature or its body, at any
    depth: not its decorators) that is no docstring, f-string or not. mutmut 3.8.1 never mutates
    a triple-quoted string (`operator_string` returns at once, taking it for a docstring), so its
    text, which code may read (a pattern, or code given to `eval`), was mutated by nothing (the
    fourth re-check's finding 2). At module and class level each value is held as written
    (`tests/test_gate_constants.py`), a triple-quoted one too. Read token by token, so that one
    part of an implicit concatenation is seen, on every Python the suite runs on (an f-string is
    one token on 3.11, and begins with `FSTRING_START` from 3.12)."""
    tree = ast.parse(source)
    docstrings = {
        (node.body[0].lineno, node.body[0].col_offset)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }
    functions = [
        (node.lineno, node.end_lineno or node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    found = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if tokenize.tok_name[token.type] not in ("STRING", "FSTRING_START"):
            continue
        if not token.string.lstrip("rRbBuUfF").startswith(('"""', "'''")):
            continue
        line = token.start[0]
        if token.start not in docstrings and any(a <= line <= b for a, b in functions):
            found.append(line)
    return found


def in_function_bodies(tree: ast.AST) -> list[str]:
    """What a function's body holds that mutmut 3.8.1 never mutates there, at any depth: a
    function or a class defined in it (mutmut skips a decorated function wherever it sits, every
    decorator, and a parameter's default that is more than a name, a number or a string; the
    re-check's: `gate_of`'s rules moved into a function nested in it and decorated with
    `functools.cache` lost their mutants, and every check passed), and a lambda's default (the
    same rule). The arguments of `len` and `isinstance`, which mutmut skips too, the job's
    mutmut makes (`scripts/run_mutmut.py`). None is in the gate code (the third re-check's
    finding 3)."""
    found = []
    where = "in a function's body"

    def walk(node: ast.AST, in_body: bool) -> None:
        for name, value in ast.iter_fields(node):
            inside = in_body or (
                isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and name == "body"
            )
            for child in value if isinstance(value, list) else [value]:
                if not isinstance(child, ast.AST):
                    continue
                if not inside:
                    pass
                elif isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                    found.append(f"line {child.lineno}: {type(child).__name__} {where}")
                elif isinstance(child, ast.Lambda):
                    defaults = [*child.args.defaults, *child.args.kw_defaults]
                    if any(default is not None for default in defaults):
                        found.append(f"line {child.lineno}: a lambda's default {where}")
                walk(child, inside)

    walk(tree, False)
    return found


def annotations_unevaluated(source: str) -> bool:
    """Whether a module imports `annotations` from `__future__`, so that no function's
    annotations, which mutmut never mutates, run: each stays the text it is written as (a model's
    fields, whose types pydantic reads, are held whole by `tests/test_gate_constants.py`)."""
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in ast.parse(source).body
    )


# What reads a function's annotations, by the module it is imported from (None: all of it):
# Python's own, and a library's that reads those of a function it is handed. A list, and no list
# is whole: FastAPI's route decorators read every handler's, and the package names them; and
# pydantic's `TypeAdapter`, given a function, reads its, where the package gives it `int` and
# `float`. What holds that nothing reads a gate function's is that none is handed on
# (`handed_on`).
ANNOTATION_READERS: dict[str, frozenset[str] | None] = {
    "typing": frozenset({"get_type_hints"}),
    "typing_extensions": frozenset({"get_type_hints", "get_annotations"}),
    "inspect": frozenset({"get_annotations", "getfullargspec", "signature", "Signature"}),
    "annotationlib": None,
    "functools": frozenset({"singledispatch", "singledispatchmethod"}),
    "pydantic": frozenset({"validate_call", "validate_arguments"}),
    "pydantic.validate_call_decorator": frozenset({"validate_call"}),
    "pydantic.v1": frozenset({"validate_arguments"}),
    "pydantic.deprecated.decorator": frozenset({"validate_arguments"}),
    "fastapi": frozenset({"Depends", "Security"}),
    "fastapi.params": frozenset({"Depends", "Security"}),
    "fastapi.param_functions": frozenset({"Depends", "Security"}),
}


# A function's annotations, and the function that makes them (Python 3.14).
ANNOTATIONS = frozenset({"__annotations__", "__annotate__"})


def annotation_readers(source: str) -> list[str]:
    """Each place `source` names a reader of annotations (`ANNOTATION_READERS`): imported by name,
    or reached on its module (`inspect.signature`, `params.Depends` after `from fastapi import
    params`), and `__annotations__` or `__annotate__` (Python 3.14's) however it is reached (an
    attribute, or a name given to `getattr`)."""
    found = []
    modules: dict[str, str] = {}  # a name bound to a module of readers, and that module
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in ANNOTATION_READERS:
            readers = ANNOTATION_READERS[node.module]
            for alias in node.names:
                if readers is None or alias.name in readers:
                    found.append(f"line {node.lineno}: {node.module}.{alias.name}")
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:  # a module of readers, imported from its package
                if (submodule := f"{node.module}.{alias.name}") in ANNOTATION_READERS:
                    modules[alias.asname or alias.name] = submodule
                    if ANNOTATION_READERS[submodule] is None:
                        found.append(f"line {node.lineno}: {submodule}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ANNOTATION_READERS:
                    modules[alias.asname or alias.name] = alias.name
                    if ANNOTATION_READERS[alias.name] is None:
                        found.append(f"line {node.lineno}: {alias.name}")
    for node in ast.walk(tree):
        if not isinstance(node, ast.expr):
            continue
        if isinstance(node, ast.Attribute) and node.attr in ANNOTATIONS:
            found.append(f"line {node.lineno}: {node.attr}")
        elif isinstance(node, ast.Constant) and node.value in ANNOTATIONS:
            found.append(f"line {node.lineno}: {node.value}")
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            module = modules.get(node.value.id)
            readers = ANNOTATION_READERS.get(module or "", frozenset())
            if module and readers is not None and node.attr in readers:
                found.append(f"line {node.lineno}: {module}.{node.attr}")
    return sorted(set(found), key=lambda said: (int(said.split()[1].rstrip(":")), said))


@functools.cache
def parsed(source: str) -> ast.Module:
    """A module's source as `ast` reads it, read once: `handed_on` reads the whole package on
    each call (nothing changes what it returns)."""
    return ast.parse(source)


def module_of(path: str) -> str:
    """A file's module: `src/mendari/core/spec.py` is `mendari.core.spec`, and a package's
    `__init__.py` is the package."""
    return check.module_name(path).removesuffix(".__init__")


class Scope:
    """Where Python looks a name up: a module, a function's body (a lambda's too), a class's body
    or a comprehension; and the names each binds there, by import (each to all it may import) or
    otherwise (an assignment, a parameter, a loop's variable, a definition: a value of its own)."""

    def __init__(self, kind: str, parent: Scope | None = None) -> None:
        self.kind, self.parent = kind, parent
        self.imports: dict[str, set[str]] = {}
        self.others: set[str] = set()
        self.declared: dict[str, str] = {}  # each name declared `global` or `nonlocal` here
        self.stars: list[str] = []  # each module a star import takes every name of

    def module(self) -> Scope:
        return self if self.parent is None else self.parent.module()

    def bind(self, name: str, imported: str | None, binders: Mapping[int, set[str]]) -> None:
        """A binding of `name` made here, in the scope it binds in: the module for `global`; for
        `nonlocal`, the nearest function around this one that binds the name itself (`binders`:
        each scope's own bindings and parameters), past a class's body and past any that declares
        it `nonlocal` too, as Python reads it (the seventh re-check's finding 6: two functions in,
        it was bound one function up, which binds no such name)."""
        scope = self
        while (outer := scope.parent) is not None and name in scope.declared:
            if scope.declared[name] == "global":
                scope = scope.module()
                break
            while outer.parent is not None and (
                outer.kind == "class"
                or (name not in outer.declared and name not in binders.get(id(outer), set()))
            ):
                outer = outer.parent
            scope = outer
        if imported is None:
            scope.others.add(name)
        else:
            scope.imports.setdefault(name, set()).add(imported)

    def holding(self, name: str) -> Scope | None:
        """The scope a use of `name` here reads it from: this one, or the nearest around it that
        binds it, a class's body only for its own code; None for a builtin, or nothing."""
        scope: Scope | None = self
        while scope is not None:
            declared = scope.declared.get(name)
            if declared == "global":
                return scope.module()
            seen = scope.kind != "class" or scope is self
            if seen and declared is None and (name in scope.imports or name in scope.others):
                return scope
            scope = scope.parent
        return None


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)


def scopes_of(tree: ast.Module) -> tuple[Scope, list[tuple[ast.Name, Scope]]]:
    """A module's scopes, each with the names it binds, and each name the module reads (an
    `ast.Name` loaded) with the scope it is read in: a definition's decorators, defaults and
    annotations, a class's bases and a comprehension's first iterable in the scope around them.
    Python binds a name for a whole scope, wherever in it the binding is, so the module is read
    whole before any name is looked up (`Scope.holding`)."""
    module = Scope("module")
    made = [module]
    uses: list[tuple[ast.Name, Scope]] = []
    bindings: list[tuple[Scope, str, str | None]] = []
    todo: list[tuple[ast.AST, Scope]] = [(child, module) for child in tree.body]
    while todo:
        node, scope = todo.pop()
        later: list[tuple[ast.AST, Scope]] = []
        if isinstance(node, _FUNCTIONS):
            arguments = node.args
            every = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
            every += [each for each in (arguments.vararg, arguments.kwarg) if each]
            around: list[ast.expr] = [*arguments.defaults]
            around += [each for each in arguments.kw_defaults if each]
            around += [each.annotation for each in every if each.annotation]
            inner = Scope("function", scope)
            made.append(inner)
            if not isinstance(node, ast.Lambda):
                bindings.append((scope, node.name, None))
                around += [*node.decorator_list, *([node.returns] if node.returns else [])]
            inner.others |= {each.arg for each in every}
            body = node.body if isinstance(node.body, list) else [node.body]
            later += [(each, scope) for each in around] + [(each, inner) for each in body]
        elif isinstance(node, ast.ClassDef):
            bindings.append((scope, node.name, None))
            around = [*node.decorator_list, *node.bases, *(each.value for each in node.keywords)]
            inner = Scope("class", scope)
            made.append(inner)
            later += [(each, scope) for each in around] + [(each, inner) for each in node.body]
        elif isinstance(node, _COMPREHENSIONS):
            inner = Scope("comprehension", scope)
            made.append(inner)
            later.append((node.generators[0].iter, scope))
            for at, generator in enumerate(node.generators):
                later += [(generator.target, inner), *((each, inner) for each in generator.ifs)]
                if at:
                    later.append((generator.iter, inner))
            parts = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
            later += [(each, inner) for each in parts]
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.partition(".")[0]  # `import a.b` binds `a`
                bound = alias.name if alias.asname else top
                bindings.append((scope, alias.asname or top, bound))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names if node.module and not node.level else ():
                if alias.name == "*":
                    scope.module().stars.append(str(node.module))
                else:
                    target = f"{node.module}.{alias.name}"
                    bindings.append((scope, alias.asname or alias.name, target))
        elif isinstance(node, ast.Global | ast.Nonlocal):
            kind = "global" if isinstance(node, ast.Global) else "nonlocal"
            scope.declared |= dict.fromkeys(node.names, kind)
        elif isinstance(node, ast.NamedExpr):
            binding = scope  # a comprehension's `:=` binds in the scope around it
            while binding.kind == "comprehension" and binding.parent is not None:
                binding = binding.parent
            bindings.append((binding, node.target.id, None))
            later.append((node.value, scope))
        elif isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                uses.append((node, scope))
            else:
                bindings.append((scope, node.id, None))
        else:
            if isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar) and node.name:
                bindings.append((scope, node.name, None))
            if isinstance(node, ast.MatchMapping) and node.rest:
                bindings.append((scope, node.rest, None))
            later += [(child, scope) for child in ast.iter_child_nodes(node)]
        todo += later
    # What each scope binds itself, before any binding is placed: its parameters, and each name
    # it binds that it does not declare `global` or `nonlocal`.
    binders = {id(scope): set(scope.others) for scope in made}
    for scope, name, _ in bindings:
        if name not in scope.declared:
            binders[id(scope)].add(name)
    for scope, name, imported in bindings:
        scope.bind(name, imported, binders)
    return module, uses


@functools.cache
def top_level_imports(source: str) -> tuple[dict[str, set[str]], list[str]]:
    """What a module binds at its top level by import, each name to all it may import, and the
    modules a star import takes every name of: the attributes it holds by import. Its blocks
    (an `if`, a `try`...) are its top level; its functions' and classes' bodies are not."""
    module, _ = scopes_of(parsed(source))
    return module.imports, module.stars


def handed_on(files: dict[str, str]) -> list[str]:
    """Each place `files` (each a module's path and source, read over the package as it is on
    disk) names a function at the top level of the gate code (`GATE`) as a value, not called:
    handed on so, its annotations could be read by what it is handed to (FastAPI, of a route's
    handler). Given to `sorted` as its key is no such place: `sorted` reads none.

    A name is read as Python reads it, scope by scope (`scopes_of`: a module, a function, a
    class's body, a comprehension), so that a loop's variable in a function that shadows a module
    imported at the top is that function's own value. A name a scope binds by import is followed
    to what it imports, through every module on the way (`resolve`, by what each binds at its top
    level by import): a gate function, imported from its module or from any module that binds it,
    at any remove, by name or by a star; reached on its module, on such a module, or on any
    package on the way to one (`from mendari import core`); by its whole dotted name, or by
    `getattr` with its name written. So is a module: a gate module, imported from a module that
    imports it, reached on one, or under another name (the sixth re-check's finding 3). And a
    module through which a gate function is reached (`reaches`: a gate module, a package on the
    way to one, or a module that binds one of these or a gate function at its top level, at any
    remove), named otherwise than as the base of an attribute (bound to another name, a default, a
    loop's iterable, an argument, to `getattr` with a name it computes or to `vars`), or its
    `__dict__` read, hands on every gate function it reaches, and is named. A relative import is
    named, whatever it imports, and not followed: the package has none, and ruff refuses one
    (TID252). A module made at run time (`NOT_FOLLOWED`: `importlib`, `__import__`,
    `sys.modules`) is not followed."""
    functions = {
        check.module_name(path): {
            node.name
            for node in ast.parse((ROOT / path).read_text(encoding="utf-8")).body
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        }
        for path in GATE
    }
    gates = {f"{module}.{name}" for module, names in functions.items() for name in names}
    package = {
        path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted((ROOT / "src" / "mendari").rglob("*.py"))
    }
    sources = {**package, **files}
    modules = {module_of(path) for path in sources if path.startswith("src/")}
    exports = {module_of(path): top_level_imports(source) for path, source in sources.items()}
    resolved: dict[str, frozenset[str]] = {}

    def resolve(name: str, seen: frozenset[str] = frozenset()) -> frozenset[str]:
        """What a dotted name may be, read through the modules of the package and the files: each
        module on the way followed to what it binds by import (`exports`), and as written."""
        if not seen and name in resolved:
            return resolved[name]
        parts = name.split(".")
        cut = next((n for n in range(len(parts), 0, -1) if ".".join(parts[:n]) in modules), 0)
        found = {name}
        if cut and cut < len(parts):
            module, head, tail = ".".join(parts[:cut]), parts[cut], parts[cut + 1 :]
            imports, stars = exports.get(module, ({}, []))
            via = {*imports.get(head, ()), *(f"{star}.{head}" for star in stars)}
            for target in via - seen:
                found |= resolve(".".join([target, *tail]), seen | {target})
        if not seen:
            resolved[name] = frozenset(found)
        return frozenset(found)

    holding: dict[str, frozenset[str]] = {}

    def holds(module: str, seen: frozenset[str] = frozenset()) -> frozenset[str]:
        """The gate functions reached through `module` by attributes: a gate module's own, a
        package's on the way to one (its modules are its attributes), and those of what it binds
        at its top level by import, a gate function or a module, at any remove."""
        if module in holding:
            return holding[module]
        held = {gate for gate in gates if gate.startswith(f"{module}.")}  # its own, or its modules'
        imports, stars = exports.get(module, ({}, []))
        targets = {target for bound in imports.values() for target in bound} | set(stars)
        for target in targets:
            for value in resolve(target):
                if value in gates:
                    held.add(value)
                elif value in modules and value not in seen | {module}:
                    held |= holds(value, seen | {module})
        if not seen:
            holding[module] = frozenset(held)
        return frozenset(held)

    def listed(names: Iterable[str]) -> str:
        """Gate functions, by module: `mendari.core.policy: apply_policy, gate_of`."""
        by_module: dict[str, list[str]] = {}
        for name in sorted(names):
            module, _, own = name.rpartition(".")
            by_module.setdefault(module, []).append(own)
        return "; ".join(f"{module}: {', '.join(own)}" for module, own in by_module.items())

    found: set[tuple[str, int, str]] = set()
    for path in files:
        tree = parsed(files[path])
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                refused = "a relative import, which the package refuses (ruff's TID252)"
                found.add((path, node.lineno, refused))
        own = module_of(path) if path.startswith("src/") else ""
        module_scope, uses = scopes_of(tree)
        parents = {
            id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
        }
        called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
        # `sorted`'s key, where `sorted` is the builtin: no scope around the call binds the name,
        # and no star import could (the seventh re-check's finding 6: a module's own `sorted`, or
        # one imported, was taken for it).
        scope_of = {id(name): scope for name, scope in uses}
        keys = {
            id(keyword.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "sorted"
            and scope_of[id(node.func)].holding("sorted") is None and not module_scope.stars
            for keyword in node.keywords
            if keyword.arg == "key"
        }  # fmt: skip
        for line, imported in class_imports(tree):
            for value in resolve(imported):
                if value in gates or (value in modules and holds(value)):
                    said = f"{value}, imported in a class's body, {IN_A_CLASS}"
                    found.add((path, line, said))
        for line, read in namespace_reads(tree):
            text = files[path].splitlines()[line - 1].strip()
            if (path, text) not in NAMESPACES_READ:
                found.add((path, line, f"{read}, {AT_RUN_TIME}"))
        for name, scope in uses:
            held = scope.holding(name.id)
            targets = set() if held is None else set(held.imports.get(name.id, ()))
            if held is None or held is module_scope:
                targets |= {f"{star}.{name.id}" for star in module_scope.stars}
                if name.id in functions.get(own, ()):
                    targets.add(f"{own}.{name.id}")  # a gate module's own function, by name
            if not targets:
                continue  # a value of its scope's own, a builtin, or nothing
            # The attribute chain on the name, outermost last; `getattr(x, "a")` reads as `x.a`.
            chain: list[tuple[ast.expr, str]] = [(name, "")]
            while True:
                link, spelled = chain[-1]
                parent = parents.get(id(link))
                if isinstance(parent, ast.Attribute) and parent.value is link:
                    attribute = parent.attr
                elif (
                    isinstance(parent, ast.Call)
                    and isinstance(parent.func, ast.Name)
                    and parent.func.id == "getattr"
                    and len(parent.args) >= 2
                    and parent.args[0] is link
                    and isinstance(parent.args[1], ast.Constant)
                    and isinstance(parent.args[1].value, str)
                ):
                    attribute = parent.args[1].value
                else:
                    break
                chain.append((parent, f"{spelled}.{attribute}"))
            for at, (link, spelled) in enumerate(chain):
                values = set().union(*(resolve(target + spelled) for target in targets))
                for value in values:
                    # A module of gate functions as a value, or its namespace, reaches them all.
                    namespace = value[: -len(".__dict__")] if value.endswith(".__dict__") else ""
                    whole = value if at == len(chain) - 1 and value in modules else ""
                    reached = holds(namespace or whole) if namespace or whole else frozenset()
                    if value in gates and id(link) not in called | keys:
                        found.add((path, link.lineno, value))
                    elif reached:
                        said = f"{value}, which holds gate functions ({listed(reached)})"
                        found.add((path, link.lineno, said))
    return [f"{path}:{line}: {named}" for path, line, named in sorted(found)]


# What `handed_on` says of an import in a class's body that binds gate code, and of a namespace
# read at run time.
IN_A_CLASS = "an attribute of the class, which `handed_on` does not follow"
AT_RUN_TIME = (
    "a namespace read at run time, which `handed_on` does not follow: a gate function could be "
    "reached through it (`NAMESPACES_READ` allows one by its place, with why)"
)
RE2_SYNTAX = "src/mendari/core/re2_syntax.py"
# Each namespace the package reads at run time on purpose, by its file and the text of its line,
# with why no gate function can be reached through it. Nothing else of the kind is allowed.
NAMESPACES_READ = {
    ("src/mendari/server/serving.py", "fresh.__dict__.update(vars(error))"): (
        "an exception's own attributes, copied to a new exception of its type (`_again`): no "
        "module's namespace, and an exception holds no gate function"
    ),
    ("src/mendari/agent_kit.py", "type(handler).__call__"): (
        "the `__call__` of an agent's handler's class, read to ask whether calling it awaits "
        "(`inspect.iscoroutinefunction`, which reads no annotation); a function's class is "
        "Python's own `function`"
    ),
    (RE2_SYNTAX, '_parser: Any = __import__("re._parser", fromlist=["parse"])'): (
        "`re`'s own parser, imported by its name since `re` does not export it: a module of "
        "the standard library, which holds no gate function"
    ),
    (RE2_SYNTAX, '_c: Any = __import__("re._constants", fromlist=["MAXREPEAT"])'): (
        "`re`'s own constants, imported by their module's name since `re` does not export "
        "them: a module of the standard library, which holds no gate function"
    ),
    (RE2_SYNTAX, 'extra: Any = __import__("re._casefix", fromlist=["_EXTRA_CASES"])'): (
        "`re`'s own table of case folds, imported by its module's name since `re` does not "
        "export it: a module of the standard library, which holds no gate function"
    ),
}  # fmt: skip
# A name of Python's own form (`__x__`) that the package reads, read so anywhere, and why no gate
# function is reached through it: each holds a name, a path, a version or a type, or reaches a
# frame only by a frame's own attribute, which is named (`FRAMES`). Any other read of such a name
# is named (the eighth re-check's finding 5: a function's `__globals__` reached the namespace of
# the module that defines it, and nothing named it).
DUNDERS_READ = {
    "__name__": "a module's, a class's or a function's name: a string",
    "__module__": "the name of the module a class or a function is defined in: a string",
    "__file__": "the path of a module's file: a string",
    "__version__": "the package's version, a string `mendari/__init__.py` defines",
    "__main__": "the name Python gives the module it runs as a script, a string",
    "__pycache__": "the name of the folder Python writes compiled modules to",
    "__args__": "a type annotation's arguments, the types it is made of",
    "__traceback__": "an exception's traceback, whose frames are reached by `tb_frame` (named)",
}
# A method of Python's own form that the package reads to call it there (`super().__init__(...)`,
# `type(error).__new__(...)`): what is handed on is what the call returns, never the method.
CALLED_WHERE_READ = {"__init__", "__new__"}
DUNDER = re.compile(r"__\w+__")
# What reaches a frame, through which a function's globals and locals are read by name: Python's
# ways to a frame (`sys._getframe`, `inspect`'s, `traceback`'s walks), a traceback's, a
# generator's and a coroutine's frame, and a frame's namespaces and the frame that called it.
FRAMES = {
    "_getframe", "currentframe", "getouterframes", "getinnerframes", "walk_stack", "walk_tb",
    "f_globals", "f_locals", "f_builtins", "f_back", "tb_frame", "gi_frame", "cr_frame", "ag_frame",
}  # fmt: skip
INSPECT_FRAMES = {"stack", "trace"}  # each frame of the stack, where reached on `inspect`
# Python's builtins that run code from a string, or import a module by its name: what they reach
# is reached by no name `handed_on` reads. Each is named where its name is the builtin's (no scope
# binds it, and no star import could); and the module of the builtins, imported, is named too.
RUNS_CODE = {"eval", "exec", "compile", "__import__"}


def class_imports(tree: ast.Module) -> list[tuple[int, str]]:
    """Each import in a class's body (not in a function of it), by its line and what it binds
    the name to: an attribute of the class, which `handed_on` does not follow (the seventh
    re-check's finding 6: `class Routes: from mendari.core.policy import gate_of`, then
    `Routes.gate_of` handed on)."""
    found: list[tuple[int, str]] = []

    def walk(node: ast.AST, in_class: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if in_class and isinstance(child, ast.Import):
                for alias in child.names:
                    bound = alias.name if alias.asname else alias.name.partition(".")[0]
                    found.append((child.lineno, bound))
            elif in_class and isinstance(child, ast.ImportFrom) and child.module:
                found.extend((child.lineno, f"{child.module}.{each.name}") for each in child.names)
            inside = isinstance(child, ast.ClassDef) or (
                in_class and not isinstance(child, (*_FUNCTIONS, *_COMPREHENSIONS))
            )
            walk(child, inside)

    walk(tree, False)
    return found


def namespace_reads(tree: ast.Module) -> list[tuple[int, str]]:
    """Each place a module reads a namespace at run time, by its line and what it reads. Through
    any of these a gate function can be reached by a name `handed_on` cannot read, so each is named
    wherever it is, fail closed, by its kind, and allowed only by its place (`NAMESPACES_READ`):

    - `globals()`, `locals()` and `vars()` with no argument (the seventh re-check's finding 6:
      `globals()['gate_of']`);
    - a name of Python's own form (`__x__`) read as an attribute, a name or a string (the eighth
      re-check's finding 5: `helper.__globals__['gate_of']`; the seventh's:
      `policy.__getattribute__('gate_of')`), and a method `__getattr__` or `__getattribute__`
      defined, which serves attributes by a name made at run time; but the names that reach no
      function and no namespace (`DUNDERS_READ`), and an initializer or a constructor called
      where it is read (`CALLED_WHERE_READ`);
    - what reaches a frame (`FRAMES`, and `inspect.stack` and `inspect.trace`), as an attribute,
      a name or a string (`sys._getframe(0).f_globals['gate_of']`);
    - a builtin that runs code or imports a module by its name (`RUNS_CODE`: `eval('gate_of')`),
      where the name is the builtin's, and an import of `builtins`."""
    found: list[tuple[int, str]] = []
    module, uses = scopes_of(tree)
    scope_of = {id(name): scope for name, scope in uses}
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    inspecting = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "inspect"
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            bare = not node.args and not node.keywords
            if node.func.id in ("globals", "locals") or (node.func.id == "vars" and bare):
                found.append((node.lineno, f"`{node.func.id}()`"))
        if isinstance(node, ast.Import | ast.ImportFrom):
            imported = [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            imported += [alias.name for alias in node.names]
            if "builtins" in imported:
                found.append((node.lineno, "`builtins`"))
            if isinstance(node, ast.ImportFrom) and node.module == "inspect":
                found += [
                    (node.lineno, f"`{a.name}`") for a in node.names if a.name in INSPECT_FRAMES
                ]
            continue
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if node.name in ("__getattr__", "__getattribute__"):
                found.append((node.lineno, f"`{node.name}`"))
            continue
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            name = node.attr
            on_inspect = isinstance(node.value, ast.Name) and node.value.id in inspecting
            if name in INSPECT_FRAMES and on_inspect:
                found.append((node.lineno, f"`inspect.{name}`"))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            name = node.id
            scope = scope_of.get(id(node))  # none read so is taken for the builtin: fail closed
            builtin = (scope is None or scope.holding(name) is None) and not module.stars
            if name in RUNS_CODE and builtin:
                found.append((node.lineno, f"`{name}`"))
                continue
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            name = node.value
        else:
            continue
        called_there = name in CALLED_WHERE_READ and id(node) in called
        if name in FRAMES or (
            DUNDER.fullmatch(name) and name not in DUNDERS_READ and not called_there
        ):
            found.append((node.lineno, f"`{name}`"))
    return found


def test_nothing_reads_the_annotations_of_a_function_of_the_gate_code() -> None:
    """mutmut never mutates an annotation, and none runs (`annotations_unevaluated`); the record
    also said nothing reads one, and nothing held it (the fourth re-check's finding 6): a reader
    added later would let an annotation decide something nothing mutates. What holds it is that
    the package hands no function of the gate code on but to `sorted`, as its key, however a
    module names it (`handed_on`; the fifth re-check's finding 3: imported relatively, through
    its package, or from a module that imports it; the sixth's: a gate module named otherwise
    than by importing it from its own package, `NAMED_SO`), nor a module of gate functions as a
    value, reading names scope by scope (`SHADOWED`): what reads a function's annotations must be
    handed it. The package also names none of a list of readers (`annotation_readers`), and no
    list is whole. What `handed_on` does not follow, a module made at run time, and a method of a
    gate class handed on bound, are readings, as `scripts/check_mutants.py` says."""
    package = {
        path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted((ROOT / "src" / "mendari").rglob("*.py"))
    }
    assert {path: found for path, s in package.items() if (found := annotation_readers(s))} == {}
    assert handed_on(package) == []
    # Each namespace read allowed is one place in the package, which reads one there, and says why.
    for (path, text), reason in NAMESPACES_READ.items():
        lines = package[path].splitlines()
        places = [at for at, line in enumerate(lines, 1) if line.strip() == text]
        reads = [line for line, _ in namespace_reads(parsed(package[path]))]
        assert len(places) == 1 and places[0] in reads and len(reason) >= 40, (path, text)
    readers = (
        "import inspect as look, typing\n"
        "from typing import get_type_hints, Any\n"
        "from pydantic import BaseModel, validate_call\n"
        "from fastapi.params import Depends\n"
        "import annotationlib\n"
        "def f(g):\n"
        "    look.signature(g); typing.get_type_hints(g); typing.Any; look.getfullargspec(g)\n"
        "    return g.__annotations__, getattr(g, '__annotations__')\n"
        "def signature(secret):\n"
        "    return secret\n"
        "from fastapi import params\n"
        "from pydantic.validate_call_decorator import validate_call as checked\n"
        "import functools, pydantic.v1\n"
        "def h(g):\n"
        "    params.Depends(g); functools.singledispatch(g); functools.wraps(g)\n"
        "    return g.__annotate__\n"
    )
    assert annotation_readers(readers) == [
        "line 2: typing.get_type_hints",
        "line 3: pydantic.validate_call",
        "line 4: fastapi.params.Depends",
        "line 5: annotationlib",
        "line 7: inspect.getfullargspec",
        "line 7: inspect.signature",
        "line 7: typing.get_type_hints",
        "line 8: __annotations__",
        "line 12: pydantic.validate_call_decorator.validate_call",
        "line 15: fastapi.params.Depends",
        "line 15: functools.singledispatch",
        "line 16: __annotate__",
    ]  # not line 9's own `signature`, an HMAC's, as `mendari.alerts` has one, nor `wraps`
    routes = {
        "src/mendari/server/x.py": (
            "from mendari.core.policy import apply_policy, gate_of\n"
            "from mendari.core import spec as gate_spec\n"
            "import mendari.core.policy\n"
            "def add(app):\n"
            "    app.add_api_route('/policy', apply_policy)\n"
            "    app.get('/key')(gate_spec.version_key)\n"
            "    app.add_api_route('/gate', mendari.core.policy.gate_of)\n"
            "    gate_of('read', vouched=True), mendari.core.policy.gate_of('read', vouched=True)\n"
            "    return sorted(['1.0.0'], key=gate_spec.version_key)\n"
        )
    }
    assert handed_on(routes) == [
        "src/mendari/server/x.py:5: mendari.core.policy.apply_policy",
        "src/mendari/server/x.py:6: mendari.core.spec.version_key",
        "src/mendari/server/x.py:7: mendari.core.policy.gate_of",
    ]
    for case, (path, source, *said) in NAMED_SO.items():
        compile(source, path, "exec")
        found = handed_on({**BESIDE.get(case, {}), path: source})
        # A module of gate functions as a value is named with each gate function it holds.
        assert [line.partition(f", {HOLDS} (")[0] for line in found] == [
            f"{path}:{each.removesuffix(f', {HOLDS}')}" for each in said
        ], case
    path, source, _ = NAMED_SO["the gate module bound to another name by an assignment"]
    (held,) = handed_on({path: source})
    policy = ast.parse((ROOT / GATE[0]).read_text(encoding="utf-8")).body
    named = {node.name for node in policy if isinstance(node, ast.FunctionDef)}
    assert held.endswith(f"mendari.core.policy: {', '.join(sorted(named))})")
    for case, source in {**NOT_FOLLOWED, **SHADOWED, **NO_NAMESPACE}.items():
        compile(source, "x.py", "exec")
        assert handed_on({"src/mendari/server/x.py": source}) == [], case
    record = " ".join((ROOT / "scripts" / "check_mutants.py").read_text(encoding="utf-8").split())
    assert "which reads a module's names scope by scope, as Python does" in record
    assert "that no gate function is reached by a name made at run time, a module" in record
    assert "What `handed_on` does not follow it names, fail closed" in record
    assert "allowed only by its place, with why (`NAMESPACES_READ`" in record


# Each way a module can name a gate function it hands on, each handing `gate_of` to FastAPI as a
# route's handler, which reads its annotations: the module's path, its source, and what
# `handed_on` names there. The fifth re-check's seven first (its `annotations/repro_handed_on.py`,
# finding 3), then the sixth's seven (`annotations/repro_handed_on6.py`, finding 3: a gate module
# named otherwise than by importing it from its own package), then a module of gate functions
# handed on otherwise. A relative import is named whatever it imports: the package has none, and
# ruff refuses one (TID252). `getattr` with the function's name written is read as the attribute
# it spells; a module made at run time is not followed (`NOT_FOLLOWED`).
ROUTE = "def add(app):\n    app.add_api_route('/g', {})\n"
HOLDS = "which holds gate functions"
NAMED_SO = {
    "a relative import of the name, from a module beside the gate's": (
        "src/mendari/core/decision.py",
        "from .policy import gate_of\n" + ROUTE.format("gate_of"),
        "1: a relative import, which the package refuses (ruff's TID252)",
    ),
    "a relative import of the module": (
        "src/mendari/core/decision.py",
        "from . import policy\n" + ROUTE.format("policy.gate_of"),
        "1: a relative import, which the package refuses (ruff's TID252)",
    ),
    "a relative import from the package above": (
        "src/mendari/server/x.py",
        "from ..core.policy import gate_of\n" + ROUTE.format("gate_of"),
        "1: a relative import, which the package refuses (ruff's TID252)",
    ),
    "the package imported, the module reached on it": (
        "src/mendari/server/x.py",
        "from mendari import core\n" + ROUTE.format("core.policy.gate_of"),
        "3: mendari.core.policy.gate_of",
    ),
    "the package imported under another name": (
        "src/mendari/server/x.py",
        "import mendari.core as gates\n" + ROUTE.format("gates.policy.gate_of"),
        "3: mendari.core.policy.gate_of",
    ),
    "the top package imported under another name": (
        "src/mendari/server/x.py",
        "import mendari as m\nimport mendari.core.policy\n" + ROUTE.format("m.core.policy.gate_of"),
        "4: mendari.core.policy.gate_of",
    ),
    "imported from a module that imports it (`decision` does)": (
        "src/mendari/server/x.py",
        "from mendari.core.decision import gate_of\n" + ROUTE.format("gate_of"),
        "3: mendari.core.policy.gate_of",
    ),
    "reached on a module that imports it": (
        "src/mendari/server/x.py",
        "from mendari.core import decision\n" + ROUTE.format("decision.gate_of"),
        "3: mendari.core.policy.gate_of",
    ),
    "imported under another name from a module that imports it from one that imports it": (
        "src/mendari/server/x.py",
        "from mendari.server.y import check as g\n" + ROUTE.format("g"),
        "3: mendari.core.policy.gate_of",
    ),
    "a star import of its module": (
        "src/mendari/server/x.py",
        "from mendari.core.policy import *\n" + ROUTE.format("gate_of"),
        "3: mendari.core.policy.gate_of",
    ),
    "by getattr with its name written (ruff refuses it too: B009)": (
        "src/mendari/server/x.py",
        "from mendari.core import policy\n" + ROUTE.format("getattr(policy, 'gate_of')"),
        "3: mendari.core.policy.gate_of",
    ),
    "the gate module imported from a module that imports it": (
        "src/mendari/server/x.py",
        "from mendari.server.y import policy\n" + ROUTE.format("policy.gate_of"),
        "3: mendari.core.policy.gate_of",
    ),
    "the gate module reached on a module that imports it": (
        "src/mendari/server/x.py",
        "from mendari.server import y\n" + ROUTE.format("y.policy.gate_of"),
        "3: mendari.core.policy.gate_of",
    ),
    "the gate module imported under another name by a module, and from there": (
        "src/mendari/server/x.py",
        "from mendari.server.y import rules\n" + ROUTE.format("rules.gate_of"),
        "3: mendari.core.policy.gate_of",
    ),
    "the gate module bound to another name by an assignment": (
        "src/mendari/server/x.py",
        "from mendari.core import policy\n\ngates = policy\n" + ROUTE.format("gates.gate_of"),
        f"3: mendari.core.policy, {HOLDS}",
    ),
    "the gate module as a parameter's default": (
        "src/mendari/server/x.py",
        "from mendari.core import policy\n\n\ndef add(app, rules=policy):\n"
        "    app.add_api_route('/g', rules.gate_of)\n",
        f"4: mendari.core.policy, {HOLDS}",
    ),
    "the gate modules as a loop's iterable": (
        "src/mendari/server/x.py",
        "from mendari.core import policy, spec\n\n\ndef add(app):\n"
        "    for module in (policy, spec):\n        app.add_api_route('/g', module.gate_of)\n",
        f"5: mendari.core.policy, {HOLDS}",
        f"5: mendari.core.spec, {HOLDS}",
    ),
    "the gate module bound by a star import of its package (ruff refuses a star: F403)": (
        "src/mendari/server/x.py",
        "import mendari.core.policy\nfrom mendari.core import *\n" + ROUTE.format("policy.gate_of"),
        "4: mendari.core.policy.gate_of",
    ),
    "the gate module handed to getattr with a name it computes": (
        "src/mendari/server/x.py",
        "from mendari.core import policy\n" + ROUTE.format("getattr(policy, 'gate' + '_of')"),
        f"3: mendari.core.policy, {HOLDS}",
    ),
    "the gate module handed to vars": (
        "src/mendari/server/x.py",
        "import mendari.core.policy as p\n" + ROUTE.format("vars(p)['gate_of']"),
        f"3: mendari.core.policy, {HOLDS}",
    ),
    "the gate module's __dict__": (
        "src/mendari/server/x.py",
        "from mendari.core import policy\n" + ROUTE.format("policy.__dict__['gate_of']"),
        f"3: `__dict__`, {AT_RUN_TIME}",
        f"3: mendari.core.policy.__dict__, {HOLDS}",
    ),
    "the package on the way as a value": (
        "src/mendari/server/x.py",
        "from mendari import core\n\nkept = [core]\n" + ROUTE.format("kept[0].policy.gate_of"),
        f"3: mendari.core, {HOLDS}",
    ),
    "a module that imports a gate function, as a value": (
        "src/mendari/server/x.py",
        "from mendari.core import decision\n\nkept = [decision]\n" + ROUTE.format("kept[0].x"),
        f"3: mendari.core.decision, {HOLDS}",
    ),
    "a module that imports a gate module, as a value, from a third": (
        "src/mendari/server/x.py",
        "from mendari.server import y\n\nkept = [y]\n" + ROUTE.format("kept[0].policy.gate_of"),
        f"3: mendari.server.y, {HOLDS}",
    ),
    # The seventh re-check's eleven (its `annotations/probe_handed_on.py`, finding 6): an import in
    # a class's body, whose attributes are not followed, is named where it binds gate code; a
    # `nonlocal` name is bound where Python binds it; `sorted`'s key is exempt only where `sorted`
    # is the builtin; and a namespace read at run time is named wherever it is.
    "a gate function imported in a class's body, reached on the class": (
        "src/mendari/server/x.py",
        "class Routes:\n    from mendari.core.policy import gate_of\n\n\n"
        + ROUTE.format("Routes.gate_of"),
        f"2: mendari.core.policy.gate_of, imported in a class's body, {IN_A_CLASS}",
    ),
    "the same, read from vars() of the class": (
        "src/mendari/server/x.py",
        "class Routes:\n    from mendari.core.policy import gate_of\n\n\n"
        + ROUTE.format("vars(Routes)['gate_of']"),
        f"2: mendari.core.policy.gate_of, imported in a class's body, {IN_A_CLASS}",
    ),
    "the gate module imported in a class's body": (
        "src/mendari/server/x.py",
        "class Routes:\n    from mendari.core import policy\n\n\n"
        + ROUTE.format("Routes.policy.gate_of"),
        f"2: mendari.core.policy, imported in a class's body, {IN_A_CLASS}",
    ),
    "a gate function imported in a class's body of another module, reached there": (
        "src/mendari/server/y.py",
        "class Routes:\n    from mendari.core.policy import gate_of\n",
        f"2: mendari.core.policy.gate_of, imported in a class's body, {IN_A_CLASS}",
    ),
    "nonlocal, two functions in": (
        "src/mendari/server/x.py",
        "def add(app):\n    policy = None\n\n    def middle():\n        def load():\n"
        "            nonlocal policy\n            from mendari.core import policy\n\n"
        "        load()\n\n    middle()\n    app.add_api_route('/g', policy.gate_of)\n",
        "12: mendari.core.policy.gate_of",
    ),
    "the module's own globals()": (
        "src/mendari/server/x.py",
        "from mendari.core.policy import gate_of\n\n__all__ = ['gate_of']\n\n\n"
        + ROUTE.format("globals()['gate_of']"),
        f"7: `globals()`, {AT_RUN_TIME}",
    ),
    "a function's locals()": (
        "src/mendari/server/x.py",
        "def add(app):\n    from mendari.core.policy import gate_of\n\n"
        "    assert gate_of('read', vouched=True)\n"
        "    app.add_api_route('/g', locals()['gate_of'])\n",
        f"5: `locals()`, {AT_RUN_TIME}",
    ),
    "vars() with no argument, at the top": (
        "src/mendari/server/x.py",
        "from mendari.core.policy import gate_of\n\n__all__ = ['gate_of']\nNAMES = vars()\n\n\n"
        + ROUTE.format("NAMES['gate_of']"),
        f"4: `vars()`, {AT_RUN_TIME}",
    ),
    "the module's __getattribute__, the name written": (
        "src/mendari/server/x.py",
        "from mendari.core import policy\n\n\n"
        + ROUTE.format("policy.__getattribute__('gate_of')"),
        f"5: `__getattribute__`, {AT_RUN_TIME}",
    ),
    "a key to the module's own function named sorted": (
        "src/mendari/server/x.py",
        "from mendari.core.policy import gate_of\n\n\ndef sorted(items, key):\n    return key\n\n\n"
        + ROUTE.format("sorted([], key=gate_of)"),
        "9: mendari.core.policy.gate_of",
    ),
    "a key to a sorted imported from another module": (
        "src/mendari/server/x.py",
        "from mendari.core.policy import gate_of\nfrom mendari.server.y import sorted\n\n\n"
        + ROUTE.format("sorted([], key=gate_of)"),
        "6: mendari.core.policy.gate_of",
    ),
    # The eighth re-check's four (its `annotations/probe_handed_on8.py`, finding 5), and the rest
    # of each kind they are of: a name of Python's own form, a frame, a builtin that runs code.
    "a function's __globals__, the module's own namespace": (
        "src/mendari/server/x.py",
        "from mendari.core.policy import gate_of\n\n__all__ = ['gate_of']\n\n\ndef helper():\n"
        "    pass\n\n\n" + ROUTE.format("helper.__globals__['gate_of']"),
        f"11: `__globals__`, {AT_RUN_TIME}",
    ),
    "a frame's f_globals": (
        "src/mendari/server/x.py",
        "import sys\n\nfrom mendari.core.policy import gate_of\n\n__all__ = ['gate_of']\n\n\n"
        + ROUTE.format("sys._getframe(0).f_globals['gate_of']"),
        f"9: `_getframe`, {AT_RUN_TIME}",
        f"9: `f_globals`, {AT_RUN_TIME}",
    ),
    "a frame's f_locals": (
        "src/mendari/server/x.py",
        "import inspect\n\n\ndef add(app):\n    from mendari.core.policy import gate_of\n\n"
        "    assert gate_of('read', vouched=True)\n    frame = inspect.currentframe()\n"
        "    app.add_api_route('/g', frame.f_locals['gate_of'])\n",
        f"8: `currentframe`, {AT_RUN_TIME}",
        f"9: `f_locals`, {AT_RUN_TIME}",
    ),
    "eval of the name": (
        "src/mendari/server/x.py",
        "from mendari.core.policy import gate_of\n\n__all__ = ['gate_of']\n\n\n"
        + ROUTE.format("eval('gate_of')"),
        f"7: `eval`, {AT_RUN_TIME}",
    ),
    "__import__ of the gate module, by its name": (
        "src/mendari/server/x.py",
        ROUTE.format("__import__('mendari.core.policy', fromlist=['g']).gate_of"),
        f"2: `__import__`, {AT_RUN_TIME}",
    ),
    "exec of an import, then the namespace it bound": (
        "src/mendari/server/x.py",
        "def add(app):\n    found = {}\n"
        "    exec('from mendari.core.policy import gate_of', found)\n"
        "    app.add_api_route('/g', found['gate_of'])\n",
        f"3: `exec`, {AT_RUN_TIME}",
    ),
    "compile, then eval": (
        "src/mendari/server/x.py",
        "from mendari.core.policy import gate_of\n\n__all__ = ['gate_of']\n\n\n"
        + ROUTE.format("eval(compile('gate_of', 'x', 'eval'))"),
        f"7: `compile`, {AT_RUN_TIME}",
        f"7: `eval`, {AT_RUN_TIME}",
    ),
    "the builtins module, imported": (
        "src/mendari/server/x.py",
        "import builtins\n\nfrom mendari.core.policy import gate_of\n\n__all__ = ['gate_of']\n\n\n"
        + ROUTE.format("builtins.eval('gate_of')"),
        f"1: `builtins`, {AT_RUN_TIME}",
    ),
    "__builtins__, the builtins' own namespace": (
        "src/mendari/server/x.py",
        "from mendari.core.policy import gate_of\n\n__all__ = ['gate_of']\n\n\n"
        + ROUTE.format("__builtins__['eval']('gate_of')"),
        f"7: `__builtins__`, {AT_RUN_TIME}",
    ),
    "a function's __globals__ by getattr, its name written": (
        "src/mendari/server/x.py",
        "from mendari.core.policy import gate_of\n\n__all__ = ['gate_of']\n\n\ndef helper():\n"
        "    pass\n\n\n" + ROUTE.format("getattr(helper, '__globals__')['gate_of']"),
        f"11: `__globals__`, {AT_RUN_TIME}",
    ),
    "a traceback's frame": (
        "src/mendari/server/x.py",
        "from mendari.core.policy import gate_of\n\n__all__ = ['gate_of']\n\n\ndef add(app):\n"
        "    try:\n        raise ValueError\n    except ValueError as error:\n"
        "        frame = error.__traceback__.tb_frame\n"
        "    app.add_api_route('/g', frame.f_globals['gate_of'])\n",
        f"10: `tb_frame`, {AT_RUN_TIME}",
        f"11: `f_globals`, {AT_RUN_TIME}",
    ),
    "inspect's stack, imported by name": (
        "src/mendari/server/x.py",
        "from inspect import stack as frames\n\nfrom mendari.core.policy import gate_of\n\n"
        "__all__ = ['gate_of']\n\n\n" + ROUTE.format("frames()[0].frame.f_globals['gate_of']"),
        f"1: `stack`, {AT_RUN_TIME}",
        f"9: `f_globals`, {AT_RUN_TIME}",
    ),
    "inspect's stack, reached on inspect": (
        "src/mendari/server/x.py",
        "import inspect as look\n\n\n" + ROUTE.format("look.stack()[0].frame"),
        f"5: `inspect.stack`, {AT_RUN_TIME}",
    ),
    "a module's __getattr__, which serves its names at run time": (
        "src/mendari/server/x.py",
        "def __getattr__(name):\n    return name\n",
        f"1: `__getattr__`, {AT_RUN_TIME}",
    ),
}  # fmt: skip
# What `handed_on` does not follow, which the record states as a reading: a gate function reached
# through a module made at run time. Each passes, as the record says.
NOT_FOLLOWED = {
    "importlib": "import importlib\n"
    + ROUTE.format("importlib.import_module('mendari.core.policy').gate_of"),
    "sys.modules": "import sys\n" + ROUTE.format("sys.modules['mendari.core.policy'].gate_of"),
}
# What reads no namespace, beside what `NAMED_SO` names of the kind: a name of Python's own form
# that reaches no function (`DUNDERS_READ`), an initializer called where it is read, a `compile`
# that is no builtin, `re`'s `compile`, and a `stack` reached on no `inspect`. Each passes.
NO_NAMESPACE = {
    "a name, a module's name, a path, an initializer called": (
        "class Refused(ValueError):\n    def __init__(self, why):\n        super().__init__(why)\n"
        "        self.kind = type(self).__name__, type(self).__module__, __file__, __name__\n"
    ),
    "a parameter named compile, and re's compile": (
        "import re\n\n\ndef patterns(compile, source):\n"
        "    return compile(source), re.compile(source)\n"
    ),
    "a stack of its own": "def walk(self):\n    return self.stack[-1], self.trace\n",
}
# A name a scope binds otherwise than by import, which shadows a gate module imported elsewhere in
# the module: its own value, never the module (the seventh fix round dropped a rule that read
# bindings module-wide, since it named `cli.py`'s loop variable `client`, which shadows a module).
# Each passes.
SHADOWED = {
    "a loop's variable in a function, a gate module imported in another": (
        "def revoke(store, org):\n    for policy in store.clients(org):\n"
        "        store.revoke(policy['id'], policy)\n\n\n"
        "def check(app):\n    from mendari.core import policy\n"
        "    return policy.gate_of('read', vouched=True)\n"
    ),
    "a loop's variable in a function, a gate module imported at the top": (
        "from mendari.core import policy\n\n\ndef add(app, rows):\n    for policy in rows:\n"
        "        app.add_api_route('/g', policy)\n    return rows\n"
    ),
    "a comprehension's variable, a parameter, an exception's name": (
        "from mendari.core import policy, spec\n\n\ndef add(app, spec, rows):\n"
        "    handlers = [policy for policy in rows]\n    try:\n        app.add(spec, handlers)\n"
        "    except ValueError as policy:\n        app.add(policy)\n"
    ),
    "a class's own attribute, read in its body": (
        "from mendari.core import policy\n\n\nclass Routes:\n    policy = 'p'\n    used = policy\n"
    ),
}
# The modules a case of `NAMED_SO` also plants: one that imports `gate_of` from `decision`, which
# imports it from `policy`; and one that imports the gate module, by its name and by another.
BESIDE = {
    "imported under another name from a module that imports it from one that imports it": {
        "src/mendari/server/y.py": "from mendari.core.decision import gate_of as check\n"
    },
    "the gate module imported from a module that imports it": {
        "src/mendari/server/y.py": "from mendari.core import policy\n"
    },
    "the gate module reached on a module that imports it": {
        "src/mendari/server/y.py": "from mendari.core import policy\n"
    },
    "the gate module imported under another name by a module, and from there": {
        "src/mendari/server/y.py": "import mendari.core.policy as rules\n"
    },
    "a module that imports a gate module, as a value, from a third": {
        "src/mendari/server/y.py": "from mendari.core import policy\n"
    },
    "a gate function imported in a class's body of another module, reached there": {
        "src/mendari/server/x.py": "from mendari.server.y import Routes\n\n\n"
        + ROUTE.format("Routes.gate_of")
    },
    "a key to a sorted imported from another module": {
        "src/mendari/server/y.py": "def sorted(items, key):\n    return key\n"
    },
}


def lambdas(tree: ast.AST) -> list[int]:
    """The line of each lambda that is not in a function's body: in a value at module or class
    level, a decorator, a parameter's default or a class's bases. mutmut mutates a function's
    body only, and a table holds a function by identity, so the code of such a lambda was
    mutated by nothing and held by nothing (the second re-check's finding 7: a rule of `gate_of`
    moved into a table of lambdas dropped four of its mutants, and every check passed)."""
    found = []
    todo: list[ast.AST] = [tree]
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Lambda):
            found.append(node.lineno)
        for name, value in ast.iter_fields(node):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and name == "body":
                continue  # mutmut's: a lambda there is mutated
            items = value if isinstance(value, list) else [value]
            todo += [item for item in items if isinstance(item, ast.AST)]
    return sorted(found)


def test_the_gate_code_is_where_mutmut_mutates_it_and_both_checks_look() -> None:
    """The gate modules' top level holds only a docstring, imports, assignments of one name,
    functions and classes, and a class's body only a docstring, assignments of one name, fields
    and functions: every function is where mutmut makes its mutants, and every value where
    `tests/test_gate_constants.py` holds it as written. A block at either level (an `if`, a
    `try`, a `with`), an unpacking, a class in a class, a lambda anywhere but in a function's
    body (its code would be mutated by nothing), and in a function's body a function, a class
    or a lambda's default (mutmut skips what they hold), fail here first. Each module imports
    `annotations` from `__future__`: mutmut never mutates an annotation, and none runs."""
    for path in GATE:
        source = (ROOT / path).read_text(encoding="utf-8")
        assert outside_the_shape(source) == [], path
        assert annotations_unevaluated(source), path
    assert not annotations_unevaluated("from __future__ import division\nimport annotations\n")
    assert outside_the_shape(HIDDEN) == [
        "line 2: If at module level",
        "line 6: Try at module level",
        "line 16: With at module level",
        "line 20: If in C",
        "line 24: FunctionDef in a function's body",
    ]
    # The third re-check's: what mutmut skips in a function's body, at any depth.
    nested = (
        "def gate_of(effect, vouched):\n"
        "    @functools.cache\n"
        "    def tightened(held, floor=frozenset()):\n"
        "        return held\n"
        "    class Local:\n"
        "        pass\n"
        "    if vouched:\n"
        "        async def inside_an_if():\n"
        "            return 1\n"
        "    ordered = sorted([2, 1], key=lambda value, scale=-1: scale * value)\n"
        "    return sorted(ordered, key=lambda value: -value)\n"
        "class C:\n"
        "    def method(self):\n"
        "        return [lambda *, keyed=None: keyed]\n"
    )
    assert outside_the_shape(nested) == [
        "line 3: FunctionDef in a function's body",
        "line 5: ClassDef in a function's body",
        "line 8: AsyncFunctionDef in a function's body",
        "line 10: a lambda's default in a function's body",
        "line 14: a lambda's default in a function's body",
    ]  # not line 11's lambda, which has no default, and which mutmut mutates
    assert outside_the_shape("A, B = 1, 2\nclass C:\n    class D:\n        pass\n") == [
        "line 1: Assign at module level",
        "line 3: ClassDef in C",
    ]
    # The re-check's table of lambdas, and a lambda in each other place code runs at import.
    tables = (
        "_UNVOUCHED = {True: lambda gate: gate, False: lambda gate: max(gate, 1)}\n"
        "class C:\n"
        "    n: int = Field(default_factory=lambda: 3)\n"
        "@decorated(lambda: 1)\n"
        "def f(key=lambda value: value):\n"
        "    return sorted([2, 1], key=lambda value: -value)\n"
        "class D(base(lambda: 1)):\n"
        "    x: int\n"
    )
    assert outside_the_shape(tables) == [
        "line 1: a lambda outside a function's body",
        "line 1: a lambda outside a function's body",
        "line 3: a lambda outside a function's body",
        "line 4: a lambda outside a function's body",
        "line 5: a lambda outside a function's body",
        "line 7: a lambda outside a function's body",
    ]  # not line 6's, in `f`'s body, which mutmut mutates
    # The fourth re-check's finding 2: a triple-quoted string in a function, which mutmut never
    # mutates, its text code a function reads (a pattern, or code given to `eval`). In a function
    # it is refused, in its signature too; a docstring, and a value at module or class level
    # (held as written by `tests/test_gate_constants.py`), are not.
    strings = (
        '"""The module."""\n'
        'TEMPLATE = """held as written at module level"""\n'
        "class C:\n"
        '    """A class."""\n'
        '    WORDS = """and at class level"""\n'
        '    def method(self, x="""a default"""):\n'
        '        """A method."""\n'
        "        return x\n"
        "def gate_of(effect, vouched, free_text):\n"
        '    """Its docstring."""\n'
        '    pattern = """^confidence (?:>=|<) """\n'
        "    words = 'one' '''two'''\n"
        "    text = f'''{effect} held'''\n"
        '    return eval(rb"""GATES[effect] if vouched else PERSON""")\n'
    )
    assert outside_the_shape(strings) == [
        f"line {line}: a triple-quoted string in a function, not its docstring"
        for line in (6, 11, 12, 13, 14)
    ]


GRAPHED = {
    "src/pkg/a.py": (
        "from pkg.b import B_LIMIT\n"
        "from pkg import b as other\n"
        "TABLE = {'x': 1}\n"
        "def f(x):\n"
        "    return x < B_LIMIT and other.helper(x)\n"
        "def g(x):\n"
        "    return f(x) or TABLE\n"
        "def h(x):\n"
        "    return x\n"
        "class C:\n"
        "    def validate(self, value):\n"
        "        return checked(value)\n"
        "    def size(self):\n"
        "        return 1\n"
        "def checked(value):\n"
        "    return value\n"
        "def takes(item: C):\n"
        "    return item.size()\n"
    ),
    "src/pkg/b.py": "B_LIMIT = 3\nOTHER = 4\ndef helper(x):\n    return x\n",
}


@pytest.mark.parametrize(
    ("function", "rests_on", "related"),
    [
        ("pkg.a.g", "pkg.a.f", True),  # a callee
        ("pkg.a.f", "pkg.a.g", True),  # a caller
        ("pkg.a.g", "pkg.b.B_LIMIT", True),  # what a callee reads, from the other module
        ("pkg.a.f", "pkg.b.helper", True),  # as `module.name`
        ("pkg.a.g", "pkg.a.TABLE", True),
        ("pkg.a.C.size", "pkg.a.C.validate", True),  # the same class
        ("pkg.a.C.size", "pkg.a.checked", True),  # what its class's validator calls
        ("pkg.a.takes", "pkg.a.C.validate", True),  # the class it takes, by its annotation
        ("pkg.a.takes", "pkg.a.checked", True),
        ("pkg.a.f", "pkg.b.OTHER", False),  # read by nothing it reaches
        ("pkg.a.h", "pkg.a.f", False),  # neither reaches the other
        ("pkg.a.h", "pkg.a.checked", False),
        ("pkg.a.f", "pkg.a.gone", False),  # not there: `stale` says so
    ],
)
def test_a_record_rests_only_on_code_its_function_reaches_or_is_reached_by(
    function: str, rests_on: str, related: bool
) -> None:
    graph = check.graph_of(GRAPHED, reader(GRAPHED))
    assert graph.related(function, rests_on) is related
    held = check.Baseline(
        floor=100.0,
        equivalent=[check.Equivalent(function, "a", "b", "x" * 30, rests_on=[rests_on])],
    )
    said = check.unrelated(held, graph)
    far = not related and rests_on != "pkg.a.gone"
    assert said == (
        [
            "recorded as equivalent, and it rests on code its function neither reaches nor is "
            f"reached by: {function}: a -> b ({rests_on})"
        ]
        if far
        else []
    )


def test_a_record_cannot_rest_on_changed_code_its_reason_is_not_about() -> None:
    """The re-check's reproduction: a change edits `threshold_reason` only, and adds a record
    for a `_caps` mutant whose code it did not touch, its `rests_on` naming `threshold_reason`;
    `unfounded` took the record as new, since code it names changed. `_caps` neither reaches
    `threshold_reason` nor is reached by it, so the record is refused, whatever changed. A
    record resting on code its function does reach (a caller, `apply_policy`) still needs
    that code changed (`unfounded`), and is listed for the reviewer (`added_records`)."""
    graph = check.graph_of(GATE)
    caps = "mendari.core.policy._caps"
    record = check.Equivalent(
        caps,
        "if level <= MAX_AUTONOMOUS_RISK:",
        "if level < MAX_AUTONOMOUS_RISK:",
        "a reason of twenty characters or more, which nothing checks but a reviewer",
        rests_on=["mendari.core.policy.threshold_reason"],
    )
    held = check.Baseline.read(BASELINE)
    held.equivalent.append(record)
    assert check.unrelated(held, graph) == [
        "recorded as equivalent, and it rests on code its function neither reaches nor is "
        f"reached by: {record.said()} (mendari.core.policy.threshold_reason)"
    ]
    assert graph.related(caps, "mendari.core.policy.apply_policy")  # a caller


@pytest.mark.parametrize("kind", ["equivalent", "hanging"])
def test_a_hang_s_record_is_held_to_its_code_as_an_equivalent_s_is(kind: str) -> None:
    """A record of a hang stands for a mutant no test can fail, as an equivalent's does: its
    reason is tied by a hash to the code it rests on (`stale`), rests only on code its function
    reaches (`unrelated`), is new only for code the change made (`unfounded`), and is listed
    for the reviewer of the change that adds it (`added_records`)."""
    read = reader(SOURCE)
    record = (check.Equivalent if kind == "equivalent" else check.Hang)(
        "pkg.mod.C.m", "a", "b", "x" * 30, rests_on=["pkg.mod.f"]
    )
    record.hash = check.code_hash(record.names(), read) or ""
    lists = {"equivalent": [record]} if kind == "equivalent" else {"hangs": [record]}
    held = check.Baseline(floor=100.0, **{"equivalent": [], **lists})
    assert check.stale(held, read) == []
    edited = reader({"src/pkg/mod.py": SOURCE["src/pkg/mod.py"].replace("x < LIMIT", "x <= LIMIT")})
    assert check.stale(held, edited)[0].startswith(
        f"recorded as {kind}, and the code its reason rests on changed since it was checked"
    )
    before = check.Baseline(floor=100.0, equivalent=[])
    assert check.unfounded(before, held, then=read, read=read) == [
        f"recorded as {kind} since the merge base, and the code it rests on is as the merge base "
        "holds it: pkg.mod.C.m: a -> b (rests on pkg.mod.C.m, pkg.mod.f)"
    ]
    assert check.unfounded(before, held, then=read, read=edited) == []
    assert check.added_records(before, held) == [
        f"{kind}, `pkg.mod.C.m: a -> b`: {'x' * 30} (rests on `pkg.mod.f`)"
    ]
    graph = check.graph_of(GRAPHED, reader(GRAPHED))
    far = (check.Equivalent if kind == "equivalent" else check.Hang)(
        "pkg.a.f", "a", "b", "x" * 30, rests_on=["pkg.b.OTHER"]
    )
    held = check.Baseline(
        floor=100.0,
        equivalent=[far] if kind == "equivalent" else [],
        hangs=[far] if kind != "equivalent" else [],
    )
    assert check.unrelated(held, graph) == [
        f"recorded as {kind}, and it rests on code its function neither reaches nor is reached "
        "by: pkg.a.f: a -> b (pkg.b.OTHER)"
    ]


def test_each_record_a_change_adds_is_listed_for_its_reviewer() -> None:
    record = check.Equivalent("m.f", "a", "b", "the change made it unobservable", rests_on=["m.g"])
    function = check.Unmutated("m.h", "a decorated function that only hands its value on")
    before = check.Baseline(floor=100.0, equivalent=[])
    now = check.Baseline(floor=100.0, equivalent=[record], unmutated=[function])
    listed = [
        "equivalent, `m.f: a -> b`: the change made it unobservable (rests on `m.g`)",
        "unmutated, `m.h`: a decorated function that only hands its value on",
    ]
    assert check.added_records(before, now) == listed
    assert check.added_records(None, now) == listed  # a merge base with no records: all new
    assert check.added_records(now, now) == []
    verdict = check.judge([], now)
    text = check.summary(verdict, now, [], listed)
    assert "### Records added since the merge base" in text
    assert "- equivalent, `m.f: a -> b`: the change made it unobservable (rests on `m.g`)" in text
    assert "None." in check.summary(verdict, now, [], [])
    assert "Records added" not in check.summary(verdict, now, [])  # no base: nothing to compare


def test_a_function_with_no_mutant_fails_unless_it_is_recorded_as_unmutated() -> None:
    mutants = [mutant("m.x_f__mutmut_1", "a", "b", 1)]
    held = check.Baseline(
        floor=100.0,
        equivalent=[],
        unmutated=[
            check.Unmutated("m.g", "a validator that only hands its value on"),
            check.Unmutated("m.f", "it has a mutant after all, so this is wrong"),
            check.Unmutated("m.gone", "a function the module no longer defines"),
            check.Unmutated("m.k", "short"),
        ],
    )
    verdict = check.judge(mutants, held, functions={"m.f", "m.g", "m.h", "m.k"})
    assert (verdict.functions, verdict.unmutated) == (1, ["m.g", "m.k"])
    assert verdict.failures(held.floor) == [
        "recorded as unmutated with no reason: m.k",
        "no mutant, and not recorded as unmutated: m.h: move what it does where mutmut mutates "
        "it (a decorated function hands its work to a function of the module), or record it, "
        "with why",
        "recorded as unmutated, and mutmut mutates it: m.f",
        "recorded as unmutated, and the gate code defines no such function: m.gone",
    ]
    text = check.summary(verdict, held, [])
    assert "The score covers the 1 functions of the gate code that mutmut mutates. 2 have" in text


# -- mutmut's settings, and the file the repository keeps ------------------------------------------


def test_mutmut_mutates_the_gate_code_and_nothing_else() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mutmut"]
    assert tuple(config["only_mutate"]) == GATE
    assert check.mutated_files() == list(GATE)


def test_mutmut_s_settings_are_pinned_where_they_could_raise_the_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A setting that can make a survivor look killed, or hide a mutant, is set by this table
    alone: limits of time near 0 (every mutant a "kill" by timeout), `mutate_only_covered_lines`
    (it honours `# pragma: no cover`), `do_not_mutate` and its patterns, a type checker's
    verdict, options pytest is given. The test files a mutant runs may grow; each is one."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mutmut"]
    selected = config.pop("pytest_add_cli_args_test_selection")
    assert config == {
        "source_paths": ["src"],
        "only_mutate": list(GATE),
        "also_copy": ["agents", "docs"],
        "pytest_add_cli_args": ["-p", "no:cacheprovider"],
    }
    assert selected and all(
        re.fullmatch(r"tests/test_\w+\.py", name) and (ROOT / name).is_file() for name in selected
    ), selected
    # mutmut itself is pinned: another version may skip other code than `len`'s and
    # `isinstance`'s arguments, which the job's mutmut makes (`scripts/run_mutmut.py`), and what
    # the records say it leaves out is 3.8.1's. A new one is read for that before this changes.
    assert check.mutmut_versions((ROOT / "uv.lock").read_text(encoding="utf-8")) == {
        Version("3.8.1")
    }
    assert importlib.metadata.version("mutmut") == "3.8.1"
    from mutmut.configuration import config as mutmut_config
    from mutmut.configuration import reset_config

    monkeypatch.chdir(ROOT)  # mutmut reads pyproject.toml from the working directory
    reset_config()
    try:
        held = mutmut_config()
        assert (held.timeout_multiplier, held.timeout_constant) == (15.0, 1.0)
        assert held.mutate_only_covered_lines is False and held.type_check_command == []
        assert held.do_not_mutate == [] and held.do_not_mutate_patterns == []
        # What mutmut copies to `mutants/` beside the mutated files, which `made_otherwise`
        # compares with the checkout: [tool.mutmut]'s `also_copy`, then mutmut's own.
        named = [Path(name) for name in config["also_copy"]]
        own = [Path(name) for name in check.MUTMUT_COPIES] + sorted(ROOT.glob("test*.py"))
        assert held.also_copy == named + own
    finally:
        reset_config()


def test_no_mutant_of_the_gate_code_is_hidden_from_the_check() -> None:
    """mutmut leaves out what a `# pragma: no mutate` marks (a line or a block), and what
    `do_not_mutate` or `do_not_mutate_patterns` names: a survivor hidden that way would need no
    reason. The gate code has no such pragma and [tool.mutmut] sets neither: a mutant no caller
    can tell apart is recorded as equivalent instead, with why (tests/baselines/mutation.json)."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mutmut"]
    assert not {"do_not_mutate", "do_not_mutate_patterns"} & set(config)
    for path in GATE:
        assert "no mutate" not in (ROOT / path).read_text(encoding="utf-8"), path


SKIPPING = "def f(x):\n    return isinstance(x, bool) or len(x) > 3\n"


def test_the_job_s_mutmut_makes_the_mutants_it_skips_in_len_and_isinstance() -> None:
    """mutmut 3.8.1 makes no mutant of anything in the arguments of `len(...)` and
    `isinstance(...)`: 176 mutants of the gate code, and one real survivor among them (the third
    re-check's finding 3). The job's mutmut runs with that set emptied (`unskipped`,
    `scripts/run_mutmut.py`), and makes them; the set is filled again after, and a set other
    than 3.8.1's is refused, so another version's is never emptied unseen."""
    from mutmut.mutation import file_mutation
    from mutmut.mutation.diff_apply import get_diff_for_mutant

    def made() -> set[str]:
        mutated = file_mutation.mutate_file_contents("src/m.py", SKIPPING)
        names = mutated.mutant_names
        diffs = [get_diff_for_mutant(name, source=mutated.code, path="m") for name in names]
        return {check.mutation_of(diff)[1] for diff in diffs}

    assert file_mutation.NEVER_MUTATE_FUNCTION_CALLS == check.SKIPPED_CALLS  # as mutmut ships it
    skipped = made()
    with check.unskipped():
        assert not file_mutation.NEVER_MUTATE_FUNCTION_CALLS
        every = made()
    assert file_mutation.NEVER_MUTATE_FUNCTION_CALLS == check.SKIPPED_CALLS  # filled again
    assert every - skipped == {
        "return isinstance(None, bool) or len(x) > 3",  # the survivor's kind of mutant
        "return isinstance(x, None) or len(x) > 3",
        "return isinstance(bool) or len(x) > 3",
        "return isinstance(x, ) or len(x) > 3",
        "return isinstance(x, bool) or len(None) > 3",
    }
    assert skipped < every
    file_mutation.NEVER_MUTATE_FUNCTION_CALLS.add("print")  # as another version might skip
    try:
        refused = pytest.raises(RuntimeError, match="read what this mutmut leaves out")
        with refused, check.unskipped():
            pass
    finally:
        file_mutation.NEVER_MUTATE_FUNCTION_CALLS.discard("print")


FSTRINGS = (
    "def f(c, t):\n"
    "    held = f'confidence {c:.2f} is below {t:,}' if c else rf'\\d+ items {t!r}'\n"
    "    return held, f'{c}{t}'\n"
)


def made_by(source: str) -> set[str]:
    """What each mutant mutmut makes of `source` (as `src/m.py`, with the settings in force) puts
    in: the lines it changes, as they read after."""
    from mutmut.mutation import file_mutation
    from mutmut.mutation.diff_apply import get_diff_for_mutant

    mutated = file_mutation.mutate_file_contents("src/m.py", source)
    diffs = [get_diff_for_mutant(n, source=mutated.code, path="m") for n in mutated.mutant_names]
    return {check.mutation_of(diff)[1] for diff in diffs}


def test_the_job_s_mutmut_makes_the_changes_of_an_f_string_s_words() -> None:
    """mutmut 3.8.1 changes a plain string's text three ways ("XX" around it, lower case, upper
    case), and never an f-string's: 389 changes of the gate code, 45 of them survivors that changed
    the wording of 17 f-strings (the fourth re-check's finding 2). The job's mutmut adds an operator
    that makes those changes to each run of an f-string's words (`fstring_words`, added by
    `unskipped`), escapes and a raw string's backslashes kept as mutmut keeps them; never to a
    format's letters (`.2f`, `,`); and "XX" around an f-string with no words, as mutmut makes "XXXX"
    of an empty plain string. It is taken away after, and operators other than 3.8.1's are refused,
    so that another version's are never added to unseen."""
    from mutmut.mutation import mutators

    operators = cast(list[Any], mutators.mutation_operators)  # a list, typed as a sequence
    shipped = list(operators)
    alone = made_by(FSTRINGS)
    with check.unskipped():
        every = made_by(FSTRINGS)
    assert operators == shipped  # as it was
    held = "held = f'confidence {c:.2f} is below {t:,}' if c else rf'\\d+ items {t!r}'"
    assert every - alone == {
        held.replace("'confidence ", "'XXconfidence XX"),
        held.replace("'confidence ", "'CONFIDENCE "),
        held.replace(" is below ", "XX is below XX"),
        held.replace(" is below ", " IS BELOW "),
        held.replace("\\d+ items ", "XX\\d+ items XX"),
        held.replace("\\d+ items ", "\\d+ ITEMS "),  # its escape as written: a raw string's
        "return held, f'XX{c}{t}XX'",  # no words: "XX" around it, as mutmut's "" makes "XXXX"
    }
    assert alone < every
    operators.append(operators[0])  # as another version might add one
    try:
        refused = pytest.raises(RuntimeError, match="read what this mutmut leaves out")
        with refused, check.unskipped():
            pass
    finally:
        operators.pop()
    assert operators == shipped


# Texts as a string literal holds them, of kinds the gate code may hold none of: no words at all,
# digits alone, letters outside ASCII (one whose upper case is two letters), a quote, escapes that
# mutmut keeps as they are, and backslashes that a raw string keeps.
TEXTS = ("", "123", "MiXeD case", "été ß", "it's", "a\\nb\\tc\\\\d", "\\x41\\u00e9 x", "\\d+ items")


def test_an_f_string_s_words_are_changed_as_mutmut_changes_a_plain_string_s_text() -> None:
    """`fstring_words` makes of an f-string's words exactly the texts mutmut's own
    `operator_string` makes of a plain string of the same text, prefix (its `f` apart) and quotes:
    for each run of words of each f-string of the gate code, where it stands (194 on 2026-12-03),
    and each f-string there with none, "XX" around it, as mutmut makes "XXXX" of an empty plain
    string (5); and, the same text made the words of an f-string, for each plain string of the
    gate code that could be one as written (not triple-quoted, not bytes, no braces) and each of
    `TEXTS`, plain and raw. A triple-quoted f-string, which the shape rule refuses in a function,
    mutmut would take for a docstring and is not compared. The same comparison over each plain
    string of the package found the one text that differed, the empty string (the sixth fix
    round)."""
    import libcst as cst
    from mutmut.mutation.mutators import operator_string

    def mutmut_s(prefix: str, quote: str, text: str) -> set[str]:
        plain = cst.parse_expression(f"{prefix}{quote}{text}{quote}")
        assert isinstance(plain, cst.SimpleString), text
        return {cast(cst.SimpleString, made).raw_value for made in operator_string(plain)}

    def words_of(fstring: cst.FormattedString) -> set[str]:  # each mutant's words, all its runs
        return {
            "".join(part.value for part in made.parts if isinstance(part, cst.FormattedStringText))
            for made in check.fstring_words(fstring)
        }

    strings: list[cst.SimpleString] = []
    fstrings: list[cst.FormattedString] = []

    class Strings(cst.CSTVisitor):
        def visit_SimpleString(self, node: cst.SimpleString) -> None:
            strings.append(node)

        def visit_FormattedString(self, node: cst.FormattedString) -> None:
            fstrings.append(node)

    for path in GATE:
        cst.parse_module((ROOT / path).read_text(encoding="utf-8")).visit(Strings())
    runs = 0
    for formatted in fstrings:  # the gate code's own, which the job's operator changes
        prefix, quote = (
            formatted.prefix.replace("f", "").replace("F", ""),
            formatted.start[len(formatted.prefix) :],
        )
        if len(quote) == 3:
            continue
        made = list(check.fstring_words(formatted))
        texts = [
            (at, part)
            for at, part in enumerate(formatted.parts)
            if isinstance(part, cst.FormattedStringText)
        ]
        if not texts:
            assert words_of(formatted) == mutmut_s(prefix, quote, "") == {"XXXX"}, formatted.start
        for at, part in texts:
            changed = {made_one.parts[at].value for made_one in made} - {part.value}
            assert changed == mutmut_s(prefix, quote, part.value), part.value
            runs += 1
    gate = len(strings)
    for prefix in ("", "r"):
        for text in TEXTS:
            literal = cst.parse_expression(f'{prefix}"{text}"')
            assert isinstance(literal, cst.SimpleString), text
            strings.append(literal)
    compared = 0
    for node in strings:
        text = node.raw_value
        if len(node.quote) == 3 or set(node.prefix.lower()) - {"r"} or {"{", "}"} & set(text):
            continue
        fstring = cst.parse_expression(f"{node.prefix}f{node.quote}{text}{node.quote}")
        assert isinstance(fstring, cst.FormattedString), node.value
        assert words_of(fstring) == mutmut_s(node.prefix, node.quote, text), node.value
        compared += 1
    assert runs > 0 and compared > gate // 2 > len(TEXTS)  # most of the gate code's are compared


def unchanged_literals(source: str, path: str = "src/m.py", words: bool = True) -> list[str]:
    """Each literal in a function of `source` that no mutant the job's mutmut makes changes
    (`unskipped`), by mutmut's own reading of the code (`create_mutations`): each run of a string's
    words (a docstring apart, and a format's letters, which are no words), an f-string with no
    words, each number and each truth value, wherever mutmut looks in a function (its body, and a
    default that is a name, a number or a string: not a decorator, an annotation or another default,
    which the records list and hold as written); and the words an expression's `=` writes before its
    value (`{c = }`), which no operator changes. A kind of literal mutmut never mutates, wherever it
    is in the gate code, is named here, as the text of an f-string and a triple-quoted string were
    by the fourth re-check (finding 2), and the `=`'s words by the fifth (finding 4). With `words`
    false, an f-string's words are left alone, as mutmut alone leaves them."""
    import libcst as cst
    from libcst.metadata import MetadataWrapper, PositionProvider
    from mutmut.mutation import mutators
    from mutmut.mutation.file_mutation import create_mutations

    operators = cast(list[Any], mutators.mutation_operators)  # a list, typed as a sequence
    with check.unskipped():
        added = operators[-1]
        if not words:
            operators.remove(added)
        try:
            module, mutations, _, _ = create_mutations(path, source)
        finally:
            if not words:
                operators.append(added)
    changed: set[int] = set()  # the nodes some mutant changes (its words, for an f-string's)
    for mutation in mutations:
        before, after = mutation.original_node, mutation.mutated_node
        changed.add(id(before))
        if (
            isinstance(before, cst.FormattedString)
            and isinstance(after, cst.FormattedString)
            and len(before.parts) == len(after.parts)  # a run of words; else "XX" around it
        ):
            pairs = zip(before.parts, after.parts, strict=True)
            changed |= {id(old) for old, new in pairs if new is not old}
    where = MetadataWrapper(module, unsafe_skip_copy=True).resolve(PositionProvider)
    found: list[str] = []

    def said(node: cst.CSTNode, what: str) -> None:
        if id(node) not in changed:
            found.append(f"line {where[node].start.line}: {what}")

    def docstring(body: cst.BaseSuite | Sequence[cst.BaseStatement]) -> cst.CSTNode | None:
        if isinstance(body, cst.BaseSuite):  # a class's or a function's
            body = body.body if isinstance(body, cst.IndentedBlock) else ()
        first = body[0] if body else None
        if isinstance(first, cst.SimpleStatementLine) and len(first.body) == 1:
            value = getattr(first.body[0], "value", None)
            if isinstance(first.body[0], cst.Expr) and isinstance(value, cst.BaseString):
                return value
        return None

    class Literals(cst.CSTVisitor):
        def __init__(self) -> None:
            self.inside = 0  # how many functions it is in
            self.docstrings: set[int] = set()

        def on_visit(self, node: cst.CSTNode) -> bool:
            known = (cst.SimpleString, cst.FormattedString, cst.ConcatenatedString)
            if self.inside and isinstance(node, cst.BaseString) and not isinstance(node, known):
                kind = type(node).__name__  # a template string (Python 3.14), say
                line = where[node].start.line
                found.append(f"line {line}: a string this reads no words of, {kind}")
            return super().on_visit(node)

        def visit_Module(self, node: cst.Module) -> None:
            if (held := docstring(node.body)) is not None:
                self.docstrings.add(id(held))

        def visit_ClassDef(self, node: cst.ClassDef) -> None:
            if (held := docstring(node.body)) is not None:
                self.docstrings.add(id(held))

        def visit_FunctionDef(self, node: cst.FunctionDef) -> None:
            self.inside += 1
            if (held := docstring(node.body)) is not None:
                self.docstrings.add(id(held))

        def leave_FunctionDef(self, original_node: cst.FunctionDef) -> None:
            self.inside -= 1

        def visit_Decorator(self, node: cst.Decorator) -> bool:
            return False  # never mutated; held as written

        def visit_Annotation(self, node: cst.Annotation) -> bool:
            return False  # never mutated, never run

        def visit_Param(self, node: cst.Param) -> bool:
            plain = (cst.Name, cst.BaseNumber, cst.BaseString)
            return node.default is None or isinstance(node.default, plain)

        def visit_SimpleString(self, node: cst.SimpleString) -> None:
            if self.inside and id(node) not in self.docstrings:
                said(node, f"the string {node.value}")

        def visit_FormattedString(self, node: cst.FormattedString) -> None:
            if not self.inside:
                return
            texts = [part for part in node.parts if isinstance(part, cst.FormattedStringText)]
            for part in texts:
                said(part, f"the words {part.value!r} of an f-string")
            if not texts:  # its text is empty, as an empty plain string's is
                said(node, f"an f-string with no words, {cst.Module([]).code_for_node(node)}")

        def visit_FormattedStringExpression(self, node: cst.FormattedStringExpression) -> None:
            if self.inside and node.equal is not None:  # `{c = }` writes `c = ` before the value
                field = cst.Module([]).code_for_node(node)
                said(node, f"the words an expression's `=` writes, {field}")

        def visit_Integer(self, node: cst.Integer) -> None:
            if self.inside:
                said(node, f"the number {node.value}")

        def visit_Float(self, node: cst.Float) -> None:
            if self.inside:
                said(node, f"the number {node.value}")

        def visit_Imaginary(self, node: cst.Imaginary) -> None:
            if self.inside:
                said(node, f"the number {node.value}")

        def visit_Name(self, node: cst.Name) -> None:
            if self.inside and node.value in ("True", "False"):
                said(node, f"the truth value {node.value}")

    module.visit(Literals())
    return found


def test_every_literal_in_a_function_of_the_gate_code_is_changed_by_a_mutant() -> None:
    """Each run of a string's words, each number and each truth value in a function of the gate
    code is changed by a mutant the job's mutmut makes (`unchanged_literals`): no kind of literal
    there is one mutmut never mutates. The fourth re-check's two (finding 2) are named, and the
    gate code holds neither now: the text of an f-string, which the job's mutmut changes
    (`fstring_words`), and a triple-quoted string that is no docstring, which the shape rule
    refuses in a function (`triple_quoted`), as mutmut alone, or the plain operators, left them. So
    are the words an expression's `=` writes (the fifth re-check's finding 4), which no operator
    changes and the gate code holds none of."""
    for path in GATE:
        assert unchanged_literals((ROOT / path).read_text(encoding="utf-8"), path) == [], path
    shapes = (
        "def f(c, t, unit='mg', strict=True):\n"
        "    '''Its docstring, which no mutant changes.'''\n"
        "    pattern = '''^confidence (?:>=|<) '''\n"
        "    reason = f'confidence {c:.2f} is below {t:,}' if c > 0.5 else 1e999\n"
        "    joined = f'{c}{t}'\n"
        "    return isinstance(c, bool) or (reason, pattern, unit, strict, joined, len('abc'))\n"
    )
    assert unchanged_literals(shapes) == [
        "line 3: the string '''^confidence (?:>=|<) '''",  # the shape rule refuses it
        "line 4: the number 1e999",  # one more is still infinite: no mutant can be made
    ]
    # A kind of string this reads no words of is named, whatever mutmut makes of it: a template
    # string, which libcst reads though no Python the suite runs on does.
    assert unchanged_literals("def f(x):\n    return t'x {x}'\n") == [
        "line 2: a string this reads no words of, TemplatedString"
    ]
    # The words an expression's `=` writes before its value (`f'{c = }'` writes `c = 0.42`, as
    # `f'c = {c!r}'` does), which no operator changes: the fifth re-check's finding 4. Named, with
    # a format or a conversion too.
    assert unchanged_literals("def f(c):\n    return f'{c = }', f'{c=:.2f}' + f'{c=!s}'\n") == [
        "line 2: the words an expression's `=` writes, {c = }",
        "line 2: the words an expression's `=` writes, {c=:.2f}",
        "line 2: the words an expression's `=` writes, {c=!s}",
    ]
    from mutmut.mutation import mutators

    every = list(mutators.mutation_operators)
    alone = unchanged_literals(shapes, words=False)  # as mutmut alone leaves an f-string's words
    assert mutators.mutation_operators == every
    assert alone == [
        "line 3: the string '''^confidence (?:>=|<) '''",
        "line 4: the words 'confidence ' of an f-string",
        "line 4: the words ' is below ' of an f-string",
        "line 4: the number 1e999",
        "line 5: an f-string with no words, f'{c}{t}'",
    ]


def test_the_gate_code_s_formats_are_ones_whose_letters_upper_case_leaves_alike() -> None:
    """The job's mutmut never changes a format's letters (`fstring_words`): `.2f` in upper case
    gives the same digits for every finite number, and each number the gate code formats so is a
    confidence or a threshold, which reach it finite (a reading of the providers and the
    manifest's model, which `scripts/check_mutants.py` states as one), and `,` has no letters. So
    the gate code formats with these two only; another (`x`, whose upper case is other digits)
    fails here first."""
    import libcst as cst

    found: set[str] = set()

    class Formats(cst.CSTVisitor):
        def visit_FormattedStringExpression(self, node: cst.FormattedStringExpression) -> None:
            if node.format_spec:
                found.add("".join(cst.Module([]).code_for_node(p) for p in node.format_spec))

    for path in GATE:
        cst.parse_module((ROOT / path).read_text(encoding="utf-8")).visit(Formats())
    assert found == {".2f", ","}


OTHER_CODE = (
    "import functools\n"
    "LIMIT = 3\n"
    "class Model:\n"
    "    allow_auto: bool = True\n"
    "@functools.cache\n"
    "def decorated(x):\n"
    "    return x + 1\n"
    "def f(x):\n"
    "    return isinstance(x, bool) or len(x) > LIMIT\n"
)
MOD = "src/m/mod.py"
SETTINGS = '[tool.mutmut]\nsource_paths = ["src"]\nonly_mutate = ["src/m/mod.py"]\n'
SETTINGS += 'also_copy = ["agents"]\n'


def checked_out(root: Path, source: str = OTHER_CODE, alone: bool = False) -> None:
    """A checkout at `root`: its gate file `MOD` (`source`), another module, a test, an agent's
    file, its settings and lock; and a `mutants/` the job's mutmut made of it (with `alone`, one
    `mutmut run` alone made): the mutated file, its record (each mutant killed), and mutmut's
    copies of the rest, and of Python's caches beside them, which no comparison reads."""
    from mutmut.mutation import file_mutation

    files = {
        MOD: source,
        "src/m/other.py": "VALUE = 1\n",
        "tests/test_mod.py": "def test_mod():\n    assert True\n",
        "agents/a/agent.yaml": "id: mendari-test/a\n",
        "pyproject.toml": SETTINGS,
        "uv.lock": "version = 1\n",
        "tests/__pycache__/test_mod.cpython-312.pyc": "compiled",
    }
    for name, text in files.items():
        for where in (root, root / "mutants"):
            (where / name).parent.mkdir(parents=True, exist_ok=True)
            (where / name).write_text(text)
    with contextlib.nullcontext() if alone else check.unskipped():
        mutated = file_mutation.mutate_file_contents(MOD, source)
    (root / "mutants" / MOD).write_text(mutated.code)
    names = [f"m.mod.{name}" for name in mutated.mutant_names]
    held = {"exit_code_by_key": dict.fromkeys(names, 1)}
    hashes = {"hash_by_function_name": mutated.hash_by_function_name}
    (root / "mutants" / f"{MOD}.meta").write_text(json.dumps({**held, **hashes}))
    (root / "mutants" / f"{MOD}.spans").write_text("{}")  # mutmut's own, as its run leaves it
    (root / "mutants" / "tests" / "__pycache__" / "conftest.cpython-312.pyc").write_text("x")


AFRESH = (
    ": make `mutants/` afresh with it (`mutmut run` alone skips the arguments of `len` and "
    "`isinstance`, and an f-string's words)"
)


def test_a_mutants_folder_made_otherwise_or_of_other_code_fails(tmp_path: Path) -> None:
    """A `mutants/` made by `mutmut run` alone counts none of the mutants it skips (the
    arguments of `len` and `isinstance`, an f-string's words), and one made of other code
    counts that code's: either fails, whatever its verdicts (`made_otherwise`). Other code is
    any of what mutmut runs the tests on there: the mutated file, compared whole with what the
    job's mutmut makes of the file now (it was compared by the functions mutmut mutates alone, so
    a change at module or class level, or to a decorated function, passed: the fourth re-check's
    finding 3), and every file mutmut copies beside it (the rest of `src/`, the tests, and what
    `also_copy` names), compared byte for byte with the checkout's, so that verdicts of tests
    since changed fail too."""
    checked_out(tmp_path / "fresh")
    assert check.made_otherwise([MOD], tmp_path / "fresh") == []  # as the job's mutmut makes it
    # A link in the checkout, whose target mutmut's copy holds (`shutil.copytree` follows it).
    (tmp_path / "fresh" / "agents" / "b").symlink_to(tmp_path / "fresh" / "agents" / "a")
    shutil.copytree(
        tmp_path / "fresh" / "agents" / "a", tmp_path / "fresh" / "mutants" / "agents" / "b"
    )
    assert check.made_otherwise([MOD], tmp_path / "fresh") == []
    checked_out(tmp_path / "alone", alone=True)
    assert check.made_otherwise([MOD], tmp_path / "alone") == [
        f"`mutants/` holds what mutmut makes of {MOD} otherwise than the job's mutmut "
        "(`scripts/run_mutmut.py`) makes of it as it is: 5 of its mutants are not there and 0 "
        f"there it does not make, and its mutated text is not what it makes now{AFRESH}"
    ]
    # Changed since mutmut ran: the mutated function, a value at module level, a field's type at
    # class level, a decorated function (the last three passed before).
    for old, new, functions in (
        ("> LIMIT", ">= LIMIT", "; the code of 1 functions is not what was mutated"),
        ("LIMIT = 3", "LIMIT = 4", ""),
        ("allow_auto: bool", "allow_auto: object", ""),
        ("x + 1", "x + 2", ""),
    ):
        root = tmp_path / f"changed-{old}"
        checked_out(root)
        (root / MOD).write_text(OTHER_CODE.replace(old, new))
        assert check.made_otherwise([MOD], root) == [
            f"`mutants/` holds what mutmut makes of {MOD} otherwise than the job's mutmut "
            "(`scripts/run_mutmut.py`) makes of it as it is: 0 of its mutants are not there and "
            f"0 there it does not make{functions}, and its mutated text is not what it makes "
            f"now{AFRESH}"
        ], old
    # A copy beside it, since changed, removed or added: a test, another module, an agent's file.
    root = tmp_path / "copies"
    checked_out(root)
    (root / "tests" / "test_mod.py").write_text("def test_mod():\n    assert False\n")
    (root / "src" / "m" / "other.py").unlink()
    (root / "agents" / "a" / "new.yaml").write_text("x: 1\n")
    (root / "src" / "m" / "__pycache__").mkdir()
    (root / "src" / "m" / "__pycache__" / "other.cpython-312.pyc").write_text("y")  # a cache
    assert check.made_otherwise([MOD], root) == [
        "`mutants/` holds a copy of the code and the tests mutmut ran that is not this "
        "checkout's (files that differ: tests/test_mod.py; not there: agents/a/new.yaml; there, "
        "and not in this checkout: src/m/other.py): make `mutants/` afresh"
    ]
    names = [f"tests/test_{n}.py" for n in range(7)]
    for name in names:
        (root / name).write_text("def test_x():\n    pass\n")
    (said,) = check.made_otherwise([MOD], root)
    assert f"not there: agents/a/new.yaml, {', '.join(names[:4])}, and 3 more;" in said


def test_every_record_names_the_gate_code_says_why_and_rests_on_the_code_as_it_is() -> None:
    """Each record names a function of the gate code and code that is there, with a reason of a
    sentence, and its hash is the code's now (`stale`): a change to what a reason rests on fails
    here, in the job `test (3.12)` (whose whole suite holds this file; `test (3.11)` and `test
    (3.13)` run `-m core`), before the job `mutation` runs. And each name it rests on is code its
    function reaches or is reached by (`unrelated`)."""
    held = check.Baseline.read(BASELINE)
    functions = check.functions_of(GATE)
    for _, entry in held.records():
        assert entry.function in functions, entry
        assert entry.before != entry.after, entry
        assert len(entry.reason.strip()) >= 20 and "\n" not in entry.reason, entry
    for record in held.unmutated:
        assert record.function in functions, record
        assert len(record.reason.strip()) >= 20 and "\n" not in record.reason, record
    keys = [entry.key for _, entry in held.records()]
    assert len(keys) == len(set(keys)), "a mutant is recorded twice"
    named = [record.function for record in held.unmutated]
    assert len(named) == len(set(named)), "a function is recorded twice"
    assert 0 < held.floor <= 100
    assert check.stale(held) == []
    assert check.unrelated(held, check.graph_of(GATE)) == []


def test_the_floor_is_not_lower_than_the_merge_base_held() -> None:
    """Against each branch the change is to merge into: its own base, and main
    (`tests/support/merge_base.py`)."""
    texts = [text for text in texts_at_merge_bases(BASELINE) if text is not None]
    if not texts:
        pytest.skip("no merge base has a mutation floor")
    for text in texts:
        assert check.Baseline.read(BASELINE).floor >= check.Baseline.parse(text).floor


def test_no_record_is_new_for_code_the_merge_base_held_as_it_is() -> None:
    """A record the merge base did not hold rests on code this change made (`unfounded`): a
    mutant of code as the merge base holds it was killed there, or recorded, so a new record
    for it would stand for a weaker test. So the floor's file cannot grow a record for nothing:
    the floor test sees each record added, not only how many there are. mutmut's own version
    changed is the exception (another version makes other mutants), read from `uv.lock` as the
    job `mutation` reads it (`check.mutmut_versions`), never from how the pin is spelled.
    Against each branch the change is to merge into: its own base, and main."""
    now = check.Baseline.read(BASELINE)
    here = check.mutmut_versions((ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert here, "uv.lock holds no mutmut"
    compared = 0
    for base in merge_bases():
        text = text_at(base, BASELINE.relative_to(ROOT).as_posix())
        if text is None or check.mutmut_versions(text_at(base, "uv.lock")) != here:
            continue  # no records there; or another mutmut, whose mutants are other ones
        compared += 1
        before = check.Baseline.parse(text)
        assert check.unfounded(before, now, then=functools.partial(text_at, base)) == [], base
    if not compared:
        pytest.skip("no merge base has mutation records made by this mutmut")


def lock_of(*versions: str, name: str = "mutmut") -> str:
    """A `uv.lock` holding `name` at each of `versions` (more than one where markers split it)."""
    head = 'version = 1\nrevision = 3\nrequires-python = ">=3.11"\n'
    return head + "".join(
        f'\n[[package]]\nname = "{name}"\nversion = "{version}"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        for version in versions
    )


def test_a_record_a_change_adds_is_held_against_each_base_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second re-check's finding 6, for the records: a pull request opened against W, a
    branch that records a mutant of code main holds as it is (a test weakened, a record in its
    place), was compared with W alone, which holds the record, and passed; retargeted to main,
    nothing runs again. `--base` given more than once (CI: a pull request's base, and main) now
    holds the change against each, in any order: a record main does not hold must rest on code
    changed since main, and is listed for the reviewer. One merge base is read once."""
    git = git_in(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[dependency-groups]\ndev = ["mutmut==3.8.1"]\n')
    (tmp_path / "uv.lock").write_text(lock_of("3.8.1"))
    module = tmp_path / "src" / "m" / "mod.py"
    module.parent.mkdir(parents=True)
    module.write_text("def f(x):\n    return x < 3\n")
    records = tmp_path / check.BASELINE_FILE
    records.parent.mkdir(parents=True)
    record = {
        "function": "m.mod.f",
        "before": "return x < 3",
        "after": "return x <= 3",
        "reason": "a reason of a sentence, which no machine can check",
    }

    def held(*equivalent: dict[str, str]) -> None:
        said = {"format": check.FORMAT, "floor": 100.0, "equivalent": list(equivalent)}
        records.write_text(json.dumps(said))

    held()
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-q", "-m", "main: no record")
    git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD"))
    held(record)
    git("commit", "-q", "-am", "W: a record for code main holds as it is")
    weak = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/weak", weak)
    (tmp_path / "notes.txt").write_text("B: a change of its own, on W\n")
    git("add", ".")
    git("commit", "-q", "-m", "B")
    monkeypatch.setattr(check, "ROOT", tmp_path)
    now = check.Baseline.read(records)
    listed = [
        f"equivalent, `m.mod.f: return x < 3 -> return x <= 3`: {record['reason']} (rests on "
        "its function alone)"
    ]
    assert check.held_against(["origin/weak"], now) == ([], [], [])  # as CI's run saw it
    assert check.held_against(["origin/weak", weak], now) == ([], [], [])  # one merge base
    merge = git("merge-base", "origin/main", "HEAD")[:8]
    for order in (["origin/weak", "origin/main"], ["origin/main", "origin/weak"]):
        assert check.held_against(order, now) == (
            listed,
            [
                f"against origin/main (merge base {merge}): recorded as equivalent since the "
                "merge base, and the code it rests on is as the merge base holds it: m.mod.f: "
                "return x < 3 -> return x <= 3 (rests on m.mod.f)"
            ],
            [],
        ), order
    module.write_text("def f(x):\n    return x < 4\n")  # had the change made f, it would stand
    git("commit", "-q", "-am", "B': f changed")
    assert check.held_against(["origin/weak", "origin/main"], now) == (listed, [], [])


def test_mutmut_s_version_is_read_from_the_lock_however_its_pin_is_spelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record for code nobody changed must fail (`unfounded`), unless mutmut's version changed,
    whose mutants are other ones; the exemption was read from the spelling of the pin's entry in
    pyproject.toml, so one space (`"mutmut ==3.8.1"`, the same requirement, `uv.lock` still
    holding) switched the rule off in both jobs, and nothing said so (the third re-check's
    finding 2). The version is now read from `uv.lock`, the mutmut `uv sync --locked` installs,
    as PEP 440 reads it. Where it did change, the records added are not compared, and the
    summary says so, and why."""
    git = git_in(tmp_path)
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[dependency-groups]\ndev = ["mutmut==3.8.1"]\n')
    (tmp_path / "uv.lock").write_text(lock_of("3.8.1"))
    module = tmp_path / "src" / "m" / "mod.py"
    module.parent.mkdir(parents=True)
    module.write_text("def f(x):\n    return x < 3\n")
    records = tmp_path / check.BASELINE_FILE
    records.parent.mkdir(parents=True)
    said = {"format": check.FORMAT, "floor": 100.0, "equivalent": []}
    records.write_text(json.dumps(said))
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-q", "-m", "main: no record")
    git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD"))
    record = {
        "function": "m.mod.f",
        "before": "return x < 3",
        "after": "return x <= 3",
        "reason": "a reason of a sentence, for code nobody changed",
    }
    records.write_text(json.dumps({**said, "equivalent": [record]}))
    pyproject.write_text('[dependency-groups]\ndev = ["mutmut ==3.8.1"]\n')  # one space
    git("commit", "-q", "-am", "a record for code main holds as it is, the pin re-spelled")
    monkeypatch.setattr(check, "ROOT", tmp_path)
    now = check.Baseline.read(records)
    unfounded = (
        "recorded as equivalent since the merge base, and the code it rests on is as the merge "
        "base holds it: m.mod.f: return x < 3 -> return x <= 3 (rests on m.mod.f)"
    )
    _, failures, *_ = check.held_against(["origin/main"], now)
    assert failures == [unfounded]
    for spelled in ("3.8.1.0", "3.8.01"):  # the same version, as PEP 440 reads it
        (tmp_path / "uv.lock").write_text(lock_of(spelled))
        git("commit", "-q", "-am", f"the lock's version written {spelled}")
        assert check.held_against(["origin/main"], now)[1] == [unfounded], spelled
    (tmp_path / "uv.lock").write_text(lock_of("3.9.0"))
    pyproject.write_text('[dependency-groups]\ndev = ["mutmut==3.9.0"]\n')
    git("commit", "-q", "-am", "another mutmut")
    merge = git("merge-base", "origin/main", "HEAD")[:8]
    added, failures, uncompared = check.held_against(["origin/main"], now)
    assert (len(added), failures) == (1, [])
    assert uncompared == [
        f"against origin/main (merge base {merge}): `uv.lock` holds mutmut 3.9.0 here and 3.8.1 "
        "there, and another mutmut makes other mutants, so no record added was held to the code "
        "it rests on (`unfounded`): each is listed above, whole, for its reviewer"
    ]
    verdict = check.judge([], now)
    assert f"- {uncompared[0]}" in check.summary(verdict, now, [], added, uncompared)
    assert check.mutmut_versions(lock_of("3.8.1", "3.8.2")) == check.mutmut_versions(
        lock_of("3.8.2", "3.8.1.0")
    )
    assert check.mutmut_versions(lock_of("3.8.1", name="not-mutmut")) == frozenset()
    assert check.mutmut_versions(None) == frozenset()
    (tmp_path / "uv.lock").write_text(lock_of("3.8.1", name="not-mutmut"))
    git("commit", "-q", "-am", "no mutmut in the lock")
    with pytest.raises(ValueError, match=r"uv\.lock holds no mutmut"):
        check.held_against(["origin/main"], now)


@pytest.mark.parametrize(
    ("mutating", "ci"), [(True, True), (True, False), (False, True), (False, False)]
)
def test_property_tests_draw_fixed_examples_under_mutation_testing(
    mutating: bool, ci: bool
) -> None:
    """Under mutmut (`MUTANT_UNDER_TEST` set) the suite's Hypothesis profile fixes the examples,
    replays no failure an earlier run saved and fails no test for taking long (no deadline, no
    health check of slow generation), so a mutant's verdict never depends on chance or on the
    machine's speed (`tests/conftest.py`): the same profile with `CI` set (on GitHub Actions,
    whose `GITHUB_ACTIONS` also makes Hypothesis load its own `ci` profile) and without it (a
    developer's machine). Any other run is left to Hypothesis's own profiles: the profile is
    not even registered."""
    ci_names = ("CI", "GITHUB_ACTIONS")
    environment = {
        k: v for k, v in os.environ.items() if k != "MUTANT_UNDER_TEST" and k not in ci_names
    }
    if mutating:
        environment["MUTANT_UNDER_TEST"] = "stats"
    if ci:
        environment.update(CI="true", GITHUB_ACTIONS="true")
    code = (
        "import tests.conftest\n"
        "from hypothesis import HealthCheck, settings\n"
        "from hypothesis.errors import InvalidArgument\n"
        "try:\n"
        "    settings.get_profile('mutation')\n"
        "except InvalidArgument:\n"
        "    print('none')\n"
        "else:\n"
        "    held = settings.default\n"
        "    print('mutation', held.derandomize, held.database is None, held.deadline is None,\n"
        "          HealthCheck.too_slow in held.suppress_health_check, held.max_examples)\n"
    )
    ran = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=environment, capture_output=True, text=True
    )
    assert ran.returncode == 0, ran.stderr
    expected = ["mutation", "True", "True", "True", "True", "100"] if mutating else ["none"]
    assert ran.stdout.split() == expected


@pytest.mark.parametrize("mutating", [True, False])
def test_a_session_under_mutation_testing_keeps_its_temporary_files_apart(
    tmp_path: Path, mutating: bool
) -> None:
    """Under mutmut (`MUTANT_UNDER_TEST` set) a session's `tmp_path` is in a folder of its own,
    made fresh and removed at the session's end, never in the root pytest's numbered folders
    share (`tests/conftest.py`, `pytest_configure`): hundreds of mutants' sessions side by side
    cleaning that root left pytest's walk of it unclosed, a warning that failed a session whose
    tests all passed, so that two fresh runs in twelve read a mutant no test kills as killed.
    Any other run keeps pytest's own folders."""
    test = tmp_path / "test_where.py"
    test.write_text("def test_where(tmp_path):\n    print('AT', tmp_path)\n")
    # A session of its own: none of this run's database, lock ratchet or pytest-xdist worker.
    environment = {
        k: v
        for k, v in os.environ.items()
        if k != "MUTANT_UNDER_TEST"
        and not k.startswith(("MENDARI_TEST_", "MENDARI_LOCK_", "PYTEST_"))
    }
    if mutating:
        environment["MUTANT_UNDER_TEST"] = "stats"
    command = [sys.executable, "-m", "pytest", "-q", "-s", "-n", "0", "-p", "no:cacheprovider"]
    ran = subprocess.run(
        [*command, "-p", "tests.conftest", str(test)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    (where,) = [Path(line[3:]) for line in ran.stdout.splitlines() if line.startswith("AT ")]
    if mutating:
        assert where.parent.name.startswith("mendari-mutant-"), where
        assert not where.parent.exists()  # removed at the session's end
    else:
        assert where.parent.name.startswith("pytest-") and where.exists(), where


# A command that runs mutmut's own `mutmut run`: through uv or python, or at the start of a line.
RUNS_MUTMUT = re.compile(
    r"(?:\buv\s+run|\bpython3?\s+-m)\s+mutmut\s+run\b|^\s*\$?\s*mutmut\s+run\b", re.M
)


def test_no_record_says_to_make_the_mutants_with_mutmut_run_alone() -> None:
    """`mutmut run` alone makes a `mutants/` the check refuses (`made_otherwise`): the job's
    mutmut is `scripts/run_mutmut.py`, and five records still described the other (the fourth
    re-check's finding 5): two said to run it through uv, `pyproject.toml` named mutmut's
    version alone for which mutants there are and never the wrapper, and a test counted "the
    1,578 mutants", undated. No tracked file holds a command that runs `mutmut run` (`notes/` and
    `tasks/` apart: what was, kept as it was), and each comment of `pyproject.toml` on mutmut
    names the wrapper. `ci.yml`'s steps are held to it by the test of its job."""
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True
    )
    said = []
    for name in listed.stdout.split("\0"):
        if not name or name.startswith(("notes/", "tasks/")) or not (ROOT / name).is_file():
            continue
        try:
            text = (ROOT / name).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # not text
        said += [f"{name}: {match.group().strip()}" for match in RUNS_MUTMUT.finditer(text)]
    assert said == []
    run = "mutmut" + " run"  # spelled apart, so that this file holds no such command
    assert RUNS_MUTMUT.findall(f"after `uv run {run}`\n$ {run} --max-children 4\n") == [
        f"uv run {run}",
        f"$ {run}",
    ]
    assert not RUNS_MUTMUT.findall("`mutmut run` alone skips; this runs `mutmut run` itself")
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for marker in ('"mutmut==', "[tool.mutmut]"):  # the pin, and mutmut's settings
        comment = comment_above(pyproject, marker)
        assert comment and "scripts/run_mutmut.py" in " ".join(comment.split()), marker


def comment_above(text: str, marker: str) -> str:
    """The comment lines just above the first line of `text` that begins with `marker`."""
    lines = text.splitlines()
    at = next(index for index, line in enumerate(lines) if line.lstrip().startswith(marker))
    held: list[str] = []
    for line in reversed(lines[:at]):
        if not line.strip().startswith("#"):
            break
        held.append(line)
    return "\n".join(reversed(held))


def test_ci_lists_the_records_a_pull_request_adds_against_its_merge_base() -> None:
    """The job `mutation` reads the merge base: it fetches the whole history, and gives the
    check a pull request's base, whose records it lists and holds the added ones to."""
    job = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"][
        "mutation"
    ]
    (checkout,) = [step for step in job["steps"] if "actions/checkout" in step.get("uses", "")]
    assert checkout["with"]["fetch-depth"] == 0
    (checked,) = [s for s in job["steps"] if "scripts/check_mutants.py" in s.get("run", "")]
    assert checked["env"] == {"BASE": "${{ github.event.pull_request.base.sha }}"}
    assert '${BASE:+--base "$BASE" --base origin/main}' in checked["run"]  # and main's


def test_ci_s_job_always_ends_in_words_mutmut_bounded_and_the_check_given_what_is_left() -> None:
    """A job cancelled at its limit names nothing (the second re-check's finding 5). So the job
    `mutation` shares its time: mutmut's step is stopped before the job's limit, the check runs
    even then (naming each mutant mutmut did not run), and it is given as its budget what is
    left until a margin before the job's limit, from the job's own start."""
    job = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"][
        "mutation"
    ]
    steps = job["steps"]
    assert steps[0]["run"] == 'echo "STARTED=$(date +%s)" >> "$GITHUB_ENV"'
    # mutmut as `scripts/run_mutmut.py` runs it, making what it skips in the arguments of `len`
    # and `isinstance` (the third re-check's finding 3); never `mutmut run` alone.
    mutmut = "uv run python scripts/run_mutmut.py"
    (mutating,) = [step for step in steps if step.get("run") == mutmut]
    assert not [step for step in steps if "mutmut run" in step.get("run", "")]
    (checking,) = [s for s in steps if "scripts/check_mutants.py" in s.get("run", "")]
    budget = re.search(
        r"budget=\$\(\( STARTED \+ (\d+) \* 60 - \$\(date \+%s\) \)\)", checking["run"]
    )
    assert budget is not None and '--budget "$budget"' in checking["run"]
    assert mutating["timeout-minutes"] < int(budget[1]) < job["timeout-minutes"]
    assert checking["if"] == "${{ !cancelled() }}"


# The forms of the figures the comment above the job `mutation` gives, each one way (the comment
# names the forms of its times), as `prose` reads it: the job's minutes, one decimal, over runs
# ("4.2 to 7.4 minutes"), or in a run named by its id ("10.4 in 47236574004", "7.7 and 9.2 in
# 47231266226": the minutes; the id is a run's); a bound of them ("under 10", "under 10 minutes":
# not "under 90%", nor "under 0." ending a sentence); a step's seconds ("415 s and 509 s for
# mutmut", "36 s for the check"); `test (3.12)`'s minutes ("`test (3.12)` took 11.0 to 17.4");
# a limit ("its limit 2 minutes", "timed out after 2 minutes", "The job's 30 minutes"),
# mutmut's step's ("stopped at 20") and the check's budget ("until 28 (`--budget`)"); the most
# mutants run again ("more than 14 stopped"); and what is no time: a run's id, a count with a
# comma and no unit after it, a date, a pull request, a commit. A form that begins with a number
# begins where the number does (`AT_A_NUMBER`), and each reads a number whole, so that no number
# is read in part, or by two forms (`unread_figures`: the eighth re-check's finding 3, "1,200 s
# for mutmut" read as a count and, over its last digits, as a step's 200 seconds). A unit of
# time after a number, written out or abbreviated (`UNIT_AFTER`: `s`, `ms`, `m`, `h`, `min`,
# `sec`, `hr`...), is read with its number by a form of time, or fails, so a count is a number
# with no unit after it (the ninth re-check's finding 3: "mutmut's step took 1,640 s" was read
# as a count, its `s` no unit the readers named). A step's seconds are read ungrouped
# (`SECONDS`): grouped, no form reads them, and they fail.
AT_A_NUMBER = r"(?<![\d,.])"
SECONDS = r"(\d+)"  # whole seconds, their digits ungrouped: grouped, no form reads them
# A unit of time, written out or abbreviated, as it may stand after a number: with a space, a
# hyphen or nothing between them, and no letter after it ("10m40s" holds two; "2 more" none).
UNIT = r"(?i:ms|s|m|h|mins?|minutes?|secs?|seconds?|hrs?|hours?|milliseconds?|millis?)(?![A-Za-z])"
UNIT_AFTER = re.compile(r"\d[\s-]*" + UNIT)
RANGE = re.compile(AT_A_NUMBER + r"(\d+\.\d) to (\d+\.\d) minutes\b")
UNDER = re.compile(r"\bunder (\d+(?:\.\d+)?)(?: minutes?)?\b(?![.\d%])")
IN_A_RUN = re.compile(AT_A_NUMBER + r"(\d+\.\d)(?: and (\d+\.\d))?(?= in \d{8,}\b)")
OF_A_STEP = re.compile(
    AT_A_NUMBER + SECONDS + r" s(?: and " + SECONDS + r" s)? for (mutmut|the check)\b"
)
TEST_TOOK = re.compile(r"`test \(3\.\d+\)`(?: took \d+\.\d(?:(?:,| and| to) \d+\.\d)*)?")
LIMIT = re.compile(r"(?:\blimit|timed out after|The job's) (\d+) minutes\b")
STOPPED_AT = re.compile(r"\bstopped at (\d+)\b(?![.\d])")
BUDGET_UNTIL = re.compile(r"\buntil (\d+) \(`--budget`\)")
MOST_STOPPED = re.compile(r"\bmore than (\d+) stopped\b")
NO_TIME = re.compile(
    r"\b\d{8,}\b"  # a run's id
    r"|\b\d{1,3}(?:,\d{3})+\b(?![\s-]*" + UNIT + r")"  # a count with a comma, no unit after it
    r"|\b\d{4}-\d{2}-\d{2}\b"  # a date
    r"|#\d+\b"  # a pull request
    r"|\b(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b"  # a commit
)
# The forms of time: every form but what is no time, each of which reads a unit after a number
# only where it reads the number with it.
TIMES = (
    RANGE, UNDER, IN_A_RUN, OF_A_STEP, TEST_TOOK, LIMIT, STOPPED_AT, BUDGET_UNTIL, MOST_STOPPED,
)  # fmt: skip
FIGURES = (*TIMES, NO_TIME)
# What is read for a figure: every number as written, its digits with a decimal point or a comma
# between them; every unit of time, but in backticks, where the comment names a form; and every
# number written in words (but "one", which is also a word).
NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
UNITS = re.compile(r"\b(?:minutes?|mins?|seconds?|secs?|hours?|hrs?)\b", re.IGNORECASE)
IN_BACKTICKS = re.compile(r"`[^`]*`")
NUMBER_WORDS = re.compile(
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen"
    r"|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy"
    r"|eighty|ninety|hundred|thousand|million|dozen|half)\b",
    re.IGNORECASE,
)


def the_job_s_comment() -> str:
    """The comment above the job `mutation` in `ci.yml`, as one line of words."""
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    start = ci.index("\n  mutation:\n")
    return prose(ci[start : ci.index("    runs-on:", start)])


def unread_figures(text: str) -> list[str]:
    """What `text` holds of a number or a time that is not read as one figure of one form of
    `FIGURES`, where it stands: a number (`NUMBER`) that no form reads, that two forms read, or
    that a form reads only part of; a unit of time after a number (`UNIT_AFTER`, written out or
    abbreviated) that no form of time (`TIMES`) reads with its number; a unit of time written
    out, outside backticks, that no form reads; a number in words. The seventh re-check's finding
    7: the readers read a few spellings, and "12 min", "12m", "12:05", "twelve minutes", "a
    640-second run" and "10m40s", a slower run, each passed unread. The eighth's finding 3:
    "1,200 s for mutmut" was read twice, as a count and, over its last digits, as a step's 200
    seconds, so a slower run passed as a faster one. The ninth's finding 3: "mutmut's step took
    1,640 s" was read as a count, its `s` no unit the readers named, and passed."""
    read = [match.span() for figure in FIGURES for match in figure.finditer(text)]
    timed = [match.span() for figure in TIMES for match in figure.finditer(text)]
    quoted = [match.span() for match in IN_BACKTICKS.finditer(text)]

    def within(match: re.Match[str], spans: list[tuple[int, int]]) -> bool:
        return any(start <= match.start() and match.end() <= end for start, end in spans)

    def once(match: re.Match[str]) -> bool:
        over = [(start, end) for start, end in read if start < match.end() and match.start() < end]
        return len(over) == 1 and within(match, over)

    left = [match[0] for match in NUMBER.finditer(text) if not once(match)]
    left += [match[0] for match in UNIT_AFTER.finditer(text) if not within(match, timed)]
    left += [match[0] for match in UNITS.finditer(text) if not within(match, read + quoted)]
    return left + [match[0] for match in NUMBER_WORDS.finditer(text)]


def the_job_s_times(comment: str) -> set[float]:
    """Every time `ci.yml`'s comment gives for the job `mutation` in the runs it names, in
    minutes: each end of a range, and each time in a run named by its id. Every number of the
    comment, in figures or in words, and every unit of time, is read as one of the figures its
    forms give, where it stands (`unread_figures`), or this fails: a time written otherwise (the
    seventh re-check's finding 7), a whole minute, a figure read in one place and given again
    unread in another (the sixth's finding 8)."""
    left = unread_figures(comment)
    assert not left, f"a number or a time in ci.yml's comment that is not read: {left}"
    of_the_job = TEST_TOOK.sub("`test`", comment)  # `test (3.12)`'s minutes are another job's
    times = {float(end) for pair in RANGE.findall(of_the_job) for end in pair}
    times |= {float(time) for pair in IN_A_RUN.findall(of_the_job) for time in pair if time}
    return times


def the_job_s_seconds(comment: str) -> dict[str, list[int]]:
    """Every time in seconds `ci.yml`'s comment gives for a step of the job `mutation`, by the
    step: mutmut's, and the check's (`OF_A_STEP`); every number of the comment read or this fails
    (`unread_figures`, as `the_job_s_times`)."""
    left = unread_figures(comment)
    assert not left, f"a number or a time in ci.yml's comment that is not read: {left}"
    steps: dict[str, list[int]] = {"mutmut": [], "the check": []}
    for match in OF_A_STEP.finditer(comment):
        steps[match[3]] += [int(seconds) for seconds in match.groups()[:2] if seconds]
    return steps


def prose(text: str) -> str:
    """Comments or Markdown as one line of words: each line's comment marker and the breaks gone."""
    return " ".join(line.strip().removeprefix("#").strip() for line in text.splitlines())


def test_the_job_s_minutes_are_given_where_its_runs_are_named() -> None:
    """The job `mutation`'s minutes vary from run to run, so a range of them is a figure of the
    runs that gave it, which `ci.yml` names beside it. `scripts/check_mutants.py` gave one of its
    own that no named runs gave ("4.4 to 7.4", the third re-check's finding 6), and then a bound
    ("under 10") that a run `ci.yml` named passed (10.4: the fifth re-check's finding 5). A
    script gives neither and points to `ci.yml`; every other record that gives a range gives one
    of `ci.yml`'s, and a bound that no time `ci.yml` names reaches."""
    comment = the_job_s_comment()
    named = set(RANGE.findall(comment))
    times = the_job_s_times(comment)
    assert named and all(float(bound) > max(times) for bound in UNDER.findall(comment))
    for script in ("check_mutants.py", "check_coverage.py", "run_mutmut.py"):
        text = prose((ROOT / "scripts" / script).read_text(encoding="utf-8"))
        assert not RANGE.findall(text) and not UNDER.findall(text), script
    records = {
        "CLAUDE.md": "The gate code's mutation score (core/policy.py, core/spec.py; CI:",
        "tasks/todo.md": "The job `mutation` on every change:",
    }
    for path, opening in records.items():
        text = prose((ROOT / path).read_text(encoding="utf-8"))
        said = text[text.index(opening) :][:400]
        assert RANGE.findall(said) and set(RANGE.findall(said)) <= named, path
        assert all(float(bound) > max(times) for bound in UNDER.findall(said)), path
    assert UNDER.findall("the job's own time is under 10 (ci.yml)") == ["10"]
    assert not UNDER.findall("11 under 90% and never under 0. None")


def test_the_most_mutants_run_again_fit_the_job_at_every_time_ci_names() -> None:
    """`MOST_RUN_AGAIN` mutants that mutmut stopped, each holding one of its workers before the
    check and run again in it for the minutes `scripts/check_mutants.py` gives each, end before
    the minute the check's budget ends at, from the longest time `ci.yml` names for the job when
    none stopped, and within mutmut's step, from the longest time it names for mutmut. The
    fifth re-check's finding 5: the reason given for 15 rested on a job "under 10" minutes, where
    `ci.yml` named one of 10.4, and 15 then end at 28.4, past the 28 the check is given. The
    sixth re-check's finding 8 and the seventh's finding 7: every number the comment gives, in
    figures or in words, and every unit of time, is read (`the_job_s_times`, `the_job_s_seconds`),
    or this fails; and the limits it gives are the workflow's."""
    comment = the_job_s_comment()
    seconds = the_job_s_seconds(comment)["mutmut"]
    job = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"][
        "mutation"
    ]
    mutmut = "uv run python scripts/run_mutmut.py"
    (mutating,) = [step for step in job["steps"] if step.get("run") == mutmut]
    (checking,) = [s for s in job["steps"] if "scripts/check_mutants.py" in s.get("run", "")]
    budget = re.search(r"STARTED \+ (\d+) \* 60", checking["run"])
    record = prose((ROOT / "scripts" / "check_mutants.py").read_text(encoding="utf-8"))
    each = re.search(
        r"about (\d+(?:\.\d+)?) N minutes longer before the check, and about (\d+(?:\.\d+)?) N "
        r"more in it",
        record,
    )
    assert seconds and budget and each
    before, within = float(each[1]), float(each[2])
    most = check.MOST_RUN_AGAIN
    assert max(the_job_s_times(comment)) + most * (before + within) <= int(budget[1])
    assert max(seconds) / 60 + most * before <= mutating["timeout-minutes"]
    # The limits the comment gives are the workflow's: the job's, mutmut's step's, the budget's.
    assert re.findall(r"The job's (\d+) minutes", comment) == [str(job["timeout-minutes"])]
    assert STOPPED_AT.findall(comment) == [str(mutating["timeout-minutes"])]
    assert BUDGET_UNTIL.findall(comment) == [budget[1]]
    # The records that give the figure give this one.
    readme = prose((ROOT / "tests" / "baselines" / "README.md").read_text(encoding="utf-8"))
    for text in (comment, readme):
        assert MOST_STOPPED.findall(text) == [str(most)]


def test_every_time_the_job_s_comment_gives_is_read() -> None:
    """The readers of the job's times read every number and every unit of time, where each
    stands, in the forms the comment names, or fail (the sixth re-check's finding 8, and the
    seventh's finding 7: a slower run written in any other way passed unread). Each shape the
    seventh re-check wrote a slower run in fails, and so does a whole minute, a time with no
    run, a figure given again unread, and a unit of time after a number, abbreviated too, that no
    form of time reads with it (the ninth re-check's finding 3: "mutmut's step took 1,640 s" was
    read as a count, so a slower run passed): a count is a number with no unit after it."""
    run = "10.4 in 47236574004 (572 s for mutmut, 36 s for the check)"
    assert the_job_s_seconds(run) == {"mutmut": [572], "the check": [36]}
    assert the_job_s_seconds("415 s and 509 s for mutmut") == {
        "mutmut": [415, 509],
        "the check": [],
    }
    assert the_job_s_times(run + "; and 11.0 in 47300000000") == {10.4, 11.0}
    assert the_job_s_times("4.2 to 7.4 minutes; its limit 2 minutes; The job's 30 minutes") == {
        4.2,
        7.4,
    }
    named = "`M.M in RUN` or `A.A to B.B minutes in` the runs named; (8391c07f, 2026-12-04, #397)"
    assert the_job_s_times(named + "; 1,080 mutants; more than 14 stopped") == set()
    another = "`test (3.12)` took 14.7, 11.4 and 11.1 in those runs"
    assert the_job_s_times(f"{run}; {another}") == {10.4}  # another job's minutes, read, not its
    # A number two forms read, or one a form reads in part, is read as no figure (the eighth
    # re-check's finding 3): another job's minutes in runs named as the job's are; and a slower run
    # whose thousands are grouped as the comment groups its counts, which no form reads (a step's
    # seconds are read ungrouped). And a unit of time after a number that no form of time reads
    # with it (the ninth re-check's finding 3: grouped as a count is, and written in another form,
    # "mutmut's step took 1,640 s" was read as a count): a count is a number with no unit after it.
    for twice in (
        "`test (3.12)` took 14.7, 11.4 and 11.1 in 47231266226, 47234614378 and 47236574004",
        "Once, 1,200 s for mutmut.",
        "Once, 1,020 s for mutmut and 36 s for the check.",
        "it took 10.45 in 47300000000",
        "stopped at 20,5",
        "Once, mutmut's step took 1,640 s.",
        "Once, mutmut took 1,640 s in 47300000000.",
        "Once, the check took 1,640 s.",
        "Once, mutmut's step took 1,640 ms.",
        "Once, mutmut's step took 1,640 S.",
        "Once, the job took 1,200 m in all.",
        "Once, mutmut took 1,200-s.",
        "Once, mutmut's step took 47300000000 s.",
        "Once, 572 s for mutmut and 1,640 h in all.",
    ):
        for read in (the_job_s_times, the_job_s_seconds):
            with pytest.raises(AssertionError, match="that is not read"):
                read(f"{run}; {twice}")
    assert the_job_s_seconds(f"{run}; Once, 1200 s for mutmut.")["mutmut"] == [572, 1200]
    assert the_job_s_times(f"{run}; 1,080 mutants, 2,134 in all") == {10.4}  # counts, no unit
    for slower in (
        "it took 12 min once",
        "and 12 min in 47300000000",
        "it took 12m once",
        "it took 12 mins once",
        "it took 12:05 once",
        "it took twelve minutes once",
        "it was a 12-minute run once",
        "a 640-second run of mutmut",
        "mutmut: 10m40s",
        "mutmut's step: 0:10:40",
        "mutmut's step took 11 min",
        "mutmut's step took 11 minutes",
        "mutmut's step took 640 s",
        "640s for mutmut",
        "it took 640 seconds",
        "it took 11.6 minutes once",
        "it took 12 minutes once",
        "11 in 47300000000",
        "10.4 again",
        "it took half an hour",
    ):
        for read in (the_job_s_times, the_job_s_seconds):
            with pytest.raises(AssertionError, match="that is not read"):
                read(f"{run}; {slower}")


def test_a_session_stopped_before_its_end_leaves_no_folder_once_another_starts(
    tmp_path: Path,
) -> None:
    """A mutant's session stopped before its end (mutmut's limits, SIGXCPU; a run again past its
    own, SIGKILL) never reaches `pytest_unconfigure`, so its folder stayed: 14, 48 MB, after the
    re-check's runs. Each folder is named with its session's process, and a session under
    mutation testing removes, as it starts, every one whose process is gone; a live session's is
    never touched (`tests/conftest.py`, `_sweep_mutant_folders`)."""
    (tmp_path / "test_wait.py").write_text(
        "import time\n"
        "def test_wait(tmp_path):\n"
        "    print('AT', tmp_path, flush=True)\n"
        "    time.sleep(120)\n"
    )
    (tmp_path / "test_quick.py").write_text(
        "def test_quick(tmp_path):\n    print('AT', tmp_path)\n"
    )
    environment = {
        k: v
        for k, v in os.environ.items()
        if k != "MUTANT_UNDER_TEST"
        and not k.startswith(("MENDARI_TEST_", "MENDARI_LOCK_", "PYTEST_"))
    }
    environment["MUTANT_UNDER_TEST"] = "stats"
    command = [sys.executable, "-m", "pytest", "-q", "-s", "-n", "0", "-p", "no:cacheprovider"]

    def started(test: str) -> tuple[subprocess.Popen[str], Path]:
        process = subprocess.Popen(
            [*command, "-p", "tests.conftest", str(tmp_path / test)],
            cwd=ROOT,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        assert process.stdout is not None
        for line in process.stdout:
            if line.startswith("AT "):
                return process, Path(line[3:].strip()).parent
        process.wait()
        pytest.fail(f"the session ended before its test ran (exit {process.returncode})")

    sessions: list[subprocess.Popen[str]] = []
    live, live_folder = started("test_wait.py")
    sessions.append(live)
    try:
        killed, killed_folder = started("test_wait.py")
        sessions.append(killed)
        killed.kill()  # as a limit stops it: no `pytest_unconfigure`
        killed.communicate()
        assert killed_folder.exists() and killed_folder.name.startswith(
            f"mendari-mutant-{killed.pid}-"
        )
        quick, quick_folder = started("test_quick.py")
        sessions.append(quick)
        quick.communicate()
        assert quick.returncode == 0
        assert not killed_folder.exists()  # gone: its process is
        assert live_folder.exists()  # kept: its session runs on
        assert not quick_folder.exists()  # its own, removed at its end
    finally:
        for process in sessions:
            if process.poll() is None:
                process.kill()
            if process.stdout is not None and not process.stdout.closed:
                process.communicate()
        shutil.rmtree(live_folder, ignore_errors=True)


def test_no_folder_a_session_meets_can_stop_it(tmp_path: Path) -> None:
    """The sweep runs inside every mutant's session, where any error would end its tests as
    pytest's internal error, which mutmut counts as a kill. A folder whose process is gone is
    removed; one of this process, of a process alive, or named with a number no process can
    have, is kept, and none of them raises."""
    from tests.conftest import _sweep_mutant_folders

    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    folders = {
        "gone": tmp_path / f"mendari-mutant-{gone.pid}-abc",
        "own": tmp_path / f"mendari-mutant-{os.getpid()}-abc",
        "alive": tmp_path / f"mendari-mutant-{os.getppid()}-abc",
        "absurd": tmp_path / f"mendari-mutant-{10**30}-abc",
        "other": tmp_path / "mendari-mutant-not-a-number",
    }
    for folder in folders.values():
        folder.mkdir()
    _sweep_mutant_folders(tmp_path)
    assert {name for name, folder in folders.items() if folder.exists()} == {
        "own",
        "alive",
        "absurd",
        "other",
    }
