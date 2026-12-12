# SPDX-License-Identifier: Apache-2.0
"""The log is outside the chain's lock (ADR-0039, point 4): no site of it is in the ratchet's
baselines, none of its sessions is exclusive, it waits for no decision and no decision for it, and
a decision still runs one statement under the lock.

On SQLite, whose one write lock every chained write takes too, nothing of a turn but its write holds
it: the read, the checks, the building and the signing hold none."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from mendari.core import failpoints
from mendari.core.audit import AuditStore
from mendari.core.db import Backend
from mendari.core.log.integrator import Integrator, Turn
from tests.conftest import ROOT, postgres_target
from tests.test_log_integrator import KEY, NEXT, chained, every_event_is_a_leaf

BASELINES = ROOT / "tests" / "baselines"
POINTS = ("log.integrate.read", "log.sign", "log.integrate.write")


def test_no_baseline_of_the_lock_names_a_site_of_the_log() -> None:
    named = [
        path.name
        for path in sorted(BASELINES.glob("lock*.json"))
        if "mendari.core.log" in path.read_text(encoding="utf-8")
    ]
    assert list(BASELINES.glob("lock*.json")) and named == []


def test_a_decision_still_runs_one_statement_under_the_lock() -> None:
    held = json.loads((BASELINES / "round_trips.json").read_text())["scenarios"]
    decisions = {name: kept for name, kept in held.items() if name.startswith("decide")}
    recorded = [kept for kept in decisions.values() if kept["exclusive_sessions"]]
    assert recorded
    assert all(
        (kept["exclusive_sessions"], kept["statements_under_lock"]) == (1, 1) for kept in recorded
    )
    assert held["log.integrate"]["exclusive_sessions"] == 0


def test_no_session_of_the_integrator_is_exclusive(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AuditStore(db_target) as store:
        chained(store, 300)
        asked: list[bool] = []
        backend = type(store._db)
        session = backend.session

        def recorded(self: Backend, *given: Any, **named: Any) -> Any:
            asked.append(bool(given[0] if given else named.get("exclusive", True)))
            return session(self, *given, **named)

        monkeypatch.setattr(backend, "session", recorded)
        with store._db.session(exclusive=True):
            pass
        assert asked == [True]  # it sees one
        asked.clear()
        Integrator(store, None).turn()
        Integrator(store, KEY).turn()
        Integrator(store, KEY, NEXT).turn(introduce=True)
        Integrator(store, NEXT).turn(heartbeat=True)
        assert True not in asked
        monkeypatch.undo()
        every_event_is_a_leaf(db_target)


def test_on_postgres_neither_the_log_nor_a_chained_write_waits_for_the_other() -> None:
    with postgres_target() as target, AuditStore(target) as store, AuditStore(target) as other:
        chained(store, 3)
        reached: list[str] = []

        def writes(name: str, context: Mapping[str, Any]) -> None:
            reached.append(name)
            chained(other, 1)  # its lock is free, whatever the integrator is at

        with failpoints.install(dict.fromkeys(POINTS, writes)):
            assert Integrator(store, KEY).turn() == Turn(leaves=3, signed=True)
        assert reached == list(POINTS)
        with other._db.session(exclusive=True) as db:
            db.all("SELECT 1 AS one")
            assert Integrator(store, KEY).turn() == Turn(leaves=3, signed=True)


def test_on_sqlite_only_the_write_holds_the_databases_lock(tmp_path: Path) -> None:
    target = str(tmp_path / "lock.db")
    with AuditStore(target) as store:
        chained(store, 3)
        free: list[str] = []

        def another_writes(name: str, context: Mapping[str, Any]) -> None:
            connection = sqlite3.connect(target, timeout=0, isolation_level=None)
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("ROLLBACK")
                free.append(name)
            finally:
                connection.close()

        with failpoints.install(dict.fromkeys(POINTS, another_writes)):
            assert Integrator(store, KEY).turn() == Turn(leaves=3, signed=True)
        assert free == list(POINTS)
