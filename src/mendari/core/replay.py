# SPDX-License-Identifier: Apache-2.0
"""Offline decision replay. No authority, provider, agent, credentials or store."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from mendari.core import decision
from mendari.core import replay_arithmetic as math64
from mendari.core import replay_wire as wire
from mendari.core import workflow_runs as workflow
from mendari.core.canonical import canonical
from mendari.core.policy import GovernanceOverride, PolicyInputs, check_of
from mendari.core.policy_view import CheckedView, Declared, OrderedCondition, PolicyView, Proposal
from mendari.core.spec import (
    Effect,
    LabelPolicy,
    Outcome,
    Policy,
    PolicyRule,
    Priority,
    Risk,
    RiskLevel,
    Thresholds,
)
from mendari.providers.base import Answer, ProviderInfo


@dataclass(frozen=True)
class Report:
    status: str
    differences: tuple[str, ...] = ()
    candidate: str | None = None
    candidate_differences: tuple[str, ...] = ()
    runtime_differences: tuple[str, ...] = ()
    source_profile: str | None = None
    target_profile: str | None = None
    authenticated: bool = False
    branch: wire.Branch | None = None

    @property
    def exit_code(self) -> int:
        return _exit_code(self)

    def public(self) -> dict[str, Any]:
        return asdict(self)


def _exit_code(report: Report) -> int:
    """2 for a document not replayed, 1 for one whose replay differs, 0 for one that agrees."""
    if report.status not in ("same", "changed", "no_policy"):
        return 2
    return int(
        bool(report.differences or report.candidate_differences or report.runtime_differences)
    )


def _padded(number: int, width: int) -> str:
    """A whole number at least `width` digits long, zeros before it (as the format `0{width}d`
    writes it)."""
    return str(number).zfill(width)


def _number(number: str | None) -> float | None:
    return None if number is None else math64.real(number)


def _rule(i: int, r: wire.Condition, profile: str) -> PolicyRule:
    # Decimal ordinal names are nonempty even at zero. Never pass a raw ordinal
    # to a truth test or use a presentation string from the record.
    when = OrderedCondition(
        question=str(r.question),
        labels=[str(n) for n in r.labels],
        min_confidence=math64.probability(r.min_confidence),
        min_probability=_number(r.min_probability),
        min_score=_number(r.min_score),
        max_score=_number(r.max_score),
        traversal=tuple(str(n) for n in r.order),
        arithmetic=profile,
    )
    return PolicyRule(
        name=str(i),
        when=when,
        outcome=Outcome(r.outcome),
        recommendation=None if r.recommendation is None else str(r.recommendation),
        priority=None if r.priority is None else Priority(r.priority),
        reason="rule",
    )


def _view(p: wire.Evaluation, priority: Priority, profile: str) -> PolicyView:
    policy = Policy(
        primary=str(p.primary),
        default_priority=priority,
        fallback="fallback",
        thresholds=Thresholds(auto=math64.probability(p.auto), review=math64.probability(p.review)),
        rules=[_rule(n, r, profile) for n, r in enumerate(p.rules)],
        labels={
            str(lp.label): LabelPolicy(
                allow_auto=lp.allow_auto, auto_threshold=_number(lp.threshold)
            )
            for lp in p.labels
        },
        automation_requires={str(s.slot): [str(i) for i in s.allowed] for s in p.variants},
    )
    return PolicyView(
        policy, Risk(level=RiskLevel(p.risk), category="offline", rationale="offline")
    )


def _proposal(item: wire.Proposal) -> CheckedView:
    declared = (
        None
        if item.effect is None
        else Declared(Effect(item.effect), item.allow_auto, item.free_text)
    )
    return CheckedView(
        Proposal("missing" if item.action is None else str(item.action), item.disputed),
        declared,
        item.refusal,
    )


def _answer(a: wire.Answer) -> Answer:
    return Answer(
        str(a.question),
        str(a.label),
        math64.probability(a.confidence),
        {str(item.label): math64.probability(item.p) for item in a.probabilities},
        ProviderInfo("offline", "offline", "offline"),
        value=_number(a.score),
    )


def _runtime(p: wire.Evaluation) -> tuple[str, ...]:
    """Include changes to a sum even when the rule's decision is unchanged."""
    vectors = {
        a.question: {v.label: math64.probability(v.p) for v in a.probabilities} for a in p.answers
    }
    return tuple(
        f"rules[{i}].mass"
        for i, r in enumerate(p.rules)
        if r.mass is not None
        and math64.bits(math64.mass(r.labels, r.order, vectors[r.question], math64.NATIVE))
        != r.mass
    )


def evaluate(facts: wire.Facts, profile: str) -> dict[str, Any]:
    """The evaluator is given facts alone. The comparison is a separate operation."""
    priority = Priority(facts.priority)
    linked = workflow.RunLink(
        "offline",
        tuple(map(str, facts.after)),
        tuple(
            workflow.Upstream(
                f"{_padded(e.position if e.prefix is None else e.prefix, 8)}-{e.position}",
                e.state,
                e.version,
            )
            for e in facts.upstream
        ),
    )
    workflow_reasons: dict[str, tuple[str, int]] = {}
    run_caps = workflow.caps(linked, trace=workflow_reasons)
    limits = [f"limit-{i}" for i in facts.limits]
    p = facts.evaluation
    proposals: list[CheckedView] = []
    action_answers: list[dict[str, Any]] = []
    reasons: list[dict[str, Any]] = []
    if p is None:
        problems = ["refused"] * min(facts.rejections, 1)
        unread = ["unreadable"] * min(facts.unreadable, 1)
        result = decision.pre_policy(priority, problems, unread, limits, run_caps)
        shadow = result.outcome if facts.shadow else None
        if problems:
            reasons.append({"code": "refused", "at": None})
        if unread:
            reasons.append({"code": "unreadable", "at": None})
        reasons.extend({"code": "limit", "at": i} for i in facts.limits)
        reasons.extend({"code": code, "at": i} for code, i in workflow_reasons.values())
    else:
        view = _view(p, priority, profile)
        for text, (code, position) in workflow_reasons.items():
            view.bind("workflow", text, code, position)
        for group in facts.limits:
            view.bind("limit", f"limit-{group}", "limit", group)
        for group in p.translated:
            view.bind("translated", f"site-{_padded(group, 5)}", "translated", group)
        for cap in p.caps:
            view.bind("provider_cap", f"cap-{cap.group}", cap.kind + "_cap", cap.group)
        base = PolicyInputs(
            answers={str(a.question): _answer(a) for a in p.answers},
            failures={str(f.question): f.category for f in p.failures},
            variants={str(v.slot): str(v.running) for v in p.variants if v.running is not None},
            site_code=tuple(f"site-{_padded(n, 5)}" for n in p.translated),
            not_offered=limits,
            canned="canned" if p.canned else None,
            caps=tuple(f"cap-{cap.group}" for cap in p.caps),
            workflow_run=run_caps,
        )
        proposals = [_proposal(item) for item in p.proposals]
        governance = None
        if p.governance is not None:
            governance = GovernanceOverride("offline", "offline", p.governance.allow_auto)
        result, _, shadow = decision._policed(
            view,
            base,
            proposals,
            "hold" if p.holds else None,
            p.origin,
            governance,
            shadow=facts.shadow,
            over_quota=p.quota,
        )
        for i, (code, ref) in enumerate(view.passes[0]):
            step: dict[str, Any] = {"code": code, "at": None if ref is None else int(ref)}
            if view.changed_at[0] == i:
                step["changed"] = True
            if code in ("hold", "unapproved_block"):
                causes = ["origin_" + cause for cause in p.origin]
                if code == "hold":
                    if p.quota:
                        causes.insert(0, "quota")
                    causes.extend(p.holds)
                    if facts.shadow:
                        causes.append("shadow")
                step["causes"] = causes
            reasons.append(step)
        for i, proposal in enumerate(proposals):
            disposition, reason = decision.judged_action(proposal, result, not p.origin)
            action_answers.append(
                {
                    "position": i,
                    "disposition": disposition,
                    "reason": reason,
                    "check": None if proposal.spec is None else check_of(proposal.spec.effect),
                }
            )
    pending = result.outcome in decision._REVIEWED
    return {
        "outcome": result.outcome.value,
        "recommendation": None if result.recommendation is None else int(result.recommendation),
        "priority": result.priority.value,
        "rule": None if result.rule is None else int(result.rule),
        "fallback": facts.fallback and result.outcome in decision._FALLBACK,
        "held_from": None if shadow is None else shadow.value,
        "review": "pending" if pending else "not_required",
        "reasons": reasons,
        "actions": action_answers if facts.declares_actions or proposals else None,
        "outputs": [
            {"output": n, "state": "held" if pending else "not_released"} for n in facts.outputs
        ],
    }


# This bridge has one reviewed policy. Freeze its kernel and constants here before
# changing the installed candidate. A record cannot name code to import or execute: `wire.read`
# refuses every policy revision but `wire.POLICY`, and `_historical` is that one's evaluator,
# whatever the record says. Nothing selects here: a second revision admitted there needs an
# evaluator of its own and a dispatch on the record's revision here, or it would be judged as the
# first (`test_each_revision_another_reader_wrote_is_unsupported`
# holds the refusal).
def _historical(facts: wire.Facts, profile: str) -> dict[str, Any]:
    """The reviewed evaluator of `wire.POLICY`, the one revision this bridge reads."""
    return evaluate(facts, profile)


def _candidate(facts: wire.Facts, profile: str) -> dict[str, Any]:
    """The installed candidate evaluator, compared with the historical one."""
    return evaluate(facts, profile)


def _compare(ours: dict[str, Any], theirs: dict[str, Any]) -> tuple[str, ...]:
    # Compare a closed vocabulary in both directions. JSON booleans must never
    # equal an integer ordinal, even inside a nested reason or proposal.
    fields = wire.Observed.model_fields
    changed = tuple(
        name
        for name in fields
        if (name in ours) != (name in theirs)
        or (name in ours and canonical(ours[name]) != canonical(theirs[name]))
    )
    if (ours.keys() ^ theirs.keys()) - fields.keys():
        return (*changed, "shape")
    return changed


def verify(data: bytes, *, candidate: bool = False) -> Report:
    """Check one detached member. Only closed fields are returned on failure."""
    return _verified(data, None, candidate)


def _verified(data: bytes, stored: wire.Stored | None, candidate: bool) -> Report:
    try:
        original = wire.read(data)
        if stored is not None and not stored.agrees(original):
            return Report("invalid")
        # `wire.read` refuses any policy revision but `wire.POLICY` (`Unsupported`).
        historical = _historical(original.facts, original.arithmetic)
        differences = _compare(historical, original.observed.model_dump(exclude_defaults=True))
        if differences:
            return Report(
                "changed", differences, source_profile=original.arithmetic, branch=original.branch
            )
        status = "same" if original.branch == "policy" else "no_policy"
        if not candidate:
            return Report(status, source_profile=original.arithmetic, branch=original.branch)
        installed = _candidate(original.facts, original.arithmetic)
        altered = _compare(installed, historical)
        runtime = _candidate(original.facts, math64.NATIVE)
        drift = _compare(runtime, installed)
        if original.facts.evaluation is not None:
            drift += _runtime(original.facts.evaluation)
        return Report(
            status,
            candidate="changed" if altered or drift else status,
            candidate_differences=altered,
            runtime_differences=drift,
            source_profile=original.arithmetic,
            target_profile=math64.native_profile(),
            branch=original.branch,
        )
    except wire.Unavailable:
        return Report("unavailable")
    except wire.Unsupported:
        return Report("unsupported")
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        return Report("invalid")


def document(data: bytes, *, candidate: bool = False) -> Report:
    """A detached stored record or member. A missing projection is never imputed."""
    from mendari.core.nesting import text_too_deep

    if len(data) > wire.MAX_RECORD or text_too_deep(data, 65):
        return Report("invalid")
    try:
        return recorded(data, candidate=candidate)
    except wire.Outside:
        return Report("invalid")


def recorded(data: bytes, *, candidate: bool) -> Report:
    """A record whose bytes its reader has authenticated, at most `wire.MAX_RECORD` of them:
    as `document`, but `wire.Outside` is raised for one only past another limit of the whole."""
    import json

    try:
        text = data.decode()
        if wire.bounds(text, member=False):
            return verify(data, candidate=candidate)
        record = json.loads(text)
        if not isinstance(record, dict) or canonical(record) != text:
            return Report("invalid")
        if "record_format" not in record:
            if (
                "policy_replay" in record
                or not {"id", "agent", "answers", "outcome", "reasons"} <= record.keys()
            ):
                return Report("invalid")
            return Report("legacy")
        if not isinstance(record["record_format"], str):
            return Report("invalid")
        if record["record_format"] != wire.RECORD:
            return Report("unsupported")
        stored = wire.Stored.model_validate(record)
        for optional in ("shadow", "written", "promotion", "workflow_run"):
            if optional in record and record[optional] is None:
                return Report("invalid")
        return _verified(canonical(stored.policy_replay).encode(), stored, candidate)
    except wire.Outside:
        raise
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        return Report("invalid")
