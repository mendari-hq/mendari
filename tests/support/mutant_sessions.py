# SPDX-License-Identifier: Apache-2.0
"""What a session of a mutant's tests says of itself, for `scripts/check_mutants.py`, which takes
a verdict only from it.

mutmut reads a mutant's verdict from the exit code of the process it forks for the mutant's
tests, and its own code raising in that process before any test runs exits 1, as a failing test
does: under a CPU-time limit lower than the one mutmut asks for, `resource.setrlimit` raised
there, and a survivor read as killed with no test run (the second re-check of the tests'
measures). So each session under a mutant writes, as it ends, what pytest says of it: its exit
status, how many of its tests failed (an error in a test's setup or teardown is a failure) and
were collected, and how long the session ran, from its start to its end. A process that never
ran a session writes nothing, and the check takes no verdict from it.

The report is written where `MENDARI_MUTANT_REPORT` names (the check's own sessions), or, under
mutmut (`MUTANT_UNDER_TEST` naming a mutant), to `mendari-sessions/<mutant>.json` in the
session's root folder, mutmut's `mutants/`. Never by a pytest-xdist worker (the controller's
session is the one), and never by a session that only collects, which tests nothing. Loaded by
`tests/conftest.py` (`pytest_plugins`), or on its own (`-p tests.support.mutant_sessions`)."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Generator
from pathlib import Path

import pytest

FORMAT = "mendari-mutant-session/1"
FOLDER = "mendari-sessions"
# What mutmut's name of a mutant holds, and none of the names it gives its other sessions
# ("stats", "fail", "list_all_tests", and "" for the tests on the code as it is).
MARK = "__mutmut_"


def report_path(config: pytest.Config) -> Path | None:
    """Where this session's report is written; None for a session that writes none."""
    if hasattr(config, "workerinput"):
        return None
    named = os.environ.get("MENDARI_MUTANT_REPORT", "").strip()
    if named:
        return Path(named)
    mutant = os.environ.get("MUTANT_UNDER_TEST", "")
    if MARK in mutant:
        return config.rootpath / FOLDER / f"{mutant}.json"
    return None


def pytest_configure(config: pytest.Config) -> None:
    path = report_path(config)
    if path is not None:
        config.pluginmanager.register(SessionReport(path), "mutant-session")


class SessionReport:
    """Writes one session's report as it ends (registered as a session under a mutant starts)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.started = time.monotonic()

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionstart(self, session: pytest.Session) -> None:
        self.started = time.monotonic()

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> Generator[None, None, None]:
        # Around every other hook of the session's end, one of which may set its exit status
        # (the pin of what a writer writes does): what is written is what pytest then returns.
        outcome = yield
        if not session.config.option.collectonly:
            self.write(session)
        return outcome

    def write(self, session: pytest.Session) -> None:
        said = {
            "format": FORMAT,
            "mutant": os.environ.get("MUTANT_UNDER_TEST", ""),
            "exitstatus": int(session.exitstatus),
            "failed": session.testsfailed,
            "collected": session.testscollected,
            "seconds": time.monotonic() - self.started,
        }
        part = self.path.with_name(f"{self.path.name}.{os.getpid()}.part")
        try:  # whole or not at all; and nothing here may end the session's tests
            self.path.parent.mkdir(parents=True, exist_ok=True)
            part.write_text(json.dumps(said), encoding="utf-8")
            os.replace(part, self.path)
        except OSError:
            return  # no report: the check runs the mutant again alone, or gives no verdict
