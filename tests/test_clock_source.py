# SPDX-License-Identifier: Apache-2.0
"""All application clocks come from core.clock, including callable defaults."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mendari import AuditStore
from mendari.core import clock


def test_stdlib_clock_reads_are_confined_to_the_clock_and_os_meters() -> None:
    root = Path(__file__).resolve().parents[1] / "src/mendari"
    banned = {
        "datetime.datetime.now",
        "datetime.datetime.utcnow",
        "datetime.datetime.today",
        "datetime.date.today",
        "time.time",
        "time.time_ns",
        "time.monotonic",
        "time.monotonic_ns",
        "time.perf_counter",
        "time.perf_counter_ns",
        "time.thread_time",
    }
    failures = []
    os_reads: dict[str, int] = {}
    for path in root.rglob("*.py"):
        rel = path.relative_to(root).as_posix()
        if rel == "core/clock.py":
            continue
        tree = ast.parse(path.read_text())
        aliases = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                aliases.update({a.asname or a.name: a.name for a in node.names})
            elif isinstance(node, ast.ImportFrom) and node.module in {"datetime", "time"}:
                aliases.update({a.asname or a.name: f"{node.module}.{a.name}" for a in node.names})
        watchdog = {
            id(n): method.name
            for cls in tree.body
            if isinstance(cls, ast.ClassDef) and cls.name == "_Watchdog"
            for method in cls.body
            if isinstance(method, ast.FunctionDef) and method.name in {"arm", "_run"}
            for n in ast.walk(method)
        }
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Name, ast.Attribute)):
                continue
            name, dot, suffix = ast.unparse(node).partition(".")
            symbol = aliases.get(name, name) + dot + suffix
            if symbol not in banned:
                continue
            if rel == "core/db.py" and id(node) in watchdog and symbol == "time.monotonic":
                method_name = watchdog[id(node)]
                os_reads[method_name] = os_reads.get(method_name, 0) + 1
                continue
            if rel == "core/patterns.py" and symbol == "time.thread_time":
                continue
            failures.append((rel, node.lineno, symbol))
    assert failures == []
    assert os_reads == {"arm": 1, "_run": 1}


def test_database_clock_survives_process_skew_and_backwards_steps(db_target: str) -> None:
    import time

    before = datetime.now(UTC)
    with AuditStore(db_target) as first, AuditStore(db_target) as second:
        stamps = []
        for store, skew in ((first, 60), (second, -60)):
            instant = before + timedelta(seconds=skew)

            def simulated_now(value: datetime = instant) -> datetime:
                return value

            with (
                clock.override(utc=simulated_now, monotonic=time.monotonic),
                store._db.session(exclusive=True) as db,
            ):
                rows = store._append_many(
                    db,
                    "deployment.recorded",
                    [("deployment:test", {}), ("deployment:test", {})],
                )
                assert rows[0]["created_at"] == rows[1]["created_at"]
                stamps.append(datetime.fromisoformat(rows[0]["created_at"]))
        assert before - timedelta(milliseconds=1) <= stamps[0] <= stamps[1] <= datetime.now(UTC)
        future = before + timedelta(days=1)
        with (
            clock.override(utc=lambda: future, monotonic=time.monotonic, chain_uses_clock=True),
            first._db.session(exclusive=True) as db,
        ):
            first._append(db, "deployment:test", "deployment.recorded", {})
        with second._db.session(exclusive=True) as db:
            rows = second._append_many(db, "deployment.recorded", [("deployment:test", {})])
        assert rows[0]["created_at"] == future.isoformat(timespec="milliseconds")


def test_mixed_precision_head_is_compared_as_an_instant() -> None:
    legacy = "2030-01-01T00:00:00.123456+01:00"
    assert clock.chain_timestamp(legacy, "2029-12-31T23:00:00.123+00:00") == legacy
    newer = "2029-12-31T23:00:00.124+00:00"
    assert clock.chain_timestamp(legacy, newer) == newer


def test_registry_stamps_follow_the_database_across_writers(db_target: str) -> None:
    from mendari.hub.registry import RegistryStore

    future = datetime(2099, 1, 1, tzinfo=UTC)
    with RegistryStore(db_target) as first, RegistryStore(db_target) as second:
        with clock.override(utc=lambda: future, monotonic=lambda: 0):
            first.create_namespace("first", "community", "First")
        with clock.override(utc=lambda: future, monotonic=lambda: 0, chain_uses_clock=True):
            second.create_namespace("second", "community", "Second")
        first.create_namespace("third", "community", "Third")
        with first._db.session(exclusive=False) as db:
            stamps = [
                r["created_at"] for r in db.all("SELECT created_at FROM hub_events ORDER BY seq")
            ]
        assert datetime.fromisoformat(stamps[0]) < future
        assert stamps[1:] == [future.isoformat(timespec="milliseconds")] * 2
        assert first.verify()["ok"]
