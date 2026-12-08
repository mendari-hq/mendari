# SPDX-License-Identifier: Apache-2.0
"""A stop that moved while a decision was made (ADR-0037, section 1, points 1 and 2).

A decision reads its stops (a hold, its registry approval, its risk approval) before its record
takes the chain's lock. Now the record reads them again under the lock, where they can change
what it writes, and a write that finds a stop it was not decided under does not commit:
`StopsMoved` names what it found, and `Decision` rebuilds the decision with that stop, each by
what it changes, and records it again. The rebuilt decision is the decision made under that
stop from the start, field by field (outcome, record, review status, actions and their
reasons, held texts as notes and `output.held`, drafts, `held_from`), but for its id, its time,
its answers and its usage, which are the same decision's.

Each stop is moved in flight at `decision.record.before`, between the decision's own reads and
its record. A try that meets its own earlier commit first (a cut `COMMIT` that committed, then
a hold, then the retry) is answered as recorded, AUTO, and nothing is rebuilt. A risk
approval's expiry is compared with the very time the write chains, not the database's. A third
`StopsMoved` keeps its usage and is `DecisionUnrecorded`. On SQLite and on Postgres; the hold
under each PHI mode. Every message is synthetic."""

from __future__ import annotations

import shutil
import time
from collections.abc import Callable, Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from mendari import Agent, AuditStore, Decision, load_agent
from mendari.core import clock, failpoints, telemetry, tenancy
from mendari.core.audit import StopsMoved
from mendari.core.decision import ApprovedOverride, DecisionResult
from mendari.core.policy import GovernanceOverride
from mendari.errors import DecisionUnrecorded, StoreBusy
from tests.conftest import message
from tests.test_held_texts import MODES, writing

REFILL = "Could you refill my lisinopril?"  # AUTO: a draft released with it, a contact automated
LETTER = "Please write the letter about my refill."  # HUMAN_REVIEW: two texts; a read released
RUDE = "This message is abusive."  # BLOCK by the agent's own rule, with a text
ORG = tenancy.DEFAULT_ORG


@pytest.fixture
def rebuilt(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each rebuild counted (`mendari.decision.rebuilt`), by the database's kind."""
    counted: list[str] = []
    monkeypatch.setattr(telemetry, "count_rebuilt", counted.append)
    return counted


def served(store: AuditStore, agent: Agent, *, hub: bool = False) -> Decision:
    """`agent` on `store` with the stops a server reads (`server/serving.py`), each read
    afresh: its holds, its registry approval, its risk approval with that approval's id."""

    def held(served_agent: Agent) -> str | None:
        hold = store.hold_for(served_agent.id, served_agent.digest, ORG)
        return None if hold is None else f"hold {hold['id']}"

    def approved(served_agent: Agent) -> bool:
        return store.registry_approval(served_agent.id, served_agent.digest) is not None

    def governance(served_agent: Agent) -> ApprovedOverride | None:
        found = store.active_approval(served_agent.id, served_agent.digest)
        if found is None:
            return None
        override = GovernanceOverride(approved_by=found["approver"], reference=found["reference"])
        return ApprovedOverride(override=override, approval_id=str(found["id"]))

    return Decision(
        agent,
        store=store,
        hold_source=held,
        origin_approval=approved,
        governance_source=governance,
    )


def in_flight(make: Callable[[], Any]) -> Any:
    """Make a stop at `decision.record.before`, once: after the decision read its stops, before
    its record takes the lock."""
    made: list[Any] = []

    def move(name: str, context: Mapping[str, Any]) -> None:
        if not made:
            made.append(make())

    return failpoints.install({"decision.record.before": move})


def kept(store: AuditStore, result: DecisionResult) -> dict[str, Any]:
    """What a decision is, as recorded and as answered, but for what makes it this one: its id,
    its time, its latency and its notes' own ids."""
    found = store.get(result.id)
    assert found is not None
    record = {
        k: v for k, v in found["record"].items() if k not in ("id", "created_at", "latency_ms")
    }
    with store._db.session(exclusive=False) as db:
        events = db.all(
            "SELECT event, payload FROM audit_events WHERE decision_id = ? ORDER BY seq",
            (result.id,),
        )
        notes = db.all("SELECT event FROM notes WHERE decision_id = ? ORDER BY id", (result.id,))
    return {
        "outcome": result.outcome.value,
        "record": record,
        "review_status": found["review_status"],
        "governance": result.governance,
        "held_from": None if result.held_from is None else result.held_from.value,
        "actions": [(a.name, a.disposition, a.reason) for a in result.actions or ()],
        "stored_actions": [(a["name"], a["disposition"], a["reason"]) for a in found["actions"]],
        "events": [row["event"] for row in events],
        "notes": sorted(row["event"] for row in notes),
        "drafts": result.drafts(),
        "written": result.written,
    }


def same_but_its_own(moved: DecisionResult, from_start: DecisionResult, store: AuditStore) -> None:
    assert kept(store, moved) == kept(store, from_start)
    assert moved.answers == from_start.answers and moved.usage == from_start.usage


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return writing(tmp_path)


# -- each stop kind, rebuilt as a decision made under it ------------------------------------------


@pytest.mark.parametrize("mode", list(MODES))
def test_a_hold_set_in_flight_rebuilds_the_decision_as_one_made_under_it(
    db_target: str, folder: Path, mode: str, rebuilt: list[str]
) -> None:
    with AuditStore(db_target, phi=MODES[mode]) as store:
        agent = served(store, load_agent(folder))
        holds: list[str] = []

        def hold() -> None:
            made = store.hold_automation(
                org=None, agent_id=None, agent_digest=None, reason="a synthetic drill", set_by="t"
            )
            holds.append(str(made["id"]))

        with in_flight(hold):
            moved = agent.decide(message(REFILL))
        assert rebuilt == [store._db.kind]
        assert moved.outcome.value == "HUMAN_REVIEW"
        assert f"hold {holds[0]}" in "; ".join(moved.reasons)
        assert [(a.name, a.disposition, a.reason) for a in moved.actions or ()] == [
            ("draft_reply", "released", "with_decision"),
            ("send_template", "held", "awaiting_review"),
        ]
        from_start = agent.decide(message(REFILL))
        same_but_its_own(moved, from_start, store)
        assert store.verify()["ok"] is True and "order" not in store.verify()


def test_a_hold_set_in_flight_holds_the_texts_for_a_person(
    db_target: str, folder: Path, tmp_path: Path, rebuilt: list[str]
) -> None:
    """A shadow decision is never AUTO, but what it would have been is: `held_from` is
    recomputed, and the texts of a decision that now awaits a person are held as notes."""
    with AuditStore(db_target) as store:
        agent = served(store, load_agent(folder))
        with in_flight(
            lambda: store.hold_automation(
                org=ORG, agent_id=None, agent_digest=None, reason="a synthetic drill", set_by="t"
            )
        ):
            shadow = agent.decide(message(REFILL), shadow=True)
        assert shadow.outcome.value == "HUMAN_REVIEW" and shadow.held_from is not None
        assert shadow.held_from.value == "HUMAN_REVIEW" and rebuilt == [store._db.kind]
        same_but_its_own(shadow, agent.decide(message(REFILL), shadow=True), store)


def pulled_and_approved(store: AuditStore, folder: Path) -> tuple[Agent, dict[str, Any]]:
    agent = load_agent(folder, origin="hub")
    approval = store.approve_registry_agent(
        agent_id=agent.id,
        agent_digest=agent.digest,
        registry="https://registry.test",
        approver="CMIO",
        reference="committee-1",
    )
    return agent, approval


@pytest.mark.parametrize("text", [REFILL, LETTER, RUDE])
def test_a_registry_approval_revoked_in_flight_rebuilds_what_it_vouched_for(
    db_target: str, folder: Path, text: str, rebuilt: list[str]
) -> None:
    """Revoked in flight: an AUTO decision is rebuilt as one nobody vouched for; a HUMAN_REVIEW
    decision whose read was released `with_decision` has it held; a BLOCK by the agent's own
    rule goes to a person (`blocks_to_person`), since a BLOCK is final and seen by nobody."""
    with AuditStore(db_target) as store:
        agent, approval = pulled_and_approved(store, folder)
        decision = served(store, agent)
        with in_flight(lambda: store.revoke_registry_approval(approval["id"], revoked_by="CMIO")):
            moved = decision.decide(message(text))
        assert rebuilt == [store._db.kind]
        assert moved.outcome.value == "HUMAN_REVIEW"
        assert all(a.disposition != "released" for a in moved.actions or ())
        from_start = decision.decide(message(text))
        same_but_its_own(moved, from_start, store)


def test_a_refused_inputs_block_reads_no_stop(
    db_target: str, folder: Path, rebuilt: list[str]
) -> None:
    with AuditStore(db_target) as store:
        agent, approval = pulled_and_approved(store, folder)
        decision = served(store, agent)
        with in_flight(lambda: store.revoke_registry_approval(approval["id"], revoked_by="CMIO")):
            refused = decision.decide({"not_a_message": 1})
        assert refused.outcome.value == "BLOCK" and refused.rule is None and rebuilt == []


def risky(base: Path, level: int = 2) -> Agent:
    target = base / f"risk-{level}"
    shutil.copytree(writing(base), target)
    raw = yaml.safe_load((target / "agent.yaml").read_text())
    raw["risk"]["level"] = level
    (target / "agent.yaml").write_text(yaml.safe_dump(raw, sort_keys=False))
    return load_agent(target)


def approve(store: AuditStore, agent: Agent, reference: str, expires: str) -> dict[str, Any]:
    return store.approve_automation(
        agent_id=agent.id,
        agent_digest=agent.digest,
        risk_level=2,
        approver="CMIO",
        reference=reference,
        expires_at=expires,
    )


def hence(**delta: float) -> str:
    return (clock.utc_now() + timedelta(**delta)).isoformat(timespec="seconds")


def test_a_risk_approval_revoked_in_flight_rebuilds_the_decision_without_its_override(
    db_target: str, tmp_path: Path, rebuilt: list[str]
) -> None:
    with AuditStore(db_target) as store:
        agent = risky(tmp_path)
        approval = approve(store, agent, "AI-committee-1", hence(days=30))
        decision = served(store, agent)
        with in_flight(lambda: store.revoke_approval(approval["id"], revoked_by="CMIO")):
            moved = decision.decide(message(REFILL))
        assert rebuilt == [store._db.kind]
        assert moved.outcome.value == "HUMAN_REVIEW" and moved.governance is None
        assert "risk level 2 requires human review" in "; ".join(moved.reasons)
        same_but_its_own(moved, decision.decide(message(REFILL)), store)


def test_a_risk_approval_replaced_in_flight_rebuilds_the_decision_with_the_new_override(
    db_target: str, tmp_path: Path, rebuilt: list[str]
) -> None:
    with AuditStore(db_target) as store:
        agent = risky(tmp_path)
        first = approve(store, agent, "AI-committee-1", hence(days=30))
        decision = served(store, agent)

        def replaced() -> None:
            approve(store, agent, "AI-committee-2", hence(days=60))
            store.revoke_approval(first["id"], revoked_by="CMIO")

        with in_flight(replaced):
            moved = decision.decide(message(REFILL))
        assert rebuilt == [store._db.kind]
        assert moved.outcome.value == "AUTO"
        assert moved.governance == {
            "approved_by": "CMIO",
            "reference": "AI-committee-2",
            "allow_auto": True,
        }
        same_but_its_own(moved, decision.decide(message(REFILL)), store)


def test_the_opening_read_and_active_approval_pick_the_latest_expiring_approval(
    db_target: str, tmp_path: Path, rebuilt: list[str]
) -> None:
    """Two approvals in force: both reads take the one that expires last, whichever was made
    last, so a decision made under it finds nothing moved."""
    with AuditStore(db_target) as store:
        agent = risky(tmp_path)
        longer = approve(store, agent, "AI-committee-long", hence(days=60))
        approve(store, agent, "AI-committee-short", hence(days=10))
        found = store.active_approval(agent.id, agent.digest)
        assert found is not None and found["id"] == longer["id"]
        made = served(store, agent).decide(message(REFILL))
        assert made.outcome.value == "AUTO" and rebuilt == []
        assert made.governance is not None and made.governance["reference"] == "AI-committee-long"


def test_an_approvals_expiry_is_compared_with_the_time_the_write_chains(
    db_target: str, tmp_path: Path, rebuilt: list[str]
) -> None:
    """The chain's head is later than the database's time (an event chained on a clock ahead of
    it): the next write is stamped with the head's time (`clock.chain_timestamp`). An approval
    that expires between the two is in force by the database's time and not by the chain's, so
    the decision made under it is rebuilt without it."""
    with AuditStore(db_target) as store:
        agent = risky(tmp_path)
        approve(store, agent, "AI-committee-1", hence(hours=1))
        ahead = clock.utc_now() + timedelta(hours=2)
        with clock.override(utc=lambda: ahead, monotonic=time.monotonic, chain_uses_clock=True):
            store.hold_automation(  # chained two hours ahead; it covers another agent
                org=None, agent_id="mendari-test/another", agent_digest=None, reason="r", set_by="t"
            )
        moved = served(store, agent).decide(message(REFILL))
        assert rebuilt == [store._db.kind]
        assert moved.outcome.value == "HUMAN_REVIEW" and moved.governance is None
        found = store.get(moved.id)
        assert found is not None and found["created_at"] is not None


@pytest.mark.parametrize("org", ["Acme_Health", "Acme:Health", "o'rg"])
def test_an_organization_named_in_another_form_reads_its_stops(
    db_target: str, tmp_path: Path, org: str, rebuilt: list[str]
) -> None:
    """The organization a request acts for need not be an `ORG_ID` (an OIDC claim outside
    memberships, a SMART registration's): its stops are read under the lock all the same, by
    its bytes, and a decision is made and recorded, never refused. A hold on that organization
    set in flight rebuilds it; one on another organization does not."""
    with AuditStore(db_target) as store, tenancy.acting_for(org):
        agent = risky(tmp_path)
        approve(store, agent, "AI-committee-1", hence(days=30))
        decision = served(store, agent)
        made = decision.decide(message(REFILL))
        assert made.outcome.value == "AUTO" and rebuilt == []
        found = store.get(made.id)
        assert found is not None and found["org"] == org
        with in_flight(
            lambda: store.hold_automation(
                org=org.lower() + "x", agent_id=None, agent_digest=None, reason="r", set_by="t"
            )
        ):
            assert decision.decide(message(REFILL)).outcome.value == "AUTO" and rebuilt == []
        with in_flight(
            lambda: store.hold_automation(
                org=org, agent_id=None, agent_digest=None, reason="a drill", set_by="t"
            )
        ):
            moved = decision.decide(message(REFILL))
        assert moved.outcome.value == "HUMAN_REVIEW" and rebuilt == [store._db.kind]
        answer = decision.authorize_action(made.id, "assign_queue", {"queue": "refill"})
        assert (answer["disposition"], answer["reason"]) == ("blocked", "not_automated")
        assert store.verify()["ok"] is True


# -- the earlier commit first ---------------------------------------------------------------------


def test_a_cut_commit_then_a_hold_then_the_retry_is_answered_as_recorded_and_not_rebuilt(
    db_target: str, folder: Path, rebuilt: list[str]
) -> None:
    """The record's `COMMIT` committed and its answer was lost; a hold committed then; the try
    again finds the hold under the lock, but its own commit first: the decision is recorded as
    it was decided, AUTO, legitimately before the hold. Nothing is rebuilt, and nothing is
    recorded twice."""
    with AuditStore(db_target) as store:
        agent = served(store, load_agent(folder))
        state = {"recording": False, "armed": False, "cut": False}

        def recording(name: str, context: Mapping[str, Any]) -> None:
            state["recording"] = name == "decision.record.before"

        def writing(name: str, context: Mapping[str, Any]) -> None:
            # The record's own write (it inserts the chained rows), not a read of the store a
            # backend commits on its way there.
            if state["recording"] and "INSERT INTO audit_events" in str(context.get("sql", "")):
                state["armed"] = True

        def cut(name: str, context: Mapping[str, Any]) -> None:
            if state["armed"] and not state["cut"]:
                state["cut"] = True
                store.hold_automation(
                    org=None, agent_id=None, agent_digest=None, reason="a drill", set_by="t"
                )
                raise StoreBusy("statement")  # the answer lost; the write kept

        actions = {"decision.record.before": recording, "decision.record.after": recording}
        points = {**actions, "db.statement.before": writing, "db.commit.after": cut}
        with failpoints.install(points):
            made = agent.decide(message(REFILL))
        assert state["cut"] and rebuilt == []
        assert made.outcome.value == "AUTO"
        found = store.get(made.id)
        assert found is not None and found["outcome"] == "AUTO"
        with store._db.session(exclusive=False) as db:
            counted = db.one("SELECT COUNT(*) AS n FROM decisions")
        assert counted is not None and counted["n"] == 1
        assert store.verify()["ok"] is True


def test_a_third_stops_moved_keeps_its_usage_and_is_unrecorded(
    db_target: str, folder: Path, monkeypatch: pytest.MonkeyPatch, rebuilt: list[str]
) -> None:
    """Each rebuild comes from a stop committed after the last read (a risk approval replaced
    again included), and the second rebuild is the last. A record planted to find one every
    time is answered as a busy store's last refusal: nothing recorded, what the decision used
    written to the usage ledger, and `DecisionUnrecorded` (a 503 that asks for it again), not
    an internal error."""
    with AuditStore(db_target) as store:
        agent = served(store, load_agent(folder))
        kept: list[str] = []

        def always(*given: Any, **named: Any) -> None:
            raise StopsMoved(hold="h-planted")

        monkeypatch.setattr(AuditStore, "record", always)
        monkeypatch.setattr(store, "add_usage", lambda purpose, usage: kept.append(purpose))
        with pytest.raises(DecisionUnrecorded) as refused:
            agent.decide(message(REFILL))
        assert refused.value.wait == "lock" and refused.value.calls_unkept == 0
        assert len(rebuilt) == 2 and kept == ["decision"]
        with store._db.session(exclusive=False) as db:
            counted = db.one("SELECT COUNT(*) AS n FROM decisions")
        assert counted is not None and counted["n"] == 0


def test_a_decision_that_reads_no_stop_is_not_rebuilt(
    db_target: str, folder: Path, rebuilt: list[str]
) -> None:
    """A Decision given no source of holds or approvals (the command line's without a store's
    trail, a test's) reads none under the lock either: nothing it was decided under can move."""
    with AuditStore(db_target) as store:
        agent = Decision.from_path(folder, store=store)
        with in_flight(
            lambda: store.hold_automation(
                org=None, agent_id=None, agent_digest=None, reason="a drill", set_by="t"
            )
        ):
            made = agent.decide(message(REFILL))
        assert made.outcome.value == "AUTO" and rebuilt == []
