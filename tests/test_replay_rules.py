# SPDX-License-Identifier: Apache-2.0
"""The offline evaluator's reading of each fact (`core/replay.py`, ADR-0040), each one that can
change an answer tried at the value that changes it, and what a report says of a document.

`tests/test_policy_replay.py` and `tests/test_replay_documents.py` check whole documents; here
each operand the evaluator hands the policy is shown to reach it (a rule's score bound and its
least confidence, a label's own threshold, the default priority, a provider's failure, a
proposal's dispute and its action's name, the order of a hold's causes, the reasons of a
refusal before policy), and each report names its profile and its branch. The facts are
synthetic: no text, no service, no record."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from mendari.core import replay
from mendari.core import replay_wire as grammar
from mendari.core.replay_arithmetic import LEFT, bits
from tests.test_policy_replay import member, wire


def plain() -> dict[str, Any]:
    """The member's facts with no rule, label policy, proposal or output: an AUTO decision on
    the primary question's answer (label 0 at 0.9, the threshold 0.8)."""
    facts = copy.deepcopy(member()["facts"])
    policy = facts["evaluation"]
    policy.update(rules=[], proposals=[], labels=[])
    facts.update(declares_actions=False, outputs=[])
    return facts


def evaluated(facts: dict[str, Any]) -> dict[str, Any]:
    return replay.evaluate(grammar.Facts.model_validate(facts), LEFT)


def rule(**given: Any) -> dict[str, Any]:
    """A BLOCK rule on label 0 of question 0, its other bounds absent."""
    found = {
        "question": 0,
        "labels": [0],
        "min_confidence": bits(0.0),
        "min_probability": None,
        "min_score": None,
        "max_score": None,
        "order": [],
        "mass": None,
        "outcome": "BLOCK",
        "recommendation": 0,
        "priority": None,
    }
    return found | given


def test_the_plain_facts_are_automated() -> None:
    assert evaluated(plain()) | {"reasons": None} == {
        "outcome": "AUTO",
        "recommendation": 0,
        "priority": "routine",
        "rule": None,
        "fallback": False,
        "held_from": None,
        "review": "not_required",
        "reasons": None,
        "actions": None,
        "outputs": [],
    }


@pytest.mark.parametrize(("score", "matched"), [(0.5, False), (0.8, True), (0.9, True)])
def test_a_rule_s_least_score_is_held_against_the_answer_s_score(
    score: float, matched: bool
) -> None:
    facts = plain()
    facts["evaluation"]["answers"][0]["score"] = bits(score)
    facts["evaluation"]["rules"] = [rule(min_score=bits(0.8))]
    found = evaluated(facts)
    assert (found["outcome"], found["rule"]) == (("BLOCK", 0) if matched else ("AUTO", None))


@pytest.mark.parametrize(("least", "matched"), [(0.95, False), (0.9, True), (0.5, True)])
def test_a_rule_s_least_confidence_is_held_against_the_answer_s_confidence(
    least: float, matched: bool
) -> None:
    facts = plain()
    facts["evaluation"]["rules"] = [rule(min_confidence=bits(least))]
    found = evaluated(facts)
    assert (found["outcome"], found["rule"]) == (("BLOCK", 0) if matched else ("AUTO", None))


@pytest.mark.parametrize(("threshold", "outcome"), [(0.95, "HUMAN_REVIEW"), (0.85, "AUTO")])
def test_a_label_s_own_threshold_is_held_above_the_policy_s(threshold: float, outcome: str) -> None:
    facts = plain()
    facts["evaluation"]["labels"] = [{"label": 0, "allow_auto": True, "threshold": bits(threshold)}]
    assert evaluated(facts)["outcome"] == outcome


@pytest.mark.parametrize("priority", ["routine", "urgent", "asap", "stat"])
def test_a_decision_no_rule_names_a_priority_of_takes_the_default_priority(priority: str) -> None:
    facts = plain()
    facts["priority"] = priority
    assert evaluated(facts)["priority"] == priority


def test_a_provider_s_failure_on_a_question_caps_the_decision() -> None:
    facts = plain()
    facts["evaluation"]["questions"] = [2, 2]
    facts["evaluation"]["failures"] = [{"question": 1, "category": "timeout"}]
    found = evaluated(facts)
    assert found["outcome"] == "HUMAN_REVIEW"
    assert found["reasons"] == [
        {"code": "auto", "at": 0},
        {"code": "provider", "at": None, "changed": True},
    ]


def proposal(action: int, effect: str = "write", **given: Any) -> dict[str, Any]:
    found = {
        "action": action,
        "effect": effect,
        "allow_auto": True,
        "refusal": None,
        "disputed": False,
        "free_text": False,
    }
    return found | given


def test_an_automated_decision_releases_an_action_of_a_vouched_agent() -> None:
    """No origin hold: the agent is vouched for, so an action whose gate is `auto` is released
    by automation with its decision; a disputed proposal of an online action is not."""
    facts = plain()
    facts["declares_actions"] = True
    facts["evaluation"]["proposals"] = [
        proposal(0),
        proposal(1, "contact"),
        proposal(2, "contact", disputed=True),
    ]
    found = evaluated(facts)
    assert found["outcome"] == "AUTO"
    assert found["actions"] == [
        {"position": 0, "disposition": "released", "reason": "automated", "check": "offline"},
        {"position": 1, "disposition": "released", "reason": "automated", "check": "online"},
        {"position": 2, "disposition": "blocked", "reason": "no_reviewer", "check": "online"},
    ]


def test_each_declared_action_is_named_by_its_own_ordinal() -> None:
    """Two actions never released without a person: each is its own reason, at its place."""
    facts = plain()
    facts["declares_actions"] = True
    facts["evaluation"]["proposals"] = [
        proposal(0, allow_auto=False),
        proposal(1, allow_auto=False),
    ]
    found = evaluated(facts)
    assert found["outcome"] == "HUMAN_REVIEW"
    assert found["reasons"] == [
        {"code": "auto", "at": 0},
        {"code": "action_disabled", "at": 0, "changed": True},
        {"code": "action_disabled", "at": 1},
    ]


def test_a_hold_s_causes_are_its_quota_then_its_origin_then_its_holds() -> None:
    facts = plain()
    facts["evaluation"].update(quota=True, origin=["unapproved", "untrusted"], holds=["operator"])
    facts["shadow"] = True
    found = evaluated(facts)
    assert found["reasons"][-1] == {
        "code": "hold",
        "at": None,
        "changed": True,
        "causes": ["quota", "origin_unapproved", "origin_untrusted", "operator", "shadow"],
    }


@pytest.mark.parametrize(
    ("rejections", "unreadable", "outcome", "first"),
    [(1, 0, "BLOCK", "refused"), (3, 2, "BLOCK", "refused"), (0, 2, "ABSTAIN", "unreadable")],
)
def test_a_refusal_before_policy_names_each_cause_once_and_its_limits_and_workflow(
    rejections: int, unreadable: int, outcome: str, first: str
) -> None:
    facts = plain()
    facts.update(
        evaluation=None,
        rejections=rejections,
        unreadable=unreadable,
        limits=[3, 7],
        upstream=[
            {"position": 0, "state": "waits", "version": "same"},
            {"position": 1, "state": "settled", "version": "other"},
        ],
        after=[1],
    )
    found = evaluated(facts)
    expected: list[dict[str, str | int | None]] = [{"code": first, "at": None}]
    if rejections and unreadable:
        expected.append({"code": "unreadable", "at": None})
    expected += [
        {"code": "limit", "at": 3},
        {"code": "limit", "at": 7},
        {"code": "workflow_waits", "at": 0},
        {"code": "workflow_other", "at": 1},
    ]
    assert found["reasons"] == expected
    assert (found["outcome"], found["held_from"], found["actions"]) == (outcome, None, None)
    facts["shadow"] = True
    assert evaluated(facts)["held_from"] == outcome


# -- what a report says ---------------------------------------------------------------------------


def test_a_report_names_the_profile_and_the_branch_it_replayed() -> None:
    same = replay.verify(wire(member()))
    assert (same.status, same.source_profile, same.branch, same.candidate) == (
        "same",
        LEFT,
        "policy",
        None,
    )
    assert same.target_profile is None and same.exit_code == 0
    changed = member()
    changed["arithmetic"] = "compensated64/1"
    changed["observed"]["outcome"] = "BLOCK"
    found = replay.verify(wire(changed))
    assert (found.status, found.source_profile, found.branch, found.candidate) == (
        "changed",
        "compensated64/1",
        "policy",
        None,
    )
    assert found.exit_code == 1
    assert replay.document(wire(member())).candidate is None


def test_a_candidate_that_answers_beyond_the_closed_vocabulary_is_a_change_of_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def wider(facts: grammar.Facts, profile: str) -> dict[str, Any]:
        return replay.evaluate(facts, profile) | {"extra": None}

    monkeypatch.setattr(replay, "_candidate", wider)
    found = replay.verify(wire(member()), candidate=True)
    assert (found.status, found.candidate) == ("same", "changed")
    assert found.candidate_differences == ("shape",)
    assert found.runtime_differences == ()


@pytest.mark.parametrize(
    ("status", "code"),
    [("same", 0), ("no_policy", 0), ("changed", 0), ("invalid", 2), ("legacy", 2)],
)
def test_a_report_s_exit_code(status: str, code: int) -> None:
    assert replay.Report(status).exit_code == code
    if code == 0:
        for differing in (
            replay.Report(status, differences=("x",)),
            replay.Report(status, candidate_differences=("x",)),
            replay.Report(status, runtime_differences=("x",)),
        ):
            assert differing.exit_code == 1


@pytest.mark.parametrize(
    ("origin", "disposition", "reason"),
    [([], "released", "with_decision"), (["unapproved"], "held", "awaiting_review")],
)
def test_a_read_awaiting_a_person_is_released_with_its_decision_only_for_a_vouched_agent(
    origin: list[str], disposition: str, reason: str
) -> None:
    """A read changes nothing: with a decision a person reviews, it goes with the decision, unless
    nobody vouched for the agent (`origin`), when it takes the gate of a write and waits."""
    facts = plain()
    facts["declares_actions"] = True
    facts["evaluation"].update(origin=origin, proposals=[proposal(0, "read")])
    facts["evaluation"]["answers"][0]["confidence"] = bits(0.6)  # under 0.8: a person's
    found = evaluated(facts)
    assert found["outcome"] == "HUMAN_REVIEW"
    assert found["actions"] == [
        {"position": 0, "disposition": disposition, "reason": reason, "check": "offline"}
    ]
