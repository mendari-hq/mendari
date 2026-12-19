# SPDX-License-Identifier: Apache-2.0
"""The suite in parts (`pytest --suite-part k/n`, `tests/support/suite_parts.py`), as CI's jobs
`test-run`, plain, and `coverage-run`, under coverage.py, run it: the parts of a number partition
the suite's test files, a run in parts collects its part and nothing else, a part that is not k/n
stops the run, a run in parts is not a whole run for the pin of what a writer writes, and the
workflow runs every part of the number it names. What the parts are asked together:
`tests/test_part_runs.py`."""

from __future__ import annotations

import subprocess
import sys
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests.support import suite_parts, writer_pin

ROOT = Path(__file__).resolve().parents[1]
FILES = sorted((ROOT / "tests").glob("test_*.py"))
JOBS = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
IN_PARTS = {
    name: job
    for name, job in JOBS.items()
    if any("--suite-part" in str(step.get("run", "")) for step in job.get("steps", []))
}


def test_a_part_is_k_of_n_counted_from_one() -> None:
    assert suite_parts.parse("1/3") == (1, 3)
    assert suite_parts.parse(" 3/3 ") == (3, 3)
    for wrong in ("0/3", "4/3", "1/0", "1-3", "x", "", "-1/3", "1/3/5"):
        with pytest.raises(pytest.UsageError, match="the k-th of n parts"):
            suite_parts.parse(wrong)


@pytest.mark.parametrize("parts", [1, 2, 3, 4, 5, 6])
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
    assert writer_pin.default_run(config("2/3"))  # nothing else was selected


def test_the_workflow_runs_every_part_of_the_number_it_names() -> None:
    """Each job that runs the suite in parts runs each part once, side by side, of the number it
    tells pytest; and that number is one the files are shown to be partitioned by above."""
    assert set(IN_PARTS) == {"test-run", "coverage-run"}
    for name, job in IN_PARTS.items():
        parts = job["env"]["PARTS"]
        assert 2 <= parts <= 6, name
        assert job["strategy"] == {
            "fail-fast": False, "matrix": {"part": list(range(1, parts + 1))}
        }, name  # fmt: skip
        (run,) = [step for step in job["steps"] if "--suite-part" in step.get("run", "")]
        assert run["env"] == {"PART": "${{ matrix.part }}"}, name
        assert run["run"].count('--suite-part "$PART/$PARTS"') == 1, name


def test_each_part_leaves_what_it_saw_and_the_last_job_reads_every_one() -> None:
    """A part's file is kept or the part fails; `test (3.12)` takes each in a folder of its own
    (put in one, a file of the same name would hide another) and asks for as many as there are.
    The name says the attempt: of two artifacts of one name the download keeps one, by its id,
    which need not be the last (`gather` reads a part's last attempt). They are kept as long as
    GitHub lets a run be run again, 30 days, or a part run again late would miss the others'."""
    run, whole = JOBS["test-run"], JOBS["test-whole"]
    (suite,) = [step["run"] for step in run["steps"] if "--suite-part" in step.get("run", "")]
    assert suite.endswith(' --part-report "$RUNNER_TEMP/suite-part-$PART.json"')
    (kept,) = [step for step in run["steps"] if "upload-artifact" in step.get("uses", "")]
    assert kept["with"]["path"] == "${{ runner.temp }}/suite-part-${{ matrix.part }}.json"
    assert kept["with"]["name"] == (
        "suite-part-${{ matrix.part }}-attempt-${{ github.run_attempt }}"
    )
    assert kept["with"]["retention-days"] == 30
    assert kept["with"]["if-no-files-found"] == "error"
    (fetched,) = [step for step in whole["steps"] if "download-artifact" in step.get("uses", "")]
    assert fetched["with"] == {
        "pattern": "suite-part-*", "path": "${{ runner.temp }}/suite-parts"
    }  # fmt: skip
    assert whole["env"] == {"PARTS": run["env"]["PARTS"]}
    assert whole["steps"][-1]["run"] == (
        'uv run python -m tests.support.part_runs "$RUNNER_TEMP/suite-parts" --parts "$PARTS"'
        " --python 3.12"
    )
