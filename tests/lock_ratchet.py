# SPDX-License-Identifier: Apache-2.0
"""A ratchet over every exclusive session the suite runs on Postgres.

An exclusive session holds the chain's lock from the statement that takes it to its commit, and
every other writer of the deployment waits meanwhile: one round trip to the database for each
statement it runs there, and one for the commit. This plugin records, for each **site** that
opens one (the function, as `module:qualified name`; a store's own open, which makes or checks
its schema under the same lock, as `... [open]` when it only read the schema and `... [open:
schema]` when it made or changed it), what the most of its sessions did under the lock, and
holds it to baselines in `tests/baselines/`:

- `lock_ratchet.json`: the most statements one session ran between the lock and the commit;
- `lock_bytes.json`: the most parameter bytes one session sent under the lock (`bytes`), and
  the most parameters one statement of it carried (`parameters`; a statement takes 32,766 on
  SQLite, 65,535 on Postgres);
- `lock_rows.json`: the most rows one session's statements returned after the lock was granted,
  its opening's and its statements' (rows returned, not data read: a bookkeeping row counts,
  such as the stamps row an opening returns even when its read finds nothing, or the count a
  `commit_with` returns);
- `lock_shapes.json`, kept and not held: for each shape of statement (`SELECT store_files`,
  `UPSERT usage_ledger`, `WRITE decisions,audit_events`: `tests/support/round_trips.py`,
  `shape`), the most of it one session ran, and whatever the site's sessions ran most.

A site listed in `LOCK_EXEMPTIONS` (`core/db.py`) is held to its own bounds there as well as to
the baselines. Off unless `MENDARI_LOCK_RATCHET` is set, for a run on Postgres
(`MENDARI_TEST_DATABASE_URL`):

    MENDARI_LOCK_RATCHET=check uv run pytest -n 6    # or 1: hold the run to the baselines
    MENDARI_LOCK_RATCHET=update uv run pytest -n 6   # write them from the whole suite

`check` fails the run, with the list, when a site ran more statements under the lock than its
baseline says, or than one unless `LOCK_EXEMPTIONS` lists it (`HELD_TO_ONE`), returned more
rows, sent more parameters in a statement, or sent more bytes than its
baseline and `BYTES_ROOM` (what a test's data varies by from one run to the next: a number's
digits, a time's), or has no baseline; each line names the test that drove it there. A site
that did less, or did not run, is only said: one test file exercises few sites, so only a run of
the whole suite can tell that a baseline is too high, and `update` on such a run lowers it. CI
runs the suite in parts, and says it of all of them together (`tests/support/part_runs.py`). Each
site's opening read's time once the lock was granted is reported, never held
(`SessionTrips.opening_read_s`): until an opening stamps `read` (the plan's batch 2), it is the
opening's round trip less the server's wait for the lock, an upper bound on the read that is
mostly the trip's network. The tables a site writes with two verbs (the same-table case of the
plan's section 2.2) are listed from its shapes (`same_table`), on every run, held or not.

Only the product's sites are held (`mendari.`): a test that opens an exclusive session of its
own is counted and left out, and so is every session opened while the process plays a release
that does not exist (`tests/support/later_mark.py`, `released`: its sites are named
`later-release:...`), whose made-up catalog and injected failures are not this release's.
What a server started in another process does is not seen.

Under `pytest-xdist` each worker writes what it saw to a file of its own and the controller
merges them. A pytest started by a test (tests/test_isolation.py) writes beside them and judges
nothing: the session that started the run does, once. The counter is
`tests/support/round_trips.py`.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import tempfile
import threading
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from mendari.core.db import LOCK_EXEMPTIONS, LockExemption
from tests.support import round_trips
from tests.support.round_trips import SessionTrips

ROOT = Path(__file__).resolve().parents[1]
ENV = "MENDARI_LOCK_RATCHET"
# Where the run's processes write what they saw: set by the session that started the run.
DIR_ENV = "MENDARI_LOCK_RATCHET_DIR"
# Another statements baseline than the repository's (the plugin's own tests use one); the other
# baselines are read and written beside it, under their own names.
BASELINE_ENV = "MENDARI_LOCK_RATCHET_BASELINE"
BASELINE = ROOT / "tests" / "baselines" / "lock_ratchet.json"
BYTES_NAME, ROWS_NAME, SHAPES_NAME = "lock_bytes.json", "lock_rows.json", "lock_shapes.json"
FORMAT = "mendari-lock-ratchet/1"
BYTES_FORMAT = "mendari-lock-bytes/1"
ROWS_FORMAT = "mendari-lock-rows/1"
SHAPES_FORMAT = "mendari-lock-shapes/1"
PRODUCT = "mendari."
WORST = 10
# How far over its baseline a site's bytes may go and pass: the most of 1% of the figure and 64
# bytes. A test's data varies a little from one run to the next (the digits of a time a payload
# names, of a duration), and the figure is the most of every session a site ran.
BYTES_ROOM = (0.01, 64)
# Whether every site not in `LOCK_EXEMPTIONS` is held to one statement, whatever its baseline
# says: set by the plan's batch 7, once every site was converted (notes/plans/e3-completion.md).
# A store's open of a current schema runs none (`[open]`); one that makes or migrates its schema
# (`[open: schema]`) is listed.
HELD_TO_ONE = True
ABOUT = (
    "For each function of the product that opens an exclusive session on Postgres, the most "
    "statements one of its sessions ran between taking the chain's lock and its commit, over "
    "the whole suite (tests/lock_ratchet.py). Written by MENDARI_LOCK_RATCHET=update on a run "
    "of the whole suite on Postgres; a run that exceeds a figure, or meets a site that is not "
    "here, fails."
)
BYTES_ABOUT = (
    "For each site of lock_ratchet.json, the most parameter bytes one of its sessions sent "
    "while it held the chain's lock (bytes) and the most parameters one statement of them "
    "carried (parameters), over the whole suite (tests/lock_ratchet.py). Written with "
    "lock_ratchet.json; a run over a figure fails (bytes: past BYTES_ROOM)."
)
ROWS_ABOUT = (
    "For each site of lock_ratchet.json, the most rows the statements of one of its sessions "
    "returned after the chain's lock was granted, its opening's and its statements' (rows "
    "returned, bookkeeping rows included: the opening's stamps, a commit_with's count), over "
    "the whole suite (tests/lock_ratchet.py). Written with lock_ratchet.json; a run over a "
    "figure fails."
)
SHAPES_ABOUT = (
    "For each site of lock_ratchet.json, the most statements of each shape (verb and tables, "
    "tests/support/round_trips.py) one of its sessions ran under the chain's lock, over the "
    "whole suite (tests/lock_ratchet.py). Written with lock_ratchet.json; kept, not held: a "
    "shape new or more is said."
)

Most = tuple[int, str]  # a figure, and the test that drove it there


@dataclass
class Site:
    """What a run saw of one site: the most each of its sessions did, and where."""

    statements: Most = (-1, "")
    bytes: Most = (0, "")
    parameters: Most = (0, "")
    rows: Most = (0, "")
    shapes: dict[str, int] = field(default_factory=dict)
    read_ms: float = 0.0  # the longest opening read once the lock was granted (reported)
    # Each write its data-modifying `WITH`s carried, `VERB table` (`round_trips.written`):
    # reported with its shapes, never held.
    writes: set[str] = field(default_factory=set)

    def add(self, other: Site) -> None:
        """Another process's, or another session's, as the most of both."""
        for name in ("statements", "bytes", "parameters", "rows"):
            mine, theirs = getattr(self, name), getattr(other, name)
            if theirs[0] > mine[0]:
                setattr(self, name, theirs)
        for name, count in other.shapes.items():
            self.shapes[name] = max(self.shapes.get(name, 0), count)
        self.read_ms = max(self.read_ms, other.read_ms)
        self.writes |= other.writes

    def as_json(self) -> dict[str, Any]:
        return {
            "statements": list(self.statements),
            "bytes": list(self.bytes),
            "parameters": list(self.parameters),
            "rows": list(self.rows),
            "shapes": dict(sorted(self.shapes.items())),
            "read_ms": self.read_ms,
            "writes": sorted(self.writes),
        }

    @classmethod
    def from_json(cls, wrote: Mapping[str, Any]) -> Site:
        def most(name: str) -> Most:
            figure, test = wrote[name]
            return int(figure), str(test)

        return cls(
            statements=most("statements"),
            bytes=most("bytes"),
            parameters=most("parameters"),
            rows=most("rows"),
            shapes={str(name): int(count) for name, count in wrote["shapes"].items()},
            read_ms=float(wrote["read_ms"]),
            writes={str(write) for write in wrote["writes"]},
        )

    @classmethod
    def of(cls, session: SessionTrips, test: str) -> Site:
        """One session, as a site's record."""
        read_s = session.opening_read_s
        return cls(
            statements=(session.statements, test),
            bytes=(session.param_bytes, test),
            parameters=(session.most_parameters, test),
            rows=(session.rows_under_lock, test),
            shapes=dict(session.shapes),
            read_ms=0.0 if read_s is None else round(read_s * 1000, 3),
            writes=set(session.writes),
        )


Seen = dict[str, Site]


def _as_json(seen: Seen, other: int) -> dict[str, Any]:
    return {"sites": {site: record.as_json() for site, record in seen.items()}, "other": other}


@dataclass
class Baselines:
    """What the files hold, by site."""

    statements: dict[str, int] = field(default_factory=dict)
    bytes: dict[str, int] = field(default_factory=dict)
    parameters: dict[str, int] = field(default_factory=dict)
    rows: dict[str, int] = field(default_factory=dict)
    shapes: dict[str, dict[str, int]] = field(default_factory=dict)


@dataclass
class Verdict:
    """A run against the baselines. `over`, `new` and `exempt_over` fail it."""

    over: list[str] = field(default_factory=list)  # statements more than the baseline says
    new: list[str] = field(default_factory=list)  # no baseline
    over_bytes: list[str] = field(default_factory=list)
    over_parameters: list[str] = field(default_factory=list)
    over_rows: list[str] = field(default_factory=list)
    # A site of `LOCK_EXEMPTIONS` over its own bound (statements or bytes).
    exempt_over: list[str] = field(default_factory=list)
    under: list[str] = field(default_factory=list)  # ran fewer statements
    unseen: list[str] = field(default_factory=list)  # in the baseline, not run
    shapes: list[str] = field(default_factory=list)  # a shape new or more (said, not failed)

    @property
    def failed(self) -> bool:
        return bool(
            self.over
            or self.new
            or self.over_bytes
            or self.over_parameters
            or self.over_rows
            or self.exempt_over
        )


def bytes_allowed(baseline: int) -> int:
    """What a site whose baseline is `baseline` bytes may send and pass (`BYTES_ROOM`)."""
    share, least = BYTES_ROOM
    return baseline + max(least, math.ceil(baseline * share))


def merge(files: Iterable[Path]) -> tuple[Seen, int]:
    """What every process of the run saw, as one (`merged`), from the file each wrote."""
    return merged(json.loads(path.read_text(encoding="utf-8")) for path in files)


def merged(processes: Iterable[Mapping[str, Any]]) -> tuple[Seen, int]:
    """What several processes, or a run's parts (`tests/support/part_runs.py`), saw, as one: for
    each site the most any of them saw, and how many exclusive sessions the tests' own code
    opened."""
    seen: Seen = {}
    other = 0
    for wrote in processes:
        other += wrote["other"]
        for site, record in wrote["sites"].items():
            seen.setdefault(site, Site()).add(Site.from_json(record))
    return seen, other


def judge(
    seen: Mapping[str, Site],
    baselines: Baselines,
    exemptions: Mapping[str, LockExemption] = LOCK_EXEMPTIONS,
    *,
    held_to_one: bool = HELD_TO_ONE,
) -> Verdict:
    verdict = Verdict()
    for name in sorted(seen):
        site = seen[name]
        statements = site.statements[0]
        exempt = exemptions.get(name)
        bound = None if exempt is None else exempt.bound()
        if exempt is not None and (
            statements > exempt.statements or (bound is not None and site.bytes[0] > bound)
        ):
            verdict.exempt_over.append(name)
        if name not in baselines.statements:
            verdict.new.append(name)
            continue
        held = baselines.statements[name]
        if held_to_one and exempt is None:
            held = min(held, 1)  # whatever its baseline says
        if statements > held:
            verdict.over.append(name)
        elif statements < baselines.statements[name]:
            verdict.under.append(name)
        if name not in baselines.bytes or site.bytes[0] > bytes_allowed(baselines.bytes[name]):
            verdict.over_bytes.append(name)
        if site.parameters[0] > baselines.parameters.get(name, -1):
            verdict.over_parameters.append(name)
        if site.rows[0] > baselines.rows.get(name, -1):
            verdict.over_rows.append(name)
        held_shapes = baselines.shapes.get(name, {})
        for shape, count in sorted(site.shapes.items()):
            if count > held_shapes.get(shape, 0):
                verdict.shapes.append(f"{name}: {shape} {held_shapes.get(shape, 0)} -> {count}")
    verdict.unseen = sorted(set(baselines.statements) - set(seen))
    return verdict


def _beside(path: Path, name: str) -> Path:
    return path.with_name(name)


def _read(path: Path, form: str) -> dict[str, Any]:
    if not path.is_file():
        return {}
    held = json.loads(path.read_text(encoding="utf-8"))
    if held.get("format") != form:
        raise pytest.UsageError(f"{path} is not a {form} file")
    return dict(held["sites"])


def read_baseline(path: Path) -> dict[str, int]:
    """The statements baseline, by site."""
    return {site: int(figure) for site, figure in _read(path, FORMAT).items()}


def read_baselines(path: Path) -> Baselines:
    """Every baseline: the statements' at `path`, the others beside it."""
    kept = _read(_beside(path, BYTES_NAME), BYTES_FORMAT)
    return Baselines(
        statements=read_baseline(path),
        bytes={site: int(figures["bytes"]) for site, figures in kept.items()},
        parameters={site: int(figures["parameters"]) for site, figures in kept.items()},
        rows={site: int(n) for site, n in _read(_beside(path, ROWS_NAME), ROWS_FORMAT).items()},
        shapes={
            site: {str(shape): int(n) for shape, n in shapes.items()}
            for site, shapes in _read(_beside(path, SHAPES_NAME), SHAPES_FORMAT).items()
        },
    )


def _write(path: Path, form: str, about: str, lines: Mapping[str, Any]) -> None:
    """A site a line, by name, so that a change of one figure is a change of one line."""
    sites = ",\n".join(
        f"    {json.dumps(site)}: {json.dumps(lines[site])}" for site in sorted(lines)
    )
    head = json.dumps({"format": form, "about": about}, indent=2)[:-2]
    path.write_text(f'{head},\n  "sites": {{\n{sites}\n  }}\n}}\n', encoding="utf-8")


def write_baseline(path: Path, seen: Mapping[str, Site]) -> None:
    """Every baseline from what a run saw: the statements' at `path`, the others beside it."""
    _write(path, FORMAT, ABOUT, {site: seen[site].statements[0] for site in seen})
    _write(
        _beside(path, BYTES_NAME),
        BYTES_FORMAT,
        BYTES_ABOUT,
        {
            site: {"bytes": seen[site].bytes[0], "parameters": seen[site].parameters[0]}
            for site in seen
        },
    )
    _write(_beside(path, ROWS_NAME), ROWS_FORMAT, ROWS_ABOUT, {s: seen[s].rows[0] for s in seen})
    _write(
        _beside(path, SHAPES_NAME),
        SHAPES_FORMAT,
        SHAPES_ABOUT,
        {site: dict(sorted(seen[site].shapes.items())) for site in seen},
    )


def worst(figures: Mapping[str, float], what: str, unit: str = "") -> list[str]:
    """The sites with the most of a figure, the worst first."""
    if not figures:
        return [f"no site opened an exclusive session ({what})"]
    ranked = sorted(figures.items(), key=lambda item: (-item[1], item[0]))
    lines = [f"the most {what}: {ranked[0][1]:g}{unit}"]
    lines += [f"  {figure:8g}  {site}" for site, figure in ranked[:WORST]]
    return lines


def distribution(sites: Mapping[str, int]) -> list[str]:
    """How many sites, the largest, and the worst of them."""
    if not sites:
        return ["no site opened an exclusive session"]
    ranked = sorted(sites.items(), key=lambda item: (-item[1], item[0]))
    lines = [
        f"{len(sites)} sites open an exclusive session; the most statements one ran between "
        f"the chain's lock and its commit: {ranked[0][1]}"
    ]
    lines += [f"  {statements:4}  {site}" for site, statements in ranked[:WORST]]
    return lines


def figures(seen: Mapping[str, Site]) -> list[str]:
    """The run's figures: statements, bytes, parameters, rows and the opening read's time."""
    lines = distribution({site: record.statements[0] for site, record in seen.items()})
    lines += worst({s: r.bytes[0] for s, r in seen.items()}, "parameter bytes a session sent")
    lines += worst(
        {s: r.parameters[0] for s, r in seen.items()}, "parameters one statement carried"
    )
    lines += worst(
        {s: r.rows[0] for s, r in seen.items()},
        "rows a session's statements returned under the lock",
    )
    lines += worst(
        {s: r.read_ms for s, r in seen.items() if r.read_ms},
        "time of an opening's round trip less the lock's wait (an upper bound on the opening "
        "read's, mostly the trip's network, until batch 2 stamps `read`; reported only)",
        " ms",
    )
    lines += same_table(seen)
    return lines


WRITE_VERBS = ("INSERT", "UPSERT", "UPDATE", "DELETE", "WRITE")


def same_tables(shapes: Mapping[str, int], writes: Iterable[str] = ()) -> dict[str, list[str]]:
    """The tables a site's shapes write with more than one verb (`UPSERT` and `UPDATE` of one
    table, say), with those verbs: the same-table case of the plan's section 2.2. `writes`: the
    writes its data-modifying `WITH`s carried (`VERB table`), each verb in place of the `WRITE`
    their shapes say; without them, a `WITH` says `WRITE` of each of its tables."""
    verbs: dict[str, set[str]] = {}
    writes = list(writes)
    for shape in shapes:
        verb, _, tables = shape.partition(" ")
        if verb not in WRITE_VERBS or (verb == "WRITE" and writes):
            continue
        for table in filter(None, tables.split(",")):
            verbs.setdefault(table, set()).add(verb)
    for write in writes:
        verb, _, table = write.partition(" ")
        verbs.setdefault(table, set()).add(verb)
    return {table: sorted(v) for table, v in sorted(verbs.items()) if len(v) > 1}


def same_table(seen: Mapping[str, Site]) -> list[str]:
    """Every site that writes a table with two verbs or more, and how (reported only)."""
    found = {site: same_tables(record.shapes, record.writes) for site, record in seen.items()}
    found = {site: tables for site, tables in found.items() if tables}
    lines = [f"{len(found)} sites write a table with two verbs or more (section 2.2, reported)"]
    for site in sorted(found):
        said = "; ".join(f"{t}: {', '.join(verbs)}" for t, verbs in found[site].items())
        lines.append(f"  {site}: {said}")
    return lines


def report(
    seen: Mapping[str, Site],
    baselines: Baselines,
    exemptions: Mapping[str, LockExemption] = LOCK_EXEMPTIONS,
    *,
    held_to_one: bool = HELD_TO_ONE,
) -> list[str]:
    """What to say of a run held to the baselines."""
    verdict = judge(seen, baselines, exemptions, held_to_one=held_to_one)
    lines = figures(seen)

    def test_of(most: Most) -> str:
        return most[1] or "outside a test"

    for name in verdict.over:
        statements, test = seen[name].statements
        baseline = baselines.statements[name]
        exempt = exemptions.get(name)
        bound = (
            f"held to 1 (HELD_TO_ONE; baseline {baseline})"
            if held_to_one and exempt is None and baseline > 1
            else f"baseline {baseline}"
        )
        lines.append(
            f"OVER  {name}: {statements} statements under the lock, {bound} "
            f"({test or 'outside a test'})"
        )
    for name in verdict.new:
        statements, test = seen[name].statements
        lines.append(
            f"NEW   {name}: {statements} statements under the lock and no baseline "
            f"({test or 'outside a test'})"
        )
    for name in verdict.over_bytes:
        got = seen[name].bytes
        held = baselines.bytes.get(name)
        lines.append(
            f"BYTES {name}: {got[0]} bytes under the lock, baseline {held} "
            f"(passes to {None if held is None else bytes_allowed(held)}) ({test_of(got)})"
        )
    for name in verdict.over_parameters:
        got = seen[name].parameters
        lines.append(
            f"PARAMETERS {name}: {got[0]} in one statement, baseline "
            f"{baselines.parameters.get(name)} ({test_of(got)})"
        )
    for name in verdict.over_rows:
        got = seen[name].rows
        lines.append(
            f"ROWS  {name}: {got[0]} rows returned under the lock, baseline "
            f"{baselines.rows.get(name)} ({test_of(got)})"
        )
    for name in verdict.exempt_over:
        exempt = exemptions[name]
        lines.append(
            f"EXEMPT {name}: {seen[name].statements[0]} statements and {seen[name].bytes[0]} "
            f"bytes under the lock, over its exemption's {exempt.statements} and "
            f"{exempt.bound()} (core/db.py, LOCK_EXEMPTIONS)"
        )
    if verdict.failed:
        lines.append(
            "Each statement under the chain's lock is a round trip every other writer waits "
            "for, and each byte and row sent or read there is held by it. Take the work out "
            "of the lock, or, if it is meant, raise or add the site in "
            f"{BASELINE.parent.relative_to(ROOT)} (or in LOCK_EXEMPTIONS) and say why."
        )
    for line in verdict.shapes:
        lines.append(f"shape {line} (kept in {SHAPES_NAME}, not held)")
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
        self.run: dict[str, Any] | None = None  # what every process saw, at the end
        self.lines: list[str] = []
        self.failed = False
        round_trips.install().listen(self._session)

    def _session(self, session: SessionTrips) -> None:
        if not (session.exclusive and session.entered):
            return
        with self._guard:
            if not session.site.startswith(PRODUCT):
                self.other += 1
                return
            test = os.environ.get("PYTEST_CURRENT_TEST", "").split(" ")[0]
            self.seen.setdefault(session.key, Site()).add(Site.of(session, test))

    def held(self) -> dict[str, Any] | None:
        """What a run held to the baselines saw, for a part of the suite to leave
        (`tests/support/part_runs.py`); None before its end, and of a run that wrote them."""
        return self.run if self.mode == "check" else None

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        with self._guard:
            wrote = _as_json(self.seen, self.other)
        name = f"sites-{os.getpid()}-{uuid.uuid4().hex}.json"
        (self.directory / name).write_text(json.dumps(wrote), encoding="utf-8")
        round_trips.uninstall()
        if not self.judges:
            return
        seen, other = merge(sorted(self.directory.glob("sites-*.json")))
        self.run = _as_json(seen, other)
        shutil.rmtree(self.directory, ignore_errors=True)
        os.environ.pop(DIR_ENV, None)
        if self.mode == "update":
            write_baseline(self.baseline_path, seen)
            self.lines = figures(seen)
            where = self.baseline_path.parent
            self.lines.append(
                f"wrote {where.relative_to(ROOT) if where.is_relative_to(ROOT) else where}: "
                f"{self.baseline_path.name}, {BYTES_NAME}, {ROWS_NAME}, {SHAPES_NAME}"
            )
        else:
            baselines = read_baselines(self.baseline_path)
            self.lines = report(seen, baselines)
            self.failed = judge(seen, baselines).failed
        self.lines.append(
            f"({other} exclusive sessions of the tests' own code, or of a release that does not "
            "exist, are not held)"
        )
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
