# SPDX-License-Identifier: Apache-2.0
"""The stores an earlier release made, and what a test compares of a database (ADR-0028).

`make_released` makes a store as 0.1.2 and 0.2.0 made it: the released `/1` schema
(`tests/fixtures/released/`, the DDL those releases ran, which was the same in both) and its
mark, and nothing this release adds. `downgrade` turns a store this release made, with what it
holds, into that shape, so that a test migrates a store with real events in it; a test holds
that the two shapes are one. `catalog` is a database's schema (every table's columns, every
index, constraint and trigger) and `contents` every row of every table: an open that changes
nothing leaves both as they were. SQLite and Postgres (the test's own schema)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.db import _statements
from mendari.core.idempotency import ENGINE_TABLES, REGISTRY_TABLES
from mendari.hub.registry import REGISTRY_SCHEMA

RELEASED = Path(__file__).resolve().parents[1] / "fixtures" / "released"
# The released schema of each store, by the kind the tests name it with, and its first mark.
RELEASED_SCHEMAS = {
    "engine": (RELEASED / "mendari-engine-1.sql", "settings", "name", "mendari-engine/1"),
    "registry": (RELEASED / "mendari-registry-1.sql", "hub_meta", "key", "mendari-registry/1"),
}
# What this release added to each store's `/1` schema, which `downgrade` takes away: the chain
# table's `writer` column and its rule, and the engine's day of monitoring.
CHAIN = {"engine": "audit_events", "registry": "hub_events"}
ADDED_TABLES = {"engine": ("monitor_days",), "registry": ()}
# ADR-0037's idempotency keys: the tables the engine's `/4` and the registry's `/3` added.
KEY_TABLES = {"engine": ENGINE_TABLES, "registry": REGISTRY_TABLES}
# ADR-0039's logs: engine /5 and registry /4, each with a distinct origin and bridge.
LOG_TABLES = {
    "engine": ("log_heads", "log_tiles", "log_leaves", "log_walked"),
    "registry": ("hub_log_heads", "hub_log_tiles", "hub_log_leaves", "hub_log_walked"),
}
BASELINES = {"engine": ENGINE_SCHEMA, "registry": REGISTRY_SCHEMA}
# The pending queue's two partial indexes, which `mendari-engine/6` makes (and `/5` only at its
# layout revision 1): a store taken back before `/6` has neither.
QUEUE_INDEXES = ("decisions_pending_org", "decisions_pending_org_agent")


def postgres(target: str) -> bool:
    return target.startswith(("postgres://", "postgresql://"))


def execute(target: str, *statements: str) -> None:
    """Statements run past the stores, each committed, as an earlier release or another program
    would run them."""
    if postgres(target):
        import psycopg

        with psycopg.connect(target, autocommit=True) as served:
            for statement in statements:
                served.execute(statement)
        return
    with closing(sqlite3.connect(target)) as local, local:
        for statement in statements:
            local.execute(statement)


def ddl(template: str, target: str) -> str:
    """A schema template (`{real}`, `{serial}`, `{blob}`, from /6 `{pending_agent}`) as the
    backend runs it."""
    if postgres(target):
        return template.format(
            real="DOUBLE PRECISION",
            serial="BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY",
            blob="BYTEA",
            pending_agent="left(agent_id, 256)",
        )
    return template.format(
        real="REAL",
        serial="INTEGER PRIMARY KEY AUTOINCREMENT",
        blob="BLOB",
        pending_agent="agent_id",
    )


def make_released(target: str, kind: str) -> None:
    """An empty `kind` store (`engine` or `registry`) as 0.1.2 and 0.2.0 made it, with its mark,
    in one transaction: their DDL, in their journal mode."""
    path, table, key, mark = RELEASED_SCHEMAS[kind]
    statements = [*_statements(ddl(path.read_text(encoding="utf-8"), target))]
    statements.append(f"INSERT INTO {table} ({key}, value) VALUES ('schema', '{mark}')")
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as connection, connection.transaction():
            for statement in statements:
                connection.execute(statement)
        return
    with closing(sqlite3.connect(target, isolation_level=None)) as local:
        local.execute("PRAGMA journal_mode=WAL")
        local.execute("BEGIN")
        for statement in statements:
            local.execute(statement)
        local.execute("COMMIT")


def downgrade(target: str, kind: str, to: int = 1) -> None:
    """A store this release made turned into the shape an earlier mark had, with what it holds:
    `to=1` is the released `/1` shape (0.1.2 and 0.2.0: the fence and `writer` gone, tables and
    columns added since dropped, mark `/1`); for the engine, `to=2` is the `/2` shape (0.2.1 and
    0.2.2: the workflow-run index and four columns dropped), `to=3` the `/3` shape (0.3.0 to
    0.3.3: the idempotency keys' tables dropped, ADR-0037) and `to=4` the `/4` shape (0.4.0 to
    0.4.2: the log dropped, ADR-0039) and `to=5` the `/5` shape (0.5.0 to 0.5.2: the pending queue's
    two indexes dropped, ADR-0040); for the registry, `to=2` is the `/2`
    shape (its idempotency tables dropped) and `to=3` drops just the log. A mark below this
    release's has `writer` set back to it, with its fence. Its chain verifies as it did
    (`writer` is no part of an event's hash)."""
    _, table, key, mark = RELEASED_SCHEMAS[kind]
    chain = CHAIN[kind]
    rule = f"{chain}_writer"
    current = BASELINES[kind].version
    # The logs (engine /5, registry /4), then ADR-0037's tables (engine /4, registry /3).
    drop_log = [f"DROP TABLE {added}" for added in LOG_TABLES[kind]]
    if kind == "engine":
        drop_log.append("DELETE FROM settings WHERE name LIKE 'log.%'")
    else:
        drop_log.extend(
            (
                "DELETE FROM hub_meta WHERE key LIKE 'log.%'",
                "DROP INDEX hub_events_event_seq",
                "DROP INDEX hub_events_subject",
                "DROP INDEX hub_events_statement",
            )
        )
    # The pending queue's two indexes (engine /6, ADR-0040): no mark before it makes them.
    drop_queue = [f"DROP INDEX {index}" for index in QUEUE_INDEXES] if kind == "engine" else []
    if kind == "engine" and to == 5:
        name = mark.rpartition("/")[0]
        execute(
            target,
            *drop_queue,
            f"UPDATE {chain} SET writer = 5 WHERE writer > 5 AND writer <= {current}",
            f"UPDATE {table} SET value = '{name}/5' WHERE {key} = 'schema'",
        )
        raise_rule(target, kind, 5)
        return
    keyed = to == (4 if kind == "engine" else 3)
    kept = () if keyed else reversed(KEY_TABLES[kind])
    drop_keys = [*drop_queue, *drop_log, *(f"DROP TABLE {added}" for added in kept)]
    drop_mark_3: list[str] = []
    if kind == "engine":
        if to not in (1, 2, 3, 4):
            raise ValueError(f"unsupported downgrade target {kind}/{to}")
        # Drop the partial index before the columns it indexes (SQLite refuses DROP COLUMN on an
        # indexed column).
        drop_mark_3 = [
            "DROP INDEX decisions_workflow_run",
            "ALTER TABLE decisions DROP COLUMN workflow_run_id",
            "ALTER TABLE decisions DROP COLUMN after_ids",
            "ALTER TABLE decisions DROP COLUMN agent_digest",
            "ALTER TABLE decisions DROP COLUMN held_from",
        ]
    elif to not in (1, 2, 3):
        raise ValueError(f"unsupported downgrade target {kind}/{to}")
    if to > 1:
        name = mark.rpartition("/")[0]
        execute(
            target,
            *drop_keys,
            *(drop_mark_3 if to == 2 else ()),
            f"UPDATE {chain} SET writer = {to} WHERE writer > {to} AND writer <= {current}",
            f"UPDATE {table} SET value = '{name}/{to}' WHERE {key} = 'schema'",
        )
        raise_rule(target, kind, to)
        return
    if postgres(target):
        first = [f"DROP TRIGGER {rule} ON {chain}", f"DROP FUNCTION {rule}()"]
    else:
        first = [f"DROP TRIGGER {rule}"]
    execute(
        target,
        *drop_keys,
        *drop_mark_3,
        *first,
        f"ALTER TABLE {chain} DROP COLUMN writer",
        *(f"DROP TABLE {added}" for added in ADDED_TABLES[kind]),
        f"DELETE FROM {table} WHERE {key} LIKE 'monitor_%'",
        f"UPDATE {table} SET value = '{mark}' WHERE {key} = 'schema'",
    )


def catalog(target: str) -> dict[str, Any]:
    """The database's schema, in a form two databases compare by: each table's columns in
    their order (name, type, whether NOT NULL, default, key), each index (its definition),
    each constraint (its definition and, on Postgres, whether it was validated) and each
    trigger (its definition). Not what a backend keeps of its own (SQLite's statistics)."""
    if postgres(target):
        return _postgres_catalog(target)
    with closing(sqlite3.connect(target)) as connection:
        tables = sorted(
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        )
        found: dict[str, Any] = {
            "columns": {
                table: [
                    (row[1], row[2], bool(row[3]), row[4], row[5])
                    for row in connection.execute(f'PRAGMA table_info("{table}")')
                ]
                for table in tables
            },
            "indexes": {},
            "triggers": {},
        }
        for table in tables:
            for row in connection.execute(f'PRAGMA index_list("{table}")'):
                name, unique, origin, partial = row[1], bool(row[2]), row[3], bool(row[4])
                columns = [col[2] for col in connection.execute(f'PRAGMA index_info("{name}")')]
                sql = connection.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)
                ).fetchone()
                shown = name if origin == "c" else f"{table}:{origin}:{','.join(columns)}"
                found["indexes"][shown] = (
                    table,
                    unique,
                    partial,
                    columns,
                    " ".join(str(sql[0]).split()) if sql and sql[0] else None,
                )
        for name, table, sql in connection.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'trigger'"
        ):
            found["triggers"][name] = (table, " ".join(str(sql).split()))
        return found


def _postgres_catalog(target: str) -> dict[str, Any]:
    import psycopg

    with psycopg.connect(target) as connection:
        schema = str(connection.execute("SELECT current_schema()").fetchone()[0])  # type: ignore[index]
        columns: dict[str, list[tuple[Any, ...]]] = {}
        for row in connection.execute(
            "SELECT table_name, column_name, data_type, is_nullable, column_default, "
            "is_identity FROM information_schema.columns WHERE table_schema = current_schema() "
            "ORDER BY table_name, ordinal_position"
        ):
            columns.setdefault(str(row[0]), []).append(
                (row[1], row[2], row[3] == "NO", row[4], row[5] == "YES")
            )
        indexes = {
            str(row[0]): (str(row[1]), str(row[2]).replace(f"{schema}.", ""))
            for row in connection.execute(
                "SELECT indexname, tablename, indexdef FROM pg_indexes "
                "WHERE schemaname = current_schema()"
            )
        }
        constraints = {
            f"{row[0]}.{row[1]}": (str(row[2]), str(row[3]), bool(row[4]))
            for row in connection.execute(
                "SELECT c.conrelid::regclass::text, c.conname, c.contype, "
                "pg_get_constraintdef(c.oid), c.convalidated FROM pg_constraint c "
                "WHERE c.connamespace = current_schema()::regnamespace"
            )
        }
        triggers = {
            str(row[0]): (str(row[1]), str(row[2]).replace(f"{schema}.", ""))
            for row in connection.execute(
                "SELECT t.tgname, c.relname, pg_get_triggerdef(t.oid) FROM pg_trigger t "
                "JOIN pg_class c ON c.oid = t.tgrelid "
                "WHERE c.relnamespace = current_schema()::regnamespace AND NOT t.tgisinternal"
            )
        }
        functions = {
            str(row[0]): str(row[1]).replace(f"{schema}.", "")
            for row in connection.execute(
                "SELECT p.proname, pg_get_functiondef(p.oid) FROM pg_proc p "
                "WHERE p.pronamespace = current_schema()::regnamespace"
            )
        }
    return {
        "columns": columns,
        "indexes": indexes,
        "constraints": constraints,
        "triggers": triggers,
        "functions": functions,
    }


def contents(target: str) -> dict[str, list[str]]:
    """Every row of every table (the test's schema, on Postgres), as text, in order: what an
    open that writes nothing leaves as it was."""
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as connection:
            names = [
                str(row[0])
                for row in connection.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()"
                )
            ]
            return {
                name: sorted(repr(row) for row in connection.execute(f'SELECT * FROM "{name}"'))
                for name in sorted(names)
            }
    with closing(sqlite3.connect(target)) as connection:
        names = [
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        ]
        return {
            name: sorted(repr(row) for row in connection.execute(f'SELECT * FROM "{name}"'))
            for name in sorted(names)
        }


def mark_of(target: str, kind: str) -> str | None:
    """The store's mark as the database holds it (None: no mark)."""
    _, table, key, _ = RELEASED_SCHEMAS[kind]
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as connection:
            row = connection.execute(f"SELECT value FROM {table} WHERE {key} = 'schema'").fetchone()
    else:
        with closing(sqlite3.connect(target)) as connection:
            row = connection.execute(f"SELECT value FROM {table} WHERE {key} = 'schema'").fetchone()
    return None if row is None else str(row[0])


def raise_rule(target: str, kind: str, number: int) -> None:
    """The chain table's rule replaced by hand with one that takes only writer `number`, as a
    newer release's migration replaces it (`core/db.py` `_fence`) under an engine that is
    running: the mark is left as it is."""
    from mendari.core.db import Baseline, PostgresSession, SqliteSession, _fence

    newer = Baseline(**{**BASELINES[kind].__dict__, "version": number})
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as served, served.transaction():
            _fence(PostgresSession(served), "postgres", newer)
        return
    with closing(sqlite3.connect(target, isolation_level=None)) as local:
        local.execute("BEGIN IMMEDIATE")
        _fence(SqliteSession(local), "sqlite", newer)
        local.execute("COMMIT")
