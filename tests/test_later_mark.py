# SPDX-License-Identifier: Apache-2.0
"""The rules a raise of the mark must keep (ADR-0028, ADR-0040), proved with a release that does
not exist: one that writes the mark after each of this release's (`tests/support/later_mark.py`).

- **A server start migrates nothing.** An existing store of this release, met by a server of the
  later one, stays as it was to the byte, whatever `MENDARI_MIGRATE` says, through `create_app` and
  through the hosted entry point: the server reads it, says `not_migrated` and names the step. An
  empty database is still made. A deployment by hand of a release that raised the mark must not
  migrate the production database on its own: only the named step does, after a backup.
- **The named step takes this mark's store to one exact catalog:** what the later mark adds is
  made, what is there is kept, a `layout` row goes with the mark it described, and the store opens
  again. (`/6` has one layout, revision 0, which holds the queue's indexes. The real step from
  each `/5` layout to `/6` is `tests/test_engine_six.py`'s.)
- **It is whole or it is nothing:** a failure at each statement, or before the commit, leaves the
  older store as it was.
- **The fast queue read follows the verified catalog,** never a revision's number.

SQLite and Postgres."""

from __future__ import annotations

import base64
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
from mendari.core.db import SCHEMA_ROW
from mendari.core.layout import LayoutError, manifests
from mendari.core.log import REGISTRY, identity
from mendari.core.log.identity import IdentityError
from mendari.core.log.integrator import Integrator
from mendari.errors import NotMigrated
from mendari.hub.registry import RegistryStore
from mendari.server.app import create_app
from tests.conftest import ROOT, TRIAGE_DIR, message, postgres_target, security_lines
from tests.support.later_mark import LATER, Described, describe, later, released, saved
from tests.support.queue_layout import prepare
from tests.support.released import (
    BASELINES,
    catalog,
    contents,
    downgrade,
    execute,
    mark_of,
    postgres,
)

AGENT_ROUTE = "/api/agents/mendari-test/triage/decide"
Empty = Callable[[], str]
# The layouts this release's engine mark has: a later one may have revision 0 alone.
REVISIONS = sorted({r for _, mark, r in manifests() if mark == BASELINES["engine"].mark})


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


def populated(target: str, triage_agent: Any) -> None:
    """Both stores of this release, with events in each, at the engine's one layout."""
    with AuditStore(target) as store:
        for body in ("refill please", "chest pain since last night"):
            Decision(triage_agent, store=store)(message(body))
    with RegistryStore(target) as registry:
        registry.create_namespace("acme", "community", "Acme")


def state(target: str) -> tuple[Any, Any]:
    return catalog(target), contents(target)


def layout_rows(target: str) -> list[str]:
    return [row for row in contents(target)["settings"] if row.startswith("('layout'")]


# -- the named step --------------------------------------------------------------------------------


@pytest.mark.parametrize("marker", [None, "0"])
def test_both_layouts_of_this_mark_reach_one_catalog(
    db_target: str,
    triage_agent: Any,
    empty: Empty,
    next_release: Described,
    marker: str | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`/6` has one layout: with no `layout` row, and with one that names its revision 0."""
    assert REVISIONS == [0]
    populated(db_target, triage_agent)
    if marker == "0":
        execute(db_target, "INSERT INTO settings (name, value) VALUES ('layout', '0')")
    assert len(layout_rows(db_target)) == (marker is not None)
    before = contents(db_target)
    with released(next_release):
        assert main(["migrate", "--db", db_target]) == 0
        assert capsys.readouterr().out.splitlines() == [
            f"{b.name}: migrated from /{b.version} to /{b.version + 1}" for b in BASELINES.values()
        ]
        assert layout_rows(db_target) == []
        # Nothing else of what it held was touched: the marks and the layout's row alone.
        after = contents(db_target)
        for table, rows in before.items():
            own = ("('schema', ", "('layout', ")
            assert [r for r in after[table] if not r.startswith(own)] == [
                r for r in rows if not r.startswith(own)
            ], table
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


def test_a_failure_at_any_statement_leaves_the_older_store_whole(
    db_target: str,
    triage_agent: Any,
    next_release: Described,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One failure after each statement of the migration's script in turn (the index the later
    mark adds, the `layout` row, the fence), then one after the mark is set, before the commit."""
    populated(db_target, triage_agent)
    execute(db_target, "INSERT INTO settings (name, value) VALUES ('layout', '0')")
    before = state(db_target)
    ran: list[str] = []  # the statements this attempt reached, whole
    at = reached = 0
    opened, marked = db_module._open_schema, db_module._mark

    def failing(
        db: Any, kind: str, baseline: Any, statements: Any, run_ddl: Any, *a: Any, **k: Any
    ) -> Any:
        def run(script: Sequence[str]) -> None:
            place = at - len(ran)
            if 0 <= place <= len(script):
                run_ddl([*script[:place], " SELECT n FROM no_such_table;", *script[place:]])
            run_ddl(script)
            ran.extend(script)

        return opened(db, kind, baseline, statements, run, *a, **k)

    def ends_after(*a: Any) -> None:
        nonlocal reached
        marked(*a)
        reached += 1
        raise RuntimeError("no_such_table: the process ended before the commit")

    with released(next_release):
        monkeypatch.setattr(db_module, "_open_schema", failing)
        monkeypatch.setattr(db_module, "_mark", ends_after)
        while not reached:
            ran.clear()
            with pytest.raises(Exception, match="no_such_table"):
                AuditStore(db_target, migrate=True)
            assert state(db_target) == before, at
            at += 1
        assert at > len(ran) >= 4
        script = " ".join(ran)
        for part in (f"{LATER} ", "'layout'", "TRIGGER audit_events_writer"):
            assert part in script, part
        with AuditStore(db_target) as store:
            assert isinstance(store.writes_refused, NotMigrated) and store.verify()["ok"]
        monkeypatch.undo()
        with AuditStore(db_target, migrate=True) as store:
            assert store.migrated == (later("engine").version - 1, later("engine").version)
        assert layout_rows(db_target) == []



def test_a_mark_that_does_not_hold_an_installed_addition_refuses_the_store(
    db_target: str,
    triage_agent: Any,
    empty: Empty,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A later mark whose catalog lacks the queue indexes cannot take a store that holds them:
    migrated, it would match no catalog and no release could open it. Refused before any change,
    and said so already by `--check` and the preflight, which an operator runs first."""
    without = describe({"engine": empty()}, queue=False)
    with AuditStore(db_target) as store:  # `/6`: its revision 0 holds both
        Decision(triage_agent, store=store)(message("refill please"))
    before = state(db_target)
    capsys.readouterr()
    with released(without):
        for told in ([], ["--check"]):
            assert main(["migrate", "--db", db_target, *told]) == 1, told
            said = capsys.readouterr()
            assert "would be migrated" not in said.out, told
            assert "decisions_pending_org" in said.err and "Nothing was migrated" in said.err
        assert main(["migrate", "--db", db_target, "--check", "--json"]) == 1
        report = json.loads(capsys.readouterr().out)
        assert report["blockers"] == ["layout:mendari-engine"]
        with pytest.raises(LayoutError, match="decisions_pending_org"):
            AuditStore(db_target, migrate=True)
    assert state(db_target) == before


@pytest.mark.parametrize(
    ("found", "fast"),
    [("5 at revision 0", False), ("5 at revision 1", True), ("this", True), ("later", True)],
    ids=["five-0", "five-1", "this", "later"],
)
def test_the_fast_queue_read_needs_both_indexes_in_the_verified_catalog(
    db_target: str,
    triage_agent: Any,
    next_release: Described,
    monkeypatch: pytest.MonkeyPatch,
    found: str,
    fast: bool,
) -> None:
    """Whatever the revision's number: `/5` holds both indexes at its revision 1 and not at its
    revision 0, `/6` and the later mark at their revision 0. A store left at an older mark is read
    by what it holds, not by what the release that opened it would install."""
    populated(db_target, triage_agent)
    if found.startswith("5"):
        downgrade(db_target, "engine", to=5)
        if found.endswith("1"):
            prepare(db_target)
    statements: list[str] = []
    for session in (db_module.SqliteSession, db_module.PostgresSession):
        ran = session.all

        def all_rows(self: Any, sql: str, params: Sequence[Any] = (), ran: Any = ran) -> Any:
            statements.append(sql)
            return ran(self, sql, params)

        monkeypatch.setattr(session, "all", all_rows)
    with ExitStack() as later_release:
        if found == "later":
            later_release.enter_context(released(next_release))
            AuditStore(db_target, migrate=True).close()
        with AuditStore(db_target) as store, tenancy.acting_for("default"):
            assert (store.writes_refused is None) == (not found.startswith("5"))
            statements.clear()
            pending = store.query(review_status="pending", agent_id="mendari-test/triage")
    assert pending
    quick = "left(agent_id, 256)" if postgres(db_target) else "INDEXED BY decisions_pending_org"
    assert any(quick in sql for sql in statements) == fast


def test_the_two_stores_still_tell_their_logs_apart_beside_a_later_mark(
    db_target: str, next_release: Described, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registry opened beside an engine at a later mark reads that engine's signed log as it
    reads this one's: it refuses a key of it, and opens with its own. A mark this release does not
    know is still refused."""
    engine_seed, other, signing = (base64.b64encode(os.urandom(32)).decode() for _ in range(3))
    monkeypatch.setenv("MENDARI_REGISTRY_SIGNING_KEY", signing)
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "example.org/engine")
    monkeypatch.setenv("MENDARI_LOG_KEY", engine_seed)
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", "example.org/registry")
    with released(next_release):
        with AuditStore(db_target) as store:
            key = base64.b64decode(engine_seed)
            assert Integrator(store, key, origin="example.org/engine").turn().signed
        before = state(db_target)
        # The registry's own process, which is not told the engine's settings.
        monkeypatch.delenv("MENDARI_LOG_ORIGIN")
        monkeypatch.delenv("MENDARI_LOG_KEY")
        monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", engine_seed)
        with pytest.raises(IdentityError, match="different key"):
            RegistryStore(db_target)
        monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", other)
    with pytest.raises(LayoutError, match="unrecognized peer mark"):
        RegistryStore(db_target)
    assert state(db_target) == before
    with released(next_release), RegistryStore(db_target) as registry:
        assert registry.verify()["ok"]


@pytest.mark.parametrize("path", ["read", "initial"])
def test_a_peer_at_a_mark_this_release_does_not_know_is_refused_after_open(
    db_target: str, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A store already open signs its first head, or rotates, beside a peer that a newer release
    raised since: no layout check stands between them then (`Integrator._separate`, preflight),
    and the identity check alone refuses a peer mark this release has no catalog of. Both ways
    it reads the peer: in its own session, and from the opening's reads (`initial`, Postgres)."""
    engine_seed = os.urandom(32)
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "example.org/engine")
    monkeypatch.setenv("MENDARI_LOG_KEY", base64.b64encode(engine_seed).decode())
    own = (os.urandom(32),)

    def separate(store: AuditStore) -> None:
        with store._db.session(exclusive=False) as db:
            initial = None
            if path == "initial":
                meta = {
                    row["name"]: row["value"]
                    for row in db.all(
                        "SELECT name, value FROM settings WHERE name IN (?, ?, ?)",
                        (SCHEMA_ROW, "log.origin", "log.root"),
                    )
                }
                head = db.one("SELECT note FROM log_heads ORDER BY size DESC, time DESC LIMIT 1")
                leaves = db.all(
                    "SELECT leaf, introduction FROM log_leaves "
                    "WHERE seq IS NULL AND leaf > 0 ORDER BY leaf"
                )
                initial = (
                    "present",
                    json.dumps(meta),
                    None if head is None else head["note"],
                    json.dumps([dict(row) for row in leaves]),
                )
            identity.separate(db, REGISTRY, "example.org/registry", own, initial=initial)

    with AuditStore(db_target) as store:
        assert Integrator(store, engine_seed, origin="example.org/engine").turn().signed
        separate(store)  # this release's mark: read, and nothing in common
        unknown = f"mendari-engine/{BASELINES['engine'].version + 4}"
        assert not any(mark == unknown for _, mark, _ in manifests())
        execute(db_target, f"UPDATE settings SET value = '{unknown}' WHERE name = 'schema'")
        with pytest.raises(IdentityError, match="metadata is incomplete"):
            separate(store)


# -- a server start --------------------------------------------------------------------------------


@pytest.mark.parametrize("revision", REVISIONS)
def test_a_server_of_a_later_mark_told_to_migrate_migrates_nothing(
    db_target: str,
    triage_agent: Any,
    next_release: Described,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    revision: int,
) -> None:
    assert revision == 0  # `/6` has one layout
    populated(db_target, triage_agent)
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

    populated(db_target, triage_agent)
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
