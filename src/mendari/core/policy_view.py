# SPDX-License-Identifier: Apache-2.0
"""Inert policy and proposal inputs. No agent files, argument schemas, or services."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from mendari.core import actions, replay_arithmetic
from mendari.core.spec import AgentManifest, Condition, Effect, Policy, Risk
from mendari.providers.base import Answer


class OrderedCondition(Condition):
    """A replay uses a checked permutation of distinct labels, independent of the hash seed."""

    traversal: tuple[str, ...]
    arithmetic: str


def probability_mass(condition: Condition, answer: Answer) -> float:
    if isinstance(condition, OrderedCondition):
        return replay_arithmetic.total(
            [answer.probabilities.get(name, 0.0) for name in condition.traversal],
            condition.arithmetic,
        )
    return sum(answer.probabilities.get(label, 0.0) for label in frozenset(condition.labels))


@dataclass(frozen=True)
class PolicyView:
    """The rule inputs and an observer. The policy never consults observations."""

    policy: Policy
    risk: Risk
    passes: list[list[tuple[str, str | int | None]]] = field(
        default_factory=list, repr=False, compare=False
    )


@dataclass(frozen=True)
class Proposal:
    name: str
    disputed: bool


@dataclass(frozen=True)
class Declared:
    effect: Effect
    allow_auto: bool
    free_text: bool


@dataclass(frozen=True)
class CheckedView:
    """Result of the original proposal check, with no fabrications of arguments or evidence."""

    proposed: Proposal
    spec: Declared | None
    refusal: actions.Reason | None


def begin(manifest: AgentManifest | PolicyView) -> None:
    if isinstance(manifest, PolicyView):
        manifest.passes.append([])


def observed(manifest: AgentManifest | PolicyView, code: str, ref: str | int | None = None) -> None:
    if isinstance(manifest, PolicyView):
        manifest.passes[-1].append((code, ref))


def observed_caps(manifest: AgentManifest | PolicyView, code: str, entries: Sequence[str]) -> None:
    if isinstance(manifest, PolicyView):
        for i in range(len(dict.fromkeys(entries))):
            observed(manifest, code, i)
