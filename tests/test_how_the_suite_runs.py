# SPDX-License-Identifier: Apache-2.0
"""How the suite runs: the edit loop and the workers.

- The edit loop, `uv run pytest -m core` (`tests/conftest.py`, `CORE`): one list names its
  files, no file marks a test core itself, and `-m core` alone collects those files and nothing
  else, so it selects the same tests a whole collection would, without importing the rest.
- With `-n`, pytest-xdist schedules by `worksteal` (`pyproject.toml`, `addopts`), and no CI
  run of the suite chooses another."""

from __future__ import annotations

import re
import shlex
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

from tests import conftest

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
# `pytest.mark.core` in any spelling a file could use: a module's `pytestmark`, a decorator, a
# parameter's `marks`, `mark . core`.
MARKED_CORE = re.compile(r"\bmark\s*\.\s*core\b")


def config(markexpr: str) -> Any:
    """What the hook reads of pytest's configuration."""
    return SimpleNamespace(getoption=lambda name, default=None: {"markexpr": markexpr}[name])


def test_every_file_the_core_list_names_is_a_test_file_in_tests() -> None:
    assert all((TESTS / name).is_file() and name.startswith("test_") for name in conftest.CORE)


def test_no_test_file_marks_a_test_core_itself() -> None:
    """A test file that marked its own tests core would be collected by a whole run's `-m core`
    and never by the loop's, which reads the list: the list is the one place."""
    marking = sorted(
        path.relative_to(ROOT).as_posix()
        for path in TESTS.rglob("*.py")
        if path.name != "conftest.py"
        and path != Path(__file__).resolve()
        and MARKED_CORE.search(path.read_text(encoding="utf-8"))
    )
    assert marking == []
    assert MARKED_CORE.search("pytestmark = pytest.mark.core")
    assert MARKED_CORE.search("pytest.param(1, marks=pytest.mark . core)")
    assert not MARKED_CORE.search("pytest.mark.core_dump")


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
