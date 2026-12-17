# SPDX-License-Identifier: Apache-2.0
"""The rules a raise of the mark must keep (ADR-0028, ADR-0040), proved with a release that does
not exist: one that writes the mark after each of this release's (`tests/support/later_mark.py`).

- **A server start migrates nothing.** An existing store of this release, met by a server of the
  later one, stays as it was to the byte, whatever `MENDARI_MIGRATE` says, through `create_app` and
  through the hosted entry point: the server reads it, says `not_migrated` and names the step. An
  empty database is still made. Every merge to `main` deploys, so nothing else would stand between
  a merged raise of the mark and the production database.
- **The named step takes either layout of this mark to one exact catalog:** the indexes that are
  missing are made, those that are there are kept, the `layout` row goes with the mark it
  described, and the store opens again.
- **It is whole or it is nothing:** a failure at each statement, or before the commit, leaves the
  older store as it was.

SQLite and Postgres."""

from __future__ import annotations

import itertools
import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore, Decision
from mendari.cli import main
from mendari.core import db as db_module
from mendari.core import tenancy
from mendari.core.layout import LayoutError
from mendari.errors import NotMigrated
from mendari.hub.registry import RegistryStore
from mendari.server.app import create_app
from tests.conftest import ROOT, TRIAGE_DIR, message, postgres_target, security_lines
from tests.support.later_mark import Described, describe, later, released, saved
from tests.support.queue_layout import prepare
from tests.support.released import BASELINES, catalog, contents, execute, mark_of, postgres

AGENT_ROUTE = "/api/agents/mendari-test/triage/decide"
Empty = Callable[[], str]


@pytest.fixture
def empty(db_target: str, tmp_path: Path) -> Iterator[Empty]:
    """Another empty database on `db_target`'s backend, each time it is called."""
    numbers = itertools.count()
    with ExitStack() as made:

        def another() -> str:
            if postgres(db_target):
                return made.enter_context(postgres_target())
            return str(tmp_path / f"other-{next(numbers)}.db")

        yield another


@pytest.fixture
def next_release(empty: Empty) -> Described:
    return describe({"engine": empty(), "registry": empty()})


def populated(target: str, triage_agent: Any, *, revision: int = 0) -> None:
    """Both stores of this release, with events in each, at either layout of the engine's mark."""
    with AuditStore(target) as store:
        for body in ("refill please", "chest pain since last night"):
            Decision(triage_agent, store=store)(message(body))
    with RegistryStore(target) as registry:
        registry.create_namespace("acme", "community", "Acme")
    if revision:
        prepare(target)


def state(target: str) -> tuple[Any, Any]:
    return catalog(target), contents(target)


def layout_rows(target: str) -> list[str]:
    return [row for row in contents(target)["settings"] if row.startswith("('layout'")]


# -- the named step --------------------------------------------------------------------------------


@pytest.mark.parametrize("marker", [None, "0", "1"])
def test_both_layouts_of_this_mark_reach_one_catalog(
    db_target: str,
    triage_agent: Any,
    empty: Empty,
    next_release: Described,
    marker: str | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    populated(db_target, triage_agent, revision=marker == "1")
    if marker == "0":
        execute(db_target, "INSERT INTO settings (name, value) VALUES ('layout', '0')")
    assert len(layout_rows(db_target)) == (marker is not None)
    before = contents(db_target)
    with released(next_release):
        assert main(["migrate", "--db", db_target]) == 0
        assert capsys.readouterr().out.splitlines() == [
            f"{b.name}: migrated from /{b.version} to /{b.version + 1}" for b in BASELINES.values()
        ]
        fresh = empty()
        AuditStore(fresh).close()
        RegistryStore(fresh).close()
        assert catalog(db_target) == catalog(fresh)
        for opener in (AuditStore, RegistryStore):
            with opener(db_target) as store:
                assert store.writes_refused is None and store.migrated is None
                assert store.verify()["ok"] and store._db.layout_revision == 0
        with AuditStore(db_target) as store:  # it writes, through the new fence
            store.hold_automation(
                org="default", agent_id=None, agent_digest=None, reason="held", set_by="u:1"
            )
    assert layout_rows(db_target) == []
    # Nothing else of what it held was touched: the marks and the layout's row alone.
    after = contents(db_target)
    for table, rows in before.items():
        kept = [r for r in rows if not r.startswith(("('schema', ", "('layout', "))]
        assert set(kept) <= set(after[table]), table


def test_a_failure_at_any_statement_leaves_the_older_store_whole(
    db_target: str,
    triage_agent: Any,
    next_release: Described,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One failure after each statement of the migration's script in turn (the indexes, the
    `layout` row, the fence), then one after the mark is set, before the commit."""
    populated(db_target, triage_agent, revision=1)
    execute(db_target, "DELETE FROM settings WHERE name = 'layout'", *DROP_QUEUE)
    execute(db_target, "INSERT INTO settings (name, value) VALUES ('layout', '0')")
    before = state(db_target)
    ran: list[list[str]] = []
    fails_at = [0]
    opened = db_module._open_schema

    def failing(
        db: Any, kind: str, baseline: Any, statements: Any, run_ddl: Any, *a: Any, **k: Any
    ) -> Any:
        def run(script: Sequence[str]) -> None:
            ran.append(list(script))
            n = sum(len(one) for one in ran[:-1])
            at = fails_at[0] - n
            if 0 <= at <= len(script):
                run_ddl([*script[:at], " SELECT n FROM no_such_table;", *script[at:]])
            run_ddl(script)

        return opened(db, kind, baseline, statements, run, *a, **k)

    marked = db_module._mark

    def marks(*a: Any) -> None:
        marked(*a)
        raise RuntimeError("no_such_table: the process ended before the commit")

    with released(next_release):
        monkeypatch.setattr(db_module, "_open_schema", failing)
        seen: list[str] = []
        for at in range(100):
            ran.clear()
            fails_at[0] = at
            # Past the script's last statement, the failure comes after the mark.
            if at and at > len(seen):
                monkeypatch.setattr(db_module, "_mark", marks)
            with pytest.raises(Exception, match="no_such_table"):
                AuditStore(db_target, migrate=True)
            assert state(db_target) == before, (at, ran)
            if at and at > len(seen):
                break
            seen = max(seen, [sql for script in ran for sql in script], key=len)
        script = " ".join(seen)
        for part in ("decisions_pending_org ", "decisions_pending_org_agent ", "'layout'", "fence"):
            assert part in script.replace("_writer", " fence"), part
        with AuditStore(db_target) as store:
            assert isinstance(store.writes_refused, NotMigrated) and store.verify()["ok"]
        monkeypatch.undo()
        with AuditStore(db_target, migrate=True) as store:
            assert store.migrated == (later("engine").version - 1, later("engine").version)
        assert layout_rows(db_target) == []


DROP_QUEUE = ("DROP INDEX decisions_pending_org", "DROP INDEX decisions_pending_org_agent")


def test_a_mark_that_does_not_hold_an_installed_addition_refuses_the_store(
    db_target: str, triage_agent: Any, empty: Empty
) -> None:
    """A later mark whose catalog lacks the queue indexes cannot take a store that holds them:
    migrated, it would match no catalog and no release could open it. Refused before any change."""
    without = describe({"engine": empty()}, queue=False)
    with AuditStore(db_target) as store:
        Decision(triage_agent, store=store)(message("refill please"))
    prepare(db_target)
    before = state(db_target)
    with released(without), pytest.raises(LayoutError, match="decisions_pending_org"):
        AuditStore(db_target, migrate=True)
    assert state(db_target) == before


@pytest.mark.parametrize("marked", ["this", "later"])
@pytest.mark.parametrize("revision", [0, 1])
def test_the_fast_queue_read_needs_both_indexes_in_the_verified_catalog(
    db_target: str,
    triage_agent: Any,
    next_release: Described,
    monkeypatch: pytest.MonkeyPatch,
    marked: str,
    revision: int,
) -> None:
    """Whatever the revision's number: the later mark's revision 0 holds both indexes, this mark's
    does not, and a store left at this mark is read by what it holds, not by what the release
    that opened it would install."""
    populated(db_target, triage_agent, revision=revision)
    statements: list[str] = []
    for session in (db_module.SqliteSession, db_module.PostgresSession):
        ran = session.all

        def all_rows(self: Any, sql: str, params: Sequence[Any] = (), ran: Any = ran) -> Any:
            statements.append(sql)
            return ran(self, sql, params)

        monkeypatch.setattr(session, "all", all_rows)
    with released(next_release):
        if marked == "later":
            AuditStore(db_target, migrate=True).close()
        with AuditStore(db_target) as store, tenancy.acting_for("default"):
            assert (store.writes_refused is None) == (marked == "later")
            statements.clear()
            pending = store.query(review_status="pending", agent_id="mendari-test/triage")
    assert pending
    fast = "left(agent_id, 256)" if postgres(db_target) else "INDEXED BY decisions_pending_org"
    assert any(fast in sql for sql in statements) == (marked == "later" or revision == 1)


# -- a server start --------------------------------------------------------------------------------


@pytest.mark.parametrize("revision", [0, 1])
def test_a_server_of_a_later_mark_told_to_migrate_migrates_nothing(
    db_target: str,
    triage_agent: Any,
    next_release: Described,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    revision: int,
) -> None:
    populated(db_target, triage_agent, revision=revision)
    before = state(db_target)
    monkeypatch.setenv("MENDARI_MIGRATE", "on")
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    with released(next_release):
        with caplog.at_level(logging.WARNING, logger="mendari.store"):
            app = create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])
        client = TestClient(app)
        ready = client.get("/api/health/ready")
        assert ready.status_code == 503
        assert ready.json()["checks"]["database"] == "not_migrated"
        refused = client.post(AGENT_ROUTE, json=message("refill please"))
        assert refused.status_code == 503 and refused.json()["error"] == "NotMigrated"
        assert "mendari migrate" in refused.json()["detail"]
        assert client.get("/api/review").status_code == 200
        assert state(db_target) == before
        app.state.registry_store.close()
        events = [line["event"] for line in security_lines(capsys.readouterr().out)]
        assert events.count("store.not_migrated") == 2 and "store.migrated" not in events
        said = [r.getMessage() for r in caplog.records if "MENDARI_MIGRATE" in r.getMessage()]
        assert len(said) == 1 and "no effect" in said[0] and "mendari migrate" in said[0]
        # The step, by name, then a start.
        assert main(["migrate", "--db", db_target]) == 0
        app = create_app(db_path=db_target, agents_paths=[TRIAGE_DIR])
        client = TestClient(app)
        assert client.get("/api/health/ready").json()["checks"]["database"] == "ok"
        assert client.post(AGENT_ROUTE, json=message("refill please")).status_code == 200
        app.state.registry_store.close()


# The hosted entry point as Vercel builds it, in an interpreter of its own, of the later release:
# what it says once it has started.
HOSTED = """
import json, sys
from pathlib import Path
from tests.support.later_mark import loaded, released

with released(loaded(Path(sys.argv[1]))):
    from mendari.server.vercel import app
    from fastapi.testclient import TestClient

    ready = TestClient(app).get("/api/health/ready")
    print("READY " + json.dumps([ready.status_code, ready.json()["checks"]]))
"""


@pytest.mark.parametrize("told", ["on", "off", None])
def test_the_hosted_start_of_a_later_mark_never_migrates_the_database_it_finds(
    db_target: str,
    triage_agent: Any,
    empty: Empty,
    next_release: Described,
    tmp_path: Path,
    told: str | None,
) -> None:
    """A merge to `main` deploys: with `MENDARI_MIGRATE=on` left set in Production, the hosted
    entry point of a release that raises the mark leaves the database it finds exactly as it
    was and says `not_migrated`. It still makes an empty one, at its own mark."""
    described = saved(next_release, tmp_path / "later.json")

    def start(target: str) -> tuple[int, dict[str, str], str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("VERCEL", "MENDARI_MIGRATE", "MENDARI_TEST_LAYOUT")
        }
        env |= {"DATABASE_URL": target, "MENDARI_PHI_MODE": "off", "MENDARI_REGISTRY": "on"}
        if postgres(target):
            env["DATABASE_URL_UNPOOLED"] = target
        if told is not None:
            env["MENDARI_MIGRATE"] = told
        ran = subprocess.run(
            [sys.executable, "-c", HOSTED, str(described)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        assert ran.returncode == 0, ran.stderr[-2000:]
        (line,) = [x for x in ran.stdout.splitlines() if x.startswith("READY ")]
        status, checks = json.loads(line.removeprefix("READY "))
        return status, checks, ran.stderr

    populated(db_target, triage_agent, revision=1)
    before = state(db_target)
    status, checks, errors = start(db_target)
    assert (status, checks["database"], checks["registry"]) == (503, "not_migrated", "not_migrated")
    assert state(db_target) == before
    for kind, baseline in BASELINES.items():
        assert mark_of(db_target, kind) == baseline.mark
    assert ("MENDARI_MIGRATE=on has no effect" in errors) == (told == "on")
    new = empty()
    status, checks, _ = start(new)
    assert (status, checks["database"]) == (200, "ok")
    for kind in BASELINES:
        assert mark_of(new, kind) == later(kind).mark
