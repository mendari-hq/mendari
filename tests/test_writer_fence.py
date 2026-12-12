# SPDX-License-Identifier: Apache-2.0
"""ADR-0028, point 1: the chain's table refuses a writer that does not name the store's mark.

Each chain's table (`audit_events`, `hub_events`) has a column, `writer`, that every chained
insert fills with the number of the mark its engine writes, and a rule the database holds: a
trigger before insert on both databases, which refuses a row that names another writer or none
(NULL) with a message of its own (on SQLite, `WHEN NEW.writer IS NOT 2`, rolling the
transaction back; on Postgres, `IS DISTINCT FROM 2`, raising `check_violation`). Not a check
constraint: its refusal carries the whole row, payload included, into the refused engine's
error and the server's log. An insert that names no writer, or another number, is refused, and
nothing of its transaction is kept: an older release (0.1.2, 0.2.0) writes nothing to a store
this release made or migrated, whether it started after the migration or was running through
it.

`writer` is no part of an event's hash: the chain's format, its verification and every
checkpoint signed are as they were. When this engine's own insert is refused (a newer release
migrated under it: here, the rule raised by hand), the store is fenced (`WriterFenced`): it
writes nothing more, reads what it can, and the server answers every write with a 503 and
readiness with `fenced`, and keeps running. SQLite and Postgres, both stores."""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari.core.audit import ENGINE_SCHEMA, GENESIS, AuditStore, _chain_hash
from mendari.errors import WriterFenced
from mendari.hub.registry import REGISTRY_SCHEMA, RegistryStore
from mendari.server.app import create_app
from tests.conftest import TRIAGE_DIR, message, security_lines
from tests.support.released import (
    CHAIN,
    catalog,
    contents,
    execute,
    mark_of,
    postgres,
    raise_rule,
)

KINDS = ("engine", "registry")
# The engine mark a newer release would write: one above this release's.
NEWER = f"{ENGINE_SCHEMA.name}/{ENGINE_SCHEMA.version + 1}"
# Each store's chained insert as an older release made it: the columns it names (no `writer`).
OLDER_INSERT = {
    "engine": "INSERT INTO audit_events (decision_id, event, payload, created_at, prev_hash, "
    "hash{writer}) VALUES ('d-older', 'review.resolved', '{{}}', '2026-11-28T09:00:00.000+00:00', "
    "'{prev}', '{hash}'{value})",
    "registry": "INSERT INTO hub_events (subject, event, payload, created_at, prev_hash, "
    "hash{writer}) VALUES ('namespace:older', 'namespace.created', '{{}}', "
    "'2026-11-28T09:00:00+00:00', '{prev}', '{hash}'{value})",
}
# A row an older release writes in the same transaction before its chained insert.
BESIDE = {
    "engine": "INSERT INTO settings (name, value) VALUES ('older-writer', 'x')",
    "registry": "INSERT INTO hub_meta (key, value) VALUES ('older-writer', 'x')",
}
OMITTED = object()  # an insert that names no writer at all


def opened(kind: str, target: str) -> AuditStore | RegistryStore:
    return AuditStore(target) if kind == "engine" else RegistryStore(target)


def chain_something(kind: str, store: Any, n: int = 1) -> None:
    """`n` events chained by the store itself."""
    for _ in range(n):
        if kind == "engine":
            store.hold_automation(
                org="default", agent_id=None, agent_digest=None, reason="a hold", set_by="u:1"
            )
        else:
            store.create_namespace(f"acme-{uuid.uuid4().hex[:8]}", "community", "Acme")


def head(kind: str, target: str) -> str:
    table = CHAIN[kind]
    rows = _query(target, f"SELECT hash FROM {table} ORDER BY seq DESC LIMIT 1")
    return str(rows[0][0]) if rows else GENESIS


def _query(target: str, sql: str) -> list[tuple[Any, ...]]:
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as connection:
            return list(connection.execute(sql).fetchall())
    with closing(sqlite3.connect(target)) as connection:
        return list(connection.execute(sql).fetchall())


def older_insert(kind: str, target: str, writer: object, *, beside: bool = True) -> None:
    """One chained insert as an older release makes it, in its own transaction after a row of
    its own (`beside`): naming no writer (`OMITTED`), NULL, or another number. Raises what the
    database raised; the transaction is rolled back, as the release's session does on error."""
    prev = head(kind, target)
    named = "" if writer is OMITTED else ", writer"
    value = "" if writer is OMITTED else (", NULL" if writer is None else f", {writer}")
    sql = OLDER_INSERT[kind].format(writer=named, value=value, prev=prev, hash="f" * 64)
    statements = [BESIDE[kind]] if beside else []
    statements.append(sql)
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as served, served.transaction():
            for statement in statements:
                served.execute(statement)
        return
    with closing(sqlite3.connect(target, isolation_level=None)) as local:
        local.execute("BEGIN IMMEDIATE")
        try:
            for statement in statements:
                local.execute(statement)
            local.execute("COMMIT")
        except BaseException:
            if local.in_transaction:
                local.execute("ROLLBACK")
            raise


def refusal_types(target: str) -> tuple[type[BaseException], ...]:
    if postgres(target):
        import psycopg

        return (psycopg.errors.CheckViolation,)
    return (sqlite3.IntegrityError,)


# -- the column and the rule ---------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_a_new_store_is_made_at_its_mark_with_the_column_and_the_rule(
    kind: str, db_target: str
) -> None:
    baseline = ENGINE_SCHEMA if kind == "engine" else REGISTRY_SCHEMA
    with opened(kind, db_target):
        pass
    assert mark_of(db_target, kind) == f"{baseline.name}/{baseline.version}" == baseline.mark
    found = catalog(db_target)
    table = CHAIN[kind]
    (writer,) = [column for column in found["columns"][table] if column[0] == "writer"]
    assert found["columns"][table][-1] == writer  # last, as a migration adds it
    assert not writer[2]  # nullable: the rows an older release chained have none
    trigger_table, sql = found["triggers"][f"{table}_writer"]
    assert trigger_table == table
    said = f"this database was migrated to {baseline.mark}: stop this engine and run the release"
    if postgres(db_target):
        assert f"BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {table}_writer()" in sql
        function = found["functions"][f"{table}_writer"]
        assert f"IF NEW.writer IS DISTINCT FROM {baseline.version} THEN RAISE EXCEPTION" in function
        assert "ERRCODE = 'check_violation'" in function and said in function
        assert not [name for name in found["constraints"] if "writer" in name]
    else:
        assert f"BEFORE INSERT ON {table}" in sql
        assert f"WHEN NEW.writer IS NOT {baseline.version}" in sql
        assert "RAISE(ROLLBACK" in sql and said in sql


@pytest.mark.parametrize("which", ["none", "null", "older", "newer"])
@pytest.mark.parametrize("kind", KINDS)
def test_an_insert_that_does_not_name_the_mark_is_refused_and_leaves_nothing(
    kind: str, which: str, db_target: str
) -> None:
    """An older release's chained insert (no writer), a NULL, an older or a newer number: the
    database refuses it, and the row its transaction wrote first is not kept either."""
    baseline = ENGINE_SCHEMA if kind == "engine" else REGISTRY_SCHEMA
    writer = {
        "none": OMITTED,
        "null": None,
        "older": baseline.version - 1,
        "newer": baseline.version + 1,
    }[which]
    with opened(kind, db_target) as store:
        chain_something(kind, store, 2)
    before = contents(db_target)
    with pytest.raises(refusal_types(db_target)):
        older_insert(kind, db_target, writer)
    assert contents(db_target) == before
    with opened(kind, db_target) as store:
        assert store.verify()["ok"]


@pytest.mark.parametrize("kind", KINDS)
def test_an_insert_that_names_the_mark_is_taken(kind: str, db_target: str) -> None:
    """The rule refuses by the number alone: the same insert naming the mark is written (it does
    not hash, so the chain no longer verifies, which is not the rule's to say)."""
    baseline = ENGINE_SCHEMA if kind == "engine" else REGISTRY_SCHEMA
    with opened(kind, db_target) as store:
        chain_something(kind, store)
    chained = len(_query(db_target, f"SELECT seq FROM {CHAIN[kind]}"))
    older_insert(kind, db_target, baseline.version, beside=False)
    assert len(_query(db_target, f"SELECT seq FROM {CHAIN[kind]}")) == chained + 1


@pytest.mark.parametrize("kind", KINDS)
def test_the_refusal_says_what_to_do_and_holds_nothing_of_the_row(
    kind: str, db_target: str
) -> None:
    """What the refused engine reads, and the database's own log keeps: the rule's words, and
    nothing of the event it refused. (A check constraint's refusal would carry the row, its
    payload included, in `Failing row contains (...)`.)"""
    with opened(kind, db_target) as store:
        chain_something(kind, store)
    canary = "zq-canary-payload-text"
    prev = head(kind, db_target)
    sql = OLDER_INSERT[kind].format(writer="", value="", prev=prev, hash="f" * 64)
    sql = sql.replace("'{}'", f'\'{{"note":"{canary}"}}\'')
    assert canary in sql
    with pytest.raises(refusal_types(db_target)) as refused:
        execute(db_target, sql)
    error = refused.value
    shown = " ".join(
        str(part)
        for part in (
            error,
            getattr(getattr(error, "diag", None), "message_detail", None),
            getattr(getattr(error, "diag", None), "context", None),
        )
    )
    mark = ENGINE_SCHEMA.mark if kind == "engine" else REGISTRY_SCHEMA.mark
    assert f"this database was migrated to {mark}: stop this engine" in str(error)
    assert canary not in shown and "Failing row" not in shown
    if postgres(db_target):
        diag = error.diag  # type: ignore[attr-defined]
        assert (diag.sqlstate, diag.table_name) == ("23514", CHAIN[kind])
        assert diag.message_detail is None


# -- what the engine writes ----------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_every_chained_event_names_its_writer_and_its_hash_does_not(
    kind: str, db_target: str
) -> None:
    baseline = ENGINE_SCHEMA if kind == "engine" else REGISTRY_SCHEMA
    with opened(kind, db_target) as store:
        chain_something(kind, store, 3)
        assert store.verify()["ok"]
    table = CHAIN[kind]
    subject = "decision_id" if kind == "engine" else "subject"
    rows = _query(
        db_target,
        f"SELECT {subject}, event, payload, created_at, prev_hash, hash, writer FROM {table} "
        "ORDER BY seq",
    )
    assert rows and {row[-1] for row in rows} == {baseline.version}
    for subject_, event, payload, created_at, prev, digest, _ in rows:
        assert _chain_hash(prev, subject_, event, payload, created_at) == digest


# -- an engine fenced while it runs --------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_a_store_fenced_under_it_writes_nothing_more_and_still_reads(
    kind: str, db_target: str
) -> None:
    """The rule raised to the next number by hand, as a newer release's migration would: the
    store's next chained write is `WriterFenced` and leaves nothing; from then on every write
    is refused at once, chained or not, and reads still answer. The process goes on."""
    baseline = ENGINE_SCHEMA if kind == "engine" else REGISTRY_SCHEMA
    store = opened(kind, db_target)
    try:
        chain_something(kind, store)
        raise_rule(db_target, kind, baseline.version + 1)
        before = contents(db_target)
        with pytest.raises(WriterFenced, match="newer Mendari"):
            chain_something(kind, store)
        assert contents(db_target) == before
        assert isinstance(store.writes_refused, WriterFenced)
        with pytest.raises(WriterFenced):  # outside the chain too: it writes nothing more
            if kind == "engine":
                assert isinstance(store, AuditStore)
                store.record_run("checkpoint", "ok")
            else:
                assert isinstance(store, RegistryStore)
                store.rate_take("bucket", 1000, 1000, 1)
        assert contents(db_target) == before
        assert store.verify()["ok"]  # it reads
    finally:
        store.close()


def server(target: str | Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("CRON_SECRET", "a-cron-secret-of-some-length-0123456789")
    return TestClient(create_app(db_path=target, agents_paths=[TRIAGE_DIR]))


AGENT_ROUTE = "/api/agents/mendari-test/triage/decide"


def test_a_server_fenced_under_it_answers_503_to_a_write_and_is_not_ready(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = server(db_target, monkeypatch)
    assert client.get("/api/health/ready").json()["checks"]["database"] == "ok"
    assert client.post(AGENT_ROUTE, json=message("refill please")).status_code == 200
    raise_rule(db_target, "engine", ENGINE_SCHEMA.version + 1)
    before = contents(db_target)
    refused = client.post(AGENT_ROUTE, json=message("refill please"))
    assert refused.status_code == 503, refused.text
    body = refused.json()
    assert body["error"] == "WriterFenced" and "newer Mendari" in body["detail"]
    assert contents(db_target) == before
    # Every write from then on, before its route runs; a read still answers.
    again = client.post(AGENT_ROUTE, json=message("another"))
    assert again.status_code == 503 and again.json()["error"] == "WriterFenced"
    assert client.get("/api/review").status_code == 200
    ready = client.get("/api/health/ready")  # at once: the last answer was `ok`, 0 s ago
    assert ready.status_code == 503
    assert ready.json()["status"] == "unready" and ready.json()["checks"]["database"] == "fenced"
    assert contents(db_target) == before
    lines = security_lines(capsys.readouterr().out)
    assert [line for line in lines if line["event"] == "writer.fenced"]


def test_readiness_finds_a_newer_mark_before_any_write(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A newer release's migration raises the mark with the rule: readiness reads the mark, so an
    instance says `fenced` before it meets the rule on a write."""
    client = server(db_target, monkeypatch)
    raise_rule(db_target, "engine", ENGINE_SCHEMA.version + 1)
    execute(db_target, f"UPDATE settings SET value = '{NEWER}' WHERE name = 'schema'")
    ready = client.get("/api/health/ready")
    assert ready.status_code == 503
    assert ready.json()["checks"]["database"] == "fenced"
    refused = client.post(AGENT_ROUTE, json=message("refill please"))
    assert refused.status_code == 503 and refused.json()["error"] == "WriterFenced"


# -- the scheduled jobs of a server that may not write ---------------------------------------------

CRON = "a-cron-secret-of-some-length-0123456789"  # `server`'s
HOOK = "https://hooks.example.org/services/T000/B000/WebhookSecretToken"


def scheduled(client: TestClient, job: str) -> Any:
    """One run of a scheduled job, as the schedule calls it."""
    asked = {"authorization": f"Bearer {CRON}"}
    if job == "backup":
        return client.post("/api/internal/backup?outcome=ok", headers=asked)
    return client.get(f"/api/internal/{job}", headers=asked)


def moved_under_it(target: str, how: str) -> str:
    """The database moved under a running server, as `how` says, and the refusal it means:
    a newer release migrated it (the rule and the mark raised), or a backup of an older release
    was put back under it (the mark older than this release's)."""
    if how == "newer":
        raise_rule(target, "engine", ENGINE_SCHEMA.version + 1)
        execute(target, f"UPDATE settings SET value = '{NEWER}' WHERE name = 'schema'")
        return "WriterFenced"
    execute(target, "UPDATE settings SET value = 'mendari-engine/2' WHERE name = 'schema'")
    return "NotMigrated"


@pytest.mark.parametrize("noticed", [True, False], ids=["noticed", "not-noticed"])
def test_a_refused_server_s_monitor_posts_no_pending_alert_and_writes_nothing(
    noticed: bool, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pending alert is sent again by the monitor before anything else (`retry_due`), then
    recorded. A server a newer release migrated under posted it on every run and could record
    none, once it knew (a write refused, or readiness asked); and before it knew, it posted it,
    recorded it and recorded its run, writes the fence does not stop. Now each run reads the
    mark first: refused, it answers 503 before any work, every time."""
    from mendari import alerts as alerts_module
    from tests.test_monitor_cron import Webhook, pending

    monkeypatch.setenv("MENDARI_ALERT_WEBHOOK", HOOK)
    monkeypatch.setattr(alerts_module, "_sleep", lambda seconds: None)
    client = server(db_target, monkeypatch)
    with AuditStore(db_target) as store:
        pending(store, 1, monkeypatch)
    moved_under_it(db_target, "newer")
    if noticed:
        assert client.get("/api/health/ready").json()["checks"]["database"] == "fenced"
    hook = Webhook()
    monkeypatch.setattr(alerts_module, "post_within", hook)
    before = contents(db_target)
    for _ in range(2):
        answered = scheduled(client, "monitor")
        assert answered.status_code == 503, answered.text
        assert answered.json()["error"] == "WriterFenced"
    assert hook.sent == []  # nothing posted
    assert contents(db_target) == before  # nothing recorded: no delivery, no run, no day


@pytest.mark.parametrize("how", ["newer", "older"])
@pytest.mark.parametrize("job", ["checkpoint", "retention", "monitor", "backup"])
def test_every_scheduled_run_reads_the_mark_before_any_work(
    job: str, how: str, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the server has met the refusal anywhere else, a scheduled run's first read is the
    store's mark: a newer release's migration (fenced) or an older store put back under it (not
    migrated) is answered 503, and nothing of the run is done or recorded (a checkpoint's row,
    a run's, the backup's report: writes the chain's fence does not stop)."""
    client = server(db_target, monkeypatch)
    refusal = moved_under_it(db_target, how)
    before = contents(db_target)
    answered = scheduled(client, job)
    assert answered.status_code == 503, answered.text
    assert answered.json()["error"] == refusal
    assert contents(db_target) == before
    assert scheduled(client, job).status_code == 503  # and again, from what it knows
    assert contents(db_target) == before
