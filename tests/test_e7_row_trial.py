# SPDX-License-Identifier: Apache-2.0
"""ADR-0041 trial B, row rules only. Exercise ordinary SQL past any store validation."""

from __future__ import annotations

import base64
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, get_args

import psycopg
import pytest

from mendari import Agent, log_format
from mendari.core import (
    accounts,
    agent_store,
    idempotency,
    phi,
    upload_lease,
    workflow_runs,
    written,
)
from mendari.core.audit import (
    ENGINE_SCHEMA,
    GENESIS,
    MACHINE_ROLES,
    Rating,
    _feedback,
    _usage,
    _verify,
)
from mendari.core.policy import apply_policy
from mendari.core.spec import Outcome, Priority
from mendari.errors import MendariError
from mendari.evals import store_jobs
from mendari.hub import publications, registry
from mendari.providers.base import Metered
from tests.support import e7_row_trial as trial
from tests.test_policy import SCREENED, routine

Row = dict[str, Any]
Statement = tuple[str, tuple[Any, ...]]
ORG = "clinic-a"
AGENT = "clinic-a/inbox-router"
A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
NOW = "2026-11-04T09:30:06.000+00:00"


def insert(table: str, row: Row) -> Statement:
    marks = ", ".join("?" for _ in row)
    return f"INSERT INTO e7_{table} ({', '.join(row)}) VALUES ({marks})", tuple(row.values())


def refusal(error: Exception, rule: str) -> None:
    """Check the specific invariant, including failures before CHECK evaluation."""
    assert isinstance(error, sqlite3.IntegrityError | psycopg.Error)
    if rule in trial.UNIQUE:
        table, columns, _ = trial.UNIQUE[rule]
        if isinstance(error, sqlite3.IntegrityError):
            named = ", ".join(f"e7_{table}.{column}" for column in columns.split(", "))
            assert error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE
            assert str(error) == f"UNIQUE constraint failed: {named}"
        else:
            assert error.sqlstate == "23505" and error.diag.constraint_name == rule
        return
    if isinstance(error, sqlite3.IntegrityError):
        if rule.startswith("null "):
            assert error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_NOTNULL
            assert str(error).endswith("." + rule.split()[1])
        elif rule == "datatype":
            assert error.sqlite_errorcode == 3091  # SQLITE_CONSTRAINT_DATATYPE
        elif rule == "duplicate_version":
            assert error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY
        elif rule.startswith("fk_"):
            assert error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY
        elif error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_TRIGGER:
            assert str(error) == rule
        else:
            assert error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_CHECK
            assert str(error) == f"CHECK constraint failed: {rule}"
    elif rule.startswith("null "):
        assert error.sqlstate == "23502" and error.diag.column_name == rule.split()[1]
    elif rule == "datatype":
        assert error.sqlstate == "22P02"
    elif rule == "duplicate_version":
        assert error.sqlstate == "23505" and error.diag.constraint_name == "e7_version_pkey"
    else:
        assert error.sqlstate == ("23503" if rule.startswith("fk_") else "23514")
        assert error.diag.constraint_name == rule


@dataclass
class Examples:
    db: trial.Connection
    observer: trial.Connection

    def frozen(self, table: str, *, hub: bool = False) -> list[Row]:
        """Small synthetic reference rows from test_store_rows and test_registry_rows."""
        backend = "postgres" if self.db.pg else "sqlite"
        path = f"registry_rows/{backend}.json" if hub else f"store_rows/reviewed-{backend}.json"
        data = json.loads((Path(__file__).parent / "fixtures" / path).read_text(encoding="utf-8"))
        return [json.loads(raw) for raw in data[table]]

    def rows(self, table: str) -> list[tuple[Any, ...]]:
        return sorted(self.observer.execute(f"SELECT * FROM e7_{table}").fetchall(), key=repr)

    def reject(
        self,
        table: str,
        rule: str,
        sql: str,
        params: tuple[Any, ...] = (),
        *,
        stage: Statement | None = None,
    ) -> None:
        before = self.rows(table)
        for _ in range(2):
            self.db.execute("BEGIN")
            try:
                if stage is not None:
                    assert self.db.execute(*stage).rowcount == 1
                with pytest.raises(
                    (
                        sqlite3.IntegrityError,
                        psycopg.IntegrityError,
                        psycopg.errors.InvalidTextRepresentation,
                    )
                ) as caught:
                    self.db.execute(sql, params)
                refusal(caught.value, rule)
            finally:
                self.db.execute("ROLLBACK")
            assert self.rows(table) == before

    def retained(self, table: str, rule: str, previous: Row, key: str = "id") -> None:
        """A lifecycle needs a stable identity, even when its old values still fit the table."""
        self.reject(table, rule, f"DELETE FROM e7_{table} WHERE {key} = ?", (previous[key],))
        self.reject(
            table,
            rule,
            f"UPDATE e7_{table} SET {key} = ? WHERE {key} = ?",
            ("replacement", previous[key]),
        )
        if not self.db.pg:
            sql, params = insert(table, previous)
            self.reject(table, rule, sql.replace("INSERT", "INSERT OR REPLACE"), params)

    def fixed(self, table: str, rule: str, row: Row, changes: Row, key: str = "id") -> None:
        """Each column of `changes` alone, on a live row, so no other clause can refuse it."""
        for field, value in changes.items():
            sql = f"UPDATE e7_{table} SET {field} = ? WHERE {key} = ?"
            self.reject(table, rule, sql, (value, row[key]))

    def example(
        self,
        table: str,
        good: Row,
        *faults: tuple[str, Row],
        key: str = "id",
        changed: str | None = None,
    ) -> None:
        """Break a new row and a previously good one. Roll back the staged insert too.

        `changed` is the rule that refuses every such update, where no later version of a
        row is legal and the fault itself is only ever an insert's."""
        trial.finite(good)
        if table == "decision":
            assert workflow_runs.DECISION_ID.fullmatch(good["id"])
            assert accounts.is_org_id(good["org"])
            Outcome(good["outcome"])
            Priority(good["priority"])
        seed = insert(table, good)
        for rule, patch in faults:
            self.reject(table, rule, *insert(table, good | patch))
            change = ", ".join(f"{field} = ?" for field in patch)
            self.reject(
                table,
                changed or rule,
                f"UPDATE e7_{table} SET {change} WHERE {key} = ?",
                (*patch.values(), good[key]),
                stage=seed,
            )
        assert self.db.execute(*seed).rowcount == 1
        assert self.observer.execute(
            f"SELECT {', '.join(good)} FROM e7_{table} WHERE {key} = ?", (good[key],)
        ).fetchall() == [tuple(good.values())]

    def write(self, sql: str, params: tuple[Any, ...], table: str, expected: Row) -> None:
        """A legal write on the writer the refusals used, read back by the observer."""
        assert self.db.execute(sql, params).rowcount == 1
        where = " AND ".join(f"{field} IS NOT DISTINCT FROM ?" for field in expected)
        found = self.observer.execute(
            f"SELECT count(*) FROM e7_{table} WHERE {where}", tuple(expected.values())
        )
        assert found.fetchone() == (1,)


@pytest.fixture
def cases(db_target: str) -> Iterator[Examples]:
    with closing(trial.Connection(db_target)) as db, closing(trial.Connection(db_target)) as reader:
        trial.create(db)
        yield Examples(db, reader)


def decision(**fields: Any) -> Row:
    return {
        "id": A,
        "org": ORG,
        "agent_id": AGENT,
        "agent_version": "1.0.0",
        "seq": 1,
        "run_id": A,
        "shadow": 0,
        "outcome": "AUTO",
        "priority": "routine",
        "confidence": 1.0,
        "latency_ms": 0.0,
        "cost_usd": None,
        "refused": 0,
        "provider_errors": 0,
        "recommendation": "front_desk",
        "review_status": "not_required",
        "final_label": None,
        "human_override": None,
        "reviewer": None,
        "resolved_at": None,
        "observed_label": None,
        **fields,
    }


def test_outcomes_measures_and_sql_types(cases: Examples, triage_agent: Agent) -> None:
    db = cases.db
    auto = decision(observed_label="billing")
    # The frozen inbox-router uses the triage manifest under a different id.
    result = apply_policy(triage_agent.manifest, routine("front_desk", 1.0), {}, variants=SCREENED)
    assert (result.outcome, result.recommendation, result.priority) == (
        auto["outcome"],
        auto["recommendation"],
        auto["priority"],
    )
    assert _verify._settled_as_chained(auto, False, "billing")
    cases.example(
        "decision",
        auto,
        ("null id", {"id": None}),
        ("decision_id", {"id": ""}),
        ("decision_id", {"id": A + "0"}),
        ("decision_id", {"id": "é" * 36}),
        ("decision_id", {"id": A.replace("-4", "-1")}),
        ("decision_id", {"id": A.upper()}),
        ("null org", {"org": None}),
        ("decision_org", {"org": " "}),
        ("decision_org", {"org": "a/b"}),
        ("decision_org", {"org": "a" * 64}),
        ("shadow", {"shadow": -1}),
        ("outcome", {"outcome": "AUTOMATIC"}),
        ("null outcome", {"outcome": None}),
        ("priority", {"priority": "high"}),
        ("null priority", {"priority": None}),
        ("recommendation", {"recommendation": None}),
        (
            "review_state",
            dict(
                review_status="resolved",
                final_label="front_desk",
                human_override=0,
                reviewer="bea",
                resolved_at=NOW,
            ),
        ),
        ("resolution", {"final_label": "billing"}),
        ("confidence", {"confidence": -0.01}),
        ("confidence", {"confidence": 1.01}),
        ("confidence", {"confidence": float("inf")}),
        ("latency", {"latency_ms": -0.1}),
        ("latency", {"latency_ms": float("inf")}),
        ("latency" if db.pg else "null latency_ms", {"latency_ms": float("nan")}),
        ("datatype", {"latency_ms": "slow"}),
        ("datatype", {"provider_errors": "1.5"}),
        ("provider_errors", {"provider_errors": -1}),
        ("refused", {"refused": 2}),
        ("decision_cost", {"cost_usd": -1.0}),
    )
    cases.reject("decision", "decision_owner", "UPDATE e7_decision SET org = 'clinic-b'")
    cases.reject("decision", "decision_result", "UPDATE e7_decision SET outcome = 'BLOCK'")
    if db.pg:
        cases.reject(
            "decision", "confidence", "UPDATE e7_decision SET confidence = ?", (float("nan"),)
        )
        # PostgreSQL rounds a numeric expression assigned to an integer column.
        db.execute("UPDATE e7_decision SET provider_errors = 1.5")
        assert cases.observer.execute("SELECT provider_errors FROM e7_decision").fetchone() == (2,)
    else:
        cases.reject("decision", "datatype", "UPDATE e7_decision SET id = ?", (A.encode(),))
        cases.reject("decision", "datatype", "UPDATE e7_decision SET provider_errors = 1.5")
        # SQLite binds NaN as NULL. A nullable REAL cannot refuse it at this boundary.
        db.execute("UPDATE e7_decision SET confidence = ?", (float("nan"),))
        assert cases.observer.execute("SELECT confidence FROM e7_decision").fetchone() == (None,)
    db.execute("UPDATE e7_decision SET provider_errors = ?, confidence = 0", ("2",))
    assert cases.observer.execute(
        "SELECT provider_errors, confidence FROM e7_decision"
    ).fetchone() == (2, 0.0)
    blocked = decision(
        id=B,
        run_id=B,
        seq=2,
        outcome="BLOCK",
        priority="stat",
        refused=1,
        recommendation=None,
        confidence=None,
    )
    assert _verify._settled_as_chained(blocked, False, None)
    cases.example("decision", blocked, ("review_state", {"review_status": "pending"}))


def test_review_resolution_and_downstream_correction(cases: Examples) -> None:
    reviewed = cases.frozen("decisions")
    abstained = next(r for r in reviewed if r["outcome"] == Outcome.ABSTAIN)
    corrected = next(r for r in reviewed if r["outcome"] == Outcome.HUMAN_REVIEW)
    for seq, row in enumerate((abstained, corrected), 1):
        data = {k: row[k] for k in decision() if k in row}
        settled = decision(
            **data, run_id=row["id"], shadow=int(row["held_from"] is not None), seq=seq
        )
        label = settled["final_label"]
        override = None if row["recommendation"] is None else label != row["recommendation"]
        assert _verify._review_as_chained(settled, (label, override, row["reviewer"]))
        cases.example(
            "decision",
            settled,
            ("resolution", {"final_label": None}),
            ("resolution", {"reviewer": " "}),
            ("resolution", {"reviewer": None}),
            ("resolution", {"resolved_at": None}),
            ("resolution", {"human_override": 0}),
            ("resolution", {"human_override": 1 if override is None else None}),
        )
    pending = decision(
        seq=3,
        outcome="HUMAN_REVIEW",
        priority="urgent",
        review_status="pending",
        recommendation="billing",
    )
    assert _verify._settled_as_chained(pending, False, None)
    cases.example(
        "decision",
        pending,
        ("review_state", {"review_status": "not_required"}),
        ("review_state", {"review_status": "waiting"}),
        ("null review_status", {"review_status": None}),
        ("pending_observation", {"observed_label": "billing"}),
        ("resolution", {"reviewer": "bea"}),
        ("resolution", {"resolved_at": NOW}),
        ("resolution", {"human_override": 0}),
        ("resolution", {"final_label": "billing"}),
    )
    db = cases.db
    db.execute(
        "UPDATE e7_decision SET review_status = 'resolved', final_label = 'billing', "
        "human_override = 0, reviewer = 'bea', resolved_at = ? WHERE id = ?",
        (NOW, A),
    )
    cases.reject(
        "decision", "review_final", "UPDATE e7_decision SET reviewer = 'ada' WHERE id = ?", (A,)
    )
    cases.reject(
        "decision",
        "review_final",
        "UPDATE e7_decision SET final_label = 'front_desk', human_override = 1 WHERE id = ?",
        (A,),
    )
    cases.reject(
        "decision",
        "review_final",
        "UPDATE e7_decision SET review_status = 'pending', "
        "final_label = NULL, human_override = NULL, reviewer = NULL, resolved_at = NULL "
        "WHERE id = ?",
        (A,),
    )
    for outcome in ("billing", "front_desk"):
        db.execute("UPDATE e7_decision SET observed_label = ? WHERE id = ?", (outcome, A))
        assert cases.observer.execute(
            "SELECT final_label, human_override, reviewer, resolved_at, observed_label "
            "FROM e7_decision WHERE id = ?",
            (A,),
        ).fetchone() == ("billing", 0, "bea", NOW, outcome)
    waiting = decision(
        seq=4,
        id=B,
        run_id=B,
        outcome="ABSTAIN",
        priority="asap",
        review_status="pending",
        recommendation=None,
        confidence=None,
    )
    cases.example("decision", waiting, ("recommendation", {"recommendation": "billing"}))
    # A rule may also send a decision with no primary answer to a person.
    unlabelled = pending | {
        "id": C,
        "seq": 5,
        "run_id": C,
        "recommendation": None,
        "confidence": None,
        "refused": None,
        "provider_errors": None,
    }
    cases.example("decision", unlabelled)
    db.execute(
        "UPDATE e7_decision SET review_status = 'resolved', final_label = 'billing', "
        "reviewer = 'bea', resolved_at = ? WHERE id = ?",
        (NOW, C),
    )
    assert cases.observer.execute(
        "SELECT review_status, human_override FROM e7_decision WHERE id = ?", (C,)
    ).fetchone() == ("resolved", None)


def test_feedback_has_an_owner_and_an_optional_pair(cases: Examples, triage_agent: Agent) -> None:
    auto = decision()
    cases.example("decision", auto)
    question = triage_agent.manifest.policy.primary
    scores = {k: float(k == auto["recommendation"]) for k in triage_agent.manifest.labels(question)}
    correction = _feedback._right_answer(
        {"answers": {question: {"label": auto["recommendation"], "probabilities": scores}}},
        {"question": question, "label": "billing"},
    )
    down = dict(
        id=B,
        org=ORG,
        decision_id=A,
        rating="down",
        expected_question=correction["question"],
        expected_label=correction["label"],
    )
    cases.example(
        "feedback",
        down,
        ("fk_feedback", {"org": "clinic-b"}),
        ("fk_feedback", {"decision_id": C}),
        ("null decision_id", {"decision_id": None}),
        ("expected_pair", {"expected_question": None}),
        ("expected_pair", {"expected_label": None}),
        ("expected_pair", {"rating": "up"}),
    )
    cases.example(
        "feedback", dict(id=C, org=ORG, decision_id=A, rating="up"), ("rating", {"rating": "maybe"})
    )
    assert {r[3] for r in cases.rows("feedback")} == set(get_args(Rating))


@pytest.mark.parametrize("shadow", [False, True], ids=["live", "shadow"])
def test_workflow_follows_creation_order_across_versions(
    cases: Examples, shadow: bool, triage_agent: Agent
) -> None:
    # The UUIDs sort in reverse of creation order. The root is held only in shadow mode.
    root = workflow_runs.RunRow(
        C,
        NOW,
        Outcome.HUMAN_REVIEW if shadow else Outcome.AUTO,
        "pending" if shadow else "not_required",
        "sha256:" + "a" * 64,
        (),
        Outcome.AUTO if shadow else None,
    )
    linked = workflow_runs.link(
        workflow_runs.named([C]), C, [root], digest="sha256:" + "b" * 64, shadow=shadow
    )
    assert linked.upstream[0].state == workflow_runs.SETTLED
    assert linked.upstream[0].version == workflow_runs.OTHER
    capped = apply_policy(
        triage_agent.manifest,
        routine("front_desk", 1.0),
        {},
        variants=SCREENED,
        workflow_run=workflow_runs.caps(linked),
    )
    assert capped.outcome is Outcome.HUMAN_REVIEW
    cases.example(
        "decision",
        decision(
            id=C,
            run_id=C,
            seq=7,
            shadow=int(shadow),
            outcome=root.outcome.value,
            review_status=root.review_status,
        ),
    )
    cases.example(
        "decision",
        decision(
            id=B,
            run_id=linked.id,
            seq=10,
            shadow=int(shadow),
            agent_version="2.0.0",
            outcome=capped.outcome.value,
            review_status="pending",
        ),
    )
    edge = dict(
        org=ORG,
        agent_id=AGENT,
        run_id=linked.id,
        shadow=int(shadow),
        child=B,
        child_seq=10,
        parent=linked.after[0],
        parent_seq=7,
    )
    cases.example(
        "link",
        edge,
        ("direction", {"child": C, "child_seq": 7, "parent": B, "parent_seq": 10}),
        ("direction", {"parent": B, "parent_seq": 10}),
        ("fk_parent", {"parent_seq": 6}),
        ("fk_child", {"child_seq": 11}),
        ("fk_parent", {"parent": A}),
        ("null parent", {"parent": None}),
        key="child",
    )
    # One real earlier row outside each scope, keeping the other coordinates fixed.
    for field, value in (
        ("org", "clinic-b"),
        ("agent_id", "clinic-a/other"),
        ("run_id", A),
        ("shadow", int(not shadow)),
    ):
        older = decision(
            id=A,
            run_id=C,
            seq=8,
            shadow=int(shadow),
            outcome="HUMAN_REVIEW",
            review_status="pending",
        )
        older[field] = value
        cases.example("decision", older)
        cases.reject("link", "fk_parent", *insert("link", edge | {"parent": A, "parent_seq": 8}))
        cases.db.execute("DELETE FROM e7_decision WHERE id = ?", (A,))
    cases.reject("decision", "fk_parent", "DELETE FROM e7_decision WHERE id = ?", (C,))
    cases.example(
        "decision",
        decision(
            seq=12,
            run_id=C,
            agent_version="2.0.0",
            shadow=int(shadow),
            outcome="HUMAN_REVIEW",
            review_status="pending",
        ),
    )
    cases.example(
        "link", edge | {"child": A, "child_seq": 12, "parent": B, "parent_seq": 10}, key="child"
    )


def test_grading_may_pause_while_closing_but_never_restore_a_body(cases: Examples) -> None:
    (closed,) = cases.frozen("written_rounds")
    assert closed["state"] == written.CLOSED
    round_id = closed["id"]
    opened = dict(id=round_id, org=ORG, state=written.OPEN)
    cases.example(
        "round",
        opened,
        ("round_state", {"state": "grading"}),
        ("round_report", {"closed_at": NOW}),
        ("round_report", {"report": "{}"}),
    )
    item = dict(id=A, org=ORG, round_id=round_id, round_state=written.OPEN, body="synthetic")
    cases.example(
        "item",
        item,
        ("fk_round", {"org": "clinic-b"}),
        ("fk_round", {"round_id": B}),
        ("item_body", {"erased_at": NOW}),
        ("item_body", {"body": None}),
    )
    cases.example("item", item | {"id": B})
    db = cases.db
    closing_sql = "UPDATE e7_round SET state = ?"
    finish = "UPDATE e7_round SET state = ?, closed_at = ?, report = ?"
    args = (written.CLOSED, closed["closed_at"], '{"graded":1}')
    cases.reject("round", "round_step", finish, args)
    db.execute(closing_sql, (written.CLOSING,))
    assert (
        cases.observer.execute("SELECT round_state, body FROM e7_item").fetchall()
        == [(written.CLOSING, "synthetic")] * 2
    )
    cases.reject("round", "round_step", closing_sql, (written.OPEN,))
    erase = "UPDATE e7_item SET body = NULL, erased_at = ? WHERE id = ?"
    kept = cases.rows("item")
    cases.reject("round", "closed_body", finish, args, stage=(erase, (NOW, A)))
    assert cases.rows("item") == kept
    db.execute(erase, (NOW, A))  # One item already expired before the close.
    cases.retained("item", "item_identity", item | {"round_state": written.CLOSING})
    cases.reject(
        "item",
        "erased_body",
        "UPDATE e7_item SET body = 'again', erased_at = NULL WHERE id = ?",
        (A,),
    )
    partial = cases.rows("item")
    for report in (None, "{", "[]"):
        cases.reject("round", "round_report", finish, (*args[:2], report), stage=(erase, (NOW, B)))
        assert cases.rows("item") == partial
    db.execute("BEGIN")
    db.execute(erase, (NOW, B))
    db.execute(finish, args)
    db.execute("COMMIT")
    assert (
        cases.observer.execute("SELECT round_state, body, erased_at FROM e7_item").fetchall()
        == [(written.CLOSED, None, NOW)] * 2
    )
    cases.reject(
        "round", "round_step", "UPDATE e7_round SET state='open', closed_at=NULL, report=NULL"
    )
    cases.reject(
        "item", "closed_body", *insert("item", item | {"id": C, "round_state": written.CLOSED})
    )
    cases.example("round", opened | {"id": C})
    db.execute("UPDATE e7_round SET state = ? WHERE id = ?", (written.CLOSING, C))
    cases.retained("round", "round_identity", opened | {"id": C})


def test_job_in_progress_at_total_then_terminal(cases: Examples) -> None:
    jobs = cases.frozen("store_jobs")
    queued = next(j for j in jobs if j["state"] == store_jobs.QUEUED)
    done = next(j for j in jobs if j["state"] == store_jobs.DONE)
    fields = ("id", "state", "done", "total", "report_id", "error", "finished_at")
    cases.example("job", {k: queued[k] for k in fields}, ("queued_progress", {"done": 1}))
    cases.example(
        "job",
        {k: done[k] for k in fields},
        ("job_result", {"report_id": None}),
        ("job_result", {"done": done["total"] - 1}),
        ("job_result", {"finished_at": None}),
    )
    active = dict(id=A, state=store_jobs.RUNNING, done=1, total=2)
    cases.example(
        "job",
        active,
        ("progress", {"done": -1}),
        ("progress", {"done": 3}),
        ("progress", {"total": -1}),
        ("null total", {"total": None}),
        ("null done", {"done": None}),
        ("job_state", {"state": "paused"}),
        ("job_result", {"report_id": C}),
        ("job_result", {"finished_at": NOW}),
    )
    cases.reject("job", "job_step", "UPDATE e7_job SET done = 0 WHERE id = ?", (A,))
    cases.reject("job", "job_step", "UPDATE e7_job SET total = 3 WHERE id = ?", (A,))
    db = cases.db
    db.execute("UPDATE e7_job SET state = ? WHERE id = ?", (store_jobs.RUNNING, queued["id"]))
    cases.reject(
        "job", "job_step", "UPDATE e7_job SET state = 'queued' WHERE id = ?", (queued["id"],)
    )
    db.execute("UPDATE e7_job SET done = total WHERE id = ?", (A,))
    assert cases.observer.execute(
        "SELECT state, done, total FROM e7_job WHERE id = ?", (A,)
    ).fetchone() == (store_jobs.RUNNING, 2, 2)
    db.execute(
        "UPDATE e7_job SET state = ?, report_id = ?, finished_at = ? WHERE id = ?",
        (store_jobs.DONE, C, NOW, A),
    )
    cases.retained("job", "job_identity", active)
    cases.reject(
        "job",
        "job_step",
        "UPDATE e7_job SET state = 'running', finished_at = NULL, report_id = NULL WHERE id = ?",
        (A,),
    )
    failed = active | {"id": B, "state": store_jobs.FAILED, "error": "failed", "finished_at": NOW}
    cases.example("job", failed, ("job_result", {"error": None}), ("job_result", {"report_id": C}))


def test_metered_totals_and_the_conflict_update(cases: Examples) -> None:
    metered = Metered(calls=2, priced=1, input_tokens=5, output_tokens=3, cost_usd=0.125)

    def ledger(purpose: str, batch: Metered) -> Row:
        (values,) = _usage.usage_rows(ORG, purpose, {"llm": batch})
        return dict(zip(_usage.USAGE_COLUMNS, (NOW[:10], *values), strict=True))

    cases.example(
        "usage",
        ledger("decision", metered),
        ("purpose", {"purpose": "preview"}),
        ("call_counts", {"calls": -1}),
        ("call_counts", {"priced_calls": -1}),
        ("call_counts", {"priced_calls": 3}),
        ("tokens", {"input_tokens": -1}),
        ("tokens", {"output_tokens": -1}),
        ("cost", {"cost_usd": -0.01}),
        ("cost", {"cost_usd": float("inf")}),
        ("null cost_usd", {"cost_usd": None}),
        ("datatype", {"input_tokens": "ten"}),
        key="purpose",
    )
    more = Metered(calls=1, priced=1, input_tokens=2, output_tokens=4, cost_usd=0.25)
    sql, args = insert("usage", ledger("decision", more))
    # A valid candidate hits the existing row. Only the UPDATE arm is invalid.
    cases.reject(
        "usage",
        "call_counts",
        sql + " ON CONFLICT (day, org, provider_type, purpose) "
        "DO UPDATE SET priced_calls = e7_usage.calls + 1",
        args,
    )
    cases.db.execute(sql + " " + _usage.USAGE_UPSERT.replace("usage_ledger", "e7_usage"), args)
    metered.add(more)
    assert cases.rows("usage") == [tuple(ledger("decision", metered).values())]
    (evaluation,) = cases.frozen("usage_ledger")
    cases.example("usage", {k: evaluation[k] for k in _usage.USAGE_COLUMNS}, key="purpose")


def test_generation_zero_parts_and_takeover(cases: Examples) -> None:
    # No key material. The scope and owner markers stand only for row identity.
    scope = dict(org=ORG, principal="worker", key_hash="0" * 64)
    reserved: Row = scope | dict(
        state="reserved", generation=0, claim="first", parts=2, status=None
    )
    cases.example(
        "key",
        reserved,
        ("key_state", {"state": "started"}),
        ("generation", {"generation": -1}),
        ("null generation", {"generation": None}),
        ("parts", {"parts": -1}),
        ("null parts", {"parts": None}),
        ("result_status", {"state": "committed"}),
        key="key_hash",
    )
    part = scope | dict(parts=2, part=0, id=A, state="reserved")
    cases.example(
        "part",
        part,
        ("ordinal", {"part": -1}),
        ("ordinal", {"part": 2}),
        ("null part", {"part": None}),
        ("fk_key", {"parts": 3}),
        ("fk_key", {"principal": "other"}),
        ("fk_key", {"org": "clinic-b"}),
        ("fk_key", {"key_hash": "1" * 64}),
        ("part_state", {"state": "partial"}),
    )
    cases.example("part", part | {"part": 1, "id": B})
    db = cases.db
    db.execute("UPDATE e7_part SET state = 'committed' WHERE part = 0")
    db.execute("UPDATE e7_key SET state = 'partial'")
    partial = cases.observer.execute(f"SELECT {', '.join(reserved)} FROM e7_key").fetchone()
    stored: Row = dict(zip(reserved, partial, strict=True))
    row = idempotency.KeyRow(
        **stored,
        fingerprint="1" * 64,
        route="synthetic",
        ids=(A, B),
        result_kind="decisions",
        lease_until=5,
        created_at=1,
        expires_at=10,
        now=5,
        part_rows={
            n: (value, state) for n, value, state in db.execute("SELECT part,id,state FROM e7_part")
        },
    )
    assert row.state == "partial" and not row.live and row.uncommitted_parts() == {1: B}
    db.execute("UPDATE e7_key SET generation = generation + 1, claim = 'next', state = 'reserved'")
    cases.reject("key", "key_step", "UPDATE e7_key SET generation = 0")
    settle = (
        "UPDATE e7_key SET state = 'committed', status = 200 WHERE org = ? AND principal = ? "
        "AND key_hash = ? AND generation = ? AND claim = ? AND state = 'reserved'"
    )
    for generation, owner in ((0, "first"), (1, "first"), (0, "next")):
        assert db.execute(settle, (*scope.values(), generation, owner)).rowcount == 0
    db.execute("BEGIN")
    assert db.execute(settle, (*scope.values(), 1, "next")).rowcount == 1
    assert db.execute("UPDATE e7_part SET state='committed' WHERE part=1").rowcount == 1
    db.execute("COMMIT")
    assert cases.observer.execute("SELECT generation, state, status FROM e7_key").fetchone() == (
        1,
        "committed",
        200,
    )
    assert cases.observer.execute(
        "SELECT count(*) FROM e7_part WHERE state='committed'"
    ).fetchone() == (2,)
    cases.reject("key", "key_step", "UPDATE e7_key SET state='reserved', status=NULL")
    for n, state in ((0, "reserved"), (1, "released")):
        other = reserved | {"parts": n, "state": state, "key_hash": str(n + 1) * 64}
        cases.example("key", other, key="key_hash")
        stray = part | {"key_hash": other["key_hash"], "parts": n}
        cases.reject("part", "ordinal", *insert("part", stray))
    db.execute(
        "UPDATE e7_key SET generation = 1, claim = 'new', state = 'reserved' "
        "WHERE state = 'released'"
    )
    assert cases.observer.execute(
        "SELECT state, generation FROM e7_key WHERE parts = 1"
    ).fetchone() == ("reserved", 1)


def test_registry_private_transitions_allow_recall_then_deletion(cases: Examples) -> None:
    versions = cases.frozen("hub_versions", hub=True)
    (deleted,) = cases.frozen("hub_deletions", hub=True)
    key = {k: deleted[k] for k in ("namespace", "name", "version")}
    for rows in (versions, cases.frozen("hub_yanks", hub=True)):
        assert any(all(r[k] == v for k, v in key.items()) for r in rows)
    submitted, recalled, removed = "agent.submitted", "agent.recalled", "agent.deleted"
    agent = f"{key['namespace']}/{key['name']}"
    subject = f"{agent}@{key['version']}"
    for kind in (submitted, recalled, removed):
        assert kind in registry.REGISTRY_EVENTS
        publications.check_event(kind, subject, {"agent": agent, "version": key["version"]}, key)
    cases.example(
        "version",
        key | {"last_event": submitted},
        ("version_event", {"last_event": "agent.published"}),
        key="version",
    )
    step = "UPDATE e7_version SET last_event = ? WHERE version = ?"
    version = key["version"]
    db = cases.db
    cases.reject(
        "version",
        "version_step",
        "UPDATE e7_version SET version = '1.0.4', last_event = 'agent.recalled'",
    )
    cases.reject(
        "version",
        "version_step",
        *insert("version", key | {"version": "1.0.5", "last_event": recalled}),
    )
    db.execute(step, (recalled, version))
    assert cases.rows("version") == [(*key.values(), recalled)]
    for kind in (submitted, recalled):
        cases.reject("version", "version_step", step, (kind, version))
    db.execute(step, (removed, version))
    for kind in (recalled, removed, submitted):
        cases.reject("version", "version_step", step, (kind, version))
    sql, args = insert("version", key | {"last_event": submitted})
    cases.reject("version", "duplicate_version", sql, args)
    cases.reject(
        "version",
        "version_step",
        sql + " ON CONFLICT (namespace, name, version) "
        "DO UPDATE SET last_event = excluded.last_event",
        args,
    )
    cases.reject("version", "version_step", "DELETE FROM e7_version")
    if not db.pg:
        cases.reject("version", "version_step", sql.replace("INSERT", "INSERT OR REPLACE"), args)
    # A second version can be deleted directly without first being recalled.
    publications.require_version(key["namespace"], key["name"], "1.0.4")
    cases.example("version", key | {"version": "1.0.4", "last_event": submitted}, key="version")
    db.execute(step, (removed, "1.0.4"))
    assert [r[3] for r in cases.rows("version")] == [removed, removed]


DIGEST = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
MALFORMED = ("", "a" * 64, "sha256:" + "a" * 63, "sha256:" + "A" * 64, "sha256:" + "g" * 64)


def test_a_number_is_checked_before_it_is_bound(cases: Examples) -> None:
    for upload in (A, B):
        cases.db.execute(*insert("upload", {"id": upload, "org": ORG}))
    reserved = dict(org=ORG, upload_id=A, state="reserved", generation=0, claim="first")
    for number in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="status is not a finite number"):
            trial.finite(reserved | {"status": number})
        assert cases.rows("reservation") == []
    unchecked = insert("reservation", reserved | {"upload_id": B, "status": float("nan")})
    if cases.db.pg:
        with pytest.raises(psycopg.errors.NumericValueOutOfRange):
            cases.db.execute(*unchecked)
        assert cases.rows("reservation") == []
    else:  # even an integer column takes NaN, as no value at all
        cases.db.execute(*unchecked)
        assert cases.rows("reservation") == [(ORG, B, "reserved", 0, "first", None)]
    cases.example("reservation", reserved, key="upload_id")


def test_holds_and_risk_approvals(cases: Examples) -> None:
    hold: Row = dict(
        id=A,
        scope="organization",
        org=ORG,
        agent_id=AGENT,
        agent_digest=DIGEST,
        lifted_by=None,
        lifted_at=None,
    )
    cases.example(
        "hold",
        hold,
        ("hold_agent", {"agent_id": None}),
        *(("hold_digest", {"agent_digest": digest}) for digest in MALFORMED),
        ("hold_lift", {"lifted_by": "ada"}),
        ("hold_lift", {"lifted_at": NOW}),
        ("hold_org", {"org": " "}),
        ("hold_org", {"org": "a/b"}),
        # An organization's hold never loses its owner, and never becomes everyone's.
        ("hold_scope", {"org": None}),
        ("hold_scope", {"scope": "deployment"}),
        ("hold_scope", {"scope": "everyone"}),
        ("null scope", {"scope": None}),
    )
    # The deployment's hold is the one row with no organization, and it says which it is.
    everyone = hold | dict(id=B, scope="deployment", org=None, agent_id=None, agent_digest=None)
    cases.example(
        "hold",
        everyone,
        ("hold_scope", {"org": ORG}),
        ("hold_scope", {"scope": "organization"}),
        ("hold_agent", {"agent_digest": DIGEST}),
    )
    cases.example("hold", everyone | {"id": C, "agent_id": AGENT})
    for change in ({"scope": "organization", "org": ORG}, {"agent_id": AGENT}):
        fields = ", ".join(f"{field} = ?" for field in change)
        cases.reject(
            "hold",
            "hold_step",
            f"UPDATE e7_hold SET {fields} WHERE id = ?",
            (*change.values(), B),
        )
    cases.fixed(
        "hold",
        "hold_step",
        hold,
        {"org": "clinic-b", "agent_id": "clinic-a/other", "agent_digest": OTHER},
    )
    cases.fixed("hold", "hold_step", hold, {"agent_digest": None})
    cases.retained("hold", "hold_identity", everyone)
    lift = "UPDATE e7_hold SET lifted_by = ?, lifted_at = ? WHERE id = ?"
    lifted = {"lifted_by": "ada", "lifted_at": NOW}
    cases.write(lift, ("ada", NOW, A), "hold", hold | lifted)
    cases.reject("hold", "hold_step", lift, (None, None, A))
    cases.reject("hold", "hold_step", lift, ("bea", NOW, A))
    cases.write(lift, ("ada", NOW, B), "hold", everyone | lifted)

    approval = dict(id=A, org=ORG, agent_id=AGENT, agent_digest=DIGEST, risk_level=2)
    cases.example(
        "approval",
        approval,
        *(("approval_risk", {"risk_level": level}) for level in (-1, 0, 1, 4, 5)),
        ("null risk_level", {"risk_level": None}),
        ("datatype", {"risk_level": "high"}),
        ("approval_digest", {"agent_digest": "a" * 64}),
        ("null agent_digest", {"agent_digest": None}),
        ("approval_revocation", {"revoked_at": NOW}),
        ("approval_revocation", {"revoked_by": "ada"}),
        ("approval_org", {"org": ""}),
        ("null org", {"org": None}),
    )
    cases.example("approval", approval | {"id": B, "risk_level": 3})
    terms: Row = dict(org="clinic-b", agent_id="clinic-a/other", agent_digest=OTHER, risk_level=3)
    cases.fixed("approval", "approval_step", approval, terms)
    cases.retained("approval", "approval_identity", approval)
    revoke = "UPDATE e7_approval SET revoked_at = ?, revoked_by = ? WHERE id = ?"
    cases.write(revoke, (NOW, "ada", A), "approval", approval | {"revoked_by": "ada"})
    cases.reject("approval", "approval_step", revoke, (None, None, A))
    cases.write(revoke, (NOW, "ada", B), "approval", {"id": B, "revoked_at": NOW})


def test_invitations_memberships_and_machines(cases: Examples) -> None:
    first, second = (
        accounts.person_id("https://idp.example.org", subject) for subject in ("ann", "ben")
    )
    invitation = dict(id=A, org=ORG, email="ann@example.org")
    both = dict(accepted_at=NOW, accepted_by=first, revoked_at=NOW, revoked_by="ada")
    cases.example(
        "invitation",
        invitation,
        ("invitation_accept", {"accepted_at": NOW}),
        ("invitation_accept", {"accepted_by": first}),
        ("invitation_revoke", {"revoked_at": NOW}),
        ("invitation_revoke", {"revoked_by": "ada"}),
        ("invitation_end", both),
        ("invitation_org", {"org": "Clinic"}),
        ("null org", {"org": None}),
    )
    cases.example("invitation", invitation | {"id": B})
    accept = "UPDATE e7_invitation SET accepted_at = ?, accepted_by = ? WHERE id = ?"
    revoke = "UPDATE e7_invitation SET revoked_at = ?, revoked_by = ? WHERE id = ?"
    sent: Row = {"org": "clinic-b", "email": "ben@example.org"}
    cases.fixed("invitation", "invitation_step", invitation, sent)
    cases.write(accept, (NOW, first, A), "invitation", {"id": A, "accepted_by": first})
    cases.reject("invitation", "invitation_end", revoke, (NOW, "ada", A))
    cases.reject("invitation", "invitation_step", accept, (None, None, A))
    cases.write(revoke, (NOW, "ada", B), "invitation", {"id": B, "revoked_by": "ada"})
    cases.reject("invitation", "invitation_end", accept, (NOW, first, B))
    cases.reject("invitation", "invitation_step", revoke, (None, None, B))
    cases.reject("invitation", "invitation_step", revoke, (NOW, "bea", B))
    cases.retained("invitation", "invitation_identity", invitation)

    fields = ("id", "org", "user_id", "pending_email", "removed_at", "removed_by")
    frozen = [{k: row[k] for k in fields} for row in cases.frozen("memberships")]
    assert {row["removed_at"] is None for row in frozen} == {True, False}
    for member in frozen:
        in_force = member["removed_at"] is None
        cases.example(
            "membership",
            member,
            *((("membership_member", {"user_id": None}),) if in_force else ()),
            *((("membership_member", {"pending_email": "ann@example.org"}),) if in_force else ()),
            ("membership_removal", {"removed_by": None if member["removed_by"] else "ada"}),
            ("membership_org", {"org": "a"}),
        )
    pending: Row = dict(
        id=A, org=ORG, user_id=None, pending_email="ann@example.org", removed_at=None
    )
    taken = next(row["user_id"] for row in frozen if row["removed_at"] is None)
    cases.example(
        "membership",
        pending,
        ("membership_member", {"pending_email": None}),
        ("membership_member", {"user_id": first}),
        # Bound on sign-in to a person who is already a member.
        ("one_member", {"user_id": taken, "pending_email": None}),
    )
    other = pending | {"id": B, "pending_email": "ben@example.org"}
    cases.example("membership", other, ("one_pending", {"pending_email": "ann@example.org"}))
    cases.example("membership", pending | {"id": C, "org": "clinic-b"})
    bind = "UPDATE e7_membership SET user_id = ?, pending_email = NULL WHERE id = ?"
    cases.write(bind, (first, A), "membership", pending | dict(user_id=first, pending_email=None))
    cases.reject("membership", "membership_step", bind, (second, A))
    cases.reject(
        "membership",
        "membership_step",
        "UPDATE e7_membership SET org = 'clinic-c' WHERE id = ?",
        (A,),
    )
    remove = "UPDATE e7_membership SET removed_at = ?, removed_by = ? WHERE id = ?"
    cases.write(remove, (NOW, "ada", A), "membership", {"id": A, "removed_by": "ada"})
    cases.reject("membership", "membership_step", remove, (None, None, A))
    cases.retained("membership", "membership_identity", pending)
    # Removed, then given again: the old row is history and takes no one's place.
    cases.example("membership", pending | dict(id="again", user_id=first, pending_email=None))

    people = sorted(set(accounts.MEMBERSHIP_ROLES) - set(MACHINE_ROLES))
    assert {"reviewer", "governance", "admin"} <= set(people)
    for n, role in enumerate(MACHINE_ROLES):
        cases.example(
            "machine",
            dict(id=f"key-{n}", org=ORG, role=role),
            *(("machine_role", {"role": wrong}) for wrong in (*people, "", role.upper())),
            ("null role", {"role": None}),
            ("null org", {"org": None}),
            ("machine_org", {"org": " "}),
        )


def test_one_promotion_is_in_force_for_an_agent(cases: Examples) -> None:
    fields = ("id", "org", "agent_id", "digest", "retired_at", "retired_by")
    retired = [{k: row[k] for k in fields} for row in cases.frozen("store_promotions")]
    assert len(retired) == 2 and all(row["retired_at"] for row in retired)
    for row in retired:
        cases.example("promotion", row, ("promotion_end", {"retired_by": None}))
    back = "UPDATE e7_promotion SET retired_at = NULL, retired_by = NULL WHERE id = ?"
    cases.reject("promotion", "promotion_step", back, (retired[0]["id"],))
    live = dict(id=A, org=ORG, agent_id=AGENT, digest=DIGEST, retired_at=None, retired_by=None)
    cases.example(
        "promotion",
        live,
        ("promotion_digest", {"digest": "a" * 64}),
        ("promotion_end", {"retired_at": NOW}),
        ("null org", {"org": None}),
        ("promotion_org", {"org": "a/b"}),
    )
    # Another organization's, and another agent's, stand beside it.
    for n, scope in enumerate(({"org": "clinic-b"}, {"agent_id": "clinic-a/other"})):
        cases.example(
            "promotion",
            live | {"id": f"beside-{n}"} | scope,
            ("one_promotion", {"org": ORG, "agent_id": AGENT}),
        )
    following = live | {"id": B, "digest": OTHER}
    sql, args = insert("promotion", following)
    cases.reject("promotion", "one_promotion", sql, args)
    retire = "UPDATE e7_promotion SET retired_at = ?, retired_by = ? WHERE id = ?"
    # The live row alone: a retired one is refused whatever changes.
    names: Row = {"org": "clinic-c", "agent_id": "clinic-a/third", "digest": OTHER}
    cases.fixed("promotion", "promotion_step", live, names)
    cases.db.execute("BEGIN")
    cases.db.execute(retire, (NOW, "ada", A))
    cases.db.execute(sql, args)
    cases.db.execute("COMMIT")
    in_force = cases.observer.execute(
        "SELECT id FROM e7_promotion WHERE org = ? AND agent_id = ? AND retired_at IS NULL",
        (ORG, AGENT),
    ).fetchall()
    assert in_force == [(B,)]
    cases.retained("promotion", "promotion_identity", following)


def test_a_claim_is_decided_once_and_a_publisher_key_stays_its_own(cases: Examples) -> None:
    claims = cases.frozen("hub_claims", hub=True)
    keys = cases.frozen("hub_keys", hub=True)
    (revoked,) = cases.frozen("hub_key_revocations", hub=True)
    for name in sorted({row["namespace"] for row in (*claims, *keys)}):
        cases.example("namespace", {"name": name}, key="name")
    assert {row["status"] for row in claims} == {"pending", "approved", "refused"}
    decide = "UPDATE e7_claim SET status = ?, decided_by = ?, decided_at = ? WHERE namespace = ?"
    for row in claims:
        pending = dict(
            namespace=row["namespace"],
            org=row["org"],
            status="pending",
            decided_by=None,
            decided_at=None,
        )
        cases.example(
            "claim",
            pending,
            ("claim_status", dict(status="reopened", decided_by="rev", decided_at=NOW)),
            ("claim_decision", {"status": "approved"}),
            ("claim_decision", {"decided_by": "rev"}),
            ("claim_decision", {"decided_at": NOW}),
            ("claim_org", {"org": ""}),
            ("null org", {"org": None}),
            key="namespace",
        )
        if row["status"] == "pending":
            continue
        settled = {k: row[k] for k in ("status", "decided_by", "decided_at")}
        cases.write(decide, (*settled.values(), row["namespace"]), "claim", pending | settled)
        # Neither reopened, nor decided the other way, nor by another reviewer.
        opposite = "refused" if row["status"] == "approved" else "approved"
        for again in (("pending", None, None), (opposite, "rev", NOW), (row["status"], "ada", NOW)):
            cases.reject("claim", "claim_step", decide, (*again, row["namespace"]))
        cases.retained("claim", "claim_identity", pending, key="namespace")
    claim = dict(namespace="acme", org="acme-org", status="pending")
    cases.reject("claim", "fk_claim", *insert("claim", claim | {"namespace": "nowhere"}))
    cases.reject(
        "claim",
        "claim_step",
        *insert("claim", claim | dict(status="approved", decided_by="rev", decided_at=NOW)),
    )
    cases.example("claim", claim, key="namespace")
    cases.fixed("claim", "claim_step", claim, {"org": "clinic-b"}, key="namespace")

    for row in keys:
        cases.example(
            "publisher_key",
            {k: row[k] for k in ("key_id", "namespace")},
            ("fk_publisher_key", {"namespace": "nowhere"}),
            ("publisher_key_id", {"key_id": row["key_id"].upper()}),
            ("null namespace", {"namespace": None}),
            key="key_id",
            changed="publisher_key_final",
        )
    cases.reject(
        "publisher_key",
        "publisher_key_final",
        "UPDATE e7_publisher_key SET namespace = 'north' WHERE namespace = 'acme'",
    )
    cases.reject("publisher_key", "publisher_key_final", "DELETE FROM e7_publisher_key")
    cases.example(
        "revocation",
        {k: revoked[k] for k in ("key_id", "namespace", "revoked_by")},
        ("fk_revocation", {"namespace": "north"}),
        ("fk_revocation", {"key_id": "ed25519:" + "0" * 16}),
        ("null revoked_by", {"revoked_by": None}),
        key="key_id",
        changed="revocation_final",
    )
    cases.reject("revocation", "revocation_final", "DELETE FROM e7_revocation")
    cases.example("namespace", {"name": "after"}, key="name")


SHARED = ("site", "namespace", "name", "version", "digest", "configuration")


def test_tickets_reports_and_corrections_agree(cases: Examples) -> None:
    db = cases.db
    tickets = {row["id"]: row for row in cases.frozen("hub_tickets", hub=True)}
    reports = {row["ticket"]: row for row in cases.frozen("hub_site_reports", hub=True)}
    (opened,) = cases.frozen("hub_ticket_corrections", hub=True)
    first = next(row for row in reports.values() if row["supersedes"] is None)
    second = reports[opened["ticket"]]
    assert second["supersedes"] == opened["supersedes"] == first["id"]
    withdrawn = next(row for row in tickets.values() if row["status"] == "withdrawn")
    terms = {k: first[k] for k in SHARED}
    version = {k: terms[k] for k in ("namespace", "name", "version")}
    for number in (terms["version"], "1.0.1"):
        db.execute(*insert("version", version | dict(version=number, last_event="agent.submitted")))
    site_key = dict(key_id=first["key_id"], site=first["site"])
    cases.example(
        "site_key",
        site_key,
        ("site_key_id", {"key_id": "ed25519:"}),
        ("site_id", {"site": "north"}),
        ("null site", {"site": None}),
        key="key_id",
    )
    elsewhere = dict(key_id="ed25519:" + "1" * 16, site="f" * 16)
    cases.example("site_key", elsewhere, key="key_id")
    publisher = cases.frozen("hub_keys", hub=True)[0]["key_id"]

    def ticket(row: Row) -> Row:
        return dict(id=row["id"], key_id=row["key_id"], **terms, status="open")

    def report(row: Row) -> Row:
        return {k: row[k] for k in ("id", "key_id", "ticket", *SHARED, "supersedes")}

    cases.example(
        "ticket", ticket(tickets[first["ticket"]]), ("ticket_status", {"status": "expired"})
    )
    good = ticket(tickets[second["ticket"]])
    for rule, patch in (
        ("ticket_digest", {"digest": "a" * 64}),
        ("fk_ticket_version", {"version": "9.9.9"}),
        ("fk_ticket_key", {"key_id": "ed25519:" + "0" * 16}),
        ("fk_ticket_key", {"key_id": elsewhere["key_id"]}),  # another site's
        ("fk_ticket_key", {"key_id": publisher}),  # a publisher's, which signs agents only
    ):
        cases.reject("ticket", rule, *insert("ticket", good | patch))
        ((field, value),) = patch.items()
        cases.reject(
            "ticket",
            "ticket_terms",
            f"UPDATE e7_ticket SET {field} = ? WHERE id = ?",
            (value, good["id"]),
            stage=insert("ticket", good),
        )
    cases.reject("ticket", "ticket_step", *insert("ticket", good | {"status": "reported"}))
    cases.reject("ticket", "null site", *insert("ticket", good | {"site": None}))
    cases.example("ticket", good)
    # Both changes are to rows that exist. A ticket's terms still never move.
    cases.reject(
        "ticket",
        "ticket_terms",
        "UPDATE e7_ticket SET site = ?, key_id = ?",
        (elsewhere["site"], elsewhere["key_id"]),
    )
    cases.fixed(
        "ticket",
        "ticket_terms",
        good,
        dict(
            key_id=elsewhere["key_id"],
            site=elsewhere["site"],
            namespace="nowhere",
            name="other",
            version="1.0.1",
            digest=OTHER,
            configuration="{}",
        ),
    )

    move = "UPDATE e7_ticket SET status = ? WHERE id = ?"
    cases.reject("ticket", "ticket_report", move, ("reported", first["ticket"]))
    cases.example(
        "report",
        report(first),
        ("fk_report_ticket", {"ticket": "0" * 16}),
        ("fk_report_ticket", {"digest": OTHER}),
        ("fk_report_ticket", {"configuration": "{}"}),
        ("fk_report_ticket", {"site": elsewhere["site"], "key_id": elsewhere["key_id"]}),
        ("fk_report_key", {"key_id": elsewhere["key_id"]}),
        ("fk_report_key", {"key_id": publisher}),
        ("report_correction", {"supersedes": first["id"]}),
        ("null ticket", {"ticket": None}),
        changed="report_final",
    )
    # A ticket is reported by its own report, never by another's.
    cases.reject("ticket", "ticket_report", move, ("reported", second["ticket"]))
    again = report(first) | {"id": "0" * 16}
    cases.reject("report", "one_report", *insert("report", again))
    reported = {"id": first["ticket"], "status": "reported"}
    cases.write(move, ("reported", first["ticket"]), "ticket", reported)
    for status in ("open", "withdrawn"):
        cases.reject("ticket", "ticket_step", move, (status, first["ticket"]))

    cases.example("ticket", ticket(withdrawn))
    correction = dict(ticket=withdrawn["id"], supersedes=first["id"], **terms)
    late = report(second) | dict(id="0" * 16, ticket=withdrawn["id"])
    other = ticket(withdrawn) | dict(id="e" * 16, version="1.0.1")
    cases.example("ticket", other)
    cases.example(
        "correction",
        correction,
        ("fk_correction_report", {"supersedes": "0" * 16}),
        ("fk_correction_ticket", {"ticket": "0" * 16}),
        # A correction of one version never supersedes another's report, on either side.
        ("fk_correction_ticket", {"ticket": other["id"]}),
        ("fk_correction_report", {"ticket": other["id"], "version": "1.0.1"}),
        ("null supersedes", {"supersedes": None}),
        key="ticket",
        changed="correction_final",
    )
    # Withdrawn, its correction ends with it and another may be opened for the same report.
    cases.write(move, ("withdrawn", withdrawn["id"]), "ticket", {"id": withdrawn["id"]})
    cases.reject("ticket", "ticket_step", move, ("open", withdrawn["id"]))
    cases.reject("report", "report_open", *insert("report", late))
    cases.example("correction", correction | {"ticket": second["ticket"]}, key="ticket")
    cases.example(
        "report",
        report(second),
        ("report_correction", {"supersedes": None}),
        ("report_correction", {"supersedes": second["id"]}),
        changed="report_final",
    )
    cases.write(move, ("reported", second["ticket"]), "ticket", {"id": second["ticket"]})
    # A third correction left open cannot supersede the same report twice.
    third = ticket(withdrawn) | {"id": "d" * 16}
    cases.example("ticket", third)
    cases.example("correction", correction | {"ticket": third["id"]}, key="ticket")
    twice = report(second) | dict(id="0" * 16, ticket=third["id"])
    cases.reject("report", "one_superseding", *insert("report", twice))
    for table in ("report", "correction"):
        cases.reject(table, f"{table}_final", f"DELETE FROM e7_{table}")
    cases.retained("ticket", "ticket_identity", third)
    cases.write(move, ("withdrawn", third["id"]), "ticket", third | {"status": "withdrawn"})


def test_upload_parts_and_the_reservation_that_consumes_them(cases: Examples) -> None:
    db = cases.db
    upload = {"id": A, "org": ORG}
    cases.example("upload", upload, ("upload_org", {"org": "a"}), ("null org", {"org": None}))
    cases.example("upload", {"id": B, "org": "clinic-b"})
    part = dict(org=ORG, upload_id=A, n=0, data=b"synthetic")
    cases.example(
        "upload_part",
        part,
        ("upload_part_n", {"n": -1}),
        ("upload_part_n", {"n": agent_store.MAX_PARTS}),
        ("upload_part_data", {"data": b""}),
        ("null data", {"data": None}),
        ("fk_upload_part", {"upload_id": C}),
        ("fk_upload_part", {"upload_id": B}),  # another organization's
        ("fk_upload_part", {"org": "clinic-b"}),
        ("null org", {"org": None}),
        key="n",
    )
    cases.example("upload_part", part | {"n": agent_store.MAX_PARTS - 1}, key="n")
    again = insert("upload_part", part | {"data": b"sent again"})
    cases.write(
        again[0] + " ON CONFLICT (upload_id, n) DO UPDATE SET data = excluded.data",
        again[1],
        "upload_part",
        part | {"data": b"sent again"},
    )
    reserved: Row = dict(
        org=ORG, upload_id=A, state="reserved", generation=0, claim="first", status=None
    )
    for stray in ({"upload_id": C}, {"upload_id": B}):
        cases.reject("reservation", "reservation_upload", *insert("reservation", reserved | stray))
    for started in ({"generation": 1}, {"state": "released"}):
        cases.reject("reservation", "reservation_step", *insert("reservation", reserved | started))
    cases.example(
        "reservation",
        reserved,
        ("reservation_state", {"state": "partial"}),  # a key's state, never an upload's
        ("reservation_state", {"state": "expired"}),
        ("reservation_generation", {"generation": -1}),
        ("reservation_status", {"status": 201}),
        ("reservation_status", {"state": "committed"}),
        ("reservation_status", {"state": "committed", "status": 500}),
        ("null claim", {"claim": None}),
        key="upload_id",
    )
    cases.fixed(
        "reservation",
        "reservation_step",
        reserved,
        {"org": "clinic-b", "upload_id": B},
        key="upload_id",
    )
    step = "UPDATE e7_reservation SET state = ?, generation = ?, claim = ?, status = ?"
    cases.reject("reservation", "reservation_step", step, ("reserved", 0, "next", None))
    cases.write(step, ("released", 0, "first", None), "reservation", {"state": "released"})
    for skipped in (
        ("reserved", 0, "first", None),
        ("committed", 0, "first", 201),
        ("reserved", 2, "next", None),
        ("released", 1, "next", None),
    ):
        cases.reject("reservation", "reservation_step", step, skipped)
    cases.write(step, ("reserved", 1, "next", None), "reservation", {"generation": 1})
    cases.reject("reservation", "reservation_step", step, ("reserved", 0, "first", None))
    # A takeover while the lease is held is the clock's to refuse. This one had run out.
    cases.write(step, ("reserved", 2, "last", None), "reservation", {"generation": 2})
    guarded = " WHERE generation = ? AND claim = ? AND state = 'reserved'"
    stale = ("committed", 1, "next", 201, 1, "next")
    assert db.execute(step + guarded, stale).rowcount == 0
    cases.reject("reservation", "reservation_kept", "DELETE FROM e7_reservation")
    sql, args = insert("reservation", reserved)
    if not db.pg:
        cases.reject(
            "reservation", "reservation_kept", sql.replace("INSERT", "INSERT OR REPLACE"), args
        )
    spent = ("committed", 2, "last", 201)
    cases.write(step + guarded, (*spent, 2, "last"), "reservation", {"state": "committed"})
    for code in (201, *upload_lease._REJECTED):
        cases.reject("reservation", "reservation_step", step, ("reserved", 3, "more", None))
        cases.reject("reservation", "reservation_step", step, (*spent[:3], code))
    cases.reject("upload", "fk_upload_part", "DELETE FROM e7_upload WHERE id = ?", (A,))
    # Cleanup removes the bytes. The spent reservation stays, and no other follows it.
    db.execute("BEGIN")
    db.execute("DELETE FROM e7_upload_part WHERE upload_id = ?", (A,))
    db.execute("DELETE FROM e7_upload WHERE id = ?", (A,))
    db.execute("COMMIT")
    assert cases.rows("upload") == [(B, "clinic-b")] and cases.rows("upload_part") == []
    assert cases.rows("reservation") == [(ORG, A, *spent)]
    cases.example("upload", upload | {"id": C})  # another of the same organization keeps nothing
    db.execute("DELETE FROM e7_reservation")  # its own lifetime over
    cases.reject("reservation", "reservation_upload", sql, args)
    cases.example("reservation", reserved | dict(org="clinic-b", upload_id=B), key="upload_id")


def test_a_connection_token_keeps_its_owner_and_its_endpoint(cases: Examples) -> None:
    fields = (
        "id",
        "org",
        "agent_id",
        "endpoint",
        "token",
        "token_set_by",
        "token_set_at",
    )
    frozen = [{k: row[k] for k in fields} for row in cases.frozen("agent_connections")]
    cleared = next(row for row in frozen if row["token"] is None)
    sealed = next(row for row in frozen if row["token"] is not None)
    cases.example(
        "connection",
        cleared,
        ("connection_token", {"token_set_by": "ada"}),
        ("connection_token", {"token": sealed["token"]}),
        ("connection_org", {"org": " "}),
        ("null org", {"org": None}),
    )
    cases.example(
        "connection",
        sealed,
        ("connection_token", {"endpoint": None}),
        ("connection_token", {"token_set_by": None}),
        ("connection_token", {"token_set_at": None}),
        ("connection_envelope", {"token": "a-bearer-token"}),
        ("connection_envelope", {"token": sealed["token"][:-1]}),
        ("one_connection", {"org": cleared["org"], "agent_id": cleared["agent_id"]}),
    )
    change = "UPDATE e7_connection SET {} = ? WHERE id = ?"
    for field, value in (("org", "clinic-c"), ("agent_id", "clinic-b/other"), ("id", "moved")):
        cases.reject("connection", "connection_owner", change.format(field), (value, sealed["id"]))
    moved = "https://agents.example.org/elsewhere"
    cases.reject("connection", "connection_moved", change.format("endpoint"), (moved, sealed["id"]))
    cases.write(
        "UPDATE e7_connection SET endpoint = ?, token = NULL, token_set_by = NULL, "
        "token_set_at = NULL WHERE id = ?",
        (moved, sealed["id"]),
        "connection",
        {"endpoint": moved, "token": None},
    )


def test_chain_rows_and_public_statements(cases: Examples) -> None:
    fields = ("seq", "event", "prev_hash", "hash", "writer")
    first, second, third = (
        {**{k: row[k] for k in fields}, "subject": row["decision_id"]}
        for row in sorted(cases.frozen("audit_events"), key=lambda row: int(row["seq"]))[:3]
    )
    assert first["prev_hash"] == GENESIS and second["prev_hash"] == first["hash"]
    # Frozen by the `/5` writer (`test_store_rows`). The same rows, written now, name this
    # release's writer, which no event's hash covers.
    assert {row["writer"] for row in (first, second, third)} == {5}
    for row in (first, second, third):
        row["writer"] = ENGINE_SCHEMA.version
    digest = second["hash"]
    malformed = (
        "",
        digest[:-1],
        digest + "0",
        digest.upper(),
        "sha256:" + digest,
        "é" + digest[1:],
    )
    cases.example("event", first, key="seq")
    cases.example(
        "event",
        second,
        *(("event_hash", {"hash": wrong}) for wrong in malformed),
        *(("event_predecessor", {"prev_hash": wrong}) for wrong in malformed),
        ("null hash", {"hash": None}),
        ("null prev_hash", {"prev_hash": None}),
        ("event_kind", {"event": "decision.rewritten"}),
        ("event_kind", {"event": log_format.AGENT_PUBLISHED}),  # the registry's
        ("null event", {"event": None}),
        ("null writer", {"writer": None}),
        ("event_writer", {"writer": ENGINE_SCHEMA.version - 1}),
        ("event_writer", {"writer": ENGINE_SCHEMA.version + 1}),
        # A second successor of one event is a fork, and so is a second beginning.
        ("one_successor", {"prev_hash": GENESIS}),
        key="seq",
    )
    if not cases.db.pg:  # libpq refuses a NUL in a text before it is sent
        hidden = third | {"hash": third["hash"] + "\0"}
        cases.reject("event", "event_hash", *insert("event", hidden))
    # Well formed is not enough: an event is never repaired, removed or written over.
    cases.reject("event", "event_final", "UPDATE e7_event SET hash = ? WHERE seq = 2", ("0" * 64,))
    cases.reject("event", "event_final", "DELETE FROM e7_event WHERE seq = 2")
    sql, args = insert("event", second | {"hash": "0" * 64})
    cases.reject(
        "event",
        "event_final",
        sql + " ON CONFLICT (seq) DO UPDATE SET hash = excluded.hash",
        args,
    )
    if not cases.db.pg:
        cases.reject("event", "event_final", sql.replace("INSERT", "INSERT OR REPLACE"), args)
    cases.example("event", third, key="seq")

    names = (log_format.AGENT_PUBLISHED, log_format.AGENT_YANKED)
    statements = [
        {k: row[k] for k in ("seq", "subject", "event", "writer")}
        for row in cases.frozen("hub_events", hub=True)
        if row["event"] in names
    ]
    recalled = next(row["subject"] for row in statements if row["event"] == names[1])
    published, yanked = (
        next(row for row in statements if (row["subject"], row["event"]) == (recalled, name))
        for name in names
    )
    # Before the public log, the same names were private records and could repeat. They are
    # older than the rule on a new row's writer, as they would be in a migration.
    cases.db.release("publication", "publication_writer", event="INSERT")
    for seq, writer in ((1, None), (2, 3)):
        cases.example(
            "publication", dict(seq=seq, subject=recalled, event=names[1], writer=writer), key="seq"
        )
    trial.fence_publications(cases.db)
    cases.example("publication", published, key="seq")
    cases.example("publication", yanked, key="seq")
    review: Row = dict(
        seq=100, subject=recalled, event="agent.reviewed", writer=registry.REGISTRY_SCHEMA.version
    )
    cases.example(
        "publication",
        review,
        *(("one_statement", {"event": name}) for name in names),
        ("publication_kind", {"event": "agent.withdrawn"}),
        key="seq",
    )
    # A statement cannot leave its writer out, or name another, to escape the unique rule.
    current = registry.REGISTRY_SCHEMA.version
    for row in (
        *(published | {"writer": wrong} for wrong in (None, current - 1)),
        *(review | {"writer": wrong} for wrong in (None, current - 1, current + 1)),
    ):
        cases.reject(
            "publication", "publication_writer", *insert("publication", row | {"seq": 101})
        )
    rewritten: Row = dict(subject="acme/other@1.0.0", event="agent.reviewed", writer=None)
    cases.fixed("publication", "publication_final", published, rewritten, key="seq")
    cases.reject("publication", "publication_final", "DELETE FROM e7_publication WHERE seq = 1")
    cases.example("publication", review | {"seq": 101}, key="seq")  # reviews repeat


def test_log_leaves_and_tiles(cases: Examples) -> None:
    (bridge,) = cases.frozen("log_leaves")
    cases.example(
        "leaf",
        bridge,
        ("leaf_shape", {"seq": None}),
        ("leaf_shape", {"seq": -1}),
        ("leaf_shape", {"org": ORG}),
        ("leaf_shape", {"introduction": "synthetic"}),
        key="leaf",
    )
    nonce = b"n" * log_format.NONCE_BYTES
    event = dict(leaf=1, seq=1, org=ORG, org_prev=0, org_n=0, nonce=nonce, introduction=None)
    cases.example(
        "leaf",
        event,
        ("leaf_shape", {"nonce": nonce[:-1]}),
        ("leaf_shape", {"nonce": None}),
        ("leaf_shape", {"org": None}),
        ("leaf_shape", {"org_prev": None}),
        ("leaf_shape", {"org_prev": 1}),
        ("leaf_shape", {"org_n": -1}),
        ("leaf_shape", {"seq": None}),
        ("leaf_shape", {"introduction": "synthetic"}),
        ("leaf_shape", {"seq": 0}),  # the bridge alone may stand for an empty chain
        key="leaf",
    )
    following = event | dict(leaf=2, seq=2, org="", org_prev=0)  # the deployment's own stream
    cases.example("leaf", following, ("one_leaf", {"seq": 1}), key="leaf")
    key = dict(leaf=3, seq=None, org=None, org_prev=None, org_n=None, nonce=None)
    cases.example(
        "leaf",
        key | {"introduction": "a signed note"},
        ("leaf_shape", {"introduction": ""}),
        ("leaf_shape", {"introduction": None}),
        ("leaf_shape", {"nonce": nonce}),
        key="leaf",
    )
    cases.reject("leaf", "leaf_final", "UPDATE e7_leaf SET org = 'clinic-b' WHERE leaf = 1")
    cases.reject("leaf", "leaf_final", "DELETE FROM e7_leaf WHERE leaf = 3")

    size, full = log_format.HASH_BYTES, log_format.TILE_WIDTH
    hashes = b"".join(n.to_bytes(size) for n in range(full + 1))
    tile = dict(level=0, idx=0, width=2, hashes=hashes[: 2 * size])
    cases.example(
        "tile",
        tile,
        ("tile_width", {"width": 0, "hashes": b""}),
        ("tile_width", {"width": full + 1, "hashes": hashes}),
        ("tile_hashes", {"width": 3}),
        ("tile_hashes", {"hashes": hashes[: 2 * size - 1]}),
        ("tile_hashes", {"hashes": b""}),
        ("tile_place", {"level": 8}),
        ("tile_place", {"level": -1}),
        ("tile_place", {"idx": -1}),
        ("null width", {"width": None}),
        ("datatype", {"width": "wide"}),
        key="idx",
    )
    cases.fixed("tile", "tile_step", tile, {"level": 1, "idx": 1}, key="idx")
    widen = "UPDATE e7_tile SET width = ?, hashes = ? WHERE idx = 0"
    cases.reject("tile", "tile_step", widen, (1, hashes[:size]))
    cases.reject("tile", "tile_step", widen, (3, hashes[size : 4 * size]))
    whole = {"width": full, "hashes": hashes[: full * size]}
    cases.write(widen, tuple(whole.values()), "tile", tile | whole)
    cases.reject("tile", "tile_step", widen, (full, hashes[size:]))
    cases.reject("tile", "tile_step", "DELETE FROM e7_tile")
    cases.example("tile", tile | {"idx": 1}, key="idx")


def test_protected_values_and_their_write_epoch(cases: Examples) -> None:
    # Two synthetic keys a purpose, as ADR-0041 would hold them. Their bytes protect nothing.
    old, new, notes, stranger = (phi.PhiPolicy("encrypt", bytes([n]) * 32) for n in range(1, 5))
    old_id, new_id, notes_id, stranger_id = (
        phi.key_id(policy.key) for policy in (old, new, notes, stranger)
    )
    epoch = dict(org=ORG, purpose="input", key_id=old_id, state="active")
    cases.example(
        "epoch",
        epoch,
        ("epoch_state", {"state": "current"}),
        ("null org", {"org": None}),
        key="key_id",
    )
    wrong_epoch: Row = {"org": " ", "purpose": "signing", "key_id": old_id[:-1]}
    for field, rule in (
        ("org", "epoch_org"),
        ("purpose", "epoch_purpose"),
        ("key_id", "epoch_key"),
    ):
        fault = {"state": "provisioned", field: wrong_epoch[field]}
        cases.reject("epoch", rule, *insert("epoch", epoch | fault))
    cases.fixed("epoch", "epoch_identity", epoch, wrong_epoch, key="key_id")
    following = epoch | dict(key_id=new_id, state="provisioned")
    cases.example("epoch", following, ("one_active_epoch", {"state": "active"}), key="key_id")
    cases.example("epoch", epoch | dict(purpose="note", key_id=notes_id), key="key_id")

    sealed = old.seal("input", {"note": "synthetic"}, A)
    value: Row = dict(
        id=A, org=ORG, purpose="input", key_id=old_id, sealed=sealed, erased_at=None, erased_by=None
    )
    prefix, body = sealed[:20], base64.b64decode(sealed[20:])
    short = base64.b64encode(body[: phi._MIN_SEALED - 1]).decode()
    faults = (
        ("value_envelope", {"sealed": '{"note":"synthetic"}'}),
        ("value_envelope", {"sealed": ""}),
        ("value_envelope", {"sealed": "v1" + sealed[2:]}),
        ("value_envelope", {"sealed": prefix + short}),
        ("value_envelope", {"sealed": sealed[:-1]}),
        ("value_envelope", {"sealed": sealed[:-4] + "a=bc"}),
        ("value_envelope", {"sealed": sealed[:-4] + "a-_c"}),
        ("value_envelope", {"sealed": sealed + "===="}),
    )
    for _, wrong in faults:  # the reader agrees with every shape the table refuses
        with pytest.raises(MendariError):
            old.open("input", wrong["sealed"], A)
    cases.example(
        "value",
        value,
        *faults,
        ("value_key", {"sealed": stranger.seal("input", {}, A)}),
        ("fk_value_epoch", {"key_id": stranger_id, "sealed": stranger.seal("input", {}, A)}),
        ("value_epoch", {"key_id": new_id, "sealed": new.seal("input", {}, A)}),
        ("value_body", {"erased_at": NOW, "erased_by": "ada"}),  # still live
        ("value_body", {"erased_by": "ada"}),
        ("value_body", {"sealed": None}),
        ("value_body", {"sealed": None, "erased_at": NOW}),
        ("null key_id", {"key_id": None}),
    )
    beside = value | {"id": B, "sealed": old.seal("input", {}, B)}
    for owner in ({"org": "clinic-b"}, {"purpose": "note"}):
        cases.reject("value", "fk_value_epoch", *insert("value", beside | owner))
    cases.reject("value", "value_purpose", *insert("value", beside | {"purpose": "signing"}))
    for owner in ({"org": "clinic-b"}, {"purpose": "note"}):
        ((field, changed),) = owner.items()
        cases.reject("value", "value_owner", f"UPDATE e7_value SET {field} = ?", (changed,))
    # The table sees a shape, a purpose and a key. Only the reader can authenticate.
    misplaced = beside | {"sealed": old.seal("dataset", {}, B)}
    cases.example("value", misplaced)
    with pytest.raises(MendariError, match="does not decrypt"):
        old.open("input", misplaced["sealed"], B)

    activate = "UPDATE e7_epoch SET state = ? WHERE key_id = ?"
    cases.reject("epoch", "one_active_epoch", activate, ("active", new_id))
    db = cases.db
    db.execute("BEGIN")
    db.execute(activate, ("retired", old_id))
    db.execute(activate, ("active", new_id))
    db.execute("COMMIT")
    cases.reject("epoch", "epoch_step", activate, ("provisioned", old_id))
    # Even with no other epoch active, a retired one never seals again.
    last = (activate, ("retired", new_id))
    cases.reject("epoch", "epoch_step", activate, ("active", old_id), stage=last)
    cases.reject("epoch", "epoch_step", activate, ("provisioned", new_id))
    cases.reject("value", "value_epoch", *insert("value", value | {"id": C}))
    seal = "UPDATE e7_value SET key_id = ?, sealed = ? WHERE id = ?"
    cases.reject("value", "value_epoch", seal, (old_id, old.seal("input", {}, A), A))
    cases.reject("epoch", "epoch_identity", "DELETE FROM e7_epoch WHERE key_id = ?", (old_id,))
    # A value erased under it may still be recorded: that seals nothing.
    erased = {"sealed": None, "erased_at": NOW, "erased_by": "ada"}
    cases.example("value", value | {"id": C} | erased)
    # What the old epoch sealed still opens, is resealed under the new one, or is erased.
    (held,) = cases.observer.execute("SELECT sealed FROM e7_value WHERE id = ?", (A,)).fetchone()
    cases.write(seal, (old_id, held, A), "value", {"id": A, "key_id": old_id, "sealed": held})
    content, _ = old.open("input", held, A)
    resealed = new.seal("input", content, A)
    cases.write(seal, (new_id, resealed, A), "value", {"id": A, "sealed": resealed})
    assert new.open("input", resealed, A) == ({"note": "synthetic"}, new_id)
    erase = "UPDATE e7_value SET sealed = ?, erased_at = ?, erased_by = ? WHERE id = ?"
    gone = {"id": A, "sealed": None, "erased_by": "ada"}
    cases.write(erase, (None, NOW, "ada", A), "value", gone)
    cases.reject("value", "value_erased", erase, (resealed, None, None, A))
    cases.retained("value", "value_identity", value | {"key_id": new_id, "sealed": resealed})
    cases.write(erase, (None, NOW, "ada", B), "value", gone | {"id": B, "key_id": old_id})


def test_a_retired_epoch_never_returns(cases: Examples) -> None:
    """No value holds these epochs, so no foreign key helps the rule."""
    retired_id, other_id = (phi.key_id(bytes([n]) * 32) for n in (1, 2))
    epoch: Row = dict(org=ORG, purpose="input", key_id=retired_id, state="active")
    cases.example("epoch", epoch, key="key_id")
    retire = "UPDATE e7_epoch SET state = 'retired' WHERE key_id = ?"
    cases.write(retire, (retired_id,), "epoch", epoch | {"state": "retired"})
    cases.reject("epoch", "epoch_identity", "DELETE FROM e7_epoch")
    moves: Row = {"org": "clinic-b", "purpose": "note", "key_id": other_id}
    cases.fixed("epoch", "epoch_identity", epoch, moves, key="key_id")
    if not cases.db.pg:
        sql, params = insert("epoch", epoch)
        cases.reject("epoch", "epoch_identity", sql.replace("INSERT", "INSERT OR REPLACE"), params)
    cases.write(retire, (retired_id,), "epoch", epoch | {"state": "retired"})  # said twice
    cases.example("epoch", epoch | {"key_id": other_id}, key="key_id")


def test_an_epoch_is_one_owners_and_one_purposes(cases: Examples) -> None:
    """One key id, retired for one owner and purpose and active for another of each."""
    policy = phi.PhiPolicy("encrypt", bytes([1]) * 32)
    epoch: Row = dict(org=ORG, purpose="input", key_id=phi.key_id(policy.key), state="retired")
    cases.db.execute(*insert("epoch", epoch))
    value: Row = dict(id=A, org=ORG, purpose="input", key_id=epoch["key_id"])
    refused = value | {"sealed": policy.seal("input", {}, A)}
    cases.reject("value", "value_epoch", *insert("value", refused))
    for row_id, scope in ((B, {"purpose": "note"}), (C, {"org": "clinic-b"})):
        cases.db.execute(*insert("epoch", epoch | scope | {"state": "active"}))
        sealed, again = (policy.seal("input", {"n": n}, row_id) for n in range(2))
        cases.example("value", value | scope | {"id": row_id, "sealed": sealed})
        cases.write(
            "UPDATE e7_value SET sealed = ? WHERE id = ?",
            (again, row_id),
            "value",
            scope | {"id": row_id, "sealed": again},
        )


def test_each_settled_column_refuses_its_own_change(cases: Examples) -> None:
    """The first families again, one column at a time, so no other clause can refuse it."""
    fixed = decision(outcome="HUMAN_REVIEW", review_status="pending")
    cases.example("decision", fixed)
    cases.fixed("decision", "decision_result", fixed, {"recommendation": "billing"})
    settled = dict(review_status="resolved", reviewer="bea", resolved_at=NOW)
    corrected = fixed | settled | dict(id=B, run_id=B, seq=2, final_label="billing")
    corrected["human_override"] = 1
    cases.example("decision", corrected)
    later = NOW.replace("2026", "2027")
    final: Row = {"final_label": "clinical", "reviewer": "ada", "resolved_at": later}
    cases.fixed("decision", "review_final", corrected, final)
    # Nothing recommended, so reopening it changes no override.
    abstained = corrected | dict(id=C, run_id=C, seq=3, outcome="ABSTAIN")
    cases.example("decision", abstained | dict(recommendation=None, human_override=None))
    cases.reject(
        "decision",
        "review_final",
        "UPDATE e7_decision SET review_status = 'pending', final_label = NULL, reviewer = NULL, "
        "resolved_at = NULL WHERE id = ?",
        (C,),
    )
    version: Row = dict(
        namespace="acme", name="triage", version="1.0.0", last_event="agent.submitted"
    )
    cases.example("version", version, key="version")
    again = "UPDATE e7_version SET last_event = 'agent.submitted'"
    cases.reject("version", "version_step", again)
    # So a legal next event comes with each change of a name.
    for field in ("namespace", "name", "version"):
        cases.reject(
            "version",
            "version_step",
            f"UPDATE e7_version SET {field} = 'other', last_event = 'agent.recalled'",
        )
