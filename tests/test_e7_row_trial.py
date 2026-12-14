# SPDX-License-Identifier: Apache-2.0
"""ADR-0041 trial B, row rules only. Exercise ordinary SQL past any store validation."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, get_args

import psycopg
import pytest

from mendari import Agent
from mendari.core import accounts, idempotency, workflow_runs, written
from mendari.core.audit import Rating, _feedback, _usage, _verify
from mendari.core.policy import apply_policy
from mendari.core.spec import Outcome, Priority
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

    def retained(self, table: str, rule: str, previous: Row) -> None:
        """A lifecycle needs a stable identity, even when its old values still fit the table."""
        self.reject(table, rule, f"DELETE FROM e7_{table} WHERE id = ?", (previous["id"],))
        self.reject(
            table,
            rule,
            f"UPDATE e7_{table} SET id = ? WHERE id = ?",
            ("replacement", previous["id"]),
        )
        if not self.db.pg:
            sql, params = insert(table, previous)
            self.reject(table, rule, sql.replace("INSERT", "INSERT OR REPLACE"), params)

    def example(self, table: str, good: Row, *faults: tuple[str, Row], key: str = "id") -> None:
        """Break a new row and a previously good one. Roll back the staged insert too."""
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
                rule,
                f"UPDATE e7_{table} SET {change} WHERE {key} = ?",
                (*patch.values(), good[key]),
                stage=seed,
            )
        assert self.db.execute(*seed).rowcount == 1
        assert self.observer.execute(
            f"SELECT {', '.join(good)} FROM e7_{table} WHERE {key} = ?", (good[key],)
        ).fetchall() == [tuple(good.values())]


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
