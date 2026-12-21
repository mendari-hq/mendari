# SPDX-License-Identifier: Apache-2.0
"""Branch coverage's floors (`scripts/check_coverage.py`, `tests/baselines/coverage.json`): how a
report is held to them, how the lines a change touched are found and judged, coverage.py's own
settings, the file the repository keeps, and that no floor it keeps is lower than the merge base
held. The measuring itself is CI's: the job `coverage-run` runs the suite under coverage.py on
Python 3.12, in parts, and the job `coverage` puts each process's data together and runs the
check."""

from __future__ import annotations

import ast
import difflib
import importlib.util
import itertools
import json
import os
import re
import subprocess
import sys
import tomllib
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import example, given, settings
from hypothesis import strategies as st

from tests.support import merge_base
from tests.support.git_repo import git_in

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests" / "baselines" / "coverage.json"


def _script() -> Any:
    spec = importlib.util.spec_from_file_location(
        "check_coverage", ROOT / "scripts" / "check_coverage.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look their own module up by name
    spec.loader.exec_module(module)
    return module


check = _script()


def file(
    executed: list[int],
    missing: list[int],
    taken: list[list[int]] | None = None,
    not_taken: list[list[int]] | None = None,
) -> dict[str, Any]:
    """A file as coverage.py's JSON report holds it."""
    taken, not_taken = taken or [], not_taken or []
    return {
        "executed_lines": executed,
        "missing_lines": missing,
        "executed_branches": taken,
        "missing_branches": not_taken,
        "summary": {
            "covered_lines": len(executed),
            "num_statements": len(executed) + len(missing),
            "num_branches": len(taken) + len(not_taken),
            "covered_branches": len(taken),
        },
    }


def report(files: dict[str, dict[str, Any]], branches: bool = True) -> dict[str, Any]:
    return {"meta": {"format": 3, "branch_coverage": branches}, "files": files}


def baseline(floors: dict[str, dict[str, float]], **changed: Any) -> Any:
    return check.Baseline(
        floors=floors,
        margin=changed.get("margin", check.Margin(points=0.1, count=0)),
        slack=1.0,
        threshold=changed.get("threshold", 90.0),
        complete=changed.get("complete", ["src/mendari/core/policy.py"]),
    )


POLICY = "src/mendari/core/policy.py"
DB = "src/mendari/core/db.py"
CLI = "src/mendari/cli.py"
NO_SOURCE: dict[str, str] = {}  # read with `.get`: no file, so each line is its statement's
FILES = {
    POLICY: file([1, 2, 3, 4], [], [[2, 3], [2, 4]]),
    DB: file([1, 2], [3, 4], [[1, 2]], [[1, 3]]),
    CLI: file([1, 2, 3], [4], [], []),
}


def test_a_file_belongs_to_its_subpackage_or_to_the_package_s_own_modules() -> None:
    assert check.part_of("src/mendari/core/audit/_chain.py") == "core"
    assert check.part_of("src/mendari/server/app.py") == "server"
    assert check.part_of("src/mendari/cli.py") == "mendari"
    assert check.part_of("src/mendari/__init__.py") == "mendari"
    assert check.part_of("tests/test_policy.py") is None
    assert check.part_of("src/other/x.py") is None


def test_the_parts_add_up_to_the_whole() -> None:
    figures = check.parts(check.files_of(report(FILES)))
    assert set(figures) == {"total", "core", "mendari"}
    core, total = figures["core"], figures["total"]
    assert (core.statements, core.run, core.branches, core.taken) == (8, 6, 4, 3)
    assert (total.statements, total.run, total.branches, total.taken) == (12, 9, 4, 3)
    assert core.percent("lines") == 75.0 and core.percent("branches") == 75.0
    assert figures["mendari"].percent("branches") is None  # no branch to take
    assert total.combined == 100.0 * (9 + 3) / (12 + 4)


def test_a_file_is_read_by_its_path_in_the_checkout_and_one_elsewhere_left_out() -> None:
    files = {
        str(ROOT / POLICY): FILES[POLICY],  # as coverage.py writes a file it measured elsewhere
        "/opt/other/src/mendari/core/db.py": FILES[DB],  # another checkout's
        CLI: FILES[CLI],
    }
    assert sorted(check.files_of(report(files))) == [CLI, POLICY]


def test_a_report_measured_without_branches_is_refused() -> None:
    with pytest.raises(ValueError, match="branch"):
        check.files_of(report(FILES, branches=False))


def test_a_figure_under_its_floor_fails_and_one_far_over_it_fails_too() -> None:
    figures = check.parts(check.files_of(report(FILES)))
    held = {
        "total": {"lines": 75.0, "branches": 75.0},
        "core": {"lines": 75.0, "branches": 75.0},
        "mendari": {"lines": 75.0},
    }
    assert not check.judge(figures, baseline(held)).failed()
    under = check.judge(figures, baseline({**held, "core": {"lines": 75.01, "branches": 75.0}}))
    assert under.below == ["core lines: 75.00% under its floor 75.01%"]
    over = check.judge(figures, baseline({**held, "core": {"lines": 73.8, "branches": 75.0}}))
    assert over.failed()
    assert over.above == [
        "core lines: 75.00%, and its floor 73.80% could rise to 74.90, more than 1 points: raise "
        "it (`--update --report` on this job's coverage.json)"
    ]
    assert not over.failed(pull_request=True)  # a notice there: see the next test
    near = check.judge(figures, baseline({**held, "core": {"lines": 73.9, "branches": 75.0}}))
    assert not near.failed()
    assert near.raisable == ["core lines: 75.00%, its floor 73.90% could be 74.90"]


def test_a_part_with_no_floor_fails_and_so_does_a_floor_with_no_part() -> None:
    figures = check.parts(check.files_of(report(FILES)))
    held = {
        "total": {"lines": 75.0, "branches": 75.0},
        "core": {"lines": 75.0, "branches": 75.0},
        "evals": {"lines": 50.0, "branches": 50.0},
    }
    verdict = check.judge(figures, baseline(held))
    assert verdict.new == ["mendari: no floor (`--update` writes one)"]
    assert verdict.gone == ["evals: a floor, and no such part"]
    assert verdict.failed() and verdict.failed(pull_request=True)


def test_an_update_raises_floors_and_never_lowers_one() -> None:
    figures = check.parts(check.files_of(report(FILES)))
    held = {"total": {"lines": 99.0, "branches": 10.0}, "evals": {"lines": 50.0}}
    floors = check.updated(figures, baseline(held)).floors
    assert floors["total"] == {"lines": 99.0, "branches": 74.9}  # lines kept, branches raised
    assert floors["core"] == {"lines": 74.9, "branches": 74.9}
    assert floors["mendari"] == {"lines": 74.9}  # a part with no branch has no branch floor
    assert "evals" not in floors  # gone
    lowered = baseline(held)
    lowered.lowered = {"total lines": "a well-tested feature was removed, on purpose"}
    assert check.updated(figures, lowered).lowered == {}  # its work is done


def test_a_floor_leaves_a_tenth_of_a_point_or_two_statements_whichever_is_more_room() -> None:
    """`margin`: under what was measured, a floor leaves `points`, or `count` statements (or
    branches) more unrun, whichever is more, so that a change that rightly lowers a figure a
    little (a well-tested statement removed) passes in a small part as in a large one."""
    margin = check.Margin(points=0.1, count=2)
    lines = check.Figure(statements=100_000, run=90_000)
    assert check.floor_of(lines, "lines", margin) == 89.9  # 2 statements: 0.002 points
    assert check.floor_of(check.Figure(1000, 900), "lines", margin) == 89.8  # 0.2 points
    assert check.floor_of(check.Figure(0, 0, 200, 150), "branches", margin) == 74.0  # 1 point
    assert check.floor_of(check.Figure(10, 9), "lines", margin) == 70.0
    assert check.floor_of(check.Figure(10, 0), "lines", margin) == 0.0  # never under 0
    assert check.floor_of(check.Figure(10, 9), "branches", margin) is None  # none to take
    # Two statements of room: a part of 900 at 810 run loses two run ones and still holds.
    floor = check.floor_of(check.Figure(900, 810), "lines", margin)
    assert check.Figure(898, 808).percent("lines") >= floor


def test_the_baseline_file_reads_back_as_it_was_written(tmp_path: Path) -> None:
    held = baseline(
        {"total": {"lines": 90.0, "branches": 85.5}, "core": {"lines": 95.25, "branches": 91.0}},
        threshold=85.0,
        complete=["src/mendari/core/policy.py", "src/mendari/core/spec.py"],
    )
    held.lowered = {"core lines": "the old importer went, and its tests with it"}
    path = tmp_path / "coverage.json"
    held.write(path)
    assert check.Baseline.read(path) == held
    lines = path.read_text().splitlines()
    assert '    "total": {"lines": 90.0, "branches": 85.5},' in lines  # one part a line
    with pytest.raises(ValueError, match="mendari-coverage/1"):
        path.write_text(json.dumps({"format": "other"}))
        check.Baseline.read(path)


def test_the_lines_a_change_touched_are_read_from_its_diff() -> None:
    diff = "\n".join(
        [
            "diff --git a/src/mendari/core/policy.py b/src/mendari/core/policy.py",
            "--- a/src/mendari/core/policy.py",
            "+++ b/src/mendari/core/policy.py",
            "@@ -10 +10 @@ def apply_policy(",
            "-    if a:",
            "+    if b:",
            "@@ -20,0 +21,3 @@",
            "+    one",
            "+    two",
            "+    three",
            "@@ -40,2 +44,0 @@",
            "-    gone",
            "-    gone",
            "diff --git a/src/mendari/old.py b/src/mendari/old.py",
            "--- a/src/mendari/old.py",
            "+++ /dev/null",
            "@@ -1,2 +0,0 @@",
            "-x = 1",
            "-y = 2",
            "diff --git a/src/mendari/new.py b/src/mendari/new.py",
            "--- /dev/null",
            "+++ b/src/mendari/new.py",
            "@@ -0,0 +1,2 @@",
            "+x = 1",
            "+y = 2",
        ]
    )
    assert check.changed_lines(diff, NO_SOURCE.get, NO_SOURCE.get) == {
        "src/mendari/core/policy.py": {10, 21, 22, 23},
        "src/mendari/new.py": {1, 2},
    }


def test_the_lines_a_change_touched_are_judged_and_each_one_left_out_is_named() -> None:
    files = check.files_of(report(FILES))
    changed = {DB: {1, 3, 9}, POLICY: {2}, "tests/test_x.py": {1}}
    found = check.touched(files, changed, read=NO_SOURCE.get)
    assert [item.path for item in found] == [DB, POLICY]  # a file outside the package: none
    db, policy = found
    assert (db.figure.statements, db.figure.run, db.figure.branches, db.figure.taken) == (
        2,
        1,
        2,
        1,
    )
    assert (db.missing, db.partial) == ([3], [(1, 3)])
    assert check.describe(db) == "lines 3 and branches 1->3"
    assert (policy.figure.statements, policy.figure.branches, policy.figure.taken) == (1, 2, 2)
    # 1 of 2 statements and 1 of 2 branches in db.py; all of policy.py's: 5 of 7.
    assert check.judge_touched(found, baseline({}, threshold=70.0)) == []
    assert check.judge_touched(found, baseline({}, threshold=72.0)) == [
        "the lines this change touched: 71.43% run, under 72%"
    ]
    complete = baseline({}, threshold=0.0, complete=[DB])
    assert check.judge_touched(found, complete) == [
        f"{DB}: every line a change touches in the gate code runs, and lines 3 and branches "
        "1->3 did not"
    ]


def test_a_branch_out_of_a_function_is_named_as_its_exit() -> None:
    item = check.Touched(POLICY, check.Figure(1, 1, 1, 0), [], [(7, -5)])
    assert check.describe(item) == "branches 7->exit"


# A module as a change leaves it: a call written on four lines (2-5) whose statement did not run,
# a condition on two (6-7) whose branch into its body (8) was not taken, and an excluded block.
SOURCE = (
    "def f(x):\n"  # 1
    "    y = g(\n"  # 2
    "        x,\n"  # 3
    "        1,\n"  # 4
    "    )\n"  # 5
    "    if (x and\n"  # 6
    "            y):\n"  # 7
    "        return y\n"  # 8
    "    if TYPE_CHECKING:  # pragma: no cover\n"  # 9
    "        import os\n"  # 10
    "    return x\n"  # 11
)
MODULE = file([1, 6, 11], [2, 8], [[6, 11]], [[6, 8]]) | {"excluded_lines": [9, 10]}


def test_a_change_to_any_line_of_a_statement_is_a_change_to_the_statement() -> None:
    """coverage.py counts a statement, and the branches out of it, by its first line: a change
    to the third line of a call, or the second of a condition, changes that statement and its
    branches (the review: an edit to one of 382 such lines passed as "nothing changed")."""
    read = {DB: SOURCE}.get
    (item,) = check.touched({DB: MODULE}, {DB: {4}}, read=read)
    assert (item.figure.statements, item.figure.run, item.missing) == (1, 0, [2])
    (item,) = check.touched({DB: MODULE}, {DB: {7}}, read=read)
    assert (item.figure.statements, item.figure.branches, item.partial) == (1, 2, [(6, 8)])
    assert check.statements_of(SOURCE, [3, 7, 11]) == {2, 6, 11}
    # Read as before, line by line: the call's third line is no statement, and nothing changed.
    assert check.touched({DB: MODULE}, {DB: {3}}, read=NO_SOURCE.get) == []


def test_a_changed_line_coverage_excludes_is_named_and_not_counted() -> None:
    complete = baseline({}, threshold=0.0, complete=[DB])
    (item,) = check.touched({DB: MODULE}, {DB: {10}}, read={DB: SOURCE}.get)
    assert (item.figure.statements, item.excluded) == (0, [10])
    assert check.describe(item) == "lines coverage excludes 10"
    assert check.judge_touched([item], baseline({}, threshold=90.0, complete=[])) == []
    assert check.judge_touched([item], complete) == [
        f"{DB}: every line a change touches in the gate code runs, and lines coverage excludes "
        "10 did not"
    ]
    files = check.files_of(report({DB: MODULE}))
    text = check.summary(check.parts(files), {}, complete, check.Verdict(), [item], [])
    assert f"| `{DB}` | 0/0 | 0/0 | - | excluded 10 |" in text


# The re-check's probes: an excluded statement on four lines (6-9), of which coverage.py lists
# only the first, and a condition whose branches a `# pragma: no branch` hides.
PROBE = (
    "def f(flag):\n"  # 1
    "    if flag:  # pragma: no cover\n"  # 2
    "        x = 1\n"  # 3
    "        return x\n"  # 4
    "    total = 0\n"  # 5
    "    message = (  # pragma: no cover\n"  # 6
    '        "first part, "\n'  # 7
    '        "second part"\n'  # 8
    "    )\n"  # 9
    "    if total:  # pragma: no branch\n"  # 10
    "        total = 1\n"  # 11
    "    return total\n"  # 12
)
PROBED = file([1, 5, 10, 11, 12], [], [[10, 11]], []) | {"excluded_lines": [2, 3, 4, 6]}


@pytest.mark.parametrize("line", [6, 7, 8, 9])
def test_an_edit_to_any_line_of_an_excluded_statement_is_named(line: int) -> None:
    """coverage.py lists an excluded statement by its first line: an edit to its third line was
    neither counted nor named. It is named by that first line."""
    (item,) = check.touched({DB: PROBED}, {DB: {line}}, read={DB: PROBE}.get)
    assert (item.figure.statements, item.excluded) == (0, [6])
    assert check.unmeasured_of(item) == "excluded 6"


def test_a_changed_statement_marked_no_branch_is_named() -> None:
    """`# pragma: no branch` hides a branch never taken (here `if total:` is never false): the
    statement is counted, its hidden branch is not, and it is named, in any file; in the gate
    code, where no line may be marked, it fails."""
    (item,) = check.touched({DB: PROBED}, {DB: {10}}, read={DB: PROBE}.get)
    assert (item.figure.statements, item.figure.branches, item.unbranched) == (1, 1, [10])
    assert check.unmeasured_of(item) == "no branch 10"
    assert check.judge_touched([item], baseline({}, threshold=90.0, complete=[])) == []
    assert check.judge_touched([item], baseline({}, threshold=0.0, complete=[DB])) == [
        f"{DB}: every line a change touches in the gate code runs, and lines marked `no branch` "
        "10 did not"
    ]
    (plain,) = check.touched({DB: PROBED}, {DB: {11}}, read={DB: PROBE}.get)
    assert plain.unbranched == [] and check.unmeasured_of(plain) == "-"


def test_a_changed_file_the_report_does_not_hold_fails() -> None:
    """A module in a folder without `__init__.py` is not in the report (coverage does not walk
    a namespace package): a change to it is named, never passed as "nothing changed"."""
    found = check.touched({}, {"src/mendari/plugins/x.py": {1, 2}}, read=NO_SOURCE.get)
    assert [(item.path, item.measured) for item in found] == [("src/mendari/plugins/x.py", False)]
    assert check.judge_touched(found, baseline({})) == [
        "src/mendari/plugins/x.py: this change touched it, and coverage did not measure it (a "
        "folder without `__init__.py` is not walked)"
    ]
    files = check.files_of(report(FILES))
    text = check.summary(check.parts(files), {}, baseline({}), check.Verdict(), found, [])
    assert "| `src/mendari/plugins/x.py` | - | - | not measured | - |" in text


def test_every_file_of_the_package_is_measured(tmp_path: Path) -> None:
    """A file the report does not hold fails; so does each symlink in the package, whatever it
    links to (the seventh re-check's finding 3: a folder of the package that linked to one outside
    it was measured by nothing: `Path.rglob` does not follow a link to a folder, coverage.py names
    a file by where it really is, and git's diff writes the link, not the code)."""
    package = tmp_path / "src" / "mendari"
    for name in ("__init__.py", "core/__init__.py", "core/a.py", "plugins/b.py"):
        (package / name).parent.mkdir(parents=True, exist_ok=True)
        (package / name).write_text("")
    files = {path: file([], []) for path in ("src/mendari/__init__.py", "src/mendari/core/a.py")}
    files["src/mendari/core/__init__.py"] = file([], [])
    assert check.unmeasured(files, root=tmp_path) == [
        "src/mendari/plugins/b.py: a file of the package that coverage did not measure (a "
        "folder without `__init__.py` is not walked)"
    ]
    (tmp_path / "lib" / "units").mkdir(parents=True)
    (tmp_path / "lib" / "units" / "__init__.py").write_text("")
    (tmp_path / "lib" / "units" / "rates.py").write_text(UNRUN)
    (package / "units").symlink_to("../../lib/units")
    (package / "core" / "rates.py").symlink_to("../../../lib/units/rates.py")
    files["src/mendari/plugins/b.py"] = file([], [])
    files["src/mendari/core/rates.py"] = file([], [1, 2, 3, 4])  # as if measured by its link
    assert check.unmeasured(files, root=tmp_path) == [
        f"src/mendari/{name}: a symlink in the package, which nothing measures: git's diff writes "
        "the link, not the code, and coverage.py names the code by where it is"
        for name in ("core/rates.py", "units")
    ]


def test_the_gate_code_is_held_complete_over_each_whole_file() -> None:
    """Not only the lines a change touched: every statement and branch of the gate code runs,
    and coverage excludes none of its lines, so that an edit elsewhere that leaves a gate line
    unrun, or a `# pragma: no cover`, fails."""
    whole = {POLICY: file([1, 2], [], [[1, 2]], [])}
    assert check.incomplete(whole, [POLICY]) == []
    gaps = {POLICY: file([1], [2], [], [[1, 2]]) | {"excluded_lines": [7, 8]}}
    assert check.incomplete(gaps, [POLICY]) == [
        f"{POLICY}: every line and branch of the gate code runs, and lines 2 and branches 1->2 "
        "did not",
        f"{POLICY}: coverage excludes lines 7, 8 of the gate code, all of which is to be measured",
    ]
    assert check.incomplete({}, [POLICY]) == [
        f"{POLICY}: the gate code, and coverage did not measure it"
    ]


# -- code moved -----------------------------------------------------------------------------------

FUNCTION = [
    "def held_to_its_bound(value: int) -> bool:",
    '    """Whether a value is within the bound."""',
    "    return value <= LIMIT",
]
GATES = "src/mendari/core/gates.py"
# policy.py before the change: nine lines, then FUNCTION at lines 10 to 12.
POLICY_BEFORE = "\n".join([*(f"A{n} = {n}" for n in range(1, 10)), *FUNCTION]) + "\n"


def diff_of(*files: tuple[str, int, list[str], int, list[str]]) -> str:
    """A `git diff --unified=0` of hunks: each a file, where its lines are removed and which, and
    where its lines are added and which."""
    out = []
    for path, at_old, removed, at_new, added in files:
        out += [f"--- a/{path}", f"+++ b/{path}"]
        out.append(f"@@ -{at_old},{len(removed)} +{at_new},{len(added)} @@")
        out += [f"-{line}" for line in removed] + [f"+{line}" for line in added]
    return "\n".join(out)


def text(*lines: str) -> str:
    return "\n".join(lines) + "\n"


def test_a_definition_moved_unchanged_is_not_new_and_one_edited_is() -> None:
    """A whole definition removed in one place and added in another, the same but for its
    indentation, is a move (found by its code, `moves`): splitting a file adds no line to
    measure. A definition edited on the way is new where it lands; a line re-indented in place
    and a statement moved alone are not moves, and a definition added twice is new in both
    places: either could stand in the old one's place, and the one taken as moved could be the
    one nothing runs."""
    into_class = ["    " + line for line in FUNCTION]
    gates = text("import re", "", "", "class Gates:", *into_class)
    moved = diff_of(
        (POLICY, 10, FUNCTION, 9, []),  # out of policy.py
        (GATES, 0, [], 1, gates.splitlines()),  # into a class of a new module
    )
    after, before = {GATES: gates}.get, {POLICY: POLICY_BEFORE}.get
    assert check.changed_lines(moved, after, before) == {GATES: {1, 2, 3, 4}}  # all but the def
    (move,) = check.moves(check.hunks_of(moved), after, before)
    assert move.said() == f"`{GATES}` lines 5-7, from `{POLICY}` lines 10-12"
    edited = gates.replace("return value <= LIMIT", "return value < LIMIT")
    diff = moved.replace("+        return value <= LIMIT", "+        return value < LIMIT")
    assert check.changed_lines(diff, {GATES: edited}.get, before) == {GATES: set(range(1, 8))}
    in_place = diff_of((POLICY, 10, FUNCTION, 10, into_class))  # the same hunk: re-indented
    assert check.changed_lines(in_place, NO_SOURCE.get, NO_SOURCE.get) == {POLICY: {10, 11, 12}}
    short = diff_of((POLICY, 10, ["return None"], 9, []), (DB, 4, [], 4, ["return None"]))
    assert check.changed_lines(short, NO_SOURCE.get, NO_SOURCE.get) == {DB: {4}}
    twice = text(*FUNCTION, *FUNCTION)
    copied = diff_of((POLICY, 10, FUNCTION, 9, []), (DB, 0, [], 1, twice.splitlines()))
    assert check.changed_lines(copied, {DB: twice}.get, before) == {DB: {1, 2, 3, 4, 5, 6}}


def test_a_body_moved_under_a_header_that_changed_is_a_move_of_the_body() -> None:
    """A route moved out of the function that registered it into a module of its own, its
    decorator changed (`@app.get` to `@router.get`) and its body not: the body is a move, the
    header new where it lands (as `server/app.py`'s split into route modules did, #388)."""
    body = [
        "def health() -> dict[str, str]:",
        '    """Whether the service answers."""',
        '    return {"status": "ok", "service": "mendari"}',
    ]
    app = text("def create_app(app):", '    @app.get("/health")', *("    " + b for b in body))
    app += "    return app\n"
    routes = text("router = Router()", "", "", '@router.get("/health")', *body)
    diff = diff_of(
        ("src/mendari/server/app.py", 2, app.splitlines()[1:5], 1, []),
        ("src/mendari/server/routes.py", 0, [], 1, routes.splitlines()),
    )
    after = {"src/mendari/server/routes.py": routes}.get
    before = {"src/mendari/server/app.py": app}.get
    (move,) = check.moves(check.hunks_of(diff), after, before)
    assert (move.first, move.last, move.whole) == (6, 7, False)
    assert move.said() == (
        "`src/mendari/server/routes.py` lines 6-7, a body moved under a header that changed, "
        "from `src/mendari/server/app.py` lines 4-5"
    )
    assert check.changed_lines(diff, after, before) == {
        "src/mendari/server/routes.py": {1, 2, 3, 4, 5}
    }


def test_new_code_is_not_passed_as_moved_by_removing_its_twin(tmp_path: Path) -> None:
    """The re-check's reproduction: a change rewrites `parse_dose`, dropping its `except
    ValueError:` and `return None`, and adds `rates.py`, whose own `except ValueError:` and
    `return None` no test reaches. Matched by content alone, those two lines passed as moved and
    the change passed; they are a clause of a new function, no definition and no body moved, so
    they are new code, counted, and the change fails. So does a new function whose one statement
    equals one removed from a function that keeps others."""

    git = git_in(tmp_path)

    package = tmp_path / "src" / "mendari"
    package.mkdir(parents=True)
    doses = text(
        "def parse_dose(text: str) -> float | None:",
        '    """A dose as a number, or None."""',
        "    try:",
        "        return float(text)",
        "    except ValueError:",
        "        return None",
        "",
        "",
        "def check_bound(value: float) -> None:",
        "    if value < 0:",
        '        raise ValueError("the bound is not a number we can hold")',
        "    print(value)",
    )
    (package / "doses.py").write_text(doses)
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD").strip()
    (package / "doses.py").write_text(
        text(
            "import re",
            "",
            '_NUMBER = re.compile(r"^\\d+(?:\\.\\d+)?$")',
            "",
            "",
            "def parse_dose(text: str) -> float | None:",
            '    """A dose as a number, or None."""',
            "    return float(text) if _NUMBER.match(text) else None",
            "",
            "",
            "def check_bound(value: float) -> None:",
            "    print(value)",
        )
    )
    rates = text(
        "def parse_rate(text: str) -> float | None:",
        '    """A rate per hour as a number, or None: new code, its failure untested."""',
        "    try:",
        '        per_hour = float(text.removesuffix("/h"))',
        "    except ValueError:",
        "        return None",
        "    return per_hour",
        "",
        "",
        "def refuse_bound(value: float) -> None:",
        '    raise ValueError("the bound is not a number we can hold")',
    )
    (package / "rates.py").write_text(rates)
    git("add", ".")
    git("commit", "-q", "-m", "doses by pattern; rates, new")
    diff = git(*check.diff_arguments(base))  # as the script asks git for a change

    def after(path: str) -> str | None:
        file = tmp_path / path
        return file.read_text() if file.is_file() else None

    def before(path: str) -> str | None:
        shown = subprocess.run(
            ["git", "show", f"{base}:{path}"], cwd=tmp_path, capture_output=True, text=True
        )
        return shown.stdout if shown.returncode == 0 else None

    assert check.moves(check.hunks_of(diff), after, before) == []
    changed = check.changed_lines(diff, after, before)
    assert changed["src/mendari/rates.py"] == set(range(1, 12))  # every line of it is new
    # What the suite runs of rates.py when no test reaches its failure or `refuse_bound`.
    report = {
        "src/mendari/rates.py": file([1, 3, 4, 7, 10], [6, 11]),
        "src/mendari/doses.py": file([1, 3, 6, 8, 11, 12], []),
    }
    found = check.touched(report, changed, read=after)
    rates_item = next(item for item in found if item.path == "src/mendari/rates.py")
    assert (rates_item.figure.run, rates_item.figure.statements) == (5, 7)
    assert check.judge_touched(found, baseline({}, complete=[])) == [
        "the lines this change touched: 80.00% run, under 90%"
    ]


def committed(folder: Path, before: dict[str, str], after: dict[str, str]) -> Any:
    """A change made for real in a new repository at `folder`, from the package's files
    `before` to those `after` (a file left out of `after` is deleted): its hunks, as a pull
    request's are read (`git diff --unified=0 -M`), and readers of its files after and before."""

    git = git_in(folder)

    package = folder / "src" / "mendari"
    package.mkdir(parents=True)
    for name, source in before.items():
        (package / name).write_text(source)
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD").strip()
    for name in set(before) - set(after):
        (package / name).unlink()
    for name, source in after.items():
        (package / name).write_text(source)
    git("add", "-A", ".")
    git("commit", "-q", "-m", "the change")
    diff = git(*check.diff_arguments(base))  # as the script asks git for a change

    def read(path: str) -> str | None:
        file = folder / path
        return file.read_text() if file.is_file() else None

    def read_before(path: str) -> str | None:
        shown = subprocess.run(
            ["git", "show", f"{base}:{path}"], cwd=folder, capture_output=True, text=True
        )
        return shown.stdout if shown.returncode == 0 else None

    hunks = check.hunks_of(diff)
    read_in_every_order(hunks, read, read_before)  # each change these tests make, in any order
    return hunks, read, read_before


def read_in_every_order(hunks: list[Any], read: Any, read_before: Any) -> None:
    """The move rule's verdict on a change is the same whatever the order of the diff's files,
    which git gives by their names (the seventh re-check's finding 1: the first pair of identical
    code in that order was taken, so a copy nothing ran passed as moved where its file came first,
    and renaming a file changed the verdict): every order of up to four files, and of more, each
    rotation of git's order and of its reverse. The moves and the lines left are compared."""
    files = list(dict.fromkeys((hunk.old_path, hunk.path) for hunk in hunks))
    if len(files) <= 4:
        orders = [list(order) for order in itertools.permutations(files)]
    else:
        orders = [files[n:] + files[:n] for n in range(len(files))]
        orders += [order[::-1] for order in orders]
    verdicts = set()
    for order in orders:
        ordered = [hunk for key in order for hunk in hunks if (hunk.old_path, hunk.path) == key]
        found = check.moves(ordered, read, read_before)
        left = check.lines_left(ordered, found)
        verdicts.add((tuple(found), tuple(sorted((p, tuple(sorted(n))) for p, n in left.items()))))
    assert len(verdicts) == 1, f"the order of the diff's files changes the verdict: {verdicts}"


GATE = text(
    "def decide(message):",
    "    held = []",
    "    if message.urgent:",
    "        held.append('to a nurse')",
    "    message.release()",
    "    return held",
)
OUTCOME = text(
    "def outcome(confident, vouched):",
    "    if confident:",
    "        if vouched:",
    "            return 'AUTO'",
    "    else:",
    "        return 'HUMAN_REVIEW'",
    "    return 'HUMAN_REVIEW'",
)
DOSE = text(
    "def parse_dose(text):",
    "    try:",
    "        return float(text)",
    "    except ValueError:",
    "        return None",
)
LIMITS = "    low = 1\n    high = max(low * 16, 64)\n    names = ('low', 'high')\n"
NUMBER = 'import re\n\n_NUMBER = re.compile(r"^\\d+$")\n\n\n'
REWRITTEN = (
    "def parse_dose(text, strict=True):\n    return float(text) if _NUMBER.match(text) else None\n"
)
# Eight functions a change leaves as they are, so that git reads a file renamed with them as
# renamed (`-M`: at least half of it the same), as in the fourth re-check's `moves/repro_rename.py`.
UNITS = "".join(
    f"\n\ndef unit_{n}(value):\n    scaled = value * {n}\n    return scaled + {n}\n"
    for n in range(1, 9)
)
WRAPPER = '"""The gate."""\nfrom mendari.routing import decide as _moved\n\n\n'
WRAPPER += "def decide(*arguments):\n    return _moved(*arguments)\n"
# A function whose body the seventh re-check's finding 1 gives to others (its `moves/`).
RATE = (
    "def to_rate(dose, hours):\n    total = float(dose)\n    per_hour = total / max(hours, 1)\n"
    "    return round(per_hour, 3)\n"
)


# A module whose last definition a change deletes, as the ninth re-check's
# `moves/repro_small_body.py` writes it: what it keeps. And a function of 17 letters and digits of
# code, but for its docstring and its comment.
HOOKS = '"""Hooks."""\n\n\ndef on_stop(event):\n    print(event)\n'
CLOSE_STORE = (
    "def close(store):\n    '''Closes the store, and every connection it holds open.'''\n"
    "    pass  # the store holds none open in this build, so there is nothing to close\n"
)


def indented(source: str) -> str:
    """`source`, each line that holds code four spaces further in."""
    return "".join("    " + line if line.strip() else line for line in source.splitlines(True))


# A method, and a function to nest in another, as `DOSE` and `REWRITTEN` are: its old definition,
# and the one rewritten in its place (the fifth re-check's `moves/repro_enclosing_rename.py`).
METHOD = DOSE.replace("def parse_dose(text):", "def parse(self, text):")
METHOD_NEW = REWRITTEN.replace("def parse_dose(text,", "def parse(self, text,")
NESTED = DOSE.replace("def parse_dose(text):", "def parse(text):")
NESTED_NEW = REWRITTEN.replace("def parse_dose(text,", "def parse(text,")
# A class whose method `parse` has a twin of its name under the `else` of an `if` in its body; the
# `if`'s body is `{strict}`.
TWINS = (
    "class {owner}:\n    if STRICT:\n{strict}    else:\n"
    "        def parse(self, text):\n            return text.strip() or None\n"
)


def in_class(name: str, method: str) -> str:
    """`method` defined in a class of that name (`DoseParser(Base)`: with that base)."""
    return f"class {name}:\n" + indented(method)


def in_function(name: str, nested: str) -> str:
    """`nested` (a function named `parse`) defined in a function of that name, which returns
    it."""
    return f"def {name}:\n" + indented(nested) + "    return parse\n"


# The second re-check's five changes that passed as moves (its `moves/probe_moves.py`), each
# new code where it lands: the files before, the files after, and the file whose lines count.
NOT_MOVED = {
    "a line re-nested on the way": (
        {"gate.py": GATE},
        {
            "gate.py": '"""The gate."""\n',
            "routing.py": '"""Routing."""\n\n\n'
            + GATE.replace("    message.release()", "        message.release()"),
        },
        "routing.py",
    ),
    "an else now another if's": (
        {"policy_a.py": OUTCOME},
        {
            "policy_a.py": '"""Moved."""\n',
            "policy_b.py": '"""Outcomes."""\n\n\n'
            + OUTCOME.replace("    else:\n        return", "        else:\n            return"),
        },
        "policy_b.py",
    ),
    "a string's text re-indented": (
        {"a.py": 'def instructions():\n    return """Urgent when:\n    - chest pain\n    """\n'},
        {
            "a.py": '"""Moved."""\n',
            "b.py": '"""Texts."""\n\n\ndef instructions():\n    return """Urgent when:\n'
            '- chest pain\n    """\n',
        },
        "b.py",
    ),
    "a class's body under a function's header": (
        {"limits.py": "class Limits:\n" + LIMITS},
        {
            "limits.py": '"""Limits, moved."""\n',
            "bounds.py": '"""Bounds."""\n\n\ndef limits():\n' + LIMITS,
        },
        "bounds.py",
    ),
    "a body whose function stays, rewritten": (
        {"doses.py": DOSE},
        {
            "doses.py": 'import re\n\n_NUMBER = re.compile(r"^\\d+$")\n\n\n'
            "def parse_dose(text):\n    return float(text) if _NUMBER.match(text) else None\n",
            "rates.py": DOSE.replace("def parse_dose(text):", "def parse_rate(text):"),
        },
        "rates.py",
    ),
    # The third re-check's (its `moves/probe_moves3.py`, cases A, B, C and E): a whole definition
    # was held to less than a body (its old one could stay), and neither to where it now sits.
    "a whole class moved under a new def": (
        {"limits.py": "class Limits:\n" + LIMITS},
        {
            "limits.py": '"""Limits, moved."""\n',
            "bounds.py": '"""Bounds."""\n\n\ndef limits():\n'
            + indented("class Limits:\n" + LIMITS),
        },
        "bounds.py",
    ),
    "a whole function moved under an if": (
        {"gate.py": GATE},
        {
            "gate.py": '"""The gate, moved."""\n',
            "routing.py": '"""Routing."""\n\nLEGACY = False\n\nif LEGACY:\n' + indented(GATE),
        },
        "routing.py",
    ),
    "a rewritten function's old definition, whole, added elsewhere": (
        {"doses.py": DOSE},
        {
            "doses.py": 'import re\n\n_NUMBER = re.compile(r"^\\d+$")\n\n\n'
            "def parse_dose(text, strict=True):\n"
            "    return float(text) if _NUMBER.match(text) else None\n",
            "rates.py": DOSE,
        },
        "rates.py",
    ),
    "a body moved under a nested function's header": (
        {"gate.py": GATE},
        {
            "gate.py": '"""The gate, moved."""\n',
            "routing.py": '"""Routing."""\n\n\ndef make():\n    def inner(message):\n'
            + indented(GATE.split("\n", 1)[1])
            + "    return inner\n",
        },
        "routing.py",
    ),
    # More of the family: into each kind of block, a method into a function's body, an `if`'s
    # body into an `else`; and a whole definition left standing where it was, in its own file.
    "a whole function moved into a try": (
        {"gate.py": GATE},
        {
            "gate.py": '"""The gate, moved."""\n',
            "routing.py": '"""Routing."""\n\ntry:\n' + indented(GATE) + "except ImportError:\n"
            "    pass\n",
        },
        "routing.py",
    ),
    "a whole function moved into a handler": (
        {"gate.py": GATE},
        {
            "gate.py": '"""The gate, moved."""\n',
            "routing.py": '"""Routing."""\n\ntry:\n    import nothing\nexcept ImportError:\n'
            + indented(GATE),
        },
        "routing.py",
    ),
    "a whole function moved into a with": (
        {"gate.py": GATE},
        {
            "gate.py": '"""The gate, moved."""\n',
            "routing.py": '"""Routing."""\n\nwith open(__file__):\n' + indented(GATE),
        },
        "routing.py",
    ),
    "a whole function moved into a loop": (
        {"gate.py": GATE},
        {
            "gate.py": '"""The gate, moved."""\n',
            "routing.py": '"""Routing."""\n\nfor _ in ():\n' + indented(GATE),
        },
        "routing.py",
    ),
    "a method moved into a function's body": (
        {"gate.py": "class Gate:\n" + indented(GATE)},
        {
            "gate.py": '"""The gate, moved."""\n',
            "routing.py": '"""Routing."""\n\n\ndef make():\n'
            + indented(GATE)
            + "    return decide\n",
        },
        "routing.py",
    ),
    "an if's body moved into an else": (
        {"gate.py": "URGENT = True\nif URGENT:\n" + indented(GATE)},
        {
            "gate.py": "URGENT = True\n",
            "routing.py": '"""Routing."""\n\nURGENT = True\nif URGENT:\n    pass\nelse:\n'
            + indented(GATE),
        },
        "routing.py",
    ),
    "a whole function moved from under one condition to under another": (
        {"gate.py": "URGENT = True\nif URGENT:\n" + indented(GATE)},
        {
            "gate.py": "URGENT = True\n",
            "routing.py": '"""Routing."""\n\nLEGACY = False\nif LEGACY:\n' + indented(GATE),
        },
        "routing.py",
    ),
    "a whole function moved from one loop into a loop over something else": (
        {"gate.py": "for _ in range(1):\n" + indented(GATE)},
        {
            "gate.py": '"""The gate, moved."""\n',
            "routing.py": '"""Routing."""\n\nfor _ in ():\n' + indented(GATE),
        },
        "routing.py",
    ),
    "a whole function moved, another of its name left in its place": (
        {"gate.py": GATE},
        {
            "gate.py": WRAPPER,
            "routing.py": '"""Routing."""\n\n\n' + GATE,
        },
        "routing.py",
    ),
    # The fourth re-check's (its `moves/repro_rename.py`): what a move leaves behind was looked
    # for under its file's old name, which a file renamed in the same change no longer has. The
    # three, each in a file git reads as renamed (`RENAMED`).
    "a rewritten function's old definition added elsewhere, its file renamed": (
        {"doses.py": NUMBER + DOSE + UNITS},
        {"dosing.py": NUMBER + REWRITTEN + UNITS, "rates.py": DOSE},
        "rates.py",
    ),
    "a rewritten function's old body given to a new one, its file renamed": (
        {"doses.py": NUMBER + DOSE + UNITS},
        {
            "dosing.py": NUMBER + REWRITTEN.replace(", strict=True", "") + UNITS,
            "rates.py": DOSE.replace("def parse_dose(text):", "def parse_rate(text, unit='mg'):"),
        },
        "rates.py",
    ),
    "a whole function moved, another of its name left in its place, its file renamed": (
        {"gate.py": '"""The gate."""\n\n\n' + GATE + UNITS},
        {"gates.py": WRAPPER + UNITS, "routing.py": '"""Routing."""\n\n\n' + GATE},
        "routing.py",
    ),
    # More of the family: the definition that takes the old one's place is where no file's old
    # name finds it. In a file renamed past what git reads as a rename (to git, a file removed
    # and another added), and in another file the change writes it into.
    "a rewritten function's old definition added elsewhere, its file renamed past git's reading": (
        {"doses.py": NUMBER + DOSE + UNITS},
        {"dosing.py": NUMBER + REWRITTEN, "rates.py": DOSE},
        "rates.py",
    ),
    "a rewritten function's old definition added elsewhere, the rewritten one in another file": (
        {"doses.py": NUMBER + DOSE + UNITS, "dosing.py": '"""Doses."""\n'},
        {
            "doses.py": NUMBER + UNITS.lstrip("\n"),
            "dosing.py": '"""Doses."""\n' + NUMBER + REWRITTEN,
            "rates.py": DOSE,
        },
        "rates.py",
    ),
    # The fourth re-check's finding 4 (its `moves/repro_blocks.py`): a `try`'s parts had no
    # header, so one `try`'s `else` was another's, whatever its body did. Each part is held by what
    # decides whether it runs: a `try`'s handlers and `else` by its body, a loop's `else` by its
    # body too (a `break` skips it).
    "a whole function moved from one try's else into another's, whose body raises": (
        {"gate.py": "try:\n    X = 1\nexcept ImportError:\n    X = 0\nelse:\n" + indented(GATE)},
        {
            "gate.py": "X = 1\n",
            "routing.py": "try:\n    import nothing_of_that_name\nexcept ImportError:\n"
            "    X = 0\nelse:\n" + indented(GATE),
        },
        "routing.py",
    ),
    "a whole function moved from one try's handler into another's, whose body cannot raise": (
        {"gate.py": "try:\n    import nothing_of_it\nexcept ImportError:\n" + indented(GATE)},
        {
            "gate.py": "X = 1\n",
            "routing.py": "try:\n    X = 1\nexcept ImportError:\n" + indented(GATE),
        },
        "routing.py",
    ),
    "a whole function moved from one loop's else into another's, whose body breaks": (
        {"gate.py": "for _ in range(1):\n    pass\nelse:\n" + indented(GATE)},
        {
            "gate.py": "X = 1\n",
            "routing.py": "for _ in range(1):\n    break\nelse:\n" + indented(GATE),
        },
        "routing.py",
    ),
    # The fifth re-check's finding 2 (its `moves/repro_earlier_handler.py`): a handler was held by
    # its exception and its `try`'s body, a `case` by its pattern and guard, and neither by those
    # before it, which decide whether it runs too: a handler runs only for what the handlers
    # before it let through, a case only where the cases before it did not match.
    "a whole function moved into a handler behind a wider one": (
        {"gate.py": "try:\n    import nothing_of_it\nexcept ImportError:\n" + indented(GATE)},
        {
            "gate.py": "X = 1\n",
            "routing.py": "try:\n    import nothing_of_it\nexcept Exception:\n    X = 0\n"
            "except ImportError:\n" + indented(GATE),
        },
        "routing.py",
    ),
    "a whole function moved into a handler behind one of every exception": (
        {"gate.py": "try:\n    import nothing_of_it\nexcept ImportError:\n" + indented(GATE)},
        {
            "gate.py": "X = 1\n",
            "routing.py": "try:\n    import nothing_of_it\nexcept BaseException:\n    X = 0\n"
            "except ImportError:\n" + indented(GATE),
        },
        "routing.py",
    ),
    "a whole function moved into an except-star handler behind a wider one": (
        {"gate.py": "try:\n    import nothing_of_it\nexcept* ImportError:\n" + indented(GATE)},
        {
            "gate.py": "X = 1\n",
            "routing.py": "try:\n    import nothing_of_it\nexcept* Exception:\n    X = 0\n"
            "except* ImportError:\n" + indented(GATE),
        },
        "routing.py",
    ),
    "a whole function moved into a case behind one that takes it first": (
        {"gate.py": "MODE = 'on'\nmatch MODE:\n    case 'on':\n" + indented(indented(GATE))},
        {
            "gate.py": "MODE = 'on'\n",
            "routing.py": "MODE = 'on'\nmatch MODE:\n    case str():\n        X = 0\n"
            "    case 'on':\n" + indented(indented(GATE)),
        },
        "routing.py",
    ),
    "a whole function moved into a case behind one of its pattern and a guard": (
        {"gate.py": "MODE = 'on'\nmatch MODE:\n    case 'on':\n" + indented(indented(GATE))},
        {
            "gate.py": "MODE = 'on'\n",
            "routing.py": "MODE = 'on'\nmatch MODE:\n    case 'on' if MODE:\n        X = 0\n"
            "    case 'on':\n" + indented(indented(GATE)),
        },
        "routing.py",
    ),
    # The fifth re-check's finding 1 (its `moves/repro_enclosing_rename.py`): what took a moved
    # definition's place was looked for under its whole name in its file (`DoseParser.parse`),
    # which a class or a function around it renamed in the same change no longer has. The family:
    # whatever holds the moved definition (its file, above; the class or the function it is
    # defined in; a block around it) renamed, removed, added, rewritten or moved by the change,
    # while the definition rewritten in its place, or its twin, keeps its own name (`parse`). Each
    # is new code where it lands; the record says so of all of them. The reviewer's three first.
    "a method rewritten in place, its old definition added elsewhere, its class renamed": (
        {"doses.py": NUMBER + in_class("DoseParser", METHOD) + UNITS},
        {"doses.py": NUMBER + in_class("DoseReader", METHOD_NEW) + UNITS, "rates.py": METHOD},
        "rates.py",
    ),
    "a nested function rewritten in place, its old definition added elsewhere, the function "
    "around it renamed": (
        {"doses.py": NUMBER + in_function("make_parser()", NESTED) + UNITS},
        {
            "doses.py": NUMBER + in_function("build_parser()", NESTED_NEW) + UNITS,
            "rates.py": NESTED,
        },
        "rates.py",
    ),
    "a method rewritten in place, its old body given to a new function, its class renamed": (
        {"doses.py": NUMBER + in_class("DoseParser", METHOD) + UNITS},
        {
            "doses.py": NUMBER
            + in_class("DoseReader", METHOD_NEW.replace(", strict=True", ""))
            + UNITS,
            "rates.py": METHOD.replace("parse(self, text)", "parse_rate(self, text, unit='mg')"),
        },
        "rates.py",
    ),
    # The class around it: removed, added, made a function, given a base (its name kept), moved
    # to another file under a new name, renamed with its file (as git reads a rename, and past
    # it), and its twin left in it, its name kept or not.
    "a method rewritten in place, its old definition added elsewhere, its class removed": (
        {"doses.py": NUMBER + in_class("DoseParser", METHOD) + UNITS},
        {"doses.py": NUMBER + METHOD_NEW + UNITS, "rates.py": METHOD},
        "rates.py",
    ),
    "a function rewritten in place as a method of a new class, its old definition added "
    "elsewhere": (
        {"doses.py": NUMBER + NESTED + UNITS},
        {"doses.py": NUMBER + in_class("DoseReader", METHOD_NEW) + UNITS, "rates.py": NESTED},
        "rates.py",
    ),
    "a method rewritten in place, its old definition added elsewhere, its class made a function": (
        {"doses.py": NUMBER + in_class("DoseParser", METHOD) + UNITS},
        {"doses.py": NUMBER + in_function("make_parser()", NESTED_NEW) + UNITS, "rates.py": METHOD},
        "rates.py",
    ),
    "a method rewritten in place, its old definition added elsewhere, its class given a base": (
        {"doses.py": NUMBER + in_class("DoseParser", METHOD) + UNITS},
        {"doses.py": NUMBER + in_class("DoseParser(int)", METHOD_NEW) + UNITS, "rates.py": METHOD},
        "rates.py",
    ),
    "a method rewritten in place in another file, its class renamed there, its old definition "
    "added elsewhere": (
        {"doses.py": NUMBER + in_class("DoseParser", METHOD) + UNITS},
        {
            "doses.py": NUMBER + UNITS.lstrip("\n"),
            "reading.py": NUMBER + in_class("DoseReader", METHOD_NEW),
            "rates.py": METHOD,
        },
        "rates.py",
    ),
    "a method rewritten in place, its old definition added elsewhere, its class and its file "
    "renamed": (
        {"doses.py": NUMBER + in_class("DoseParser", METHOD) + UNITS},
        {"dosing.py": NUMBER + in_class("DoseReader", METHOD_NEW) + UNITS, "rates.py": METHOD},
        "rates.py",
    ),
    "a method rewritten in place, its old definition added elsewhere, its class renamed, its "
    "file renamed past git's reading": (
        {"doses.py": NUMBER + in_class("DoseParser", METHOD) + UNITS},
        {"dosing.py": NUMBER + in_class("DoseReader", METHOD_NEW), "rates.py": METHOD},
        "rates.py",
    ),
    "a method moved whole, its twin of its name left in its class": (
        {"doses.py": NUMBER + TWINS.format(owner="DoseParser", strict=indented(indented(METHOD)))},
        {
            "doses.py": NUMBER + TWINS.format(owner="DoseParser", strict="        pass\n"),
            "rates.py": METHOD,
        },
        "rates.py",
    ),
    "a method moved whole, its twin of its name left in its class, the class renamed": (
        {"doses.py": NUMBER + TWINS.format(owner="DoseParser", strict=indented(indented(METHOD)))},
        {
            "doses.py": NUMBER + TWINS.format(owner="DoseReader", strict="        pass\n"),
            "rates.py": METHOD,
        },
        "rates.py",
    ),
    # The function around it: removed, added, given a parameter (its name kept), moved to another
    # file under a new name, and renamed while the old body goes under another header.
    "a nested function rewritten in place, its old definition added elsewhere, the function "
    "around it removed": (
        {"doses.py": NUMBER + in_function("make_parser()", NESTED) + UNITS},
        {"doses.py": NUMBER + NESTED_NEW + UNITS, "rates.py": NESTED},
        "rates.py",
    ),
    "a function rewritten in place inside a new function, its old definition added elsewhere": (
        {"doses.py": NUMBER + NESTED + UNITS},
        {"doses.py": NUMBER + in_function("make_parser()", NESTED_NEW) + UNITS, "rates.py": NESTED},
        "rates.py",
    ),
    "a nested function rewritten in place as a method, its old definition added elsewhere, the "
    "function around it made a class": (
        {"doses.py": NUMBER + in_function("make_parser()", NESTED) + UNITS},
        {"doses.py": NUMBER + in_class("DoseParser", METHOD_NEW) + UNITS, "rates.py": NESTED},
        "rates.py",
    ),
    "a nested function rewritten in place, its old definition added elsewhere, the function "
    "around it given a parameter": (
        {"doses.py": NUMBER + in_function("make_parser()", NESTED) + UNITS},
        {
            "doses.py": NUMBER + in_function("make_parser(strict=True)", NESTED_NEW) + UNITS,
            "rates.py": NESTED,
        },
        "rates.py",
    ),
    "a nested function rewritten in place in another file, the function around it renamed "
    "there, its old definition added elsewhere": (
        {"doses.py": NUMBER + in_function("make_parser()", NESTED) + UNITS},
        {
            "doses.py": NUMBER + UNITS.lstrip("\n"),
            "reading.py": NUMBER + in_function("build_parser()", NESTED_NEW),
            "rates.py": NESTED,
        },
        "rates.py",
    ),
    "a nested function rewritten in place, its old body given to a new function, the function "
    "around it renamed": (
        {"doses.py": NUMBER + in_function("make_parser()", NESTED) + UNITS},
        {
            "doses.py": NUMBER
            + in_function("build_parser()", NESTED_NEW.replace(", strict=True", ""))
            + UNITS,
            "rates.py": NESTED.replace("parse(text)", "parse_rate(text, unit='mg')"),
        },
        "rates.py",
    ),
    # A block around it, which its name never held: its condition rewritten, the block taken
    # away, a new one put around it.
    "a function rewritten in place under an if whose condition was rewritten, its old "
    "definition added elsewhere": (
        {"doses.py": NUMBER + "if LEGACY:\n" + indented(NESTED) + UNITS},
        {"doses.py": NUMBER + "if MODERN:\n" + indented(NESTED_NEW) + UNITS, "rates.py": NESTED},
        "rates.py",
    ),
    "a function rewritten in place out of the try it was in, its old definition added elsewhere": (
        {
            "doses.py": NUMBER
            + "try:\n"
            + indented(NESTED)
            + "except ImportError:\n    pass\n"
            + UNITS
        },
        {"doses.py": NUMBER + NESTED_NEW + UNITS, "rates.py": NESTED},
        "rates.py",
    ),
    "a function rewritten in place under a new with, its old definition added elsewhere": (
        {"doses.py": NUMBER + NESTED + UNITS},
        {
            "doses.py": NUMBER + "with open(__file__):\n" + indented(NESTED_NEW) + UNITS,
            "rates.py": NESTED,
        },
        "rates.py",
    ),
    # Code taken out of as many definitions as the change writes it in, or not (the seventh
    # re-check's finding 1, its `moves/repro_copied_body.py` and `repro_order_of_files.py`): the
    # first pair in the order of the diff's files was taken, so the copy nothing ran passed as
    # moved where its file came first, and renaming a file changed the verdict.
    "a function's body given to two functions of other names, the function removed": (
        {"rates.py": "LIMIT = 3\n\n\n" + RATE},
        {
            "rates.py": "LIMIT = 3\n",
            "a_first.py": RATE.replace("to_rate", "hourly"),
            "z_last.py": RATE.replace("to_rate", "per_hour"),
        },
        "z_last.py",
    ),
    "the same, the copy that nothing runs in the file that comes last": (
        {"rates.py": "LIMIT = 3\n\n\n" + RATE},
        {
            "rates.py": "LIMIT = 3\n",
            "a_first.py": RATE.replace("to_rate", "per_hour"),
            "z_last.py": RATE.replace("to_rate", "hourly"),
        },
        "z_last.py",
    ),
    "a function moved whole, its body also given to a function of another name": (
        {"rates.py": "LIMIT = 3\n\n\n" + RATE},
        {
            "rates.py": "LIMIT = 3\n",
            "a_first.py": RATE,
            "z_last.py": RATE.replace("to_rate", "per_hour"),
        },
        "a_first.py",
    ),
    "a function rewritten in place, another of its body removed, their body under a new name": (
        {"a_doses.py": RATE.replace("to_rate", "f"), "b_rates.py": "LIMIT = 3\n\n\n" + RATE},
        {
            "a_doses.py": "def f(dose, hours):\n    return 0\n",
            "b_rates.py": "LIMIT = 3\n",
            "numbers.py": RATE.replace("to_rate", "h"),
        },
        "numbers.py",
    ),
    "the same, the rewritten one's file named to come after the other's": (
        {"c_doses.py": RATE.replace("to_rate", "f"), "b_rates.py": "LIMIT = 3\n\n\n" + RATE},
        {
            "c_doses.py": "def f(dose, hours):\n    return 0\n",
            "b_rates.py": "LIMIT = 3\n",
            "numbers.py": RATE.replace("to_rate", "h"),
        },
        "numbers.py",
    ),
    # The tenth fix round's: a definition re-indented where it stood, or whose header the change
    # rewrote there, one hunk writing a line of it and taking one of what it was out, is no move
    # (`_in_place`); found by the property test of the verdict, whose draws are a sample.
    "a function taken out of an if where it stood": (
        {"rates.py": '"""Rates."""\n\n\nif FLAG:\n\n' + indented(RATE)},
        {"rates.py": '"""Rates."""\n\n\n' + RATE},
        "rates.py",
    ),
    "a class given another base where it stood, its method put in a class of its own there": (
        {"handlers.py": '"""Handlers."""\n\n\nclass Handler(Base):\n' + indented(RATE)},
        {
            "handlers.py": '"""Handlers."""\n\n\nclass Handler(Other):\n    class Inner:\n'
            + indented(indented(RATE))
        },
        "handlers.py",
    ),
    # The ninth re-check's finding 1 (its `moves/repro_small_body.py`): a new definition whose code
    # shared with one the change deletes holds fewer than 20 letters and digits, the floor the
    # tenth fix round dropped without a word, passed as moved. Nothing ties each pair but that.
    **{
        f"a new {what}": (
            {"hooks.py": HOOKS + "\n\n" + deleted, "rates.py": '"""Rates."""\n'},
            {"hooks.py": HOOKS, "rates.py": '"""Rates."""\n\n\n' + written},
            "rates.py",
        )
        for what, (deleted, written) in {
            "function whose one statement, return None, is a deleted function's body": (
                "def on_start(event):\n    return None\n",
                "def parse_rate(text, strict=False):\n    return None\n",
            ),
            "class's property whose one statement equals a deleted class's method's": (
                "class Recorder:\n    def name(self):\n        return self._name\n",
                "class Rate:\n    def __init__(self, text):\n        self._name = text\n\n"
                "    @property\n    def label(self):\n        return self._name\n",
            ),
            "class's method that does nothing, named as a deleted class's was": (
                "class Recorder:\n    def close(self):\n        pass\n",
                "class Rate:\n    def __init__(self, text):\n        self.text = text\n\n"
                "    def close(self):\n        pass\n",
            ),
        }.items()
    },
}
# The cases above whose file git reads as renamed: from its old name to its new one.
RENAMED = {
    "a rewritten function's old definition added elsewhere, its file renamed": (
        "doses.py",
        "dosing.py",
    ),
    "a rewritten function's old body given to a new one, its file renamed": (
        "doses.py",
        "dosing.py",
    ),
    "a whole function moved, another of its name left in its place, its file renamed": (
        "gate.py",
        "gates.py",
    ),
    "a method rewritten in place, its old definition added elsewhere, its class and its file "
    "renamed": ("doses.py", "dosing.py"),
}


@pytest.mark.parametrize("case", list(NOT_MOVED))
def test_code_changed_on_the_way_or_under_another_header_is_not_moved(
    tmp_path: Path, case: str
) -> None:
    """A move was compared line by line, each line stripped, and a body could go under any
    header: a line re-indented into an `if` on the way, an `else` re-bound to another `if`, a
    multi-line string's text re-indented, a class's body made a function's, and a rewritten
    function's old body given to a new one all passed as moved, and their changes passed at
    0% run (the second re-check's finding 3). A move is now the same code on both sides as `ast`
    reads it, and a body one of the same kind of definition whose old one is gone: from the file
    the old one became, whatever its name now (the fourth re-check's finding 1), and from every
    file the change writes a definition of its name in."""
    before, after, landed = NOT_MOVED[case]
    for name, source in {**before, **after}.items():
        compile(source, name, "exec")  # code Python takes, each shape a change could make
    hunks, read, read_before = committed(tmp_path, before, after)
    renamed = {
        (hunk.old_path, hunk.path)
        for hunk in hunks
        if None not in (hunk.old_path, hunk.path) and hunk.old_path != hunk.path
    }
    old_new = RENAMED.get(case)
    assert renamed == ({tuple(f"src/mendari/{name}" for name in old_new)} if old_new else set())
    assert check.moves(hunks, read, read_before) == []
    path = f"src/mendari/{landed}"
    code = {number for number, line in enumerate(after[landed].splitlines(), 1) if line.strip()}
    assert code - {1} <= check.lines_left(hunks, [])[path]  # all of it new, but its docstring
    assert check.lines_left(hunks, check.moves(hunks, read, read_before))[path] >= code - {1}


# Where the least size of a move falls (`MOVED_CHARACTERS`: 20 letters and digits of the code the
# two definitions share, as `ast` reads it): each a definition a change deletes from `hooks.py`
# and one it writes in `rates.py`, the code they share as the record counts it (written out here,
# and counted from that text), and whether the record takes it as moved.
LEAST_SIZE = {
    "a body of 19 under another name": (
        "def on_start(event):\n    return event.restarts\n",
        "def started(event, strict=False):\n    return event.restarts\n",
        "return event.restarts",
        False,
    ),
    "a body of 20 under another name, taken as moved (the stated limit)": (
        "def on_start(event):\n    return event.started_at\n",
        "def started(event, strict=False):\n    return event.started_at\n",
        "return event.started_at",
        True,
    ),
    "a raise NotImplementedError under another name, taken as moved (the stated limit)": (
        "def on_start(event):\n    raise NotImplementedError\n",
        "def started(event, strict=False):\n    raise NotImplementedError\n",
        "raise NotImplementedError",
        True,
    ),
    "a body of 10 under a new decorator, its def line unchanged": (
        "def on_start(event):\n    return None\n",
        "@hook\ndef on_start(event):\n    return None\n",
        "def on_start(event): return None",
        True,
    ),
    "a body of 10 under another name, its decorator unchanged": (
        "@hook\ndef on_start(event):\n    return None\n",
        "@hook\ndef started(event):\n    return None\n",
        "hook return None",
        False,
    ),
    "a function of 17 moved whole, a docstring and a comment of many words in it": (
        CLOSE_STORE,
        CLOSE_STORE,
        "def close(store): pass",
        False,
    ),
}


@pytest.mark.parametrize("case", list(LEAST_SIZE))
def test_a_move_holds_twenty_letters_and_digits_of_the_code_the_two_share(
    tmp_path: Path, case: str
) -> None:
    """The ninth re-check's finding 1: the tenth fix round dropped the least size a move holds,
    so a new definition whose short body equals that of one the change deletes passed as moved.
    It is restored on the code the two share as `ast` reads it, with no comment, no layout and no
    docstring: moved whole, the definition; its body moved, the body, and its `def` line and its
    decorators where each is unchanged. Fewer than 20 letters and digits is new code; 20 or more,
    deleted and written under another name, is taken as moved however it came to be written (the
    stated limit). Each made with git."""
    deleted, written, shared, moved = LEAST_SIZE[case]
    assert (sum(character.isalnum() for character in shared) >= 20) == moved
    hunks, read, read_before = committed(
        tmp_path,
        {"hooks.py": HOOKS + "\n\n" + deleted, "rates.py": '"""Rates."""\n'},
        {"hooks.py": HOOKS, "rates.py": '"""Rates."""\n\n\n' + written},
    )
    found = check.moves(hunks, read, read_before)
    left = check.lines_left(hunks, found).get("src/mendari/rates.py", set())
    code = {number for number, line in enumerate(written.splitlines(), 4) if line.strip()}
    if not moved:
        assert found == [] and code <= left
        return
    (move,) = found
    assert move.path == "src/mendari/rates.py" and not set(move.numbers()) & left
    assert set(move.numbers()) >= {max(code)}  # its body's line, excused
    text_ = (ROOT / "scripts" / "check_coverage.py").read_text(encoding="utf-8")
    said = " ".join(text_.split())
    assert check.MOVED_CHARACTERS == 20 and "holding 20 letters and digits or more" in said
    assert (
        "code of 20 or more that a change deletes and writes elsewhere under another name is "
        "taken as moved, however it came to be written" in said
    )


# The tenth fix round's: honest moves that git's diff lines up otherwise than a run of lines
# holds them, each made with git. Two functions moved together, their order swapped: the rule of
# b89c0fff found a move as its matcher's runs, which keep both sides' order, so one counted as new
# code (five of #388's did). And a class moved into a file whose class of a decorator they share
# moved out: git aligns the decorator with the unchanged one and cuts the class across two hunks,
# so no run held it whole (14 of #388's counted in part as new code).
ALPHA = (
    "def alpha(dose, hours):\n    total = float(dose) * 11\n"
    "    return round(total / max(hours, 1), 3)\n"
)
BETA = (
    "def beta(items, store):\n    held = [item for item in items if item]\n"
    "    return store.count(held) + 22\n"
)
ALPHA_CLASS = (
    "class Alpha:\n    @staticmethod\n    def alpha(dose):\n"
    "        total = float(dose) * 11\n        return round(total, 3)\n"
)
GAMMA_CLASS = (
    "class Gamma:\n    @staticmethod\n    def gamma(items):\n"
    "        held = [item for item in items if item]\n        return len(held) + 33\n"
)
LINED_UP_OTHERWISE = {
    "two functions moved together, their order swapped": (
        {"a.py": "X = 1\n\n\n" + ALPHA + "\n\n" + BETA, "b.py": "Y = 2\n"},
        {"a.py": "X = 1\n", "b.py": "Y = 2\n\n\n" + BETA + "\n\n" + ALPHA},
    ),
    "a class moved into a file whose class of a decorator they share moved out": (
        {"a.py": "X = 1\n\n\n" + ALPHA_CLASS, "c.py": "Y = 2\n\n\n" + GAMMA_CLASS},
        {"a.py": "X = 1\n\n\n" + GAMMA_CLASS, "b.py": ALPHA_CLASS, "c.py": "Y = 2\n"},
    ),
}


@pytest.mark.parametrize("case", list(LINED_UP_OTHERWISE))
def test_a_move_is_found_by_its_code_however_git_lines_it_up(tmp_path: Path, case: str) -> None:
    """A move is found by its code, each definition the change writes paired with the one it
    takes out of the same body, not by how git's diff lines its lines up (the tenth fix round:
    two definitions moved together in swapped order, and a class git cut where it aligned a
    decorator with an unchanged one, each counted as new code): both moves are taken, whole, and
    no line of code the change writes is left to measure."""
    before, after = LINED_UP_OTHERWISE[case]
    hunks, read, read_before = committed(tmp_path, before, after)
    found = check.moves(hunks, read, read_before)
    assert len(found) == 2 and all(move.whole for move in found), [m.said() for m in found]
    left = check.lines_left(hunks, found)
    code = {
        (f"src/mendari/{name}", number)
        for name, source in after.items()
        for number, line in enumerate(source.splitlines(), 1)
        if line.strip()
    }
    assert {(path, n) for path, lines in left.items() for n in lines} & code == set(), left


def test_code_moved_whole_and_re_indented_whole_is_still_moved(tmp_path: Path) -> None:
    """What the stricter rule keeps: a function moved into a class of another module, every
    line re-indented alike, its docstring's text with them (as Python 3.13 compiles a
    docstring, `inspect.cleandoc`), and a route's body moved under a new decorator, its old
    function gone from where it was (#388's split of `server/app.py`). Into a class, or out
    of a function, code runs as soon as it did: no function and no block holds it that did
    not before. So is a whole function moved out of the one that defined it."""
    function = text(
        "def held(value):",
        '    """Whether a value is held.',
        "",
        "    Within its bound, that is.",
        '    """',
        "    return value <= 3",
    )
    route = "def health():\n    return {'status': 'ok'}\n"
    app = (
        "def create_app(app):\n    @app.get('/health')\n"
        + "".join("    " + line for line in route.splitlines(keepends=True))
        + "    return app\n"
    )
    hunks, read, read_before = committed(
        tmp_path,
        {"policy.py": "LIMIT = 3\n\n\n" + function, "app.py": app},
        {
            "policy.py": "LIMIT = 3\n",
            "gates.py": "class Gates:\n"
            + "".join(
                "    " + line if line.strip() else line
                for line in function.splitlines(keepends=True)
            ),
            "app.py": "def create_app(app):\n    return app\n",
            "routes.py": "router = Router()\n\n\n@router.get('/health')\n" + route,
        },
    )
    found = check.moves(hunks, read, read_before)
    assert [(move.path, move.first, move.last, move.whole) for move in found] == [
        ("src/mendari/gates.py", 2, 7, True),
        ("src/mendari/routes.py", 6, 6, False),
    ]
    helper = "def counted(items):\n    found = [item for item in items if item]\n"
    helper += "    return {'count': len(found), 'first': found[:1]}\n"
    nested = "def create_app(app):\n" + indented(helper) + "    return app\n"
    hunks, read, read_before = committed(
        tmp_path / "out-of-a-function",
        {"app.py": nested},
        {"app.py": "def create_app(app):\n    return app\n", "counts.py": helper},
    )
    (move,) = check.moves(hunks, read, read_before)
    assert (move.path, move.first, move.last, move.whole) == ("src/mendari/counts.py", 1, 3, True)
    # Under the same condition elsewhere, and from one function's body into another's (#388's
    # handlers, from `create_app` into the `add_*_routes` it calls): a function counts by its
    # kind, a block by its header.
    checking = "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
    hunks, read, read_before = committed(
        tmp_path / "same-condition-another-function",
        {"a.py": checking + indented(GATE), "app.py": nested},
        {
            "a.py": checking + "    pass\n",
            "b.py": checking + indented(GATE),
            "app.py": "def create_app(app):\n    return app\n",
            "routes.py": "def add_counts(app):\n" + indented(helper) + "    return app\n",
        },
    )
    assert [(move.path, move.whole) for move in check.moves(hunks, read, read_before)] == [
        ("src/mendari/b.py", True),
        ("src/mendari/routes.py", True),
    ]
    # From one `try`'s `else` into another's whose body is the same (an optional import's), and
    # from one loop's `else` into another's whose body is the same: what decides it is the same.
    optional = "try:\n    import orjson\nexcept ImportError:\n    orjson = None\nelse:\n"
    looped = "for _ in range(1):\n    pass\nelse:\n"
    hunks, read, read_before = committed(
        tmp_path / "same-try-and-loop",
        {"a.py": optional + indented(GATE), "c.py": looped + indented(OUTCOME)},
        {
            "a.py": optional + "    pass\n",
            "b.py": optional + indented(GATE),
            "c.py": looped + "    pass\n",
            "d.py": looped + indented(OUTCOME),
        },
    )
    assert [(move.path, move.whole) for move in check.moves(hunks, read, read_before)] == [
        ("src/mendari/b.py", True),
        ("src/mendari/d.py", True),
    ]


HANDLER = text(
    "def health(request):",
    "    found = []",
    "    if request.deep:",
    "        found.append('database')",
    "    return {'ok': True, 'checked': found}",
)
# A method's body, eight spaces in, as the eighth re-check's `moves/repro_same_span.py` writes it.
LOOKUP = (
    "        found = request.store.lookup(request.key)\n        return found or request.default\n"
)
# The move rule's stated limits (`scripts/check_coverage.py`, "The lines a change touched"): what
# stays a move, though it may never run where it lands, each as the fourth re-check tried it
# (its `moves/probe_moves4.py`, D1, D2 and D5): the files before, and the files after.
STILL_MOVES = {
    "to a module nothing imports, its callers now calling one of a new name": (
        {"doses.py": NUMBER + DOSE + UNITS},
        {
            "doses.py": NUMBER + REWRITTEN.replace("parse_dose", "parse_amount") + UNITS,
            "orphans.py": DOSE,
        },
    ),
    "from one function's body into another's, which nothing calls": (
        {"app.py": "def create_app(app):\n" + indented(HANDLER) + "    return app\n"},
        {
            "app.py": "def create_app(app):\n    return app\n",
            "unused.py": "def never_called(app):\n" + indented(HANDLER) + "    return app\n",
        },
    ),
    "under the if ENABLED of another module, where ENABLED is false": (
        {"gate.py": "ENABLED = True\nif ENABLED:\n" + indented(GATE)},
        {
            "gate.py": "ENABLED = True\n",
            "routing.py": '"""Routing."""\n\nENABLED = False\nif ENABLED:\n' + indented(GATE),
        },
    ),
    "into another function's body, after its return": (
        {"app.py": "def create_app(app):\n" + indented(HANDLER) + "    return app\n"},
        {
            "app.py": "def create_app(app):\n    return app\n",
            "routes.py": "def add_health(app):\n    return app\n" + indented(HANDLER),
        },
    ),
    "to a module nothing imports, its name in its place bound to another value": (
        {"doses.py": NUMBER + DOSE + UNITS},
        {"doses.py": NUMBER + "parse_dose = float\n" + UNITS, "orphans.py": DOSE},
    ),
    # The eighth re-check's finding 1 (its `moves/probe_same_span_shapes.py`): a class whose body is
    # one definition, moved to another module and given another base. Its body, moved under a
    # header that changed, and the definition, moved whole, are the same lines: each dropped the
    # other, and the definition counted as new code. One is said, the whole one.
    **{
        f"a class whose body is {shape}, moved and given another base": (
            {"routes.py": "class Handler(Base):\n" + body},
            {
                "routes.py": "from mendari.handlers import Handler\n",
                "handlers.py": "LIMIT = 3\n\n\nclass Handler(Other):\n" + body,
            },
        )
        for shape, body in {
            "one method": "    def handle(self, request):\n" + LOOKUP,
            "one decorated method": ("    @staticmethod\n    def handle(request):\n" + LOOKUP),
            "one nested class": (
                "    class Meta:\n        model = 'dose'\n"
                "        fields = ['amount', 'unit', 'route']\n"
            ),
        }.items()
    },
}


@pytest.mark.parametrize("case", list(STILL_MOVES))
def test_the_move_rule_s_stated_limits_are_what_it_takes(tmp_path: Path, case: str) -> None:
    """What the record says stays a move though it may never run where it lands (the fourth
    re-check's finding 4: the record stated a function's limit and not a block's): whether
    anything calls it is not read, a function counts by its kind, a block by its header as
    written, wherever it is, and where in a body the code sits is not read. Each is taken as
    moved, as the record says; a rule that holds one of them fails here until the record says so
    too. And a class whose body is one definition, moved under a header that changed: its two
    moves are the same lines, and the whole one is said (the eighth re-check's finding 1). Each
    move's lines are excused."""
    before, after = STILL_MOVES[case]
    for name, source in {**before, **after}.items():
        compile(source, name, "exec")
    hunks, read, read_before = committed(tmp_path, before, after)
    (move,) = check.moves(hunks, read, read_before)
    assert move.whole
    assert not set(move.numbers()) & check.lines_left(hunks, [move]).get(move.path, set())
    # Code moved to after a `return` is taken as moved, and fails as code that cannot run
    # (`unreachable`, the sixth re-check's finding 2); what the others leave is code that can.
    files = {f"src/mendari/{name}": counted_as_coverage_does(s) for name, s in after.items()}
    named = check.unreachable(files, read={f"src/mendari/{n}": s for n, s in after.items()}.get)
    assert [line.split(" is code")[0] for line in named] == (
        ["src/mendari/routes.py: line 3"] if "after its return" in case else []
    )
    text_ = (ROOT / "scripts" / "check_coverage.py").read_text(encoding="utf-8")
    said = " ".join(text_.split())
    assert "whether anything calls a moved definition is not read" in said
    assert "or what its name is bound to in its place otherwise than by a definition" in said
    assert "a definition moved from one function's body into another's stays a move" in said
    assert "moved under the `if ENABLED:` of another module stays a move" in said
    assert (
        "moved to after a `return` of the function it lands in is taken as moved, and fails as "
        "code that cannot run" in said
    )


def test_a_function_moved_and_imported_back_into_its_old_file_is_moved(tmp_path: Path) -> None:
    """What the record gives as the reason a name bound otherwise than by a definition is not read
    as standing in a moved one's place: an import of the moved code back into its old file binds
    its name there, and the move is a move, its old callers calling it where it lands."""
    hunks, read, read_before = committed(
        tmp_path,
        {"doses.py": NUMBER + DOSE + UNITS},
        {"doses.py": NUMBER + "from mendari.rates import parse_dose\n" + UNITS, "rates.py": DOSE},
    )
    assert [(m.path, m.old_path, m.whole) for m in check.moves(hunks, read, read_before)] == [
        ("src/mendari/rates.py", "src/mendari/doses.py", True)
    ]


def test_code_a_change_leaves_unrun_without_writing_it_is_not_a_line_it_touched(
    tmp_path: Path,
) -> None:
    """The fourth re-check's D5, as it built it: a `return` moved above a nested function, which is
    then never defined. git's diff moves the one line, not the function, so no line of the
    function is one the change wrote, moved or not, as the record says."""
    before = "def create_app(app):\n" + indented(HANDLER) + "    return app\n"
    after = "def create_app(app):\n    return app\n" + indented(HANDLER)
    hunks, read, read_before = committed(tmp_path, {"app.py": before}, {"app.py": after})
    assert check.moves(hunks, read, read_before) == []
    assert check.lines_left(hunks, []) == {"src/mendari/app.py": {2}}  # the `return` alone
    said = " ".join((ROOT / "scripts" / "check_coverage.py").read_text(encoding="utf-8").split())
    assert "Code a change leaves unrun without writing a line of it" in said


def test_code_that_cannot_be_reached_is_no_statement_to_coverage() -> None:
    """The sixth re-check's finding 2: the record said the floors measure the two of the move
    rule's limits that leave code after a `return`, a definition moved there and a `return` moved
    above one. Python's compiler drops code that cannot be reached, and coverage.py counts no
    statement of it (`statements_of`, coverage.py's own reading): no floor can fall for it, and
    the record says so."""
    lines = range(1, 8)
    moved_after = STILL_MOVES["into another function's body, after its return"][1]["routes.py"]
    returned_above = "def create_app(app):\n    return app\n" + indented(HANDLER)
    assert check.statements_of(moved_after, lines) == {1, 2}  # the handler's 5 lines: none
    assert check.statements_of(returned_above, lines) == {1, 2}
    was = "def create_app(app):\n" + indented(HANDLER) + "    return app\n"
    assert check.statements_of(was, lines) == set(lines)  # each a statement while it could run
    assert check.statements_of(was, [0, 8]) == set()  # no line of the file, nor a blank one
    said = " ".join((ROOT / "scripts" / "check_coverage.py").read_text(encoding="utf-8").split())
    assert "the floors measure it too" not in said
    assert "Such code is measured by the floors of its part of the package, and by nothing" not in (
        said
    )
    assert "Code that cannot be reached where it stands" in said


def counted_as_coverage_does(source: str) -> dict[str, Any]:
    """A file as coverage.py's JSON report holds it, all of it run: its statements, and the lines
    the project's `exclude_also` excludes, as coverage.py's own parser reads them."""
    from coverage.config import DEFAULT_EXCLUDE
    from coverage.misc import join_regex
    from coverage.parser import PythonParser

    settings = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    also = settings["tool"]["coverage"]["report"]["exclude_also"]
    parser = PythonParser(text=source, exclude=join_regex([*DEFAULT_EXCLUDE, *also]))
    parser.parse_source()
    return file(sorted(parser.statements), []) | {"excluded_lines": sorted(parser.excluded)}


RETURNED_ABOVE = "def create_app(app):\n    return app\n" + indented(HANDLER)
# Code that cannot run where it stands, each with the lines `unreachable` names: the outermost of
# what Python's compiler drops (the sixth re-check's finding 2, and its family).
CANNOT_RUN = {
    "a definition moved to after a return": (
        STILL_MOVES["into another function's body, after its return"][1]["routes.py"],
        [3],
    ),
    "a return moved above a function": (RETURNED_ABOVE, [3]),
    "a statement after a raise": ("def f(x):\n    raise ValueError(x)\n    print(x)\n", [3]),
    "after a continue": ("def f(xs):\n    for x in xs:\n        continue\n        print(x)\n", [4]),
    "after a break": ("def f(xs):\n    for x in xs:\n        break\n        print(x)\n", [4]),
    "a block under if False": ("if False:\n    print(1)\nX = 1\n", [2]),  # its `if`: a no-op
    "a block after a return, named once": (
        "def f(x):\n    return 1\n    if x:\n        y = 2\n        print(y)\n",
        [3],
    ),
    "uncounted wherever it stands (a docstring, an annotation alone, global, nonlocal)": (
        '"""A module."""\n\n\ndef f():\n    """A function."""\n    global G\n    total: int\n'
        "    ...\n\n    def g():\n        nonlocal total\n        total = 1\n\n    return g\n",
        [],
    ),
    "code that cannot run, which coverage excludes": (
        "def f(x):\n    return x\n    print(x)  # pragma: no cover\n",
        [],
    ),
    "code that can run, none of it run": (
        "def f(x):\n    if x:\n        return 1\n    return 2\n",
        [],
    ),
    # What the compiler drops on purpose, in a generator's idiom (the seventh re-check's finding
    # 5), and code only `python -O` runs (the eighth's finding 6), which pass; and the shapes
    # beside them it still names.
    "a bare yield after a raise, an abstract generator": (
        "import abc\n\n\nclass Source(abc.ABC):\n    @abc.abstractmethod\n"
        "    def items(self):\n        raise NotImplementedError\n        yield\n",
        [],
    ),
    "a bare yield after a return, an empty generator": (
        "def nothing():\n    return\n    yield\n",
        [],
    ),
    "collections.abc's while False: yield None": (
        "def none_yet():\n    while False:\n        yield None\n",
        [],
    ),
    "the else of if __debug__:, which runs under python -O": (
        "def checked(value):\n    if __debug__:\n        assert value > 0\n    else:\n"
        "        value = abs(value)\n    return value\n",
        [],
    ),
    "a yield of a value after a return": ("def one():\n    return\n    yield 1\n", [3]),
    "a yield bound to a name after a return": ("def one():\n    return\n    x = yield\n", [3]),
    "the body of if not __debug__:, which runs under python -O": (
        "def checked(value):\n    if not __debug__:\n        value = abs(value)\n"
        "    return value\n",
        [],
    ),
    "code after an assert False, which runs under python -O": (
        "def checked(value):\n    if value > 0:\n        return value\n    assert False, value\n"
        "    return abs(value)\n",
        [],
    ),
    "a function under if not __debug__:, which runs under python -O": (
        "if not __debug__:\n\n    def helper():\n        return 1\n",
        [],
    ),
    "under if not __debug__:, after its return, which runs under no Python": (
        "def f(x):\n    if not __debug__:\n        return 1\n        y = 2\n    return x\n",
        [4],
    ),
    "in the else of if __debug__:, after a raise, which runs under no Python": (
        "def f(x):\n    if __debug__:\n        return x\n    else:\n        raise ValueError(x)\n"
        "        print(x)\n",
        [6],
    ),
}


@pytest.mark.parametrize("case", list(CANNOT_RUN))
def test_code_that_cannot_run_fails_wherever_it_stands(case: str) -> None:
    """The rule that closes the sixth re-check's finding 2: a statement of the package that is
    code and that coverage.py neither counts nor excludes is code Python's compiler dropped, which
    nothing measures; each fails, named by its file and line, wherever it is and whatever wrote it
    (a move, or a line elsewhere). What is no code wherever it stands is not named, nor what
    coverage excludes, nor code that can run and did not (the floors measure that)."""
    source, lines = CANNOT_RUN[case]
    compile(source, "m.py", "exec")
    path = "src/mendari/m.py"
    named = check.unreachable({path: counted_as_coverage_does(source)}, read={path: source}.get)
    assert [said.split(" is code")[0] for said in named] == [f"{path}: line {n}" for n in lines]
    assert all("Python's compiler drops it" in said for said in named)
    # Each failure says how to keep such a line on purpose, as the record does.
    assert all(
        said.endswith("kept with `# pragma: no cover` and the reason in a comment")
        for said in named
    )
    record = " ".join(check.__doc__.split())
    assert "A line meant never to run is kept with `# pragma: no cover` and the reason" in record


def test_a_function_named_annotate_is_named_in_its_own_words() -> None:
    """The seventh re-check's finding 5: coverage.py skips each code object named `__annotate__`
    (its `bytecode.py`; Python 3.14 names so the functions it makes for annotations), and does
    not trace one (its `sysmon.py`), so a function of that name that runs is measured by nothing.
    The rule named it as code the compiler drops, which it is not: it is named so, in its own
    words, and passes kept with the pragma."""
    source = (
        "class Fields:\n    def __annotate__(self, format):\n        held = {'dose': float}\n"
        "        return held\n"
    )
    path = "src/mendari/m.py"
    named = check.unreachable({path: counted_as_coverage_does(source)}, read={path: source}.get)
    assert [said.split(" is in")[0] for said in named] == [f"{path}: line 3", f"{path}: line 4"]
    assert all("a function named `__annotate__`, which coverage.py skips" in s for s in named)
    kept = source.replace("format):", "format):  # pragma: no cover: annotations for 3.14")
    assert check.unreachable({path: counted_as_coverage_does(kept)}, read={path: kept}.get) == []


@pytest.mark.parametrize("optimizing", [["-O"], ["-OO"], ["PYTHONOPTIMIZE=1"]])
def test_the_check_refuses_to_run_with_python_s_optimizations_on(optimizing: list[str]) -> None:
    """Under `python -O`, or with `PYTHONOPTIMIZE` set, Python's compiler drops every `assert`, so
    coverage.py's reading in the check's own process counted none, which the suite ran: the rule
    named each as code that cannot run (main's run named 30, the seventh re-check's finding 5). The
    check refuses to run so, in words, exit status 2."""
    flags = [flag for flag in optimizing if flag.startswith("-")]
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONOPTIMIZE"}
    environment |= dict(each.split("=") for each in optimizing if "=" in each)
    done = subprocess.run(
        [sys.executable, *flags, str(ROOT / "scripts" / "check_coverage.py"), "--report", "none"],
        capture_output=True, text=True, env=environment,
    )  # fmt: skip
    assert done.returncode == 2, done.stderr
    assert done.stderr.startswith("check_coverage: run with Python's optimizations on"), done.stderr


def test_the_check_fails_on_code_that_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`main` fails on code that cannot run with no base to compare with, as on a push to main:
    the whole package is read, whatever a change touched; and passes once it is gone."""
    module = tmp_path / "src" / "mendari" / "app.py"
    module.parent.mkdir(parents=True)
    module.write_text(RETURNED_ABOVE)
    (tmp_path / "report.json").write_text(
        json.dumps(report({"src/mendari/app.py": counted_as_coverage_does(RETURNED_ABOVE)}))
    )
    floors = {"total": {"lines": 0.0, "branches": 0.0}, "mendari": {"lines": 0.0, "branches": 0.0}}
    baseline(floors, complete=[]).write(tmp_path / "floors.json")
    monkeypatch.setattr(check, "ROOT", tmp_path)
    arguments = [
        *("--report", str(tmp_path / "report.json"), "--baseline", str(tmp_path / "floors.json")),
        "--pull-request",  # floors of 0 that could rise are a notice, and no failure
    ]
    assert check.main(arguments) == 1
    assert "- src/mendari/app.py: line 3 is code that cannot run" in capsys.readouterr().out
    module.write_text("def create_app(app):\n    return app\n")
    (tmp_path / "report.json").write_text(
        json.dumps(report({"src/mendari/app.py": file([1, 2], [])}))
    )
    assert check.main(arguments) == 0


def test_a_definition_moved_out_of_or_within_a_renamed_file_is_still_moved(tmp_path: Path) -> None:
    """What the rule of the fourth re-check's finding 1 keeps: a function moved out of a file the
    same change renames, or within it, is moved; what the old file holds is read under its new
    name, and only a definition of the moved one's name there, or one the change writes, stands
    in its place. A definition of its name that the change leaves as it is, in another file the
    change edits, does not."""
    hunks, read, read_before = committed(
        tmp_path / "out",
        {"doses.py": NUMBER + DOSE + UNITS},
        {"dosing.py": NUMBER + UNITS.lstrip("\n"), "rates.py": DOSE},
    )
    assert {(hunk.old_path, hunk.path) for hunk in hunks if hunk.old_path and hunk.path} == {
        ("src/mendari/doses.py", "src/mendari/dosing.py")
    }
    assert [(m.path, m.old_path, m.whole) for m in check.moves(hunks, read, read_before)] == [
        ("src/mendari/rates.py", "src/mendari/doses.py", True)
    ]
    hunks, read, read_before = committed(
        tmp_path / "within",
        {"doses.py": NUMBER + DOSE + UNITS},
        {"dosing.py": NUMBER + UNITS.lstrip("\n") + "\n\n" + DOSE},
    )
    assert {(hunk.old_path, hunk.path) for hunk in hunks} == {
        ("src/mendari/doses.py", "src/mendari/dosing.py")
    }
    (move,) = check.moves(hunks, read, read_before)
    assert (move.path, move.old_path, move.whole) == (
        "src/mendari/dosing.py",
        "src/mendari/doses.py",
        True,
    )
    elsewhere = "def parse_dose(value):\n    return value\n\n\nLIMIT = 3\n"
    hunks, read, read_before = committed(
        tmp_path / "beside",
        {"doses.py": NUMBER + DOSE + UNITS, "other.py": elsewhere},
        {
            "doses.py": NUMBER + UNITS.lstrip("\n"),
            "rates.py": DOSE,
            "other.py": elsewhere.replace("LIMIT = 3", "LIMIT = 4"),
        },
    )
    assert [(m.path, m.whole) for m in check.moves(hunks, read, read_before)] == [
        ("src/mendari/rates.py", True)
    ]


def test_a_handler_or_a_case_behind_the_same_ones_is_the_same_block(tmp_path: Path) -> None:
    """What the rule of the fifth re-check's finding 2 keeps: a function moved from one `try`'s
    first handler into another's, of the same body and exception, is moved (the re-check's
    control), and so is one moved between handlers behind the same handlers, and between first
    cases of the same subject and pattern, or cases behind the same ones."""
    optional = "try:\n    import nothing_of_it\n"
    behind = optional + "except KeyError:\n    X = 0\n"
    first = "MODE = 'on'\nmatch MODE:\n"
    later = first + "    case 'off':\n        X = 0\n"
    routed = GATE.replace("def decide(", "def route(")  # four functions, each of its own name
    hunks, read, read_before = committed(
        tmp_path,
        {
            "a.py": optional + "except ImportError:\n" + indented(GATE),
            "c.py": behind + "except ImportError:\n" + indented(OUTCOME),
            "e.py": first + "    case 'on':\n" + indented(indented(DOSE)),
            "g.py": later + "    case 'on':\n" + indented(indented(routed)),
        },
        {
            "a.py": "X = 1\n",
            "b.py": optional + "except ImportError:\n" + indented(GATE),
            "c.py": "X = 1\n",
            "d.py": behind + "except ImportError:\n" + indented(OUTCOME),
            "e.py": "MODE = 'on'\n",
            "f.py": first + "    case 'on':\n" + indented(indented(DOSE)),
            "g.py": "MODE = 'on'\n",
            "h.py": later + "    case 'on':\n" + indented(indented(routed)),
        },
    )
    assert [(move.path, move.whole) for move in check.moves(hunks, read, read_before)] == [
        ("src/mendari/b.py", True),
        ("src/mendari/d.py", True),
        ("src/mendari/f.py", True),
        ("src/mendari/h.py", True),
    ]


def test_a_definition_moved_out_of_a_renamed_class_or_function_is_still_moved(
    tmp_path: Path,
) -> None:
    """What the rule of the fifth re-check's finding 1 keeps: a method moved out of a class the
    same change renames, or a nested function out of a function it renames, is moved where no
    definition of its own name stands in the file it leaves, nor is written anywhere. The class
    or the function left behind, under its new name, is no definition of its name."""
    other = "def other(self):\n    return 'kept'\n"
    hunks, read, read_before = committed(
        tmp_path / "class",
        {"doses.py": NUMBER + in_class("DoseParser", METHOD + "\n" + other) + UNITS},
        {"doses.py": NUMBER + in_class("DoseReader", other) + UNITS, "rates.py": METHOD},
    )
    assert [(m.path, m.old_path, m.whole) for m in check.moves(hunks, read, read_before)] == [
        ("src/mendari/rates.py", "src/mendari/doses.py", True)
    ]
    hunks, read, read_before = committed(
        tmp_path / "function",
        {"doses.py": NUMBER + in_function("make_parser()", NESTED) + UNITS},
        {"doses.py": NUMBER + "def build_parser():\n    return None\n" + UNITS, "rates.py": NESTED},
    )
    assert [(m.path, m.old_path, m.whole) for m in check.moves(hunks, read, read_before)] == [
        ("src/mendari/rates.py", "src/mendari/doses.py", True)
    ]


def test_a_definition_moved_beside_another_of_its_own_name_is_new_code(tmp_path: Path) -> None:
    """The rule's other side, which the record states: a definition of the moved one's own name
    that stands in the file the old one became, or that the change writes anywhere, may be the one
    rewritten in its place under a class or a function the change renamed, so the move is new code
    where it lands, though that definition is another class's method of the same name, left as it
    was (it fails closed)."""
    rates = in_class("RateParser", "def parse(self, text):\n    return text.strip() or None\n")
    other = "def other(self):\n    return 'kept'\n"
    hunks, read, read_before = committed(
        tmp_path,
        {"doses.py": NUMBER + in_class("DoseParser", METHOD + "\n" + other) + "\n\n" + rates},
        {
            "doses.py": NUMBER + in_class("DoseParser", other) + "\n\n" + rates,
            "parsing.py": in_class("Doses", METHOD),
        },
    )
    assert check.moves(hunks, read, read_before) == []
    said = " ".join((ROOT / "scripts" / "check_coverage.py").read_text(encoding="utf-8").split())
    assert "a definition of its own name that the change leaves standing there" in said


def a_class(name: str, *methods: str) -> str:
    return f"class {name}:\n" + "\n".join(indented(method) for method in methods)


CLOSE = (
    "def close(self):\n    for each in self.handles:\n        each.close()\n    self.handles = []\n"
)
OTHER_CLOSE = "def close(self):\n    self.pool.close()\n    self.pool = None\n"
OPENED = "def __init__(self, opened=()):\n    self.handles = list(opened)\n"
POOLED = "def __init__(self):\n    self.pool = make()\n"
VERIFY = "def verify(record):\n    held = record.get('hash')\n    return held == digest(record)\n"
READER = a_class("Reader", "def verify(self, row):\n    return bool(row and row.get('id'))\n")
TO_DICT = (
    "def to_dict(self):\n    held = {{'{0}': self.{0}, 'unit': self.unit}}\n"
    "    return {{k: v for k, v in held.items() if v}}\n"
)
DOSE_DICT, RATE_DICT = TO_DICT.format("dose"), TO_DICT.format("rate")
MIXINS = "from mendari.mixins import DoseDict, RateDict\n\n\n"
IMPORTS = "from mendari.reading import Reader\nfrom mendari.verifying import verify\n"
# The other half of the rule's fail-closed side (the sixth re-check's finding 4, its
# `moves/probe_honest6.py`): a definition of the moved one's own name that the change writes
# anywhere, in a refactor that only moves code. The files before, after, and the moves taken.
WRITTEN_BESIDE = {
    "two classes' methods of one name, each moved to a mixin of its own": (
        {"models.py": a_class("Dose", DOSE_DICT) + "\n\n" + a_class("Rate", RATE_DICT)},
        {
            "models.py": MIXINS + a_class("Dose(DoseDict)", "pass\n") + "\n\n"
            + a_class("Rate(RateDict)", "pass\n"),
            "mixins.py": a_class("DoseDict", DOSE_DICT) + "\n\n" + a_class("RateDict", RATE_DICT),
        },
        [],
    ),
    "a method moved to a base class, and another class's method of its name edited elsewhere": (
        {
            "store.py": a_class("Store", OPENED, CLOSE) + UNITS,
            "pool.py": a_class("Pool", POOLED, OTHER_CLOSE),
        },
        {
            "store.py": "from mendari.base import Closing\n\n\n" + a_class("Store(Closing)", OPENED)
            + UNITS,
            "base.py": a_class("Closing", CLOSE),
            "pool.py": a_class("Pool", POOLED, OTHER_CLOSE.replace("= None", "= CLOSED")),
        },
        [],
    ),
    "a class moved whole, which writes its methods, and a function of one's name moved apart": (
        {"audit.py": READER + "\n\n" + VERIFY + UNITS},
        {"audit.py": IMPORTS + UNITS, "reading.py": READER, "verifying.py": VERIFY},
        [("src/mendari/reading.py", 1, 3)],  # the class; the function is new code
    ),
}  # fmt: skip


@pytest.mark.parametrize("case", list(WRITTEN_BESIDE))
def test_a_definition_moved_beside_one_of_its_own_name_the_change_writes_is_new_code(
    tmp_path: Path, case: str
) -> None:
    """The fail-closed side's other half, which the record now states with its figure: a
    definition of the moved one's own name that the change writes anywhere (another class's
    method of that name, edited or moved in the same change, or a method of a class moved whole,
    every line of which the change writes) could be the one rewritten in the moved one's place,
    so the move is new code, though the refactor only moved code. 1,216 of the package's 3,957
    definitions share their own name with another somewhere in it, where 146 share it in their
    file; none of main's 177 changes of its Python paid it."""
    before, after, taken = WRITTEN_BESIDE[case]
    for name, source in {**before, **after}.items():
        compile(source, name, "exec")
    hunks, read, read_before = committed(tmp_path, before, after)
    moves = check.moves(hunks, read, read_before)
    assert [(move.path, move.first, move.last) for move in moves] == taken
    said = " ".join((ROOT / "scripts" / "check_coverage.py").read_text(encoding="utf-8").split())
    assert "a class moved whole writes every line of it" in said
    assert "1,216 with another somewhere in the package" in said
    assert "none of main's 177 changes of the package's Python paid it" in said


def test_a_body_moved_within_its_file_is_moved_and_one_left_behind_is_not(tmp_path: Path) -> None:
    """A body moved within its own file, past other code, under a header that changed (a route
    registered otherwise, as two of #388's were) is moved: its old definition is gone but for
    the one it became, of the same name. A body whose old function stays in the file,
    rewritten, is new where it lands."""
    counts = "        return {'pending': store.count(), 'urgent': store.urgent()}\n"
    other = (
        "    @app.get('/other')\n"
        "    def other():\n"
        "        found = store.other_things()\n"
        "        found.update(store.more_things())\n"
        "        return {'other': found, 'checked': store.checked()}\n"
    )
    before = "def create_app(app):\n    @app.get('/counts')\n    def counts():\n" + counts
    before += "\n" + other + "    return app\n"
    after = "def create_app(app):\n" + other + "\n    @app.get('/tally')\n    def counts():\n"
    after += counts + "    return app\n"
    hunks, read, read_before = committed(tmp_path / "within", {"app.py": before}, {"app.py": after})
    (move,) = check.moves(hunks, read, read_before)
    assert (move.path, move.first, move.last, move.whole) == ("src/mendari/app.py", 10, 10, False)
    stays = "def create_app(app):\n    def counts():\n        return {}\n\n" + other
    stays += "\n    def tally():\n" + counts + "    return app\n"
    hunks, read, read_before = committed(tmp_path / "stays", {"app.py": before}, {"app.py": stays})
    assert check.moves(hunks, read, read_before) == []


# The pieces of the changes the property below draws: bodies, names, and where a definition sits.
DRAWN_BODIES = (
    "total = float(dose)\nper_hour = total / max(hours, 1)\nreturn round(per_hour, 3)\n",
    "held = [item for item in items if item]\nreturn {'count': len(held), 'first': held[:1]}\n",
    "found = store.other_things()\nfound.update(store.more_things())\nreturn found\n",
)
DRAWN_IN = ("the module", "a class", "an if", "a function")
DRAWN_FILES = ("a.py", "b.py", "c.py", "d.py")
# A file: its definitions, each a name, a body (by its place in DRAWN_BODIES) and where it sits.
Drawn = dict[str, list[tuple[str, int, str]]]
DRAWN = st.dictionaries(
    st.sampled_from(DRAWN_FILES),
    st.lists(
        st.tuples(
            st.sampled_from("fgh"), st.integers(0, len(DRAWN_BODIES) - 1), st.sampled_from(DRAWN_IN)
        ),
        max_size=3,
    ),
    max_size=4,
)


def drawn_module(definitions: list[tuple[str, int, str]]) -> str:
    """A module of the drawn definitions, after a line of its own."""
    out = ["X = 1\n"]
    for name, body, sits in definitions:
        header = f"def {name}(dose, hours, items, store):\n"
        lines = DRAWN_BODIES[body].splitlines()
        if sits == "the module":
            out.append("\n\n" + header + "".join(f"    {line}\n" for line in lines))
            continue
        around = {
            "a class": f"class C{name}:",
            "an if": "if FLAG:",
            "a function": f"def outer_{name}():",
        }
        method = header.replace("(dose", "(self, dose") if sits == "a class" else header
        out.append(
            f"\n\n{around[sits]}\n    {method}" + "".join(f"        {line}\n" for line in lines)
        )
        if sits == "a function":
            out.append(f"    return {name}\n")
    return "".join(out)


def hunks_between(before: dict[str, str], after: dict[str, str]) -> list[Any]:
    """A `--unified=0` diff of each file from `before` to `after`, as hunks, in the files' order."""
    found = []
    for path in sorted(set(before) | set(after)):
        old, new = before.get(path, "").splitlines(), after.get(path, "").splitlines()
        matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag != "equal":
                hunk = check.Hunk(path if path in after else None, path if path in before else None)
                hunk.removed = [(n + 1, old[n]) for n in range(i1, i2)]
                hunk.added = [(n + 1, new[n]) for n in range(j1, j2)]
                found.append(hunk)
    return found


def drawn_verdict(before: Drawn, after: Drawn, order: list[str], names: dict[str, str]) -> Any:
    """What the move rule takes of a drawn change, its files named by `names` and its hunks in the
    order of `order` (of the names they had): the moves and the lines left, by the files' own
    names."""
    was = {f"src/mendari/{names[p]}": drawn_module(d) for p, d in before.items()}
    now = {f"src/mendari/{names[p]}": drawn_module(d) for p, d in after.items()}
    hunks = hunks_between(was, now)
    rank = {f"src/mendari/{names[p]}": at for at, p in enumerate(order)}
    hunks.sort(key=lambda hunk: rank[hunk.path or hunk.old_path])
    found = check.moves(hunks, now.get, was.get)
    own = {f"src/mendari/{new}": f"src/mendari/{old}" for old, new in names.items()}
    left = check.lines_left(hunks, found)
    return (
        sorted((own[m.path], m.first, m.last, own[m.old_path], m.whole) for m in found),
        sorted((own[path], sorted(lines)) for path, lines in left.items()),
    )


# CI's draws at this test's source, measured with `CI=true` on 2026-12-04 (the eighth re-check's
# `power/power_ci.py`, which runs this test with another rule for the drawn changes): 2,097 changes,
# none of whose verdicts an order or a naming changes under this rule; under the rule of afbafa40,
# the first such at draw 127, and under the seventh re-check's tried fix, at draw 1,639. A comment
# above the decorators is no part of the source the seed is drawn from (Hypothesis reads the test
# from its first decorator), so this one changes no draw.
# Under the checks' threat model (scripts/check_coverage.py's docstring), an honest change that
# gets a wrong verdict here is in scope, a defect to fix; a change crafted on purpose to evade it
# is not, and is a matter for code review. A comment, so that it changes no draw.
@settings(max_examples=2000, deadline=None)
@given(before=DRAWN, after=DRAWN, data=st.data())
# The seventh re-check's two reproductions, and what the round's first try left order-bound.
@example(
    before={"a.py": [("f", 0, "the module")]},
    after={"a.py": [], "b.py": [("g", 0, "the module")], "c.py": [("h", 0, "the module")]},
    data=None,
)
@example(
    before={"a.py": [("f", 0, "the module")], "b.py": [("g", 0, "the module")]},
    after={"a.py": [("f", 1, "the module")], "b.py": [], "c.py": [("h", 0, "the module")]},
    data=None,
)
@example(  # as many taken out as written, two of one body: the pair by the order, at that try
    before={"a.py": [("f", 0, "a class"), ("g", 0, "a class")]},
    after={
        "a.py": [("f", 1, "the module"), ("f", 0, "the module")],
        "b.py": [("f", 0, "the module")],
    },
    data=None,
)
def test_no_order_and_no_name_of_the_diff_s_files_changes_a_verdict(
    before: Drawn, after: Drawn, data: Any
) -> None:
    """The move rule's verdict on a change drawn from small pieces (functions of a few bodies,
    each at the top of its module, in a class, under an `if` or in a function; files kept,
    added, emptied or deleted) is the same in every order of the diff's files and whatever the
    files are named (the seventh re-check's finding 1: the first pair of identical code in the
    files' order was taken, so a copy nothing ran passed as moved where its file came first, and
    renaming a file changed the verdict). The explicit examples hold the known cases in every run,
    the rule reads no order (it decides from sets), and the check decides every change it reads in
    two orders, ending in words where they differ (`decided_twice`, the eighth re-check's finding
    2). What the draws find depends on which runs (the same finding):

    - **On CI**, Hypothesis loads its `ci` profile (GitHub sets `CI`), which sets `derandomize`:
      every run draws one fixed set of changes, seeded from this test's source, its decorators and
      this docstring included, the same set until any of it changes. What that set finds at this
      source, measured with `CI=true`, is in the comment above the test, which is no part of the
      source the seed is drawn from.
    - **In random local runs** (no `CI`), measured on 2026-12-04 in twenty seeds of 2,000 draws:
      a change on which the rule of afbafa40 is bound to the order came first after 6 to 715
      draws, in every seed; one on which the reviewer's tried fix is, after 84 to 1,851, in 14 of
      the 20 (a rarer shape: the third example is one). 150 draws found them in 11 and in 1 of
      the 20."""
    files = sorted(set(before) | set(after))
    same = {name: name for name in DRAWN_FILES}
    first = drawn_verdict(before, after, files, same)
    orders = [list(order) for order in itertools.permutations(files)]
    renamings = [
        dict(zip(DRAWN_FILES, names, strict=True)) for names in itertools.permutations(DRAWN_FILES)
    ]
    if data is not None:  # a drawn order and naming; else, for the examples, every one
        orders = [data.draw(st.permutations(files))]
        renamings = [dict(zip(DRAWN_FILES, data.draw(st.permutations(DRAWN_FILES)), strict=True))]
    for order in orders:
        assert drawn_verdict(before, after, order, same) == first, order
    for names in renamings:
        assert drawn_verdict(before, after, files, names) == first, names
    said = " ".join((ROOT / "scripts" / "check_coverage.py").read_text(encoding="utf-8").split())
    assert "never from the order of the diff's files, which git gives by their names" in said


# The definitions the verdict's property draws: each a header, written with its name `{n}` (a
# class's base `{b}`, a function's added parameter `{h}`, where its header changed), and a body,
# each line of which holds the definition's own tag `{t}` but in two shapes, whose decorator or
# blank line others share, so that a diff can align a line of one definition with another's (the
# tenth fix round: git's diff so cut a moved definition, and the rule counted it as new code).
# Five shapes are classes, of the ways a class's body can be one definition (the eighth re-check's
# finding 1), and three beside them.
DEFINITIONS = {
    "a function": (
        "def f{n}(dose, hours{h}):",
        ["total_{t} = float(dose) * {t}", "return round(total_{t} / max(hours, 1), {t})"],
    ),
    "a class of one method": (
        "class K{n}({b}):",
        ["def m{t}(self, dose):", "    found_{t} = dose.store.lookup({t})",
         "    return found_{t} or dose.default"],
    ),
    "a class of one decorated method": (
        "class K{n}({b}):",
        ["@cached({t})", "def m{t}(self, dose):", "    found_{t} = dose.store.lookup({t})",
         "    return found_{t} or dose.default"],
    ),
    "a class of one nested class": (
        "class K{n}({b}):",
        ["class Meta{t}:", "    model = 'dose_{t}'", "    fields = ['amount_{t}', 'unit_{t}']"],
    ),
    "a class of two methods": (
        "class K{n}({b}):",
        ["def m{t}(self, dose):", "    return dose.store.lookup({t})", "def n{t}(self, dose):",
         "    return dose.store.count({t})"],
    ),
    "a class of a docstring and a method": (
        "class K{n}({b}):",
        ['"""Handles {t}."""', "def m{t}(self, dose):", "    return dose.store.lookup({t})"],
    ),
    "a class of a method under a decorator others share": (
        "class K{n}({b}):",
        ["@staticmethod", "def m{t}(dose):", "    return dose.store.lookup({t})"],
    ),
    "a class of two methods, a blank line between": (
        "class K{n}({b}):",
        ["def m{t}(self, dose):", "    return dose.store.lookup({t})", "",
         "def n{t}(self, dose):", "    return dose.store.count({t})"],
    ),
    # Two whose code is fewer than 20 letters and digits (`MOVED_CHARACTERS`) however they are
    # named, moved whole or by their body, and whose body holds no tag: every definition of the
    # shape holds the same body, so that definitions of different identity share one, where a
    # rule that decides by the body can be wrong (the ninth re-check's finding 1).
    "a function that returns None": ("def r{n}(x{h}):", ["return None"]),
    "a function that does nothing": ("def p{n}(x{h}):", ["pass"]),
}  # fmt: skip
# The shapes under the least size: each definition of them is new code, wherever it lands.
SHORT = ("a function that returns None", "a function that does nothing")
# The definitions each shape's body holds, each by its first and last line of the body (counted
# from 0): a method, decorators and all, or a nested class.
HOLDS = {
    "a function that returns None": [],
    "a function that does nothing": [],
    "a function": [],
    "a class of one method": [(0, 2)],
    "a class of one decorated method": [(0, 3)],
    "a class of one nested class": [(0, 2)],
    "a class of two methods": [(0, 1), (2, 3)],
    "a class of a docstring and a method": [(1, 2)],
    "a class of a method under a decorator others share": [(0, 2)],
    "a class of two methods, a blank line between": [(0, 1), (3, 4)],
}
# What a change does with a definition it found: leaves it (kept: in its file, where the drawn
# order puts it); moves it to a file and a place drawn, as it is or with its header changed (a
# class given another base, a function another parameter) or its name; takes it out; or keeps it
# and writes its body again under a new name (copied).
FATES = (
    "kept", "moved", "moved, its header changed", "renamed", "removed", "copied",
)  # fmt: skip
SITS = ("the module", "an if")
# A definition the change found: its shape, where it sits, its file, its fate, the file and the
# place its fate takes it to (or its copy's), and where among that file's definitions it lands.
FOUND = st.tuples(
    st.sampled_from(list(DEFINITIONS)), st.sampled_from(SITS), st.sampled_from(DRAWN_FILES[:3]),
    st.sampled_from(FATES), st.sampled_from(DRAWN_FILES[:3]), st.sampled_from(SITS),
    st.integers(0, 9),
)  # fmt: skip
# A definition the change writes from nowhere: its shape, where it sits, its file, where it lands,
# and whether it is written as a twin of a definition the change found (by its place among them,
# taken modulo their number): that one's shape and body under a new name, so that a definition
# written from nowhere holds a body the change may take out under another name.
WRITTEN = st.tuples(
    st.sampled_from(list(DEFINITIONS)), st.sampled_from(SITS), st.sampled_from(DRAWN_FILES[:3]),
    st.integers(0, 9), st.one_of(st.none(), st.integers(0, 4)),
)  # fmt: skip


def drawn_definition(shape: str, name: int, tag: int, changed: bool, sits: str) -> list[str]:
    """A definition's lines as a module holds them: its header, with its name and, where it
    changed, its other base or parameter; its body, of its tag; under `if FLAG:` where it sits
    there."""
    header, body = DEFINITIONS[shape]
    head = header.format(
        n=name, h=", strict=False" if changed else "", b=("Other", "Base")[not changed]
    )
    lines = [head, *(f"    {line.format(t=tag)}" if line else "" for line in body)]
    return (
        ["if FLAG:", *(f"    {line}" if line else "" for line in lines)]
        if sits == "an if"
        else lines
    )


# A definition a drawn change leaves: its file, every line of it, why the oracle says what it
# says, the file it was in, and the moves the record gives it: for each, the lines it excuses, and
# the lines of the definition it is of, now and before (which say whether it is in place).
Landed = tuple[str, set[int], str, str | None, list[tuple[set[int], set[int], set[int]]]]


def drawn_change(
    found: list[tuple[str, str, str, str, str, str, int]],
    written: list[tuple[str, str, str, int, int | None]],
) -> tuple[dict[str, str], dict[str, str], list[Landed]]:
    """A drawn change's files before and after it, and what the move rule is to do with each
    line of each definition it leaves (the oracle): its lines, by their file and number, why, and
    the moves the record gives it, each with the lines it was, which `excused` holds to the hunks.
    A definition is known by what the draw made it (its identity: found, and its fate, or written
    from nowhere), not by the rule's reading of its code; the oracle, as the rule's record gives
    it:

    - **of a shape under the least size** (`SHORT`: fewer than 20 letters and digits of code
      however it is named, a body no tag tells from another's): none of its lines is excused,
      whatever it was, moved as it was or written from nowhere with a body the change takes out
      under another name (the ninth re-check's finding 1);
    - **written from nowhere** (no definition before held its body): none of its lines is
      excused, nor of one written as a copy, or as one of several copies, of a body the change
      also keeps or writes elsewhere (taken out of one, or none, and written in more);
    - **written from nowhere as a twin** of a definition the change takes out, its body under a
      new name, where no other holds that body: the record's stated limit takes it as moved under a
      header that changed (code of 20 letters and digits or more, deleted and written under
      another name, however it came to be written), as below;
    - otherwise it was the one definition before that held its body, and **under a block it did
      not sit in** (moved from the module's top under an `if`), none of its lines is excused;
    - **moved as it was** (its header too, wherever it lands, kept in its file included), each
      of its lines the diff adds is excused;
    - **moved under a header that changed** (another base, parameter or name): each line of its
      body the diff adds is excused, and its header's line, which the diff adds, is not;
    - and each definition it holds (a method, a nested class) is moved as it was, itself;
    - but of these moves, one of a definition **in place** (one hunk of the diff takes a line of
      what it was out and writes a line of it in: moved in its file under an `if`, or out of one,
      where it stood, or its header rewritten there) is none (`excused`), and the record says so
      of each definition, so a class the diff cuts can be in place and a method of it not."""
    before: dict[str, list[tuple[int, list[str]]]] = {}
    after: dict[str, list[tuple[tuple[int, int], tuple[str, int, int, bool, str]]]] = {}
    fresh = iter(range(100, 200))
    for tag, (shape, sits, file, fate, to, lands, at) in enumerate(found):
        before.setdefault(file, []).append((tag, drawn_definition(shape, tag, tag, False, sits)))
        placed = {
            "kept": [(file, sits, tag, False)],
            "moved": [(to, lands, tag, False)],
            "moved, its header changed": [(to, lands, tag, True)],
            "renamed": [(to, lands, -1, False)],
            "removed": [],
            "copied": [(file, sits, tag, False), (to, lands, -1, False)],
        }[fate]
        for where, place, name, changed in placed:
            name = next(fresh) if name < 0 else name  # a new name
            after.setdefault(where, []).append(((at, name), (shape, name, tag, changed, place)))
    twins = set()  # the names of definitions written from nowhere as twins of found ones
    for shape, sits, file, at, twin in written:
        name = tag = next(fresh)
        if twin is not None:  # a found definition's shape and body, under a new name
            tag = twin % len(found)
            shape = found[tag][0]
            twins.add(name)
        after.setdefault(file, []).append(((at, name), (shape, name, tag, False, sits)))
    sat = {tag: sits for tag, (_, sits, *_) in enumerate(found)}
    held = Counter((shape, tag) for items in after.values() for _, (shape, _, tag, *_) in items)
    was, now, header_was = {}, {}, {}
    for path, defined in before.items():
        text = ["X = 1"]
        for tag, lines in defined:  # each after two blank lines, its header under its `if`
            header_was[tag] = (f"src/mendari/{path}", len(text) + 3 + (lines[0] == "if FLAG:"))
            text += ["", "", *lines]
        was[f"src/mendari/{path}"] = "\n".join(text) + "\n"
    oracle: list[Landed] = []
    for path, items in after.items():
        text = ["X = 1"]
        for _, (shape, name, tag, changed, place) in sorted(items):
            lines = drawn_definition(shape, name, tag, changed, place)
            first = len(text) + 3 + (place == "an if")  # its header's line, as above
            text += ["", "", *lines]
            span, path_ = set(range(first, len(text) + 1)), f"src/mendari/{path}"
            if shape in SHORT:
                oracle.append((path_, span, "under the least size: new code", None, []))
                continue
            if tag >= 100 or held[(shape, tag)] > 1:
                oracle.append((path_, span, "written from nowhere, or copied", None, []))
                continue
            old_path, old_first = header_was[tag]
            old_span = set(range(old_first, old_first + len(span)))
            moved = []  # what it holds, each a definition moved as it was
            for top, end in HOLDS[shape]:
                inner = set(range(first + 1 + top, first + 2 + end))
                moved.append((inner, inner, set(range(old_first + 1 + top, old_first + 2 + end))))
            if sat[tag] == "the module" and place == "an if":
                oracle.append((path_, span, "moved under a block it did not sit in", None, []))
            elif name == tag and not changed:
                whole = (span, span, old_span)
                oracle.append((path_, span, "moved as it was", old_path, [whole, *moved]))
            else:
                body = (span - {first}, span, old_span)
                why = "moved under a header that changed"
                if name in twins:
                    why = "written from nowhere, its body one taken out: moved (the stated limit)"
                oracle.append((path_, span, why, old_path, [body, *moved]))
        now[f"src/mendari/{path}"] = "\n".join(text) + "\n"
    return was, now, oracle


def test_the_shapes_the_oracle_takes_as_under_the_least_size_are_and_no_other_is() -> None:
    """The oracle takes every definition of a `SHORT` shape as new code, and any other as the
    record gives its move: so each `SHORT` one holds fewer than 20 letters and digits of code
    however the draw names it (a name of one digit or three) and whatever it shares, its whole
    definition or its body alone, and each other shape 20 or more, its body alone too. Counted
    here from the drawn text, a docstring's line aside, not by the rule's own count."""

    def letters(lines: list[str]) -> int:
        return sum(c.isalnum() for line in lines if '"""' not in line for c in line)

    for shape in DEFINITIONS:
        for name in (0, 199):
            for changed in (False, True):
                lines = drawn_definition(shape, name, name, changed, "the module")
                whole = letters(lines) if not changed else None  # moved whole: unchanged
                body = letters(lines[1:])
                if shape in SHORT:
                    assert (whole or 0) < 20 and body < 20, (shape, name, changed)
                else:
                    assert (whole or 20) >= 20 and body >= 20, (shape, name, changed)


def excused(hunks: list[Any], landed: Landed) -> set[int]:
    """The lines of a definition a drawn change leaves that the record excuses: those of each
    move it gives the definition, but a move re-indented in place, one hunk of the diff taking a
    line of what it was out and writing a line of it in."""
    path, _, _, old_path, moved = landed
    found: set[int] = set()
    for lines, now, was in moved:
        in_place = any(
            hunk.path == path
            and hunk.old_path == old_path
            and now & {number for number, _ in hunk.added}
            and was & {number for number, _ in hunk.removed}
            for hunk in hunks
        )
        found |= set() if in_place else lines
    return found


# CI's draws at this test's source, measured with `CI=true` on 2026-12-04 (the tenth fix round's
# `f2/power_ci_verdict.py`, which runs this test with another rule for the drawn changes): 2,000
# changes, none with a wrong verdict under this rule; under each of the rules of eb5628d5 and of
# b89c0fff, the eighth re-check's tried fix of it, and the same rule with moves found by runs in
# any order, the first at draw 7: a function under the least size moved with the `if` around it,
# taken as moved (eb5628d5 held no floor; the others counted theirs on a run of lines, the `if`'s
# line with it). No part of the source the seed is drawn from, as above.
# Under the checks' threat model (scripts/check_coverage.py's docstring), an honest change that
# gets a wrong verdict here is in scope, a defect to fix; a change crafted on purpose to evade it
# is not, and is a matter for code review. A comment, so that it changes no draw.
@settings(max_examples=2000, deadline=None)
@given(found=st.lists(FOUND, min_size=1, max_size=5), written=st.lists(WRITTEN, max_size=2))
# The eighth re-check's finding 1: a class whose body is one method, moved to another module and
# given another base, its two moves the same lines; and what the tenth fix round found: two
# definitions moved together, their order swapped, and a definition the diff cut where it aligned
# a line of it with another's.
@example(
    found=[
        (
            "a class of one method",
            "the module",
            "a.py",
            "moved, its header changed",
            "b.py",
            "the module",
            0,
        )
    ],
    written=[],
)
@example(
    found=[
        ("a function", "the module", "a.py", "moved", "b.py", "the module", 1),
        ("a function", "the module", "a.py", "moved", "b.py", "the module", 0),
    ],
    written=[],
)
@example(  # and a class moved into a file whose class of a decorator they share moved out
    found=[
        ("a class of a method under a decorator others share", "the module", "a.py", "moved",
         "b.py", "the module", 0),
        ("a class of a method under a decorator others share", "the module", "c.py", "moved",
         "a.py", "the module", 0),
    ],
    written=[],
)  # fmt: skip
# The ninth re-check's finding 1: a function written from nowhere whose one statement, a `return
# None`, is the body of one the change takes out under another name, and a function that does
# nothing moved as it was, each under the least size; and the stated limit, a twin of a longer one.
@example(
    found=[
        ("a function that returns None", "the module", "a.py", "removed", "a.py", "the module", 0)
    ],
    written=[("a function that returns None", "the module", "b.py", 0, None)],
)
@example(
    found=[
        ("a function that does nothing", "the module", "a.py", "moved", "b.py", "the module", 0)
    ],
    written=[],
)
@example(
    found=[("a function", "the module", "a.py", "removed", "a.py", "the module", 0)],
    written=[("a function", "the module", "b.py", 0, 0)],
)
def test_the_move_rule_s_verdict_is_the_one_its_record_gives(
    found: list[tuple[str, str, str, str, str, str, int]],
    written: list[tuple[str, str, str, int, int | None]],
) -> None:
    """The move rule's verdict is right, not only the same in every order (the eighth re-check's
    finding 1: two moves of the same lines dropped each other, so an honest move counted as new
    code, and the property above, which holds that no order changes a verdict, could not see it).
    A change is drawn from definitions of ten shapes, at a module's top or under an `if`, in three
    files: each kept, moved, moved under a header that changed or under a new name, taken out, or
    copied, and new ones written, some as twins of found ones (their body under a new name); two
    shapes share a line with others (a decorator, a blank line), so that the diff may align it
    with another's and cut a definition (the tenth fix round); and two are under the least size,
    a `return None` and a `pass`, whose bodies hold no tag, so that definitions of different
    identity share a body, where a rule that decides by the body can be wrong (the ninth
    re-check's finding 1: the domain held none, since every body held its own definition's tag).
    Its files are read by a diff (`hunks_between`), and what the rule excuses is held to what its
    record says (`drawn_change`, the oracle, which knows each definition by what the draw made
    it): a definition moved as it was, every line the diff adds; one moved under a header that
    changed, every line of its body, and not its header's; one under the least size, written from
    nowhere, copied, moved under a block it did not sit in, or in place (re-indented, or its header
    rewritten, where it stood), none, each definition a class holds judged as itself; and one
    written from nowhere as the twin of one the change takes out, as the record's stated limit
    gives it, moved. The explicit examples hold the six known cases in every run. What the draws
    find:

    - **On CI** (Hypothesis's `ci` profile: `derandomize`), one fixed set of changes, seeded from
      this test's source, the same until any of it changes; what it finds at this source,
      measured with `CI=true`, is in the comment above the test, no part of that source.
    - **In random local runs**, measured on 2026-12-04 in this domain, twenty seeds of 2,000
      draws: a wrong verdict of the rule of eb5628d5, which held no least size, came first after 6
      to 177 draws (a definition under it taken as moved); of the rule of b89c0fff, after 3 to 80;
      of the eighth re-check's tried fix of it, after 15 to 154; of the same rule with moves found
      by runs in any order, as the tenth fix round first had it, after 23 to 305; each in every
      seed; and none of this rule's in 100,000 (twenty seeds of 5,000)."""
    was, now, oracle = drawn_change(found, written)
    for source in (*was.values(), *now.values()):
        compile(source, "m.py", "exec")
    hunks = hunks_between(was, now)
    left = check.lines_left(hunks, check.moves(hunks, now.get, was.get))
    added: dict[str, set[int]] = {}
    for hunk in hunks:
        if hunk.path is not None:
            added.setdefault(hunk.path, set()).update(number for number, _ in hunk.added)
    for landed in oracle:
        path, lines, why, _, _ = landed
        written_now = lines & added.get(path, set())
        unexcused = written_now & left.get(path, set())
        assert unexcused == written_now - excused(hunks, landed), (path, sorted(lines), why)


def a_move(path: str, first: int, last: int, whole: bool = True, old: int = 1) -> Any:
    """A move a change found to `src/mendari/<path>`, from `src/mendari/old.py` at line `old`."""
    return check.Move(
        f"src/mendari/{path}", first, last, "src/mendari/old.py", old, old + last - first, whole
    )


# Each way two moves a change found can relate, with the rule `_said_once` gives it: the moves,
# and those said (the eighth re-check's finding 1: two of the same lines each dropped the other).
RELATED = {
    "the same lines: one said, the whole one first": (
        [a_move("a.py", 5, 7, whole=False), a_move("a.py", 5, 7)],
        [a_move("a.py", 5, 7)],
    ),
    "the same lines, alike whole: the one from the first file and line": (
        [a_move("a.py", 5, 7, old=9), a_move("a.py", 5, 7, old=3)],
        [a_move("a.py", 5, 7, old=3)],
    ),
    "one strictly inside the other: part of it, the other said": (
        [a_move("a.py", 4, 6), a_move("a.py", 2, 9, whole=False)],
        [a_move("a.py", 2, 9, whole=False)],
    ),
    "one strictly inside the other from its first line: the other said": (
        [a_move("a.py", 2, 6), a_move("a.py", 2, 9)],
        [a_move("a.py", 2, 9)],
    ),
    "partly over each other: each said": (
        [a_move("a.py", 4, 9), a_move("a.py", 2, 6)],
        [a_move("a.py", 2, 6), a_move("a.py", 4, 9)],
    ),
    "apart: each said": (
        [a_move("a.py", 6, 9), a_move("a.py", 2, 4)],
        [a_move("a.py", 2, 4), a_move("a.py", 6, 9)],
    ),
    "the same lines of two files, which are apart: each said": (
        [a_move("b.py", 2, 4), a_move("a.py", 2, 4)],
        [a_move("a.py", 2, 4), a_move("b.py", 2, 4)],
    ),
}


@pytest.mark.parametrize("case", list(RELATED))
def test_two_moves_are_said_by_how_they_relate_and_every_line_of_each_is_excused(
    case: str,
) -> None:
    """How two moves of a change relate decides which is said, in every order they are found:
    the same lines, one (the whole one, then the one from the first file and line); one strictly
    inside the other, the other; partly over each other (no change makes such two today:
    definitions nest), or apart, each. Which are said excuses no line more or less than every
    move found does."""
    found, said = RELATED[case]
    for order in itertools.permutations(found):
        assert check._said_once(order) == said
    hunk = check.Hunk("src/mendari/a.py", None, [], [(n, "x") for n in range(1, 12)])
    other = check.Hunk("src/mendari/b.py", None, [], [(n, "x") for n in range(1, 12)])
    assert check.lines_left([hunk, other], said) == check.lines_left([hunk, other], found)


# Under the checks' threat model (scripts/check_coverage.py's docstring), an honest change that
# gets a wrong verdict here is in scope, a defect to fix; a change crafted on purpose to evade it
# is not, and is a matter for code review. A comment, so that it changes no draw.
@settings(max_examples=300, deadline=None)
@given(
    found=st.lists(
        st.builds(
            lambda path, first, size, whole, old: a_move(path, first, first + size, whole, old),
            st.sampled_from(["a.py", "b.py"]),
            st.integers(1, 20),
            st.integers(0, 8),
            st.booleans(),
            st.integers(1, 30),
        ),
        max_size=8,
    ),
    data=st.data(),
)
def test_what_is_said_of_any_moves_holds_each_and_is_bound_to_no_order(
    found: list[Any], data: Any
) -> None:
    """Of any moves, those said hold each move found (so every line found is excused), none said
    holds another, and no order of the moves found changes what is said."""
    said = check._said_once(found)
    assert check._said_once(data.draw(st.permutations(found))) == said

    def holds(outer: Any, inner: Any) -> bool:
        return outer.path == inner.path and outer.first <= inner.first <= inner.last <= outer.last

    assert all(any(holds(each, move) for each in said) for move in found)
    assert not [(a, b) for a in said for b in said if a != b and holds(a, b)]


def test_a_verdict_bound_to_the_order_or_the_names_of_the_files_ends_the_check_in_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The eighth re-check's finding 2: on CI, Hypothesis loads its `ci` profile, so the property
    test of order and naming above draws one fixed set of changes in every run. So the check
    decides every change it reads twice (`decided_twice`): in git's order of the diff's files,
    and in the reverse, each file named so that the names sort the other way. A rule bound to the
    order, here one that pairs a body with the first definition taken out that holds it (as the
    rule of afbafa40 took the first pair), gives a body taken out of two files and written in a
    third two verdicts, and the check ends in words, exit status 2. The rule as it is gives one."""
    git = git_in(tmp_path)
    package = tmp_path / "src" / "mendari"
    package.mkdir(parents=True)
    (package / "a.py").write_text(RATE)
    (package / "b.py").write_text(RATE.replace("to_rate", "per_hour"))
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD"))
    (package / "a.py").write_text("X = 1\n")
    (package / "b.py").write_text("Y = 2\n")
    (package / "c.py").write_text(RATE.replace("to_rate", "hourly"))
    git("add", ".")
    git("commit", "-q", "-m", "the body of two, given to a third")
    monkeypatch.setattr(check, "ROOT", tmp_path)
    measured = {f"src/mendari/{name}": file([1, 2, 3, 4], []) for name in ("a.py", "b.py")}
    measured["src/mendari/c.py"] = file([1, 2, 3, 4], [])
    (tmp_path / "report.json").write_text(json.dumps(report(measured)))
    floors = {"total": {"lines": 0.0, "branches": 0.0}, "mendari": {"lines": 0.0, "branches": 0.0}}
    baseline(floors, complete=[]).write(tmp_path / "floors.json")
    arguments = [
        *("--report", str(tmp_path / "report.json"), "--baseline", str(tmp_path / "floors.json")),
        *("--base", "origin/main", "--pull-request"),
    ]
    assert check.main(arguments) == 0  # taken out of two, written in one: no move, all of it ran
    assert "two verdicts" not in capsys.readouterr().err

    def first_taken(suite: Any, wrote: Any, took: Any) -> Any:
        taken = [(path, held) for path, held in took if held.inner == suite.inner]
        return taken[0] if taken else None

    monkeypatch.setattr(check, "_paired", first_taken)
    assert check.main(arguments) == 2
    said = " ".join(capsys.readouterr().err.split())
    assert said.startswith(
        "check_coverage: the move rule gave this change two verdicts, one in git's order of the "
        "diff's files and another in the reverse with the files named otherwise"
    ), said
    assert "`src/mendari/c.py` lines 2-4, a body moved under a header that changed" in said


def test_a_line_of_code_that_looks_like_a_header_is_read_as_code() -> None:
    """A hunk is read by its counts: an added line `++ x` (two unary pluses) is code, not the
    header of another file."""
    diff = diff_of((POLICY, 3, ["-- x"], 3, ["++ x", "+++ y"]))
    assert check.changed_lines(diff, NO_SOURCE.get, NO_SOURCE.get) == {POLICY: {3, 4}}
    with pytest.raises(ValueError, match="a hunk git did not write"):
        check.hunks_of(diff_of((POLICY, 3, [], 3, ["x"])).replace("+x", "x"))


def test_a_function_moved_into_a_new_module_with_git_changes_nothing(tmp_path: Path) -> None:
    """The same, from git itself: a function moved from one module to a new one, and the import
    that now finds it there, is one changed line (and the blank lines after it, which no
    statement holds)."""

    git = git_in(tmp_path)

    package = tmp_path / "src" / "mendari"
    package.mkdir(parents=True)
    kept = ["LIMIT = 3", "", "", "def kept(x: int) -> int:", "    return x + LIMIT"]
    (package / "big.py").write_text("\n".join([*kept, "", "", *FUNCTION]) + "\n")
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-q", "-m", "one module")
    base = git("rev-parse", "HEAD").strip()
    (package / "big.py").write_text("\n".join(kept) + "\n")
    split = ["from mendari.big import LIMIT", "", "", *FUNCTION]
    (package / "small.py").write_text("\n".join(split) + "\n")
    git("add", ".")
    git("commit", "-q", "-m", "a function moved")
    diff = git(*check.diff_arguments(base))  # as the script asks git for a change

    def after(path: str) -> str | None:
        return (tmp_path / path).read_text() if (tmp_path / path).is_file() else None

    def before(path: str) -> str | None:
        shown = subprocess.run(
            ["git", "show", f"{base}:{path}"], cwd=tmp_path, capture_output=True, text=True
        )
        return shown.stdout if shown.returncode == 0 else None

    assert check.changed_lines(diff, after, before) == {"src/mendari/small.py": {1, 2, 3}}


# -- what git writes of a change, as the script asks for it ----------------------------------------

UNRUN = "def parse(text):\n    if text:\n        return float(text)\n    return None\n"
NUMBERED = "".join(f"x{n} = {n}\n" for n in range(1, 21))
# Eight functions each of two modules, of names apart, so that git reads each renamed with them
# as renamed (`-M`: at least half of it the same).
UNITS_A = "".join(f"\n\ndef a_{n}(value):\n    return value * {n} + 1\n" for n in range(1, 9))
UNITS_B = "".join(f"\n\ndef b_{n}(value):\n    return value * {n} + 2\n" for n in range(1, 9))


def made(
    folder: Path,
    before: dict[str, str],
    after: dict[str, str],
    settings: dict[str, str] | None = None,
) -> dict[str, set[int]]:
    """The lines a change touched (`changed_lines`), made for real in a new repository at
    `folder` from the package's files `before` to those `after` (a name may hold a `/`; a file
    left out of `after` is deleted; `.gitattributes`, at the repository's root, is the
    repository's own), read as the script reads a pull request's: git's diff as
    `diff_arguments` asks for it, with `settings` in the repository's git configuration
    (`info/attributes`: that file's text)."""
    folder.mkdir(parents=True, exist_ok=True)
    git = git_in(folder)
    git("init", "-q", "-b", "main")

    def write(files: dict[str, str]) -> None:
        for name, source in files.items():
            path = folder / name if name == ".gitattributes" else folder / "src" / "mendari" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source.encode())

    write(before)
    git("add", "-A", ".")
    git("commit", "-q", "--allow-empty", "-m", "base")
    base = git("rev-parse", "HEAD")
    for name in set(before) - set(after):
        (folder / "src" / "mendari" / name).unlink()
    write(after)
    git("add", "-A", ".")
    git("commit", "-q", "-m", "the change")
    for key, value in (settings or {}).items():
        if key == "info/attributes":
            (folder / ".git" / "info").mkdir(exist_ok=True)
            (folder / ".git" / "info" / "attributes").write_text(value)
        else:
            git("config", key, value)

    def read(path: str) -> str | None:
        file = folder / path
        return file.read_text(encoding="utf-8") if file.is_file() else None

    def read_before(path: str) -> str | None:
        shown = subprocess.run(["git", "show", f"{base}:{path}"], cwd=folder, capture_output=True)
        return shown.stdout.decode() if shown.returncode == 0 else None

    return check.changed_lines(git(*check.diff_arguments(base)), read, read_before)


@pytest.mark.parametrize("name", ["dosé.py", "my rates.py", "naïve rates.py"])
def test_a_file_is_held_by_its_name_whatever_git_would_quote_or_end_with_a_tab(
    tmp_path: Path, name: str
) -> None:
    """The sixth re-check's finding 1: git quotes a path that holds a byte outside ASCII
    (`core.quotePath`, on by default), `+++ "b/src/mendari/dos\\303\\251.py"`, and the script held
    the change's lines under that quoted text, which is no file of the package: a module none of
    whose statements ran passed. A name with a space, git ends with a tab, and the change failed
    as "not measured". Each is now held by its name, and a module of it that nothing ran fails."""
    held = made(tmp_path, {}, {name: UNRUN})
    assert held == {f"src/mendari/{name}": {1, 2, 3, 4}}
    found = check.touched(
        {f"src/mendari/{name}": file([], [1, 2, 3, 4], [], [[2, 3], [2, 4]])}, held
    )
    assert check.judge_touched(found, baseline({}, complete=[])) == [
        "the lines this change touched: 0.00% run, under 90%"
    ]


# The change most cases below read: two lines of a module changed three apart, and a module added.
EDITED = NUMBERED.replace("x3 = 3", "x3 = 300").replace("x6 = 6", "x6 = 600")
CHANGE = (
    {"doses.py": NUMBERED},
    {"doses.py": EDITED, "rates.py": UNRUN},
    {"src/mendari/doses.py": {3, 6}, "src/mendari/rates.py": {1, 2, 3, 4}},
)
# Two functions, and two other modules in which git's default algorithm and another take other
# lines as added, and in which the indent heuristic slides a hunk.
B_TWICE = "def b():\n    return 2\n\n\ndef b():\n    return 2\n"
C_AND_B = "def c():\n    if x:\n        return 3\n    return 4\n\n\ndef b():\n    return 2\n"
ONES = "def b():\n    return 2\n\n\nx = 1\n\n\nx = 1\n"
# Each git setting that makes git write a change otherwise (the sixth re-check's finding 1, its
# siblings: a prefix of git's config, a name it quotes; and what this round found beside them),
# with the change it is tried on: the settings (`info/attributes`: the repository's own
# attributes file), the files before and after, and the lines the change touched as git's own
# defaults read it, which the script reads whatever the settings say. The last six were read
# rightly before: they are here so that the family is held in one place.
GIT_SETTINGS = {
    "the prefixes set (diff.srcPrefix, diff.dstPrefix)": (
        {"diff.srcPrefix": "x/", "diff.dstPrefix": "y/"},
        *CHANGE,
    ),
    "context between hunks three lines apart (diff.interHunkContext)": (
        {"diff.interHunkContext": "3"},
        *CHANGE,
    ),
    "every Python file without a diff (an attribute, -diff)": (
        {"info/attributes": "*.py -diff\n"},
        *CHANGE,
    ),
    "the same, by a .gitattributes the change itself brings": (
        {},
        CHANGE[0],
        {**CHANGE[1], ".gitattributes": "src/mendari/*.py -diff\n"},
        CHANGE[2],
    ),
    "every file a big one, which git does not diff (core.bigFileThreshold)": (
        {"core.bigFileThreshold": "10"},
        *CHANGE,
    ),
    "a text conversion, of a file's first line (diff.<driver>.textconv)": (
        {"info/attributes": "*.py diff=first\n", "diff.first.textconv": "head -n 1"},
        *CHANGE,
    ),
    "another algorithm, which takes other lines as added (diff.algorithm)": (
        {"diff.algorithm": "histogram"},
        {"twice.py": B_TWICE},
        {"twice.py": C_AND_B + "\n\n" + C_AND_B},
        {"src/mendari/twice.py": {1, 2, 3, 4, 5, 6, 11, 12, 13, 14, 15, 16}},
    ),
    "the indent heuristic off, which slides a hunk (diff.indentHeuristic)": (
        {"diff.indentHeuristic": "false"},
        {"ones.py": ONES},
        {"ones.py": ONES + "\n\nx = 1\n"},
        {"src/mendari/ones.py": {8, 9, 10}},
    ),
    "two files renamed with an edit, past the limit of renames (diff.renameLimit)": (
        {"diff.renameLimit": "1"},
        {"units_a.py": UNITS_A, "units_b.py": UNITS_B},
        {
            "scaled_a.py": UNITS_A.replace("* 3 + 1", "* 33 + 1"),
            "scaled_b.py": UNITS_B.replace("* 3 + 2", "* 33 + 2"),
        },
        {"src/mendari/scaled_a.py": {12}, "src/mendari/scaled_b.py": {12}},
    ),
    "no prefixes (diff.noprefix)": ({"diff.noprefix": "true"}, *CHANGE),
    "prefixes by what is compared (diff.mnemonicPrefix)": (
        {"diff.mnemonicPrefix": "true"},
        *CHANGE,
    ),
    "context (diff.context)": ({"diff.context": "5"}, *CHANGE),
    "renames off (diff.renames)": ({"diff.renames": "false"}, *CHANGE),
    "colour always (color.diff)": ({"color.diff": "always"}, *CHANGE),
    "an external diff (diff.external)": ({"diff.external": "echo"}, *CHANGE),
}


@pytest.mark.parametrize("setting", list(GIT_SETTINGS))
def test_a_change_is_read_alike_whatever_git_s_settings_say(tmp_path: Path, setting: str) -> None:
    """A machine's git settings, or the repository's attributes (a `.gitattributes` a pull request
    itself brings among them), make git write a change otherwise: the script asks for what it
    reads (`diff_arguments`), and reads the change as git's own defaults read it, whatever they
    say. Before, the prefixes set held no line of the change, an attribute or a big file's
    threshold none of a file's (git wrote "Binary files differ"), a text conversion others,
    context between hunks ended the check in a traceback, and another algorithm, the indent
    heuristic off or a limit of renames held other lines than CI's."""
    settings, before, after, held = GIT_SETTINGS[setting]
    assert made(tmp_path / "defaults", before, after) == held
    assert made(tmp_path / "set", before, after, settings) == held


def test_a_change_is_read_alike_whatever_git_s_environment_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """git's environment can change what it writes too: `GIT_DIFF_OPTS` overrides `--unified` on
    the command line (git's documented behaviour, and tried), and lines of context came back,
    which `hunks_of` refuses, so the check ended at exit status 2; `GIT_EXTERNAL_DIFF` would
    write another program's lines. The script's own `git_diff` reads the change as with neither."""
    before, after, held = CHANGE
    assert made(tmp_path / "defaults", before, after) == held
    git = git_in(tmp_path / "defaults")
    base = git("rev-parse", "HEAD~1")
    monkeypatch.setattr(check, "ROOT", tmp_path / "defaults")
    monkeypatch.setenv("GIT_DIFF_OPTS", "--unified=3")
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "echo")
    for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(variable, raising=False)  # a hook's, which names another repository
    read = (tmp_path / "defaults").joinpath
    assert check.changed_lines(check.git_diff(base), lambda p: read(p).read_text(), {}.get) == held


def test_a_path_git_still_quotes_or_writes_without_its_prefix_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With `core.quotePath` off, git still quotes a name that holds a quote, a backslash or a
    control character; read as it is written, its lines would be held under no file's name. It is
    refused, and so is a path without the prefix asked for, by `hunks_of`, naming it; the check
    then ends in words, exit status 2, not a traceback."""
    added = "\n@@ -0,0 +1 @@\n+x = 1"
    for header in ('+++ "b/src/mendari/a\\"b.py"', "+++ y/src/mendari/a.py"):
        with pytest.raises(ValueError, match="a path git wrote otherwise than `diff_arguments`"):
            check.hunks_of("--- /dev/null\n" + header + added)
    assert check.hunks_of("--- /dev/null\n+++ b/src/mendari/a b.py\t" + added)[0].path == (
        "src/mendari/a b.py"
    )
    git = git_in(tmp_path)
    (tmp_path / "src" / "mendari").mkdir(parents=True)
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "src" / "mendari" / 'quote"d.py').write_text(UNRUN)
    git("add", ".")
    git("commit", "-q", "-m", "a module whose name git quotes")
    measured = report({'src/mendari/quote"d.py': file([], [1, 2, 3, 4])})
    (tmp_path / "report.json").write_text(json.dumps(measured))
    baseline({"total": {"lines": 0.0}, "mendari": {"lines": 0.0}}, complete=[]).write(
        tmp_path / "floors.json"
    )
    monkeypatch.setattr(check, "ROOT", tmp_path)
    arguments = [
        "--report",
        str(tmp_path / "report.json"),
        "--baseline",
        str(tmp_path / "floors.json"),
    ]
    assert check.main([*arguments, "--base", base, "--pull-request"]) == 2
    said = capsys.readouterr().err
    assert said.startswith("check_coverage: the change cannot be read: a path git wrote otherwise")
    assert '"b/src/mendari/quote\\"d.py"' in said


def checked_for_real(
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    before: dict[str, bytes],
    after: dict[str, bytes],
) -> tuple[int, str]:
    """The check run as CI runs it on a pull request, on a change made for real in a new
    repository at `folder` from the package's files `before` (bytes) to those `after` (None:
    deleted), none of their statements run, floors of 0: its exit status, and what it wrote. git
    runs as the script runs it (`run_git`), never as the tests' own `git_in` (which reads git's
    output as text)."""
    folder.mkdir(parents=True)
    git = git_in(folder)
    git("init", "-q", "-b", "main")

    def write(files: dict[str, bytes]) -> None:
        for name, data in files.items():
            path = folder / "src" / "mendari" / name
            if data is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    write(before)
    git("add", "-A", ".")
    git("commit", "-q", "--allow-empty", "-m", "base")
    base = git("rev-parse", "HEAD")
    write(after)
    git("add", "-A", ".")
    git("commit", "-q", "-m", "the change")
    files = {}
    for path in sorted((folder / "src" / "mendari").rglob("*.py")):
        data = path.read_bytes().removeprefix(b"\xef\xbb\xbf")
        source = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").decode()
        counted = counted_as_coverage_does(source)
        unrun = counted["executed_lines"] + counted["missing_lines"]
        files[path.relative_to(folder).as_posix()] = file([], unrun)
    (folder / "report.json").write_text(json.dumps(report(files)))
    floors = {"total": {"lines": 0.0, "branches": 0.0}, "mendari": {"lines": 0.0, "branches": 0.0}}
    baseline(floors, complete=[]).write(folder / "floors.json")
    monkeypatch.setattr(check, "ROOT", folder)
    capsys.readouterr()
    status = check.main(
        [
            *("--report", str(folder / "report.json"), "--baseline", str(folder / "floors.json")),
            *("--base", base, "--pull-request"),
        ]
    )
    out = capsys.readouterr()
    return status, out.out + out.err


TWO_FUNCTIONS = UNRUN.replace("def parse", "def added(x):\n    return x\n\n\ndef parse")
# A carriage return that ends a line to Python and not to git, in a change: the module, a function
# added to a module of them, and an edit to a module that holds one on a line the edit leaves (the
# seventh re-check's finding 2, and its family); and the control, carriage returns before each
# newline, which both read alike. The files before, after, and what the check says.
CARRIAGE_RETURNS = {
    "a module of carriage returns, added": (
        {},
        {"doses.py": TWO_FUNCTIONS.replace("\n", "\r").encode()},
        "a carriage return that ends a line to Python and not to git",
    ),
    "a function added to a module of carriage returns": (
        {"doses.py": UNRUN.replace("\n", "\r").encode()},
        {"doses.py": TWO_FUNCTIONS.replace("\n", "\r").encode()},
        "a carriage return that ends a line to Python and not to git",
    ),
    "a line edited in a module that holds one on another line": (
        {"doses.py": b"LIMIT = 3\rLOW = 1\n" + NUMBERED.encode()},
        {"doses.py": b"LIMIT = 3\rLOW = 1\n" + NUMBERED.replace("x5 = 5", "x5 = 50").encode()},
        "line 1 to git holds a carriage return that ends a line to Python and not to git",
    ),
    "control: a module of carriage returns before each newline, none of it run": (
        {},
        {"doses.py": TWO_FUNCTIONS.replace("\n", "\r\n").encode()},
        "the lines this change touched: 0.00% run, under 90%",
    ),
}


@pytest.mark.parametrize("case", list(CARRIAGE_RETURNS))
def test_a_carriage_return_that_ends_a_line_to_python_and_not_to_git_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    """The seventh re-check's finding 2: git ends a line at a newline only, Python (and coverage.py)
    at a carriage return too. git's output was read as text, whose universal newlines made a
    newline of each carriage return, and `hunks_of` counted lines by git's header: a module whose
    lines ended in carriage returns alone was one line to git, and the check read none of it and
    passed it unrun. git's output is read as bytes; a carriage return no newline follows is
    refused where git writes one and in each file the check reads (`source_text`), in words, exit
    status 2; one before a newline is read as both read it."""
    before, after, said = CARRIAGE_RETURNS[case]
    status, text = checked_for_real(tmp_path / "repo", monkeypatch, capsys, before, after)
    assert said in text, text
    assert status == (1 if case.startswith("control") else 2), text
    assert "Traceback" not in text


def test_a_line_git_does_not_write_between_hunks_is_refused() -> None:
    """`hunks_of` read the lines it knew and passed over any other between hunks without a word
    (the seventh re-check's finding 2: its docstring said what git did not write as asked is
    refused). Each line between hunks is now one git writes of a file, or the read is refused; so
    is `\\ No newline at end of file` before any hunk, and a symlink's or a submodule's mode, which
    is no file of code. git's own lines of a file are read."""
    hunk = "@@ -0,0 +1 @@\n+x = 1\n"
    header = "--- /dev/null\n+++ b/src/mendari/a.py\n"
    read = (
        "diff --git a/src/mendari/a.py b/src/mendari/a.py\nnew file mode 100644\n"
        "index 0000000..1f2a3b4\n" + header + hunk + "\\ No newline at end of file\n"
        "diff --git a/src/mendari/b.py b/src/mendari/c.py\nold mode 100644\nnew mode 100755\n"
        "similarity index 90%\nrename from src/mendari/b.py\nrename to src/mendari/c.py\n"
        "index 83db48f..bf269f4\n--- a/src/mendari/b.py\n+++ b/src/mendari/c.py\n"
        "@@ -1 +1 @@\n-y = 1\n+y = 2\n"
    )
    assert [(h.old_path, h.path) for h in check.hunks_of(read)] == [
        (None, "src/mendari/a.py"),
        ("src/mendari/b.py", "src/mendari/c.py"),
    ]
    for refused in (
        "Binary files a/src/mendari/a.py and b/src/mendari/a.py differ\n",
        "stray text\n",
        "\n\n",
        "\\ No newline at end of file\n",
        "copy from src/mendari/b.py\n",
        "new file mode 120000\n",
        "index 0000000..1f2a3b4 160000\n",
        "deleted file mode 120000\n",
    ):
        with pytest.raises(ValueError, match=r"not write as asked|symlink or a submodule"):
            check.hunks_of(
                "diff --git a/src/mendari/a.py b/src/mendari/a.py\n" + refused + header + hunk
            )


def test_a_module_that_begins_with_a_byte_order_mark_is_refused_in_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The seventh re-check's finding 9: Python reads a module that begins with a byte order mark,
    and coverage.py's parser does not, so the check ended in a traceback, exit status 1, where its
    docstring says 2 for what cannot be read. It is refused in words, exit status 2, whether the
    change touches the module or not, and the docstring says so (`ruff format` takes the mark out,
    so CI's lint fails first)."""
    marked = b"\xef\xbb\xbf" + UNRUN.encode()
    status, text = checked_for_real(tmp_path / "added", monkeypatch, capsys, {}, {"m.py": marked})
    assert status == 2 and "Traceback" not in text, text
    assert "the change cannot be read: `src/mendari/m.py` begins with a byte order mark" in text
    status, text = checked_for_real(
        tmp_path / "left", monkeypatch, capsys, {"m.py": marked}, {"other.py": b"X = 1\n"}
    )
    assert status == 2 and "Traceback" not in text, text
    assert "the checkout cannot be read: `src/mendari/m.py` begins with a byte order mark" in text
    said = " ".join(check.__doc__.split())
    assert "a file of the package that begins with a byte order mark" in said


def test_git_runs_in_an_environment_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seventh re-check's finding 4: git ran with this machine's environment but one variable
    of it, and `GIT_LITERAL_PATHSPECS` or `GIT_NOGLOB_PATHSPECS` made it read the package's
    pathspecs as names and write no change, so a module none of whose lines ran passed. Every git
    command of the script now runs in an environment built from nothing (`git_environment`):
    `PATH`, a UTF-8 locale, and no configuration but the repository's own and the `-c` flags. Each
    variable here changed what git wrote, or would have; none reaches it."""
    before, after, held = CHANGE
    repo = tmp_path / "repo"
    assert made(repo, before, after) == held
    git = git_in(repo)
    base = git("rev-parse", "HEAD~1")
    other = tmp_path / "other"  # another repository, which `GIT_DIR` would name
    assert made(other, {"x.py": "X = 1\n"}, {"x.py": "X = 2\n"}) == {"src/mendari/x.py": {1}}
    home = tmp_path / "home"  # a user's settings: no prefixes, and every Python file binary
    (home / ".config" / "git").mkdir(parents=True)
    (home / ".gitconfig").write_text("[diff]\n\tnoprefix = true\n\tcontext = 5\n")
    (home / ".config" / "git" / "attributes").write_text("*.py -diff\n")
    for variable, value in {
        "GIT_LITERAL_PATHSPECS": "1",
        "GIT_NOGLOB_PATHSPECS": "1",
        "GIT_ICASE_PATHSPECS": "1",
        "GIT_DIFF_OPTS": "--unified=3",
        "GIT_EXTERNAL_DIFF": "echo",
        "GIT_CONFIG_PARAMETERS": "'diff.noprefix'='true'",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "diff.srcPrefix",
        "GIT_CONFIG_VALUE_0": "x/",
        "GIT_DIR": str(other / ".git"),
        "GIT_WORK_TREE": str(other),
        "GIT_INDEX_FILE": str(other / ".git" / "index"),
        "GIT_ATTR_SOURCE": "HEAD~1",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "LANGUAGE": "de",
    }.items():
        monkeypatch.setenv(variable, value)
    monkeypatch.setattr(check, "ROOT", repo)
    read = repo.joinpath
    assert check.merge_base_of("HEAD~1") == base
    assert check.shown(base, "src/mendari/doses.py") == NUMBERED
    assert check.changed_lines(check.git_diff(base), lambda p: read(p).read_text(), {}.get) == held
    assert check.git_environment() == {
        "PATH": os.environ["PATH"],
        "LC_ALL": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
    }


def test_paths_are_compared_in_nfc_and_a_file_the_checkout_lacks_is_refused(
    tmp_path: Path,
) -> None:
    """The seventh re-check's finding 4, its other half: on macOS git holds a name in Unicode's
    composed form (`core.precomposeUnicode`), and the disk, so coverage.py, may give it decomposed:
    `dosé.py` so named failed as "coverage did not measure it", which it did. The report's paths,
    git's and the disk's are each compared in NFC. A file the report holds that the checkout does
    not (a report of another tree, or a name the disk holds otherwise on a filesystem that tells
    the two apart) is refused in words, where `unreachable` passed over it."""
    composed = "src/mendari/dosé.py"
    decomposed = unicodedata.normalize("NFD", composed)
    assert composed != decomposed
    assert list(check.files_of(report({decomposed: file([1], [])}))) == [composed]
    added = "--- /dev/null\n+++ b/" + decomposed + "\n@@ -0,0 +1 @@\n+X = 1\n"
    assert check.hunks_of(added)[0].path == composed
    (tmp_path / "src" / "mendari").mkdir(parents=True)
    (tmp_path / decomposed).write_text("X = 1\n")
    on_disk = {
        f"src/mendari/{path.name}"
        for path in (tmp_path / "src" / "mendari").iterdir()
    }  # fmt: skip
    measured = {path: file([1], []) for path in on_disk}
    assert check.unmeasured(check.files_of(report(measured)), root=tmp_path) == []
    with pytest.raises(ValueError, match="the report holds it, and the checkout holds no such"):
        check.unreachable({"src/mendari/gone.py": file([1], [])}, read={}.get)


# Each character `str.splitlines` ends a line at and git and Python do not, in a string; and a
# form feed in a comment (the sixth re-check's finding 6: each passes ruff, and the check died).
SEPARATORS = {
    "a vertical tab": "\x0b",
    "a form feed": "\x0c",
    "U+001C (file separator)": "\x1c",
    "U+001D (group separator)": "\x1d",
    "U+001E (record separator)": "\x1e",
    "U+0085 (next line)": "\x85",
    "U+2028 (line separator)": "\u2028",
    "U+2029 (paragraph separator)": "\u2029",
}


@pytest.mark.parametrize(
    "source",
    [f'SEPARATOR = "a{c}b"\n' for c in SEPARATORS.values()] + ["LIMIT = 3  # page\x0cbreak\n"],
    ids=[*(f"{name} in a string" for name in SEPARATORS), "a form feed in a comment"],
)
def test_a_line_is_what_git_ends_at_a_newline(tmp_path: Path, source: str) -> None:
    """A change that adds a module whose first line holds a character `str.splitlines` ends a line
    at, and git and Python do not, is read line by line as git writes it, each line by the number
    Python gives it: before, `hunks_of` split git's line in two and the check ended in "a hunk git
    did not write", naming neither the file nor the cause."""
    added = source + "\n\n" + UNRUN
    lines = len(added.split("\n")) - 1
    assert ast.parse(added).body[-1].end_lineno == lines  # Python's lines are git's
    assert made(tmp_path, {}, {"added.py": added}) == {
        "src/mendari/added.py": set(range(1, lines + 1))
    }


def test_a_blame_s_lines_are_what_git_ends_at_a_newline() -> None:
    """`--history` reads `git blame --line-porcelain` as `hunks_of` reads a diff: a line of the file
    that holds U+0085 and then what reads as a header of git's is the file's line, not a header."""
    sha = "a" * 40
    porcelain = f'{sha} 1 1 1\nauthor t\nfilename src/mendari/a.py\n\tX = "\x85{"b" * 40} 7 9"\n'
    assert check.blamed(porcelain) == {sha: {1}}


DECORATED_BODY = (
    "    @property\n"
    "    def amount(self):\n"
    "        try:\n"
    "            return float(self.text)\n"
    "        except ValueError:\n"
    "            return None\n"
    "\n"
    "    @amount.setter\n"
    "    def amount(self, value):\n"
    "        self.text = str(value)\n"
)
DECORATED_ROUTES = (
    "    @app.get('/health')\n"
    "    def health():\n"
    "        found = ['database', 'queue']\n"
    "        return {'ok': True, 'checked': found}\n"
    "    return health\n"
)


PLAIN_ROUTES = DECORATED_ROUTES.replace("    @app.get('/health')\n", "")
# A body that begins with a decorated definition, moved under a header that changed: the header
# before, the header after, and the body (the sixth re-check's `moves/repro_decorated_body.py`).
BODIES = {
    "a class's that begins with a property": (
        "class Dose:\n",
        "class Dose(Base):\n",
        DECORATED_BODY,
    ),
    "a function's that begins with a decorated one": (
        "def make_app(app):\n",
        "def add_routes(app, prefix=''):\n",
        DECORATED_ROUTES,
    ),
    "control: a function's that begins with a plain one": (
        "def make_app(app):\n",
        "def add_routes(app, prefix=''):\n",
        PLAIN_ROUTES,
    ),
}


@pytest.mark.parametrize("case", list(BODIES))
def test_a_body_that_begins_with_a_decorated_definition_is_moved_from_its_decorator(
    tmp_path: Path, case: str
) -> None:
    """The sixth re-check's finding 5: a body's first line was its first statement's `lineno`, a
    decorated definition's `def` line, so a class's body that began with a property, moved under
    a header that changed, left the `@property` line as new code, and a function's body that began
    with a decorated function was named as two moves that overlap. A body begins at its first
    statement's first decorator, as a definition does: one move, of every line under the header."""
    old_header, new_header, body = BODIES[case]
    hunks, read, read_before = committed(
        tmp_path, {"old.py": old_header + body}, {"old.py": "X = 1\n", "new.py": new_header + body}
    )
    (move,) = check.moves(hunks, read, read_before)
    last = 1 + len(body.splitlines())
    assert (move.path, move.first, move.last, move.whole) == ("src/mendari/new.py", 2, last, False)
    assert check.lines_left(hunks, [move])["src/mendari/new.py"] == {1}  # its header alone


# -- a pull request's run --------------------------------------------------------------------------


def test_on_a_pull_request_a_floor_that_could_rise_is_a_notice_and_on_main_a_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Main's protection is not strict: two pull requests, each within `slack`, can together put
    main over it, and no later pull request is to fail for that. On a pull request
    (`--pull-request`) a floor that could rise is a notice, an annotation on its checks; a run
    on main fails on it, and the floors are raised by a change of their own."""
    every = {
        path.relative_to(ROOT).as_posix(): file([1, 2, 3, 4], [], [[1, 2]], [])
        for path in (ROOT / "src" / "mendari").rglob("*.py")
    }
    measured = tmp_path / "coverage.json"
    measured.write_text(json.dumps(report(every)))
    figures = check.parts(check.files_of(report(every)))
    held = baseline({part: {"lines": 100.0, "branches": 100.0} for part in figures})
    held.floors["core"] = {"lines": 98.0, "branches": 100.0}  # could rise to 99.9: 1.9 points
    floors = tmp_path / "floors.json"
    held.write(floors)
    common = ["--report", str(measured), "--baseline", str(floors)]
    assert check.main(common) == 1
    assert (
        "core lines: 100.00%, and its floor 98.00% could rise to 99.90" in capsys.readouterr().out
    )
    assert check.main([*common, "--pull-request"]) == 0
    said = capsys.readouterr().out
    assert "### Floors to raise (a notice on a pull request; a failure on main)" in said
    assert "::notice title=A coverage floor to raise::core lines: 100.00%" in said


def test_the_lines_each_change_left_are_read_from_git_blame() -> None:
    """`--history`'s evidence: each line's entry in `git blame --line-porcelain` opens with
    the commit that last changed it and the line's number now; the other lines of an entry
    (`previous` among them, which names a commit too) say nothing of which."""
    one, two = "a" * 40, "b" * 40
    porcelain = "\n".join(
        [
            f"{one} 1 1 2", "author someone", "summary the first", "filename x.py", "\tone",
            f"{one} 2 2", "\ttwo",
            f"{two} 7 3 1", "previous " + "c" * 40 + " x.py", "summary the second", "\tthree",
        ]
    )  # fmt: skip
    assert check.blamed(porcelain) == {one: {1, 2}, two: {3}}


def test_the_evidence_ranks_the_changes_and_counts_those_under_the_threshold() -> None:
    found = [
        ("aaaaaaaa the first", check.Figure(10, 10, 0, 0)),
        ("bbbbbbbb the second", check.Figure(8, 7, 2, 1)),
        ("cccccccc the third", check.Figure(18, 17, 2, 2)),
    ]
    lines = check.history_summary(found, 90.0).splitlines()
    assert lines[:3] == [
        "  80.00%      8 of    10  bbbbbbbb the second",
        "  95.00%     19 of    20  cccccccc the third",
        " 100.00%     10 of    10  aaaaaaaa the first",
    ]
    assert lines[4].endswith("p05 80.00%, p10 80.00%, p20 80.00%, p25 80.00%, p50 95.00%.")
    assert lines[5] == "Under the threshold, 90%: 1 of 3."
    assert check.history_summary([], 90.0) == "No change left a statement or a branch that stands."


def test_the_summary_names_what_failed_and_each_module() -> None:
    files = check.files_of(report(FILES))
    figures = check.parts(files)
    held = baseline({"total": {"lines": 80.0, "branches": 75.0}, "core": {"lines": 75.0}})
    verdict = check.judge(figures, held)
    found = check.touched(files, {DB: {3}}, read=NO_SOURCE.get)
    failures = check.judge_touched(found, held)
    text = check.summary(figures, check.modules(files), held, verdict, found, failures)
    assert "**75.00%** of statements and **75.00%** of branches run" in text
    assert "- total lines: 75.00% under its floor 80.00%" in text
    assert "- mendari: no floor (`--update` writes one)" in text
    assert "| `src/mendari/core/db.py` | 0/1 | 0/0 | lines 3 | - |" in text
    assert "| `src/mendari/cli.py` | 75.00% | - |" in text


def test_a_floor_lowered_fails_unless_the_change_says_why() -> None:
    before = baseline(
        {"total": {"lines": 90.0, "branches": 80.0}, "hub": {"lines": 95.0}, "gone": {"lines": 1}},
        threshold=90.0,
        complete=["src/mendari/core/policy.py"],
    )
    parts_now = {"total", "hub"}
    same = baseline(dict(before.floors), threshold=90.0, complete=list(before.complete))
    assert check.fallen(before, same, parts_now) == []
    now = baseline(
        {"total": {"lines": 89.9, "branches": 80.5}, "hub": {}},
        threshold=85.0,
        complete=[],
    )
    assert check.fallen(before, now, parts_now) == [
        "total lines: 90.0 -> 89.9, and `lowered` gives no reason",
        "hub lines: 95.0 -> None, and `lowered` gives no reason",
        "changed.threshold: 90.0 -> 85.0",
        "changed.complete: src/mendari/core/policy.py is no longer held complete",
    ]
    now.lowered = {"total lines": "short", "hub lines": "the registry's old routes went, tested"}
    assert check.fallen(before, now, parts_now)[0] == (
        "total lines: 90.0 -> 89.9, and `lowered` gives no reason"
    )
    assert len(check.fallen(before, now, parts_now)) == 3


def test_a_reason_an_earlier_change_left_excuses_no_new_lowering() -> None:
    """`lowered` stays in the file after the change that wrote it merges (until `--update`
    clears it): its reason excused that change, and lowers nothing more."""
    reason = "the registry's old routes went, and their tests with them"
    before = baseline({"hub": {"lines": 94.0}})
    before.lowered = {"hub lines": reason}
    lower = baseline({"hub": {"lines": 93.0}})
    lower.lowered = {"hub lines": reason}
    assert check.fallen(before, lower, {"hub"}) == [
        "hub lines: 94.0 -> 93.0, and the reason `lowered` gives is an earlier change's, which "
        "the merge base held already"
    ]
    lower.lowered = {"hub lines": "the old importer went too, with its tests, on purpose"}
    assert check.fallen(before, lower, {"hub"}) == []
    same = baseline({"hub": {"lines": 94.0}})
    same.lowered = {"hub lines": reason}
    assert check.fallen(before, same, {"hub"}) == []  # nothing lowered: nothing to excuse


def test_loosening_slack_or_margin_fails_unless_the_change_says_why() -> None:
    """`slack` and `margin` decide when a floor far under what the suite runs fails: raising
    them switches that off without lowering a floor (the re-check: every floor 3 points under,
    `slack` 50 and `margin` 40, and nothing was refused). Each is held to the merge base as a
    floor is, and excused only as a floor is, under `lowered`, by a reason of this change's."""
    before = baseline({"hub": {"lines": 90.0}})
    before.slack = 0.5
    before.margin = check.Margin(points=0.1, count=2)
    looser = baseline({"hub": {"lines": 90.0}})
    looser.slack = 50.0
    looser.margin = check.Margin(points=40.0, count=3)
    assert check.fallen(before, looser, {"hub"}) == [
        "slack: 0.5 -> 50.0, and `lowered` gives no reason",
        "margin points: 0.1 -> 40.0, and `lowered` gives no reason",
        "margin count: 2 -> 3, and `lowered` gives no reason",
    ]
    reason = "the suite moved to a slower runner, and its figures to a wider spread"
    looser.lowered = {"slack": reason, "margin points": reason, "margin count": reason}
    assert check.fallen(before, looser, {"hub"}) == []
    before.lowered = dict(looser.lowered)  # an earlier change's reason excuses nothing more
    assert [line.split(":")[0] for line in check.fallen(before, looser, {"hub"})] == [
        "slack",
        "margin points",
        "margin count",
    ]
    tighter = baseline({"hub": {"lines": 90.0}})
    tighter.slack = 0.25
    tighter.margin = check.Margin(points=0.05, count=1)
    assert check.fallen(before, tighter, {"hub"}) == []  # tightening needs no reason


def test_the_summary_names_each_move_it_did_not_count() -> None:
    files = check.files_of(report(FILES))
    move = check.Move(GATES, 5, 7, POLICY, 10, 12, True)
    body = check.Move(GATES, 11, 12, CLI, 3, 4, False)
    found = check.touched(files, {DB: {3}}, read=NO_SOURCE.get)
    text = check.summary(
        check.parts(files), {}, baseline({}), check.Verdict(), found, [], False, [move, body]
    )
    assert "Moved, and not counted: each a whole definition" in text
    assert f"- `{GATES}` lines 5-7, from `{POLICY}` lines 10-12" in text
    assert (
        f"- `{GATES}` lines 11-12, a body moved under a header that changed, from `{CLI}` lines 3-4"
    ) in text


# -- the file the repository keeps -----------------------------------------------------------------


def package_parts() -> set[str]:
    """Every part of the package, read from the source tree: each subpackage, and the modules
    directly under it, together (`mendari`)."""
    package = ROOT / "src" / "mendari"
    found = {path.relative_to(package).parts[0] for path in package.glob("*/**/*.py")}
    return found | ({"mendari"} if any(package.glob("*.py")) else set())


def test_every_part_of_the_package_has_a_floor_and_no_floor_names_another() -> None:
    """A new subpackage or module gets its floors when it is added (`--update` on the job
    `coverage`'s report), not after: the job would fail on it."""
    held = check.Baseline.read(BASELINE)
    assert set(held.floors) == package_parts() | {"total"}
    for part, floors in held.floors.items():
        assert set(floors) <= {"lines", "branches"} and "lines" in floors, part
        assert all(0 <= value <= 100 for value in floors.values()), part


def test_the_gate_code_is_complete_in_what_a_change_touches() -> None:
    from tests.test_mutation_score import GATE

    held = check.Baseline.read(BASELINE)
    assert held.complete == list(GATE)
    assert all((ROOT / path).is_file() for path in held.complete)
    assert 0 < held.margin.points < held.slack and held.margin.count >= 1


SETTINGS = (
    "config_file", "source", "source_pkgs", "source_dirs", "run_omit", "run_include",
    "report_omit", "report_include", "exclude_list", "partial_list", "partial_always_list",
    "branch", "skip_covered", "skip_empty", "plugins",
)  # fmt: skip


def effective_coverage_settings() -> dict[str, Any]:
    """coverage.py's settings as coverage.py reads them here: from the first file it finds
    (`.coveragerc`, `setup.cfg`, `tox.ini`, then pyproject.toml), not only the table. Read in a
    process of its own, which coverage.py does not measure: a `Coverage` built in a process it
    measures stops that process's data from being saved, and the worker running this test
    would lose all it measured (see the next test but one)."""
    code = (
        "import coverage, json, sys\n"
        "held = coverage.Coverage().config\n"
        f"json.dump({{name: getattr(held, name) for name in {SETTINGS!r}}}, sys.stdout)\n"
    )
    environment = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")}
    ran = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=environment, capture_output=True, text=True
    )
    assert ran.returncode == 0, ran.stderr
    found: dict[str, Any] = json.loads(ran.stdout)
    return found


def test_coverage_s_settings_are_pinned_where_they_could_hide_code() -> None:
    """What coverage.py measures, and what it leaves out, is pyproject.toml's table alone, as
    coverage.py reads it: the package measured (`source_pkgs`), nothing omitted, the exclusions
    (coverage.py 7.17's own, which `exclude_lines` would replace, and two more), the partial
    branches, no report that skips a file, no plugin. Another settings file would take the
    table's place, and an upgrade of coverage.py that changes its defaults fails here too."""
    table = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["coverage"]
    assert table == {
        "run": {
            "branch": True,
            "source_pkgs": ["mendari"],
            "parallel": True,
            "data_file": "var/coverage/.coverage",
            "patch": ["subprocess", "_exit"],
            "sigterm": True,
        },
        "report": {"exclude_also": ["if TYPE_CHECKING:", "if __name__ == .__main__.:"]},
        "json": {"output": "var/coverage/coverage.json"},
        "html": {"directory": "var/coverage/html"},
    }
    held = effective_coverage_settings()
    assert held["config_file"] == str(ROOT / "pyproject.toml")
    assert [held[name] for name in ("source", "source_pkgs", "source_dirs")] == [
        None,
        ["mendari"],
        [],
    ]
    omitted = ("run_omit", "run_include", "report_omit", "report_include")
    assert [held[name] for name in omitted] == [[], [], None, None]
    assert held["exclude_list"] == [
        r"#\s*(pragma|PRAGMA)[:\s]?\s*(no|NO)\s*(cover|COVER)",
        r"^\s*(((async )?def .*?)?[\])]+(\s*->.*?)?:\s*)?\.\.\.\s*(#|$)",
        r"^\s*if (typing\.)?TYPE_CHECKING:",
        "if TYPE_CHECKING:",
        "if __name__ == .__main__.:",
    ]
    assert held["partial_list"] == [r"#\s*(pragma|PRAGMA)[:\s]?\s*(no|NO)\s*(branch|BRANCH)"]
    assert held["partial_always_list"] == [
        r"^\s*while (True|1|False|0):",
        r"^\s*if (True|1|False|0):",
    ]
    reports = ("branch", "skip_covered", "skip_empty", "plugins")
    assert [held[name] for name in reports] == [True, False, False, []]


def test_coverage_excludes_no_line_of_the_gate_code() -> None:
    """No line of the files held complete is excluded from measuring, by a `# pragma: no cover`
    or any other exclusion, and none is marked `no branch`: what they hold is all measured
    (and in the job `coverage`, `check_coverage.py` fails on an excluded line of them too)."""
    from coverage.parser import PythonParser

    held = effective_coverage_settings()
    excluded = "|".join(f"(?:{pattern})" for pattern in held["exclude_list"])
    partial = re.compile("|".join(f"(?:{pattern})" for pattern in held["partial_list"]))
    for path in check.Baseline.read(BASELINE).complete:
        text = (ROOT / path).read_text(encoding="utf-8")
        parser = PythonParser(text=text, filename=path, exclude=excluded)
        parser.parse_source()
        assert parser.excluded == set(), path
        assert [line for line in text.splitlines() if partial.search(line)] == [], path


def test_no_test_builds_a_coverage_object_in_the_suite_s_own_processes() -> None:
    """coverage.py measures each of the suite's processes (a pytest-xdist worker among them)
    from the hook it installs, and a `Coverage` built in such a process stops that process's
    data from being saved (`coverage.control._prevent_sub_process_measurement`): every line the
    worker ran would be lost from the floors, with no warning. A test that needs one builds it
    in a process of its own (`effective_coverage_settings`). `Coverage.current()` builds
    none."""
    built = []
    for path in sorted((ROOT / "tests").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            called = node.func
            name = called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", "")
            if name == "Coverage":
                built.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert built == []


def test_ci_measures_the_3_12_suite_whole_in_parts_and_puts_them_together() -> None:
    """The job `coverage-run` runs each part of the suite (`--suite-part`) under coverage.py,
    with what the job `test-run` runs plain (the same command, database and ratchet), and the job
    `coverage` waits for every part and reads each one's data: a part left out would measure a
    share of the suite, and a part run otherwise would measure another suite."""
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
    run, test = jobs["coverage-run"], jobs["test-run"]
    parts = int(run["env"]["PARTS"])
    assert parts >= 2 and run["strategy"]["matrix"]["part"] == list(range(1, parts + 1))
    plain = "uv run pytest -n auto"
    (beside,) = [step["run"] for step in test["steps"] if "pytest" in step.get("run", "")]
    # Its limit, and what it leaves: tests/test_how_the_suite_runs.py, tests/test_suite_parts.py.
    assert f' {plain} --suite-part "$PART/$PARTS" --part-report ' in beside
    measured = f'uv run coverage run -m {plain.removeprefix("uv run ")} --suite-part "$PART/$PARTS"'
    (trace,) = [step for step in run["steps"] if step.get("run") == measured]
    # Setup and the mandatory artifact upload must not consume the tracer's budget.
    assert trace["timeout-minutes"] == 40
    assert run["timeout-minutes"] == trace["timeout-minutes"] + 5
    assert not trace.get("continue-on-error") and "if" not in trace
    database = run["env"]["MENDARI_TEST_DATABASE_URL"]
    assert test["env"]["MENDARI_TEST_DATABASE_URL"] == database
    assert run["env"]["MENDARI_LOCK_RATCHET"] == test["env"]["MENDARI_LOCK_RATCHET"] == "check"
    kept = [step for step in run["steps"] if "upload-artifact" in step.get("uses", "")]
    assert [step["with"]["name"] for step in kept] == ["coverage-data-${{ matrix.part }}"]
    assert kept[0]["with"]["if-no-files-found"] == "error"
    assert not kept[0].get("continue-on-error") and "if" not in kept[0]
    combine = jobs["coverage"]
    assert combine["needs"] == "coverage-run"
    (fetched,) = [step for step in combine["steps"] if "download-artifact" in step.get("uses", "")]
    assert fetched["with"]["pattern"] == "coverage-data-*" and fetched["with"]["merge-multiple"]


def test_the_coverage_check_fails_unless_every_part_ran_and_on_a_pull_request_notes() -> None:
    """The jobs `coverage` and `mutation` are to be required checks. A job skipped because a job
    it needs failed reports success to branch protection, so `coverage` runs whatever its parts
    did (`always()`) and fails first thing unless every part succeeded; and on a pull request a
    floor that could rise is a notice (`--pull-request`), never a failure that main's next
    pull requests would all share."""
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
    combine = jobs["coverage"]
    assert (combine["needs"], combine["if"]) == ("coverage-run", "always()")
    first = combine["steps"][0]
    assert first["env"] == {"PARTS": "${{ needs.coverage-run.result }}"}
    assert 'if [ "$PARTS" != success ]; then' in first["run"] and "exit 1" in first["run"]
    (checked,) = [s for s in combine["steps"] if "scripts/check_coverage.py" in s.get("run", "")]
    assert checked["env"] == {"BASE": "${{ github.event.pull_request.base.sha }}"}
    # A pull request's lines, against its base and against main (retargeted, it runs nothing).
    assert '${BASE:+--base "$BASE" --base origin/main --pull-request}' in checked["run"]
    assert "needs" not in jobs["mutation"] and "if" not in jobs["mutation"]


def test_a_time_bound_holds_untraced_and_not_where_coverage_measures(tmp_path: Path) -> None:
    """`tests/support/timing.py`: the job `test-run` holds every upper bound of time a test sets,
    as written; the job `coverage-run`, whose tracer slows the code it measures, holds none (a
    bound there would fail for the measuring), and its tests still run every line."""
    script = tmp_path / "bound.py"
    script.write_text("from tests.support.timing import time_bound\nprint(time_bound(0.5))\n")
    settings = tmp_path / "coveragerc"  # not the project's: no part of it is measured here
    settings.write_text(f"[run]\ndata_file = {tmp_path / '.coverage'}\n")
    environment = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")}
    environment["PYTHONPATH"] = str(ROOT)
    said = []
    for command in (
        [sys.executable, str(script)],
        [sys.executable, "-m", "coverage", "run", f"--rcfile={settings}", str(script)],
    ):
        ran = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True)
        assert ran.returncode == 0, ran.stderr
        said.append(ran.stdout.strip())
    assert said == ["0.5", "inf"]


def test_a_child_given_an_environment_of_its_own_is_measured_too(tmp_path: Path) -> None:
    """`tests/support/child_env.py`: coverage.py measures a process the suite starts through
    the settings the child inherits (`patch = ["subprocess"]`). A child whose environment a
    test builds from nothing is measured only with `measured(...)`, which adds those settings
    and nothing else of this process's."""
    (tmp_path / "child.py").write_text("def ran():\n    return 1\n\n\nran()\n")
    (tmp_path / "bare.py").write_text("def ran():\n    return 2\n\n\nran()\n")
    (tmp_path / "parent.py").write_text(
        "import subprocess, sys\n"
        "from tests.support.child_env import measured\n"
        "subprocess.run([sys.executable, 'child.py'], env=measured({'PATH': ''}), check=True)\n"
        "subprocess.run([sys.executable, 'bare.py'], env={'PATH': ''}, check=True)\n"
    )
    settings = tmp_path / "coveragerc"  # not the project's: no part of it is measured here
    settings.write_text(
        f"[run]\ndata_file = {tmp_path / '.coverage'}\nparallel = true\npatch = subprocess\n"
    )
    environment = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")}
    environment["PYTHONPATH"] = str(ROOT)
    coverage = [sys.executable, "-m", "coverage"]
    for command in (
        [*coverage, "run", f"--rcfile={settings}", "parent.py"],
        [*coverage, "combine", f"--rcfile={settings}"],
        [*coverage, "json", f"--rcfile={settings}", "-o", "measured.json"],
    ):
        ran = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True)
        assert ran.returncode == 0, ran.stdout + ran.stderr
    report = json.loads((tmp_path / "measured.json").read_text())
    measured_files = {Path(name).name for name in report["files"]}
    assert measured_files & {"parent.py", "child.py", "bare.py"} == {"parent.py", "child.py"}


def test_a_stacked_pull_request_is_held_to_the_floors_its_own_base_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On CI a pull request is compared with the merge base of its own base branch
    (`GITHUB_BASE_REF`), and not with main alone: B, stacked on A, which raised a floor, and
    lowering it back to main's figure, is compared with A's floor and caught; compared with main
    alone, as it was before the first review, it passed. Anywhere else (no `GITHUB_BASE_REF`),
    main."""
    git = git_in(tmp_path)
    floors = tmp_path / "floors.json"

    def commit(figure: int) -> str:
        floors.write_text(f'{{"core": {figure}}}\n')
        git("add", ".")
        git("commit", "-q", "-m", f"core at {figure}")
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    git("update-ref", "refs/remotes/origin/main", commit(90))  # main
    a = commit(95)  # A raises the floor
    git("update-ref", "refs/remotes/origin/a", a)
    commit(90)  # B, on A, lowers it back to main's figure
    monkeypatch.setattr(merge_base, "ROOT", tmp_path)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.setenv("GITHUB_BASE_REF", "a")
    assert merge_base.bases() == ("origin/a", "origin/main", "main")
    # A's, under which B's 90 falls, and fails; and main's.
    assert merge_base.texts_at_merge_bases(floors) == ['{"core": 95}\n', '{"core": 90}\n']
    monkeypatch.delenv("GITHUB_BASE_REF")
    assert merge_base.bases() == ("origin/main", "main")
    assert merge_base.texts_at_merge_bases(floors) == ['{"core": 90}\n']  # main's alone


def test_a_stacked_pull_request_whose_base_branch_is_gone_is_compared_with_its_base_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The repository deletes a pull request's branch once it merges, and "Re-run jobs" replays
    the event a stacked pull request's checks first ran for, `GITHUB_BASE_REF` still naming the
    branch that is gone: in CI that failed every required job `test` ("no merge base"). The base
    is then the commit the event names (`pull_request.base.sha`), so B is still held to A's
    floor, and to main's. Where neither the branch nor the event can be read, a comparison that
    cannot be made fails on CI, whose checkout holds the whole history, and is skipped anywhere
    else (a run by hand), where main's is still made."""
    git = git_in(tmp_path)
    floors = tmp_path / "floors.json"

    def commit(figure: int) -> str:
        floors.write_text(f'{{"core": {figure}}}\n')
        git("add", ".")
        git("commit", "-q", "-m", f"core at {figure}")
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    git("update-ref", "refs/remotes/origin/main", commit(90))  # main
    a = commit(95)  # A raises the floor; its branch, merged, is then deleted
    commit(90)  # B, on A, lowers it back to main's figure
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"base": {"ref": "a", "sha": a}}}))
    monkeypatch.setattr(merge_base, "ROOT", tmp_path)
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("GITHUB_BASE_REF", "a")  # no `origin/a`: the branch is gone
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    assert merge_base.bases() == ("origin/a", a, "origin/main", "main")
    # A's, from the event, under which B falls; and main's.
    assert merge_base.texts_at_merge_bases(floors) == ['{"core": 95}\n', '{"core": 90}\n']
    monkeypatch.delenv("GITHUB_EVENT_PATH")
    with pytest.raises(pytest.fail.Exception, match="no merge base with any of origin/a: CI's"):
        merge_base.texts_at_merge_bases(floors)
    monkeypatch.delenv("CI")
    assert merge_base.texts_at_merge_bases(floors) == ['{"core": 90}\n']  # main's, by hand
    for unreadable in ("not json", "[]", '{"pull_request": {"base": {"sha": ""}}}'):
        event.write_text(unreadable)
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
        assert merge_base.event_base() is None


def test_a_pull_request_is_held_to_main_as_well_as_to_its_own_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second re-check's reproduction (its `base/repro_base.sh`, case 4): a pull request
    opened against W, a branch that already holds a floor lowered with no reason, passed its
    checks, compared with W alone; retargeted to main, nothing runs again (CI's trigger leaves
    `edited` out), and the checks that passed stood. A change is now compared with every branch
    it is to merge into, main among them, and must hold against each: B fails against main."""
    git = git_in(tmp_path)
    floors = tmp_path / "coverage.json"

    def commit(figure: float, subject: str) -> str:
        baseline({"total": {"lines": figure}}, complete=[]).write(floors)
        git("add", ".")
        git("commit", "-q", "-m", subject)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    git("update-ref", "refs/remotes/origin/main", commit(90.0, "main holds the floor"))
    git("update-ref", "refs/remotes/origin/weak", commit(89.0, "W lowers it, with no reason"))
    (tmp_path / "change.txt").write_text("B, a change of its own, on W\n")
    git("add", ".")
    git("commit", "-q", "-m", "B")
    monkeypatch.setattr(merge_base, "ROOT", tmp_path)
    monkeypatch.setenv("CI", "true")
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.setenv("GITHUB_BASE_REF", "weak")
    now = check.Baseline.read(floors)

    def fallen_against_each() -> list[list[str]]:
        texts = merge_base.texts_at_merge_bases(floors)
        return [check.fallen(check.Baseline.parse(text or ""), now, {"total"}) for text in texts]

    # Against W, as its checks ran before (nothing fell), and against main: B fails.
    lowered = ["total lines: 90.0 -> 89.0, and `lowered` gives no reason"]
    assert fallen_against_each() == [[], lowered]
    monkeypatch.setenv("GITHUB_BASE_REF", "main")  # a pull request into main: main's, once
    assert fallen_against_each() == [lowered]
    monkeypatch.delenv("GITHUB_BASE_REF")  # a push, or a run by hand: main's
    monkeypatch.delenv("CI")
    assert fallen_against_each() == [lowered]


def test_the_lines_a_change_touched_are_held_against_each_base_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--base` given more than once (CI: a pull request's base, and main) reads the change
    against each, once for each merge base they give, and it must hold against each, in any
    order: B, on W, which added a function no test runs, touched nothing against W, and fails
    against main, naming main. One `--base` read once, as before."""
    git = git_in(tmp_path)
    module = tmp_path / "src" / "mendari" / "a.py"
    module.parent.mkdir(parents=True)
    module.write_text("def f(x):\n    return x + 1\n")
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-q", "-m", "main")
    git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD"))
    module.write_text(
        "def f(x):\n    return x + 1\n\n\ndef g(x):\n    if x:\n        return 1\n    return 2\n"
    )
    git("commit", "-q", "-am", "W: g, which no test runs")
    weak = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/weak", weak)
    (tmp_path / "notes.txt").write_text("B: a change of its own, on W\n")
    git("add", ".")
    git("commit", "-q", "-m", "B")
    monkeypatch.setattr(check, "ROOT", tmp_path)
    measured = report({"src/mendari/a.py": file([1, 2, 5], [6, 7, 8], [], [[6, 7], [6, 8]])})
    files = check.files_of(measured)
    against_weak, against_main = check.against(["origin/weak", "origin/main"], files)
    assert (against_weak.refs, against_weak.touched) == (["origin/weak"], [])
    assert against_main.refs == ["origin/main"]
    assert check.judge_touched(against_weak.touched, baseline({}, complete=[])) == []
    assert check.judge_touched(against_main.touched, baseline({}, complete=[])) == [
        "the lines this change touched: 16.67% run, under 90%"
    ]
    (same,) = check.against(["origin/weak", weak], files)  # one merge base: read once
    assert same.refs == ["origin/weak", weak]
    (tmp_path / "report.json").write_text(json.dumps(measured))
    held = baseline({"total": {"lines": 0.0}, "mendari": {"lines": 0.0}}, complete=[])
    held.write(tmp_path / "floors.json")
    common = [
        "--report",
        str(tmp_path / "report.json"),
        "--baseline",
        str(tmp_path / "floors.json"),
    ]
    assert check.main([*common, "--base", "origin/weak", "--pull-request"]) == 0
    capsys.readouterr()
    for order in (["origin/weak", "origin/main"], ["origin/main", "origin/weak"]):
        bases = [argument for ref in order for argument in ("--base", ref)]
        assert check.main([*common, *bases, "--pull-request"]) == 1, order
        said = capsys.readouterr().out
        merge = git("merge-base", "origin/main", "HEAD")[:8]
        assert (
            f"- against origin/main (merge base {merge}): the lines this change touched: "
            "16.67% run, under 90%"
        ) in said, said
        assert "### The lines this change touched, against origin/weak (merge base" in said


# Each way the package on disk can differ from HEAD's tree, made for real on a change whose new
# function nothing runs: the file the check names and why, or None where it reads the change (the
# disk is HEAD's, or what differs holds no Python). The eighth re-check's finding 7 (a function
# not committed above the change, a module git does not track or ignores) and the ninth's finding
# 4: `git status`, which the tenth fix round read, reports nothing of a file whose index entry is
# marked `--assume-unchanged` or `--skip-worktree`, nor of one a clean filter the repository sets
# makes look as committed.
NOT_HEAD: dict[str, tuple[str, str] | None] = {
    "a function not committed above the change": ("doses.py", "whose bytes differ from HEAD's"),
    "a module git does not track": ("loose.py", "which HEAD does not hold"),
    "a module git ignores, in a folder named build": ("build/loose.py", "which HEAD does not hold"),
    "the function not committed, the file marked --assume-unchanged": (
        "doses.py",
        "whose bytes differ from HEAD's",
    ),
    "the function not committed, the file marked --skip-worktree": (
        "doses.py",
        "whose bytes differ from HEAD's",
    ),
    "a module of HEAD's taken off the disk, marked --skip-worktree": (
        "units.py",
        "which is not on disk",
    ),
    "the function not committed, a clean filter of the repository's taking it out": (
        "doses.py",
        "whose bytes differ from HEAD's",
    ),
    "a folder of the package the check cannot read": ("locked", "a folder that cannot be read"),
    "none of it Python: compiled modules git does not track": None,
    "nothing but HEAD": None,
}
ABOVE = "def above(x):\n    return x\n"  # two lines not committed, above the change


def made_not_head(tmp_path: Path, on_disk: str) -> list[str]:
    """A repository at `tmp_path` whose HEAD adds `parse` (`UNRUN`) beside `used`, `units.py`
    beside it, the package on disk made to differ from HEAD as `on_disk` says, its report and
    floors written, and the check's arguments but for `--base` or `--history`."""
    git = git_in(tmp_path)
    package = tmp_path / "src" / "mendari"
    package.mkdir(parents=True)
    (tmp_path / ".gitignore").write_text("build/\n")
    (package / "doses.py").write_text("def used(x):\n    return x + 1\n")
    (package / "units.py").write_text("X = 1\n")
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD"))
    (package / "doses.py").write_text("def used(x):\n    return x + 1\n" + "\n\n" + UNRUN)
    git("commit", "-q", "-am", "parse, which no test runs")
    doses = package / "doses.py"
    if "function not committed" in on_disk:
        doses.write_text(ABOVE + doses.read_text())
    if on_disk.endswith(("--assume-unchanged", "--skip-worktree")):
        name = "units.py" if "taken off" in on_disk else "doses.py"
        git("update-index", on_disk.rpartition(" ")[2], f"src/mendari/{name}")
        if "taken off" in on_disk:
            (package / name).unlink()
    if "clean filter" in on_disk:  # its two new lines taken out, as git reads the file
        git("config", "filter.strip.clean", "sed 1,2d")
        attributes = tmp_path / ".git" / "info" / "attributes"
        attributes.write_text("src/mendari/doses.py filter=strip\n")
        git("read-tree", "HEAD")  # the index's stat data reset: git reads the content, filtered
        assert git("status", "--porcelain", "--", "src/mendari") == ""
        assert git("hash-object", "src/mendari/doses.py") == git(
            "rev-parse", "HEAD:" + "src/mendari/doses.py"
        )
    loose = {
        "a module git does not track": ("loose.py", "X = 1\n"),
        "a module git ignores, in a folder named build": ("build/loose.py", "X = 1\n"),
        "none of it Python: compiled modules git does not track": ("__pycache__/a.pyc", "x"),
    }.get(on_disk)
    if loose:
        (package / loose[0]).parent.mkdir(exist_ok=True)
        (package / loose[0]).write_text(loose[1])
    if "cannot read" in on_disk:  # what it holds no walk can see
        (package / "locked").mkdir()
        (package / "locked" / "hidden.py").write_text("X = 1\n")
        (package / "locked").chmod(0)
    if on_disk.endswith(("--assume-unchanged", "--skip-worktree")):
        assert git("status", "--porcelain", "--", "src/mendari") == ""  # git says nothing
    measured = {
        "src/mendari/doses.py": file([1, 2], [5, 6, 7, 8], [], [[6, 7], [6, 8]]),
        "src/mendari/units.py": file([1], []),
    }
    (tmp_path / "report.json").write_text(json.dumps(report(measured)))
    floors = {"total": {"lines": 0.0, "branches": 0.0}, "mendari": {"lines": 0.0, "branches": 0.0}}
    baseline(floors, complete=[]).write(tmp_path / "floors.json")
    return ["--report", str(tmp_path / "report.json"), "--baseline", str(tmp_path / "floors.json")]


@pytest.mark.parametrize("on_disk", list(NOT_HEAD))
def test_a_package_on_disk_that_is_not_head_is_refused_in_words(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    on_disk: str,
) -> None:
    """The eighth re-check's finding 7: the check reads the change from git's HEAD and the code
    from the disk, so an edit not committed moved git's lines onto code that ran, and a function
    nothing ran passed. The ninth's finding 4: the tenth fix round held the disk to HEAD by `git
    status`, which says nothing of a file git's index marks `--assume-unchanged` or
    `--skip-worktree`. Each `.py` file on disk is held to HEAD's tree byte for byte, whatever git's
    index, configuration or ignore rules say: a file whose bytes differ, one HEAD does not hold
    (untracked, or in a folder git ignores), one of HEAD's not on disk, each named, and the check
    ends in words, exit status 2; what holds no Python (`__pycache__/`) moves no line, and is read
    past."""
    if "cannot read" in on_disk and os.geteuid() == 0:
        pytest.skip("a folder's mode keeps no folder from root (CI's runner is not root)")
    arguments = made_not_head(tmp_path, on_disk)
    monkeypatch.setattr(check, "ROOT", tmp_path)
    try:
        status = check.main([*arguments, "--base", "origin/main", "--pull-request"])
    finally:
        if (tmp_path / "src" / "mendari" / "locked").exists():
            (tmp_path / "src" / "mendari" / "locked").chmod(0o755)
    said = " ".join(capsys.readouterr().err.split())
    named = NOT_HEAD[on_disk]
    if named is None:
        assert status == 1, said  # read, and `parse` failed as unrun
        return
    assert status == 2
    assert said.startswith("check_coverage: the change cannot be read: the package on disk is not ")
    assert f"(`src/mendari/{named[0]}`, {named[1]})" in said
    assert said.endswith("commit or stash first")


def test_the_threshold_s_evidence_is_read_only_with_the_package_on_disk_as_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The ninth re-check's finding 4: `--history N`, the evidence `changed.threshold` is set
    from, reads `git blame` of HEAD against a report of the disk, and nothing held the disk to HEAD
    there: two lines not committed above a committed change moved blame's line numbers onto code
    that ran. The same guard as a change's (`as_committed`) refuses it in words, exit status 2; as
    committed, the change is given as nothing of it ran."""
    arguments = made_not_head(tmp_path / "head", "nothing but HEAD")
    monkeypatch.setattr(check, "ROOT", tmp_path / "head")
    assert check.main([*arguments, "--history", "1"]) == 0
    said = capsys.readouterr().out
    assert said.split()[:4] == ["0.00%", "0", "of", "6"], said
    arguments = made_not_head(tmp_path / "not-head", "a function not committed above the change")
    monkeypatch.setattr(check, "ROOT", tmp_path / "not-head")
    assert check.main([*arguments, "--history", "1"]) == 2
    said = " ".join(capsys.readouterr().err.split())
    assert said.startswith(
        "check_coverage: the history cannot be read: the package on disk is not HEAD "
        "(`src/mendari/doses.py`, whose bytes differ from HEAD's)"
    ), said


@pytest.mark.parametrize("saved", [True, False], ids=["saved", "as coverage.py alone"])
def test_a_worker_killed_as_it_ends_loses_no_measurement(tmp_path: Path, saved: bool) -> None:
    """pytest-xdist kills a worker that is still ending ten seconds after the run, and coverage.py
    writes as the last thing a process does. So a worker writes before it says it is done
    (`child_env.save_measured`, called by `tests/conftest.py`): here one is killed as it starts to
    end, before coverage.py's own turn, and what its test ran is kept. Without that call it is
    lost, and the run still passes."""
    (tmp_path / "doses.py").write_text("def dose():\n    return 1\n")
    (tmp_path / "conftest.py").write_text(
        "from tests.support.child_env import save_measured\n\n"
        "def pytest_sessionfinish(session):\n"
        f"    if {saved} and hasattr(session.config, 'workerinput'):\n"
        "        save_measured()\n"
    )
    (tmp_path / "test_doses.py").write_text(
        "import atexit, os, signal\n\nimport doses\n\n"
        "def test_dose():\n"
        "    assert doses.dose() == 1\n"
        "    atexit.register(os.kill, os.getpid(), signal.SIGKILL)\n"
    )
    (tmp_path / "coveragerc").write_text(
        "[run]\nbranch = true\nparallel = true\nsource = .\npatch = subprocess\n"
    )
    environment = {
        n: v for n, v in os.environ.items() if not n.startswith(("COVERAGE_", "PYTEST_"))
    }
    environment["PYTHONPATH"] = os.pathsep.join([str(ROOT), str(tmp_path)])

    def ran(*arguments: str) -> str:
        done = subprocess.run(
            [sys.executable, "-m", "coverage", *arguments],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout

    said = ran(
        "run",
        "--rcfile=coveragerc",
        "-m",
        "pytest",
        "-n1",
        "-p",
        "no:cacheprovider",
        "-c",
        os.devnull,
        "--rootdir=.",
        "test_doses.py",
    )
    assert "1 passed" in said
    ran("combine", "--rcfile=coveragerc")
    ran("json", "--rcfile=coveragerc", "-o", "report.json")
    files = json.loads((tmp_path / "report.json").read_text())["files"]
    assert files["doses.py"]["missing_lines"] == ([] if saved else [1, 2])


def test_no_floor_is_lower_than_the_merge_base_held() -> None:
    """A floor only rises: one lowered since the merge base (with each branch this change is to
    merge into: its own base, and main; `tests/support/merge_base.py`) fails here, unless the
    file names it under `lowered` with a reason; so does the threshold for the lines a change
    touches lowered, or a gate file no longer held complete. A part removed from the package
    takes its floors with it."""
    texts = [text for text in merge_base.texts_at_merge_bases(BASELINE) if text is not None]
    if not texts:
        pytest.skip("no merge base has coverage floors (they are new)")
    now = check.Baseline.read(BASELINE)
    for text in texts:
        assert check.fallen(check.Baseline.parse(text), now, package_parts() | {"total"}) == []
