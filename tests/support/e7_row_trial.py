# SPDX-License-Identifier: Apache-2.0
"""ADR-0041 trial B. Only small projections on a disposable tests.conftest.db_target."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, get_args

import psycopg

from mendari import log_format
from mendari.core import agent_store, idempotency, phi, upload_lease, written
from mendari.core.audit import (
    _REVIEWABLE,
    ADMINISTRATIVE_KINDS,
    DECISION_KINDS,
    DEPLOYMENT_KINDS,
    ENGINE_SCHEMA,
    MACHINE_ROLES,
    PERSON_KINDS,
    USAGE_PURPOSES,
    Rating,
)
from mendari.core.spec import Outcome, Priority
from mendari.evals import store_jobs
from mendari.hub import registry
from tests.support.released import postgres


def choices(values: Iterable[str]) -> str:
    """Only closed declarations from the code, never a value from a row."""
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def finite(row: Mapping[str, Any]) -> Mapping[str, Any]:
    """`row`, checked before a driver converts it: SQLite binds NaN as NULL, which a nullable
    column of any type then takes for an absent value."""
    for field, value in row.items():
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{field} is not a finite number")
    return row


# The stop, identity and lifecycle rows that end in place and are never removed.
KEPT = ("hold", "approval", "invitation", "membership", "promotion", "ticket", "value")

# Each unique rule: its table, its columns and the rows it covers. A SQLite refusal names the
# columns and a PostgreSQL one the index.
UNIQUE = {
    "one_member": ("membership", "org, user_id", "removed_at IS NULL AND user_id IS NOT NULL"),
    "one_pending": ("membership", "org, pending_email", "removed_at IS NULL AND user_id IS NULL"),
    "one_promotion": ("promotion", "org, agent_id", "retired_at IS NULL"),
    "one_connection": ("connection", "org, agent_id", "TRUE"),
    "one_report": ("report", "ticket", "TRUE"),
    "one_superseding": ("report", "supersedes", "TRUE"),
    "one_successor": ("event", "prev_hash", "TRUE"),
    "one_leaf": ("leaf", "seq", "TRUE"),
    # The registry's own partial index: an older writer used these names for private records.
    "one_statement": (
        "publication",
        "subject, event",
        "writer >= 4 AND event IN "
        + choices((log_format.AGENT_PUBLISHED, log_format.AGENT_YANKED)),
    ),
    "one_active_epoch": ("epoch", "org, purpose", "state = 'active'"),
}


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
            columns = columns.replace(" REAL", " DOUBLE PRECISION").replace(" BLOB", " BYTEA")
        else:
            columns = columns.replace(" BIGINT", " INTEGER")
        strict = "" if self.pg else " STRICT"
        self.execute(f"CREATE TABLE e7_{name} ({columns}){strict}")

    def retain_id(self, table: str, *key: str) -> None:
        """Keep a progress or erasure record while its payload changes or is cleared.

        These projections have no operation that drops a historical
        identity. SQLite REPLACE fires DELETE only with recursive triggers.
        """
        rule = f"{table}_identity"
        moved = " OR ".join(f"NEW.{column} <> OLD.{column}" for column in key or ("id",))
        self.forbid(table, rule, moved, when="BEFORE")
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

    def release(self, table: str, rule: str, *, event: str) -> None:
        """Take back one `forbid`, for rows older than their rule."""
        name = f"e7_{rule}_{event.lower()}"
        self.execute(f"DROP TRIGGER {name} ON e7_{table}" if self.pg else f"DROP TRIGGER {name}")
        if self.pg:
            self.execute(f"DROP FUNCTION {name}()")

    def hexed(self, column: str, digits: int, prefix: str = "") -> str:
        """`prefix`, then exactly `digits` lower-case hex digits. SQLite's length of a text stops
        at a NUL, so its bytes are counted too."""
        if self.pg:
            return f"{column} ~ '^{prefix}[0-9a-f]{{{digits}}}$'"
        whole, start = len(prefix) + digits, len(prefix) + 1
        return (
            f"length({column}) = {whole} AND length(CAST({column} AS BLOB)) = {whole} "
            f"AND substr({column}, 1, {len(prefix)}) = '{prefix}' "
            f"AND substr({column}, {start}) NOT GLOB '*[^0-9a-f]*'"
        )

    def org_id(self, column: str = "org") -> str:
        return (
            f"{column} ~ '^[a-z0-9][a-z0-9-]{{1,62}}$'"
            if self.pg
            else f"length({column}) BETWEEN 2 AND 63 "
            f"AND length({column}) = length(CAST({column} AS BLOB)) "
            f"AND {column} GLOB '[a-z0-9]*' AND {column} NOT GLOB '*[^a-z0-9-]*'"
        )

    def envelope(self, column: str) -> str:
        """`phi.parse_token`'s shape: `v2:`, a key's id, then strict base64 of a nonce and a tag
        or more, which is 40 characters or more. Whether it opens is its reader's to find."""
        if self.pg:
            # `{0,1}`: `execute` takes a question mark for a parameter.
            return (
                f"length({column}) >= 60 AND {column} ~ '^v2:[0-9a-f]{{16}}:"
                "([A-Za-z0-9+/]{4})*([A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=){0,1}$'"
            )
        body = f"substr({column}, 21)"
        return (
            f"length({column}) >= 60 AND length({column}) = length(CAST({column} AS BLOB)) "
            f"AND length({column}) % 4 = 0 AND {column} GLOB 'v2:????????????????:*' "
            f"AND substr({column}, 4, 16) NOT GLOB '*[^0-9a-f]*' "
            f"AND rtrim({body}, '=') NOT GLOB '*[^A-Za-z0-9+/]*' "
            f"AND length({body}) - length(rtrim({body}, '=')) <= 2"
        )


def _decisions(db: Connection) -> None:
    decision_id = (
        "octet_length(id) = 36 AND id ~ "
        "'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'"
        if db.pg
        else "length(CAST(id AS BLOB)) = 36 AND length(replace(id, '-', '')) = 32 "
        "AND id GLOB '????????-????-4???-[89ab]???-????????????' "
        "AND id NOT GLOB '*[^0-9a-f-]*'"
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
        CONSTRAINT decision_org CHECK ({db.org_id()}),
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


def _stops(db: Connection) -> None:
    digest = db.hexed("agent_digest", 64, "sha256:")
    # A hold on every organization says so. No other row here may leave its owner out.
    db.table(
        "hold",
        f"""
        id TEXT PRIMARY KEY NOT NULL, scope TEXT NOT NULL, org TEXT, agent_id TEXT,
        agent_digest TEXT, lifted_by TEXT, lifted_at TEXT,
        CONSTRAINT hold_scope CHECK (
            (scope = 'organization' AND org IS NOT NULL) OR
            (scope = 'deployment' AND org IS NULL)),
        CONSTRAINT hold_org CHECK (org IS NULL OR ({db.org_id()})),
        CONSTRAINT hold_agent CHECK (agent_digest IS NULL OR agent_id IS NOT NULL),
        CONSTRAINT hold_digest CHECK (agent_digest IS NULL OR ({digest})),
        CONSTRAINT hold_lift CHECK ((lifted_by IS NULL) = (lifted_at IS NULL))
    """,
    )
    # `hold_scope` ties the scope to the organization, so one cannot change without the other.
    db.forbid(
        "hold",
        "hold_step",
        """
        OLD.lifted_at IS NOT NULL OR
        NEW.org IS DISTINCT FROM OLD.org OR NEW.agent_id IS DISTINCT FROM OLD.agent_id OR
        NEW.agent_digest IS DISTINCT FROM OLD.agent_digest
    """,
    )
    db.table(
        "approval",
        f"""
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, agent_id TEXT NOT NULL,
        agent_digest TEXT NOT NULL, risk_level INTEGER NOT NULL,
        revoked_at TEXT, revoked_by TEXT,
        CONSTRAINT approval_org CHECK ({db.org_id()}),
        CONSTRAINT approval_digest CHECK ({digest}),
        CONSTRAINT approval_risk CHECK (risk_level IN (2, 3)),
        CONSTRAINT approval_revocation CHECK ((revoked_at IS NULL) = (revoked_by IS NULL))
    """,
    )
    db.forbid(
        "approval",
        "approval_step",
        """
        OLD.revoked_at IS NOT NULL OR NEW.org <> OLD.org OR NEW.agent_id <> OLD.agent_id OR
        NEW.agent_digest <> OLD.agent_digest OR NEW.risk_level <> OLD.risk_level
    """,
    )


def _identity(db: Connection) -> None:
    db.table(
        "invitation",
        f"""
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, email TEXT NOT NULL,
        accepted_at TEXT, accepted_by TEXT, revoked_at TEXT, revoked_by TEXT,
        CONSTRAINT invitation_org CHECK ({db.org_id()}),
        CONSTRAINT invitation_accept CHECK ((accepted_at IS NULL) = (accepted_by IS NULL)),
        CONSTRAINT invitation_revoke CHECK ((revoked_at IS NULL) = (revoked_by IS NULL)),
        CONSTRAINT invitation_end CHECK (accepted_at IS NULL OR revoked_at IS NULL)
    """,
    )
    db.forbid(
        "invitation",
        "invitation_step",
        """
        OLD.accepted_at IS NOT NULL OR OLD.revoked_at IS NOT NULL OR
        NEW.org <> OLD.org OR NEW.email <> OLD.email
    """,
    )
    # A removed membership is history: only one in force must name one person, one way.
    db.table(
        "membership",
        f"""
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, user_id TEXT, pending_email TEXT,
        removed_at TEXT, removed_by TEXT,
        CONSTRAINT membership_org CHECK ({db.org_id()}),
        CONSTRAINT membership_member CHECK (
            removed_at IS NOT NULL OR (user_id IS NULL) <> (pending_email IS NULL)),
        CONSTRAINT membership_removal CHECK ((removed_at IS NULL) = (removed_by IS NULL))
    """,
    )
    db.forbid(
        "membership",
        "membership_step",
        """
        OLD.removed_at IS NOT NULL OR NEW.org <> OLD.org OR
        (OLD.user_id IS NOT NULL AND NEW.user_id IS DISTINCT FROM OLD.user_id)
    """,
    )
    db.table(
        "machine",
        f"""
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, role TEXT NOT NULL,
        CONSTRAINT machine_org CHECK ({db.org_id()}),
        CONSTRAINT machine_role CHECK (role IN {choices(MACHINE_ROLES)})
    """,
    )


def _promotions(db: Connection) -> None:
    db.table(
        "promotion",
        f"""
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, agent_id TEXT NOT NULL,
        digest TEXT NOT NULL, retired_at TEXT, retired_by TEXT,
        CONSTRAINT promotion_org CHECK ({db.org_id()}),
        CONSTRAINT promotion_digest CHECK ({db.hexed("digest", 64, "sha256:")}),
        CONSTRAINT promotion_end CHECK ((retired_at IS NULL) = (retired_by IS NULL))
    """,
    )
    db.forbid(
        "promotion",
        "promotion_step",
        """
        OLD.retired_at IS NOT NULL OR NEW.org <> OLD.org OR NEW.agent_id <> OLD.agent_id OR
        NEW.digest <> OLD.digest
    """,
    )


def _publishers(db: Connection) -> None:
    db.table("namespace", "name TEXT PRIMARY KEY NOT NULL")
    db.table(
        "claim",
        f"""
        namespace TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, status TEXT NOT NULL,
        decided_by TEXT, decided_at TEXT,
        CONSTRAINT fk_claim FOREIGN KEY (namespace) REFERENCES e7_namespace (name),
        CONSTRAINT claim_org CHECK ({db.org_id()}),
        CONSTRAINT claim_status CHECK (status IN ('pending', 'approved', 'refused')),
        CONSTRAINT claim_decision CHECK (
            (status = 'pending' AND decided_by IS NULL AND decided_at IS NULL) OR
            (status <> 'pending' AND decided_by IS NOT NULL AND decided_at IS NOT NULL))
    """,
    )
    db.forbid("claim", "claim_step", "NEW.status <> 'pending'", event="INSERT")
    db.forbid("claim", "claim_step", "OLD.status <> 'pending' OR NEW.org <> OLD.org")
    # A key is never moved or removed. Its revocation is a row of its own.
    key = db.hexed("key_id", 16, "ed25519:")
    db.table(
        "publisher_key",
        f"""
        key_id TEXT PRIMARY KEY NOT NULL, namespace TEXT NOT NULL, UNIQUE (namespace, key_id),
        CONSTRAINT publisher_key_id CHECK ({key}),
        CONSTRAINT fk_publisher_key FOREIGN KEY (namespace) REFERENCES e7_namespace (name)
    """,
    )
    db.table(
        "revocation",
        """
        key_id TEXT PRIMARY KEY NOT NULL, namespace TEXT NOT NULL, revoked_by TEXT NOT NULL,
        CONSTRAINT fk_revocation FOREIGN KEY (namespace, key_id)
            REFERENCES e7_publisher_key (namespace, key_id)
    """,
    )


def _site_evidence(db: Connection) -> None:
    """A site's key, its tickets, its reports and their corrections. The columns a report shares
    with its ticket are one composite key, so no copy can disagree with the row it was made of."""
    shared = ("site", "namespace", "name", "version", "digest", "configuration")
    same = ", ".join(shared)
    columns = ", ".join(f"{column} TEXT NOT NULL" for column in shared)
    db.table(
        "site_key",
        f"""
        key_id TEXT PRIMARY KEY NOT NULL, site TEXT NOT NULL, UNIQUE (site, key_id),
        CONSTRAINT site_key_id CHECK ({db.hexed("key_id", 16, "ed25519:")}),
        CONSTRAINT site_id CHECK ({db.hexed("site", 16)})
    """,
    )
    # `expired` is read from the dates and never stored.
    db.table(
        "ticket",
        f"""
        id TEXT PRIMARY KEY NOT NULL, key_id TEXT NOT NULL, {columns}, status TEXT NOT NULL,
        UNIQUE (id, {same}),
        CONSTRAINT ticket_digest CHECK ({db.hexed("digest", 64, "sha256:")}),
        CONSTRAINT ticket_status CHECK (status IN ('open', 'reported', 'withdrawn')),
        CONSTRAINT fk_ticket_key FOREIGN KEY (site, key_id) REFERENCES e7_site_key (site, key_id),
        CONSTRAINT fk_ticket_version FOREIGN KEY (namespace, name, version)
            REFERENCES e7_version (namespace, name, version)
    """,
    )
    db.table(
        "report",
        f"""
        id TEXT PRIMARY KEY NOT NULL, key_id TEXT NOT NULL, ticket TEXT NOT NULL, {columns},
        supersedes TEXT, UNIQUE (id, {same}),
        CONSTRAINT fk_report_ticket FOREIGN KEY (ticket, {same}) REFERENCES e7_ticket (id, {same}),
        CONSTRAINT fk_report_key FOREIGN KEY (site, key_id) REFERENCES e7_site_key (site, key_id)
    """,
    )
    db.table(
        "correction",
        f"""
        ticket TEXT PRIMARY KEY NOT NULL, supersedes TEXT NOT NULL, {columns},
        CONSTRAINT fk_correction_ticket FOREIGN KEY (ticket, {same})
            REFERENCES e7_ticket (id, {same}),
        CONSTRAINT fk_correction_report FOREIGN KEY (supersedes, {same})
            REFERENCES e7_report (id, {same})
    """,
    )
    changed = " OR ".join(f"NEW.{column} <> OLD.{column}" for column in ("key_id", *shared))
    db.forbid("ticket", "ticket_terms", changed, when="BEFORE")
    db.forbid("ticket", "ticket_step", "NEW.status <> 'open'", event="INSERT")
    db.forbid("ticket", "ticket_step", "OLD.status <> 'open' AND NEW.status <> OLD.status")
    db.forbid(
        "ticket",
        "ticket_report",
        "NEW.status = 'reported' AND NOT EXISTS "
        "(SELECT 1 FROM e7_report r WHERE r.ticket = NEW.id)",
    )
    db.forbid(
        "report",
        "report_open",
        "EXISTS (SELECT 1 FROM e7_ticket t WHERE t.id = NEW.ticket AND t.status <> 'open')",
        event="INSERT",
    )
    # A correction is opened with its ticket, in an earlier transaction than the report's.
    db.forbid(
        "report",
        "report_correction",
        "NEW.supersedes IS DISTINCT FROM "
        "(SELECT c.supersedes FROM e7_correction c WHERE c.ticket = NEW.ticket)",
        event="INSERT",
    )


def _uploads(db: Connection) -> None:
    terminal = "(201, " + ", ".join(str(code) for code in upload_lease._REJECTED) + ")"
    db.table(
        "upload",
        f"""
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, UNIQUE (org, id),
        CONSTRAINT upload_org CHECK ({db.org_id()})
    """,
    )
    db.table(
        "upload_part",
        f"""
        org TEXT NOT NULL, upload_id TEXT NOT NULL, n INTEGER NOT NULL, data BLOB NOT NULL,
        PRIMARY KEY (upload_id, n),
        CONSTRAINT upload_part_n CHECK (n >= 0 AND n < {agent_store.MAX_PARTS}),
        CONSTRAINT upload_part_data CHECK (length(data) > 0),
        CONSTRAINT fk_upload_part FOREIGN KEY (org, upload_id) REFERENCES e7_upload (org, id)
    """,
    )
    # A reservation outlives the upload it consumed, so a foreign key would refuse the
    # cleanup. It needs its upload only when it is made.
    db.table(
        "reservation",
        f"""
        org TEXT NOT NULL, upload_id TEXT NOT NULL, state TEXT NOT NULL,
        generation INTEGER NOT NULL, claim TEXT NOT NULL, status INTEGER,
        PRIMARY KEY (org, upload_id),
        CONSTRAINT reservation_state CHECK (state IN ('reserved', 'released', 'committed')),
        CONSTRAINT reservation_generation CHECK (generation >= 0),
        CONSTRAINT reservation_status CHECK (
            (state <> 'committed' AND status IS NULL) OR
            (state = 'committed' AND status IS NOT NULL AND status IN {terminal}))
    """,
    )
    upload = "EXISTS (SELECT 1 FROM e7_upload u WHERE u.org = {0}.org AND u.id = {0}.upload_id)"
    db.forbid("reservation", "reservation_upload", "NOT " + upload.format("NEW"), event="INSERT")
    db.forbid(
        "reservation",
        "reservation_step",
        "NEW.state <> 'reserved' OR NEW.generation <> 0",
        event="INSERT",
    )
    db.forbid(
        "reservation",
        "reservation_step",
        """
        OLD.state = 'committed' OR NEW.org <> OLD.org OR NEW.upload_id <> OLD.upload_id OR
        NEW.generation NOT IN (OLD.generation, OLD.generation + 1) OR
        (NEW.generation = OLD.generation AND (NEW.claim <> OLD.claim OR
            (OLD.state = 'released' AND NEW.state <> 'released'))) OR
        (NEW.generation > OLD.generation AND NEW.state <> 'reserved')
    """,
    )
    db.forbid("reservation", "reservation_kept", upload.format("OLD"), event="DELETE")


def _connections(db: Connection) -> None:
    db.table(
        "connection",
        f"""
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, agent_id TEXT NOT NULL,
        endpoint TEXT, token TEXT, token_set_by TEXT, token_set_at TEXT,
        CONSTRAINT connection_org CHECK ({db.org_id()}),
        CONSTRAINT connection_token CHECK (
            (token IS NULL AND token_set_by IS NULL AND token_set_at IS NULL) OR
            (token IS NOT NULL AND endpoint IS NOT NULL AND token_set_by IS NOT NULL
             AND token_set_at IS NOT NULL)),
        CONSTRAINT connection_envelope CHECK (token IS NULL OR ({db.envelope("token")}))
    """,
    )
    # A token is sealed for its row, its organization and its agent, and for one endpoint.
    db.forbid(
        "connection",
        "connection_owner",
        "NEW.id <> OLD.id OR NEW.org <> OLD.org OR NEW.agent_id <> OLD.agent_id",
    )
    db.forbid(
        "connection",
        "connection_moved",
        "NEW.token = OLD.token AND NEW.endpoint IS DISTINCT FROM OLD.endpoint",
    )


def _chain_and_log(db: Connection) -> None:
    kinds = sorted({*DECISION_KINDS, *ADMINISTRATIVE_KINDS, *PERSON_KINDS, *DEPLOYMENT_KINDS})
    db.table(
        "event",
        f"""
        seq BIGINT PRIMARY KEY NOT NULL, subject TEXT NOT NULL, event TEXT NOT NULL,
        prev_hash TEXT NOT NULL, hash TEXT NOT NULL, writer INTEGER NOT NULL,
        CONSTRAINT event_kind CHECK (event IN {choices(kinds)}),
        CONSTRAINT event_predecessor CHECK ({db.hexed("prev_hash", 64)}),
        CONSTRAINT event_hash CHECK ({db.hexed("hash", 64)}),
        CONSTRAINT event_writer CHECK (writer = {ENGINE_SCHEMA.version})
    """,
    )
    # A public statement, and the private records older writers kept under the same names.
    db.table(
        "publication",
        f"""
        seq BIGINT PRIMARY KEY NOT NULL, subject TEXT NOT NULL, event TEXT NOT NULL,
        writer INTEGER,
        CONSTRAINT publication_kind CHECK (event IN {choices(sorted(registry.REGISTRY_EVENTS))})
    """,
    )
    for table in ("event", "publication"):
        for change in ("UPDATE", "DELETE"):
            db.forbid(table, f"{table}_final", "TRUE", event=change)
    fence_publications(db)
    # Leaf 0 is the bridge. Every other leaf is an event's or a key's introduction.
    absent = "org IS NULL AND org_prev IS NULL AND org_n IS NULL AND nonce IS NULL"
    db.table(
        "leaf",
        f"""
        leaf BIGINT PRIMARY KEY NOT NULL, seq BIGINT, org TEXT, org_prev BIGINT, org_n BIGINT,
        nonce BLOB, introduction TEXT,
        CONSTRAINT leaf_shape CHECK (
            (leaf = 0 AND seq IS NOT NULL AND seq >= 0 AND introduction IS NULL AND {absent}) OR
            (leaf > 0 AND seq IS NOT NULL AND seq > 0 AND introduction IS NULL
             AND org IS NOT NULL AND org_prev IS NOT NULL AND org_prev >= 0 AND org_prev < leaf
             AND org_n IS NOT NULL AND org_n >= 0
             AND nonce IS NOT NULL AND length(nonce) = {log_format.NONCE_BYTES}) OR
            (leaf > 0 AND seq IS NULL AND introduction IS NOT NULL AND introduction <> ''
             AND {absent}))
    """,
    )
    for change in ("UPDATE", "DELETE"):
        db.forbid("leaf", "leaf_final", "TRUE", event=change)
    db.table(
        "tile",
        f"""
        level INTEGER NOT NULL, idx BIGINT NOT NULL, width INTEGER NOT NULL, hashes BLOB NOT NULL,
        PRIMARY KEY (level, idx),
        CONSTRAINT tile_place CHECK (level BETWEEN 0 AND 7 AND idx >= 0),
        CONSTRAINT tile_width CHECK (width BETWEEN 1 AND {log_format.TILE_WIDTH}),
        CONSTRAINT tile_hashes CHECK (length(hashes) = width * {log_format.HASH_BYTES})
    """,
    )
    # Hashes that start with the old ones are no shorter, and `tile_hashes` ties the width to them.
    db.forbid(
        "tile",
        "tile_step",
        """
        NEW.level <> OLD.level OR NEW.idx <> OLD.idx OR
        substr(NEW.hashes, 1, length(OLD.hashes)) <> OLD.hashes
    """,
    )
    db.forbid("tile", "tile_step", "TRUE", event="DELETE")


def fence_publications(db: Connection) -> None:
    """A new row names the registry's own writer, so it cannot leave it out and repeat a public
    statement beside the first. The registry's fence says the same of its chain."""
    wrong = f"NEW.writer IS DISTINCT FROM {registry.REGISTRY_SCHEMA.version}"
    db.forbid("publication", "publication_writer", wrong, event="INSERT")


def _protected(db: Connection) -> None:
    purposes = choices(get_args(phi.Sealed))
    db.table(
        "epoch",
        f"""
        org TEXT NOT NULL, purpose TEXT NOT NULL, key_id TEXT NOT NULL, state TEXT NOT NULL,
        PRIMARY KEY (org, purpose, key_id),
        CONSTRAINT epoch_org CHECK ({db.org_id()}),
        CONSTRAINT epoch_purpose CHECK (purpose IN {purposes}),
        CONSTRAINT epoch_key CHECK ({db.hexed("key_id", 16)}),
        CONSTRAINT epoch_state CHECK (state IN ('provisioned', 'active', 'retired'))
    """,
    )
    db.forbid(
        "epoch",
        "epoch_step",
        """
        (OLD.state = 'retired' AND NEW.state <> 'retired') OR
        (OLD.state = 'active' AND NEW.state = 'provisioned')
    """,
    )
    # Values may have left a retired epoch, so no foreign key keeps it from being made again.
    db.retain_id("epoch", "org", "purpose", "key_id")
    db.table(
        "value",
        f"""
        id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, purpose TEXT NOT NULL,
        key_id TEXT NOT NULL, sealed TEXT, erased_at TEXT, erased_by TEXT,
        CONSTRAINT value_purpose CHECK (purpose IN {purposes}),
        CONSTRAINT value_body CHECK (
            (sealed IS NOT NULL AND erased_at IS NULL AND erased_by IS NULL) OR
            (sealed IS NULL AND erased_at IS NOT NULL AND erased_by IS NOT NULL)),
        CONSTRAINT value_envelope CHECK (sealed IS NULL OR ({db.envelope("sealed")})),
        CONSTRAINT value_key CHECK (sealed IS NULL OR substr(sealed, 1, 3) <> 'v2:' OR
            substr(sealed, 4, 16) = key_id),
        CONSTRAINT fk_value_epoch FOREIGN KEY (org, purpose, key_id)
            REFERENCES e7_epoch (org, purpose, key_id)
    """,
    )
    db.forbid(
        "value", "value_owner", "NEW.org <> OLD.org OR NEW.purpose <> OLD.purpose", when="BEFORE"
    )
    db.forbid("value", "value_erased", "OLD.erased_at IS NOT NULL")
    # A retired epoch still opens and erases what it sealed. It seals nothing more. This reads
    # another table, so a concurrent switch also needs a lock on the epoch (not tried here).
    sealing = """
        NEW.sealed IS NOT NULL AND EXISTS (
            SELECT 1 FROM e7_epoch k WHERE k.org = NEW.org AND k.purpose = NEW.purpose
            AND k.key_id = NEW.key_id AND k.state <> 'active')
    """
    db.forbid("value", "value_epoch", sealing, event="INSERT")
    db.forbid("value", "value_epoch", f"NEW.sealed IS DISTINCT FROM OLD.sealed AND {sealing}")


def create(db: Connection) -> None:
    _decisions(db)
    _grading(db)
    _jobs_and_usage(db)
    _keys(db)
    _versions(db)
    _stops(db)
    _identity(db)
    _promotions(db)
    _publishers(db)
    _site_evidence(db)
    _uploads(db)
    _connections(db)
    _chain_and_log(db)
    _protected(db)
    for rule, (table, columns, rows) in UNIQUE.items():
        db.execute(f"CREATE UNIQUE INDEX {rule} ON e7_{table} ({columns}) WHERE {rows}")
    for table in ("round", "item", "job", *KEPT):
        db.retain_id(table)
    db.retain_id("claim", "namespace")
    for table in ("publisher_key", "revocation", "report", "correction"):
        for change in ("UPDATE", "DELETE"):
            # Before the row's foreign keys, whose turn differs between the two databases.
            db.forbid(table, f"{table}_final", "TRUE", event=change, when="BEFORE")
