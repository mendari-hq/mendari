# SPDX-License-Identifier: Apache-2.0
"""Opt-in E6 accounting experiment for one serial scratch module, never a suite plugin.

Only the private pytest process and children explicitly entering observe_child instrument
Mendari. A step is a SQLite store constructor, not a session, pool checkout or raw driver
connection. The expected cases and the exception list belong to the caller of reconcile.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.support.previous_suite import digest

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


def _installed(stores: set[str]) -> Document:
    from mendari.core.layout import manifests

    objects: dict[str, str] = {}
    for store in sorted(stores):
        objects.update(manifests()["sqlite", WRITERS[store], 0].objects)
    return _catalog(objects, {WRITERS[store]: None for store in stores})


def _actual(session: Any) -> Document:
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
            if path == ":memory:":
                self.memories += 1
                target = f":memory:{self.memories}"
            else:
                target = Path(path).resolve().relative_to(Path.cwd()).as_posix()
            step: Document = {
                "store": kwargs["baseline"].name.removeprefix("mendari-"),
                "target": target,
                "read_only": kwargs.get("read_only", False),
                "phase": self.phase,
                "opened": False,
            }
            self.steps.append(step)
            self.save()

            def before(session: db.Session, baselines: Any) -> db.SchemaRead:
                # Read on the opening connection, in its transaction, before any schema DDL.
                # A non-WAL file can have a preliminary check as well as the locked read.
                seen = _actual(session)
                if step.setdefault("before", seen) != seen:
                    raise ValueError("different catalogs during one open")
                return read(session, baselines)

            with patch.object(db, "_read_schema", before):
                init(backend, path, **kwargs)
            with backend.snapshot() as session:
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
        self.data["nodes"][nodeid] = {"steps": self.steps, "phases": []}
        self.save()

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


def observe_child() -> Any:
    """An explicit block in the tiny child script. Nothing auto-loads in descendants."""
    return _Observer(sys.argv[1]).observing()


def _worker() -> int:
    observer = _Observer(sys.argv[1])
    with observer.observing():
        status = pytest.main(
            ["-c", "pytest.ini", "--noconftest", "-p", "no:cacheprovider", "-q", "test_sample.py"],
            plugins=[observer],
        )
    return int(status)


def _launch(folder: Path, role: str) -> Document:
    ticket = f"{role}-{uuid.uuid4().hex}"
    # -I drops cwd and ambient Python paths. Only this checkout supplies the local sources.
    code = f"import sys, runpy\nsys.path[:0] = {[str(ROOT / 'src'), str(ROOT)]!r}\n"
    code += (
        "from tests.support.e6_fixture_observer import _worker\nraise SystemExit(_worker())"
        if role == "worker"
        else "runpy.run_path('child.py', run_name='__main__')"
    )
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
    return {"ticket": ticket, "pid": process.pid, "returncode": code_out, "report": report}


def capture(scratch: Path, sample: str, *, child: str = "") -> Document:
    """Run only these trusted test snippets, synchronously, in a new private directory."""
    folder = scratch / "trial"
    folder.mkdir(mode=0o700, exist_ok=False)
    (folder / "pytest.ini").write_text("[pytest]\n")
    (folder / "test_sample.py").write_text(sample)
    (folder / "child.py").write_text(child)
    return _launch(folder, "worker")


def _process(run: Document, role: str) -> Document:
    import mendari

    report = run.get("report")
    if not isinstance(report, dict):
        raise ValueError(f"missing {role} report")
    if (
        type(run.get("returncode")) is not int
        or run["returncode"] != 0
        or report.get("complete") is not True
        or report.get("pid") != run["pid"]
        or report.get("ticket") != run["ticket"]
        or not run["ticket"].startswith(role + "-")
    ):
        raise ValueError(f"incomplete or inconsistent {role} report")
    imports = report["imports"]
    if (
        report["version"] != mendari.__version__
        or not {"mendari", "mendari.core.db", __name__} <= imports.keys()
        or any(path not in _paths(name) for name, path in imports.items())
    ):
        raise ValueError(f"wrong {role} source")
    return report


def _check_open(expected: Open, actual: Document, process: Document) -> None:
    before = set(expected.before)
    wanted = {
        "store": expected.store,
        "target": expected.target,
        "phase": expected.phase,
        "read_only": expected.read_only,
        "opened": True,
        "before": _installed(before),
        "after": _installed(before | {expected.store}),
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
    worker = _process(run, "worker")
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
                _check_open(spec, event, process)
                if spec.store not in spec.before:
                    absent[node] = "absent"
                opens += 1
        if opens == count:
            empty.append(node)
    if sorted(empty) != sorted(no_db) or sorted(absent.items()) != sorted(exceptions):
        raise ValueError("changed no-DB or absent-store exception list")
    return {"opens": opens, "child_reports": len(children), "no_db": empty, "exceptions": absent}
