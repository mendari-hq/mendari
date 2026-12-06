# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import re
from typing import Any

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from mendari import Agent, GovernanceOverride, Outcome, Priority, RiskLevel, load_agent
from mendari.core.policy import PolicyInputs, apply_policy, threshold_reason
from mendari.core.spec import AgentManifest, Risk
from mendari.providers import Answer, ProviderInfo
from tests.conftest import CLINICAL_DIR, TRIAGE_DIR

INFO = ProviderInfo(slot="test", variant="test", type="test")
# The variants running: the triage fixture's policy automates only while its screen runs an
# agent (automation_requires).
SCREENED = {"router": "rules", "screen": "agent"}


def answer(question: str, label: str, confidence: float) -> Answer:
    return Answer(question, label, confidence, {label: confidence}, INFO)


def at_level(manifest: AgentManifest, level: RiskLevel) -> AgentManifest:
    return manifest.model_copy(
        update={"risk": Risk(level=level, category="test", rationale="test")}
    )


def routine(label: str, confidence: float) -> dict[str, Answer]:
    """A team, and a screen that finds no same-day symptom and no insult."""
    return {
        "destination": answer("destination", label, confidence),
        "urgency": answer("urgency", "no", 0.95),
        "abusive": answer("abusive", "no", 0.95),
    }


def emergency(urgency_probability: float = 0.40) -> dict[str, Answer]:
    """A confident team, and a screen that gives same-day symptoms `urgency_probability`."""
    return {
        "destination": answer("destination", "billing", 0.99),
        "urgency": answer("urgency", "yes", urgency_probability),
        "abusive": answer("abusive", "no", 0.95),
    }


@pytest.mark.parametrize(
    ("label", "confidence", "outcome"),
    [
        ("nurse", 0.95, Outcome.AUTO),
        ("nurse", 0.90, Outcome.AUTO),
        ("nurse", 0.89, Outcome.HUMAN_REVIEW),
        ("nurse", 0.50, Outcome.HUMAN_REVIEW),
        ("nurse", 0.49, Outcome.ABSTAIN),
        # The front desk needs more confidence (its own threshold, 0.95).
        ("front_desk", 0.93, Outcome.HUMAN_REVIEW),
        ("front_desk", 0.96, Outcome.AUTO),
        # Billing is never automated (`allow_auto: false`), however sure.
        ("billing", 0.99, Outcome.HUMAN_REVIEW),
    ],
)
def test_thresholds(triage_agent: Agent, label: str, confidence: float, outcome: Outcome) -> None:
    result = apply_policy(triage_agent.manifest, routine(label, confidence), {}, None, SCREENED)
    assert result.outcome is outcome
    assert result.recommendation == (None if outcome is Outcome.ABSTAIN else label)


def test_emergency_rule_wins_over_confident_routing(triage_agent: Agent) -> None:
    result = apply_policy(triage_agent.manifest, emergency(), {})
    assert result.outcome is Outcome.HUMAN_REVIEW
    assert result.recommendation == "nurse"
    assert result.priority is Priority.STAT
    assert result.rule == "possible-emergency"


# Each way a manifest may write false that a `bool` reads as False: YAML's own `false`, and a word
# or a number in its place (`allow_auto: "false"`, `allow_auto: no` quoted, `allow_auto: 0`).
FALSE: list[Any] = [False, 0, "false", "False", "no", "off", "0", "f", "n"]


@pytest.mark.parametrize("never", FALSE, ids=repr)
def test_a_label_the_manifest_never_automates_never_is_however_false_is_written(
    triage_agent: Agent, never: Any
) -> None:
    """`allow_auto` is read as a truth value (`_caps`), so what makes the word `"false"` false is
    the field's type, `bool`: typed `Any`, it stayed a word, which is true, and a confident
    billing message automated (the second re-check's finding 1). However a manifest writes
    false, the label is never automated."""
    raw = triage_agent.manifest.model_dump(by_alias=True)
    raw["policy"]["labels"]["billing"]["allow_auto"] = never
    manifest = AgentManifest.model_validate(raw)
    assert manifest.policy.labels["billing"].allow_auto is False
    result = apply_policy(manifest, routine("billing", 0.99), {}, None, SCREENED)
    assert result.outcome is Outcome.HUMAN_REVIEW
    assert result.reasons[-1] == "policy never automates 'billing'"


def test_emergency_rule_respects_its_confidence_floor(triage_agent: Agent) -> None:
    assert apply_policy(triage_agent.manifest, emergency(0.30), {}).rule is None


def test_provider_failure_never_automates(triage_agent: Agent) -> None:
    answers = {"destination": answer("destination", "nurse", 0.99)}
    result = apply_policy(triage_agent.manifest, answers, {"urgency": "timeout"})
    assert result.outcome is Outcome.HUMAN_REVIEW
    assert any("timeout" in reason for reason in result.reasons)


def test_the_confidence_thresholds_reason_is_known_as_theirs(triage_agent: Agent) -> None:
    """Each of the thresholds' three reasons (AUTO, below the auto threshold, below the review
    threshold) is theirs (`threshold_reason`), for a CDS Hooks card to leave out its bare
    figures; a rule's, a cap's and a missing answer's are not."""
    thresholds = ((0.95, Outcome.AUTO), (0.60, Outcome.HUMAN_REVIEW), (0.30, Outcome.ABSTAIN))
    for confidence, outcome in thresholds:
        result = apply_policy(
            triage_agent.manifest, routine("nurse", confidence), {}, None, SCREENED
        )
        assert result.outcome is outcome and result.rule is None
        first, *others = result.reasons
        assert threshold_reason(first) and not any(map(threshold_reason, others)), result.reasons
    capped = apply_policy(triage_agent.manifest, routine("nurse", 0.99), {"urgency": "timeout"})
    assert [threshold_reason(reason) for reason in capped.reasons] == [True, False]
    missing = apply_policy(triage_agent.manifest, {}, {"destination": "timeout"})
    for result in (apply_policy(triage_agent.manifest, emergency(), {}), missing):
        assert result.reasons and not any(map(threshold_reason, result.reasons)), result.reasons


@pytest.mark.parametrize(
    ("confidence", "outcome", "reason"),
    [
        (0.95, Outcome.AUTO, "confidence 0.95 >= auto threshold 0.90"),
        (0.90, Outcome.AUTO, "confidence 0.90 >= auto threshold 0.90"),
        # Two places would say "0.90 is below ... 0.90" and "0.50 < ... 0.50": each says its own.
        (0.8996, Outcome.HUMAN_REVIEW, "confidence 0.8996 is below the auto threshold 0.9 for"),
        (0.899, Outcome.HUMAN_REVIEW, "confidence 0.899 is below the auto threshold 0.9 for"),
        (0.9004, Outcome.AUTO, "confidence 0.9004 >= auto threshold 0.9"),
        (0.60, Outcome.HUMAN_REVIEW, "confidence 0.60 is below the auto threshold 0.90 for"),
        (0.4996, Outcome.ABSTAIN, "confidence 0.4996 < review threshold 0.5"),
        (0.30, Outcome.ABSTAIN, "confidence 0.30 < review threshold 0.50"),
    ],
)
def test_a_threshold_s_reason_never_says_the_opposite_of_its_comparison(
    triage_agent: Agent, confidence: float, outcome: Outcome, reason: str
) -> None:
    """The reason wrote both figures to two places, so it could contradict the comparison that
    decided: "confidence 0.90 is below the auto threshold 0.90". Two places stay, unless they
    would read as equal figures that are not; then each is written exactly."""
    result = apply_policy(triage_agent.manifest, routine("nurse", confidence), {}, None, SCREENED)
    assert result.outcome is outcome
    assert result.reasons[0].startswith(reason) and threshold_reason(result.reasons[0])


@pytest.mark.parametrize(
    ("confidence", "outcome", "reason"),
    [
        # Below 1e-6, where even a Decimal's own str() would write an exponent (5E-8).
        (5e-08, Outcome.AUTO, "confidence 0.00000005 >= auto threshold 0.00000003"),
        (
            2e-08,
            Outcome.HUMAN_REVIEW,
            "confidence 0.00000002 is below the auto threshold 0.00000003 for",
        ),
        (5e-09, Outcome.ABSTAIN, "confidence 0.000000005 < review threshold 0.00000001"),
    ],
)
def test_a_threshold_s_exact_figures_are_written_without_an_exponent(
    triage_agent: Agent, confidence: float, outcome: Outcome, reason: str
) -> None:
    """A threshold need only lie in [0, 1]: figures two places would both write as 0.00 are
    written exactly, and as digits and a point ("0.00000005", never Python's "5e-08"), so the
    console's pattern of an engine line (`dashboard/manifest.js`, `ENGINE_ONLY`) still reads
    the AUTO reason as one and hides it."""
    policy = triage_agent.manifest.policy
    thresholds = policy.thresholds.model_copy(update={"auto": 3e-08, "review": 1e-08})
    manifest = triage_agent.manifest.model_copy(
        update={"policy": policy.model_copy(update={"thresholds": thresholds, "labels": {}})}
    )
    result = apply_policy(manifest, routine("nurse", confidence), {}, None, SCREENED)
    assert result.outcome is outcome
    first = result.reasons[0]
    assert first.startswith(reason) and threshold_reason(first) and "e-" not in first.lower()
    if outcome is Outcome.AUTO:  # the console's pattern, as written in manifest.js
        assert re.fullmatch(r"confidence [\d.]+ >= auto threshold [\d.]+", first)


@settings(max_examples=300, deadline=None)
@given(confidence=st.floats(min_value=0.0, max_value=1.0))
def test_a_threshold_s_figures_read_back_as_the_comparison_that_decided(
    triage_agent: Agent, confidence: float
) -> None:
    """Whatever the confidence, its figure and the threshold's, read back as numbers, compare as
    the policy compared them (the nurse's thresholds: 0.90 and 0.50)."""
    result = apply_policy(triage_agent.manifest, routine("nurse", confidence), {}, None, SCREENED)
    words = result.reasons[0].split()
    shown, bound = float(words[1]), float(words[7] if words[2] == "is" else words[5])
    if result.outcome is Outcome.AUTO:
        assert shown >= bound and words[2] == ">="
    else:
        assert shown < bound and words[2] in ("<", "is")


def test_a_site_code_is_named_in_the_reasons_whatever_the_outcome(triage_agent: Agent) -> None:
    """The `site_code` cap (LP-23i) turns AUTO into HUMAN_REVIEW; a decision already going to a
    person (below the auto threshold, below the review threshold, a rule's HUMAN_REVIEW) keeps
    its outcome and recommendation, and its reasons name the translation too, once."""
    translated = "site code translated (t1d, t2d): a person decides"
    cases = [
        (routine("nurse", 0.95), Outcome.AUTO, Outcome.HUMAN_REVIEW),
        (routine("nurse", 0.70), Outcome.HUMAN_REVIEW, Outcome.HUMAN_REVIEW),
        (routine("nurse", 0.30), Outcome.ABSTAIN, Outcome.ABSTAIN),
        (emergency(), Outcome.HUMAN_REVIEW, Outcome.HUMAN_REVIEW),
    ]
    for answers, alone, through in cases:
        plain = apply_policy(triage_agent.manifest, answers, {}, None, SCREENED)
        site = apply_policy(
            triage_agent.manifest, answers, {}, None, SCREENED, site_code=("t2d", "t1d", "t2d")
        )
        assert (plain.outcome, site.outcome) == (alone, through)
        assert not any("site code" in reason for reason in plain.reasons)
        assert site.reasons.count(translated) == 1, site.reasons
        if alone is not Outcome.AUTO:
            assert site.reasons == (*plain.reasons, translated)
            assert (site.recommendation, site.priority, site.rule) == (
                plain.recommendation,
                plain.priority,
                plain.rule,
            )


def test_canned_answers_never_block_alone(triage_agent: Agent) -> None:
    """The `canned` cap turns a rule's BLOCK (final at once, seen by nobody) into HUMAN_REVIEW,
    as it turns AUTO: the rule, recommendation and priority stay, and the reason says why."""
    canned = "canned answers: MENDARI_AGENT_URL is not set"
    policy = triage_agent.manifest.policy
    blocking = policy.rules[0].model_copy(update={"outcome": Outcome.BLOCK})
    manifest = triage_agent.manifest.model_copy(
        update={"policy": policy.model_copy(update={"rules": [blocking, *policy.rules[1:]]})}
    )
    live = apply_policy(manifest, emergency(), {})
    assert live.outcome is Outcome.BLOCK and live.rule == "possible-emergency"
    held = apply_policy(manifest, emergency(), {}, canned=canned)
    assert held.outcome is Outcome.HUMAN_REVIEW
    assert (held.rule, held.recommendation, held.priority) == (
        live.rule,
        live.recommendation,
        live.priority,
    )
    instead = f"{canned}: a person decides instead of its rule's BLOCK"
    assert held.reasons == (*live.reasons, instead)


def test_the_site_code_not_offered_and_canned_reasons_read_in_the_order_of_the_steps(
    triage_agent: Agent,
) -> None:
    """Steps 4 to 6 give their reasons in that order (the module's docstring): the site code's,
    each list not offered, then the canned answers', whether they turn AUTO into HUMAN_REVIEW,
    the decision already went to a person (below the auto threshold, below the review threshold,
    a rule's HUMAN_REVIEW) or they send a rule's BLOCK to one. The canned answers' came first
    when the decision already went to a person."""
    canned = "canned answers: MENDARI_AGENT_URL is not set"
    limit = "medications may be incomplete"
    caps: dict[str, Any] = {"site_code": ("t1d",), "not_offered": (limit,), "canned": canned}
    steps = ("site code translated (t1d)", limit, canned)
    in_order = (
        "site code translated (t1d): a person decides",
        f"{limit}: a person decides",
        f"{canned}; a person decides",
    )
    for answers, alone in (
        (routine("nurse", 0.95), Outcome.AUTO),
        (routine("nurse", 0.70), Outcome.HUMAN_REVIEW),
        (routine("nurse", 0.30), Outcome.ABSTAIN),
        (emergency(), Outcome.HUMAN_REVIEW),
    ):
        plain = apply_policy(triage_agent.manifest, answers, {}, None, SCREENED)
        capped = apply_policy(triage_agent.manifest, answers, {}, None, SCREENED, **caps)
        assert plain.outcome is alone
        assert capped.reasons == (*plain.reasons, *in_order), alone

    policy = triage_agent.manifest.policy
    blocking = policy.rules[0].model_copy(update={"outcome": Outcome.BLOCK})
    manifest = triage_agent.manifest.model_copy(
        update={"policy": policy.model_copy(update={"rules": [blocking, *policy.rules[1:]]})}
    )
    live = apply_policy(manifest, emergency(), {})
    held = apply_policy(manifest, emergency(), {}, **caps)
    instead = tuple(f"{step}: a person decides instead of its rule's BLOCK" for step in steps)
    assert (live.outcome, held.outcome) == (Outcome.BLOCK, Outcome.HUMAN_REVIEW)
    assert held.reasons == (*live.reasons, *instead)


def test_missing_primary_answer_abstains(triage_agent: Agent) -> None:
    answers = {"urgency": answer("urgency", "no", 0.9), "abusive": answer("abusive", "no", 0.9)}
    result = apply_policy(triage_agent.manifest, answers, {"destination": "rate_limited"})
    assert result.outcome is Outcome.ABSTAIN
    assert result.recommendation is None
    assert "rate_limited" in result.reasons[0]


@pytest.mark.parametrize("level", [RiskLevel.CLINICAL_SUPPORT, RiskLevel.PATIENT_PREDICTION])
def test_risk_levels_2_and_3_require_review_unless_governance_allows(
    triage_agent: Agent, level: RiskLevel
) -> None:
    manifest = at_level(triage_agent.manifest, level)
    unapproved = apply_policy(manifest, routine("nurse", 0.99), {}, None, SCREENED)
    assert unapproved.outcome is Outcome.HUMAN_REVIEW
    governance = GovernanceOverride(approved_by="CMIO", reference="AI-committee-2026-09")
    result = apply_policy(manifest, routine("nurse", 0.99), {}, governance, SCREENED)
    assert result.outcome is Outcome.AUTO
    assert any("governance override" in reason for reason in result.reasons)


@pytest.mark.parametrize("level", [-1, 5, 9, 1.5, "administrative"], ids=repr)
def test_a_risk_level_outside_the_five_is_refused(triage_agent: Agent, level: Any) -> None:
    """A risk level is one of the five (`RiskLevel`), each of which loads. Typed `int`, -1
    loaded and automated as an administrative agent does, and 9 loaded (the second re-check's
    finding 1): a manifest names its own risk, and one outside the scale is refused."""
    raw = triage_agent.manifest.model_dump(by_alias=True)
    for known in RiskLevel:
        raw["risk"]["level"] = int(known)
        assert AgentManifest.model_validate(raw).risk.level is known
    raw["risk"]["level"] = level
    with pytest.raises(ValidationError) as refused:
        AgentManifest.model_validate(raw)
    assert [error["loc"] for error in refused.value.errors()] == [("risk", "level")]


@pytest.mark.parametrize("bounds", [(1.5, 2.5), ("1.5", "2.5")], ids=["numbers", "quoted"])
def test_a_rule_s_score_bounds_hold_as_the_numbers_they_are_written_as(bounds: Any) -> None:
    """A rule's score bounds are compared with the expected score (`matches`), so what makes
    `"2.5"` a bound is the field's type, `float`: typed `Any`, a bound written as a word loaded,
    and every decision the rule read then raised (the second re-check's finding 1, probed over
    every field a decision reads). Written as a number or quoted, each bound holds as that
    number: the clinical-review fixture's severity rule matches from one to the other, both
    included, and nowhere else."""
    raw = yaml.safe_load((CLINICAL_DIR / "agent.yaml").read_text())
    when = raw["policy"]["rules"][0]["when"]
    when["min_score"], when["max_score"] = bounds
    manifest = AgentManifest.model_validate(raw)
    assert (manifest.policy.rules[0].when.min_score, manifest.policy.rules[0].when.max_score) == (
        1.5,
        2.5,
    )

    def severity(value: float) -> dict[str, Answer]:
        expected = Answer("severity", "moderate", 0.9, {"moderate": 0.9}, INFO, value=value)
        return {"disposition": answer("disposition", "self_care", 0.95), "severity": expected}

    rules = [apply_policy(manifest, severity(v), {}).rule for v in (1.4, 1.5, 2.0, 2.5, 2.6)]
    assert rules == [None, "moderate-or-worse", "moderate-or-worse", "moderate-or-worse", None]


def test_risk_level_4_is_never_autonomous(triage_agent: Agent) -> None:
    manifest = at_level(triage_agent.manifest, RiskLevel.TIME_CRITICAL)
    governance = GovernanceOverride(approved_by="CMIO", reference="AI-committee-2026-09")
    result = apply_policy(manifest, routine("nurse", 0.99), {}, governance, SCREENED)
    assert result.outcome is Outcome.HUMAN_REVIEW


def test_governance_override_needs_accountability() -> None:
    with pytest.raises(ValueError, match="approver"):
        GovernanceOverride(approved_by=" ", reference="x")


def test_automation_can_require_provider_variants(triage_agent: Agent) -> None:
    raw = triage_agent.manifest.model_dump(by_alias=True)
    raw["policy"]["automation_requires"] = {"screen": ["checked", "repeated"]}
    manifest = AgentManifest.model_validate(raw)
    answers = routine("nurse", 0.99)
    guarded = apply_policy(manifest, answers, {}, None, {"router": "agent", "screen": "rules"})
    assert guarded.outcome is Outcome.HUMAN_REVIEW
    assert "automation requires screen = checked or repeated (running: rules)" in guarded.reasons
    allowed = {"router": "agent", "screen": "checked"}
    assert apply_policy(manifest, answers, {}, None, allowed).outcome is Outcome.AUTO
    assert apply_policy(manifest, answers, {}).outcome is Outcome.HUMAN_REVIEW  # not told: no AUTO

    raw["policy"]["automation_requires"] = {"screen": ["nope"], "missing": ["x"]}
    with pytest.raises(ValidationError, match="unknown slot 'missing'") as error:
        AgentManifest.model_validate(raw)
    assert "unknown: ['nope']" in str(error.value)


# -- the actions cap (spec §13): a proposal that could not be released with AUTO ---------------

STOP = "action 'renew_prescription' (order) is never released without a person"
UNDECLARED = "the agent proposed an action its manifest does not declare"


def test_a_stopped_action_turns_auto_into_human_review_and_changes_nothing_else(
    triage_agent: Agent,
) -> None:
    manifest = triage_agent.manifest
    answers = routine("nurse", 0.95)
    plain = apply_policy(manifest, answers, {}, None, SCREENED)
    assert plain.outcome is Outcome.AUTO
    stopped = apply_policy(manifest, answers, {}, None, SCREENED, actions=(STOP,))
    assert stopped.outcome is Outcome.HUMAN_REVIEW
    assert (stopped.recommendation, stopped.priority, stopped.rule) == (
        plain.recommendation,
        plain.priority,
        plain.rule,
    )
    assert stopped.reasons == (*plain.reasons, f"{STOP}; a person decides")
    # Each stop once, in order, however often it is given.
    several = apply_policy(manifest, answers, {}, None, SCREENED, actions=(STOP, UNDECLARED, STOP))
    assert several.reasons[-2:] == (f"{STOP}; a person decides", f"{UNDECLARED}; a person decides")
    assert apply_policy(manifest, answers, {}, None, SCREENED, actions=()) == plain


@pytest.mark.parametrize(
    ("label", "confidence", "outcome"),
    [("nurse", 0.80, Outcome.HUMAN_REVIEW), ("nurse", 0.40, Outcome.ABSTAIN)],
)
def test_a_decision_already_going_to_a_person_keeps_its_outcome_and_gets_the_reason(
    triage_agent: Agent, label: str, confidence: float, outcome: Outcome
) -> None:
    manifest = triage_agent.manifest
    answers = routine(label, confidence)
    plain = apply_policy(manifest, answers, {}, None, SCREENED)
    stopped = apply_policy(manifest, answers, {}, None, SCREENED, actions=(STOP,))
    assert plain.outcome is stopped.outcome is outcome
    assert (stopped.recommendation, stopped.priority) == (plain.recommendation, plain.priority)
    assert stopped.reasons == (*plain.reasons, f"{STOP}; a person decides")
    assert [reason for reason in stopped.reasons if reason.startswith(STOP)] == [
        f"{STOP}; a person decides"
    ]


def test_a_block_stands_and_says_nothing_of_the_action(triage_agent: Agent) -> None:
    """A rule's BLOCK blocks every action: the cap neither lowers it to a person nor adds a
    reason. (Unlike the caps that turn a rule's BLOCK into HUMAN_REVIEW, this one has nothing
    to protect by doing so: no action is released under a BLOCK.)"""
    raw = triage_agent.manifest.model_dump(by_alias=True)
    raw["policy"]["rules"].insert(
        0,
        {
            "name": "block-billing",
            "when": {"question": "destination", "labels": ["billing"]},
            "outcome": "BLOCK",
            "reason": "Billing messages are not routed here.",
        },
    )
    manifest = AgentManifest.model_validate(raw)
    answers = routine("billing", 0.99)
    plain = apply_policy(manifest, answers, {}, None, SCREENED)
    stopped = apply_policy(manifest, answers, {}, None, SCREENED, actions=(STOP, UNDECLARED))
    assert plain.outcome is Outcome.BLOCK and stopped == plain


def test_the_stop_is_kept_with_the_cap_that_also_lowered_the_decision(triage_agent: Agent) -> None:
    """A hold, a provider failure or a risk cap lowers the decision first; the action's reason
    is still given, so a reviewer reads why an action waits."""
    manifest = triage_agent.manifest
    answers = routine("nurse", 0.95)
    held = apply_policy(
        manifest, answers, {}, None, SCREENED, hold="an operator's hold", actions=(STOP,)
    )
    assert held.outcome is Outcome.HUMAN_REVIEW
    assert held.reasons[-2:] == (
        "automation is on hold: an operator's hold",
        f"{STOP}; a person decides",
    )
    risky = at_level(manifest, RiskLevel.TIME_CRITICAL)
    capped = apply_policy(risky, answers, {}, None, SCREENED, actions=(STOP,))
    assert capped.outcome is Outcome.HUMAN_REVIEW
    assert capped.reasons[-2:] == (
        "risk level 4 requires human review",
        f"{STOP}; a person decides",
    )
    # Governance lifts the risk cap at levels 2 and 3, and never this one.
    approved = GovernanceOverride(approved_by="CMIO", reference="AI-committee-2026-09")
    level_2 = at_level(manifest, RiskLevel.CLINICAL_SUPPORT)
    assert apply_policy(level_2, answers, {}, approved, SCREENED).outcome is Outcome.AUTO
    lifted = apply_policy(level_2, answers, {}, approved, SCREENED, actions=(STOP,))
    assert lifted.outcome is Outcome.HUMAN_REVIEW


def test_the_policys_inputs_keep_the_stops_so_it_is_applied_again_the_same(
    triage_agent: Agent,
) -> None:
    manifest = triage_agent.manifest
    inputs = PolicyInputs(routine("nurse", 0.95), {}, None, SCREENED, actions=(STOP,))
    assert inputs.apply(manifest) == apply_policy(
        manifest, routine("nurse", 0.95), {}, None, SCREENED, actions=(STOP,)
    )
    assert inputs.apply(manifest).outcome is Outcome.HUMAN_REVIEW
    assert PolicyInputs(routine("nurse", 0.95), {}, None, SCREENED).actions == ()


_TRIAGE = load_agent(TRIAGE_DIR).manifest
_ORDER = {Outcome.AUTO: 0, Outcome.HUMAN_REVIEW: 1, Outcome.ABSTAIN: 1, Outcome.BLOCK: 1}
_STOPS = st.lists(
    st.one_of(st.just(STOP), st.just(UNDECLARED), st.text(min_size=1, max_size=30)), max_size=4
)


@settings(max_examples=300, deadline=None)
@given(
    destination=st.sampled_from(list(_TRIAGE.questions["destination"].criteria)),
    confidence=st.floats(0.0, 1.0, allow_nan=False),
    urgency=st.sampled_from(list(_TRIAGE.questions["urgency"].criteria)),
    urgent_confidence=st.floats(0.0, 1.0, allow_nan=False),
    abusive=st.sampled_from(list(_TRIAGE.questions["abusive"].criteria)),
    abusive_confidence=st.floats(0.0, 1.0, allow_nan=False),
    level=st.sampled_from(list(RiskLevel)),
    governed=st.booleans(),
    failed=st.booleans(),
    hold=st.one_of(st.none(), st.just("a hold")),
    canned=st.one_of(st.none(), st.just("canned answers")),
    stops=_STOPS,
)
def test_no_proposal_raises_an_outcome(
    destination: str,
    confidence: float,
    urgency: str,
    urgent_confidence: float,
    abusive: str,
    abusive_confidence: float,
    level: RiskLevel,
    governed: bool,
    failed: bool,
    hold: str | None,
    canned: str | None,
    stops: list[str],
) -> None:
    """Policy only lowers automation, the actions cap included: whatever the answers, the caps
    and the stops, the outcome with stops is the outcome without, or HUMAN_REVIEW where that
    was AUTO; the recommendation, the priority and the rule do not change; and nothing a
    proposal says ever makes a decision AUTO that was not."""
    manifest = at_level(_TRIAGE, level)
    answers = {
        "destination": answer("destination", destination, confidence),
        "urgency": answer("urgency", urgency, urgent_confidence),
        "abusive": answer("abusive", abusive, abusive_confidence),
    }
    governance = GovernanceOverride("cmo", "ref") if governed else None
    failures = {"urgency": "timeout"} if failed else {}
    options: dict[str, Any] = {"hold": hold, "canned": canned}
    plain = apply_policy(manifest, answers, failures, governance, SCREENED, **options)
    stopped = apply_policy(
        manifest, answers, failures, governance, SCREENED, actions=tuple(stops), **options
    )
    if plain.outcome is Outcome.AUTO and stops:
        assert stopped.outcome is Outcome.HUMAN_REVIEW
    else:
        assert stopped.outcome is plain.outcome
    assert _ORDER[stopped.outcome] >= _ORDER[plain.outcome]
    assert (stopped.recommendation, stopped.priority, stopped.rule) == (
        plain.recommendation,
        plain.priority,
        plain.rule,
    )
    assert stopped.reasons[: len(plain.reasons)] == plain.reasons  # reasons are only added
    if stopped.outcome is Outcome.AUTO:
        assert not stops and stopped == plain


WAITS = "an earlier decision in its workflow run (aaaaaaaa) waits for a person"


def test_the_workflow_run_cap_turns_auto_into_human_review_saying_a_person_decides(
    triage_agent: Agent,
) -> None:
    manifest = triage_agent.manifest
    confident = routine("nurse", 0.95)
    assert apply_policy(manifest, confident, {}, None, SCREENED).outcome is Outcome.AUTO
    result = apply_policy(manifest, confident, {}, None, SCREENED, workflow_run=(WAITS,))
    assert result.outcome is Outcome.HUMAN_REVIEW
    assert result.recommendation == "nurse"
    assert result.reasons[-1] == f"{WAITS}; a person decides"


@pytest.mark.parametrize(
    ("confidence", "expected"),
    [(0.70, Outcome.HUMAN_REVIEW), (0.30, Outcome.ABSTAIN)],
)
def test_the_workflow_run_cap_keeps_an_outcome_already_going_to_a_person_and_adds_its_reason(
    triage_agent: Agent, confidence: float, expected: Outcome
) -> None:
    manifest = triage_agent.manifest
    answers = routine("nurse", confidence)
    plain = apply_policy(manifest, answers, {}, None, SCREENED)
    assert plain.outcome is expected
    capped = apply_policy(manifest, answers, {}, None, SCREENED, workflow_run=(WAITS,))
    assert capped.outcome is expected
    assert capped.recommendation == plain.recommendation
    assert capped.reasons == (*plain.reasons, f"{WAITS}; a person decides")


def test_the_workflow_run_cap_leaves_a_block_standing_with_its_reason_as_a_note(
    triage_agent: Agent,
) -> None:
    manifest = triage_agent.manifest
    abusive = {
        "destination": answer("destination", "nurse", 0.99),
        "urgency": answer("urgency", "no", 0.95),
        "abusive": answer("abusive", "yes", 0.99),
    }
    plain = apply_policy(manifest, abusive, {}, None, SCREENED)
    assert plain.outcome is Outcome.BLOCK
    capped = apply_policy(manifest, abusive, {}, None, SCREENED, workflow_run=(WAITS,))
    assert capped.outcome is Outcome.BLOCK
    assert capped.reasons == (*plain.reasons, WAITS)


def test_the_workflow_run_cap_comes_after_the_actions_cap(triage_agent: Agent) -> None:
    manifest = triage_agent.manifest
    confident = routine("nurse", 0.95)
    result = apply_policy(
        manifest,
        confident,
        {},
        None,
        SCREENED,
        caps=("2 of 3 runs agreed on destination",),
        actions=(STOP,),
        workflow_run=(WAITS,),
    )
    assert result.outcome is Outcome.HUMAN_REVIEW
    assert result.reasons[-3:] == (
        "2 of 3 runs agreed on destination; a person decides",
        f"{STOP}; a person decides",
        f"{WAITS}; a person decides",
    )


def test_no_governance_approval_lifts_the_workflow_run_cap(triage_agent: Agent) -> None:
    approved = GovernanceOverride(approved_by="CMIO", reference="AI-committee-2026-09")
    level_2 = at_level(triage_agent.manifest, RiskLevel.CLINICAL_SUPPORT)
    confident = routine("nurse", 0.95)
    assert apply_policy(level_2, confident, {}, approved, SCREENED).outcome is Outcome.AUTO
    capped = apply_policy(level_2, confident, {}, approved, SCREENED, workflow_run=(WAITS,))
    assert capped.outcome is Outcome.HUMAN_REVIEW
    assert capped.reasons[-1] == f"{WAITS}; a person decides"


def test_policy_inputs_carry_the_workflow_run_cap_to_a_replay(triage_agent: Agent) -> None:
    manifest = triage_agent.manifest
    confident = routine("nurse", 0.95)
    inputs = PolicyInputs(confident, {}, None, SCREENED, workflow_run=(WAITS,))
    assert inputs.apply(manifest) == apply_policy(
        manifest, confident, {}, None, SCREENED, workflow_run=(WAITS,)
    )
    assert inputs.apply(manifest).outcome is Outcome.HUMAN_REVIEW
    assert PolicyInputs(confident, {}, None, SCREENED).workflow_run == ()
