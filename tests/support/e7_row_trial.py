# SPDX-License-Identifier: Apache-2.0
"""ADR-0041 trial B. Only small projections on a disposable tests.conftest.db_target."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import Any

import psycopg

from tests.support.released import postgres


class Connection:
    def __init__(self, target: str) -> None:
        self.pg = postgres(target)
        if self.pg:
            self.conn: psycopg.Connection[Any] | sqlite3.Connection = psycopg.connect(
                target, autocommit=True
            )
        else:
            self.conn = sqlite3.connect(target, isolation_level=None)
            self.conn.execute("PRAGMA foreign_keys = ON")
            assert self.conn.execute("PRAGMA foreign_keys").fetchone() == (1,)

    def close(self) -> None:
        self.conn.close()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        if isinstance(self.conn, sqlite3.Connection):
            return self.conn.execute(sql, params)
        return self.conn.execute(sql.replace("?", "%s"), params or None)

    def table(self, name: str, columns: str) -> None:
        if self.pg:
            columns = columns.replace(" REAL", " DOUBLE PRECISION")
        self.execute(f"CREATE TABLE e7_{name} ({columns})")


def create(db: Connection) -> None:
    db.table(
        "decision",
        """
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, agent_id TEXT NOT NULL,
        agent_version TEXT NOT NULL, seq BIGINT NOT NULL UNIQUE, run_id TEXT NOT NULL,
        shadow INTEGER NOT NULL, outcome TEXT NOT NULL, priority TEXT NOT NULL,
        confidence REAL, latency_ms REAL NOT NULL, cost_usd REAL,
        refused INTEGER, provider_errors INTEGER, recommendation TEXT,
        review_status TEXT NOT NULL, final_label TEXT, human_override INTEGER,
        reviewer TEXT, resolved_at TEXT, observed_label TEXT
    """,
    )
    db.table(
        "link",
        """
        org TEXT NOT NULL, agent_id TEXT NOT NULL, run_id TEXT NOT NULL,
        shadow INTEGER NOT NULL, child TEXT NOT NULL, child_seq BIGINT NOT NULL,
        parent TEXT NOT NULL, parent_seq BIGINT NOT NULL, PRIMARY KEY (child, parent)
    """,
    )
    db.table(
        "feedback",
        """
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, decision_id TEXT NOT NULL,
        rating TEXT NOT NULL, expected_question TEXT, expected_label TEXT
    """,
    )
    db.table(
        "round",
        """
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, state TEXT NOT NULL,
        closed_at TEXT, report TEXT
    """,
    )
    db.table(
        "item",
        """
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, round_id TEXT NOT NULL,
        round_state TEXT NOT NULL, body TEXT, erased_at TEXT
    """,
    )
    db.table(
        "job",
        """
        id TEXT PRIMARY KEY NOT NULL, state TEXT NOT NULL, done INTEGER NOT NULL,
        total INTEGER NOT NULL, report_id TEXT, error TEXT, finished_at TEXT
    """,
    )
    db.table(
        "usage",
        """
        day TEXT NOT NULL, org TEXT NOT NULL, provider_type TEXT NOT NULL,
        purpose TEXT NOT NULL, calls INTEGER NOT NULL, priced_calls INTEGER NOT NULL,
        input_tokens BIGINT NOT NULL, output_tokens BIGINT NOT NULL, cost_usd REAL NOT NULL,
        PRIMARY KEY (day, org, provider_type, purpose)
    """,
    )
    db.table(
        "key",
        """
        org TEXT NOT NULL, principal TEXT NOT NULL, key_hash TEXT NOT NULL,
        state TEXT NOT NULL, generation INTEGER NOT NULL, claim TEXT NOT NULL,
        parts INTEGER NOT NULL, status INTEGER, PRIMARY KEY (org, principal, key_hash)
    """,
    )
    db.table(
        "part",
        """
        org TEXT NOT NULL, principal TEXT NOT NULL, key_hash TEXT NOT NULL,
        parts INTEGER NOT NULL, part INTEGER NOT NULL, id TEXT NOT NULL, state TEXT NOT NULL,
        PRIMARY KEY (org, principal, key_hash, part)
    """,
    )
    db.table(
        "version",
        """
        namespace TEXT NOT NULL, name TEXT NOT NULL, version TEXT NOT NULL,
        last_event TEXT NOT NULL, PRIMARY KEY (namespace, name, version)
    """,
    )
