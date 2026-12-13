# SPDX-License-Identifier: Apache-2.0
"""ADR-0041 trial B. Only small projections on a disposable tests.conftest.db_target."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Sequence
from typing import Any, get_args

import psycopg

from mendari.core import idempotency, written
from mendari.core.audit import _REVIEWABLE, USAGE_PURPOSES, Rating
from mendari.core.spec import Outcome, Priority
from mendari.evals import store_jobs
from tests.support.released import postgres


def choices(values: Iterable[str]) -> str:
    """Only closed declarations from the code, never a value from a row."""
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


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
            # REPLACE performs an implicit delete. Its trigger needs this connection setting.
            self.conn.execute("PRAGMA recursive_triggers = ON")
            assert self.conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
            assert self.conn.execute("PRAGMA recursive_triggers").fetchone() == (1,)

    def close(self) -> None:
        self.conn.close()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        if isinstance(self.conn, sqlite3.Connection):
            return self.conn.execute(sql, params)
        return self.conn.execute(sql.replace("?", "%s"), params or None)

    def table(self, name: str, columns: str) -> None:
        if self.pg:
            columns = columns.replace(" REAL", " DOUBLE PRECISION")
        else:
            columns = columns.replace(" BIGINT", " INTEGER")
        strict = "" if self.pg else " STRICT"
        self.execute(f"CREATE TABLE e7_{name} ({columns}){strict}")

    def retain_id(self, table: str) -> None:
        """Keep a progress or erasure record while its payload changes or is cleared.

        These three projections have no operation that drops a historical
        identity. SQLite REPLACE fires DELETE only with recursive triggers.
        """
        rule = f"{table}_identity"
        self.forbid(table, rule, "NEW.id <> OLD.id", when="BEFORE")
        self.forbid(table, rule, "TRUE", event="DELETE", when="BEFORE")

    def forbid(
        self, table: str, rule: str, condition: str, *, event: str = "UPDATE", when: str = "AFTER"
    ) -> None:
        """Check a transition after the new row's own checks, unless a cascade must wait."""
        name = f"e7_{rule}_{event.lower()}"
        trigger = f"CREATE TRIGGER {name} {when} {event} ON e7_{table} FOR EACH ROW"
        if self.pg:
            self.execute(f"""
                CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF {condition} THEN
                        RAISE EXCEPTION '{rule}' USING ERRCODE = '23514', CONSTRAINT = '{rule}';
                    END IF;
                    RETURN NEW;
                END;
                $$""")
            self.execute(f"{trigger} EXECUTE FUNCTION {name}()")
        else:
            self.execute(f"{trigger} WHEN {condition} BEGIN SELECT RAISE(ABORT, '{rule}'); END")


def _decisions(db: Connection) -> None:
    decision_id = (
        "octet_length(id) = 36 AND id ~ "
        "'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'"
        if db.pg
        else "length(CAST(id AS BLOB)) = 36 AND length(replace(id, '-', '')) = 32 "
        "AND id GLOB '????????-????-4???-[89ab]???-????????????' "
        "AND id NOT GLOB '*[^0-9a-f-]*'"
    )
    owner = (
        "org ~ '^[a-z0-9][a-z0-9-]{1,62}$'"
        if db.pg
        else "length(org) BETWEEN 2 AND 63 AND length(org) = length(CAST(org AS BLOB)) "
        "AND org GLOB '[a-z0-9]*' AND org NOT GLOB '*[^a-z0-9-]*'"
    )
    # seq stands for the decision.created order. A root's effective run is its own id.
    reviewable = choices(_REVIEWABLE)
    db.table(
        "decision",
        f"""
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, agent_id TEXT NOT NULL,
        agent_version TEXT NOT NULL, seq BIGINT NOT NULL UNIQUE, run_id TEXT NOT NULL,
        shadow INTEGER NOT NULL, outcome TEXT NOT NULL, priority TEXT NOT NULL,
        confidence REAL, latency_ms REAL NOT NULL, cost_usd REAL,
        refused INTEGER, provider_errors INTEGER, recommendation TEXT,
        review_status TEXT NOT NULL, final_label TEXT, human_override INTEGER,
        reviewer TEXT, resolved_at TEXT, observed_label TEXT,
        UNIQUE (org, id), UNIQUE (org, agent_id, run_id, shadow, id, seq),
        CONSTRAINT decision_id CHECK ({decision_id}),
        CONSTRAINT decision_org CHECK ({owner}),
        CONSTRAINT shadow CHECK (shadow IN (0, 1)),
        CONSTRAINT outcome CHECK (outcome IN {choices(Outcome)}),
        CONSTRAINT priority CHECK (priority IN {choices(Priority)}),
        CONSTRAINT confidence CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
        CONSTRAINT latency CHECK (latency_ms BETWEEN 0 AND 1.7976931348623157e308),
        CONSTRAINT decision_cost CHECK (cost_usd IS NULL OR
            cost_usd BETWEEN 0 AND 1.7976931348623157e308),
        CONSTRAINT refused CHECK (refused IS NULL OR refused IN (0, 1)),
        CONSTRAINT provider_errors CHECK (provider_errors IS NULL OR provider_errors >= 0),
        CONSTRAINT recommendation CHECK (
            (outcome <> 'AUTO' OR recommendation IS NOT NULL) AND
            (outcome <> 'ABSTAIN' OR recommendation IS NULL)),
        CONSTRAINT review_state CHECK (
            (outcome IN {reviewable} AND review_status IN ('pending', 'resolved')) OR
            (outcome NOT IN {reviewable} AND review_status = 'not_required')),
        CONSTRAINT pending_observation CHECK (
            review_status <> 'pending' OR observed_label IS NULL),
        CONSTRAINT resolution CHECK (
            (review_status <> 'resolved' AND final_label IS NULL AND reviewer IS NULL
             AND resolved_at IS NULL AND human_override IS NULL) OR
            (review_status = 'resolved' AND final_label IS NOT NULL AND trim(final_label) <> ''
             AND reviewer IS NOT NULL AND trim(reviewer) <> ''
             AND resolved_at IS NOT NULL AND trim(resolved_at) <> '' AND (
                (recommendation IS NULL AND human_override IS NULL) OR
                (recommendation IS NOT NULL AND human_override IS NOT NULL
                 AND human_override = CASE WHEN recommendation = final_label THEN 0 ELSE 1 END))))
    """,
    )
    db.forbid("decision", "decision_owner", "OLD.org <> NEW.org")
    db.forbid(
        "decision",
        "decision_result",
        "OLD.outcome <> NEW.outcome OR OLD.recommendation IS DISTINCT FROM NEW.recommendation",
    )
    db.forbid(
        "decision",
        "review_final",
        """
        OLD.review_status = 'resolved' AND (
            NEW.review_status <> 'resolved' OR NEW.final_label <> OLD.final_label OR
            NEW.reviewer <> OLD.reviewer OR NEW.resolved_at <> OLD.resolved_at OR
            NEW.human_override IS DISTINCT FROM OLD.human_override)
    """,
    )
    # Both endpoints vouch for the copied facts. Version is deliberately absent.
    db.table(
        "link",
        """
        org TEXT NOT NULL, agent_id TEXT NOT NULL, run_id TEXT NOT NULL,
        shadow INTEGER NOT NULL, child TEXT NOT NULL, child_seq BIGINT NOT NULL,
        parent TEXT NOT NULL, parent_seq BIGINT NOT NULL, PRIMARY KEY (child, parent),
        CONSTRAINT direction CHECK (parent_seq < child_seq),
        CONSTRAINT fk_parent FOREIGN KEY (org, agent_id, run_id, shadow, parent, parent_seq)
            REFERENCES e7_decision (org, agent_id, run_id, shadow, id, seq),
        CONSTRAINT fk_child FOREIGN KEY (org, agent_id, run_id, shadow, child, child_seq)
            REFERENCES e7_decision (org, agent_id, run_id, shadow, id, seq)
    """,
    )
    db.table(
        "feedback",
        f"""
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, decision_id TEXT NOT NULL,
        rating TEXT NOT NULL, expected_question TEXT, expected_label TEXT,
        CONSTRAINT fk_feedback FOREIGN KEY (org, decision_id) REFERENCES e7_decision (org, id),
        CONSTRAINT rating CHECK (rating IN {choices(get_args(Rating))}),
        CONSTRAINT expected_pair CHECK (
            (expected_question IS NULL AND expected_label IS NULL) OR
            (rating = 'down' AND expected_question IS NOT NULL AND expected_label IS NOT NULL))
    """,
    )


def _grading(db: Connection) -> None:
    states = choices((written.OPEN, written.CLOSING, written.CLOSED))
    report = (
        "report IS JSON OBJECT"
        if db.pg
        else "CASE WHEN json_valid(report) THEN json_type(report) = 'object' ELSE FALSE END"
    )
    db.table(
        "round",
        f"""
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, state TEXT NOT NULL,
        closed_at TEXT, report TEXT, UNIQUE (org, id, state),
        CONSTRAINT round_state CHECK (state IN {states}),
        CONSTRAINT round_report CHECK (
            (state <> 'closed' AND closed_at IS NULL AND report IS NULL) OR
            (state = 'closed' AND closed_at IS NOT NULL AND report IS NOT NULL AND {report}))
    """,
    )
    db.forbid(
        "round",
        "round_step",
        """
        (OLD.state = 'open' AND NEW.state = 'closed') OR
        (OLD.state = 'closing' AND NEW.state = 'open') OR
        (OLD.state = 'closed' AND NEW.state <> 'closed')
    """,
        when="BEFORE",
    )
    # A close cascades to every item. The old bodies must already be gone in this
    # transaction. No trigger assumes a sibling write in a WITH is visible.
    db.table(
        "item",
        """
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, round_id TEXT NOT NULL,
        round_state TEXT NOT NULL, body TEXT, erased_at TEXT,
        CONSTRAINT fk_round FOREIGN KEY (org, round_id, round_state)
            REFERENCES e7_round (org, id, state) ON UPDATE CASCADE,
        CONSTRAINT item_body CHECK ((body IS NULL) <> (erased_at IS NULL)),
        CONSTRAINT closed_body CHECK (round_state <> 'closed' OR body IS NULL)
    """,
    )
    db.forbid("item", "erased_body", "OLD.erased_at IS NOT NULL AND NEW.body IS NOT NULL")


def _jobs_and_usage(db: Connection) -> None:
    states = choices((store_jobs.QUEUED, store_jobs.RUNNING, store_jobs.DONE, store_jobs.FAILED))
    db.table(
        "job",
        f"""
        id TEXT PRIMARY KEY NOT NULL, state TEXT NOT NULL, done INTEGER NOT NULL,
        total INTEGER NOT NULL, report_id TEXT, error TEXT, finished_at TEXT,
        CONSTRAINT job_state CHECK (state IN {states}),
        CONSTRAINT progress CHECK (done BETWEEN 0 AND total),
        CONSTRAINT queued_progress CHECK (state <> 'queued' OR done = 0),
        CONSTRAINT job_result CHECK (
            (state NOT IN ('done','failed') AND report_id IS NULL AND error IS NULL
                AND finished_at IS NULL) OR
            (state = 'done' AND done = total AND report_id IS NOT NULL AND error IS NULL
                AND finished_at IS NOT NULL) OR
            (state = 'failed' AND error IS NOT NULL AND report_id IS NULL
                AND finished_at IS NOT NULL))
    """,
    )
    db.forbid(
        "job",
        "job_step",
        """
        NEW.done < OLD.done OR NEW.total <> OLD.total OR
        (OLD.state = 'running' AND NEW.state = 'queued') OR
        (OLD.state IN ('done', 'failed') AND NEW.state <> OLD.state)
    """,
    )
    db.table(
        "usage",
        f"""
        day TEXT NOT NULL, org TEXT NOT NULL, provider_type TEXT NOT NULL,
        purpose TEXT NOT NULL, calls INTEGER NOT NULL, priced_calls INTEGER NOT NULL,
        input_tokens BIGINT NOT NULL, output_tokens BIGINT NOT NULL, cost_usd REAL NOT NULL,
        PRIMARY KEY (day, org, provider_type, purpose),
        CONSTRAINT purpose CHECK (purpose IN {choices(USAGE_PURPOSES)}),
        CONSTRAINT call_counts CHECK (calls >= 0 AND priced_calls BETWEEN 0 AND calls),
        CONSTRAINT tokens CHECK (input_tokens >= 0 AND output_tokens >= 0),
        CONSTRAINT cost CHECK (cost_usd BETWEEN 0 AND 1.7976931348623157e308)
    """,
    )


def _keys(db: Connection) -> None:
    db.table(
        "key",
        f"""
        org TEXT NOT NULL, principal TEXT NOT NULL, key_hash TEXT NOT NULL,
        state TEXT NOT NULL, generation INTEGER NOT NULL, claim TEXT NOT NULL,
        parts INTEGER NOT NULL, status INTEGER, PRIMARY KEY (org, principal, key_hash),
        UNIQUE (org, principal, key_hash, parts),
        CONSTRAINT key_state CHECK (state IN {choices(idempotency.STATES)}),
        CONSTRAINT generation CHECK (generation >= 0),
        CONSTRAINT parts CHECK (parts >= 0),
        CONSTRAINT result_status CHECK (state <> 'committed' OR status IS NOT NULL)
    """,
    )
    db.forbid(
        "key",
        "key_step",
        """
        NEW.generation < OLD.generation OR
        (NEW.generation = OLD.generation AND OLD.state = 'committed' AND NEW.state <> 'committed')
    """,
    )
    # A takeover keeps completed children. Their ordinal is bound to the parent's
    # declared count, independent of which generation owns the remaining work.
    db.table(
        "part",
        """
        org TEXT NOT NULL, principal TEXT NOT NULL, key_hash TEXT NOT NULL,
        parts INTEGER NOT NULL, part INTEGER NOT NULL, id TEXT NOT NULL, state TEXT NOT NULL,
        PRIMARY KEY (org, principal, key_hash, part),
        CONSTRAINT ordinal CHECK (parts > 1 AND part >= 0 AND part < parts),
        CONSTRAINT part_state CHECK (state IN ('reserved','committed')),
        CONSTRAINT fk_key FOREIGN KEY (org, principal, key_hash, parts)
            REFERENCES e7_key (org, principal, key_hash, parts)
    """,
    )


def _versions(db: Connection) -> None:
    # Project only the latest private submission, recall or deletion. Public log
    # statements and reviews are separate facts, not edges in this projection.
    db.table(
        "version",
        """
        namespace TEXT NOT NULL, name TEXT NOT NULL, version TEXT NOT NULL,
        last_event TEXT NOT NULL, PRIMARY KEY (namespace, name, version),
        CONSTRAINT version_event CHECK (
            last_event IN ('agent.submitted','agent.recalled','agent.deleted'))
    """,
    )
    db.forbid("version", "version_step", "NEW.last_event <> 'agent.submitted'", event="INSERT")
    db.forbid(
        "version",
        "version_step",
        """
        NEW.namespace <> OLD.namespace OR NEW.name <> OLD.name OR NEW.version <> OLD.version OR
        NOT ((OLD.last_event = 'agent.submitted' AND NEW.last_event IN
                ('agent.recalled', 'agent.deleted')) OR
             (OLD.last_event = 'agent.recalled' AND NEW.last_event = 'agent.deleted'))
    """,
    )
    db.forbid("version", "version_step", "TRUE", event="DELETE")


def create(db: Connection) -> None:
    _decisions(db)
    _grading(db)
    _jobs_and_usage(db)
    _keys(db)
    _versions(db)
    for table in ("round", "item", "job"):
        db.retain_id(table)
