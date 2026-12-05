# SPDX-License-Identifier: Apache-2.0
"""Chain verification (`AuditStore.verify`) for workflow runs: column-to-record binding, link
targets, clock skew, checkpoints, unmigrated stores and pre-0.3.0 rows (SQLite and Postgres)."""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

import pytest

from mendari import AuditStore, Decision
from mendari.core import tenancy
from mendari.core.decision import DecisionResult
from mendari.core.spec import Outcome
from mendari.core.workflow_runs import RunLink, Upstream
from tests.conftest import CLINICAL_DIR, load_agent, message
from tests.support.released import downgrade, execute


def decided(
    agent: Any,
    *,
    outcome: Outcome = Outcome.AUTO,
    created_at: str | None = None,
    link: RunLink | None = None,
    held_from: Outcome | None = None,
) -> DecisionResult:
    result = Decision(agent)(message("refill please"))
    changes: dict[str, Any] = {"id": str(uuid.uuid4()), "outcome": outcome}
    if created_at is not None:
        changes["created_at"] = created_at
    if link is not None:
        changes["workflow_run"] = link
    if held_from is not None:
        changes["held_from"] = held_from
    return replace(result, **changes)


@pytest.mark.parametrize(
    "tamper",
    [
        "wrong_digest",
        "null_digest_on_linked",
        "null_digest_on_shadow",
        "wrong_run_id",
        "null_run_id_on_linked",
        "set_run_id_on_unlinked",
        "wrong_after_ids",
        "corrupt_after_ids",
        "null_after_ids_on_linked",
        "set_after_ids_on_unlinked",
        "wrong_held_from",
        "null_held_from_on_shadow",
        "set_held_from_on_live",
    ],
)
def test_verify_holds_the_columns_to_the_record(
    db_target: str, triage_agent: Any, tamper: str
) -> None:
    first = decided(triage_agent, outcome=Outcome.AUTO)
    link = RunLink(first.id, (first.id,), (Upstream(first.id, "settled", "same"),))
    second = decided(triage_agent, outcome=Outcome.AUTO, link=link)
    shadow = decided(triage_agent, outcome=Outcome.HUMAN_REVIEW, held_from=Outcome.AUTO)
    with AuditStore(db_target) as store:
        for res in (first, second, shadow):
            store.record(res, message("refill please"))
        assert store.verify()["ok"] is True
        other_id = str(uuid.uuid4())
        updates = {
            "wrong_digest": ("agent_digest = 'sha256:bad'", first.id),
            "null_digest_on_linked": ("agent_digest = NULL", second.id),
            "null_digest_on_shadow": ("agent_digest = NULL", shadow.id),
            "wrong_run_id": (f"workflow_run_id = '{other_id}'", second.id),
            "null_run_id_on_linked": ("workflow_run_id = NULL", second.id),
            "set_run_id_on_unlinked": (f"workflow_run_id = '{other_id}'", first.id),
            "wrong_after_ids": (f"after_ids = '[\"{other_id}\"]'", second.id),
            "corrupt_after_ids": ("after_ids = 'not-json'", second.id),
            "null_after_ids_on_linked": ("after_ids = NULL", second.id),
            "set_after_ids_on_unlinked": (f"after_ids = '[\"{other_id}\"]'", first.id),
            "wrong_held_from": ("held_from = 'BLOCK'", shadow.id),
            "null_held_from_on_shadow": ("held_from = NULL", shadow.id),
            "set_held_from_on_live": ("held_from = 'AUTO'", first.id),
        }
        change, target = updates[tamper]
        execute(db_target, f"UPDATE decisions SET {change} WHERE id = '{target}'")
        found = store.verify()
        assert found["ok"] is False
        assert found["reason"] == "decision"
        assert "broken_at" in found


@pytest.mark.parametrize(
    "kind",
    [
        "other_run",
        "other_agent",
        "other_org",
        "unknown",
        "later_in_chain",
        "self",
        "shadow_after_live",
        "live_after_shadow",
    ],
)
def test_verify_breaks_on_after_naming_another_workflow_run_agent_or_organization(
    db_target: str, triage_agent: Any, kind: str
) -> None:
    clinical = load_agent(CLINICAL_DIR)
    first = decided(triage_agent, outcome=Outcome.AUTO)
    shadow_first = decided(triage_agent, outcome=Outcome.HUMAN_REVIEW, held_from=Outcome.AUTO)
    other_run = decided(triage_agent, outcome=Outcome.AUTO)
    other_agent = replace(
        decided(triage_agent, outcome=Outcome.AUTO),
        agent_id=clinical.id,
        agent_version=clinical.version,
        agent_digest=clinical.digest,
    )
    other_org = decided(triage_agent, outcome=Outcome.AUTO)
    later = decided(triage_agent, outcome=Outcome.AUTO)
    linked_id = str(uuid.uuid4())
    target_id = {
        "other_run": other_run.id,
        "other_agent": other_agent.id,
        "other_org": other_org.id,
        "unknown": str(uuid.uuid4()),
        "later_in_chain": later.id,
        "self": linked_id,
        "shadow_after_live": first.id,
        "live_after_shadow": shadow_first.id,
    }[kind]
    run_id = first.id if kind == "other_run" else target_id
    bad_link = RunLink(run_id, (target_id,), (Upstream(target_id, "settled", "same"),))
    linked_held = Outcome.AUTO if kind == "shadow_after_live" else None
    linked_outcome = Outcome.HUMAN_REVIEW if kind == "shadow_after_live" else Outcome.AUTO
    linked = replace(
        decided(triage_agent, outcome=linked_outcome, link=bad_link, held_from=linked_held),
        id=linked_id,
    )
    with AuditStore(db_target) as store:
        with tenancy.acting_for("org-b"):
            store.record(other_org, message("refill please"))
        with tenancy.acting_for("org-a"):
            for res in (first, shadow_first, other_run, other_agent):
                store.record(res, message("refill please"))
            store.record(linked, message("refill please"))
            if kind == "later_in_chain":
                store.record(later, message("refill please"))
        found = store.verify()
        assert found["ok"] is False
        assert found["reason"] == "decision"
        assert "broken_at" in found


def test_verify_passes_linked_decisions_with_one_created_at(
    db_target: str, triage_agent: Any
) -> None:
    stamp = "2026-12-04T12:00:00.000+00:00"
    first = decided(triage_agent, outcome=Outcome.AUTO, created_at=stamp)
    link = RunLink(first.id, (first.id,), (Upstream(first.id, "settled", "same"),))
    second = decided(triage_agent, outcome=Outcome.AUTO, created_at=stamp, link=link)
    with AuditStore(db_target) as store:
        store.record(first, message("refill please"))
        store.record(second, message("refill please"))
        assert store.verify()["ok"] is True


def test_verify_passes_a_later_decision_stamped_earlier(db_target: str, triage_agent: Any) -> None:
    first = decided(triage_agent, outcome=Outcome.AUTO, created_at="2026-12-04T12:00:10.000+00:00")
    link = RunLink(first.id, (first.id,), (Upstream(first.id, "settled", "same"),))
    second = decided(
        triage_agent, outcome=Outcome.AUTO, created_at="2026-12-04T12:00:01.000+00:00", link=link
    )
    with AuditStore(db_target) as store:
        store.record(first, message("refill please"))
        store.record(second, message("refill please"))
        assert store.verify()["ok"] is True


def test_verify_from_a_checkpoint_between_two_steps_passes(
    db_target: str, triage_agent: Any
) -> None:
    first = decided(triage_agent, outcome=Outcome.AUTO)
    link = RunLink(first.id, (first.id,), (Upstream(first.id, "settled", "same"),))
    second = decided(triage_agent, outcome=Outcome.AUTO, link=link)
    with AuditStore(db_target) as store:
        store.record(first, message("refill please"))
        cp = store.record_checkpoint()
        assert cp["ok"] is True and cp["recorded"] is not None
        store.record(second, message("refill please"))
        since = store.verify(since_checkpoint=True)
        assert since["ok"] is True
        assert store.verify()["ok"] is True
        # Tampering the earlier decision's organization still breaks checkpoint verification.
        execute(db_target, f"UPDATE decisions SET org = 'other-org' WHERE id = '{first.id}'")
        broken = store.verify(since_checkpoint=True)
        assert broken["ok"] is False and broken["reason"] == "decision"


@pytest.mark.parametrize("mark", [2, 1])
def test_verify_of_a_store_not_yet_migrated_passes(
    db_target: str, triage_agent: Any, mark: int
) -> None:
    first = decided(triage_agent, outcome=Outcome.AUTO)
    with AuditStore(db_target) as store:
        store.record(first, message("refill please"))
    downgrade(db_target, "engine", to=mark)
    with AuditStore(db_target) as older:
        assert older.verify()["ok"] is True


def test_verify_passes_a_decision_made_before_0_3_0(db_target: str, triage_agent: Any) -> None:
    first = decided(triage_agent, outcome=Outcome.AUTO)
    with AuditStore(db_target) as store:
        store.record(first, message("refill please"))
    downgrade(db_target, "engine", to=2)
    with AuditStore(db_target, migrate=True) as migrated:
        assert migrated.verify()["ok"] is True
        link = RunLink(first.id, (first.id,), (Upstream(first.id, "settled", "same"),))
        second = decided(triage_agent, outcome=Outcome.AUTO, link=link)
        migrated.record(second, message("refill please"))
        assert migrated.verify()["ok"] is True
