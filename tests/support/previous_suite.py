# SPDX-License-Identifier: Apache-2.0
"""Read-only pytest observer. Only this file and, on a template, previous_suite_child.py cross
into a tagged suite's interpreter.

The driver copies it into a fresh directory outside both checkouts. Load by name
so local xdist workers receive the same plugin. No fixture, selector or application
import path is supplied by the candidate. On a template each pytest process also keeps a ledger
of the child launches the tag's own hook counted (`Ledger`), for the collector to match with
the reports the children write of themselves.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import tomllib
import warnings
from collections.abc import Mapping
from importlib import metadata
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import pytest

Document = dict[str, Any]
EXCLUDED = {"browser", "slow", "older"}
# The module previous_suite_child.py is loaded as, by the line the collector adds to the tag's
# environment for a run on a template; and the events on which the tag's hook counts a launch.
CHILD = "_previous_suite_child"
LAUNCHES = frozenset({"subprocess.Popen", "os.posix_spawn", "os.system", "os.fork"})
# xdist hands execnet ten seconds to terminate a worker after pytest finishes.
# A full-suite interpreter can still be releasing its objects then. Bound this
# phase separately from the test run and continue to require a clean OS exit.
WORKER_EXIT_GRACE_S = 60
# What a failed phase leaves for whoever reads the run's own report. It decides nothing, but for
# whether a reviewed rerun rule names the failure (scripts/previous_suite.py, RERUNS).
FAILURES = 100
FAILURE_TEXT = 4_000
# Between a name and its value: a colon or an equals sign, or a comma after a quoted name, as a
# header list or a pair prints.
_BETWEEN = r"(?:\\?[\"']\s*[:=,]|\s*[:=])\s*"
_SECRET_WORD = "password|passwd|pwd|secret|token|api[_-]?key|authorization|credential"
_REDACTIONS = (
    (re.compile(r"-----BEGIN [^-]*-----.*?(?:-----END [^-]*-----|\Z)", re.S), "<key>"),
    (re.compile(r"[A-Za-z][\w+.-]{0,30}://[^\s\"'<>]+"), "<url>"),
    # An Authorization value can be a scheme and several parts: all of it, or the line's rest.
    (
        re.compile(
            rf"(?i)\b((?:proxy-)?authorization){_BETWEEN}"
            r"(?:b?([\"'])(?:\\.|(?!\2)[^\\\r\n])*\2|[^\r\n]*)"
        ),
        r"\1=<redacted>",
    ),
    (
        re.compile(
            rf"(?i)((?:{_SECRET_WORD})[\w-]{{0,40}}){_BETWEEN}"
            r"(?:(?:bearer|basic)\s+)?(?:b?(\\?[\"']).*?\2|[^\s,;)}\]]+)"
        ),
        r"\1=<redacted>",
    ),
    (re.compile(r"(?i)\b(bearer|basic)\s+[\w+/=.~-]+"), r"\1 <redacted>"),
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), "<long value>"),
    # A random value mixes cases and digits. A test's name or a path does not.
    (
        re.compile(r"(?<![\w+=-])(?=[\w+=-]*\d)(?=[\w+=-]*[a-z])(?=[\w+=-]*[A-Z])[\w+=-]{20,}"),
        "<long value>",
    ),
    (re.compile(r"\x1b\[[0-9;]*[A-Za-z]|[\x00-\x08\x0b-\x1f\x7f]"), ""),
)


def digest(value: Any) -> str:
    body = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode()).hexdigest()


def redact(text: str) -> str:
    """Without the test database's own password, or a URL, key, random value or named credential
    in the forms above. A secret written another way, as in a sentence, can remain."""
    for name in ("MENDARI_TEST_DATABASE_URL", "MENDARI_TEST_POOLER_URL"):
        password = urlsplit(os.environ.get(name, "")).password
        for word in {password, unquote(password)} if password else ():
            text = text.replace(word, "<redacted>")
    for pattern, kept in _REDACTIONS:
        text = pattern.sub(kept, text)
    return text


def failure(report: Any) -> Document:
    """The exception's type and the end of pytest's own text, where the error is. Read from the
    finished report, so nothing is asked of the test, its fixtures or its worker."""
    shown = report.longrepr
    raised = getattr(getattr(shown, "reprcrash", None), "message", "")
    qualified = re.match(r"([A-Za-z_][\w.]{0,199})(?=:|$)", raised)
    entries = getattr(getattr(shown, "reprtraceback", None), "reprentries", None) or []
    named = [
        place.message
        for entry in entries
        if (place := getattr(entry, "reprfileloc", None))
        and re.fullmatch(r"[A-Za-z_][\w.]{0,199}", place.message)
    ]
    kind = named[-1] if named else "unknown"
    if qualified and (not named or qualified[1].rpartition(".")[2] == kind):
        kind = qualified[1]
    # Redact the whole text before cutting it, so no cut can hide half of what a rule looks for.
    text = redact(str(shown))
    if len(text) > FAILURE_TEXT:
        text = "[...]" + text[5 - FAILURE_TEXT :]
    return {"node": report.nodeid, "phase": report.when, "type": kind, "text": text}


def check_imports(root: Path, modules: Mapping[str, Any]) -> None:
    """Check submodules too. A matching version in a different installation is insufficient."""
    for name, module in list(modules.items()):
        package = name.partition(".")[0]
        if package not in {"mendari", "tests"} or module is None:
            continue
        base = root / "src" if package == "mendari" else root
        expected = base.joinpath(*name.split("."))
        path = Path(getattr(module, "__file__", None) or "").resolve()
        if path not in (expected.with_suffix(".py"), expected / "__init__.py"):
            raise ValueError("wrong predecessor source")


def source(config: pytest.Config) -> Document:
    import mendari
    from tests import conftest
    from tests.support import writer_pin

    root = Path.cwd().resolve()
    # The whole default suite, or the one test a reviewed rerun rule names, alone.
    alone = getattr(config.option, "previous_suite_rerun", "")
    if (
        config.rootpath != root
        or config.inipath != root / "pyproject.toml"
        or root != writer_pin.ROOT
        or not (config.args == [alone] if alone else writer_pin.whole_run(config))
        or config.option.markexpr != writer_pin.DEFAULT_MARKS
    ):
        raise ValueError("not the default predecessor suite")
    if (
        Path(sys.prefix).resolve() != root / ".venv"
        or Path(sys.executable) != root / ".venv/bin/python"
    ):
        raise ValueError("wrong predecessor interpreter")
    marks = writer_pin.marks()
    check_imports(root, sys.modules)
    with (root / "uv.lock").open("rb") as stream:
        locked = {(p["name"], p["version"]) for p in tomllib.load(stream)["package"]}
    runner = {
        "mendari": mendari.__version__,
        "pytest": pytest.__version__,
        "pytest-xdist": metadata.version("pytest-xdist"),
    }
    if not runner.items() <= locked or metadata.version("mendari") != mendari.__version__:
        raise ValueError("predecessor or test runner disagrees with its lock")
    return {
        "version": mendari.__version__,
        "module": Path(mendari.__file__).resolve().relative_to(root).as_posix(),
        "writers": marks,
        "postgres_configured": bool(conftest.POSTGRES_URL),
        "python": sys.version.split()[0],
        "interpreter": Path(sys.executable).relative_to(root).as_posix(),
        "pytest": pytest.__version__,
        "xdist": runner["pytest-xdist"],
        "environment_sha256": digest(sorted((d.name, d.version) for d in metadata.distributions())),
    }


def witness(
    name: str, source: Document, collection: Document, reports: Document, exitstatus: int
) -> Document:
    """Each worker confirms its own imports, entire collection and assigned results."""
    return {
        "id": name,
        "source": source,
        "collection_sha256": digest(collection),
        "reports_sha256": digest(reports),
        "exitstatus": exitstatus,
    }


# A Python's own name, and the options it may be given before its program that take no value.
PYTHON = re.compile(r"python[0-9.]*")
FLAGS = re.compile(r"-[bBdEhiIOPqRsSuvVx]+")


def interpreter_options(words: Any) -> str | None:
    """The single-letter options a Python command line gives the interpreter before its program
    (`-I -S` and `-IS` alike: "IS"), sorted; None for a command that is not a Python's."""
    if isinstance(words, (str, bytes, os.PathLike)):  # one word: the program alone
        words = [words]
    words = [os.fsdecode(word) for word in words or ()]
    if not words or not PYTHON.fullmatch(os.path.basename(words[0])):
        return None
    letters: set[str] = set()
    for word in words[1:]:
        if not FLAGS.fullmatch(word):
            break
        letters.update(word[1:])
    return "".join(sorted(letters))


class Ledger:
    """Each child launch the tag's hook counted in this process, for whom, when and which process.

    The hook counts a launch on an audit event or after a multiprocessing start, on its current
    owner (a test, or a fixture wider than one). This ledger reads that count right after the
    hook does, on the same event (its audit hook is added after the hook's) or around the same
    start, and keeps one entry per launch: the owner, the instant before the process began
    (`time.monotonic_ns`, one clock for every process of the machine), the process it started
    (its pid and, on Linux, its start time, read once the call that started it returns:
    `subprocess.Popen`, `os.posix_spawn`, a multiprocessing start) and, for a Python command
    line, the options it gave the interpreter. `os.fork` is not wrapped: the warning it gives in
    a process with threads names its caller, which a wrapper would change; a bare fork's launch
    and an `os.system` shell's have no process, and the collector refuses them unreported.
    A count it did not see rise as it happened is `unledgered`, which the collector refuses.
    Nothing here changes what the hook counts or what a test sees: each wrapper returns or
    raises what it wraps."""

    def __init__(self, child: Any, hook: Any) -> None:
        self.child = child
        self.hook = hook
        self.seen: dict[str, int] = {}
        self.launches: list[Document] = []
        self.guard = threading.Lock()
        self.pending = threading.local()

    def sync(self, at: int, how: str, options: str | None = None) -> list[Document]:
        owner = self.hook.owner
        record = self.hook.nodes.get(owner)
        count = record["children"] if record else 0
        made: list[Document] = []
        with self.guard:
            new = count - self.seen.get(owner, 0)
            if new > 0:
                self.seen[owner] = count
                made = [
                    {"owner": owner, "at": at, "how": how, "process": None, "options": options}
                    for _ in range(new)
                ]
                self.launches.extend(made)
        return made

    def started(self, entries: list[Document], pid: Any) -> None:
        """The process those launches started, once the call that started it has returned."""
        if not entries or type(pid) is not int or pid <= 0:
            return
        found = self.child._stat(pid)
        with self.guard:
            for entry in entries:
                entry["process"] = [pid, found[1] if found else None]

    def _waiting(self) -> list[Document]:
        waiting: list[Document] = getattr(self.pending, "entries", None) or []
        self.pending.entries = []
        return waiting

    def audit(self, event: str, args: tuple[Any, ...]) -> None:
        if event not in LAUNCHES:
            return
        options = None
        if event in ("subprocess.Popen", "os.posix_spawn"):
            options = interpreter_options(args[1])
        made = self.sync(time.monotonic_ns(), event, options)
        if made and event in ("subprocess.Popen", "os.posix_spawn"):
            self.pending.entries = [*(getattr(self.pending, "entries", None) or []), *made]

    def install(self) -> None:
        import subprocess
        from multiprocessing.process import BaseProcess

        start = BaseProcess.start
        execute = subprocess.Popen._execute_child  # type: ignore[attr-defined]
        ledger = self

        def started(process: BaseProcess) -> None:
            at = time.monotonic_ns()
            try:
                start(process)
            finally:
                ledger.started(ledger.sync(at, "multiprocessing"), process.pid)

        def execute_child(popen: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return execute(popen, *args, **kwargs)
            finally:
                ledger.started(ledger._waiting(), getattr(popen, "pid", None))

        def returning(original: Any) -> Any:
            def call(*args: Any, **kwargs: Any) -> Any:
                pid = None
                try:
                    pid = original(*args, **kwargs)
                    return pid
                finally:  # a start that raised leaves nothing waiting for the next
                    ledger.started(ledger._waiting(), pid)

            return call

        # Over the hook's own patch, which restores the original at its session's end.
        BaseProcess.start = started  # type: ignore[method-assign,assignment]
        subprocess.Popen._execute_child = execute_child  # type: ignore[attr-defined]
        for name in ("posix_spawn", "posix_spawnp"):
            if hasattr(os, name):
                setattr(os, name, returning(getattr(os, name)))
        sys.addaudithook(self.audit)

    def report(self) -> Document:
        with self.guard:
            unledgered = {
                owner: record["children"] - self.seen.get(owner, 0)
                for owner, record in self.hook.nodes.items()
                if record["children"] != self.seen.get(owner, 0)
            }
            return {
                "process": list(self.child.PROCESS),
                "launches": [dict(entry) for entry in self.launches],
                "unledgered": unledgered,
            }


def ledger(config: pytest.Config) -> Ledger | None:
    """On a template with child reports, a ledger over the tag's hook; else none."""
    child = sys.modules.get(CHILD)
    if child is None or getattr(child, "FOLDER", None) is None:
        return None
    hook = config.pluginmanager.get_plugin("layout-hook")
    if hook is None:
        return None
    found = Ledger(child, hook)
    found.install()
    return found


class Observer:
    def __init__(self) -> None:
        self.modules: list[str] = []
        self.items: dict[str, list[str]] = {}
        self.excluded: list[str] = []
        self.collection: Document | None = None
        self.reports: Document = {}
        self.workers: Document = {}
        self.processes: dict[str, subprocess.Popen[bytes]] = {}
        self.channels: dict[str, Any] = {}
        self.channel_errors: list[str] = []
        self.warnings: list[list[str]] = []
        self.failures: list[Document] = []
        self.failures_omitted = 0
        self.local = "local"
        self.exitstatus: int | None = None
        self.ledger: Ledger | None = None

    def pytest_sessionstart(self, session: pytest.Session) -> None:
        self.source = source(session.config)
        self.local = getattr(session.config, "workerinput", {}).get("workerid", "local")
        # After every pytest_configure: the tag's hook has added its audit hook by now.
        self.ledger = ledger(session.config)

    def pytest_collectreport(self, report: Any) -> None:
        if not report.passed:
            raise ValueError("skipped or failed predecessor collection")
        if report.nodeid.endswith(".py") and "::" not in report.nodeid:
            self.modules.append(report.nodeid)

    def pytest_itemcollected(self, item: Any) -> None:
        if item.nodeid in self.items:
            raise ValueError("duplicate predecessor node")
        self.items[item.nodeid] = sorted(EXCLUDED.intersection(m.name for m in item.iter_markers()))

    def pytest_deselected(self, items: list[Any]) -> None:
        self.excluded.extend(item.nodeid for item in items)

    def pytest_collection_finish(self, session: Any) -> None:
        selected = [item.nodeid for item in session.items]
        excluded = {node: marks for node, marks in self.items.items() if marks}
        if (
            not selected
            # Pytest can reorder parametrized fixtures. Keep its final order for comparison.
            or sorted(selected) != sorted(self.items.keys() - excluded.keys())
            or sorted(self.excluded) != sorted(excluded)
        ):
            raise ValueError("missing, hidden or unexpectedly deselected predecessor nodes")
        self.collection = {
            "modules": sorted(self.modules),
            "selected": selected,
            "deselected": excluded,
        }

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        worker = getattr(report, "worker_id", self.local)
        phase: list[str] = [report.when, report.outcome]
        if hasattr(report, "wasxfail"):
            phase.append("xfail")
        elif report.skipped:
            reason = report.longrepr
            if not isinstance(reason, (tuple, list)) or len(reason) != 3:
                raise ValueError("missing skip reason")
            phase.append(digest(reason[2]))
        self.reports.setdefault(worker, {}).setdefault(report.nodeid, []).append(phase)
        if report.failed and len(self.failures) < FAILURES:
            self.failures.append({"worker": worker, **failure(report)})
        elif report.failed:
            self.failures_omitted += 1

    def pytest_warning_recorded(
        self, warning_message: warnings.WarningMessage, when: str, nodeid: str
    ) -> None:
        warning = warning_message
        category = warning.category or type(warning.message)
        self.warnings.append(
            [
                when,
                nodeid,
                f"{category.__module__}.{category.__qualname__}",
                Path(warning.filename).name,
                str(warning.lineno),
                digest(str(warning.message)),
            ]
        )

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node: Any) -> None:
        """Retain each local xdist process until its OS exit can be checked.

        The locked execnet transport exposes the Popen object on the
        controller. Unsupported transports cannot provide this evidence.
        """
        name = node.workerinput["workerid"]
        process = getattr(getattr(node.gateway, "_io", None), "popen", None)
        if name in self.processes or not isinstance(process, subprocess.Popen):
            raise ValueError("expected one local process per predecessor worker")
        # Only this collector's local node manager. Leave the class default and any
        # nested test sessions alone. No pytest, process or time-limit failure is ignored.
        node.nodemanager.EXIT_TIMEOUT = WORKER_EXIT_GRACE_S
        self.processes[name] = process

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: Any) -> None:
        name = node.workerinput["workerid"]
        result = getattr(node, "workeroutput", {}).get("previous_suite")
        if error is not None or not result or name in self.workers:
            raise ValueError("missing, repeated or failed predecessor worker")
        self.workers[name] = result
        self.channels[name] = node.channel

    @pytest.hookimpl(specname="pytest_sessionfinish", tryfirst=True)
    def pytest_wait_for_worker_commands(self) -> None:
        """Let the completed workers return from pytest before xdist stops their gateways.

        xdist emits workerfinished inside pytest_sessionfinish. A worker can still be
        unwinding pytest_cmdline_main. On gateway termination execnet interrupts such a
        command after five seconds, independently of the process exit timeout.
        """
        until = time.monotonic() + WORKER_EXIT_GRACE_S
        for name, channel in self.channels.items():
            try:
                channel.waitclose(timeout=max(0.0, until - time.monotonic()))
            except Exception:
                # Allow normal xdist teardown to reap every process. The driver rejects
                # the run even if the late command and OS statuses happen to be zero.
                self.channel_errors.append(name)

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        if source(session.config) != self.source:
            raise ValueError("predecessor imports changed during the run")
        self.exitstatus = int(session.exitstatus)
        if self.ledger is not None:
            child = self.ledger.child
            with Path(child.FOLDER, f"ledger-{child.STEM}.json").open("x") as stream:
                json.dump(self.ledger.report(), stream, sort_keys=True)
        if self.local != "local":
            output: Document = session.config.workeroutput  # type: ignore[attr-defined]
            if not self.collection or set(self.reports) != {self.local}:
                raise ValueError("incomplete predecessor worker")
            output["previous_suite"] = witness(
                self.local, self.source, self.collection, self.reports[self.local], self.exitstatus
            )

    def report(self) -> Document:
        # xdist forwards warnings to the controller. Keep multiplicity, ignore arrival order.
        return {
            "source": self.source,
            "collection": self.collection,
            "reports": self.reports,
            "workers": self.workers,
            "worker_channel_errors": self.channel_errors,
            "worker_process_returncodes": {
                name: process.wait(timeout=30) for name, process in self.processes.items()
            },
            "warnings": sorted(self.warnings),
            # For a person reading this run alone. No comparison or summary uses them.
            "failures": self.failures,
            "failures_omitted": self.failures_omitted,
            "exitstatus": self.exitstatus,
        }


OBSERVER = Observer()


def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    """Capture the completed command after *all* pluggy wrappers return.

    A tryfirst wrapper can itself be wrapped by a later conftest. Observe
    the hook result instead, including an exception after session finish.
    Check session completion independently. A later command wrapper can
    return success after a failed session, and an OS exit code can truncate
    a command result. Neither can replace earlier evidence.
    """

    def completed(outcome: Any, name: str, implementations: Any, kwargs: Any) -> None:
        if name == "pytest_sessionfinish":
            session = kwargs["session"]
            if session.config is not early_config:
                return
            phase = "session"
            result = session.exitstatus if outcome.exception is None else None
        elif name == "pytest_cmdline_main" and kwargs.get("config") is early_config:
            phase = "return"
            result = outcome.get_result() if outcome.exception is None else None
        else:
            return
        worker = getattr(early_config, "workerinput", {}).get("workerid", "controller")
        if not re.fullmatch(r"gw[0-9]+|controller", worker):
            raise ValueError("unexpected predecessor worker name")
        code = (
            int(result) if result is not None and type(result) in (int, pytest.ExitCode) else None
        )
        with Path(__file__).with_name(f"{phase}-{worker}.json").open("x") as stream:
            json.dump(code, stream)

    early_config.pluginmanager.add_hookcall_monitoring(lambda *args: None, completed)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--previous-suite-rerun",
        default="",
        help="the one test a reviewed rerun rule names, run again alone",
    )


def pytest_configure(config: pytest.Config) -> None:
    child = sys.modules.get(CHILD)
    if child is not None:
        child.session()  # this pytest process is the collector's, not a test's child
    config.pluginmanager.register(OBSERVER)


if __name__ == "__main__":
    # -I omits both directories. Add just the predecessor root (like python -m pytest)
    # and this observer's scratch directory before xdist takes its copy of sys.path.
    folder = Path(__file__).parent
    sys.path[:0] = [str(Path.cwd()), str(folder)]
    plugin = Path(__file__).stem
    code = pytest.main(["-p", plugin, "-o", f"cache_dir={folder / 'pytest-cache'}", *sys.argv[1:]])
    with (folder / "report.json").open("x") as output:
        json.dump(sys.modules[plugin].OBSERVER.report(), output, sort_keys=True, allow_nan=False)
    raise SystemExit(code)
