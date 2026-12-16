# SPDX-License-Identifier: Apache-2.0
"""Detached facts for the synthetic demo only. No production replay writer."""

from __future__ import annotations

import json

from mendari import Agent
from mendari.core import actions
from mendari.core import replay_wire as wire
from mendari.core.canonical import canonical
from mendari.core.decision import DecisionResult
from mendari.core.replay_capture import Basis, capture


def projection(agent: Agent, result: DecisionResult, arithmetic: str | None = None) -> bytes:
    """Construct a vector from the exact operands and independently observed judgment.

    `arithmetic` names another profile than the interpreter's only where no saved mass sums
    more than one term: then both reducers give the live bits, and only the label differs."""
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
    assert all(a.declared and not a.problems for a in result.actions or ())
    checked = [
        actions.Checked(
            actions.Proposed(act.name, act.arguments, slot=act.slot),
            m.actions[act.name],
            act.reason if act.reason in actions.REFUSALS else None,
        )
        for act in result.actions or ()
    ]
    data = capture(agent, result, basis=Basis(shadow), checked=checked)
    if arithmetic is None:
        return data
    doc = json.loads(data)
    if doc["arithmetic"] != arithmetic:
        assert all(len(rule["order"]) <= 1 for rule in doc["facts"]["evaluation"]["rules"])
        doc["arithmetic"] = arithmetic
        data = canonical(doc).encode()
        wire.read(data)
    return data
