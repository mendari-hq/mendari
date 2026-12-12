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
from mendari.core.policy_view import PolicyView
from mendari.core.spec import Outcome


def number(value: float | None) -> str | None:
    return None if value is None else math64.bits(float(value))


def projection(agent: Agent, result: DecisionResult) -> bytes:
    """Construct a vector from the exact operands and independently observed judgment."""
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
    rule_names = [r.name for r in p.rules]
    action_names = list(m.actions)
    trace = PolicyView(p, m.risk)
    native = inputs.apply(trace)
    assert native.outcome == result.outcome and native.reasons == result.reasons
    references = {
        "rule": rule_names,
        "label": primary,
        "auto": questions,
        "review": questions,
        "below_review": questions,
        "absent": questions,
    }
    reasons = []
    for code, ref in trace.passes[0]:
        if isinstance(ref, str):
            ref = references[code].index(ref)
        reasons.append({"code": code, "at": ref})
    rules = []
    for rule in p.rules:
        cond = rule.when
        answer = inputs.answers.get(cond.question)
        order = list(frozenset(cond.labels)) if cond.min_probability is not None and answer else []
        mass = None
        if order and answer:
            mass = sum(answer.probabilities.get(name, 0.0) for name in order)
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
        "arithmetic": math64.LEFT if sys.version_info[:2] == (3, 11) else math64.COMPENSATED,
        "spec": m.spec_version,
        "agent_digest": agent.digest,
        "branch": "policy",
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
            "rule": None if result.rule is None else rule_names.index(result.rule),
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
