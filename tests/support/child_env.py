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


def measured(environment: Mapping[str, str]) -> dict[str, str]:
    """`environment`, and this process's coverage.py settings (`COVERAGE_*`), where it has any."""
    found = {name: value for name, value in os.environ.items() if name.startswith("COVERAGE_")}
    return {**environment, **found}
