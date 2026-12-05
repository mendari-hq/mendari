# SPDX-License-Identifier: Apache-2.0
"""Workflow runs in the decision engine (`Decision.decide` and `Decision.decide_fhir`, ADR-0030)."""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

import pytest

from mendari import AuditStore, Decision
from mendari.core.audit import _canonical
from mendari.core.decision import CallBudget
from mendari.core.spec import Outcome
from mendari.core.workflow_runs import MAX_RUN, Upstream
from mendari.errors import (
    AgentNotFoundError,
    MendariError,
    StoreBusy,
    WorkflowRunConflict,
    WorkflowRunRefused,
)
from tests.conftest import message

SCREENED = {"screen": "agent"}
REFILL = message("Can you send a refill for metformin to my pharmacy on Main Street?")
EMERGENCY = message("Crushing chest pain and my left arm is numb")
BILLING = message("I have a question about my bill from last month.")
BAD_INPUT: dict[str, Any] = {"nope": 1}


def engine(agent: Any, store: AuditStore | None, **kwargs: Any) -> Decision:
    return Decision(agent, store=store, providers=SCREENED, **kwargs)


def test_a_decision_after_an_automated_one_can_automate(triage_agent: Any) -> None:
    with AuditStore(":memory:") as store:
        decider = engine(triage_agent, store)
        first = decider.decide(REFILL)
        assert first.outcome is Outcome.AUTO
        assert first.workflow_run is None
        assert first.held_from is None
        second = decider.decide(REFILL, after=[first.id])
        assert second.outcome is Outcome.AUTO
        assert second.workflow_run is not None
        assert second.workflow_run.id == first.id
        assert second.workflow_run.after == (first.id,)
        assert second.workflow_run.upstream == (
            Upstream(id=first.id, state="settled", version="same"),
        )
        assert store.verify()["ok"] is True


def test_a_decision_after_one_that_waits_goes_to_a_person_naming_it(triage_agent: Any) -> None:
    with AuditStore(":memory:") as store:
        decider = engine(triage_agent, store)
        first = decider.decide(EMERGENCY)
        assert first.outcome is Outcome.HUMAN_REVIEW
        later = decider.decide(REFILL, after=[first.id])
        assert later.outcome is Outcome.HUMAN_REVIEW
        assert later.reasons[-1] == (
            f"an earlier decision in its workflow run ({first.id[:8]}) waits for a person; "
            "a person decides"
        )
        assert later.workflow_run is not None
        assert later.workflow_run.upstream == (
            Upstream(id=first.id, state="waits", version="same"),
        )


def test_once_the_earlier_decision_is_reviewed_the_next_can_automate(triage_agent: Any) -> None:
    with AuditStore(":memory:") as store:
        decider = engine(triage_agent, store)
        first = decider.decide(EMERGENCY)
        assert first.outcome is Outcome.HUMAN_REVIEW
        store.resolve_review(first.id, final_label="nurse", reviewer="rn-1")
        later = decider.decide(REFILL, after=[first.id])
        assert later.outcome is Outcome.AUTO
        assert later.workflow_run is not None
        assert later.workflow_run.upstream == (
            Upstream(id=first.id, state="settled", version="same"),
        )


def test_a_decision_after_a_block_goes_to_a_person(triage_agent: Any) -> None:
    with AuditStore(":memory:") as store:
        decider = engine(triage_agent, store)
        first = decider.decide(BAD_INPUT)
        assert first.outcome is Outcome.BLOCK
        later = decider.decide(REFILL, after=[first.id])
        assert later.outcome is Outcome.HUMAN_REVIEW
        assert later.reasons[-1] == (
            f"an earlier decision in its workflow run ({first.id[:8]}) was blocked; "
            "a person decides"
        )


def test_a_decision_after_another_digest_goes_to_a_person_naming_it(triage_agent: Any) -> None:
    """Review Focus 5: a deploy between two steps lowers the later step to a person."""
    redeployed = replace(triage_agent, digest="sha256:" + "d" * 64)
    with AuditStore(":memory:") as store:
        first = engine(triage_agent, store).decide(REFILL)
        assert first.outcome is Outcome.AUTO
        later = engine(redeployed, store).decide(REFILL, after=[first.id])
        assert later.outcome is Outcome.HUMAN_REVIEW
        assert later.reasons[-1] == (
            f"an earlier decision in its workflow run ({first.id[:8]}) was made by another "
            "version of the agent; a person decides"
        )
        assert later.workflow_run is not None
        assert later.workflow_run.upstream == (
            Upstream(id=first.id, state="settled", version="other"),
        )


def test_a_decision_joins_the_workflow_run_of_its_first_decision_through_any_member(
    triage_agent: Any,
) -> None:
    with AuditStore(":memory:") as store:
        decider = engine(triage_agent, store)
        first = decider.decide(REFILL)
        second = decider.decide(REFILL, after=[first.id])
        third = decider.decide(REFILL, after=[second.id])
        assert second.workflow_run is not None and second.workflow_run.id == first.id
        assert third.workflow_run is not None and third.workflow_run.id == first.id
        assert third.workflow_run.after == (second.id,)
        assert [u.id for u in third.workflow_run.upstream] == [first.id, second.id]
        run = store.workflow_run(third.id)
        assert run is not None and run["id"] == first.id
        assert [d["id"] for d in run["decisions"]] == [first.id, second.id, third.id]


def test_links_are_checked_before_the_organizations_quota_and_any_provider(
    triage_agent: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N5, L5, TN7: bad or unknown `after` fails before governance, quota, or any provider;
    and linking without a store fails cleanly."""
    with pytest.raises(MendariError, match="only where decisions are recorded"):
        engine(triage_agent, None).decide(REFILL, after=[str(uuid.uuid4())])
    with AuditStore(":memory:") as store:
        gov_reads: list[str] = []
        provider_calls: list[str] = []
        budget = CallBudget(store, {}, org_limits={"decisions": 5})

        def read_gov(agent: Any) -> None:
            gov_reads.append(agent.id)

        decider = engine(
            triage_agent,
            store,
            budget=budget,
            governance_source=read_gov,
        )
        for provider in decider.providers.values():

            def spy(*args: Any, _real: Any = provider.answer, **kwargs: Any) -> Any:
                provider_calls.append("called")
                return _real(*args, **kwargs)

            monkeypatch.setattr(provider, "answer", spy)

        with pytest.raises(WorkflowRunRefused):
            decider.decide(REFILL, after=["not-a-uuid"])
        with pytest.raises(AgentNotFoundError):
            decider.decide(REFILL, after=[str(uuid.uuid4())])
        assert gov_reads == []
        assert provider_calls == []
        with store._db.session(exclusive=False) as db:
            assert db.all("SELECT * FROM org_usage") == []
            assert db.all("SELECT * FROM decisions") == []


def test_a_busy_store_on_the_workflow_run_read_refuses_before_any_provider_runs(
    triage_agent: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AuditStore(":memory:") as store:
        decider = engine(triage_agent, store)
        first = decider.decide(REFILL)
        provider_calls: list[str] = []
        for provider in decider.providers.values():

            def spy(*args: Any, _real: Any = provider.answer, **kwargs: Any) -> Any:
                provider_calls.append("called")
                return _real(*args, **kwargs)

            monkeypatch.setattr(provider, "answer", spy)

        def busy(*args: Any, **kwargs: Any) -> Any:
            raise StoreBusy("lock")

        monkeypatch.setattr(store, "workflow_run_rows", busy)
        with pytest.raises(StoreBusy):
            decider.decide(REFILL, after=[first.id])
        assert provider_calls == []


def test_a_review_landing_after_the_read_does_not_change_the_decision(
    triage_agent: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review Focus 3: if a review resolves while the next step is deciding, the decision keeps
    what its snapshot read (erring toward a person)."""
    with AuditStore(":memory:") as store:
        decider = engine(triage_agent, store)
        first = decider.decide(EMERGENCY)
        assert first.outcome is Outcome.HUMAN_REVIEW

        screen = decider.providers["screen"]
        real_answer = screen.answer

        def resolve_during_provider(inputs: Any) -> Any:
            store.resolve_review(first.id, final_label="nurse", reviewer="rn-1")
            return real_answer(inputs)

        monkeypatch.setattr(screen, "answer", resolve_during_provider)
        later = decider.decide(REFILL, after=[first.id])
        assert later.outcome is Outcome.HUMAN_REVIEW
        assert later.workflow_run is not None
        assert later.workflow_run.upstream == (
            Upstream(id=first.id, state="waits", version="same"),
        )
        assert (
            f"an earlier decision in its workflow run ({first.id[:8]}) waits for a person; "
            "a person decides"
        ) in later.reasons


def test_a_refused_or_unreadable_input_after_one_that_waits_carries_the_reason(
    triage_agent: Any,
) -> None:
    """L11: refused (BLOCK) and unreadable (ABSTAIN) results carry the workflow-run cap reason."""
    with AuditStore(":memory:") as store:
        decider = engine(triage_agent, store)
        first = decider.decide(EMERGENCY)
        refused = decider.decide(BAD_INPUT, after=[first.id])
        assert refused.outcome is Outcome.BLOCK
        assert refused.reasons[-1] == (
            f"an earlier decision in its workflow run ({first.id[:8]}) waits for a person"
        )
        assert refused.workflow_run is not None and refused.workflow_run.id == first.id

        unreadable = decider.decide(
            REFILL, unreadable=[("patient", "unreachable")], after=[first.id]
        )
        assert unreadable.outcome is Outcome.ABSTAIN
        assert unreadable.reasons[-1] == (
            f"an earlier decision in its workflow run ({first.id[:8]}) waits for a person; "
            "a person decides"
        )
        assert unreadable.workflow_run is not None and unreadable.workflow_run.id == first.id


def test_a_shadow_workflow_run_counts_a_step_shadow_mode_alone_held_as_settled(
    triage_agent: Any,
) -> None:
    with AuditStore(":memory:") as store:
        decider = engine(triage_agent, store)
        first = decider.decide(REFILL, shadow=True)
        assert first.outcome is Outcome.HUMAN_REVIEW
        assert first.held_from is Outcome.AUTO
        assert first.to_dict()["shadow"] == {"held_from": "AUTO"}
        # Shadow mode alone held step 1, so step 2 sees it as settled (and would also automate).
        second = decider.decide(REFILL, shadow=True, after=[first.id])
        assert second.outcome is Outcome.HUMAN_REVIEW
        assert second.held_from is Outcome.AUTO
        assert second.workflow_run is not None
        assert second.workflow_run.upstream == (
            Upstream(id=first.id, state="settled", version="same"),
        )
        assert all("workflow run" not in r for r in second.reasons)
        assert store.verify()["ok"] is True


def test_a_shadow_step_another_hold_also_held_still_waits(triage_agent: Any) -> None:
    with AuditStore(":memory:") as store:
        decider = engine(triage_agent, store, hold_source=lambda _agent: "hold h-1")
        first = decider.decide(REFILL, shadow=True)
        assert first.outcome is Outcome.HUMAN_REVIEW
        assert first.held_from is Outcome.HUMAN_REVIEW
        # Even once the operator's hold is lifted, step 1 still waits because another hold held it.
        lifted = engine(triage_agent, store)
        second = lifted.decide(REFILL, shadow=True, after=[first.id])
        assert second.outcome is Outcome.HUMAN_REVIEW
        assert second.held_from is Outcome.HUMAN_REVIEW
        assert second.workflow_run is not None
        assert second.workflow_run.upstream == (
            Upstream(id=first.id, state="waits", version="same"),
        )
        assert second.reasons[-1] == (
            f"an earlier decision in its workflow run ({first.id[:8]}) waits for a person; "
            "a person decides"
        )


def test_a_live_decision_after_a_refused_shadow_one_is_a_conflict(triage_agent: Any) -> None:
    """M2: even refused and unreadable shadow steps record `held_from` and cannot mix with live."""
    with AuditStore(":memory:") as store:
        decider = engine(triage_agent, store)
        refused_shadow = decider.decide(BAD_INPUT, shadow=True)
        assert refused_shadow.outcome is Outcome.BLOCK
        assert refused_shadow.held_from is Outcome.BLOCK
        with pytest.raises(WorkflowRunConflict):
            decider.decide(REFILL, shadow=False, after=[refused_shadow.id])

        unread_shadow = decider.decide(REFILL, unreadable=[("patient", "unreachable")], shadow=True)
        assert unread_shadow.outcome is Outcome.ABSTAIN
        assert unread_shadow.held_from is Outcome.ABSTAIN
        with pytest.raises(WorkflowRunConflict):
            decider.decide(REFILL, shadow=False, after=[unread_shadow.id])


def test_under_a_pilots_hold_each_later_step_waits_behind_the_one_before(
    triage_agent: Any,
) -> None:
    """M2: a shadow pilot started in the console is an operator's hold (not shadow mode), so
    each later step waits behind the unreviewed step before it."""
    with AuditStore(":memory:") as store:
        hold = store.hold_automation(
            org="default",
            agent_id=triage_agent.id,
            agent_digest=None,
            reason="shadow pilot: 7-day validation against clinicians",
            set_by="u:1",
        )
        decider = engine(triage_agent, store, hold_source=lambda _agent: f"hold {hold['id']}")
        first = decider.decide(REFILL)
        assert first.outcome is Outcome.HUMAN_REVIEW
        assert first.held_from is None
        second = decider.decide(REFILL, after=[first.id])
        assert second.outcome is Outcome.HUMAN_REVIEW
        assert second.held_from is None
        assert second.workflow_run is not None
        assert second.workflow_run.upstream == (
            Upstream(id=first.id, state="waits", version="same"),
        )


def test_a_workflow_run_at_200_decisions_refuses_the_next(triage_agent: Any) -> None:
    """Review Focus 6: once a workflow run holds MAX_RUN (200) decisions, the 201st is refused."""
    with AuditStore(":memory:") as store:
        decider = engine(triage_agent, store)
        first = decider.decide(REFILL)
        # Seed the remaining 199 rows directly in the same workflow run so the test runs fast.
        last_id = first.id
        with store._db.session(exclusive=True) as db:
            for index in range(1, MAX_RUN):
                next_id = str(uuid.uuid4())
                stamp = f"2026-12-04T00:{index // 60:02d}:{index % 60:02d}.000+00:00"
                db.all(
                    "INSERT INTO decisions (id, created_at, agent_id, agent_version, outcome, "
                    "recommendation, priority, confidence, latency_ms, cost_usd, record, "
                    "review_status, org, refused, provider_errors, workflow_run_id, after_ids, "
                    "agent_digest, held_from) VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        next_id,
                        stamp,
                        first.agent_id,
                        first.agent_version,
                        Outcome.AUTO.value,
                        first.recommendation,
                        first.priority.value,
                        first.confidence,
                        first.latency_ms,
                        first.cost_usd,
                        "{}",
                        "not_required",
                        "default",
                        0,
                        0,
                        first.id,
                        _canonical([last_id]),
                        first.agent_digest,
                        None,
                    ),
                )
                last_id = next_id
        with pytest.raises(WorkflowRunRefused) as caught:
            decider.decide(REFILL, after=[last_id])
        assert str(caught.value) == (
            f"workflow run {first.id[:8]} holds {MAX_RUN} decisions, the most one holds"
        )


@pytest.mark.parametrize("mark", [3, 2])
def test_a_read_only_store_refuses_before_workflow_run_rows_or_providers(
    db_target: str, triage_agent: Any, monkeypatch: pytest.MonkeyPatch, mark: int
) -> None:
    """RA-1: `check_writable()` refuses a `read_only=True` store (mark 3 or unmigrated mark 2)
    with `MendariError` before querying `workflow_run_rows` or calling any provider."""
    from tests.support.released import downgrade

    with AuditStore(db_target) as writer:
        first = engine(triage_agent, writer).decide(REFILL)
    if mark == 2:
        downgrade(db_target, "engine", to=2)
    calls = 0

    def spy(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise AssertionError("provider must not run on a read-only store")

    with AuditStore(db_target, read_only=True) as reader:
        decider = engine(triage_agent, reader)
        for provider in decider.providers.values():
            monkeypatch.setattr(provider, "answer", spy)
        with pytest.raises(MendariError, match="read-only"):
            decider.decide(REFILL, after=[first.id])
        assert calls == 0


def test_decide_fhir_refuses_malformed_after_before_reading_linked_resources(
    db_target: str, triage_agent: Any
) -> None:
    """RA-4, R1-1: direct `Decision.decide_fhir(..., links=..., after=...)` rejects invalid
    `after`, missing store with `after`, and unwritable stores (`read_only=True` or unmigrated)
    before performing outbound `links.read(...)` fetches."""
    from mendari.errors import NotMigrated
    from tests.support.released import downgrade
    from tests.test_decide_op import load

    class SpyLinks:
        def __init__(self) -> None:
            self.called = 0

        def read(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            self.called += 1
            return []

    payload = load("triage.json")
    with AuditStore(db_target) as store:
        decider = engine(triage_agent, store)
        first = decider.decide(REFILL)
        for bad_after in (["not-a-uuid"], [""], [first.id] * 17):
            spy = SpyLinks()
            with pytest.raises(WorkflowRunRefused):
                decider.decide_fhir(payload, links=spy, after=bad_after)  # type: ignore[arg-type]
            assert spy.called == 0
    # Valid `after` without a store fails before `links.read(...)`.
    spy = SpyLinks()
    with pytest.raises(MendariError, match="only where decisions are recorded"):
        engine(triage_agent, None).decide_fhir(payload, links=spy, after=[first.id])  # type: ignore[arg-type]
    assert spy.called == 0
    # Mark-3 `read_only=True` store fails before `links.read(...)`, with or without `after`.
    with AuditStore(db_target, read_only=True) as ro3:
        for after_arg in ([first.id], ()):
            spy = SpyLinks()
            with pytest.raises(MendariError, match="read-only"):
                engine(triage_agent, ro3).decide_fhir(payload, links=spy, after=after_arg)  # type: ignore[arg-type]
            assert spy.called == 0
    # Mark-2 store: `read_only=True` and `migrate=False` both fail before `links.read(...)`.
    downgrade(db_target, "engine", to=2)
    with AuditStore(db_target, read_only=True) as ro2:
        for after_arg in ([first.id], ()):
            spy = SpyLinks()
            with pytest.raises(MendariError, match="read-only"):
                engine(triage_agent, ro2).decide_fhir(payload, links=spy, after=after_arg)  # type: ignore[arg-type]
            assert spy.called == 0
    with AuditStore(db_target, migrate=False) as unmigrated:
        for after_arg in ([first.id], ()):
            spy = SpyLinks()
            with pytest.raises(NotMigrated):
                engine(triage_agent, unmigrated).decide_fhir(payload, links=spy, after=after_arg)  # type: ignore[arg-type]
            assert spy.called == 0
