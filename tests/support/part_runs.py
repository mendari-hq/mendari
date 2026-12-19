# SPDX-License-Identifier: Apache-2.0
"""What the parts of one run of the suite saw, put together, and the checks only a whole run
makes, made over all of them.

CI runs the 3.12 suite in parts, each on a runner of its own (`--suite-part k/n`,
`tests/support/suite_parts.py`), and no part saw what the suite wrote. Two checks ask that of a
whole run: a key a pin holds that nothing written carried fails, with the kinds and documents
nothing wrote said (`tests/support/writer_pin.py`); and the lock ratchet's baselines that are too
high, or name a site that no longer runs, are said (`tests/lock_ratchet.py`). So each part leaves
what its run saw in a file:

    uv run pytest -n auto --suite-part 2/4 --part-report suite-part-2.json

and the job `test (3.12)` reads the folder they were all put in:

    uv run python -m tests.support.part_runs FOLDER --parts 4 --python 3.12

It first holds the files to be one run of the whole suite: each part from 1 to n there once, in a
file whose digest is its own, from this checkout's commit, of that number of parts, on that
version of Python, with every test passed, nothing selected but the part, and the ratchet
counting; every part collected the same tests, and the tests the parts kept add up to them.
Otherwise it says what is wrong, compares nothing and fails. A test is in one part only
(`suite_parts.part_of`), so the sum says that none was left out. Then it makes the whole run's
comparisons, as the end of an unsplit run does.

A part GitHub ran again leaves a file of each attempt, and its last is read: "Re-run failed jobs"
runs only some parts again, so the parts of one run may be of several attempts.

Every other check at the end of a run is of each process alone, and each part makes it whole: a
key, a kind or a value a pin does not hold, a site over its baseline, a row that breaks its schema
(`tests/support/stored_contracts.py`), an agent of the repository left changed. The layouts' own
runs (`tests/support/layout_hook.py`) are never in parts.

An option, not an environment variable, as `--suite-part` is and for its reason; without it a run
leaves nothing."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
from collections.abc import Generator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.support import suite_parts, writer_pin

# `tests.lock_ratchet` is imported where it is used: it is a plugin, which pytest must be the
# first to import (`tests/conftest.py` imports this module before).

OPTION = "--part-report"
FORMAT = "mendari.suite-part/1"
ROOT = Path(__file__).resolve().parents[2]
Run = dict[str, Any]
FIELDS = {
    "commit", "part", "parts", "attempt", "python", "exitstatus", "default", "collected", "kept",
    "pins", "lock",
}  # fmt: skip
# Said when the comparison fails: in GitHub's other choice only this job would run again.
AGAIN = (
    'To run the suite again choose "Re-run all jobs": "Re-run failed jobs" reads these files again.'
)


def head() -> str:
    """The commit this checkout is at."""
    ran = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"], cwd=ROOT, capture_output=True, text=True
    )
    if ran.returncode != 0:
        raise pytest.UsageError(f"git cannot say which commit this is: {ran.stderr.strip()}")
    return ran.stdout.strip()


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def sealed(run: Mapping[str, Any]) -> str:
    """A part's file: what its run saw, with the digest that says the file is whole."""
    return json.dumps({"format": FORMAT, "sha256": digest(run), "run": run}, sort_keys=True) + "\n"


# -- in a part's run ---------------------------------------------------------------------------


class Report:
    """The plugin of a run given `--part-report`, in each of its processes."""

    def __init__(self, config: pytest.Config, path: Path, part: tuple[int, int]) -> None:
        self.config = config
        self.path = path
        self.part = part
        self.controls = not hasattr(config, "workerinput")
        self.commit = head() if self.controls else ""
        self.collections: list[Any] = []  # what each process collected: they must agree
        self.lost = 0  # workers that ended without saying what they saw

    def collected(self, before: Sequence[str], kept: int) -> None:
        """The tests collected, before any was left out, and how many of them the part kept."""
        self.collections.append([len(before), digest(sorted(before)), kept])

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: Any) -> None:
        told = getattr(node, "workeroutput", {}).get("part_report")
        if told:
            self.collections.extend(told)
        else:
            self.lost += 1

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> Generator[None, None, None]:
        """Around every other hook of the end of the run: the exit status is then the last."""
        if not self.controls:
            self.config.workeroutput["part_report"] = self.collections  # type: ignore[attr-defined]
        yield
        if self.controls:
            self.path.write_text(sealed(self._run(int(session.exitstatus))), encoding="utf-8")

    def _run(self, exitstatus: int) -> Run:
        agreed = self.collections[0] if self.collections else [0, "", 0]
        if self.lost or any(each != agreed for each in self.collections):
            exitstatus = exitstatus or int(pytest.ExitCode.INTERNAL_ERROR)
        ratchet = self.config.pluginmanager.get_plugin("mendari-lock-ratchet")
        tests, names, kept = agreed
        return {
            "commit": self.commit,
            "part": self.part[0],
            "parts": self.part[1],
            "attempt": int(os.environ.get("GITHUB_RUN_ATTEMPT") or 1),
            "python": ".".join(platform.python_version_tuple()[:2]),
            "exitstatus": exitstatus,
            "default": writer_pin.default_run(self.config) and not self.config.option.collectonly,
            "collected": {"tests": tests, "sha256": names},
            "kept": kept,
            "pins": json.loads(writer_pin.seen_as_json()),
            "lock": None if ratchet is None else ratchet.held(),
        }


_NAME = "mendari-part-report"


def configure(config: pytest.Config) -> None:
    given = config.getoption("part_report", default=None)
    if given is None:
        return
    part = suite_parts.chosen(config)
    if part is None:
        raise pytest.UsageError(f"{OPTION} is what a part of the suite leaves: give --suite-part")
    config.pluginmanager.register(Report(config, Path(given).resolve(), part), _NAME)


def collected(config: pytest.Config, before: Sequence[str], kept: int) -> None:
    report = config.pluginmanager.get_plugin(_NAME)
    if report is not None:
        report.collected(before, kept)


# -- once every part ran -----------------------------------------------------------------------


def read(path: Path) -> Run:
    """A part's file, or a `ValueError` that says why it is not one."""
    try:
        document = json.loads(path.read_bytes())
    except ValueError:
        raise ValueError("damaged: it is not JSON") from None
    if not isinstance(document, dict) or document.get("format") != FORMAT:
        raise ValueError(f"it is not a {FORMAT} file")
    run = document.get("run")
    if set(document) != {"format", "sha256", "run"} or document["sha256"] != digest(run):
        raise ValueError("damaged: its digest is not that of what it holds")
    if not isinstance(run, dict) or set(run) != FIELDS:
        raise ValueError("it does not hold what a part's run saw")
    return run


def _not_of_the_run(run: Run, parts: int, commit: str, python: str) -> list[str]:
    """Why a part's file is none of a passed run of `parts` parts at `commit` on `python`."""
    wrong = []
    if run["commit"] != commit:
        wrong.append(f"it ran at commit {run['commit']}, not {commit}")
    if run["parts"] != parts:
        wrong.append(f"it is of {run['parts']} parts, not {parts}")
    if run["python"] != python:
        wrong.append(f"it ran on Python {run['python']}, not {python}")
    if run["exitstatus"] != 0:
        wrong.append(f"its run did not pass (exit status {run['exitstatus']})")
    if not run["default"]:
        wrong.append("its run selected less than the part, or collected only")
    if not (run["lock"] or {}).get("sites"):
        wrong.append("its run counted no session under the chain's lock (MENDARI_LOCK_RATCHET)")
    return wrong


def gather(folder: Path, parts: int, commit: str, python: str) -> tuple[list[Run], list[str]]:
    """The parts' runs, in order, each of its last attempt, and why they are not one run of the
    whole suite (nothing when they are)."""
    held: dict[int, Run] = {}
    problems = []
    for path in sorted(path for path in folder.rglob("*") if not path.is_dir()):
        name = path.relative_to(folder).as_posix()
        try:
            run = read(path)
        except ValueError as error:
            problems.append(f"{name}: {error}")
            continue
        problems += [f"{name}: {why}" for why in _not_of_the_run(run, parts, commit, python)]
        part, attempt = run["part"], run["attempt"]
        if part in held and held[part]["attempt"] == attempt:
            problems.append(f"{name}: part {part} is there twice, of attempt {attempt}")
        if part not in held or held[part]["attempt"] < attempt:
            held[part] = run
    expected = set(range(1, parts + 1))
    problems += [f"part {part} of {parts} left no file" for part in sorted(expected - set(held))]
    problems += [f"there is no part {part} of {parts}" for part in sorted(set(held) - expected)]
    runs = [held[part] for part in sorted(held)]
    if not problems:
        if len({digest(run["collected"]) for run in runs}) != 1:
            problems.append("the parts did not collect the same tests")
        else:
            tests, kept = runs[0]["collected"]["tests"], sum(run["kept"] for run in runs)
            if kept != tests or not tests:
                problems.append(f"the parts kept {kept} of the {tests} tests collected")
    return runs, problems


def compare(runs: Sequence[Run]) -> tuple[bool, list[str]]:
    """The whole run's comparisons over the parts': whether they fail, and the lines to say."""
    from tests import lock_ratchet

    seen, values = writer_pin.nothing_seen()
    for run in runs:
        writer_pin.merge(json.dumps(run["pins"]), seen, values)
    failed = False
    lines: list[str] = []
    for store, mark in writer_pin.marks().items():
        wrong, said = writer_pin.against_pin(
            store, mark, seen[store], values[store], whole=True, passed=True
        )
        failed, lines = failed or wrong, [*lines, *said]
    sites, _ = lock_ratchet.merged(run["lock"] for run in runs)
    baselines = lock_ratchet.read_baselines(lock_ratchet.BASELINE)
    failed = failed or lock_ratchet.judge(sites, baselines).failed
    return failed, [*lines, *lock_ratchet.report(sites, baselines)]


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tests.support.part_runs",
        description="Hold the parts of one run of the suite to what a whole run is held to.",
    )
    parser.add_argument("folder", type=Path, help="where every part's file was put, and no other")
    parser.add_argument("--parts", type=int, required=True, help="how many parts the suite ran in")
    parser.add_argument("--python", required=True, help="the version they ran on, such as 3.12")
    given = parser.parse_args(arguments)
    runs, problems = gather(given.folder, given.parts, head(), given.python)
    if problems:
        print("the parts are not one run of the whole suite, and nothing was compared:")
        print("\n".join(f"  {problem}" for problem in problems))
        print(AGAIN)
        return 1
    failed, lines = compare(runs)
    print("\n".join(lines))
    print("read: " + ", ".join(f"part {run['part']} of attempt {run['attempt']}" for run in runs))
    print(
        f"{given.parts} parts, {runs[0]['collected']['tests']} tests collected, each in one part: "
        + ("the whole run's comparisons FAIL" if failed else "the whole run's comparisons hold")
    )
    if failed:
        print(AGAIN)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
