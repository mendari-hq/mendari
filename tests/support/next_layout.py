# SPDX-License-Identifier: Apache-2.0
"""A test-only SQLite template hook and catalog census. Inert unless explicitly loaded.

The latest release, 0.5.1, has this module and no hook for a whole suite. The two named tests can
still be observed: after the release's own db_target fixture has returned a private path, supply
an unchanged empty store at that path. Nothing replaces a fixture, assertion, store, policy or
writer fence. The bad template is a separate trial: a release that checks its layout, as 0.5.1
does, refuses it at the open. This is not expanded-layout suite coverage.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from collections.abc import Generator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

TABLES = {
    "engine": ("settings", "name", "audit_events", "decision_id"),
    "registry": ("hub_meta", "key", "hub_events", "subject"),
}
NODES = {
    "tests/test_audit.py::test_confirming_is_not_an_override[sqlite]": "engine",
    "tests/test_registry.py::test_a_signed_agent_is_published_once_and_read_back[sqlite]": (
        "registry"
    ),
}
Document = dict[str, Any]


def _reader(path: Path) -> sqlite3.Connection:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16 << 20:
        raise ValueError("invalid test database")
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)


def census(path: Path, kind: str) -> Document:
    """Read only. Include the actual DDL, not just visible column names or a claimed mark."""
    meta, key, table, subject = TABLES[kind]
    with closing(_reader(path)) as db:
        objects = db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_schema "
            "WHERE name NOT GLOB 'sqlite_*' ORDER BY type,name LIMIT 513"
        ).fetchall()
        trigger = [sql for t, n, _, sql in objects if t == "trigger" and n == f"{table}_writer"]
        if len(objects) > 512 or len(trigger) != 1:
            raise ValueError("unrecognized catalog or missing writer fence")
        settings = dict(
            db.execute(f"SELECT {key},value FROM {meta} WHERE {key} IN ('schema','layout')")
        )
        head = "0" * 64
        count = 0
        rows = db.execute(
            f"SELECT {subject},event,payload,created_at,prev_hash,hash FROM {table} "
            "ORDER BY seq LIMIT 129"
        )
        for count, (owner, event, body, at, previous, current) in enumerate(rows, 1):
            material = "\x1f".join((head, owner, event, body, at))
            if (
                count > 128
                or previous != head
                or hashlib.sha256(material.encode()).hexdigest() != current
            ):
                raise ValueError("unexpected trial chain")
            head = current
        return {
            "mark": settings["schema"],
            "layout": settings.get("layout"),
            "catalog_sha256": hashlib.sha256(
                json.dumps(objects, separators=(",", ":")).encode()
            ).hexdigest(),
            "trigger_sha256": hashlib.sha256(trigger[0].encode()).hexdigest(),
            "objects": len(objects),
            "events": count,
        }


def seed(template: Path, target: Path, kind: str, expected: Document) -> None:
    """Copy once before the store opens. Reject the wrong template, including an altered trigger."""
    if expected["events"] or expected["layout"] is not None or census(template, kind) != expected:
        raise ValueError("wrong, populated or non-baseline test template")
    target.touch(mode=0o600, exist_ok=False)
    try:
        with closing(_reader(template)) as src, closing(sqlite3.connect(target)) as dest:
            src.backup(dest)
        if census(target, kind) != expected:
            raise ValueError("test template copy differs")
    except BaseException:
        target.unlink(missing_ok=True)
        raise


# How each release notices the column no writer fills. A test that got further than its
# release should let it is not the control that was asked for.
INSERT_REFUSED, LAYOUT_REFUSED = "insert refused", "layout refused"
REFUSALS = {
    INSERT_REFUSED: ("IntegrityError", "NOT NULL constraint failed: decisions.e6_required"),
    LAYOUT_REFUSED: (
        "LayoutError",
        "mendari-engine/5 layout mismatch: changed table decisions (1).",
    ),
}


def refusal(when: str, error: BaseException) -> str | None:
    """Which refusal this is, by the exact error, at the one place its release gives it."""
    for name, (kind, words) in REFUSALS.items():
        phase = "call" if name == INSERT_REFUSED else "setup"
        if when == phase and type(error).__name__ == kind and str(error) == words:
            return name
    return None


def require_result(results: list[str], *, control: bool, refused: str = INSERT_REFUSED) -> None:
    if results != ([refused] if control else ["passed"]):
        raise ValueError("missing, skipped, extra or unexpected tagged test result")


class _Trial:
    def __init__(self, folder: Path, control: bool) -> None:
        self.folder = folder
        self.control = control
        self.nodes = {n: k for n, k in NODES.items() if not control or k == "engine"}
        self.observed: dict[str, Document] = {}
        self.results: dict[str, list[str]] = {node: [] for node in self.nodes}
        self.targets: dict[str, Path] = {}

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(self, fixturedef: Any, request: Any) -> Generator[None, Any, Any]:
        result = yield
        if fixturedef.argname != "db_target":
            return result
        from mendari import AuditStore
        from mendari.hub.registry import RegistryStore

        node = request.node.nodeid
        kind = self.nodes[node]
        target = Path(result)
        if node in self.targets or target.parent != request.getfixturevalue("tmp_path"):
            raise ValueError("unexpected tagged trial target")
        template = self.folder / f"{kind}.db"
        (AuditStore if kind == "engine" else RegistryStore)(template).close()
        if self.control:
            # A real NOT NULL column on an empty expendable template. No trigger changes.
            with closing(sqlite3.connect(template)) as db, db:
                db.execute("ALTER TABLE decisions ADD COLUMN e6_required TEXT NOT NULL")
        before = census(template, kind)
        seed(template, target, kind, before)
        self.targets[node] = target
        self.observed[node] = before
        return result

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self, item: Any, call: Any) -> Generator[None, Any, Any]:
        report = yield
        if report.when == "call" or not report.passed:
            outcome = report.outcome
            if report.failed and call.excinfo is not None:
                outcome = refusal(report.when, call.excinfo.value) or outcome
            self.results[item.nodeid].append(outcome)
        return report

    def report(self) -> Document:
        from importlib.util import find_spec

        # A release with layout recognition has to refuse before a test writes anything.
        refused = LAYOUT_REFUSED if find_spec("mendari.core.layout") else INSERT_REFUSED
        for node, kind in self.nodes.items():
            require_result(self.results[node], control=self.control, refused=refused)
            before = self.observed[node]
            after = census(self.targets[node], kind)
            events = after.pop("events")
            if (
                after != {k: v for k, v in before.items() if k != "events"}
                or bool(events) == self.control
            ):
                raise ValueError("tagged trial changed the catalog or missed its write")
            before["events_after"] = events
            before["result"] = self.results[node][0]
        return self.observed


def main() -> None:
    folder = Path.cwd()
    root = Path(sys.argv[1]).resolve()
    trial = _Trial(folder, control=sys.argv[2] == "control")
    sys.path[:0] = [str(root / "src"), str(root)]
    os.chdir(root)
    import mendari

    if Path(mendari.__file__).resolve() != root / "src/mendari/__init__.py":
        raise ValueError("wrong tagged application")
    result = pytest.main(
        ["-n0", "-p", "no:cacheprovider", "--basetemp", str(folder / "trials"), *trial.nodes],
        plugins=[trial],
    )
    if result != (pytest.ExitCode.TESTS_FAILED if trial.control else pytest.ExitCode.OK):
        raise ValueError("unexpected result from the predecessor tests")
    (folder / "observed.json").write_text(json.dumps(trial.report()))


if __name__ == "__main__":
    main()
