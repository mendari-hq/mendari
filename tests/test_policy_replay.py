# SPDX-License-Identifier: Apache-2.0
"""Detached synthetic policy facts. No service, input, agent folder or secret is required."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from mendari.core import replay
from mendari.core.canonical import canonical
from mendari.core.replay_arithmetic import bits


def member() -> dict[str, Any]:
    """Every first ordinal is zero. The label cap must still apply."""
    return {
        "format": "mendari.policy-replay/1",
        "policy": "mendari.policy/1",
        "engine": "0.5.1",
        "arithmetic": "left64/1",
        "spec": "0.4",
        "agent_digest": "sha256:" + "4" * 64,
        "branch": "policy",
        "facts": {
            "shadow": False,
            "priority": "routine",
            "fallback": True,
            "rejections": 0,
            "unreadable": 0,
            "limits": [],
            "upstream": [],
            "after": [],
            "declares_actions": True,
            "outputs": [0],
            "evaluation": {
                "primary": 0,
                "risk": 0,
                "questions": [2],
                "labels": [{"label": 0, "allow_auto": False, "threshold": None}],
                "review": bits(0.5),
                "auto": bits(0.8),
                "rules": [
                    {
                        "question": 0,
                        "labels": [0, 0],
                        "min_confidence": bits(0.0),
                        "min_probability": bits(0.8),
                        "min_score": None,
                        "max_score": None,
                        "order": [0],
                        "mass": bits(0.9),
                        "outcome": "AUTO",
                        "recommendation": 0,
                        "priority": None,
                    }
                ],
                "answers": [
                    {
                        "question": 0,
                        "label": 0,
                        "confidence": bits(0.9),
                        "score": None,
                        "probabilities": [
                            {"label": 0, "p": bits(0.9)},
                            {"label": 1, "p": bits(0.1)},
                        ],
                    }
                ],
                "failures": [],
                "variants": [{"slot": 0, "allowed": [0], "running": 0}],
                "governance": None,
                "holds": [],
                "origin": [],
                "quota": False,
                "translated": [],
                "canned": False,
                "caps": [],
                "proposals": [
                    {
                        "action": 0,
                        "effect": "contact",
                        "allow_auto": True,
                        "refusal": None,
                        "disputed": False,
                        "free_text": False,
                    }
                ],
            },
        },
        "observed": {
            "outcome": "HUMAN_REVIEW",
            "recommendation": 0,
            "priority": "routine",
            "rule": 0,
            "fallback": False,
            "held_from": None,
            "review": "pending",
            "reasons": [{"code": "rule", "at": 0}, {"code": "label", "at": 0}],
            "outputs": [{"output": 0, "state": "held"}],
            "actions": [
                {
                    "position": 0,
                    "disposition": "held",
                    "reason": "awaiting_review",
                    "check": "online",
                }
            ],
        },
    }


def wire(value: Any) -> bytes:
    return canonical(value).encode()


def test_first_ordinals_are_real_references_not_an_absent_choice() -> None:
    report = replay.verify(wire(member()), candidate=True)
    assert report.status == "same" and not report.differences
    assert report.candidate == "same" and not report.authenticated


def test_observations_cannot_steer_an_evaluation() -> None:
    changed = member()
    changed["observed"]["outcome"] = "AUTO"
    answer = replay.verify(wire(changed))
    assert answer.status == "changed" and answer.differences == ("outcome",)
    changed = member()
    changed["facts"]["evaluation"]["labels"][0]["allow_auto"] = True
    report = replay.verify(wire(changed))
    assert report.status == "changed" and set(report.differences) == {
        "outcome",
        "review",
        "reasons",
        "actions",
        "outputs",
    }


@pytest.mark.parametrize(
    "fault",
    [
        "label",
        "variant",
        "boolean",
        "unknown",
        "cycle",
        "duplicate",
        "size",
        "deep",
        "canonical",
        "line",
        "utf8",
        "number",
        "numeric-alias",
        "lexeme",
        "traversal",
        "saved-mass",
        "future",
        "action",
        "output",
        "branch",
        "count",
        "bytes",
        "reference",
        "rule",
        "probabilities",
        "epoch",
    ],
)
def test_inconsistent_or_unbounded_facts_are_refused_without_echoing_them(fault: str) -> None:
    value = member()
    facts = value["facts"]
    policy = facts["evaluation"]
    if fault == "label":
        policy["answers"][0]["label"] = 2
    elif fault == "variant":
        policy["variants"] *= 2
    elif fault == "boolean":
        policy["primary"] = False
    elif fault == "unknown":
        policy["reason"] = "synthetic-private-marker"
    elif fault == "cycle":
        facts["upstream"] = [{"position": 0, "state": "waits", "version": "same"}] * 2
    elif fault == "traversal":
        policy["rules"][0]["order"] = [0, 0]
    elif fault == "saved-mass":
        policy["rules"][0]["mass"] = bits(0.7)
    elif fault == "action":
        policy["proposals"][0]["effect"] = None
    elif fault == "output":
        facts["outputs"] = [0, 0]
    elif fault == "branch":
        facts["unreadable"] = 1
    elif fault == "reference":
        facts["after"] = [1]
    elif fault == "rule":
        policy["rules"][0]["min_probability"] = bits(0.0)
    elif fault == "probabilities":
        policy["answers"][0]["probabilities"] *= 2
    elif fault == "numeric-alias":
        policy["review"] = "800000000000000A"
    elif fault == "future":
        value["format"] = "mendari.policy-replay/99"
    elif fault == "epoch":
        value["policy"] = "mendari.policy/2"
    raw = wire(value)
    invalid = {
        "duplicate": b'{"branch":"policy",' + raw[1:],
        "size": b" " * 1_048_577,
        "count": b"[" + b"0," * 100_000 + b"0]",
        "bytes": b'{"a":"' + b"x" * 257 + b'"}',
        "deep": b"[" * 17 + b"]" * 17,
        "canonical": json.dumps(value).encode(),
        "line": raw + b"\n",
        "utf8": raw + b"\xff",
        "number": raw.replace(b'"primary":0', b'"primary":NaN'),
        "lexeme": raw.replace(b'"primary":0', b'"primary":0.0'),
    }.get(fault, raw)
    report = replay.verify(invalid)
    assert report.status == ("unsupported" if fault in ("future", "epoch") else "invalid")
    assert "synthetic-private-marker" not in repr(report)


def test_adjacent_operands_need_independent_integrity_evidence() -> None:
    import math

    value = member()
    other = copy.deepcopy(value)
    other["facts"]["evaluation"]["answers"][0]["confidence"] = bits(math.nextafter(0.9, 1.0))
    assert wire(other) != wire(value)
    for item in (value, other):
        checked = replay.verify(wire(item))
        assert checked.status == "same" and not checked.authenticated
