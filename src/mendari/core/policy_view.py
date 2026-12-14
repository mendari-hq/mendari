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
    # At most one lowering per pass. All later restrictions are informational.
    changed_at: list[int | None] = field(default_factory=list, repr=False, compare=False)
    causes: dict[tuple[str, str], tuple[str, int]] = field(
        default_factory=dict, repr=False, compare=False
    )

    def bind(self, category: str, message: str, kind: str, ref: int) -> None:
        """Use the first cause when the policy renders identical reasons only once."""
        self.causes.setdefault((category, message), (kind, ref))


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
        manifest.changed_at.append(None)


def observed(
    manifest: AgentManifest | PolicyView,
    code: str,
    ref: str | int | None = None,
    *,
    lowers: bool = False,
) -> None:
    if isinstance(manifest, PolicyView):
        if lowers and manifest.changed_at[-1] is None:
            manifest.changed_at[-1] = len(manifest.passes[-1])
        manifest.passes[-1].append((code, ref))


def observed_caps(
    manifest: AgentManifest | PolicyView, code: str, entries: Sequence[str], *, lowers: bool = False
) -> None:
    if isinstance(manifest, PolicyView):
        for entry in dict.fromkeys(entries):
            # A display position cannot identify the underlying proposal,
            # predecessor or signal. Reject an incomplete projection.
            try:
                kind, ref = manifest.causes[code, entry]
            except KeyError:
                raise ValueError("unbound restriction") from None
            observed(manifest, kind, ref, lowers=lowers)


def observed_inputs(
    manifest: AgentManifest | PolicyView,
    translated: Sequence[str],
    limits: Sequence[str],
    canned: str | None,
    *,
    lowers: bool = False,
) -> None:
    observed_caps(manifest, "translated", translated, lowers=lowers)
    observed_caps(manifest, "limit", limits, lowers=lowers)
    if canned is not None:
        observed(manifest, "canned", lowers=lowers)
