# SPDX-License-Identifier: Apache-2.0
"""The suite in parts, run side by side: `pytest --suite-part 2/6` runs the second of six.

CI runs the default suite twice on Python 3.12, on SQLite and Postgres, each time in parts on
runners of their own: plain in the job `test-run`, and under coverage.py in the job
`coverage-run`, whose tracer makes it slower and which has more parts. In one job the plain
suite took 46 to 62 minutes and twice in 12 runs passed its 75 (2026-12-18). The check
`test (3.12)` waits for every plain part, and the job `coverage` for every measured one, whose
data it puts together.

A test file belongs to one part, chosen from its path in the repository (its CRC-32, modulo the
number of parts): every process of a run (each pytest-xdist worker collects for itself) chooses
the same tests, a file's tests stay in one part, and a file added or removed moves no other.
Within a part, pytest-xdist schedules by `worksteal` (`pyproject.toml`): a file's tests may run on
several of the part's workers, and each of them builds the module's fixtures for itself. The
parts of a number partition the suite: each file is in exactly one of them.

An option, not an environment variable: the suite starts pytest in subprocesses of its own
(`tests/test_lock_ratchet.py`), which inherit the environment and would split their own runs.
A part is not a whole run: the pin of what a writer writes does not ask it for every key it
holds (`tests/support/writer_pin.py`, `whole_run`). The plain parts each leave what they saw, and
are asked together (`--part-report`, `tests/support/part_runs.py`).
"""

from __future__ import annotations

import re
import zlib
from pathlib import Path

import pytest

OPTION = "--suite-part"
ROOT = Path(__file__).resolve().parents[2]
_PART = re.compile(r"([1-9][0-9]*)/([1-9][0-9]*)")


def parse(text: str) -> tuple[int, int]:
    """`k/n`, the k-th of n parts, counted from 1."""
    found = _PART.fullmatch(text.strip())
    if found is None or int(found[1]) > int(found[2]):
        raise pytest.UsageError(f"{OPTION} is k/n, the k-th of n parts (1 <= k <= n), not {text!r}")
    return int(found[1]), int(found[2])


def part_of(path: Path, parts: int) -> int:
    """The part of `parts` a test file belongs to, counted from 1."""
    name = path.resolve().relative_to(ROOT).as_posix()
    return zlib.crc32(name.encode("utf-8")) % parts + 1


def chosen(config: pytest.Config) -> tuple[int, int] | None:
    """The part this run is told to run, or None for the whole suite."""
    given = config.getoption("suite_part", default=None)
    return None if given is None else parse(given)
