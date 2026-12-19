# SPDX-License-Identifier: Apache-2.0
"""How long code may take, where a test holds it to a time: `time_bound(seconds)`.

A test that holds code to an upper bound of time (a budget refused in under 6 s, health
answering in 0.1 s) measures the code as it runs. CI's job `coverage-run` runs the suite under
coverage.py's tracer, which makes Python code slower, and more so the more of it there is: the
whole suite 1.8 times (21.6 minutes against 12.0, 2026-11-29), and a walk over two million
values past its 6 s bound. A bound would fail there for the measuring, not for the code.

So a bound is the time written in a process coverage.py does not measure (the job
`test-run`, which holds every bound, and a developer's run), and none in one it measures, where a
test still runs every line and holds everything else it asserts. A lower bound (a wait that must
last) is written as it is: no tracer makes a wait shorter.
"""

from __future__ import annotations

import math
import sys


def measured() -> bool:
    """Whether coverage.py measures this process (`coverage run`, or a process it started)."""
    coverage = sys.modules.get("coverage")
    return coverage is not None and coverage.Coverage.current() is not None


def time_bound(seconds: float) -> float:
    """`seconds` in a process coverage.py does not measure; no bound in one it does."""
    return math.inf if measured() else seconds
