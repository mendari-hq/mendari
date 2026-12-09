# SPDX-License-Identifier: Apache-2.0
"""`check_stop_order` refuses what it is there to refuse (ADR-0031, section 4; ADR-0037,
section 1, point 8: moved from the simulator's reference model into the product, as
`core/audit/_order.py`, where `audit verify` runs it).

Inside the state machine a decision made under a hold fails the model's own assertion first, so
nothing there ever shows the checker refusing a chain: a checker that passed everything would
pass too. Wave E2's simulator rests on it to catch the three hold faults of 0.3.0, where a hold
is in force and a decision is automated all the same. So here real chains hold exactly that,
made with a `Decision` that sees no hold (no `hold_source`: what a stale per-process cache
amounts to): an automated decision after a hold of each scope, and an action with an effect
released after one. And chains it must pass: after the hold is lifted, under a hold that covers
another organization, agent or version, a read released under a hold, a person's release under
one."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore, Decision
from mendari.core.audit._order import check_stop_order
from tests.conftest import message
from tests.sim.reference_model import AGENT, ORG
from tests.test_action_audit import REFILL, chained
from tests.test_held_texts import LETTER, writing


@pytest.fixture
def blind(tmp_path: Path) -> Decision:
    """The fixture agent on a store, deciding with no hold in sight."""
    return Decision.from_path(writing(tmp_path), store=AuditStore(":memory:"))


def passed(blind: Decision, *ids: str) -> bool:
    """Whether the chain as it stands keeps the order of its holds."""
    store = blind.store
    assert store is not None
    rows: dict[str, dict[str, Any]] = {}
    for ident in ids:
        found = store.get(ident)
        assert found is not None
        rows[ident] = found
    return check_stop_order(chained(store), rows) == []


def hold(blind: Decision, **scope: str | None) -> str:
    store = blind.store
    assert store is not None
    wide: dict[str, str | None] = {"org": None, "agent_id": None, "agent_digest": None}
    made = store.hold_automation(reason="a synthetic drill", set_by="test", **{**wide, **scope})
    return str(made["id"])


@pytest.mark.parametrize(
    "scope",
    [
        {},
        {"org": ORG},
        {"org": ORG, "agent_id": AGENT},
        {"agent_id": AGENT},
        {"org": ORG, "agent_id": AGENT, "agent_digest": "its own"},
        {"agent_id": AGENT, "agent_digest": "its own"},
    ],
)
def test_an_automated_decision_after_a_hold_that_covers_it_is_refused(
    blind: Decision, scope: dict[str, str | None]
) -> None:
    if "agent_digest" in scope:
        scope = {**scope, "agent_digest": blind.agent.digest}
    before = blind.decide(message(REFILL))  # automated before any hold: nothing to refuse
    assert before.outcome.value == "AUTO" and passed(blind, before.id)
    hold(blind, **scope)
    assert passed(blind, before.id)  # a hold says nothing of what was decided before it
    made = blind.decide(message(REFILL))
    assert made.outcome.value == "AUTO"
    assert not passed(blind, before.id, made.id)


@pytest.mark.parametrize(
    "scope",
    [
        {"org": "another-organization"},
        {"agent_id": "mendari-test/another"},
        {"agent_id": AGENT, "agent_digest": "sha256:" + "0" * 64},
        {"org": "another-organization", "agent_id": AGENT},
    ],
)
def test_a_hold_that_covers_another_organization_agent_or_version_refuses_nothing(
    blind: Decision, scope: dict[str, str | None]
) -> None:
    hold(blind, **scope)
    made = blind.decide(message(REFILL))
    assert made.outcome.value == "AUTO" and passed(blind, made.id)


def test_a_decision_after_the_hold_is_lifted_is_passed_and_a_second_hold_is_seen(
    blind: Decision,
) -> None:
    store = blind.store
    assert store is not None
    first = hold(blind)
    assert store.lift_hold(first, lifted_by="test", org=None)
    made = blind.decide(message(REFILL))
    assert made.outcome.value == "AUTO" and passed(blind, made.id)
    second = hold(blind, org=ORG)
    hold(blind, agent_id="mendari-test/another")  # in force, and covers nothing here
    assert store.lift_hold(second, lifted_by="test", org=None)
    after = blind.decide(message(REFILL))
    assert passed(blind, made.id, after.id)
    hold(blind, agent_id=AGENT)
    late = blind.decide(message(REFILL))
    assert not passed(blind, made.id, after.id, late.id)


def test_an_action_with_an_effect_released_after_a_hold_is_refused_and_a_read_is_not(
    blind: Decision,
) -> None:
    made = blind.decide(message(REFILL))  # automated, before any hold
    hold(blind)
    read = blind.authorize_action(made.id, "look_up_medications", {})
    assert (read["effect"], read["disposition"]) == ("read", "released")
    assert passed(blind, made.id)  # a read changes nothing: a hold does not stop it
    write = blind.authorize_action(made.id, "assign_queue", {"queue": "front_desk"})
    assert (write["effect"], write["disposition"], write["reason"]) == (
        "write",
        "released",
        "automated",
    )
    assert not passed(blind, made.id)


def test_what_a_reviewer_releases_under_a_hold_is_a_person_s_and_is_passed(
    blind: Decision,
) -> None:
    store = blind.store
    assert store is not None
    waits = blind.decide(message(LETTER))  # goes to a person: a write and a contact held
    assert waits.outcome.value == "HUMAN_REVIEW"
    hold(blind)
    found = store.get(waits.id)
    assert found is not None
    held = [action["id"] for action in found["actions"] if action["disposition"] == "held"]
    assert len(held) == 2
    answer = store.resolve_review(
        waits.id,
        final_label="refill",
        reviewer="a reviewer",
        texts={"chart_note": "release", "reply_draft": "release"},
        release_actions=held,
    )
    assert {action["disposition"] for action in answer["actions"]} == {"released"}
    assert passed(blind, waits.id)


def test_the_checker_reads_a_decision_s_own_organization_agent_and_version() -> None:
    """On events alone: which decision a hold covers is read from the decision's row, and an
    action's release is its own event's (`disposition`, `effect`)."""
    rows = {
        "d1": {"outcome": "AUTO", "org": "a", "agent_id": "x/y", "agent_digest": "v1"},
        "d2": {"outcome": "HUMAN_REVIEW", "org": "a", "agent_id": "x/y", "agent_digest": "v1"},
    }
    held = {"id": "h1", "org": "a", "agent_id": "x/y", "agent_digest": "v1"}

    def chain(*events: tuple[str, str, dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {"event": kind, "decision_id": ident, "payload": body} for kind, ident, body in events
        ]

    stop = ("automation.held", "hold:h1", held)
    lift = ("automation.lifted", "hold:h1", {"id": "h1"})
    made: tuple[str, str, dict[str, Any]] = ("decision.created", "d1", {})
    waits: tuple[str, str, dict[str, Any]] = ("decision.created", "d2", {})

    def asked(disposition: str, effect: str, ident: str = "d2") -> tuple[str, str, dict[str, Any]]:
        # Released on the decision's own word (`automated`) where its gate is `auto`; a read
        # or a draft is released with the decision (`with_decision`), which a hold does not stop.
        reason = {"read": "with_decision", "draft": "with_decision"}.get(effect, "automated")
        payload = {"disposition": disposition, "effect": effect, "reason": reason}
        return "action.proposed", ident, payload

    def passes(*events: tuple[str, str, dict[str, Any]]) -> bool:
        return check_stop_order(chain(*events), rows) == []

    assert passes(made, stop, waits, lift, made)
    assert passes(stop, asked("held", "write"), asked("blocked", "order"))
    assert passes(stop, asked("released", "read"), asked("released", "draft"))
    for effect in ("write", "contact"):
        assert not passes(stop, asked("released", effect))
        assert passes(stop, lift, asked("released", effect))
    assert not passes(stop, made)
    for other in ({"org": "b"}, {"agent_id": "x/z"}, {"agent_digest": "v2"}):
        assert passes(("automation.held", "hold:h1", {**held, **other}), made)
    for wider in ({"org": None}, {"agent_id": None, "agent_digest": None}):
        assert not passes(("automation.held", "hold:h1", {**held, **wider}), made)
    # An online action's start (ADR-0037, section 5) is held to what its release by automation
    # was: past a hold, a finding; a person's release stands.
    contact = ("action.proposed", "d1", {**asked("released", "contact", "d1")[2], "action_id": "a"})
    confirmed = ("action.proposed", "d1", {**contact[2], "reason": "confirmed"})
    begun = ("action.started", "d1", {"action_id": "a", "start_id": "s", "runner": "r"})
    assert passes(contact, begun) and passes(contact, stop, lift, begun)
    assert not passes(contact, stop, begun)
    assert passes(confirmed, stop, begun)
