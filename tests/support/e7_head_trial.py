# SPDX-License-Identifier: Apache-2.0
"""Trial B, head maintenance only. Use on an empty database of the test's own (a SQLite file,
a Postgres schema, or a Postgres database served through a transaction-mode pooler)."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from contextlib import AbstractContextManager, closing, nullcontext
from typing import Any, NamedTuple

import psycopg

from mendari.core import clock
from mendari.core.audit import GENESIS, _chain_hash
from mendari.core.canonical import canonical
from mendari.core.db import db_now
from tests.support.released import BASELINES, ddl, postgres

Event = tuple[str, str, dict[str, str | None]]
TABLES = {"engine": "e7_engine", "registry": "e7_registry"}


class MissingHead(Exception):
    """Only a stored genesis denotes the empty prefix."""


class LostAck(Exception):
    """The client never received the answer to a successful commit."""


class Row(NamedTuple):
    subject: str
    kind: str
    body: str
    stamp: str
    prev_hash: str
    digest: str
    writer: int


def linked(store: str, batch: list[Event], prev: str, stamp: str) -> list[Row]:
    """Both current writers use these same bytes. Neither seq nor writer is hashed."""
    rows = []
    for subject, kind, payload in batch:
        body = canonical(payload)
        digest = _chain_hash(prev, subject, kind, body, stamp)
        rows.append(Row(subject, kind, body, stamp, prev, digest, BASELINES[store].version))
        prev = digest
    return rows


# Use only the fixed UTC millisecond format db_now emits, so ordering by text is exact.
_SQLITE_TIME = "stamp IS strftime('%Y-%m-%dT%H:%M:%f+00:00', stamp, '+0 seconds')"
_PG_TIME = """
    CASE WHEN pg_input_is_valid(stamp, 'timestamptz') THEN
        stamp IS NOT DISTINCT FROM to_char(stamp::timestamptz AT TIME ZONE 'UTC',
                                            'YYYY-MM-DD"T"HH24:MI:SS.MS"+00:00"')
    ELSE FALSE END"""

_SQLITE_TRIGGER = """
CREATE TRIGGER advance_{table} AFTER INSERT ON {table} FOR EACH ROW BEGIN
    UPDATE e7_heads SET seq = NEW.seq, digest = NEW.digest, stamp = NEW.stamp, n = n + 1
      WHERE store = '{store}' AND digest = NEW.prev_hash AND seq < NEW.seq
        AND (stamp IS NULL OR stamp <= NEW.stamp);
    SELECT RAISE(ABORT, 'trial link') WHERE changes() <> 1;
END"""

# Fold the transition table in identity order, then change the head exactly once.
_PG_FUNCTION = """
CREATE FUNCTION e7_advance() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    prior e7_heads%ROWTYPE;
    tip e7_heads%ROWTYPE;
    item record;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM added) THEN RETURN NULL; END IF;
    SELECT * INTO prior FROM e7_heads WHERE store = TG_ARGV[0] FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'trial link' USING ERRCODE = '23514'; END IF;
    tip := prior;
    FOR item IN SELECT seq, prev_hash, digest, stamp FROM added ORDER BY seq LOOP
        IF item.prev_hash <> tip.digest OR item.seq <= tip.seq OR item.stamp < tip.stamp THEN
            RAISE EXCEPTION 'trial link' USING ERRCODE = '23514';
        END IF;
        tip.seq := item.seq;
        tip.digest := item.digest;
        tip.stamp := item.stamp;
        tip.n := tip.n + 1;
    END LOOP;
    UPDATE e7_heads SET seq = tip.seq, digest = tip.digest, stamp = tip.stamp, n = tip.n
      WHERE store = prior.store AND seq = prior.seq AND digest = prior.digest AND n = prior.n
        AND stamp IS NOT DISTINCT FROM prior.stamp;
    IF NOT FOUND THEN RAISE EXCEPTION 'trial link' USING ERRCODE = '23514'; END IF;
    RETURN NULL;
END; $$"""

_PG_TRIGGER = """
CREATE TRIGGER advance_{table} AFTER INSERT ON {table} REFERENCING NEW TABLE AS added
    FOR EACH STATEMENT EXECUTE FUNCTION e7_advance('{store}')"""


def create(target: str) -> None:
    """Two independent identity generators and a payload-free row per chain."""
    with closing(Writer(target)) as db:
        db.execute(
            "CREATE TABLE e7_heads (store TEXT PRIMARY KEY NOT NULL, seq BIGINT NOT NULL, "
            "digest TEXT NOT NULL, stamp TEXT, n BIGINT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE e7_calls (ticket TEXT PRIMARY KEY NOT NULL, "
            "claimant TEXT NOT NULL, units INTEGER NOT NULL)"
        )
        if db.pg:
            db.execute(_PG_FUNCTION)
        for store, table in TABLES.items():
            db.execute("INSERT INTO e7_heads VALUES (?, 0, ?, NULL, 0)", (store, GENESIS))
            # One nullable, unique ticket on the first row models an already claimed request.
            serial = ddl("{serial}", target)
            db.execute(f"""
                CREATE TABLE {table} (
                    seq {serial}, subject TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL,
                    stamp TEXT NOT NULL CONSTRAINT trial_time
                        CHECK ({_PG_TIME if db.pg else _SQLITE_TIME}),
                    prev_hash TEXT NOT NULL UNIQUE, digest TEXT NOT NULL,
                    writer INTEGER CONSTRAINT trial_writer
                        CHECK (writer IS NOT NULL AND writer = {BASELINES[store].version}),
                    ticket TEXT UNIQUE
                )""")
            trigger = _PG_TRIGGER if db.pg else _SQLITE_TRIGGER
            db.execute(trigger.format(table=table, store=store))
        db.execute("CREATE INDEX e7_hold ON e7_engine (seq) WHERE subject = 'hold:all'")


class Writer:
    """A physical connection. ids and sent are test observations, never a request result."""

    def __init__(self, target: str) -> None:
        self.pg = postgres(target)
        self.conn = (
            # As every product connection: a pooler may serve each transaction elsewhere, where a
            # statement prepared before does not exist.
            psycopg.connect(target, autocommit=True, prepare_threshold=None)
            if self.pg
            else sqlite3.connect(target, isolation_level=None)
        )
        self.sent: list[str] = []
        self.ids: list[int] = []
        self.stamp = ""
        self.held = False
        self.claimant: str | None = None

    def close(self) -> None:
        self.conn.close()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        self.sent.append(sql.split()[0])
        if isinstance(self.conn, sqlite3.Connection):
            return self.conn.execute(sql, params)
        return self.conn.execute(sql.replace("?", "%s"), params or None)

    def _pipeline(self) -> AbstractContextManager[Any]:
        return nullcontext() if isinstance(self.conn, sqlite3.Connection) else self.conn.pipeline()

    def begin(self, store: str, key: str) -> tuple[str, bool]:
        """Lock before the READ COMMITTED statement that takes the shared tip and clock."""
        table = TABLES[store]
        now = db_now("postgres" if self.pg else "sqlite")
        # A single synthetic deployment hold and a single claim per metered call.
        controls = ""
        if store == "engine":
            controls = (
                ", (SELECT kind FROM e7_engine WHERE subject = 'hold:all' ORDER BY seq DESC "
                "LIMIT 1), (SELECT claimant FROM e7_calls WHERE ticket = ?)"
            )
        with self._pipeline():
            if self.pg:
                self.execute("BEGIN ISOLATION LEVEL READ COMMITTED")
                self.execute(f"SELECT pg_advisory_xact_lock('{table}'::regclass::oid::bigint)")
            else:
                self.execute("BEGIN IMMEDIATE")
            opening = self.execute(
                f"SELECT digest, stamp, {now}, EXISTS (SELECT 1 FROM {table} WHERE ticket = ?)"
                f"{controls} FROM e7_heads WHERE store = ?",
                (key, key, store) if controls else (key, store),
            )
        head = opening.fetchone()
        if head is None:
            raise MissingHead
        self.stamp = clock.chain_timestamp(head[1], head[2])
        self.held = store == "engine" and head[4] not in (None, "automation.lifted")
        self.claimant = head[5] if store == "engine" else None
        return head[0], bool(head[3])

    def head_updates(self) -> int:
        """Updates of the heads on this backend, the open transaction's included (Postgres).

        A pooled backend may still hold counts of an earlier client's transaction which it has
        not reported yet, so only the difference within one transaction is this writer's."""
        return int(
            self.execute(
                "SELECT n_tup_upd FROM pg_stat_xact_user_tables WHERE relid = 'e7_heads'::regclass"
            ).fetchone()[0]
        )

    def backend(self) -> int:
        return int(self.execute("SELECT pg_backend_pid()").fetchone()[0])

    def send(self, store: str, key: str, rows: list[Row]) -> None:
        """The ordered insert and COMMIT in one trip, as `request` sends them."""
        with self._pipeline():
            self.insert(store, key, rows)
            self.execute("COMMIT")

    def insert(
        self, store: str, key: str, rows: list[Row], *, allow: bool = True, metered: bool = False
    ) -> Any:
        """A single guarded statement. Identity is assigned in the supplied order."""
        columns = "subject, kind, body, stamp, prev_hash, digest, writer, ticket"
        # Feed VALUES backwards so only the explicit ORDER BY gives the intended links.
        values = ", ".join("(?, ?, ?, ?, ?, ?, ?, CAST(? AS INTEGER), ?)" for _ in rows)
        params = [
            v for i in reversed(range(len(rows))) for v in (i, *rows[i], key if i == 0 else None)
        ]
        insert = f"INSERT INTO {TABLES[store]} ({columns})"
        staged = f"staged (pos, {columns}) AS (VALUES {values})"
        statement = f"{insert} WITH {staged}"
        if metered:
            # One call costs one unit even if its claimant lost the right to append.
            usage = "UPDATE e7_calls SET units = 1 WHERE ticket = ? AND units = 0"
            if self.pg:
                statement = f"WITH billed AS ({usage}), {staged} {insert}"
                params.insert(0, key)
            else:
                self.execute(usage, (key,))
        return self.execute(
            f"{statement} SELECT {columns} FROM staged WHERE ? ORDER BY pos RETURNING seq",
            [*params, allow],
        )

    def request(
        self,
        store: str,
        key: str,
        batch: list[Event],
        *,
        allow: bool = True,
        lose_ack: bool = False,
        claimant: str | None = None,
    ) -> str:
        self.ids = []
        if not batch:
            return "skipped"
        try:
            prev, seen = self.begin(store, key)
            if self.held and any(kind == "decision.created" for _, kind, _ in batch):
                allow = False
            if claimant is not None and claimant != self.claimant:
                allow = False
            rows = linked(store, batch, prev, self.stamp)
            with self._pipeline():
                result = self.insert(
                    store, key, rows, allow=allow and not seen, metered=claimant is not None
                )
                if not self.pg:  # SQLite must finish RETURNING before COMMIT.
                    returned = result.fetchall()
                self.execute("COMMIT")
        except BaseException:
            self.execute("ROLLBACK")
            raise
        if lose_ack:
            raise LostAck
        if self.pg:
            returned = result.fetchall()
        self.ids = sorted(row[0] for row in returned)
        return "accepted" if seen or allow else "skipped"
