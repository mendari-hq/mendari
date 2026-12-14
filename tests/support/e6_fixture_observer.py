# SPDX-License-Identifier: Apache-2.0
"""Opt-in E6 accounting experiment for one serial scratch module, never a suite plugin.

Only the private pytest process and children explicitly entering observe_child instrument
Mendari. A step is a SQLite store constructor, not a session, pool checkout or raw driver
connection. The expected cases and the exception list belong to the caller of reconcile.
"""

from __future__ import annotations

import json
import os
import re
import runpy
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from tests.support.previous_suite import digest

if TYPE_CHECKING:
    from mendari.core.db import Session

ROOT = Path(__file__).resolve().parents[2]
WRITERS = {"engine": "mendari-engine/5", "registry": "mendari-registry/4"}
Document = dict[str, Any]


@dataclass(frozen=True)
class Open:
    store: str
    target: str
    before: tuple[str, ...] = ()
    phase: str = "call"
    read_only: bool = False
    memory: bool = False
    engine_layout: int = 0


@dataclass(frozen=True)
class Child:
    opens: tuple[Open, ...]
    phase: str = "call"


def _catalog(objects: Mapping[str, str], marks: Mapping[str, str | None]) -> Document:
    return {
        "catalog_sha256": digest(dict(objects)),
        "objects": len(objects),
        "marks": marks,
        "triggers": {k: v for k, v in objects.items() if k.startswith("trigger ")},
    }


def _installed(stores: set[str], engine_layout: int = 0) -> Document:
    from mendari.core.layout import manifests

    if type(engine_layout) is not int or (engine_layout and "engine" not in stores):
        raise ValueError("unexpected engine layout")
    objects: dict[str, str] = {}
    marks = {}
    for store in sorted(stores):
        revision = engine_layout if store == "engine" else 0
        manifest = manifests().get(("sqlite", WRITERS[store], revision))
        if manifest is None:
            raise ValueError("unrecognized fixture layout")
        objects.update(manifest.objects)
        marks[WRITERS[store]] = str(revision) if revision else None
    return _catalog(objects, marks)


def _file_id(path: Path) -> str:
    stat = path.stat()
    if stat.st_nlink != 1:
        raise ValueError("fixture must be a private SQLite file")
    return digest([stat.st_dev, stat.st_ino])


def _identity(session: Session, file: Path | None) -> str | None:
    """Check the connection's main database, not just the requested constructor argument."""
    (main,) = (r["file"] for r in session.all("PRAGMA database_list") if r["name"] == "main")
    if file is None and main == "":
        return None
    if file is None or not main or Path(main).resolve() != file:
        raise ValueError("unexpected SQLite target")
    return _file_id(file)


def _actual(session: Session) -> Document:
    """The complete physical catalog, including a mounted peer and both writer fences."""
    from mendari.core.layout_catalog import SQLITE_CATALOG, census

    objects = census("sqlite", session.all(SQLITE_CATALOG))
    marks = {}
    for store, table, key in (("engine", "settings", "name"), ("registry", "hub_meta", "key")):
        if f"table {table}" not in objects:
            continue
        rows = session.all(
            f"SELECT {key} AS k, value FROM main.{table} "
            f"WHERE {key} IN ('schema', 'layout') LIMIT 3"
        )
        values = {row["k"]: row["value"] for row in rows}
        if values.get("schema") != WRITERS[store] or len(values) != len(rows):
            raise ValueError("unrecognized scratch store")
        marks[WRITERS[store]] = values.get("layout")
    return _catalog(objects, marks)


def _paths(name: str) -> tuple[str, str]:
    directory = "src/" if name.partition(".")[0] == "mendari" else ""
    base = directory + name.replace(".", "/")
    return base + ".py", base + "/__init__.py"


class _Observer:
    def __init__(self, ticket: str) -> None:
        import mendari

        self.path = Path.cwd() / (ticket + ".json")
        self.path.touch(mode=0o600, exist_ok=False)
        self.data: Document = {
            "ticket": ticket,
            "pid": os.getpid(),
            "version": mendari.__version__,
            "imports": {},
            "complete": False,
            "nodes": {},
            "steps": [],
        }
        self.steps = self.data["steps"]
        self.fixtures: list[str] = []
        self.phase = "call"
        self.memories = 0

    def save(self) -> None:
        """Keep partial diagnostics. Only a normal return from the entire scope sets complete."""
        imports = self.data["imports"]
        for name, module in list(sys.modules.items()):
            if module is None or name.partition(".")[0] not in {"mendari", "tests"}:
                continue
            path = Path(getattr(module, "__file__", None) or "").resolve()
            origin = next((p for p in _paths(name) if ROOT / p == path), "other")
            # A later good sample must not erase evidence of an earlier wrong source.
            imports[name] = origin if imports.get(name, origin) == origin else "changed"
        self.path.write_text(json.dumps(self.data, sort_keys=True, allow_nan=False))

    @contextmanager
    def observing(self) -> Iterator[None]:
        from mendari.core import db

        init = db.SqliteBackend.__init__
        read = db._read_schema

        def opened(backend: db.SqliteBackend, path: str, **kwargs: Any) -> None:
            # Count even a rejected target. Do not record paths outside this trial.
            step: Document = {
                "store": kwargs["baseline"].name.removeprefix("mendari-"),
                "read_only": kwargs.get("read_only", False),
                "phase": self.phase,
                "opened": False,
            }
            self.steps.append(step)
            file = None if path == ":memory:" else Path(path).resolve()
            step["memory"] = file is None
            if file is None:
                self.memories += 1
                step["target"] = f":memory:{self.memories}"
            else:
                step["target"] = file.relative_to(self.path.parent).as_posix()
            step["existed"] = file is not None and file.exists()
            if file is not None and step["existed"]:
                step["file_id"] = _file_id(file)
            self.save()

            def before(session: db.Session, baselines: Any) -> db.SchemaRead:
                # Read on the opening connection, in its transaction, before any schema DDL.
                # A non-WAL file can have a preliminary check as well as the locked read.
                identity = _identity(session, file)
                if step.setdefault("file_id", identity) != identity:
                    raise ValueError("file changed before the schema read")
                seen = _actual(session)
                if step.setdefault("before", seen) != seen:
                    raise ValueError("different catalogs during one open")
                return read(session, baselines)

            with patch.object(db, "_read_schema", before):
                init(backend, path, **kwargs)
            with backend.snapshot() as session:
                if step["file_id"] != _identity(session, file):
                    raise ValueError("file changed after the schema read")
                step["after"] = _actual(session)
            step["opened"] = True
            self.save()

        self.save()
        with patch.object(db.SqliteBackend, "__init__", opened):
            yield
        self.data["complete"] = True
        self.save()

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.data["selected"] = [item.nodeid for item in session.items]

    def pytest_runtest_logstart(self, nodeid: str) -> None:
        self.phase = "setup"
        self.steps = []
        self.fixtures = []
        self.data["nodes"][nodeid] = {"steps": self.steps, "fixtures": self.fixtures, "phases": []}
        self.save()

    @pytest.hookimpl(tryfirst=True)
    def pytest_fixture_setup(self, fixturedef: pytest.FixtureDef[Any]) -> None:
        self.fixtures.append(fixturedef.argname)

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_call(self) -> None:
        self.phase = "call"

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_teardown(self) -> None:
        self.phase = "teardown"

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        outcome = "xfail" if hasattr(report, "wasxfail") else report.outcome
        self.data["nodes"][report.nodeid]["phases"].append([report.when, outcome])
        self.save()

    def pytest_runtest_logfinish(self) -> None:
        self.steps = self.data["steps"]

    @pytest.fixture
    def e6_child(self) -> Callable[[], int]:
        def launch() -> int:
            # An obligation exists before the child runs, even if it never reports.
            step: Document = {"phase": self.phase, "child": None}
            self.steps.append(step)
            self.save()
            child = _launch(Path.cwd(), "child")
            step["child"] = child
            self.save()
            return int(child["returncode"])

        return launch


def observe_child() -> AbstractContextManager[None]:
    """An explicit block in the tiny child script. Nothing auto-loads in descendants."""
    if len(sys.argv) != 2 or not re.fullmatch("child-[a-f0-9]{32}", sys.argv[1]):
        raise ValueError("expected an explicit scratch child launch")
    return _Observer(sys.argv[1]).observing()


def _entry() -> None:
    ticket = sys.argv[1]
    if ticket.startswith("worker-"):
        observer = _Observer(ticket)
        with observer.observing():
            status = int(
                pytest.main(
                    [
                        "-c",
                        "pytest.ini",
                        "--noconftest",
                        "-p",
                        "no:cacheprovider",
                        "-q",
                        "test_sample.py",
                    ],
                    plugins=[observer],
                )
            )
    else:
        runpy.run_path("child.py", run_name="__main__")
        status = 0
    # A child's observation block may finish before a hard exit with code zero.
    Path(ticket + ".returned").touch(mode=0o600, exist_ok=False)
    raise SystemExit(status)


def _launch(folder: Path, role: str) -> Document:
    ticket = f"{role}-{uuid.uuid4().hex}"
    # -I drops cwd and ambient Python paths. Only this checkout supplies the local sources.
    code = f"import sys\nsys.path[:0] = {[str(ROOT / 'src'), str(ROOT)]!r}\n"
    code += "from tests.support.e6_fixture_observer import _entry\n_entry()"
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", code, ticket],
        cwd=folder,
        env={"HOME": str(folder), "TMPDIR": str(folder), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            code_out = process.wait(timeout=60 if role == "worker" else 20)
        except subprocess.TimeoutExpired:
            process.kill()
            raise
    path = folder / (ticket + ".json")
    report = None
    if path.exists():
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1 << 20:
            raise ValueError("invalid scratch report")
        report = json.loads(path.read_bytes())
    return {
        "ticket": ticket,
        "pid": process.pid,
        "returncode": code_out,
        "returned": path.with_suffix(".returned").is_file(),
        "report": report,
    }


def capture(scratch: Path, sample: str, *, child: str = "") -> Document:
    """Run only these trusted test snippets, synchronously, in a new private directory."""
    folder = scratch / "trial"
    folder.mkdir(mode=0o700, exist_ok=False)
    (folder / "pytest.ini").write_text("[pytest]\n")
    (folder / "test_sample.py").write_text(sample)
    (folder / "child.py").write_text(child)
    return _launch(folder, "worker")


def _failure_location(run: Document, expected: Mapping[str, object]) -> str:
    """Locate a failed launch without reproducing a test message or path from the child."""
    report = run.get("report")
    if not isinstance(report, dict) or not isinstance(report.get("nodes"), dict):
        return ""
    for node in expected:
        observed = report["nodes"].get(node)
        if not isinstance(observed, dict):
            continue
        for phase in ("setup", "call", "teardown"):
            steps = observed.get("steps")
            for step in steps if isinstance(steps, list) else ():
                if not isinstance(step, dict) or step.get("phase") != phase:
                    continue
                child = step.get("child")
                if isinstance(child, dict):
                    code = child.get("returncode")
                    if type(code) is int and code != 0:
                        return f"child {node} {phase} returncode={code}"
            phases = observed.get("phases")
            if isinstance(phases, list) and [phase, "failed"] in phases:
                return f"worker {node} {phase}"
    return ""


def _process(run: Document, role: str, expected: Mapping[str, object] | None = None) -> Document:
    import mendari

    report = run.get("report")
    if not isinstance(report, dict):
        raise ValueError(f"missing {role} report")
    if (
        type(run.get("returncode")) is not int
        or run["returncode"] != 0
        or run.get("returned") is not True
        or report.get("complete") is not True
        or report.get("pid") != run["pid"]
        or report.get("ticket") != run["ticket"]
        or not run["ticket"].startswith(role + "-")
    ):
        location = _failure_location(run, expected or {})
        code = run.get("returncode")
        status = str(code) if type(code) is int else "unknown"
        raise ValueError(
            f"incomplete or inconsistent {role} report (returncode={status}) {location}".rstrip()
        )
    imports = report["imports"]
    if (
        report["version"] != mendari.__version__
        or not {"mendari", "mendari.core.db", __name__} <= imports.keys()
        or any(path not in _paths(name) for name, path in imports.items())
    ):
        raise ValueError(f"wrong {role} source")
    return report


def _check_open(
    expected: Open, actual: Document, process: Document, files: dict[tuple[str, str], str]
) -> None:
    before = set(expected.before)
    identity = None
    if not expected.memory:
        identity = actual.get("file_id")
        if (
            not isinstance(identity, str)
            or not re.fullmatch("[a-f0-9]{64}", identity)
            or files.setdefault(("name", expected.target), identity) != identity
            or files.setdefault(("file", identity), expected.target) != expected.target
        ):
            raise ValueError("missing or changed SQLite file identity")
    wanted = {
        "store": expected.store,
        "target": expected.target,
        "memory": expected.memory,
        "existed": bool(before) and not expected.memory,
        "file_id": identity,
        "phase": expected.phase,
        "read_only": expected.read_only,
        "opened": True,
        "before": _installed(before, expected.engine_layout),
        "after": _installed(before | {expected.store}, expected.engine_layout),
    }
    module = "mendari.core.audit" if expected.store == "engine" else "mendari.hub.registry"
    if module not in process["imports"] or digest(actual) != digest(wanted):
        raise ValueError("unproven SQLite fixture or missing store import")


def reconcile(
    run: Document,
    expected: Mapping[str, tuple[Open | Child, ...]],
    *,
    no_db: tuple[str, ...],
    exceptions: tuple[tuple[str, str], ...],
) -> Document:
    """Check each step, including multiplicity, against an independently supplied inventory."""
    worker = _process(run, "worker", expected)
    nodes = worker["nodes"]
    if (
        not expected
        or worker["selected"] != list(expected)
        or nodes.keys() != expected.keys()
        or worker["steps"]
    ):
        raise ValueError("changed test inventory or unattributed database opens")
    absent = {}
    empty = []
    children: set[str] = set()
    files: dict[tuple[str, str], str] = {}
    opens = 0
    for node, plan in expected.items():
        case = nodes[node]
        if case["phases"] != [[phase, "passed"] for phase in ("setup", "call", "teardown")]:
            raise ValueError("missing or unsuccessful test phase")
        count = opens
        for wanted, step in zip(plan, case["steps"], strict=True):
            if isinstance(wanted, Child):
                if step.get("phase") != wanted.phase or not isinstance(step.get("child"), dict):
                    raise ValueError("missing child launch")
                process = _process(step["child"], "child")
                if process["nodes"] or process["ticket"] in children:
                    raise ValueError("unexpected or repeated child evidence")
                children.add(process["ticket"])
                pairs = zip(wanted.opens, process["steps"], strict=True)
            else:
                process = worker
                pairs = zip((wanted,), (step,), strict=True)
            for spec, event in pairs:
                _check_open(spec, event, process, files)
                if spec.store not in spec.before:
                    absent[node] = "absent"
                opens += 1
        if opens == count:
            empty.append(node)
    if sorted(empty) != sorted(no_db) or sorted(absent.items()) != sorted(exceptions):
        raise ValueError("changed no-DB or absent-store exception list")
    return {"opens": opens, "child_reports": len(children), "no_db": empty, "exceptions": absent}
