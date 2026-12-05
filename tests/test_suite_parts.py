# SPDX-License-Identifier: Apache-2.0
"""The suite in parts (`pytest --suite-part k/n`, `tests/support/suite_parts.py`), as CI's job
`coverage-run` runs it under coverage.py: the parts of a number partition the suite's test
files, a run in parts collects its part and nothing else, a part that is not k/n stops the run,
and a run in parts is not a whole run for the pin of what a writer writes."""

from __future__ import annotations

import subprocess
import sys
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.support import suite_parts, writer_pin

ROOT = Path(__file__).resolve().parents[1]
FILES = sorted((ROOT / "tests").glob("test_*.py"))


def test_a_part_is_k_of_n_counted_from_one() -> None:
    assert suite_parts.parse("1/3") == (1, 3)
    assert suite_parts.parse(" 3/3 ") == (3, 3)
    for wrong in ("0/3", "4/3", "1/0", "1-3", "x", "", "-1/3", "1/3/5"):
        with pytest.raises(pytest.UsageError, match="the k-th of n parts"):
            suite_parts.parse(wrong)


@pytest.mark.parametrize("parts", [1, 2, 3, 4])
def test_the_parts_of_a_number_partition_the_test_files(parts: int) -> None:
    """Every test file is in exactly one part, and each part has some: run side by side, the
    parts run the whole suite, once."""
    chosen = {path: suite_parts.part_of(path, parts) for path in FILES}
    assert set(chosen.values()) == set(range(1, parts + 1))
    assert all(1 <= part <= parts for part in chosen.values())


def test_a_file_s_part_is_read_from_its_path_in_the_repository() -> None:
    """The same in every process and on every machine: a file's path from the repository's
    root, never where the checkout is, and never Python's own hash, which a process seeds."""
    path = ROOT / "tests" / "test_policy.py"
    assert suite_parts.part_of(path, 7) == zlib.crc32(b"tests/test_policy.py") % 7 + 1
    assert suite_parts.part_of(path.parent / ".." / "tests" / path.name, 7) == (
        suite_parts.part_of(path, 7)
    )


def collected(*arguments: str) -> subprocess.CompletedProcess[str]:
    """A run that only collects (quiet by the project's `addopts`: a test's id a line)."""
    return subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-p", "no:cacheprovider", *arguments],
        cwd=ROOT, capture_output=True, text=True,
    )  # fmt: skip


def test_a_run_in_parts_collects_its_part_and_nothing_else() -> None:
    names = ("test_policy.py", "test_gate.py", "test_patterns.py")
    files = [ROOT / "tests" / name for name in names]
    parts = {path: suite_parts.part_of(path, 2) for path in files}
    assert set(parts.values()) == {1, 2}, "the example needs a file in each part"
    for number in (1, 2):
        ran = collected("--suite-part", f"{number}/2", *map(str, files))
        assert ran.returncode == 0, ran.stdout + ran.stderr
        seen = {line.split("::")[0] for line in ran.stdout.splitlines() if "::" in line}
        assert seen == {
            path.relative_to(ROOT).as_posix() for path, part in parts.items() if part == number
        }


def test_a_part_that_is_not_k_of_n_stops_the_run() -> None:
    ran = collected("--suite-part", "4/3", str(ROOT / "tests" / "test_policy.py"))
    assert ran.returncode == pytest.ExitCode.USAGE_ERROR
    assert "--suite-part is k/n, the k-th of n parts (1 <= k <= n), not '4/3'" in ran.stderr


def test_a_run_in_parts_is_not_a_whole_run_for_the_writer_pin() -> None:
    """The pin asks a whole run for every key it holds; a part saw only some of them."""

    def config(part: str | None) -> pytest.Config:
        option = SimpleNamespace(
            markexpr=writer_pin.DEFAULT_MARKS,
            keyword="",
            lf=False,
            failedfirst=False,
            deselect=None,
            suite_part=part,
        )
        return SimpleNamespace(args=[str(ROOT / "tests")], option=option)  # type: ignore[return-value]

    assert writer_pin.whole_run(config(None))
    assert not writer_pin.whole_run(config("2/3"))
