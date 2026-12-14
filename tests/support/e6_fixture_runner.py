# SPDX-License-Identifier: Apache-2.0
"""Explicit pytest plugin for the development bridge. Loaded only by the inventory driver.

PYTEST_DONT_REWRITE (the entry point imports this plugin before pytest.main).
"""

from __future__ import annotations

import hashlib
import json
import os
import runpy
import sqlite3
import subprocess
import sys
import tomllib
import uuid
from collections.abc import Generator
from contextlib import chdir, closing, nullcontext
from importlib import metadata
from pathlib import Path
from types import FrameType
from typing import Any

import pytest

from tests.support import e6_fixture_inventory as inventory
from tests.support import e6_fixture_observer as proof
from tests.support import previous_suite as suite
from tests.support.e6_fixture_inventory import EMPTY, FILES, MEMORY, SAMPLE, Document
from tests.support.previous_suite import digest

ROOT = proof.ROOT
OPERATIONS = {"sqlite3.connect", "subprocess.Popen", "os.posix_spawn", "os.system", "os.fork"}


def _template(path: Path, revision: int) -> Any:
    from mendari import AuditStore
    from mendari.hub.registry import RegistryStore
    from tests.support.e6_prepared import Template

    if revision:
        from tests.test_e6_prepared_fixtures import seed

        return seed(path, "engine", revision)
    # Empty stores, no synthetic records before the test. This source is never a test target.
    AuditStore(path).close()
    RegistryStore(path).close()
    with closing(sqlite3.connect(path)) as conn:
        if conn.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
            raise ValueError("could not close the private template")
    return Template(path, hashlib.sha256(path.read_bytes()).hexdigest(), 0)


def _verify_child() -> None:
    """One explicitly launched, read-only chain verifier, never an arbitrary test child."""
    from mendari import AuditStore
    from mendari.hub.registry import RegistryStore
    from tests.support.e6_prepared import reader

    _, ticket, context, path = sys.argv
    observer = proof._Observer(ticket)
    identity = json.loads(context)
    observer.data["context"] = identity
    observer.phase = "teardown"
    observer.data["gaps"] = []
    source = Path(path).resolve().as_uri()

    def audit(event: str, args: tuple[Any, ...]) -> None:
        if event in OPERATIONS and not (
            event == "sqlite3.connect"
            and sys._getframe(1).f_globals.get("__name__") == "mendari.core.db"
            and args[0] in (source + "?mode=ro", source + "?immutable=1")
        ):
            observer.data["gaps"].append(event)

    sys.addaudithook(audit)
    opener = AuditStore if FILES[identity["node"]] == "engine" else RegistryStore
    with reader(identity["revision"]), observer.observing(), opener(path, read_only=True) as store:
        result = store.verify()
        observer.data["chain"] = {k: result[k] for k in ("ok", "events", "head")}
    Path(ticket + ".returned").touch(mode=0o600, exist_ok=False)


def _launch(folder: Path, ticket: str, identity: Document, target: str) -> Document:
    code = f"import sys; sys.path[:0] = {[str(ROOT / 'src'), str(ROOT)]!r}\n"
    code += f"from {__name__} import _verify_child; _verify_child()"
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", code, ticket, json.dumps(identity), target],
        cwd=folder,
        env={"HOME": str(folder), "TMPDIR": str(folder)},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as child:
        try:
            result = child.wait(timeout=60)
        except subprocess.TimeoutExpired:
            child.kill()
            raise
    return {
        "ticket": ticket,
        "pid": child.pid,
        "returncode": result,
        "returned": (folder / (ticket + ".returned")).is_file(),
        "report": json.loads((folder / (ticket + ".json")).read_bytes()),
    }


class Fixtures(proof._Observer):
    def __init__(self, folder: Path, context: Document) -> None:
        with chdir(folder):
            super().__init__(context["ticket"])
        self.folder = folder
        self.template = None
        if context["mode"] == "prepared":
            from tests.support.next_layout import census

            self.template = _template(folder / "template.db", context["revision"])
            self.data["template"] = {
                "before": self.template.sha256,
                "initial": {
                    kind: census(self.template.path, kind)["events"] for kind in proof.WRITERS
                },
            }
        self.data.update(context=context, targets={}, gaps=[], launches=[], raw=[])
        self.ordinal = 0
        self.node = ""
        self.launching: str | None = None

    def audit(self, event: str, args: tuple[Any, ...]) -> None:
        if event not in OPERATIONS or self.data["complete"]:
            return
        operation = {"node": self.node, "phase": self.phase, "event": event}
        if event == "subprocess.Popen" and self.launching:
            self.data["launches"].append({**operation, "ticket": self.launching})
            self.launching = None
            return
        if event == "sqlite3.connect":
            frame = sys._getframe(1)
            module = frame.f_globals.get("__name__")
            # Backend connections (including pooled ones) and the private copy helper are
            # distinct from store constructor counts. PURE is never allowed a connection.
            target = self.data["targets"].get(self.node)
            private = str(self.folder / target) if target else None
            if module == "mendari.core.db" and (
                (self.node == MEMORY and args[0] == ":memory:")
                or (private and str(args[0]) == private)
            ):
                return
            if (
                self.template
                and self.node in (*FILES, MEMORY)
                and module == "tests.support.e6_prepared"
                and str(args[0]) in (private, self.template.path.as_uri() + "?mode=ro&immutable=1")
            ):
                return
            if (
                self.node == EMPTY
                and module == "tests.support.released"
                and frame.f_code.co_name == "mark_of"
                and Path(args[0]).resolve() == self.folder / self.data["targets"][EMPTY]
            ):
                self.data["raw"].append({**operation, "purpose": "mark_of"})
                return
        self.data["gaps"].append(operation)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> Generator[None, Any, Any]:
        if not self.template or item.nodeid not in (*FILES, MEMORY):
            return (yield)
        from tests.support.e6_prepared import reader

        with reader(self.template.revision):
            return (yield)

    def pytest_runtest_logstart(self, nodeid: str) -> None:
        self.node = nodeid
        super().pytest_runtest_logstart(nodeid)

    def pytest_runtest_logfinish(self) -> None:
        super().pytest_runtest_logfinish()
        self.node = ""

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(  # type: ignore[override]
        self, fixturedef: pytest.FixtureDef[Any], request: pytest.FixtureRequest
    ) -> Generator[None, Any, Any]:
        super().pytest_fixture_setup(fixturedef)
        result = yield
        if fixturedef.argname == "db_target":
            node = request.node.nodeid
            target = Path(result).resolve()
            if (
                node not in (*FILES, EMPTY)
                or node in self.data["targets"]
                or target != request.getfixturevalue("tmp_path").resolve() / "audit.db"
                or target.exists()
            ):
                raise ValueError("expected a new private SQLite target")
            self.data["targets"][node] = target.relative_to(self.folder).as_posix()
            if self.template and node in FILES:
                self.template.file(target)
        return result

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_call(self) -> Generator[None, Any, Any]:  # type: ignore[override]
        super().pytest_runtest_call()
        with (
            self.template.memory("engine")
            if self.template and self.node == MEMORY
            else nullcontext()
        ):
            return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self) -> Generator[None, Any, Any]:  # type: ignore[override]
        super().pytest_runtest_teardown()
        result = yield
        if self.node in FILES:
            self.ordinal += 1
            ticket = "child-" + uuid.uuid4().hex
            identity = {
                **self.data["context"],
                "ticket": ticket,
                "parent_ticket": self.data["ticket"],
                "role": "verifier",
                "node": self.node,
                "phase": self.phase,
                "ordinal": self.ordinal,
                "parent_pid": os.getpid(),
            }
            step: Document = {
                "phase": self.phase,
                "launch": identity,
                "ticket": ticket,
                "child": None,
            }
            self.steps.append(step)
            self.save()  # obligation recorded before Popen, including a missing child
            self.launching = ticket
            step["child"] = _launch(self.folder, ticket, identity, self.data["targets"][self.node])
            self.save()
        return result


def _source(config: pytest.Config, sample: bool) -> Document:
    import mendari
    from tests import conftest
    from tests.support import writer_pin

    if (
        config.rootpath != ROOT
        or config.inipath != ROOT / "pyproject.toml"
        or config.option.markexpr != writer_pin.DEFAULT_MARKS
        or (not sample and not writer_pin.whole_run(config))
        or conftest.POSTGRES_URL
        or writer_pin.marks() != proof.WRITERS
    ):
        raise ValueError("unexpected bridge source, selection or database")
    suite.check_imports(ROOT, sys.modules)
    with (ROOT / "uv.lock").open("rb") as lock:
        locked = {(p["name"], p["version"]) for p in tomllib.load(lock)["package"]}
    runner_versions = {
        ("mendari", mendari.__version__),
        ("pytest", pytest.__version__),
        ("pytest-xdist", metadata.version("pytest-xdist")),
    }
    if not runner_versions <= locked:
        raise ValueError("bridge version or runner is inconsistent with the lock")
    return {
        "version": mendari.__version__,
        "inputs_sha256": inventory.inputs(ROOT),
        "writers": writer_pin.marks(),
        "python": sys.version.split()[0],
        "pytest": pytest.__version__,
        "xdist": metadata.version("pytest-xdist"),
        "environment_sha256": digest(sorted((d.name, d.version) for d in metadata.distributions())),
    }


class Runner(suite.Observer):
    def __init__(self, folder: Path) -> None:
        super().__init__()
        self.folder = folder
        self.request = json.loads((folder / "request.json").read_bytes())
        self.sample = self.request["sample"]
        self.inventory: Document | None = None
        self.collecting: str | None = None
        self.operations: list[Document] = []
        self.fixtures: Fixtures | None = None
        self.witnesses: dict[str, str] = {}

    def pytest_sessionstart(self, session: pytest.Session) -> None:
        self.local = getattr(session.config, "workerinput", {}).get("workerid", "local")
        self.source = _source(session.config, self.sample)
        # Only the disposable interpreter installs an audit hook. Never export arguments.
        sys.addaudithook(self.audit)

    def audit(self, event: str, args: tuple[Any, ...]) -> None:
        if self.collecting is not None and event in OPERATIONS:
            operation = {"collector": self.collecting, "event": event}
            frame: FrameType | None = sys._getframe(1)
            while frame:
                module = frame.f_globals.get("__name__", "")
                if module.startswith("tests."):
                    operation["caller"] = module + "." + frame.f_code.co_name
                    break
                frame = frame.f_back
            self.operations.append(operation)

    @pytest.hookimpl(wrapper=True)
    def pytest_make_collect_report(self, collector: pytest.Collector) -> Generator[None, Any, Any]:
        previous, self.collecting = self.collecting, collector.nodeid
        try:
            return (yield)
        finally:
            self.collecting = previous

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        super().pytest_collection_finish(session)
        try:
            self.inventory = inventory.build(session.items, sample=self.sample)
        except ValueError as error:
            # Only our declaration errors, never pytest tracebacks or captured output.
            (self.folder / "declaration.json").write_text(json.dumps({"error": str(error)}))
            raise
        if session.config.option.collectonly:
            return
        if (
            not self.sample
            or self.local != "gw0"
            or [i.nodeid for i in session.items] != list(SAMPLE)
        ):
            raise ValueError("the fixture trial only runs its named sample on one worker")
        context = {
            "run_id": self.request["run_id"],
            "mode": self.request["mode"],
            "worker": self.local,
            "ticket": self.request["ticket"],
            "role": "worker",
            "revision": self.request["revision"],
            "inventory_sha256": digest([self.source, self.collection, self.inventory]),
        }
        self.fixtures = Fixtures(self.folder, context)
        session.config.pluginmanager.register(self.fixtures)
        self.fixtures.data["selected"] = [item.nodeid for item in session.items]
        sys.addaudithook(self.fixtures.audit)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtestloop(self) -> Generator[None, Any, Any]:
        with self.fixtures.observing() if self.fixtures else nullcontext():
            return (yield)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: Any) -> None:
        super().pytest_testnodedown(node, error)
        self.witnesses[node.workerinput["workerid"]] = node.workeroutput["e6_fixtures"]

    def report(self) -> Document:
        return {**super().report(), "fixture_witnesses": self.witnesses}

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        if self.source != _source(session.config, self.sample):
            raise ValueError("bridge imports changed during pytest")
        self.exitstatus = int(session.exitstatus)
        if self.local != "local":
            if (
                not self.collection
                or set(self.reports) != {"gw0"}
                or self.operations
                or not self.fixtures
            ):
                raise ValueError("missing worker collection or unaccounted collection operation")
            output: Document = session.config.workeroutput  # type: ignore[attr-defined]
            output["e6_fixtures"] = digest(self.fixtures.data)
            output["previous_suite"] = suite.witness(
                self.local, self.source, self.collection, self.reports[self.local], self.exitstatus
            )


def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    # Reuse the original post-wrapper status monitor. Only a scratch copy may write its
    # return-*.json and session-*.json beside itself. Do not register its tag-only plugin.
    copy = Path(os.environ["TMPDIR"]) / "_status.py"
    runpy.run_path(str(copy))["pytest_load_initial_conftests"](early_config)


runner: Runner


def pytest_configure(config: pytest.Config) -> None:
    global runner
    runner = Runner(Path(os.environ["TMPDIR"]))
    config.pluginmanager.register(runner)


def main(folder: Path) -> None:
    request = json.loads((folder / "request.json").read_bytes())
    args = ["-p", __name__, "-p", "no:cacheprovider", "--basetemp", str(folder / "pytest")]
    args += ["--output", str(folder / "test-results")]
    if request["mode"] == "collect":
        args += ["--collect-only", "-n0"]
    elif request["sample"]:
        args += ["-n1", "--max-worker-restart=0"]
    else:
        raise ValueError("default execution is not supported")
    if request["sample"]:
        args.extend(SAMPLE)
    status = pytest.main(args)
    report = {
        "session": runner.report(),
        "inventory": runner.inventory,
        "collection_operations": runner.operations,
        "pids": {name: p.pid for name, p in runner.processes.items()},
    }
    with (folder / "report.json").open("x") as output:
        json.dump(report, output, sort_keys=True, allow_nan=False)
    raise SystemExit(status)
