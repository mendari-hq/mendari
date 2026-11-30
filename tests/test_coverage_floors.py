# SPDX-License-Identifier: Apache-2.0
"""Branch coverage's floors (`scripts/check_coverage.py`, `tests/baselines/coverage.json`): how a
report is held to them, how the lines a change touched are found and judged, the file the
repository keeps, and that no floor it keeps is lower than the merge base with main held. The
measuring itself is CI's: the job `test` runs the suite under coverage.py on Python 3.12, and
the job `coverage` puts each process's data together and runs the check."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.support.merge_base import text_at_merge_base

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
        margin=0.1,
        slack=1.0,
        threshold=changed.get("threshold", 90.0),
        complete=changed.get("complete", ["src/mendari/core/policy.py"]),
    )


POLICY = "src/mendari/core/policy.py"
DB = "src/mendari/core/db.py"
CLI = "src/mendari/cli.py"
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
    assert not check.judge(figures, baseline(held)).failed
    under = check.judge(figures, baseline({**held, "core": {"lines": 75.01, "branches": 75.0}}))
    assert under.below == ["core lines: 75.00% under its floor 75.01%"]
    over = check.judge(figures, baseline({**held, "core": {"lines": 73.9, "branches": 75.0}}))
    assert over.failed
    assert over.above == [
        "core lines: 75.00%, more than 1 points over its floor 73.90%: raise the floor to "
        "74.90 (`--update --report` on this job's coverage.json)"
    ]
    near = check.judge(figures, baseline({**held, "core": {"lines": 74.5, "branches": 75.0}}))
    assert not near.failed
    assert near.raisable == ["core lines: 75.00%, its floor 74.50% could be 74.90"]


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
    assert verdict.failed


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
    assert check.floor_of(80.0, 0.1) == 79.9
    assert check.floor_of(0.05, 0.1) == 0.0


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
    assert check.changed_lines(diff) == {
        "src/mendari/core/policy.py": {10, 21, 22, 23},
        "src/mendari/new.py": {1, 2},
    }


def test_the_lines_a_change_touched_are_judged_and_each_one_left_out_is_named() -> None:
    files = check.files_of(report(FILES))
    found = check.touched(files, {DB: {1, 3, 9}, POLICY: {2}, "src/mendari/other.py": {1}})
    assert [item.path for item in found] == [DB, POLICY]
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
    found = check.touched(files, {DB: {3}})
    failures = check.judge_touched(found, held)
    text = check.summary(figures, check.modules(files), held, verdict, found, failures)
    assert "**75.00%** of statements and **75.00%** of branches run" in text
    assert "- total lines: 75.00% under its floor 80.00%" in text
    assert "- mendari: no floor (`--update` writes one)" in text
    assert "| `src/mendari/core/db.py` | 0/1 | 0/0 | lines 3 |" in text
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
    held = check.Baseline.read(BASELINE)
    assert held.complete == ["src/mendari/core/policy.py", "src/mendari/core/spec.py"]
    assert all((ROOT / path).is_file() for path in held.complete)
    assert 0 < held.margin < held.slack


def test_ci_measures_the_3_12_suite_whole_in_parts_and_puts_them_together() -> None:
    """The job `coverage-run` runs each part of the suite (`--suite-part`) under coverage.py,
    with what the job `test` runs on 3.12 (the same command, database and ratchet), and the job
    `coverage` waits for every part and reads each one's data: a part left out would measure a
    share of the suite, and a part run otherwise would measure another suite."""
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
    run, test = jobs["coverage-run"], jobs["test"]
    parts = int(run["env"]["PARTS"])
    assert parts >= 2 and run["strategy"]["matrix"]["part"] == list(range(1, parts + 1))
    plain = "uv run pytest -n auto --dist loadscope"
    assert plain in [step.get("run") for step in test["steps"]]
    measured = f'uv run coverage run -m {plain.removeprefix("uv run ")} --suite-part "$PART/$PARTS"'
    assert measured in [step.get("run") for step in run["steps"]]
    database = run["env"]["MENDARI_TEST_DATABASE_URL"]
    assert f"'{database}'" in test["env"]["MENDARI_TEST_DATABASE_URL"]
    assert run["env"]["MENDARI_LOCK_RATCHET"] == "check"
    assert "'check'" in test["env"]["MENDARI_LOCK_RATCHET"]
    kept = [step for step in run["steps"] if "upload-artifact" in step.get("uses", "")]
    assert [step["with"]["name"] for step in kept] == ["coverage-data-${{ matrix.part }}"]
    combine = jobs["coverage"]
    assert combine["needs"] == "coverage-run"
    (fetched,) = [step for step in combine["steps"] if "download-artifact" in step.get("uses", "")]
    assert fetched["with"]["pattern"] == "coverage-data-*" and fetched["with"]["merge-multiple"]


def test_a_time_bound_holds_untraced_and_not_where_coverage_measures(tmp_path: Path) -> None:
    """`tests/support/timing.py`: the job `test` holds every upper bound of time a test sets,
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


def test_no_floor_is_lower_than_the_merge_base_with_main_held() -> None:
    """A floor only rises: one lowered fails here, unless the file names it under `lowered`
    with a reason; so does the threshold for the lines a change touches lowered, or a gate file
    no longer held complete. A part removed from the package takes its floors with it."""
    text = text_at_merge_base(BASELINE)
    if text is None:
        pytest.skip("the merge base with main has no coverage floors (they are new)")
    before, now = check.Baseline.parse(text), check.Baseline.read(BASELINE)
    assert check.fallen(before, now, package_parts() | {"total"}) == []
