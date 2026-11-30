# SPDX-License-Identifier: Apache-2.0
"""The gate code's mutation score (`scripts/check_mutants.py`, `tests/baselines/mutation.json`):
how a mutant is named so that an edit elsewhere renames nothing, how mutmut's verdicts are held to
the file, the file the repository keeps, and that its floor is not lower than the merge base
with main held. mutmut itself runs in CI's job `mutation`."""

from __future__ import annotations

import ast
import importlib.util
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

from tests.support.merge_base import text_at_merge_base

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
    return check.Mutant(name, check.function_of(name), before, after, code)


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


def test_identical_mutations_of_one_function_are_told_apart_by_their_order() -> None:
    """The same mutation of the same text, at two places of one function (an `outcome = ...`
    written twice): each is named by which it is, in the function's order, which mutmut's
    numbers follow (compared as numbers: 2 before 10)."""
    found = check.counted(
        [
            check.Mutant("m.x_f__mutmut_10", "m.f", "x = 1", "x = None", 0),
            check.Mutant("m.x_f__mutmut_2", "m.f", "x = 1", "x = None", 1),
            check.Mutant("m.x_g__mutmut_1", "m.g", "x = 1", "x = None", 1),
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
        mutant("m.x_g__mutmut_2", "y", "z", 34),  # skipped
    ]
    held = check.Baseline(
        floor=100.0,
        equivalent=[
            equivalent("m.f", "x = 1", "x = 2"),
            equivalent("m.g", "return 1", "return 2"),
        ],
    )
    verdict = check.judge(mutants, held)
    assert (verdict.mutants, verdict.killed, verdict.equivalent, verdict.skipped) == (5, 2, 2, 1)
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


def test_a_mutant_that_hangs_the_tests_is_detected_and_named() -> None:
    """mutmut stops a run that takes 15 times its tests' own time and 15 seconds more: the
    mutant made them hang (a loop that never ends), so it is detected, and the summary names
    it."""
    held = check.Baseline(floor=100.0, equivalent=[])
    for code in (36, 24, -24, 152, 255):
        hung = [mutant("m.x_f__mutmut_1", "position += 2", "position -= 2", code)]
        verdict = check.judge(hung, held)
        assert (verdict.killed, verdict.score, verdict.failures(held.floor)) == (1, 100.0, [])
        assert verdict.hung == ["m.f: position += 2 -> position -= 2"]
    text = check.summary(verdict, held, [])
    assert "1 of the killed made the tests hang, and were stopped:" in text
    assert "- m.f: position += 2 -> position -= 2" in text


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


# -- the file the repository keeps -----------------------------------------------------------------


def defined(path: str) -> set[str]:
    """Every function and method a gate module defines, as a mutant's function names it."""
    module = ".".join(Path(path).with_suffix("").parts[1:])
    found = set()
    for node in ast.parse((ROOT / path).read_text(encoding="utf-8")).body:
        if isinstance(node, ast.FunctionDef):
            found.add(f"{module}.{node.name}")
        elif isinstance(node, ast.ClassDef):
            found |= {
                f"{module}.{node.name}.{item.name}"
                for item in node.body
                if isinstance(item, ast.FunctionDef)
            }
    return found


def test_mutmut_mutates_the_gate_code_and_nothing_else() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mutmut"]
    assert tuple(config["only_mutate"]) == GATE
    assert check.mutated_files() == list(GATE)


def test_no_mutant_of_the_gate_code_is_hidden_from_the_check() -> None:
    """mutmut leaves out what a `# pragma: no mutate` marks (a line or a block), and what
    `do_not_mutate` or `do_not_mutate_patterns` names: a survivor hidden that way would need no
    reason. The gate code has no such pragma and [tool.mutmut] sets neither: a mutant no caller
    can tell apart is recorded as equivalent instead, with why (tests/baselines/mutation.json)."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mutmut"]
    assert not {"do_not_mutate", "do_not_mutate_patterns"} & set(config)
    for path in GATE:
        assert "no mutate" not in (ROOT / path).read_text(encoding="utf-8"), path


def test_every_equivalent_mutant_names_a_function_of_the_gate_code_and_why() -> None:
    held = check.Baseline.read(BASELINE)
    functions = set().union(*(defined(path) for path in GATE))
    for entry in held.equivalent:
        assert entry.function in functions, entry
        assert entry.before != entry.after, entry
        assert len(entry.reason.strip()) >= 20 and "\n" not in entry.reason, entry
    keys = [entry.key for entry in held.equivalent]
    assert len(keys) == len(set(keys)), "a mutant is recorded twice"
    assert 0 < held.floor <= 100


def test_the_floor_is_not_lower_than_the_merge_base_with_main_held() -> None:
    text = text_at_merge_base(BASELINE)
    if text is None:
        pytest.skip("the merge base with main has no mutation floor, or cannot be read here")
    assert check.Baseline.read(BASELINE).floor >= check.Baseline.parse(text).floor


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
