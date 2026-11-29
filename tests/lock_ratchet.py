# SPDX-License-Identifier: Apache-2.0
"""A ratchet over every exclusive session the suite runs on Postgres.

An exclusive session holds the chain's lock from the statement that takes it to its commit, and
every other writer of the deployment waits meanwhile: one round trip to the database for each
statement it runs there, and one for the commit. This plugin records, for each **site** that
opens one (the function, as `module:qualified name`; a store's own open, which makes or checks
its schema under the same lock, as `... [open]`), the most statements one of its sessions ran
between the lock and the commit, and holds that to `tests/baselines/lock_ratchet.json`.

Off unless `MENDARI_LOCK_RATCHET` is set, for a run on Postgres (`MENDARI_TEST_DATABASE_URL`):

    MENDARI_LOCK_RATCHET=check uv run pytest -n 6    # or 1: hold the run to the baseline
    MENDARI_LOCK_RATCHET=update uv run pytest -n 6   # write the baseline from the whole suite

`check` fails the run, with the list, when a site ran more statements under the lock than its
baseline says or has no baseline; each line names the test that drove it there. A site that ran
fewer, or did not run, is only said: one test file exercises few sites, so only a run of the
whole suite can tell that a baseline is too high, and `update` on such a run lowers it.

Only the product's sites are held (`mendari.`): a test that opens an exclusive session of its
own is counted and left out. What a server started in another process does is not seen.

Under `pytest-xdist` each worker writes what it saw to a file of its own and the controller
merges them. A pytest started by a test (tests/test_isolation.py) writes beside them and judges
nothing: the session that started the run does, once. The counter is
`tests/support/round_trips.py`.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests.support import round_trips
from tests.support.round_trips import SessionTrips

ROOT = Path(__file__).resolve().parents[1]
ENV = "MENDARI_LOCK_RATCHET"
# Where the run's processes write what they saw: set by the session that started the run.
DIR_ENV = "MENDARI_LOCK_RATCHET_DIR"
# Another baseline file than the repository's (the plugin's own tests use one).
BASELINE_ENV = "MENDARI_LOCK_RATCHET_BASELINE"
BASELINE = ROOT / "tests" / "baselines" / "lock_ratchet.json"
FORMAT = "mendari-lock-ratchet/1"
PRODUCT = "mendari."
WORST = 10
ABOUT = (
    "For each function of the product that opens an exclusive session on Postgres, the most "
    "statements one of its sessions ran between taking the chain's lock and its commit, over "
    "the whole suite (tests/lock_ratchet.py). Written by MENDARI_LOCK_RATCHET=update on a run "
    "of the whole suite on Postgres; a run that exceeds a figure, or meets a site that is not "
    "here, fails."
)

Seen = dict[str, tuple[int, str]]  # site -> (statements under the lock, the test that ran them)


@dataclass
class Verdict:
    """A run against the baseline. `over` and `new` fail it."""

    over: list[str] = field(default_factory=list)  # ran more than the baseline says
    new: list[str] = field(default_factory=list)  # no baseline
    under: list[str] = field(default_factory=list)  # ran fewer
    unseen: list[str] = field(default_factory=list)  # in the baseline, not run

    @property
    def failed(self) -> bool:
        return bool(self.over or self.new)


def merge(files: Iterable[Path]) -> tuple[Seen, int]:
    """What every process of the run saw, as one: for each site the most any of them saw, and
    how many exclusive sessions the tests' own code opened."""
    seen: Seen = {}
    other = 0
    for path in files:
        wrote = json.loads(path.read_text(encoding="utf-8"))
        other += wrote["other"]
        for site, (statements, test) in wrote["sites"].items():
            if statements > seen.get(site, (-1, ""))[0]:
                seen[site] = (statements, test)
    return seen, other


def judge(seen: Mapping[str, tuple[int, str]], baseline: Mapping[str, int]) -> Verdict:
    verdict = Verdict()
    for site in sorted(seen):
        statements = seen[site][0]
        if site not in baseline:
            verdict.new.append(site)
        elif statements > baseline[site]:
            verdict.over.append(site)
        elif statements < baseline[site]:
            verdict.under.append(site)
    verdict.unseen = sorted(set(baseline) - set(seen))
    return verdict


def read_baseline(path: Path) -> dict[str, int]:
    if not path.is_file():
        return {}
    held = json.loads(path.read_text(encoding="utf-8"))
    if held.get("format") != FORMAT:
        raise pytest.UsageError(f"{path} is not a {FORMAT} file")
    return dict(held["sites"])


def write_baseline(path: Path, seen: Mapping[str, tuple[int, str]]) -> None:
    """A site a line, by name, so that a change of one figure is a change of one line."""
    sites = ",\n".join(f"    {json.dumps(site)}: {seen[site][0]}" for site in sorted(seen))
    head = json.dumps({"format": FORMAT, "about": ABOUT}, indent=2)[:-2]
    path.write_text(f'{head},\n  "sites": {{\n{sites}\n  }}\n}}\n', encoding="utf-8")


def distribution(sites: Mapping[str, int]) -> list[str]:
    """How many sites, the largest, and the worst of them."""
    if not sites:
        return ["no site opened an exclusive session"]
    worst = sorted(sites.items(), key=lambda item: (-item[1], item[0]))
    lines = [
        f"{len(sites)} sites open an exclusive session; the most statements one ran between "
        f"the chain's lock and its commit: {worst[0][1]}"
    ]
    lines += [f"  {statements:4}  {site}" for site, statements in worst[:WORST]]
    return lines


def report(seen: Mapping[str, tuple[int, str]], baseline: Mapping[str, int]) -> list[str]:
    """What to say of a run held to the baseline."""
    verdict = judge(seen, baseline)
    lines = distribution({site: statements for site, (statements, _) in seen.items()})
    for site in verdict.over:
        statements, test = seen[site]
        lines.append(
            f"OVER  {site}: {statements} statements under the lock, baseline {baseline[site]} "
            f"({test or 'outside a test'})"
        )
    for site in verdict.new:
        statements, test = seen[site]
        lines.append(
            f"NEW   {site}: {statements} statements under the lock and no baseline "
            f"({test or 'outside a test'})"
        )
    if verdict.failed:
        lines.append(
            "Each statement under the chain's lock is a round trip every other writer waits "
            "for. Take the statement out of the lock, or, if it is meant, raise or add the "
            f"site in {BASELINE.relative_to(ROOT)} and say why."
        )
    if verdict.under or verdict.unseen:
        lines.append(
            f"{len(verdict.under)} sites ran fewer statements than their baseline and "
            f"{len(verdict.unseen)} did not run: on a run of the whole suite, lower them with "
            f"{ENV}=update."
        )
    return lines


class Ratchet:
    """The plugin, once it is on."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        given = os.environ.get(DIR_ENV, "").strip()
        # The session that started the run makes the folder and judges; a worker of it, or a
        # pytest one of its tests started, finds the folder named and only writes there.
        self.judges = not given
        self.directory = Path(given or tempfile.mkdtemp(prefix="mendari-lock-ratchet-"))
        if self.judges:
            os.environ[DIR_ENV] = str(self.directory)
        self.baseline_path = Path(os.environ.get(BASELINE_ENV, "").strip() or BASELINE)
        self._guard = threading.Lock()
        self.seen: Seen = {}
        self.other = 0
        self.lines: list[str] = []
        self.failed = False
        round_trips.install().listen(self._session)

    def _session(self, session: SessionTrips) -> None:
        if not (session.exclusive and session.entered):
            return
        with self._guard:
            if not session.site.startswith(PRODUCT):
                self.other += 1
            elif session.statements > self.seen.get(session.key, (-1, ""))[0]:
                test = os.environ.get("PYTEST_CURRENT_TEST", "").split(" ")[0]
                self.seen[session.key] = (session.statements, test)

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        with self._guard:
            wrote = {"sites": self.seen, "other": self.other}
        name = f"sites-{os.getpid()}-{uuid.uuid4().hex}.json"
        (self.directory / name).write_text(json.dumps(wrote), encoding="utf-8")
        round_trips.uninstall()
        if not self.judges:
            return
        seen, other = merge(sorted(self.directory.glob("sites-*.json")))
        shutil.rmtree(self.directory, ignore_errors=True)
        os.environ.pop(DIR_ENV, None)
        if self.mode == "update":
            write_baseline(self.baseline_path, seen)
            self.lines = distribution({site: statements for site, (statements, _) in seen.items()})
            where = self.baseline_path
            self.lines.append(
                f"wrote {where.relative_to(ROOT) if where.is_relative_to(ROOT) else where}"
            )
        else:
            baseline = read_baseline(self.baseline_path)
            self.lines = report(seen, baseline)
            self.failed = judge(seen, baseline).failed
        self.lines.append(f"({other} exclusive sessions of the tests' own code are not held)")
        if self.failed and session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED

    def pytest_terminal_summary(self, terminalreporter: pytest.TerminalReporter) -> None:
        if not self.lines:
            return
        terminalreporter.section("the chain's lock, site by site", red=self.failed, bold=True)
        for line in self.lines:
            terminalreporter.write_line(line)


def pytest_configure(config: pytest.Config) -> None:
    mode = os.environ.get(ENV, "").strip().lower()
    if mode in ("", "0", "off"):
        return
    mode = {"1": "check", "on": "check"}.get(mode, mode)
    if mode not in ("check", "update"):
        raise pytest.UsageError(f"{ENV} is check (or 1), update or off, not {mode!r}")
    config.pluginmanager.register(Ratchet(mode), "mendari-lock-ratchet")
