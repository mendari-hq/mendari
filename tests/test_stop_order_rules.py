# SPDX-License-Identifier: Apache-2.0
"""`check_stop_order`'s rules on events alone (ADR-0037, section 1, point 8), each at its edge.

`tests/test_stop_order.py` plants real chains through `audit verify`; this reads the function
(`core/audit/_order.py`, measured by mutation with the gate code) on synthetic events: which
event a stop covers, an online action's start held to its release, a risk approval's expiry at
its instant and in any offset, the rule BLOCK a revocation stops, a writer's mark, and what a
payload or a record that is no object is read as. Every event and id is synthetic."""

from __future__ import annotations

from typing import Any

import pytest

from mendari.core.audit import _order
from mendari.core.audit._order import OrderFinding, StopOrder, check_stop_order

SCOPE = {"org": "a", "agent_id": "x/y", "agent_digest": "v1"}
NOW = "2026-12-08T00:00:00+00:00"


def row(outcome: str = "AUTO", record: Any = None) -> dict[str, Any]:
    found: dict[str, Any] = {"outcome": outcome, **SCOPE}
    if record is not None:
        found["record"] = record
    return found


def event(seq: int | None, kind: str, decision: str, payload: Any = None) -> dict[str, Any]:
    found: dict[str, Any] = {
        "event": kind,
        "decision_id": decision,
        "payload": {} if payload is None else payload,
        "created_at": NOW,
        "writer": 4,
    }
    if seq is not None:
        found["seq"] = seq
    return found


HOLD = event(1, "automation.held", "hold:h1", {"id": "h1", **SCOPE})


def found(events: list[dict[str, Any]], rows: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [(f.seq, f.event, f.stop, f.stop_id) for f in check_stop_order(events, rows)]


def registry_revoked(seq: int = 2) -> list[dict[str, Any]]:
    return [
        event(seq, "registry_agent.approved", "registry:r1", {"id": "r1", **SCOPE}),
        event(seq + 1, "registry_agent.revoked", "registry:r1", {"id": "r1"}),
    ]


# -- an online action's start ---------------------------------------------------------------------


def proposed(seq: int, action: str, **payload: Any) -> dict[str, Any]:
    return event(seq, "action.proposed", "d1", {"action_id": action, **payload})


AUTOMATED_CONTACT = {"effect": "contact", "disposition": "released", "reason": "automated"}


def test_an_online_action_released_by_automation_is_not_started_past_a_hold() -> None:
    """Released `automated` before the hold, started after it: the start is the finding."""
    events = [
        proposed(1, "act-1", **AUTOMATED_CONTACT),
        {**HOLD, "seq": 2},
        event(3, "action.started", "d1", {"action_id": "act-1"}),
    ]
    assert found(events, {"d1": row()}) == [(3, "action.started", "hold", "h1")]


@pytest.mark.parametrize(
    "released",
    [
        {"effect": "contact", "disposition": "released", "reason": "confirmed"},
        {"effect": "contact", "disposition": "held", "reason": "automated"},
        {"effect": "write", "disposition": "released", "reason": "automated"},
        {"effect": "read", "disposition": "released", "reason": "automated"},
    ],
    ids=["a person's release", "held", "not online: write", "not online: read"],
)
def test_only_an_online_action_released_by_automation_holds_its_start_to_the_stops(
    released: dict[str, Any],
) -> None:
    """A person's release stands, and so does what was not released, or not started with
    Mendari: its start is never a finding (the release itself is judged on its own)."""
    events = [
        proposed(1, "act-1", **released),
        {**HOLD, "seq": 2},
        event(3, "action.started", "d1", {"action_id": "act-1"}),
    ]
    assert [f[1] for f in found(events, {"d1": row()})] == []


def test_a_start_is_held_to_its_own_release_and_to_no_other() -> None:
    """Another action's automated release, or a start's own payload saying it was automated,
    does not make a start the check reads."""
    events = [
        proposed(1, "act-1", **AUTOMATED_CONTACT),
        {**HOLD, "seq": 2},
        event(3, "action.started", "d1", {"action_id": "act-2"}),
        event(4, "action.started", "d1", {"action_id": "act-3", **AUTOMATED_CONTACT}),
        event(5, "action.started", "d1", {"action_id": "act-1"}),
    ]
    assert found(events, {"d1": row()}) == [(5, "action.started", "hold", "h1")]


def test_a_start_past_a_revocation_is_found_with_the_revoked_approval() -> None:
    events = [
        proposed(1, "act-1", **AUTOMATED_CONTACT),
        *registry_revoked(2),
        event(4, "action.started", "d1", {"action_id": "act-1"}),
    ]
    assert found(events, {"d1": row()}) == [(4, "action.started", "registry", "r1")]


# -- which events a stop covers -------------------------------------------------------------------


def test_one_event_past_a_hold_and_a_revocation_is_found_for_each() -> None:
    events = [HOLD, *registry_revoked(2), event(4, "decision.created", "d1")]
    assert found(events, {"d1": row()}) == [
        (4, "decision.created", "hold", "h1"),
        (4, "decision.created", "registry", "r1"),
    ]


def test_a_decision_the_rows_do_not_hold_is_not_judged() -> None:
    events = [HOLD, event(2, "decision.created", "d-unknown")]
    assert found(events, {"d1": row()}) == []


def test_an_event_the_check_does_not_read_is_not_judged() -> None:
    events = [HOLD, event(2, "decision.reviewed", "d1", {"disposition": "released"})]
    assert found(events, {"d1": row()}) == []


@pytest.mark.parametrize(
    ("effect", "flagged"), [("write", True), ("contact", True), ("order", True), ("read", False)]
)
def test_a_release_that_names_no_reason_is_automation_where_its_effect_is_gated(
    effect: str, flagged: bool
) -> None:
    events = [HOLD, proposed(2, "act-1", effect=effect, disposition="released")]
    assert bool(found(events, {"d1": row()})) is flagged


def test_a_decision_waiting_for_a_person_is_not_found_past_a_revocation() -> None:
    """Neither automated nor released: a HUMAN_REVIEW decision, whatever its record's rule."""
    events = [*registry_revoked(1), event(3, "decision.created", "d1")]
    assert found(events, {"d1": row("HUMAN_REVIEW", {"rule": "urgent"})}) == []


@pytest.mark.parametrize(
    ("record", "flagged"),
    [
        ({"rule": "abusive"}, True),
        ('{"rule": "abusive"}', True),
        ({}, False),
        ('{"rule": null}', False),
        (None, False),
        ("[1]", False),
        ("{", False),
    ],
    ids=["rule", "rule as text", "no rule", "null rule", "no record", "a list", "not JSON"],
)
def test_a_block_by_the_agent_s_own_rule_is_found_past_a_revocation(
    record: Any, flagged: bool
) -> None:
    events = [*registry_revoked(1), event(3, "decision.created", "d1")]
    expected = [(3, "decision.created", "registry", "r1")] if flagged else []
    assert found(events, {"d1": row("BLOCK", record)}) == expected


def test_a_lift_of_a_hold_never_set_and_a_revocation_of_an_unknown_approval_change_nothing() -> (
    None
):
    events = [
        event(1, "automation.lifted", "hold:h9", {"id": "h9"}),
        event(2, "registry_agent.revoked", "registry:r9", {"id": "r9"}),
        event(3, "governance.revoked", "governance:g9", {"id": "g9"}),
        event(4, "decision.created", "d1"),
    ]
    assert found(events, {"d1": row()}) == []


def test_a_finding_where_the_events_give_no_place_has_none() -> None:
    events = [HOLD, event(None, "decision.created", "d1")]
    (finding,) = check_stop_order(events, {"d1": row()})
    assert finding == OrderFinding(None, "decision.created", "d1", "hold", "h1", False)
    assert finding.to_dict() == {
        "seq": None,
        "event": "decision.created",
        "decision_id": "d1",
        "stop": "hold",
        "stop_id": "h1",
        "legacy": False,
    }


@pytest.mark.parametrize(
    "payload", ["[1, 2]", [1, 2], "{", 7], ids=["a list as text", "a list", "not JSON", "a number"]
)
def test_a_payload_that_is_no_object_is_read_as_empty(payload: Any) -> None:
    events = [HOLD, event(2, "action.proposed", "d1", payload)]
    assert found(events, {"d1": row()}) == []


# -- a risk approval's expiry and its override -----------------------------------------------------


def approval(ident: str, approver: str, reference: str, expires: str) -> dict[str, Any]:
    payload = {"id": ident, **SCOPE, "approver": approver, "reference": reference}
    return event(1, "governance.approved", f"governance:{ident}", payload | {"expires_at": expires})


def approved(record: dict[str, Any], *before: dict[str, Any], payload: Any = None) -> list[Any]:
    return found(
        [*before, event(9, "decision.created", "d1", payload)], {"d1": row("AUTO", record)}
    )


GIVEN = {"governance": {"approved_by": "X", "reference": "R1"}}


@pytest.mark.parametrize(
    ("expires", "flagged"),
    [
        ("2026-12-08T00:00:00+00:00", True),  # expired at the instant itself
        ("2026-12-08T00:00:00.001+00:00", False),
        ("2026-12-08T03:00:00+05:00", True),  # 22:00 the day before, in UTC
        ("2026-12-07T21:00:00-05:00", False),  # 02:00, in UTC: still in force
        ("2026-12-09T00:00:00", False),  # no offset: read as UTC
        ("2026-12-07T23:59:59", True),
        ("not a time", False),  # an expiry no one can read is never one that passed
    ],
)
def test_a_risk_approval_is_in_force_until_its_expiry_in_any_offset(
    expires: str, flagged: bool
) -> None:
    findings = approved(GIVEN, approval("A", "X", "R1", expires))
    assert findings == ([(9, "decision.created", "approval", "A")] if flagged else [])


@pytest.mark.parametrize(
    ("approver", "reference"), [("X", "R9"), ("Z", "R1")], ids=["other reference", "other approver"]
)
def test_an_approval_that_did_not_give_the_override_is_never_its_lapse(
    approver: str, reference: str
) -> None:
    """Only the approval with the record's approver and reference gave its override."""
    expired = approval("A", approver, reference, "2026-01-01T00:00:00+00:00")
    assert approved(GIVEN, expired) == []


def test_a_decision_s_own_event_is_held_to_its_record_s_override_whatever_its_payload_says() -> (
    None
):
    """A decision's event is never one asked for afterwards: its payload is not read, so a
    renewal in force since does not stand for the override its record names."""
    lapsed = approval("A", "X", "R1", "2026-01-01T00:00:00+00:00")
    renewal = {**approval("B", "Y", "R2", "2027-01-01T00:00:00+00:00"), "seq": 2}
    findings = approved(GIVEN, lapsed, renewal, payload={"source": "request"})
    assert findings == [(9, "decision.created", "approval", "A")]


# -- what an event, a payload and a writer are read as --------------------------------------------


@pytest.mark.parametrize(
    ("writer", "legacy"),
    [
        (None, True),
        (3, True),
        (4, False),
        ("4", False),
        ("mendari-engine/3", True),
        ("mendari-engine/4", False),
        ("mendari-engine/12", False),
        ("mendari-engine", True),
        ("", True),
        ("x/", True),
        ("other/mendari-engine/4", False),
        ("3/name", True),
        # Digits to `str.isdigit`, and no number to `int`: no mark, never a crash.
        ("mendari-engine/\N{SUPERSCRIPT TWO}", True),
        ("mendari-engine/\N{ARABIC-INDIC DIGIT FOUR}", True),
        ("mendari-engine/999999999", False),
        ("mendari-engine/" + "9" * 10, True),  # longer than a mark is
        pytest.param("mendari-engine/" + "9" * 5000, True, id="longer-than-int-reads"),
        ("mendari-engine/4\n", True),
    ],
)
def test_a_writer_before_mark_four_is_legacy(writer: Any, legacy: bool) -> None:
    assert _order._legacy(writer) is legacy


def test_an_event_past_a_stop_whose_writer_is_no_mark_is_found_legacy() -> None:
    """A writer tampered with is reported, not raised on: `audit verify` reads it."""
    after = {**event(2, "decision.created", "d"), "writer": "mendari-engine/\N{SUPERSCRIPT TWO}"}
    (finding,) = check_stop_order([HOLD, after], {"d": row()})
    assert (finding.decision_id, finding.legacy) == ("d", True)


@pytest.mark.parametrize(
    ("record", "read"),
    [
        ({"rule": "r"}, {"rule": "r"}),
        ('{"rule": "r"}', {"rule": "r"}),
        ("[1]", None),
        ("7", None),
        ("{", None),
        ("[" * 100_000 + "]" * 100_000, None),
        (["rule"], None),
        (None, None),
    ],
    ids=["an object", "its text", "a list", "a number", "not JSON", "too deep", "a list", "none"],
)
def test_a_record_that_is_no_object_is_no_record(record: Any, read: Any) -> None:
    assert _order._record_of(record) == read


def test_the_stops_in_force_are_read_in_chain_order() -> None:
    """`see` keeps what is in force: a hold until it is lifted, a revocation until the same
    scope is approved again."""
    order = StopOrder()
    for each in (HOLD, *registry_revoked(2)):
        order.see(each, None, None)
    assert set(order.holds) == {"h1"}
    assert order.unvouched == {("a", "x/y", "v1"): "r1"}
    order.see(event(4, "automation.lifted", "hold:h1", {"id": "h1"}), None, None)
    order.see(event(5, "registry_agent.approved", "registry:r2", {"id": "r2", **SCOPE}), None, None)
    assert order.holds == {} and order.unvouched == {}
