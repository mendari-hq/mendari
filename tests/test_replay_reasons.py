# SPDX-License-Identifier: Apache-2.0
"""Policy replay uses ordered facts. A saved outcome cannot choose the branch."""

from __future__ import annotations

from typing import Any

import pytest

from mendari.core import replay
from mendari.core import replay_arithmetic as math64
from mendari.core import replay_wire as grammar
from mendari.core.policy_view import PolicyView, begin, observed_caps
from mendari.core.replay_arithmetic import bits
from mendari.core.spec import Priority
from tests.test_policy_replay import member, wire


def independent() -> dict[str, Any]:
    """A matching rule permits the first label. No action or output changes the outcome."""
    case = member()
    case["facts"].update(declares_actions=False, outputs=[], fallback=False)
    case["facts"]["evaluation"].update(labels=[], proposals=[])
    case["observed"].update(
        actions=None,
        outputs=[],
        outcome="AUTO",
        review="not_required",
        reasons=[{"code": "rule", "at": 0}],
    )
    return case


def steps(case: dict[str, Any]) -> list[tuple[str, int | None]]:
    value = grammar.read(wire(case))
    found = replay.evaluate(value.facts, value.arithmetic)
    return [(step["code"], step["at"]) for step in found["reasons"]]


@pytest.mark.parametrize(
    ("confidence", "tag"),
    [(0.49, "below_review"), (0.5, "review"), (0.79, "review"), (0.8, "auto")],
)
def test_record_the_primary_ordinal_at_each_side_of_the_thresholds(
    confidence: float, tag: str
) -> None:
    case = independent()
    p = case["facts"]["evaluation"]
    p["rules"] = []
    p["questions"] = [2, 2]
    p["primary"] = p["answers"][0]["question"] = 1
    p["answers"][0]["confidence"] = bits(confidence)
    case["observed"]["rule"] = None
    assert steps(case) == [(tag, 1)]


def test_a_label_prohibition_identifies_the_actual_recommendation() -> None:
    case = member()
    assert steps(case) == [("rule", 0), ("label", 0)]
    p = case["facts"]["evaluation"]
    p["rules"][0]["recommendation"] = 1
    p["labels"][0]["label"] = 1
    assert steps(case) == [("rule", 0), ("label", 1)]


def test_an_unreported_label_adds_zero_mass_in_the_saved_traversal() -> None:
    case = independent()
    p = case["facts"]["evaluation"]
    p["answers"][0]["probabilities"] = [{"label": 0, "p": bits(0.75)}]
    p["rules"][0].update(labels=[0, 1], order=[1, 0], mass=bits(0.75))
    assert steps(case) == [("auto", 0)]


@pytest.mark.parametrize("kind", ["fixed", "stored", "external"])
def test_approval_is_an_effective_fact_without_the_callers_identity(kind: str) -> None:
    case = independent()
    p = case["facts"]["evaluation"]
    p.update(risk=2, rules=[])
    case["observed"].update(rule=None, reasons=[{"code": "auto", "at": 0}])
    assert steps(case) == [("auto", 0), ("risk", None)]
    p["governance"] = {"source": kind, "allow_auto": True}
    case["observed"]["reasons"].append({"code": "governance", "at": None})
    assert replay.verify(wire(case)).status == "same"
    p["governance"]["allow_auto"] = False
    assert set(replay.verify(wire(case)).differences) == {"outcome", "review", "reasons"}
    p["governance"]["approval_id"] = "arbitrary-reference"
    assert replay.verify(wire(case)).status == "invalid"


def test_first_variant_is_in_requirement_order_and_a_failure_can_accompany_an_answer() -> None:
    case = independent()
    p = case["facts"]["evaluation"]
    p["variants"] = [
        {"slot": 9, "allowed": [0], "running": 1},
        {"slot": 0, "allowed": [2], "running": None},
    ]
    assert steps(case) == [("rule", 0), ("variant", 9)]
    p["variants"][0]["running"] = 0
    assert steps(case) == [("rule", 0), ("variant", 0)]
    p["failures"] = [{"question": 0, "category": "timeout"}]
    assert steps(case) == [("rule", 0), ("provider", None)]


def test_selected_rule_uses_its_own_question_and_recommendation_with_an_absent_primary() -> None:
    case = independent()
    p = case["facts"]["evaluation"]
    p["questions"] = [2, 2]
    p["rules"][0]["question"] = p["answers"][0]["question"] = 1
    p["rules"].append({**p["rules"][0], "outcome": "BLOCK"})
    assert replay.verify(wire(case)).status == "same"
    p["rules"][0]["recommendation"] = None
    assert steps(case) == [("rule", 0), ("recommendation", None)]
    # A legacy manifest accepted this inverted interval. Both comparisons still run.
    p["rules"][0].update(min_score=bits(2.0), max_score=bits(1.0))
    p["answers"][0]["score"] = bits(2.0)
    assert steps(case) == [("rule", 1)]
    p["rules"] = []
    case["observed"]["rule"] = None
    assert steps(case) == [("absent", 0)]


def test_provider_workflow_and_scope_reasons_remain_in_order() -> None:
    case = independent()
    f = case["facts"]
    p = f["evaluation"]
    p["rules"][0]["outcome"] = "BLOCK"
    p.update(translated=[0, 1], canned=True, origin=["unapproved", "withdrawn"])
    f["limits"] = [1, 0]
    p["caps"] = [
        {"kind": k, "group": i}
        for k, i in [("calibration", 0), ("repeat", 1), ("check", 1), ("check", 2)]
    ]
    f.update(
        after=[1],
        upstream=[
            {"position": 0, "state": "waits", "version": "other"},
            {"position": 1, "state": "blocked", "version": "same"},
        ],
    )
    assert steps(case) == [
        ("rule", 0),
        ("unapproved_block", None),
        ("translated_block", None),
        ("limited_block", None),
        ("canned_block", None),
        ("translated", 0),
        ("translated", 1),
        ("limit", 1),
        ("limit", 0),
        ("canned", None),
        ("calibration_cap", 0),
        ("repeat_cap", 1),
        ("check_cap", 2),
        ("workflow_waits", 0),
        ("workflow_blocked", 1),
        ("workflow_other", 0),
    ]


@pytest.mark.parametrize("change", ["action", "provider", "workflow"])
def test_identical_outcomes_with_different_stop_causes_disagree(change: str) -> None:
    case = independent()
    f = case["facts"]
    p = f["evaluation"]
    if change == "action":
        f["declares_actions"] = True
        p["proposals"] = member()["facts"]["evaluation"]["proposals"]
        p["proposals"][0]["allow_auto"] = False
    elif change == "provider":
        p["caps"] = [{"kind": "calibration", "group": 0}]
    else:
        f["upstream"] = [{"position": 0, "state": "waits", "version": "same"}]
        f["after"] = [0]
    case["observed"] = replay.evaluate(grammar.Facts.model_validate(f), case["arithmetic"])
    assert case["observed"]["outcome"] == "HUMAN_REVIEW"
    assert replay.verify(wire(case)).status == "same"
    if change == "action":
        p["proposals"][0].update(allow_auto=True, free_text=True)
    elif change == "provider":
        p["caps"][0]["kind"] = "check"
    else:
        f["upstream"][0]["state"] = "blocked"
    result = replay.verify(wire(case))
    assert result.differences == ("reasons",)


def test_the_hold_is_observed_after_input_limits_and_canned_reasons() -> None:
    case = independent()
    case["facts"]["limits"] = [4]
    case["facts"]["evaluation"].update(translated=[1], canned=True, holds=["operator"])
    assert steps(case) == [
        ("rule", 0),
        ("translated", 1),
        ("limit", 4),
        ("canned", None),
        ("hold", None),
    ]


def test_an_observer_cannot_guess_the_identity_of_an_unbound_restriction() -> None:
    source = grammar.read(wire(independent()))
    policy = source.facts.evaluation
    assert policy is not None
    view: PolicyView = replay._view(policy, Priority(source.facts.priority), source.arithmetic)
    begin(view)
    with pytest.raises(ValueError, match=r"^unbound restriction$"):
        observed_caps(view, "provider_cap", ["synthetic"])
    assert view.passes == [[]] and view.changed_at == [None]
    view.bind("provider_cap", "synthetic", "repeat_cap", 4)
    observed_caps(view, "provider_cap", ["synthetic", "synthetic"])
    assert view.passes == [[("repeat_cap", 4)]]
    # Merely recording a cause is informational. Only an explicit
    # lowering can own the change, at its actual position in this pass.
    assert view.changed_at == [None]
    view.bind("provider_cap", "other", "check_cap", 2)
    observed_caps(view, "provider_cap", ["other"], lowers=True)
    assert view.passes == [[("repeat_cap", 4), ("check_cap", 2)]]
    assert view.changed_at == [1]


def test_workflow_prefixes_deduplicate_the_same_displayed_reason_only() -> None:
    case = independent()
    case["facts"].update(
        after=[0, 1],
        upstream=[
            {"position": 0, "prefix": 0, "state": "waits", "version": "same"},
            {"position": 1, "prefix": 0, "state": "waits", "version": "other"},
        ],
    )
    assert steps(case) == [("rule", 0), ("workflow_waits", 0), ("workflow_other", 1)]
    case["facts"]["upstream"][1]["prefix"] = 1
    assert steps(case) == [
        ("rule", 0),
        ("workflow_waits", 0),
        ("workflow_waits", 1),
        ("workflow_other", 1),
    ]


@pytest.mark.parametrize(("length", "extra"), [(3, 0), (4, 1), (5, 2)])
def test_the_workflow_summary_begins_exactly_after_the_third_position(
    length: int, extra: int
) -> None:
    case = independent()
    case["facts"].update(
        after=[length - 1],
        upstream=[{"position": i, "state": "blocked", "version": "other"} for i in range(length)],
    )
    assert steps(case) == [
        ("rule", 0),
        ("workflow_blocked", 0),
        ("workflow_blocked", 1),
        ("workflow_blocked", 2),
        *([("workflow_blocked_more", extra)] if extra else []),
        ("workflow_other", 0),
        ("workflow_other", 1),
        ("workflow_other", 2),
        *([("workflow_other_more", extra)] if extra else []),
    ]


@pytest.mark.parametrize(
    ("proposal", "code"),
    [
        ({"refusal": "invalid_arguments"}, "action_invalid"),
        ({"refusal": "composite_member"}, "action_composite"),
        ({"refusal": "undeclared", "action": None, "effect": None}, "action_undeclared"),
        ({"allow_auto": False}, "action_disabled"),
        ({"effect": "order"}, "action_effect"),
        ({"free_text": True}, "action_free_text"),
    ],
)
def test_the_first_proposal_with_a_given_action_stop_supplies_its_position(
    proposal: dict[str, Any], code: str
) -> None:
    case = member()
    p = case["facts"]["evaluation"]
    p["labels"] = []
    first = p["proposals"][0]
    changed = {**first, "action": 1, **proposal}
    p["proposals"] = [first, changed, changed]
    assert steps(case) == [("rule", 0), (code, 1)]


@pytest.mark.parametrize("stop", ["holds", "quota", "origin", "shadow only"])
def test_shadow_recomputes_without_removing_any_other_stop(stop: str) -> None:
    case = independent()
    case["facts"]["shadow"] = True
    p = case["facts"]["evaluation"]
    if stop == "holds":
        p[stop] = ["operator"]
    elif stop == "origin":
        p[stop] = ["withdrawn"]
    elif stop == "quota":
        p[stop] = True
    case["observed"].update(
        outcome="HUMAN_REVIEW",
        review="pending",
        held_from="AUTO" if stop == "shadow only" else "HUMAN_REVIEW",
    )
    other = {"holds": ["operator"], "origin": ["origin_withdrawn"], "quota": ["quota"]}
    case["observed"]["reasons"].append(
        {"code": "hold", "at": None, "changed": True, "causes": [*other.get(stop, []), "shadow"]}
    )
    assert replay.verify(wire(case), candidate=True).exit_code == 0


def test_candidate_policy_changes_only_after_the_historical_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = independent()
    profiles: list[str] = []

    def candidate(facts: grammar.Facts, arithmetic: str) -> dict[str, Any]:
        profiles.append(arithmetic)
        assert facts.evaluation
        risk = facts.evaluation.model_copy(update={"risk": 4})
        return replay.evaluate(facts.model_copy(update={"evaluation": risk}), arithmetic)

    monkeypatch.setattr(replay, "_candidate", candidate)
    result = replay.verify(wire(case), candidate=True)
    assert result.status == "same" and result.candidate == "changed"
    assert set(result.candidate_differences) == {"outcome", "review", "reasons"}
    assert not result.runtime_differences and result.exit_code == 1
    assert profiles == [math64.LEFT, math64.NATIVE]
    case["observed"]["rule"] = None
    changed = replay.verify(wire(case), candidate=True)
    assert changed.status == "changed" and changed.candidate is None
    assert len(profiles) == 2


@pytest.mark.parametrize("decisive", [True, False])
def test_native_runtime_drift_is_reported_even_when_only_low_bits_change(decisive: bool) -> None:
    values = [0.1, 0.2, 0.3, 0.4]
    target = math64.LEFT if sum(values[:3]) > 0.6 else math64.COMPENSATED
    profile = math64.COMPENSATED if target == math64.LEFT else math64.LEFT
    case = independent()
    case["arithmetic"] = profile
    p = case["facts"]["evaluation"]
    p["questions"] = [4]
    p["answers"][0].update(
        label=3,
        confidence=bits(0.4),
        probabilities=[{"label": i, "p": bits(v)} for i, v in enumerate(values)],
    )
    p["rules"][0].update(
        labels=[0, 1, 2, 0],
        order=[0, 1, 2],
        min_probability=bits(0.6000000000000001 if decisive else 0.5),
        mass=bits(math64.total(values[:3], profile)),
    )
    if profile == math64.COMPENSATED and decisive:
        case["observed"].update(
            outcome="ABSTAIN",
            review="pending",
            rule=None,
            recommendation=None,
            reasons=[{"code": "below_review", "at": 0}],
        )
    result = replay.verify(wire(case), candidate=True)
    assert result.status == "same" and result.candidate == "changed"
    assert result.source_profile == profile and result.target_profile == target
    assert not result.candidate_differences and result.exit_code == 1
    assert "rules[0].mass" in result.runtime_differences
    assert ("outcome" in result.runtime_differences) == decisive


@pytest.mark.parametrize("cap", ["provider", "hold", "input", "workflow", "action"])
def test_the_first_cap_that_changes_a_decision_is_distinct_from_information(cap: str) -> None:
    case = independent()
    facts = case["facts"]
    p = facts["evaluation"]
    if cap == "provider":
        p["caps"] = [{"kind": "repeat", "group": 0}, {"kind": "check", "group": 1}]
    elif cap == "hold":
        p["holds"] = ["operator"]
    elif cap == "input":
        facts["limits"] = [0, 1]
    elif cap == "workflow":
        facts.update(after=[0], upstream=[{"position": 0, "state": "waits", "version": "same"}])
    else:
        facts["declares_actions"] = True
        p["proposals"] = member()["facts"]["evaluation"]["proposals"]
        p["proposals"][0]["allow_auto"] = False
    case["observed"] = replay.evaluate(grammar.Facts.model_validate(facts), case["arithmetic"])
    assert replay.verify(wire(case)).status == "same"
    p["rules"][0]["outcome"] = "HUMAN_REVIEW"
    result = replay.verify(wire(case))
    assert result.status == "changed" and result.differences == ("reasons",)
    assert [i for i, r in enumerate(case["observed"]["reasons"]) if r.get("changed")] == [1]


@pytest.mark.parametrize("cause", ["operator", "quota", "origin"])
def test_hold_reason_keeps_the_closed_source_without_any_rendered_text(cause: str) -> None:
    case = independent()
    p = case["facts"]["evaluation"]
    p["holds"] = ["operator"]
    case["observed"] = replay.evaluate(
        grammar.Facts.model_validate(case["facts"]), case["arithmetic"]
    )
    if cause == "operator":
        p["holds"] = ["unavailable"]
    elif cause == "quota":
        p["quota"] = True
    else:
        p["origin"] = ["withdrawn"]
    assert replay.verify(wire(case)).differences == ("reasons",)


@pytest.mark.parametrize(
    "reason",
    [
        "label",
        "risk",
        "variant",
        "provider",
        "recommendation",
        "translated",
        "limit",
        "canned",
        "unapproved_block",
        "translated_block",
        "limited_block",
        "canned_block",
    ],
)
def test_the_effective_reason_precedes_later_restrictions(reason: str) -> None:
    case = independent()
    facts = case["facts"]
    p = facts["evaluation"]
    if reason.endswith("_block"):
        p["rules"][0]["outcome"] = "BLOCK"
    if reason == "label":
        p["labels"] = [{"label": 0, "allow_auto": False, "threshold": None}]
    elif reason == "risk":
        p.update(risk=4, rules=[])
        case["observed"]["rule"] = None
    elif reason == "variant":
        p["variants"] = [{"slot": 0, "allowed": [0], "running": 1}]
    elif reason == "provider":
        p["failures"] = [{"question": 0, "category": "timeout"}]
    elif reason == "recommendation":
        p["questions"] = [2, 2]
        p["answers"][0]["question"] = p["rules"][0]["question"] = 1
        p["rules"][0]["recommendation"] = None
    elif reason == "unapproved_block":
        p["origin"] = ["unapproved", "withdrawn"]
    elif reason.startswith("translated"):
        p["translated"] = [0, 1]
    elif reason in ("limit", "limited_block"):
        facts["limits"] = [4, 5]
    else:
        p["canned"] = True
    p["caps"] = [{"kind": "check", "group": 0}]
    checked = replay.evaluate(grammar.Facts.model_validate(facts), case["arithmetic"])
    assert checked["outcome"] == ("ABSTAIN" if reason == "recommendation" else "HUMAN_REVIEW")
    assert [r["code"] for r in checked["reasons"] if r.get("changed")] == [reason]
    if reason == "unapproved_block":
        assert checked["reasons"][1]["causes"] == ["origin_unapproved", "origin_withdrawn"]


def test_a_cap_is_informational_on_a_decision_already_sent_to_review() -> None:
    case = independent()
    facts = case["facts"]
    p = facts["evaluation"]
    p["rules"][0]["outcome"] = "HUMAN_REVIEW"
    p.update(translated=[0], canned=True, caps=[{"kind": "repeat", "group": 0}])
    facts.update(
        limits=[0], upstream=[{"position": 0, "state": "waits", "version": "other"}], after=[0]
    )
    checked = replay.evaluate(grammar.Facts.model_validate(facts), case["arithmetic"])
    assert len(checked["reasons"]) == 7 and not any(s.get("changed") for s in checked["reasons"])
