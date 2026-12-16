# SPDX-License-Identifier: Apache-2.0
"""The facts an attempt would lose when the policy and action checks return.

Keep only positions, categories and flags. No arguments, proposal names, free-form
reasons, approval identifiers, provider text or references to mutable policy inputs.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from mendari.core.actions import REFUSALS, Checked, Reason
from mendari.core.policy_view import Declared
from mendari.core.spec import AgentManifest

Origin = Literal["unapproved", "unavailable", "withdrawn", "untrusted", "unknown"]
Hold = Literal["operator", "unavailable"]


@dataclass(frozen=True, slots=True)
class Basis:
    shadow: bool
    rejections: int = 0
    holds: tuple[Hold, ...] = ()
    origin: tuple[Origin, ...] = ()
    quota: bool = False
    governance: Literal["fixed", "external", "stored"] | None = None


@dataclass(frozen=True, slots=True)
class Check:
    position: int | None
    declared: Declared | None
    disputed: bool
    refusal: Reason | None


@dataclass(frozen=True, slots=True)
class Attempt:
    basis: Basis
    checks: tuple[Check, ...] | None


def checks(manifest: AgentManifest, checked: Sequence[Checked]) -> tuple[Check, ...] | None:
    """Snapshot the checks once. A rebuild changes the stops but keeps these proposals."""
    if not checked:
        return ()
    if len(checked) > 512:
        return None
    positions = {name: i for i, name in enumerate(manifest.actions)}
    captured = []
    for item in checked:
        if type(item.proposed.disputed) is not bool or (
            item.refusal is not None
            and (type(item.refusal) is not str or item.refusal not in REFUSALS)
        ):
            return None
        spec = item.spec
        declared = None
        position = None
        if spec is not None:
            position = positions.get(item.proposed.name)
            if position is None:
                return None
            declared = Declared(spec.effect, spec.allow_auto, spec.free_text)
        captured.append(Check(position, declared, item.proposed.disputed, item.refusal))
    return tuple(captured)
