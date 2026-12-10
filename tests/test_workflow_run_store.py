# SPDX-License-Identifier: Apache-2.0
"""Workflow runs in the audit store: recording, column reads, `workflow_run`, `followed_by`, and
mark-2 stores (SQLite and Postgres)."""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from typing import Any

import pytest

from mendari import AuditStore, Decision
from mendari.core import tenancy, workflow_runs
from mendari.core.audit import ENGINE_SCHEMA, _canonical, _sha
from mendari.core.decision import DecisionResult
from mendari.core.spec import Outcome
from mendari.core.workflow_runs import MAX_READ, RunLink, Upstream
from mendari.errors import AgentNotFoundError, WorkflowRunConflict
from tests.conftest import CLINICAL_DIR, load_agent, message
from tests.support.released import downgrade, execute

RUN_DECISION_KEYS = {
    "id",
    "created_at",
    "agent_version",
    "outcome",
    "recommendation",
    "priority",
    "review_status",
    "final_label",
    "human_override",
    "reviewer",
    "resolved_at",
    "after",
    "held_from",
}


def decided(
    agent: Any,
    body: str = "refill please",
    *,
    outcome: Outcome | None = None,
    created_at: str | None = None,
    link: RunLink | None = None,
    held_from: Outcome | None = None,
) -> DecisionResult:
    result = Decision(agent)(message(body))
    changes: dict[str, Any] = {"id": str(uuid.uuid4())}
    if outcome is not None:
        changes["outcome"] = outcome
    if created_at is not None:
        changes["created_at"] = created_at
    if link is not None:
        changes["workflow_run"] = link
    if held_from is not None:
        changes["held_from"] = held_from
    return replace(result, **changes)


def test_a_live_decision_without_after_records_as_before(db_target: str, triage_agent: Any) -> None:
    result = decided(triage_agent, outcome=Outcome.AUTO)
    inputs = message("refill please")
    expected_record = result.to_record()
    expected_record["input"] = dict(inputs)
    with AuditStore(db_target) as store:
        store.record(result, inputs)
        item = store.get(result.id)
        assert item is not None
        assert "workflow_run" not in item["record"]
        assert "shadow" not in item["record"]
        assert item["record"] == expected_record
        assert _sha(item["record"]) == _sha(expected_record)
        assert item["workflow_run_id"] is None
        assert item["after_ids"] is None
        assert item["held_from"] is None
        assert item["agent_digest"] == triage_agent.digest
        assert "followed_by" not in item


def test_a_shadow_decision_without_after_records_only_what_it_was_held_from(
    db_target: str, triage_agent: Any
) -> None:
    result = decided(triage_agent, outcome=Outcome.HUMAN_REVIEW, held_from=Outcome.AUTO)
    with AuditStore(db_target) as store:
        store.record(result, message("refill please"))
        item = store.get(result.id)
        assert item is not None
        assert item["record"]["shadow"] == {"held_from": "AUTO"}
        assert "workflow_run" not in item["record"]
        assert item["held_from"] == "AUTO"
        assert item["workflow_run_id"] is None
        assert item["after_ids"] is None
        assert item["agent_digest"] == triage_agent.digest


def test_a_linked_decision_keeps_its_workflow_run_in_its_record_and_columns(
    db_target: str, triage_agent: Any
) -> None:
    first = decided(triage_agent, outcome=Outcome.AUTO)
    link = RunLink(
        id=first.id,
        after=(first.id,),
        upstream=(Upstream(id=first.id, state="settled", version="same"),),
    )
    second = decided(triage_agent, outcome=Outcome.AUTO, link=link)
    shadow_first = decided(triage_agent, outcome=Outcome.HUMAN_REVIEW, held_from=Outcome.AUTO)
    shadow_link = RunLink(
        id=shadow_first.id,
        after=(shadow_first.id,),
        upstream=(Upstream(id=shadow_first.id, state="settled", version="same"),),
    )
    shadow_second = decided(
        triage_agent, outcome=Outcome.HUMAN_REVIEW, link=shadow_link, held_from=Outcome.AUTO
    )
    with AuditStore(db_target) as store:
        for res in (first, second, shadow_first, shadow_second):
            store.record(res, message("refill please"))
        item = store.get(second.id)
        assert item is not None
        assert item["record"]["workflow_run"] == link.to_dict()
        assert "shadow" not in item["record"]
        assert item["workflow_run_id"] == first.id
        assert item["after_ids"] == [first.id]
        assert item["agent_digest"] == triage_agent.digest
        assert item["held_from"] is None
        shadow_item = store.get(shadow_second.id)
        assert shadow_item is not None
        assert shadow_item["record"]["workflow_run"] == shadow_link.to_dict()
        assert shadow_item["record"]["shadow"] == {"held_from": "AUTO"}
        assert shadow_item["held_from"] == "AUTO"
        assert store.verify()["ok"]


def test_workflow_run_rows_reads_from_columns_in_one_read_session(
    db_target: str, triage_agent: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = decided(triage_agent, outcome=Outcome.AUTO, created_at="2026-12-04T00:00:01.000+00:00")
    link = RunLink(
        id=first.id,
        after=(first.id,),
        upstream=(Upstream(id=first.id, state="settled", version="same"),),
    )
    second = decided(
        triage_agent,
        outcome=Outcome.HUMAN_REVIEW,
        created_at="2026-12-04T00:00:02.000+00:00",
        link=link,
    )
    with AuditStore(db_target) as store:
        store.record(first, message("refill please"))
        store.record(second, message("refill please"))

        sessions = 0
        statements: list[str] = []
        real_snapshot = store._db.snapshot

        from contextlib import contextmanager

        @contextmanager
        def counted_snapshot(*args: Any, **kwargs: Any) -> Any:
            nonlocal sessions
            sessions += 1
            with real_snapshot(*args, **kwargs) as db:
                real_all = db.all

                def tracked_all(sql: str, params: Any = ()) -> Any:
                    statements.append(sql)
                    return real_all(sql, params)

                monkeypatch.setattr(db, "all", tracked_all)
                yield db

        monkeypatch.setattr(store._db, "snapshot", counted_snapshot)
        run_id, rows = store.workflow_run_rows((second.id,), agent_id=triage_agent.id)
        assert run_id == first.id
        assert sessions == 1
        assert len(statements) == 2
        assert all("record" not in sql for sql in statements)
        by_id = {r.id: r for r in rows}
        assert set(by_id) == {first.id, second.id}
        assert by_id[first.id].digest == triage_agent.digest
        assert by_id[second.id].after == (first.id,)
        # A row made before 0.3.0 (agent_digest NULL) triggers a 3rd read for its digest only.
        execute(db_target, f"UPDATE decisions SET agent_digest = NULL WHERE id = '{first.id}'")
        sessions = 0
        statements.clear()
        run_id, rows = store.workflow_run_rows((second.id,), agent_id=triage_agent.id)
        assert run_id == first.id
        assert sessions == 1
        assert len(statements) == 3
        by_id = {r.id: r for r in rows}
        assert by_id[first.id].digest == triage_agent.digest


def test_workflow_run_rows_answers_unknown_another_organizations_and_another_agents_alike(
    db_target: str, triage_agent: Any
) -> None:
    clinical = load_agent(CLINICAL_DIR)
    in_org_b = decided(triage_agent, outcome=Outcome.AUTO)
    other_agent = replace(
        decided(triage_agent, outcome=Outcome.AUTO),
        agent_id=clinical.id,
        agent_version=clinical.version,
        agent_digest=clinical.digest,
    )
    unknown = str(uuid.uuid4())
    with AuditStore(db_target) as store:
        with tenancy.acting_for("org-b"):
            store.record(in_org_b, message("refill please"))
        with tenancy.acting_for("org-a"):
            store.record(other_agent, message("refill please"))
            for bad in (unknown, in_org_b.id, other_agent.id):
                with pytest.raises(AgentNotFoundError) as caught:
                    store.workflow_run_rows((bad,), agent_id=triage_agent.id)
                assert str(caught.value) == "after[0] names no decision this agent may follow"


def test_with_no_organization_set_another_organizations_decision_is_unknown(
    db_target: str, triage_agent: Any
) -> None:
    in_org_b = decided(triage_agent, outcome=Outcome.AUTO)
    in_default = decided(triage_agent, outcome=Outcome.AUTO)
    with AuditStore(db_target) as store:
        with tenancy.acting_for("org-b"):
            store.record(in_org_b, message("refill please"))
        store.record(in_default, message("refill please"))
        assert tenancy.current() is None
        with pytest.raises(AgentNotFoundError) as caught:
            store.workflow_run_rows((in_org_b.id,), agent_id=triage_agent.id)
        assert str(caught.value) == "after[0] names no decision this agent may follow"
        run_id, rows = store.workflow_run_rows((in_default.id,), agent_id=triage_agent.id)
        assert run_id == in_default.id and len(rows) == 1


def test_workflow_run_rows_refuses_ids_of_two_workflow_runs(
    db_target: str, triage_agent: Any
) -> None:
    first_a = decided(triage_agent, outcome=Outcome.AUTO)
    first_b = decided(triage_agent, outcome=Outcome.AUTO)
    with AuditStore(db_target) as store:
        store.record(first_a, message("refill please"))
        store.record(first_b, message("refill please"))
        with pytest.raises(WorkflowRunConflict) as caught:
            store.workflow_run_rows((first_a.id, first_b.id), agent_id=triage_agent.id)
        assert (
            str(caught.value) == "after names decisions of two workflow runs; a decision joins one"
        )


def test_a_workflow_run_reads_whole_from_any_of_its_decisions(
    db_target: str, triage_agent: Any
) -> None:
    first = decided(triage_agent, outcome=Outcome.AUTO, created_at="2026-12-04T00:00:01.000+00:00")
    link2 = RunLink(first.id, (first.id,), (Upstream(first.id, "settled", "same"),))
    second = decided(
        triage_agent, outcome=Outcome.AUTO, created_at="2026-12-04T00:00:02.000+00:00", link=link2
    )
    link3 = RunLink(
        first.id,
        (second.id,),
        (Upstream(first.id, "settled", "same"), Upstream(second.id, "settled", "same")),
    )
    third = decided(
        triage_agent, outcome=Outcome.AUTO, created_at="2026-12-04T00:00:03.000+00:00", link=link3
    )
    with AuditStore(db_target) as store:
        with tenancy.acting_for("org-a"):
            for res in (first, second, third):
                store.record(res, message("refill please"))
            from_first = store.workflow_run(first.id)
            from_second = store.workflow_run(second.id)
            from_third = store.workflow_run(third.id)
            assert from_first is not None
            assert from_first == from_second == from_third
            assert from_first["id"] == first.id
            assert [d["id"] for d in from_first["decisions"]] == [first.id, second.id, third.id]
            assert store.workflow_run(str(uuid.uuid4())) is None
        with tenancy.acting_for("org-b"):
            assert store.workflow_run(first.id) is None
            assert store.workflow_run(third.id) is None


def test_a_workflow_run_reads_in_order_with_ids_and_states_only(
    db_target: str, triage_agent: Any
) -> None:
    # Second step stamped earlier than first: ordered puts first before second.
    first = decided(
        triage_agent, outcome=Outcome.HUMAN_REVIEW, created_at="2026-12-04T00:00:10.000+00:00"
    )
    link = RunLink(first.id, (first.id,), (Upstream(first.id, "waits", "same"),))
    second = decided(
        triage_agent,
        outcome=Outcome.HUMAN_REVIEW,
        created_at="2026-12-04T00:00:01.000+00:00",
        link=link,
    )
    shadow_first = decided(
        triage_agent,
        outcome=Outcome.HUMAN_REVIEW,
        created_at="2026-12-04T00:00:01.000+00:00",
        held_from=Outcome.AUTO,
    )
    with AuditStore(db_target) as store:
        store.record(first, message("synthetic secret patient text"))
        store.resolve_review(first.id, final_label="nurse", reviewer="rn-1")
        store.record(second, message("another synthetic secret"))
        store.record(shadow_first, message("shadow secret"))
        run = store.workflow_run(second.id)
        assert run is not None
        assert set(run) == {"id", "agent_id", "shadow", "truncated", "decisions"}
        assert run["id"] == first.id
        assert run["agent_id"] == triage_agent.id
        assert run["shadow"] is False
        assert run["truncated"] is False
        assert [d["id"] for d in run["decisions"]] == [first.id, second.id]
        for entry in run["decisions"]:
            assert set(entry) == RUN_DECISION_KEYS
        assert run["decisions"][0]["after"] == []
        assert run["decisions"][0]["review_status"] == "resolved"
        assert run["decisions"][0]["reviewer"] == "rn-1"
        assert isinstance(run["decisions"][0]["human_override"], bool)
        assert run["decisions"][1]["after"] == [first.id]
        assert run["decisions"][1]["held_from"] is None
        assert "synthetic secret" not in json.dumps(run)
        shadow_run = store.workflow_run(shadow_first.id)
        assert shadow_run is not None and shadow_run["shadow"] is True
        assert shadow_run["decisions"][0]["held_from"] == "AUTO"


def test_a_workflow_run_past_its_read_returns_its_earliest_rows_and_says_truncated(
    db_target: str, triage_agent: Any
) -> None:
    base = decided(triage_agent, outcome=Outcome.AUTO)
    total = MAX_READ + 2
    ids = [str(uuid.uuid4()) for _ in range(total)]
    run_id = ids[0]
    with AuditStore(db_target) as store:
        with store._db.session(exclusive=True) as db:
            for index, decision_id in enumerate(ids):
                stamp = f"2026-12-04T00:{index // 60:02d}:{index % 60:02d}.000+00:00"
                wf_id = None if index == 0 else run_id
                after_json = None if index == 0 else _canonical([ids[index - 1]])
                db.all(
                    "INSERT INTO decisions (id, created_at, agent_id, agent_version, outcome, "
                    "recommendation, priority, confidence, latency_ms, cost_usd, record, "
                    "review_status, org, refused, provider_errors, workflow_run_id, after_ids, "
                    "agent_digest, held_from) VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        decision_id,
                        stamp,
                        base.agent_id,
                        base.agent_version,
                        Outcome.AUTO.value,
                        base.recommendation,
                        base.priority.value,
                        base.confidence,
                        base.latency_ms,
                        base.cost_usd,
                        "{}",
                        "not_required",
                        "default",
                        0,
                        0,
                        wf_id,
                        after_json,
                        base.agent_digest,
                        None,
                    ),
                )
        run = store.workflow_run(ids[-1])
        assert run is not None
        assert run["id"] == run_id
        assert run["truncated"] is True
        assert len(run["decisions"]) == MAX_READ
        assert [d["id"] for d in run["decisions"]] == ids[:MAX_READ]


@pytest.mark.parametrize("mark", [2, 1])
def test_a_store_not_yet_migrated_reads_a_decision_as_a_workflow_run_of_one(
    db_target: str, triage_agent: Any, mark: int
) -> None:
    first = decided(triage_agent, outcome=Outcome.HUMAN_REVIEW)
    with AuditStore(db_target) as store:
        store.record(first, message("refill please"))
    downgrade(db_target, "engine", to=mark)
    with AuditStore(db_target) as older:
        run = older.workflow_run(first.id)
        assert run is not None
        assert set(run) == {"id", "agent_id", "shadow", "truncated", "decisions"}
        assert run["id"] == first.id
        assert run["agent_id"] == triage_agent.id
        assert run["shadow"] is False
        assert run["truncated"] is False
        assert len(run["decisions"]) == 1
        assert set(run["decisions"][0]) == RUN_DECISION_KEYS
        assert run["decisions"][0]["id"] == first.id
        assert run["decisions"][0]["after"] == []
        assert run["decisions"][0]["held_from"] is None


def test_followed_by_is_counted_on_a_first_decision_where_shown_and_nowhere_else(
    db_target: str, triage_agent: Any
) -> None:
    alone = decided(triage_agent, outcome=Outcome.HUMAN_REVIEW)
    first = decided(triage_agent, outcome=Outcome.HUMAN_REVIEW)
    link2 = RunLink(first.id, (first.id,), (Upstream(first.id, "waits", "same"),))
    second = decided(triage_agent, outcome=Outcome.HUMAN_REVIEW, link=link2)
    link3 = RunLink(
        first.id,
        (second.id,),
        (Upstream(first.id, "waits", "same"), Upstream(second.id, "waits", "same")),
    )
    third = decided(triage_agent, outcome=Outcome.HUMAN_REVIEW, link=link3)
    with AuditStore(db_target) as store:
        for res in (alone, first, second, third):
            store.record(res, message("refill please"))
        # get with followers=True: only the first decision of a run with followers gets it.
        shown_first = store.get(first.id, followers=True)
        assert shown_first is not None and shown_first["followed_by"] == 2
        plain_first = store.get(first.id)
        assert plain_first is not None and "followed_by" not in plain_first
        shown_second = store.get(second.id, followers=True)
        assert shown_second is not None and "followed_by" not in shown_second
        shown_alone = store.get(alone.id, followers=True)
        assert shown_alone is not None and "followed_by" not in shown_alone
        # item() never counts it.
        task_item = store.item(first.id)
        assert task_item is not None and "followed_by" not in task_item
        # pending_reviews with followers=True vs default (MCP queue).
        with_followers = {item["id"]: item for item in store.pending_reviews(followers=True)}
        assert with_followers[first.id]["followed_by"] == 2
        assert "followed_by" not in with_followers[alone.id]
        assert "followed_by" not in with_followers[second.id]
        assert "followed_by" not in with_followers[third.id]
        without_followers = store.pending_reviews()
        assert all("followed_by" not in item for item in without_followers)


def test_a_store_taken_back_to_mark_2_answers_the_record_the_task_and_the_queue_as_before(
    db_target: str, triage_agent: Any
) -> None:
    first = decided(triage_agent, outcome=Outcome.HUMAN_REVIEW)
    with AuditStore(db_target) as store:
        store.record(first, message("refill please"))
    downgrade(db_target, "engine", to=2)
    with AuditStore(db_target) as older:
        got = older.get(first.id, followers=True)
        assert got is not None
        assert "followed_by" not in got
        assert "workflow_run_id" not in got
        item = older.item(first.id)
        assert item is not None and item["id"] == first.id
        queue = older.pending_reviews(followers=True)
        assert [entry["id"] for entry in queue] == [first.id]
        assert "followed_by" not in queue[0]


def test_a_decision_recorded_at_mark_2_joins_a_workflow_run_once_migrated(
    db_target: str, triage_agent: Any
) -> None:
    first = decided(triage_agent, outcome=Outcome.AUTO)
    with AuditStore(db_target) as store:
        store.record(first, message("refill please"))
    downgrade(db_target, "engine", to=2)
    with AuditStore(db_target, migrate=True) as migrated:
        assert migrated.migrated == (2, ENGINE_SCHEMA.version)
        stored_first = migrated.get(first.id)
        assert stored_first is not None
        assert stored_first["agent_digest"] is None
        run_id, rows = migrated.workflow_run_rows((first.id,), agent_id=triage_agent.id)
        assert run_id == first.id
        assert len(rows) == 1 and rows[0].digest == triage_agent.digest
        found = workflow_runs.link(
            (first.id,), run_id, rows, digest=triage_agent.digest, shadow=False
        )
        assert found.upstream == (Upstream(id=first.id, state="settled", version="same"),)
        second = decided(triage_agent, outcome=Outcome.AUTO, link=found)
        migrated.record(second, message("refill please"))
        assert migrated.verify()["ok"] is True
        run = migrated.workflow_run(second.id)
        assert run is not None and [d["id"] for d in run["decisions"]] == [first.id, second.id]
