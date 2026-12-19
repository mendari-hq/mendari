# SPDX-License-Identifier: Apache-2.0
"""How the suite runs: the edit loop and the workers.

- The edit loop, `uv run pytest -m core` (`tests/conftest.py`, `CORE`): one list names its
  files, no file marks a test core itself, and `-m core` alone collects those files and nothing
  else, so it selects the same tests a whole collection would, without importing the rest.
- With `-n`, pytest-xdist schedules by `worksteal` (`pyproject.toml`, `addopts`), and no CI
  run of the suite chooses another.
- In CI the 3.12 suite runs in parts (`tests/test_suite_parts.py`), and the check `test (3.12)`
  passes only if every part did, with the checks beside the suite."""

from __future__ import annotations

import itertools
import os
import re
import shlex
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

from tests import conftest

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
# A test made core in any spelling a file could use: `pytest.mark.core` (a module's `pytestmark`,
# a decorator, a parameter's `marks`, `mark . core`), `getattr(pytest.mark, "core")`, or a hook's
# `item.add_marker("core")`.
MARKED_CORE = re.compile(
    r"\bmark\s*\.\s*core\b"
    r"|\bgetattr\(\s*(?:pytest\s*\.\s*)?mark\s*,\s*['\"]core['\"]"
    r"|\badd_marker\(\s*['\"]core['\"]"
)


def config(markexpr: str) -> Any:
    """What the hook reads of pytest's configuration."""
    return SimpleNamespace(getoption=lambda name, default=None: {"markexpr": markexpr}[name])


def test_every_file_the_core_list_names_is_a_test_file_in_tests() -> None:
    assert all((TESTS / name).is_file() and name.startswith("test_") for name in conftest.CORE)


def test_no_test_file_marks_a_test_core_itself() -> None:
    """A test file, or a conftest.py under tests/ (tests/browser's), that marked its own tests
    core would be collected by a whole run's `-m core` and never by the loop's, which reads the
    list: the list, applied by tests/conftest.py alone, is the one place."""
    marking = sorted(
        path.relative_to(ROOT).as_posix()
        for path in TESTS.rglob("*.py")
        if path not in (TESTS / "conftest.py", Path(__file__).resolve())
        and MARKED_CORE.search(path.read_text(encoding="utf-8"))
    )
    assert marking == []
    assert (TESTS / "browser" / "conftest.py").is_file()  # a conftest the walk reads
    for marked in (
        "pytestmark = pytest.mark.core",
        "pytest.param(1, marks=pytest.mark . core)",
        'item.add_marker("core")',
        "item.add_marker( 'core' )",
        'getattr(pytest.mark, "core")',
        "getattr(mark, 'core')",
    ):
        assert MARKED_CORE.search(marked), marked
    for unmarked in ("pytest.mark.core_dump", 'item.add_marker("core_dump")', "add_marker(core)"):
        assert not MARKED_CORE.search(unmarked), unmarked


def test_core_alone_collects_only_the_core_files() -> None:
    core = config("core")
    other = next(path for path in sorted(TESTS.glob("test_*.py")) if path.name not in conftest.CORE)
    assert conftest.pytest_ignore_collect(other, core) is True
    assert conftest.pytest_ignore_collect(TESTS / "browser", core) is True
    assert conftest.pytest_ignore_collect(TESTS / "support", core) is True
    for name in sorted(conftest.CORE):
        assert conftest.pytest_ignore_collect(TESTS / name, core) is None, name
    assert conftest.pytest_ignore_collect(TESTS, core) is None
    assert conftest.pytest_ignore_collect(TESTS / "__init__.py", core) is None
    assert conftest.pytest_ignore_collect(TESTS / "browser" / "test_actions.py", core) is None
    assert conftest.pytest_ignore_collect(other, config(" core ")) is True


def test_any_other_marker_expression_collects_every_file() -> None:
    other = next(path for path in sorted(TESTS.glob("test_*.py")) if path.name not in conftest.CORE)
    for markexpr in ("", "not browser and not slow and not older", "core and not slow", "(core)"):
        for path in (other, TESTS / "browser", TESTS / "support", TESTS / "test_spec.py"):
            assert conftest.pytest_ignore_collect(path, config(markexpr)) is None, (markexpr, path)


def test_ci_runs_beside_3_12_collect_every_file() -> None:
    """CI runs only the core tests on the Python versions beside 3.12, but with a marker
    expression that is not `core` alone, so every test module (and so nearly every module of
    mendari) is imported there: the collection is the check that the code imports on each
    version pyproject says it supports (a module of the standard library removed in 3.13, a
    dependency that does not import there, syntax of a later version)."""
    other = next(path for path in sorted(TESTS.glob("test_*.py")) if path.name not in conftest.CORE)
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    beside = [
        shlex.split(str(step["run"]))
        for step in workflow["jobs"]["test"]["steps"]
        if "pytest" in str(step.get("run", ""))
    ]
    assert beside != []
    assert workflow["jobs"]["test"]["strategy"]["matrix"] == {"python": ["3.11", "3.13"]}
    for run in beside:
        markexpr = run[run.index("-m") + 1]
        assert "core" in markexpr and markexpr.strip() != conftest.CORE_ONLY, run
        assert conftest.pytest_ignore_collect(other, config(markexpr)) is None, run


def test_workers_steal_work_and_no_ci_run_of_the_suite_chooses_otherwise() -> None:
    """`loadscope` kept each module's tests on one worker: the two accounts modes of the two
    organizations test, a minute or more each, ran one after the other (a 241 s straggler,
    2026-12-05). The scheduling is chosen in one place, `addopts`."""
    options = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]
    addopts = shlex.split(options["ini_options"]["addopts"])
    assert addopts[addopts.index("--dist") + 1] == "worksteal"
    runs = [
        str(step["run"])
        for path in sorted((ROOT / ".github" / "workflows").glob("*.yml"))
        for job in yaml.safe_load(path.read_text())["jobs"].values()
        for step in job.get("steps", [])
        if "pytest" in str(step.get("run", ""))
    ]
    assert any(" -n auto" in run for run in runs)
    assert [run for run in runs if "--dist" in run or "loadscope" in run] == []


def test_a_suite_that_hangs_in_ci_says_where() -> None:
    """The suite's job once printed nothing for 41 minutes at 99% and left no trace of why
    (2026-12-10). A test that hangs prints its stacks (`faulthandler_timeout`); a suite that
    hangs outside one is told to abort, which makes each of its processes print its own, with
    time left before the job is cut."""
    options = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]
    stuck_s = int(options["ini_options"]["faulthandler_timeout"])
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
    job = jobs["test-run"]
    (run,) = [
        shlex.split(str(step["run"]))
        for step in job["steps"]
        if "pytest" in str(step.get("run", ""))
    ]
    assert run[:3] == ["timeout", "--signal=ABRT", "--kill-after=1m"]
    minutes = int(run[3].removesuffix("m"))
    assert stuck_s / 60 < minutes and minutes + 5 <= job["timeout-minutes"]


# What `test (3.12)` holds beside the suite, each once, in the job `test-checks`.
BESIDE_THE_SUITE = (
    "uv run ruff check src tests scripts",
    "uv run ruff format --check src tests scripts",
    "uv run mypy src tests",
    "uv run lint-imports",
    "uv run python scripts/check_doc_snippets.py",
    'for agent in tests/fixtures/agents/*/; do uv run mendari test "$agent"; done',
)


def test_the_three_checks_main_requires_keep_their_names() -> None:
    """Main's ruleset requires `test (3.11)`, `test (3.12)` and `test (3.13)`. GitHub names a
    matrix's checks `<job> (<value>)` and any other job's by its `name`, so one job is named
    `test (3.12)` and the matrix of `test` leaves 3.12 out: two checks of one name would let
    either stand for both. The matrix has the two other versions, which run as they did."""
    names = []
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        for key, job in yaml.safe_load(path.read_text())["jobs"].items():
            matrix = job.get("strategy", {}).get("matrix", {})
            if "name" not in job and list(matrix) == ["python"]:
                names += [f"{key} ({value})" for value in matrix["python"]]
            else:
                names.append(job.get("name", key))
    assert sorted(name for name in names if name.startswith("test (")) == [
        "test (3.11)", "test (3.12)", "test (3.13)"
    ]  # fmt: skip


def test_the_3_12_check_fails_unless_every_part_and_every_check_beside_them_passed() -> None:
    """A required check that is skipped passes, and a job is skipped when one it needs failed:
    `test (3.12)` runs whatever they did, and its first step, run here as bash runs it, fails
    for every result but success. No step of theirs may fail unseen."""
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
    (whole,) = [job for job in jobs.values() if job.get("name") == "test (3.12)"]
    assert (whole["needs"], whole["if"]) == (["test-run", "test-checks"], "always()")
    first = whole["steps"][0]
    assert first["env"] == {
        "SUITE": "${{ needs.test-run.result }}",
        "CHECKS": "${{ needs.test-checks.result }}",
    }
    results = ("success", "failure", "cancelled", "skipped", "")
    for suite, checks in itertools.product(results, results):
        env = {"PATH": os.environ["PATH"], "SUITE": suite, "CHECKS": checks}
        ran = subprocess.run(["bash", "-e", "-c", first["run"]], env=env, capture_output=True)
        assert (ran.returncode == 0) == (suite == checks == "success"), (suite, checks)
    assert not any("if" in step or step.get("continue-on-error") for step in whole["steps"])
    for name in whole["needs"]:
        assert "if" not in jobs[name] and not jobs[name].get("continue-on-error"), name
        for step in jobs[name]["steps"]:
            assert not step.get("continue-on-error") or "login-action" in step["uses"], step
            assert "if" not in step or "login-action" in step.get("uses", "") or (
                step["if"] == "failure()"
            ), step  # fmt: skip
    ran_beside = [step.get("run") for step in jobs["test-checks"]["steps"]]
    everywhere = [step.get("run") for job in jobs.values() for step in job.get("steps", [])]
    for command in BESIDE_THE_SUITE:
        assert ran_beside.count(command) == 1, command
        if "check_doc_snippets" not in command:  # `quickstart` runs it too, on a clean runner
            assert everywhere.count(command) == 1, command


def test_the_3_12_check_is_of_python_3_12() -> None:
    """A matrix names its check by the version it installs; `test (3.12)` is a name written by
    hand. So each of its jobs installs 3.12, and the last holds every part's file to the version
    its own name says (`tests/support/part_runs.py`)."""
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
    for name in ("test-run", "test-checks", "test-whole"):
        (setup,) = [step for step in jobs[name]["steps"] if "setup-uv" in step.get("uses", "")]
        assert setup["with"]["python-version"] == "3.12", name
    held = shlex.split(jobs["test-whole"]["steps"][-1]["run"])
    assert jobs["test-whole"]["name"] == f"test ({held[held.index('--python') + 1]})"
