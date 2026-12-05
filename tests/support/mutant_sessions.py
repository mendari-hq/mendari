# SPDX-License-Identifier: Apache-2.0
"""What a session of a mutant's tests says of itself, for `scripts/check_mutants.py`, which takes
a verdict only from it.

mutmut reads a mutant's verdict from the exit code of the process it forks for the mutant's
tests, and its own code raising in that process before any test runs exits 1, as a failing test
does: under a CPU-time limit lower than the one mutmut asks for, `resource.setrlimit` raised
there, and a survivor read as killed with no test run (the second re-check of the tests'
measures). So each session under a mutant writes, as it ends, what pytest says of it: its exit
status, how many of its tests failed (an error in a test's setup or teardown is a failure) and
were collected, and how long the session ran. A process that never ran a session writes
nothing, and the check takes no verdict from it.

A report is tied to the run of mutmut that wrote it, never to a time: mutmut runs its "forced
fail" session (`MUTANT_UNDER_TEST` set to `fail`) once a run, in its own process, before it
forks a process for any mutant. That session names the run (`RUN_VARIABLE`, written beside the
reports as `RUN`), every mutant's process forked after it inherits the name, and its report
carries it. The report of another run of the same mutant, left in a `mutants/` mutmut reused,
carries another name, and confirms nothing of this run.

The report is written where `MENDARI_MUTANT_REPORT` names (the check's own sessions, each in a
folder of its own), or, under mutmut (`MUTANT_UNDER_TEST` naming a mutant), to
`mendari-sessions/<mutant>.json` in the session's root folder, mutmut's `mutants/`. Never by a
pytest-xdist worker (the controller's session is the one), and never by a session that only
collects, which tests nothing. Loaded by `tests/conftest.py` (`pytest_plugins`), or on its own
(`-p tests.support.mutant_sessions`)."""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

FORMAT = "mendari-mutant-session/1"
FOLDER = "mendari-sessions"
RUN = "run.json"
RUN_VARIABLE = "MENDARI_MUTATION_RUN"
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
    forced_fail = os.environ.get("MUTANT_UNDER_TEST") == "fail"  # mutmut's, once a run
    checks_own = os.environ.get("MENDARI_MUTANT_REPORT", "").strip()
    if forced_fail and not checks_own and not hasattr(config, "workerinput"):
        name_the_run(config.rootpath / FOLDER)
    path = report_path(config)
    if path is not None:
        config.pluginmanager.register(SessionReport(path), "mutant-session")


def name_the_run(folder: Path) -> None:
    """Name the run of mutmut this forced-fail session belongs to: in this process, which forks
    every mutant's process after it, and beside the reports, where the check reads it."""
    run = uuid.uuid4().hex
    os.environ[RUN_VARIABLE] = run
    written(folder / RUN, {"format": FORMAT, "run": run})


def written(path: Path, said: dict[str, Any]) -> None:
    """`said` written to `path` whole, or not at all; nothing here may end a session's tests
    (no report: the check runs the mutant again alone, or gives no verdict)."""
    part = path.with_name(f"{path.name}.{os.getpid()}.part")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        part.write_text(json.dumps(said), encoding="utf-8")
        os.replace(part, path)
    except OSError:
        return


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
            said = {
                "format": FORMAT,
                "mutant": os.environ.get("MUTANT_UNDER_TEST", ""),
                "run": os.environ.get(RUN_VARIABLE),
                "exitstatus": int(session.exitstatus),
                "failed": session.testsfailed,
                "collected": session.testscollected,
                "seconds": time.monotonic() - self.started,
            }
            written(self.path, said)
        return outcome
