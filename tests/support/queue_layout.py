# SPDX-License-Identifier: Apache-2.0
"""The candidate's two inert queue indexes. Construct them only in disposable fixtures."""

from __future__ import annotations

from tests.support.released import execute, postgres

PRIORITY = "CASE priority WHEN 'stat' THEN 0 WHEN 'asap' THEN 1 WHEN 'urgent' THEN 2 ELSE 3 END"
OWNER = "decisions_pending_org"
AGENT = "decisions_pending_org_agent"
INDEXES = (
    f"CREATE INDEX {OWNER} ON decisions (org, ({PRIORITY}), created_at, id) "
    "WHERE review_status = 'pending'",
    f"CREATE INDEX {AGENT} ON decisions (org, agent_id, ({PRIORITY}), created_at, id) "
    "WHERE review_status = 'pending'",
)
MARKER = "INSERT INTO settings (name, value) VALUES ('layout', '1')"


def indexes(target: str) -> tuple[str, str]:
    if postgres(target):
        # A full agent id fitting decisions_agent may not fit alongside org and id.
        return INDEXES[0], INDEXES[1].replace("org, agent_id,", "org, left(agent_id, 256),")
    return INDEXES


def prepare(target: str) -> None:
    """No writable open or ordinary migration may create these objects."""
    execute(target, "BEGIN", *indexes(target), MARKER, "COMMIT")


def settle(target: str) -> None:
    """Every table vacuumed and its statistics fresh, and what earlier work left written out: two
    stores timed against each other start alike, whatever autovacuum had reached. No parallel
    vacuum: its dead rows would go in shared memory, of which a container has 64 MiB. SQLite
    keeps no statistics of its own accord, and is given none."""
    if not postgres(target):
        execute(target, "PRAGMA wal_checkpoint(TRUNCATE)")
        return
    import psycopg

    with psycopg.connect(target, autocommit=True) as served:
        tables = served.execute(
            "SELECT format('%I.%I', schemaname, tablename) FROM pg_tables "
            "WHERE schemaname = current_schema() ORDER BY tablename"
        ).fetchall()
    execute(
        target,
        *(f"VACUUM (ANALYZE, PARALLEL 0) {table}" for (table,) in tables),
        "CHECKPOINT",
    )
