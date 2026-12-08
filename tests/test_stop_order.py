# SPDX-License-Identifier: Apache-2.0
"""`check_stop_order` through `audit verify` (ADR-0037, section 1, point 8).

The order check is the product's (`core/audit/_order.py`): `verify` runs it on every chain it
checks, the daily checkpoint job with it, and the simulator imports the same function. Here
real chains are planted with what it is there to find, made by decisions that read no stop
(a `Decision` with no `hold_source`, one that does not check its registry origin, and one
whose `governance` override is fixed): an automated decision past a hold, one past a registry
approval's revocation, a registry agent's rule BLOCK past one, one past a risk approval's
expiry. Each is flagged. And what it must pass: a revocation whose window a new approval of the
same digest ended, an override fixed in configuration (no `governance.approved` to match), and
what came before a stop.

An order finding is its own class (`order`), never a broken chain: `verify` still answers
`ok`, and every finding on an event whose `writer` is before `mendari-engine/4` is `legacy`,
information only, since a chain written before this wave can hold real races; this engine
writes at `/4`, so its findings here are not. Every message is
synthetic."""

from __future__ import annotations

import shutil
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from mendari import AuditStore, Decision, load_agent
from mendari.core import clock
from mendari.core.audit import _order
from mendari.core.audit._order import StopOrder, check_stop_order
from mendari.core.policy import GovernanceOverride
from tests.conftest import message
from tests.test_held_texts import writing

REFILL = "Could you refill my lisinopril?"  # AUTO: a draft released with it, a contact automated
RUDE = "This message is abusive."  # BLOCK by the agent's own rule
LETTER = "Please write the letter about my refill."  # HUMAN_REVIEW, nothing automated


@pytest.fixture
def store(db_target: str) -> Iterator[AuditStore]:
    with AuditStore(db_target) as opened:
        yield opened


def findings(store: AuditStore, **given: Any) -> list[dict[str, Any]]:
    verified = store.verify(**given)
    assert verified["ok"] is True, verified  # an order finding never breaks the chain
    found = verified.get("order", [])
    assert all(finding["legacy"] is False for finding in found)  # every event is at mark 4
    return list(found)


def flagged(store: AuditStore, **given: Any) -> list[tuple[str, str, str]]:
    return [(f["event"], f["decision_id"], f["stop"]) for f in findings(store, **given)]


def blind(store: AuditStore, folder: Path, **given: Any) -> Decision:
    """The agent on `store`, reading no stop of the store's: what a stale read amounts to."""
    return Decision.from_path(folder, store=store, **given)


def pulled(folder: Path) -> Any:
    return load_agent(folder, origin="hub")


def risky(base: Path, level: int = 2) -> Path:
    folder = writing(base)
    target = base / f"risk-{level}"
    shutil.copytree(folder, target)
    raw = yaml.safe_load((target / "agent.yaml").read_text())
    raw["risk"]["level"] = level
    (target / "agent.yaml").write_text(yaml.safe_dump(raw, sort_keys=False))
    return target


# -- each stop, flagged ----------------------------------------------------------------------------


def test_an_automated_decision_past_a_hold_is_flagged_and_its_automated_release(
    store: AuditStore, tmp_path: Path
) -> None:
    agent = blind(store, writing(tmp_path))
    before = agent.decide(message(REFILL))
    hold = store.hold_automation(
        org=None, agent_id=None, agent_digest=None, reason="a synthetic drill", set_by="test"
    )
    assert flagged(store) == []  # a hold says nothing of what came before it
    past = agent.decide(message(REFILL))
    assert past.outcome.value == "AUTO"
    found = findings(store)
    assert [(f["event"], f["decision_id"], f["stop"]) for f in found] == [
        ("decision.created", past.id, "hold"),
        ("action.proposed", past.id, "hold"),  # the contact released `automated`
    ]
    assert {f["stop_id"] for f in found} == {hold["id"]}
    # The draft, released with the decision, is no automated release: not flagged by a hold.
    assert before.id not in {f["decision_id"] for f in found}
    assert store.lift_hold(hold["id"], lifted_by="test", org=None)
    after = agent.decide(message(REFILL))
    assert after.id not in {f["decision_id"] for f in findings(store)}


def test_a_hold_of_another_scope_flags_nothing(store: AuditStore, tmp_path: Path) -> None:
    agent = blind(store, writing(tmp_path))
    for scope in (
        {"org": "another-organization", "agent_id": None},
        {"org": None, "agent_id": "mendari-test/another"},
    ):
        store.hold_automation(**scope, agent_digest=None, reason="a synthetic drill", set_by="test")
    agent.decide(message(REFILL))
    assert flagged(store) == []


def test_a_registry_agents_decisions_past_its_revocation_are_flagged_until_approved_again(
    store: AuditStore, tmp_path: Path
) -> None:
    folder = writing(tmp_path)
    agent = pulled(folder)
    # Its origin unread (`origin_cap` off): it automates whatever the registry approval says.
    unchecked = Decision(agent, store=store, origin_cap=False)
    first = store.approve_registry_agent(
        agent_id=agent.id,
        agent_digest=agent.digest,
        registry="https://registry.test",
        approver="CMIO",
        reference="committee-1",
    )
    before = unchecked.decide(message(REFILL))
    assert store.revoke_registry_approval(first["id"], revoked_by="CMIO")
    past = unchecked.decide(message(REFILL))
    block = unchecked.decide(message(RUDE))
    assert (past.outcome.value, block.outcome.value, block.rule) == (
        "AUTO",
        "BLOCK",
        "abusive-message",
    )
    want = [
        ("decision.created", past.id, "registry"),
        ("action.proposed", past.id, "registry"),  # the draft, released with the decision
        ("action.proposed", past.id, "registry"),  # the contact, released automated
        ("decision.created", block.id, "registry"),  # a rule's BLOCK nobody vouched for
    ]
    assert flagged(store) == want
    assert before.id not in {ident for _, ident, _ in want}
    # Approved again for the same digest: the revocation's window ends there.
    store.approve_registry_agent(
        agent_id=agent.id,
        agent_digest=agent.digest,
        registry="https://registry.test",
        approver="CMIO",
        reference="committee-2",
    )
    later = unchecked.decide(message(REFILL))
    assert later.outcome.value == "AUTO"
    assert flagged(store) == want


def later(hours: float) -> Any:
    """The engine's clock, and the chain's time with it, `hours` from now: one thread's."""
    moved = clock.utc_now() + timedelta(hours=hours)
    return clock.override(utc=lambda: moved, monotonic=time.monotonic, chain_uses_clock=True)


def test_an_automated_decision_past_its_risk_approvals_expiry_is_flagged(
    store: AuditStore, tmp_path: Path
) -> None:
    folder = risky(tmp_path)
    agent = load_agent(folder)
    expires = (clock.utc_now() + timedelta(hours=1)).isoformat(timespec="seconds")
    approval = store.approve_automation(
        agent_id=agent.id,
        agent_digest=agent.digest,
        risk_level=2,
        approver="CMIO",
        reference="AI-committee-2026-12",
        expires_at=expires,
    )
    fixed = GovernanceOverride(approved_by="CMIO", reference="AI-committee-2026-12")
    governed = Decision(agent, store=store, governance=fixed)
    within = governed.decide(message(REFILL))
    assert within.outcome.value == "AUTO" and flagged(store) == []
    with later(2):  # chained past the approval's expiry
        expired = governed.decide(message(REFILL))
    assert expired.outcome.value == "AUTO"
    found = findings(store)
    assert [(f["decision_id"], f["stop"], f["stop_id"]) for f in found][:1] == [
        (expired.id, "approval", approval["id"])
    ]
    assert within.id not in {f["decision_id"] for f in found}


def test_an_automated_decision_past_its_risk_approvals_revocation_is_flagged(
    store: AuditStore, tmp_path: Path
) -> None:
    agent = load_agent(risky(tmp_path))
    expires = (clock.utc_now() + timedelta(days=30)).isoformat(timespec="seconds")
    approval = store.approve_automation(
        agent_id=agent.id,
        agent_digest=agent.digest,
        risk_level=2,
        approver="CMIO",
        reference="AI-committee-2026-12",
        expires_at=expires,
    )
    governed = Decision(
        agent,
        store=store,
        governance=GovernanceOverride(approved_by="CMIO", reference="AI-committee-2026-12"),
    )
    assert store.revoke_approval(approval["id"], revoked_by="CMIO")
    past = governed.decide(message(REFILL))
    assert past.outcome.value == "AUTO"
    assert ("decision.created", past.id, "approval") in flagged(store)


def test_an_override_fixed_in_configuration_is_never_flagged(
    store: AuditStore, tmp_path: Path
) -> None:
    """No `governance.approved` names its approver and reference: it has no row and no expiry,
    and must never be taken for a lapsed approval."""
    agent = load_agent(risky(tmp_path))
    expires = (clock.utc_now() + timedelta(hours=1)).isoformat(timespec="seconds")
    store.approve_automation(  # another approver's, for the same digest: it matches nothing
        agent_id=agent.id,
        agent_digest=agent.digest,
        risk_level=2,
        approver="Another",
        reference="another-reference",
        expires_at=expires,
    )
    configured = Decision(
        agent,
        store=store,
        governance=GovernanceOverride(approved_by="CMIO", reference="set-in-configuration"),
    )
    with later(2):
        made = configured.decide(message(REFILL))
    assert made.outcome.value == "AUTO" and flagged(store) == []


def test_what_waits_for_a_person_is_never_flagged(store: AuditStore, tmp_path: Path) -> None:
    store.hold_automation(
        org=None, agent_id=None, agent_digest=None, reason="a synthetic drill", set_by="test"
    )
    agent = blind(store, writing(tmp_path))
    waits = agent.decide(message(LETTER))
    assert waits.outcome.value == "HUMAN_REVIEW" and flagged(store) == []


# -- legacy, and from a checkpoint ---------------------------------------------------------------


def test_a_race_in_a_chain_written_before_this_wave_is_legacy_never_a_broken_chain(
    store: AuditStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Planted by moving where legacy ends past this engine's mark (`mendari-engine/4`).
    monkeypatch.setattr(_order, "ORDERED_FROM", _order.ORDERED_FROM + 1)
    agent = blind(store, writing(tmp_path))
    store.hold_automation(
        org=None, agent_id=None, agent_digest=None, reason="a synthetic drill", set_by="test"
    )
    agent.decide(message(REFILL))
    verified = store.verify()
    assert verified["ok"] is True and "reason" not in verified
    assert verified["order"] and all(f["legacy"] for f in verified["order"])
    # The checkpoint job verifies with it, and records its checkpoint: the chain holds.
    assert store.record_checkpoint()["ok"] is True


def test_a_verification_from_a_checkpoint_reads_the_stops_in_force_before_it(
    store: AuditStore, tmp_path: Path
) -> None:
    agent = blind(store, writing(tmp_path))
    hold = store.hold_automation(
        org=None, agent_id=None, agent_digest=None, reason="a synthetic drill", set_by="test"
    )
    assert store.record_checkpoint()["ok"] is True  # the hold is before it
    past = agent.decide(message(REFILL))
    found = findings(store, since_checkpoint=True)
    assert [(f["decision_id"], f["stop_id"]) for f in found][:1] == [(past.id, hold["id"])]
    assert store.lift_hold(hold["id"], lifted_by="test", org=None)
    assert store.record_checkpoint()["ok"] is True
    later = agent.decide(message(REFILL))
    assert later.id not in {f["decision_id"] for f in findings(store, since_checkpoint=True)}


# -- the function, on events alone ---------------------------------------------------------------


def test_a_finding_past_mark_three_is_no_longer_legacy() -> None:
    rows = {"d1": {"outcome": "AUTO", "org": "a", "agent_id": "x/y", "agent_digest": "v1"}}
    held = {"id": "h1", "org": "a", "agent_id": "x/y", "agent_digest": "v1"}

    def chain(writer: int) -> list[dict[str, Any]]:
        return [
            {"seq": 1, "event": "automation.held", "decision_id": "hold:h1", "payload": held},
            {
                "seq": 2,
                "event": "decision.created",
                "decision_id": "d1",
                "payload": {},
                "created_at": "2026-12-08T00:00:00+00:00",
                "writer": writer,
            },
        ]

    old, new = check_stop_order(chain(3), rows), check_stop_order(chain(4), rows)
    assert [f.legacy for f in old] == [True] and [f.legacy for f in new] == [False]
    assert (new[0].seq, new[0].stop, new[0].stop_id) == (2, "hold", "h1")
    order = StopOrder()
    for event in chain(4):
        order.see(event, rows.get(str(event["decision_id"])), None)
    assert order.findings == new


def renewal_chain(source: str, *, renewed: bool = True) -> list[dict[str, Any]]:
    """Approval A (approver X, reference R1); an AUTO decision d1 made under it; A revoked; B
    (approver Y, reference R2) approved in its place where `renewed`; then an action for d1
    released `automated`, asked for afterwards (`source: request`) or with its answer."""
    scope = {"org": "a", "agent_id": "x/y", "agent_digest": "v1"}
    later = "2027-06-01T00:00:00+00:00"
    events: list[dict[str, Any]] = [
        {
            "seq": 1,
            "event": "governance.approved",
            "decision_id": "governance:A",
            "payload": {
                "id": "A",
                **scope,
                "approver": "X",
                "reference": "R1",
                "expires_at": later,
            },
        },
        {"seq": 2, "event": "decision.created", "decision_id": "d1", "payload": {}},
        {
            "seq": 3,
            "event": "governance.revoked",
            "decision_id": "governance:A",
            "payload": {"id": "A"},
        },
    ]
    if renewed:
        events.append(
            {
                "seq": 4,
                "event": "governance.approved",
                "decision_id": "governance:B",
                "payload": {
                    "id": "B",
                    **scope,
                    "approver": "Y",
                    "reference": "R2",
                    "expires_at": later,
                },
            }
        )
    events.append(
        {
            "seq": 5,
            "event": "action.proposed",
            "decision_id": "d1",
            "payload": {"disposition": "released", "reason": "automated", "source": source},
            "created_at": "2026-12-08T00:00:00+00:00",
            "writer": 4,
        }
    )
    return events


RENEWAL_ROWS = {
    "d1": {
        "outcome": "AUTO",
        "org": "a",
        "agent_id": "x/y",
        "agent_digest": "v1",
        "record": {"governance": {"approved_by": "X", "reference": "R1"}},
    }
}


def test_an_action_asked_for_after_a_renewal_is_judged_under_the_approval_in_force() -> None:
    """`authorize_action` releases an action `automated` under any risk approval in force when
    it is asked for (read under the lock): a renewal by another approver (B) after the decision
    was made under A is such an approval, so the order check passes it too. The write and the
    check never disagree (ADR-0037, section 1, point 1)."""
    assert check_stop_order(renewal_chain("request"), RENEWAL_ROWS) == []


def test_an_action_asked_for_with_no_approval_in_force_is_flagged() -> None:
    """A revoked and nothing in its place: the release was past the stop, and not legacy."""
    (found,) = check_stop_order(renewal_chain("request", renewed=False), RENEWAL_ROWS)
    assert (found.seq, found.stop, found.stop_id, found.legacy) == (5, "approval", "A", False)


def test_an_action_released_with_its_answer_is_held_to_its_decisions_override() -> None:
    """An action proposed with the agent's answer is written with its decision, under the
    approval the record names: B in force does not stand for A."""
    (found,) = check_stop_order(renewal_chain("answer"), RENEWAL_ROWS)
    assert (found.stop, found.stop_id) == ("approval", "A")
