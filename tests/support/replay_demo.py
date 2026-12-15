# SPDX-License-Identifier: Apache-2.0
"""Detached facts for the synthetic demo only. No production replay writer."""

from __future__ import annotations

import sys
from typing import Any

from mendari import Agent, __version__
from mendari.core import actions
from mendari.core import replay_arithmetic as math64
from mendari.core import replay_wire as wire
from mendari.core.canonical import canonical
from mendari.core.decision import DecisionResult
from mendari.core.policy import action_stops
from mendari.core.policy_view import PolicyView
from mendari.core.spec import Outcome


def number(value: float | None) -> str | None:
    return None if value is None else math64.bits(float(value))


def projection(agent: Agent, result: DecisionResult, arithmetic: str | None = None) -> bytes:
    """Construct a vector from the exact operands and independently observed judgment.

    `arithmetic` names another profile than the interpreter's only where no saved mass sums
    more than one term: then both reducers give the live bits, and only the label differs."""
    live = math64.LEFT if sys.version_info[:2] == (3, 11) else math64.COMPENSATED
    m = agent.manifest
    p = m.policy
    inputs = result.policy_inputs
    assert inputs and not result.errors and not p.automation_requires and inputs.governance is None
    assert not any(
        [
            inputs.not_offered,
            inputs.site_code,
            inputs.canned,
            inputs.blocks_to_person,
            inputs.caps,
            inputs.workflow_run,
        ]
    )
    shadow = result.held_from is not None
    assert bool(inputs.hold) == shadow
    questions = list(m.questions)
    labels = {q: m.questions[q].labels for q in questions}
    primary = labels[p.primary]
    action_names = list(m.actions)
    trace = PolicyView(p, m.risk)
    checked = [
        actions.Checked(
            actions.Proposed(act.name, act.arguments, slot=act.slot),
            m.actions[act.name],
            act.reason if act.reason in actions.REFUSALS else None,
        )
        for act in result.actions or ()
    ]
    assert action_stops(checked, trace=trace) == tuple(inputs.actions)
    native = inputs.apply(trace)
    assert native.outcome == result.outcome and native.reasons == result.reasons
    references = {
        "label": primary,
        "auto": questions,
        "review": questions,
        "below_review": questions,
        "absent": questions,
    }
    reasons = []
    for index, (code, ref) in enumerate(trace.passes[0]):
        if isinstance(ref, str):
            ref = references[code].index(ref)
        step: dict[str, Any] = {"code": code, "at": ref}
        if trace.changed_at[0] == index:
            step["changed"] = True
        if code == "hold":
            assert shadow
            step["causes"] = ["shadow"]
        reasons.append(step)
    selected = next((step["at"] for step in reasons if step["code"] == "rule"), None)
    assert (selected is not None) == (result.rule is not None)
    linked = []
    for question in sorted({p.primary, *result.answers, *result.errors}):
        names: set[str] = set()
        if question in result.answers:
            displayed = result.answers[question]
            names = {displayed.label, *displayed.probabilities}
        if question == p.primary and result.recommendation is not None:
            names.add(result.recommendation)
        linked.append(
            {
                "question": questions.index(question),
                "labels": [labels[question].index(k) for k in sorted(names)],
            }
        )
    rules = []
    for rule in p.rules:
        cond = rule.when
        answer = inputs.answers.get(cond.question)
        order = list(frozenset(cond.labels)) if cond.min_probability is not None and answer else []
        mass = None
        if order and answer:
            mass = sum(answer.probabilities.get(name, 0.0) for name in order)
            assert arithmetic in (None, live) or len(order) == 1
        rules.append(
            {
                "question": questions.index(cond.question),
                "labels": [labels[cond.question].index(n) for n in cond.labels],
                "min_confidence": number(cond.min_confidence),
                "min_probability": number(cond.min_probability),
                "min_score": number(cond.min_score),
                "max_score": number(cond.max_score),
                "order": [labels[cond.question].index(n) for n in order],
                "mass": number(mass),
                "outcome": rule.outcome,
                "recommendation": primary.index(rule.recommendation)
                if rule.recommendation
                else None,
                "priority": rule.priority,
            }
        )
    answers = []
    for name, answer in inputs.answers.items():
        choices = labels[name]
        answers.append(
            {
                "question": questions.index(name),
                "label": choices.index(answer.label),
                "confidence": number(answer.confidence),
                "score": number(answer.value),
                "probabilities": [
                    {"label": choices.index(label), "p": number(v)}
                    for label, v in answer.probabilities.items()
                ],
            }
        )
    proposals = []
    observed = []
    for i, act in enumerate(result.actions or ()):
        spec = m.actions[act.name]
        assert act.declared and not act.problems
        proposals.append(
            {
                "action": action_names.index(act.name),
                "effect": spec.effect,
                "allow_auto": spec.allow_auto,
                "refusal": act.reason if act.reason in actions.REFUSALS else None,
                "disputed": False,
                "free_text": spec.free_text,
            }
        )
        observed.append(
            {
                "position": i,
                "disposition": act.disposition,
                "reason": act.reason,
                "check": act.to_dict()["check"],
            }
        )
    outputs = [list(m.outputs).index(name) for name in result.outputs]
    review = result.outcome in (Outcome.ABSTAIN, Outcome.HUMAN_REVIEW)
    doc: dict[str, Any] = {
        "format": wire.FORMAT,
        "policy": wire.POLICY,
        "engine": __version__,
        "arithmetic": live if arithmetic is None else arithmetic,
        "spec": m.spec_version,
        "agent_digest": agent.digest,
        "branch": "policy",
        "bindings": {
            "questions": linked,
            "outputs": [list(m.outputs).index(name) for name in sorted(result.outputs)],
        },
        "facts": {
            "shadow": shadow,
            "priority": p.default_priority,
            "fallback": p.fallback is not None,
            "rejections": 0,
            "unreadable": 0,
            "limits": [],
            "upstream": [],
            "after": [],
            "declares_actions": bool(m.actions),
            "outputs": outputs,
            "evaluation": {
                "primary": questions.index(p.primary),
                "risk": int(m.risk.level),
                "questions": [len(labels[q]) for q in questions],
                "labels": [
                    {
                        "label": primary.index(k),
                        "allow_auto": lp.allow_auto,
                        "threshold": number(lp.auto_threshold),
                    }
                    for k, lp in p.labels.items()
                ],
                "review": number(p.thresholds.review),
                "auto": number(p.thresholds.auto),
                "rules": rules,
                "answers": answers,
                "failures": [],
                "variants": [],
                "governance": None,
                "holds": [],
                "origin": [],
                "quota": False,
                "translated": [],
                "canned": False,
                "caps": [],
                "proposals": proposals,
            },
        },
        "observed": {
            "outcome": result.outcome,
            "priority": result.priority,
            "recommendation": None
            if result.recommendation is None
            else primary.index(result.recommendation),
            "rule": selected,
            "fallback": result.fallback is not None,
            "held_from": result.held_from,
            "review": "pending" if review else "not_required",
            "reasons": reasons,
            "outputs": [
                {"output": n, "state": "held" if review else "not_released"} for n in outputs
            ],
            "actions": observed if result.actions is not None else None,
        },
    }
    return canonical(doc).encode()
