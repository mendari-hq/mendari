# SPDX-License-Identifier: Apache-2.0
"""ADR-0028, points 2 and 3, ADR-0030, ADR-0037 and ADR-0039: the marks are
`mendari-engine/5` and `mendari-registry/4`, and only a named step migrates.

The stores an earlier release made (0.1.2 and 0.2.0 wrote the same `/1` schema) are made here
in their released shape (`tests/support/released.py`): empty, from their DDL, or with events
in them, from a store this release made and then took back to that shape.

- **A plain open never migrates.** An engine that meets an older store and was not told to
  migrate runs no DDL at all (not even `CREATE TABLE IF NOT EXISTS`), reads what that schema
  lets it read, and refuses every write with the error that names `mendari migrate`
  (`NotMigrated`): its schema and every row stay as they were. A server in that state starts,
  says `not_migrated` on readiness and answers a write with a 503 that names the step.
- **The named steps migrate:** `mendari migrate --db` (every store the database holds: the
  engine's, and the registry's where its tables are; `--check` writes nothing) and `python -m
  mendari.install migrate` (the site's, on `DATABASE_URL`).
- **A server start never does,** the hosted entry point's included: `MENDARI_MIGRATE=on` is still
  taken and has no effect on an existing store.
- **What a migration makes is what a new store is:** the same schema, the rows as they were
  (an older event names no writer), the chain verifying, and the mark an older release refuses
  at open, its read-only commands included.
- **An empty database** is still made at the current mark by whoever opens it first.
SQLite and Postgres."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import Decision
from mendari.cli import main
from mendari.core import db as db_module
from mendari.core.audit import _CHAIN_LOCK, _TABLES, ENGINE_SCHEMA, AuditStore, _migrate
from mendari.core.db import Baseline
from mendari.core.idempotency import ENGINE_TABLES, REGISTRY_TABLES
from mendari.errors import MendariError, NotMigrated, StoreBusy
from mendari.hub.registry import REGISTRY_SCHEMA, RegistryStore, create_registry_app
from mendari.hub.registry import _migrate as _registry_migrate
from mendari.install import main as install_main
from mendari.mcp import McpServer
from mendari.server.app import create_app
from tests.conftest import ROOT, TRIAGE_DIR, message, security_lines
from tests.support.released import (
    CHAIN,
    LOG_TABLES,
    catalog,
    contents,
    downgrade,
    make_released,
    mark_of,
    postgres,
)
from tests.support.timing import time_bound
from tests.test_bounds import waits_asked

KINDS = ("engine", "registry")
AGENT_ROUTE = "/api/agents/mendari-test/triage/decide"


def populated(target: str, triage_agent: Any) -> None:
    """A database with both stores as 0.2.0 left them, and events in each: decisions, a review,
    a hold; a namespace and a key's worth of registry events."""
    with AuditStore(target) as store:
        for body in ("refill please", "chest pain since last night", "billing question"):
            Decision(triage_agent, store=store)(message(body))
        store.hold_automation(
            org="default", agent_id=None, agent_digest=None, reason="a hold", set_by="u:1"
        )
        store.record_run("checkpoint", "ok")
    with RegistryStore(target) as registry:
        registry.create_namespace("acme", "community", "Acme")
        registry.create_namespace("north", "verified", "North")
    downgrade(target, "engine")
    downgrade(target, "registry")


def refused_write(kind: str, store: Any, *, chained: bool) -> None:
    if kind == "engine":
        if chained:
            store.hold_automation(
                org="default", agent_id=None, agent_digest=None, reason="x", set_by="u:2"
            )
        else:
            store.record_run("monitor", "ok")
    elif chained:
        store.create_namespace("later", "community", "Later")
    else:
        store.rate_take("bucket", 1000, 1000, 1)


def without_writer(rows: dict[str, list[str]]) -> dict[str, list[str]]:
    """`contents` with the tables' rows as a `/1` release kept them: each migrated chain row's
    `writer` (NULL, last) left out, each migrated decision row's four workflow-run columns
    (NULL, last) left out, the tables added since `/1` left out, and the marks and the log's origin
    (which the migration writes: they are compared on their own)."""
    kept: dict[str, list[str]] = {}
    for table, listed in rows.items():
        if table == "monitor_days" or table in (
            *ENGINE_TABLES,
            *REGISTRY_TABLES,
            *LOG_TABLES["engine"],
            *LOG_TABLES["registry"],
        ):
            continue
        listed = [row for row in listed if not row.startswith(("('schema', ", "('log.origin', "))]
        if table in CHAIN.values():
            listed = sorted(
                row.removesuffix(", None)") + ")" if row.endswith(", None)") else row
                for row in listed
            )
        elif table == "decisions":
            suffix = ", None, None, None, None)"
            listed = sorted(
                row.removesuffix(suffix) + ")" if row.endswith(suffix) else row for row in listed
            )
        kept[table] = listed
    return kept


# -- the marks -----------------------------------------------------------------------------------


def test_the_marks_for_this_release() -> None:
    assert (ENGINE_SCHEMA.mark, REGISTRY_SCHEMA.mark) == ("mendari-engine/6", "mendari-registry/4")


def test_a_store_taken_back_to_mark_2_has_the_catalog_the_mark_2_pin_holds(
    tmp_path: Path,
) -> None:
    """`downgrade(..., to=2)` turns an engine store of this mark into the exact schema the
    released `mendari-engine/2` pin holds (`tests/pins/mendari-engine-2.json`)."""
    target = str(tmp_path / "mark2.db")
    AuditStore(target).close()
    downgrade(target, "engine", to=2)
    pin = json.loads((ROOT / "tests" / "pins" / "mendari-engine-2.json").read_text())
    assert json.loads(json.dumps(catalog(target))) == pin["schema"]
    assert mark_of(target, "engine") == "mendari-engine/2"


def test_a_store_at_mark_2_migrates_to_this_mark_and_matches_a_new_store(
    db_target: str,
    triage_agent: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A mark-2 engine store migrates to this mark, matching a fresh store's catalog; on Postgres,
    a reader holding `decisions` makes the migration give up naming `decisions`."""
    with AuditStore(db_target) as store:
        Decision(triage_agent, store=store)(message("refill please"))
    downgrade(db_target, "engine", to=2)
    assert mark_of(db_target, "engine") == "mendari-engine/2"
    if postgres(db_target):
        import psycopg

        schema, rows = catalog(db_target), contents(db_target)
        monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "1")
        with psycopg.connect(db_target) as reader:
            reader.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            reader.read_only = True
            with reader.transaction():
                reader.execute("SELECT count(*) FROM decisions").fetchone()
                with pytest.raises(MendariError) as waited:
                    AuditStore(db_target, migrate=True)
        said = str(waited.value)
        assert "another transaction holds decisions" in said
        assert "nothing of mendari-engine was changed" in said
        assert catalog(db_target) == schema and contents(db_target) == rows
    assert main(["migrate", "--db", db_target]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"mendari-engine: migrated from /2 to /{ENGINE_SCHEMA.version}",
        "mendari-registry: not in this database",
    ]
    assert mark_of(db_target, "engine") == ENGINE_SCHEMA.mark
    fresh = released_target(db_target, tmp_path)
    AuditStore(fresh).close()
    assert catalog(db_target) == catalog(fresh)
    with AuditStore(db_target) as migrated:
        assert migrated.verify()["ok"] is True


def test_migrate_check_says_2_would_be_migrated_to_this_mark(
    db_target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    AuditStore(db_target).close()
    downgrade(db_target, "engine", to=2)
    schema, rows = catalog(db_target), contents(db_target)
    assert main(["migrate", "--db", db_target, "--check"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"mendari-engine: /2, would be migrated to /{ENGINE_SCHEMA.version}",
        "mendari-registry: not in this database",
        "nothing was written: run it without --check to migrate",
    ]
    assert catalog(db_target) == schema and contents(db_target) == rows


@pytest.mark.parametrize(
    ("kind", "mark"),
    [("engine", 5), ("engine", 4), ("engine", 3), ("registry", 3), ("registry", 2)],
)
def test_a_store_taken_back_to_a_mark_before_has_the_catalog_its_pin_holds(
    kind: str, mark: int, tmp_path: Path
) -> None:
    """`downgrade(..., to=mark)` turns a store of this mark into the exact schema the released
    pin of a mark before holds (0.5.0 to 0.5.2: `mendari-engine/5`; 0.4.0 to 0.4.2:
    `mendari-engine/4`; 0.3.0 to 0.3.3:
    `mendari-engine/3`, `mendari-registry/2`)."""
    target = str(tmp_path / f"{kind}-{mark}.db")
    (AuditStore if kind == "engine" else RegistryStore)(target).close()
    downgrade(target, kind, to=mark)
    name = f"mendari-{kind}-{mark}.json"
    pin = json.loads((ROOT / "tests" / "pins" / name).read_text())
    assert json.loads(json.dumps(catalog(target))) == pin["schema"]
    assert mark_of(target, kind) == f"mendari-{kind}/{mark}"


@pytest.mark.parametrize("kind", KINDS)
def test_a_store_taken_back_to_its_released_shape_is_the_one_0_2_0_made(
    kind: str, db_target: str, tmp_path: Path
) -> None:
    """What the tests migrate is what 0.1.2 and 0.2.0 left: a store this release made, taken back
    (`downgrade`), has the released schema (`make_released`, their DDL)."""
    if kind == "engine":
        AuditStore(db_target).close()
    else:
        RegistryStore(db_target).close()
    downgrade(db_target, kind)
    other = released_target(db_target, tmp_path)
    make_released(other, kind)
    assert catalog(db_target) == catalog(other)
    assert mark_of(db_target, kind) == mark_of(other, kind)


def released_target(db_target: str, tmp_path: Path) -> str:
    """A second empty database beside `db_target`, on the same backend."""
    if not postgres(db_target):
        return str(tmp_path / "other.db")
    import uuid

    import psycopg

    schema = f"test_{uuid.uuid4().hex[:12]}"
    base = db_target.split("?")[0]
    with psycopg.connect(base, autocommit=True) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
    OTHER_SCHEMAS.append((base, schema))
    return f"{base}?options=-csearch_path%3D{schema}"


OTHER_SCHEMAS: list[tuple[str, str]] = []


@pytest.fixture(autouse=True)
def _drop_other_schemas() -> Any:
    yield
    import contextlib

    while OTHER_SCHEMAS:
        base, schema = OTHER_SCHEMAS.pop()
        import psycopg

        with contextlib.suppress(Exception), psycopg.connect(base, autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


# -- a plain open ----------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_a_plain_open_leaves_an_older_store_as_it_was_and_refuses_every_write(
    kind: str, db_target: str, triage_agent: Any
) -> None:
    populated(db_target, triage_agent)
    schema, rows = catalog(db_target), contents(db_target)
    opener = AuditStore if kind == "engine" else RegistryStore
    with opener(db_target) as store:
        assert store.verify()["ok"]  # it reads what the older schema holds
        assert isinstance(store.writes_refused, NotMigrated)
        for chained in (True, False):
            with pytest.raises(NotMigrated) as refused:
                refused_write(kind, store, chained=chained)
            said = str(refused.value)
            target_version = ENGINE_SCHEMA.version if kind == "engine" else REGISTRY_SCHEMA.version
            assert "mendari migrate" in said and "/1" in said and f"/{target_version}" in said
    assert catalog(db_target) == schema
    assert contents(db_target) == rows
    assert mark_of(db_target, kind) == f"mendari-{kind}/1"


def test_a_decision_on_an_older_store_is_refused_before_any_provider(
    db_target: str, triage_agent: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision that could not be recorded is refused before a provider (a model, paid for)
    sees the case."""
    populated(db_target, triage_agent)
    rows = contents(db_target)
    with AuditStore(db_target) as store:
        decision = Decision(triage_agent, store=store)
        asked: list[str] = []
        for provider in decision.providers.values():

            def answer(*args: Any, _real: Any = provider.answer, **kwargs: Any) -> Any:
                asked.append("x")
                return _real(*args, **kwargs)

            monkeypatch.setattr(provider, "answer", answer)
        with pytest.raises(NotMigrated, match="mendari migrate"):
            decision(message("refill please"))
    assert asked == [] and contents(db_target) == rows


def test_commands_read_an_older_store_and_refuse_to_write_to_it(
    db_target: str, triage_agent: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    populated(db_target, triage_agent)
    rows = contents(db_target)
    assert main(["audit", "verify", "--db", db_target]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    held = ["automation", "hold", "--all-orgs", "--reason", "x", "--db", db_target]
    assert main(held) == 1
    assert "mendari migrate" in capsys.readouterr().err
    decided = ["decide", str(TRIAGE_DIR), "--db", db_target, "--text", "refill please"]
    assert main(decided) == 1
    assert "mendari migrate" in capsys.readouterr().err
    evaluated = ["eval", str(TRIAGE_DIR), "--dataset", "test", "--db", db_target, "--limit", "2"]
    assert main(evaluated) == 1  # before the run: it could not keep its report
    assert "mendari migrate" in capsys.readouterr().err
    claim = ["registry", "claim", "--namespace", "acme-older", "--org", "default"]
    for writes in (
        ["audit", "checkpoint", "--db", db_target],
        ["phi", "purge", "--db", db_target],
        [*claim, "--reason", "a claim", "--db", db_target],
    ):
        assert main(writes) == 1, writes
        assert "mendari migrate" in capsys.readouterr().err, writes
    assert contents(db_target) == rows


def test_the_mcp_server_on_an_older_store_answers_a_decision_with_the_step(
    db_target: str, triage_agent: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    populated(db_target, triage_agent)
    rows = contents(db_target)
    monkeypatch.setenv("MENDARI_AGENTS_PATH", str(ROOT / "agents"))
    with AuditStore(db_target) as store:
        server = McpServer(store)
        params = {
            "name": "decide",
            "arguments": {
                "agent": "mendari/portal-message-agent",
                "input": {"message": {"body": "Can you send a refill of my metformin?"}},
            },
        }
        called = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        answer = server.handle(called)
        assert answer is not None and answer["result"]["isError"] is True
        assert "mendari migrate" in answer["result"]["content"][0]["text"]
        verified = server.handle(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "verify_audit", "arguments": {}}}
        )  # fmt: skip
        assert verified is not None and verified["result"]["isError"] is False
    assert contents(db_target) == rows


def test_the_registry_on_an_older_store_answers_a_write_with_503_and_reads(
    db_target: str, triage_agent: Any
) -> None:
    populated(db_target, triage_agent)
    rows = contents(db_target)
    with TestClient(create_registry_app(db_target)) as client:
        head = client.get("/v1/chain/head")
        assert head.status_code == 200 and head.json()["events"] == 2  # it reads
        refused = client.post("/v1/namespaces/acme/keys", json={})
        assert refused.status_code == 503, refused.text
        assert refused.json()["error"] == "NotMigrated"
        assert "mendari migrate" in refused.json()["detail"]
    assert contents(db_target) == rows


# -- the named step --------------------------------------------------------------------------------


def test_mendari_migrate_migrates_every_store_and_says_what_it_did(
    db_target: str, triage_agent: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    populated(db_target, triage_agent)
    before = without_writer(contents(db_target))
    assert main(["migrate", "--db", db_target]) == 0
    said = capsys.readouterr().out.splitlines()
    assert said == [
        f"mendari-engine: migrated from /1 to /{ENGINE_SCHEMA.version}",
        "mendari-registry: migrated from /1 to /4",
    ]
    assert mark_of(db_target, "engine") == ENGINE_SCHEMA.mark
    assert mark_of(db_target, "registry") == "mendari-registry/4"
    after = contents(db_target)
    assert without_writer(after) == before  # every row as it was
    assert all(row.endswith(", None)") for row in after["audit_events"])  # they name no writer
    with AuditStore(db_target) as store:
        assert store.writes_refused is None and store.verify()["ok"]
        Decision(triage_agent, store=store)(message("refill please"))  # writes again
        assert store.verify()["ok"]
    with RegistryStore(db_target) as registry:
        registry.create_namespace("later", "community", "Later")
        assert registry.verify()["ok"]
    assert main(["migrate", "--db", db_target]) == 0  # a second time: nothing to do
    assert capsys.readouterr().out.splitlines() == [
        f"mendari-engine: /{ENGINE_SCHEMA.version}, up to date",
        "mendari-registry: /4, up to date",
    ]


def test_mendari_migrate_check_says_what_it_would_do_and_writes_nothing(
    db_target: str, triage_agent: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    populated(db_target, triage_agent)
    schema, rows = catalog(db_target), contents(db_target)
    assert main(["migrate", "--db", db_target, "--check"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"mendari-engine: /1, would be migrated to /{ENGINE_SCHEMA.version}",
        "mendari-registry: /1, would be migrated to /4",
        "nothing was written: run it without --check to migrate",
    ]
    assert catalog(db_target) == schema and contents(db_target) == rows


@contextmanager
def reading_the_chain(target: str, kind: str) -> Iterator[None]:
    """A reader of the store's chain in one snapshot, as a verification or an export reads it,
    holding it until the block ends: on Postgres a REPEATABLE READ, READ ONLY transaction that
    has read the chain's table, and so holds it (its ACCESS SHARE lock) until it ends."""
    table = CHAIN[kind]
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as reader:
            reader.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            reader.read_only = True
            with reader.transaction():
                reader.execute(f"SELECT count(*) FROM {table}").fetchone()
                yield
        return
    with closing(sqlite3.connect(target, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute(f"SELECT count(*) FROM {table}").fetchone()
        yield
        reader.execute("ROLLBACK")


@pytest.mark.parametrize("kind", KINDS)
def test_a_migration_waits_a_bounded_time_for_a_reader_of_the_chain(
    kind: str,
    db_target: str,
    triage_agent: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """On Postgres, the migration's change of the chain's table waits for every transaction
    that holds it, as a verification or an export reading the chain does until it ends; and
    while the migration waits, every other reader of that table, readiness's read of the mark
    and every chained write of every engine (behind the schema's lock) wait behind it. So the
    migration waits for a table at most the lock's bound (`MENDARI_DB_LOCK_WAIT_S`, 5 s;
    ADR-0029), then gives up with the store as it was and says why, and the same step run again
    once the reader has ended migrates. On SQLite a reader never holds a writer back (WAL): the
    migration goes on.

    `mendari migrate` migrates the engine's store, then the registry's, each in a transaction of
    its own: when the registry's gives up, the engine's stays migrated, and its line is said
    before the error."""
    populated(db_target, triage_agent)
    schema, rows = catalog(db_target), contents(db_target)
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "1")  # the test's, not 5 s
    opener = AuditStore if kind == "engine" else RegistryStore
    target_version = ENGINE_SCHEMA.version if kind == "engine" else REGISTRY_SCHEMA.version
    if not postgres(db_target):
        with reading_the_chain(db_target, kind):
            store = opener(db_target, migrate=True)
            assert store.migrated == (1, target_version)
            store.close()
        return
    with reading_the_chain(db_target, kind):
        started = time.monotonic()
        with waits_asked() as asked, pytest.raises(MendariError) as waited:
            opener(db_target, migrate=True)
        took = time.monotonic() - started
        # The bound in force when its wait ran out is the one set, on the server: every bound
        # sent after the schema's lock's own minute (`SCHEMA_LOCK_WAIT_S`). What it took is then
        # that one wait and its own work, not that minute nor the reader's end.
        assert asked.locks[0] == 60_000 and set(asked.locks[1:]) == {1000}, asked.locks
        assert 1.0 <= took < time_bound(30.0), took
        said = str(waited.value)
        assert f"The migration of mendari-{kind} waited 1 s for a table" in said
        assert f"another transaction holds {CHAIN[kind]}" in said
        assert f"nothing of mendari-{kind} was changed" in said
        assert "run the migration again" in said
        assert catalog(db_target) == schema and contents(db_target) == rows  # as it was
        # The named step gives up the same way, and says what it did before.
        assert main(["migrate", "--db", db_target]) == 1
        out, err = capsys.readouterr()
        assert f"another transaction holds {CHAIN[kind]}" in err
        if kind == "engine":
            assert out == ""
            assert catalog(db_target) == schema and contents(db_target) == rows
        else:
            assert out.splitlines() == [
                f"mendari-engine: migrated from /1 to /{ENGINE_SCHEMA.version}"
            ]
            assert mark_of(db_target, "registry") == "mendari-registry/1"
    assert main(["migrate", "--db", db_target]) == 0  # the reader has ended
    assert capsys.readouterr().out.splitlines() == [
        f"mendari-engine: migrated from /1 to /{ENGINE_SCHEMA.version}"
        if kind == "engine"
        else f"mendari-engine: /{ENGINE_SCHEMA.version}, up to date",
        "mendari-registry: migrated from /1 to /4",
    ]
    assert mark_of(db_target, "engine") == ENGINE_SCHEMA.mark
    assert mark_of(db_target, "registry") == "mendari-registry/4"


def test_an_open_that_migrates_nothing_and_waits_too_long_is_not_said_to_be_the_migration(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open that migrates nothing and waits for a table past the lock's bound (here,
    reading the existing writer mark while another session holds its metadata table) says the
    database is busy (`StoreBusy`, ADR-0029): only a migration's wait says that the migration
    waited. A `lock_timeout` of the role's or the database's own is the one that holds where
    the bound is off, and it says the same."""
    if not postgres(db_target):
        pytest.skip("Postgres's lock_timeout")
    import psycopg

    AuditStore(db_target).close()  # a current store: its open migrates nothing
    impatient = db_target + "%20-clock_timeout%3D200"  # the session's default, 200 ms
    for bound in ("0.2", "0"):
        monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", bound)
        with psycopg.connect(db_target) as writer, writer.transaction():
            writer.execute("LOCK TABLE settings IN ACCESS EXCLUSIVE MODE")
            with pytest.raises(StoreBusy) as busy:
                AuditStore(impatient)
        assert busy.value.wait == "lock"
        assert "migration" not in str(busy.value)
    with AuditStore(db_target) as store:
        assert store.verify()["ok"]


def test_mendari_migrate_says_when_the_registry_is_not_there(
    db_target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    make_released(db_target, "engine")
    assert main(["migrate", "--db", db_target]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"mendari-engine: migrated from /1 to /{ENGINE_SCHEMA.version}",
        "mendari-registry: not in this database",
    ]


def test_mendari_migrate_refuses_a_database_that_holds_no_store(
    db_target: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = str(tmp_path / "nothing-here.db")
    assert main(["migrate", "--db", missing]) == 1
    assert not Path(missing).exists()  # no file made
    assert "no database at" in capsys.readouterr().err
    if postgres(db_target):
        assert main(["migrate", "--db", db_target]) == 1
        assert "no Mendari store" in capsys.readouterr().err
        assert contents(db_target) == {}


@pytest.mark.parametrize("kind", KINDS)
def test_a_migrated_store_has_the_schema_a_new_one_has(
    kind: str, db_target: str, tmp_path: Path
) -> None:
    make_released(db_target, kind)
    opener = AuditStore if kind == "engine" else RegistryStore
    opener(db_target, migrate=True).close()
    fresh = released_target(db_target, tmp_path)
    opener(fresh).close()
    assert catalog(db_target) == catalog(fresh)
    assert contents(db_target).keys() == contents(fresh).keys()


# A statement a migration may run: columns added to one table, or a read (the engine's `/4` to `/5`
# reads what the log could not hold, `_refuse_unleafable`), nothing else.
ADDS_COLUMNS = re.compile(r"ALTER TABLE \w+ ADD COLUMN [^;,]+(?:, ADD COLUMN [^;,]+)*")
READS = re.compile(r"SELECT [^;]+")


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_a_migration_only_adds_columns(backend: str) -> None:
    """A Postgres open reads the catalog once, in its opening, before any migration, and makes
    what the schema names and that read did not find (`_missing`, core/db.py): that read holds
    after the migration only because a migration drops, renames and makes no table or index.
    Each store's migration, from every older mark, runs only `ALTER TABLE ... ADD COLUMN`, and
    reads."""

    class Recorded:
        kind = backend

        def __init__(self) -> None:
            self.ran: list[str] = []

        def all(self, sql: str, params: Any = ()) -> list[Any]:
            self.ran.append(sql)
            return []

    migrations = {
        "engine": (_migrate, ENGINE_SCHEMA),
        "registry": (_registry_migrate, REGISTRY_SCHEMA),
    }
    for kind, (migration, baseline) in migrations.items():
        for found in range(1, baseline.version):
            recorded = Recorded()
            after = migration(recorded, found)  # type: ignore[arg-type]
            if after is not None:
                recorded.ran.extend(after.add_columns)
            assert recorded.ran or found > 1, (kind, found)
            for sql in recorded.ran:
                assert ADDS_COLUMNS.fullmatch(sql) or READS.fullmatch(sql), (kind, found, sql)


@pytest.mark.parametrize("kind", KINDS)
def test_an_older_release_refuses_a_migrated_store_at_open(kind: str, db_target: str) -> None:
    """0.1.2 and 0.2.0 read `/1` only: opened as they open it (their baseline, version 1), a
    migrated store is refused, read-only included, with the message they already have."""
    baseline = ENGINE_SCHEMA if kind == "engine" else REGISTRY_SCHEMA
    make_released(db_target, kind)
    (AuditStore if kind == "engine" else RegistryStore)(db_target, migrate=True).close()
    older = Baseline(**{**baseline.__dict__, "version": 1})
    for read_only in (True, False):
        with pytest.raises(MendariError, match="made by a newer Mendari"):
            db_module.connect(
                db_target,
                schema=_TABLES,
                migration=_migrate,
                lock_key=_CHAIN_LOCK,
                baseline=older,
                read_only=read_only,
            )


@pytest.mark.parametrize("kind", KINDS)
def test_an_empty_database_is_made_at_the_current_mark_by_whoever_opens_it(
    kind: str, db_target: str
) -> None:
    (AuditStore if kind == "engine" else RegistryStore)(db_target).close()
    expected = ENGINE_SCHEMA.mark if kind == "engine" else REGISTRY_SCHEMA.mark
    assert mark_of(db_target, kind) == expected


@pytest.mark.parametrize("kind", KINDS)
def test_four_named_steps_at_once_migrate_once(kind: str, db_target: str) -> None:
    """Four openings told to migrate, as the named step opens a store, at the same time."""
    make_released(db_target, kind)
    opener = AuditStore if kind == "engine" else RegistryStore
    baseline = ENGINE_SCHEMA if kind == "engine" else REGISTRY_SCHEMA
    migrated: list[Any] = []
    failed: list[BaseException] = []

    def step() -> None:
        try:
            store = opener(db_target, migrate=True)
            migrated.append(store.migrated)
            store.close()
        except BaseException as error:  # the test reports it
            failed.append(error)

    threads = [threading.Thread(target=step) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert failed == []
    assert migrated.count((1, baseline.version)) == 1 and migrated.count(None) == 3
    assert mark_of(db_target, kind) == baseline.mark


def test_the_site_s_migrate_migrates_database_url(
    db_target: str,
    triage_agent: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    populated(db_target, triage_agent)
    monkeypatch.setenv("DATABASE_URL", db_target)
    assert install_main(["migrate"]) == 0
    out = capsys.readouterr().out
    assert f"mendari-engine: migrated from /1 to /{ENGINE_SCHEMA.version}" in out
    assert "mendari-registry: migrated from /1 to /4" in out
    assert mark_of(db_target, "engine") == ENGINE_SCHEMA.mark
    monkeypatch.setenv("DATABASE_URL", db_target)
    assert install_main(["migrate", "--check"]) == 0
    assert f"mendari-engine: /{ENGINE_SCHEMA.version}, up to date" in capsys.readouterr().out


# -- the server ----------------------------------------------------------------------------------


def test_a_server_on_an_older_store_is_not_ready_and_answers_503_with_the_step(
    db_target: str,
    triage_agent: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    populated(db_target, triage_agent)
    schema, rows = catalog(db_target), contents(db_target)
    monkeypatch.delenv("MENDARI_MIGRATE", raising=False)
    client = TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR]))
    ready = client.get("/api/health/ready")
    assert ready.status_code == 503
    assert ready.json()["status"] == "unready"
    assert ready.json()["checks"]["database"] == "not_migrated"
    refused = client.post(AGENT_ROUTE, json=message("refill please"))
    assert refused.status_code == 503, refused.text
    body = refused.json()
    assert body["error"] == "NotMigrated" and "mendari migrate" in body["detail"]
    assert client.get("/api/review").status_code == 200  # it reads
    assert catalog(db_target) == schema and contents(db_target) == rows
    lines = security_lines(capsys.readouterr().out)
    assert any(line["event"] == "store.not_migrated" for line in lines)


def test_a_fhir_route_on_a_store_that_writes_nothing_says_no_store(
    db_target: str, triage_agent: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A FHIR route answers a store this instance may not write (an older schema not migrated,
    or a newer release's fence) with FHIR R4's code for a persistent store that is unavailable,
    `no-store`, where it said `not-supported` (the operation is not supported at all: re-check
    2's round, D), and no `Retry-After`: asked again soon, this instance changes nothing. A
    busy store's stays `transient` (`tests/test_store_busy.py`)."""
    from tests.test_decide_op import TRIAGE, load, parameters

    populated(db_target, triage_agent)
    monkeypatch.delenv("MENDARI_MIGRATE", raising=False)
    client = TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR]))
    refused = client.post("/fhir/$decide", json=parameters(TRIAGE, load("triage.json")))
    assert refused.status_code == 503, refused.text
    assert refused.headers["content-type"].startswith("application/fhir+json")
    (issue,) = refused.json()["issue"]
    assert issue["code"] == "no-store" and "mendari migrate" in issue["diagnostics"], issue
    assert "retry-after" not in refused.headers


def test_a_server_told_to_migrate_at_its_start_migrates_nothing(
    db_target: str,
    triage_agent: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`MENDARI_MIGRATE=on` is still taken, and has no effect on an existing store: the server
    says so once, opens both stores to read only and leaves them as they were."""
    populated(db_target, triage_agent)
    before = catalog(db_target), contents(db_target)
    monkeypatch.setenv("MENDARI_MIGRATE", "on")
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    client = TestClient(create_app(db_path=db_target, agents_paths=[TRIAGE_DIR]))
    checks = client.get("/api/health/ready").json()["checks"]
    assert (checks["database"], checks["registry"]) == ("not_migrated", "not_migrated")
    assert client.post(AGENT_ROUTE, json=message("refill please")).status_code == 503
    assert (catalog(db_target), contents(db_target)) == before
    events = [line["event"] for line in security_lines(capsys.readouterr().out)]
    assert events.count("store.not_migrated") == 2 and "store.migrated" not in events
    said = [r.getMessage() for r in caplog.records if "MENDARI_MIGRATE" in r.getMessage()]
    assert len(said) == 1 and "no effect on an existing store" in said[0]
    client.app.state.registry_store.close()  # type: ignore[attr-defined]


@pytest.mark.parametrize("value", ["yes", "true", "1", "auto"])
def test_a_migrate_setting_the_server_does_not_take_stops_it(
    value: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_MIGRATE", value)
    with pytest.raises(MendariError, match="MENDARI_MIGRATE"):
        create_app(db_path=tmp_path / "a.db")


def test_the_hosted_entry_point_never_migrates_the_database_it_finds(
    db_target: str, triage_agent: Any
) -> None:
    """The hosted entry point opens an older database to read only and changes nothing, whatever
    `MENDARI_MIGRATE` says: a merge deploys, and a deployment is no named step. Built in a process
    of its own, as Vercel builds it. A later mark than this release's:
    `tests/test_later_mark.py`."""
    populated(db_target, triage_agent)
    schema, rows = catalog(db_target), contents(db_target)
    env = {
        **{k: v for k, v in os.environ.items() if k not in ("VERCEL", "MENDARI_MIGRATE")},
        "DATABASE_URL": db_target,
        "MENDARI_PHI_MODE": "off",
    }
    for told in (None, "off", "on"):
        ran = subprocess.run(
            [sys.executable, "-c", "import mendari.server.vercel"],
            cwd=ROOT,
            env=env if told is None else {**env, "MENDARI_MIGRATE": told},
            capture_output=True,
            text=True,
        )
        assert ran.returncode == 0, ran.stderr[-2000:]
        assert mark_of(db_target, "engine") == "mendari-engine/1", told
        assert catalog(db_target) == schema and contents(db_target) == rows
        assert ("MENDARI_MIGRATE=on has no effect" in ran.stderr) == (told == "on")
