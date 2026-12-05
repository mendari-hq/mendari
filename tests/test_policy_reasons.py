# SPDX-License-Identifier: Apache-2.0
"""The policy word for word and at its bounds (`core/policy.py`): every reason a decision is
given, as a reviewer reads it; where a rule's condition starts to match; each cap on its own;
and a replay that passes on everything it was given. Each test pins what a mutant of the gate
code changed and no other test noticed (`scripts/check_mutants.py`)."""

from __future__ import annotations

from typing import Any

import pytest

from mendari import Agent, GovernanceOverride, Outcome, RiskLevel
from mendari.core.policy import PolicyInputs, apply_policy, limitation, matches
from mendari.core.spec import AgentManifest, Condition, Risk
from mendari.providers import Answer, ProviderInfo

INFO = ProviderInfo(slot="test", variant="test", type="test")
SCREENED = {"router": "rules", "screen": "agent"}  # the triage fixture automates only so


def answer(question: str, label: str, confidence: float, **extra: Any) -> Answer:
    probabilities = extra.pop("probabilities", {label: confidence})
    return Answer(question, label, confidence, probabilities, INFO, **extra)


def routine(label: str = "nurse", confidence: float = 0.95) -> dict[str, Answer]:
    return {
        "destination": answer("destination", label, confidence),
        "urgency": answer("urgency", "no", 0.95),
        "abusive": answer("abusive", "no", 0.95),
    }


def abusive(destination: str | None = "nurse") -> dict[str, Answer]:
    """The triage fixture's rule `abusive-message` matches: a BLOCK, with no recommendation of
    its own."""
    found = {"urgency": answer("urgency", "no", 0.95), "abusive": answer("abusive", "yes", 0.95)}
    if destination is not None:
        found["destination"] = answer("destination", destination, 0.95)
    return found


def with_rules(manifest: AgentManifest, *rules: dict[str, Any]) -> AgentManifest:
    raw = manifest.model_dump(by_alias=True)
    raw["policy"]["rules"] = [*rules, *raw["policy"]["rules"]]
    return AgentManifest.model_validate(raw)


# -- the reasons, word for word --------------------------------------------------------------------


def test_a_missing_primary_answer_says_why_or_that_its_provider_was_unavailable(
    triage_agent: Agent,
) -> None:
    others = {key: value for key, value in routine().items() if key != "destination"}
    told = apply_policy(triage_agent.manifest, others, {"destination": "timeout"})
    untold = apply_policy(triage_agent.manifest, others, {})
    assert told.reasons == ("no answer for 'destination' (timeout)",)
    assert untold.reasons == ("no answer for 'destination' (provider unavailable)",)
    assert untold.outcome is Outcome.ABSTAIN and untold.recommendation is None


def test_each_reason_of_a_confidence_and_its_threshold_is_said_whole(triage_agent: Agent) -> None:
    """The three reasons a confidence gives, against the review threshold, the automation
    threshold and a label's own, each whole as a reviewer reads it: the job's mutmut changes an
    f-string's words too (the fourth re-check's finding 2), and " for " before the label survived
    every test it ran, the tests that pin it whole being ones it does not select."""
    manifest = triage_agent.manifest
    below_review = apply_policy(manifest, routine("nurse", 0.42), {}, None, SCREENED)
    automated = apply_policy(manifest, routine("nurse", 0.93), {}, None, SCREENED)
    held = apply_policy(manifest, routine("front_desk", 0.93), {}, None, SCREENED)
    assert below_review.reasons == ("confidence 0.42 < review threshold 0.50",)
    assert automated.reasons == ("confidence 0.93 >= auto threshold 0.90",)
    assert held.reasons == ("confidence 0.93 is below the auto threshold 0.95 for 'front_desk'",)


def test_every_failed_provider_is_named_once_in_order(triage_agent: Agent) -> None:
    failures = {"urgency": "timeout", "abusive": "rate_limited", "other": "timeout"}
    result = apply_policy(triage_agent.manifest, routine(), failures, None, SCREENED)
    assert result.outcome is Outcome.HUMAN_REVIEW
    assert result.reasons[-1] == (
        "provider failure (rate_limited, timeout); safety checks may be incomplete"
    )


def test_an_automated_rule_with_nothing_to_recommend_abstains(triage_agent: Agent) -> None:
    """A rule that asks for AUTO with no recommendation, on a decision whose primary question
    has no answer: nothing to automate, so it abstains and says why."""
    manifest = with_rules(
        triage_agent.manifest,
        {
            "name": "calm",
            "when": {"question": "urgency", "labels": ["no"]},
            "outcome": "AUTO",
            "reason": "Nothing urgent.",
        },
    )
    others = {key: value for key, value in routine().items() if key != "destination"}
    result = apply_policy(manifest, others, {"destination": "timeout"}, None, SCREENED)
    assert result.outcome is Outcome.ABSTAIN and result.recommendation is None
    assert result.reasons == ("rule calm: Nothing urgent.", "automation requires a recommendation")
    assert result.rule == "calm"


def test_a_rule_with_no_recommendation_of_its_own_keeps_the_primary_answer(
    triage_agent: Agent,
) -> None:
    blocked = apply_policy(triage_agent.manifest, abusive("pharmacy"), {}, None, SCREENED)
    assert (blocked.outcome, blocked.rule) == (Outcome.BLOCK, "abusive-message")
    assert blocked.recommendation == "pharmacy"
    alone = apply_policy(triage_agent.manifest, abusive(None), {}, None, SCREENED)
    assert (alone.outcome, alone.recommendation) == (Outcome.BLOCK, None)


def test_the_governance_override_says_who_approved_it_and_needs_both(triage_agent: Agent) -> None:
    manifest = triage_agent.manifest.model_copy(
        update={"risk": Risk(level=RiskLevel.CLINICAL_SUPPORT, category="t", rationale="t")}
    )
    approved = GovernanceOverride(approved_by="CMIO", reference="AI-2026-09")
    result = apply_policy(manifest, routine(), {}, approved, SCREENED)
    assert result.reasons[-1] == (
        "risk level 2 AUTO permitted by governance override (CMIO, AI-2026-09)"
    )
    refused = "^a governance override needs an approver and a reference$"
    for approver, reference in ((" ", "AI-2026-09"), ("CMIO", "")):
        with pytest.raises(ValueError, match=refused):
            GovernanceOverride(approved_by=approver, reference=reference)


# -- each cap on its own ---------------------------------------------------------------------------


def test_each_cap_alone_sends_a_rules_block_to_a_person_with_its_reason(
    triage_agent: Agent,
) -> None:
    """A recalled or unapproved registry agent, a site's translation (every code set named, in
    order), a list the EHR could not give whole: each one, alone, turns the rule's BLOCK into
    HUMAN_REVIEW and says so."""
    manifest = triage_agent.manifest
    live = apply_policy(manifest, abusive(), {}, None, SCREENED)
    assert live.outcome is Outcome.BLOCK
    instead = "a person decides instead of its rule's BLOCK"
    caps: list[tuple[dict[str, Any], tuple[str, ...]]] = [
        ({"blocks_to_person": "recalled"}, (f"recalled: {instead}",)),
        (
            {"site_code": ("t2d", "t1d")},
            (f"site code translated (t1d, t2d): {instead}",),
        ),
        (
            {"not_offered": ("meds may be incomplete", "allergies may be incomplete")},
            (f"meds may be incomplete: {instead}", f"allergies may be incomplete: {instead}"),
        ),
    ]
    for cap, said in caps:
        held = apply_policy(manifest, abusive(), {}, None, SCREENED, **cap)
        assert held.outcome is Outcome.HUMAN_REVIEW, cap
        assert held.reasons == (*live.reasons, *said), cap
        assert (held.rule, held.recommendation) == (live.rule, live.recommendation)


def test_each_cap_alone_turns_auto_into_human_review_with_its_reason(
    triage_agent: Agent,
) -> None:
    manifest = triage_agent.manifest
    plain = apply_policy(manifest, routine(), {}, None, SCREENED)
    assert plain.outcome is Outcome.AUTO
    caps: list[tuple[dict[str, Any], tuple[str, ...]]] = [
        ({"site_code": ("t2d", "t1d")}, ("site code translated (t1d, t2d): a person decides",)),
        (
            {"not_offered": ("meds may be incomplete", "allergies may be incomplete")},
            (
                "meds may be incomplete: a person decides",
                "allergies may be incomplete: a person decides",
            ),
        ),
        ({"canned": "canned answers"}, ("canned answers; a person decides",)),
        ({"hold": "an operator's hold"}, ("automation is on hold: an operator's hold",)),
    ]
    for cap, said in caps:
        held = apply_policy(manifest, routine(), {}, None, SCREENED, **cap)
        assert held.outcome is Outcome.HUMAN_REVIEW, cap
        assert held.reasons == (*plain.reasons, *said), cap
        assert (held.recommendation, held.priority) == (plain.recommendation, plain.priority)


def test_how_a_list_the_ehr_does_not_offer_is_said() -> None:
    assert limitation(
        "medications", ["MedicationStatement", "MedicationDispense"], "Epic, 2026"
    ) == (
        "medications may be incomplete: read without MedicationStatement, MedicationDispense, "
        "which this EHR does not offer (declared, Epic, 2026)"
    )


# -- where a rule's condition starts to match ------------------------------------------------------


def test_a_conditions_bounds_are_inclusive() -> None:
    """A rule matches at its bound exactly: the confidence it asks for, the probability it asks
    for, and the lowest and highest expected score."""
    yes = answer("q", "yes", 0.6, probabilities={"yes": 0.35, "no": 0.65})
    assert matches(Condition(question="q", labels=["yes"], min_confidence=0.6), yes)
    assert not matches(Condition(question="q", labels=["yes"], min_confidence=0.61), yes)
    assert matches(Condition(question="q", labels=["yes"], min_probability=0.35), yes)
    assert not matches(Condition(question="q", labels=["yes"], min_probability=0.36), yes)
    scored = answer("q", "mid", 0.9, value=2.0)
    assert matches(Condition(question="q", min_score=2.0), scored)
    assert not matches(Condition(question="q", min_score=2.1), scored)
    assert matches(Condition(question="q", max_score=2.0), scored)
    assert matches(Condition(question="q", max_score=3.0), scored)
    assert not matches(Condition(question="q", max_score=1.9), scored)
    assert not matches(Condition(question="q", max_score=3.0), answer("q", "mid", 0.9))


# -- a replay --------------------------------------------------------------------------------------


def test_a_replay_passes_on_each_input_it_was_given(triage_agent: Agent) -> None:
    """`PolicyInputs.apply` is `apply_policy` with what the decision was given, every part of
    it: each case below changes the outcome or the reasons when that part is dropped."""
    manifest = triage_agent.manifest
    level_2 = manifest.model_copy(
        update={"risk": Risk(level=RiskLevel.CLINICAL_SUPPORT, category="t", rationale="t")}
    )
    approved = GovernanceOverride(approved_by="CMIO", reference="AI-2026-09")
    cases: list[tuple[AgentManifest, dict[str, Answer], dict[str, Any]]] = [
        (level_2, routine(), {"governance": approved}),
        (manifest, routine(), {"hold": "an operator's hold"}),
        (manifest, abusive(), {"blocks_to_person": "recalled"}),
        (manifest, routine(), {"not_offered": ("meds may be incomplete",)}),
        (manifest, routine(), {"site_code": ("t1d",)}),
        (manifest, routine(), {"canned": "canned answers"}),
        (manifest, routine(), {"caps": ("2 of 3 runs agreed",)}),
        (manifest, routine(), {"actions": ("action 'x' is never released without a person",)}),
    ]
    for chosen, answers, given in cases:
        inputs = PolicyInputs(answers=answers, failures={}, variants=SCREENED, **given)
        expected = apply_policy(chosen, answers, {}, variants=SCREENED, **given)
        assert inputs.apply(chosen) == expected, given
        assert apply_policy(chosen, answers, {}, variants=SCREENED) != expected, given
