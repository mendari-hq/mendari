# SPDX-License-Identifier: Apache-2.0
"""An environment a test builds for a process it starts, measured as every other process is.

coverage.py measures each Python process the suite starts (`[tool.coverage.run]` in
pyproject.toml, `patch = ["subprocess"]`): the child inherits `COVERAGE_PROCESS_CONFIG`, and the
`.pth` file coverage.py installs starts measuring in it. A test that gives a child an
environment built from nothing (a runner's, an MCP client's), with none of this machine's
settings, passes coverage.py's own on with `measured(environment)`: nothing else. A child that
runs another release's code (`tests/support/older.py`) is not this checkout's to measure, and
keeps an environment of its own.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

import coverage


def measured(environment: Mapping[str, str]) -> dict[str, str]:
    """`environment`, and this process's coverage.py settings (`COVERAGE_*`), where it has any."""
    found = {name: value for name, value in os.environ.items() if name.startswith("COVERAGE_")}
    return {**environment, **found}


def save_measured() -> None:
    """Write what coverage.py has measured in this process so far, where it measures any.

    A pytest-xdist worker calls it before it says it is done (`tests/conftest.py`). From then the
    run waits ten seconds for the worker to end and kills it, and coverage.py writes only as the
    last thing a process does: on 2026-12-21 a loaded machine killed one of four workers first
    (run 50758993924), every test passed, and its measurements were lost. What the worker still
    runs after this is written as it ends, as before.
    """
    measuring = coverage.Coverage.current()
    if measuring is not None:
        measuring.save()
