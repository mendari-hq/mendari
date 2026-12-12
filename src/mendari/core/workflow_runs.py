# SPDX-License-Identifier: Apache-2.0
"""A workflow run's rules: its ids, order, earlier states, linking and cap reasons (ADR-0030).

Pure functions, measured with `core/policy.py` and `core/spec.py` by branch coverage and
mutation testing. A decision with `after` joins the workflow run of the decisions it names; its
automation is capped whenever a decision it follows through `after` (the transitive closure: the
decisions it names, the ones they name, and so on) waits for a person, was blocked, or was made
by another version of the agent. A decision of the run it does not follow, however earlier,
caps nothing.
"""

from __future__ import annotations

import heapq
import re
from collections.abc import Sequence
from dataclasses import dataclass

from mendari.core.spec import Outcome
from mendari.errors import AgentNotFoundError, WorkflowRunConflict, WorkflowRunRefused

# Bounded limits: ids named on one call, decisions held in one workflow run, earlier decisions
# named of each kind before "and N more", and rows a read of a workflow run returns.
MAX_AFTER = 16
MAX_RUN = 200
MAX_SAID = 3
MAX_READ = 400
# What the workflow run cap reads of each earlier decision's state and version.
SETTLED = "settled"
WAITS = "waits"
BLOCKED = "blocked"
SAME = "same"
OTHER = "other"
# A decision id: a lowercase UUID 4 (no trailing newline).
DECISION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")


@dataclass(frozen=True)
class RunRow:
    """One decision of a workflow run, as the store reads it from `decisions`'s columns."""

    id: str
    created_at: str
    outcome: Outcome
    review_status: str
    digest: str
    after: tuple[str, ...]
    held_from: Outcome | None


@dataclass(frozen=True)
class Upstream:
    """One earlier decision in a workflow run, as the cap read it when a later step decided."""

    id: str
    state: str
    version: str

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "state": self.state, "version": self.version}


@dataclass(frozen=True)
class RunLink:
    """How a linked decision joined its workflow run, recorded in its decision record and answer."""

    id: str
    after: tuple[str, ...]
    upstream: tuple[Upstream, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "after": list(self.after),
            "upstream": [item.to_dict() for item in self.upstream],
        }


def named(after: Sequence[str]) -> tuple[str, ...]:
    """Strip, check and deduplicate the decision ids a decide call names in `after`."""
    if len(after) > MAX_AFTER:
        raise WorkflowRunRefused(f"after names {len(after)} decisions, more than {MAX_AFTER}")
    seen: list[str] = []
    for raw in after:
        decision_id = raw.strip()
        if not decision_id:
            raise WorkflowRunRefused("after names an empty decision id")
        if DECISION_ID.match(decision_id) is None:
            raise WorkflowRunRefused("after names something that is not a decision id")
        if decision_id not in seen:
            seen.append(decision_id)
    return tuple(seen)


def ordered(rows: Sequence[RunRow]) -> list[RunRow]:
    """Order a workflow run's rows: no decision before one it follows, then by `(created_at, id)`.

    Ids in `after` outside `rows` are ignored. Rows left when none is ready (a cycle, which only
    an altered store has) follow in `(created_at, id)` order.
    """
    by_id = {row.id: row for row in rows}
    pending: dict[str, int] = {}
    followers: dict[str, list[str]] = {row.id: [] for row in rows}
    for row in rows:
        parents = {parent for parent in row.after if parent in by_id}
        pending[row.id] = len(parents)
        for parent in parents:
            followers[parent].append(row.id)
    ready = [(row.created_at, row.id) for row in rows if not pending[row.id]]
    heapq.heapify(ready)
    out: list[RunRow] = []
    while ready:
        _, decision_id = heapq.heappop(ready)
        out.append(by_id[decision_id])
        for child in followers[decision_id]:
            pending[child] -= 1
            if not pending[child]:
                heapq.heappush(ready, (by_id[child].created_at, child))
    rest = [row for row in rows if pending[row.id]]
    out.extend(sorted(rest, key=lambda row: (row.created_at, row.id)))
    return out


def state_of(row: RunRow, *, shadow: bool) -> str:
    """What the workflow run cap reads from an earlier decision."""
    if row.outcome is Outcome.AUTO and row.review_status == "not_required":
        return SETTLED
    if row.outcome is Outcome.BLOCK:
        return BLOCKED
    if row.outcome in (Outcome.HUMAN_REVIEW, Outcome.ABSTAIN) and row.review_status == "resolved":
        return SETTLED
    if (
        shadow
        and row.outcome is Outcome.HUMAN_REVIEW
        and row.review_status == "pending"
        and row.held_from is Outcome.AUTO
    ):
        return SETTLED
    return WAITS


def link(
    after: tuple[str, ...],
    run: str,
    rows: Sequence[RunRow],
    *,
    digest: str,
    shadow: bool,
) -> RunLink:
    """Check `after` against a workflow run's rows and walk back to every upstream decision."""
    if len(rows) >= MAX_RUN:
        raise WorkflowRunRefused(
            f"workflow run {run[:8]} holds {MAX_RUN} decisions, the most one holds"
        )
    by_id = {row.id: row for row in rows}
    for position, decision_id in enumerate(after):
        if decision_id not in by_id:
            # By its place in `after`, never by the id the caller sent (ADR-0031, section 3).
            raise AgentNotFoundError(f"after[{position}] names no decision this agent may follow")
    for decision_id in after:
        if (by_id[decision_id].held_from is not None) != shadow:
            raise WorkflowRunConflict(
                "a live decision cannot follow a shadow decision, nor a shadow decision a live one"
            )
    seen: set[str] = set(after)
    stack: list[str] = list(seen)
    while stack:
        current = stack.pop()
        for parent in by_id[current].after:
            if parent not in by_id:
                continue
            if parent in seen:
                continue
            seen.add(parent)
            stack.append(parent)
    upstream = tuple(
        Upstream(
            id=row.id,
            state=state_of(row, shadow=shadow),
            version=SAME if row.digest == digest else OTHER,
        )
        for row in ordered([by_id[decision_id] for decision_id in seen])
    )
    return RunLink(id=run, after=after, upstream=upstream)


def _said(ids: Sequence[str], singular: str, plural: str) -> list[str]:
    """Up to `MAX_SAID` reasons naming earlier decisions, then how many more."""
    reasons = [
        f"an earlier decision in its workflow run ({decision_id[:8]}) {singular}"
        for decision_id in ids[:MAX_SAID]
    ]
    extra = len(ids) - MAX_SAID
    if extra > 0:
        if extra == 1:
            reasons.append(f"and 1 more earlier decision in its workflow run {singular}")
        else:
            reasons.append(f"and {extra} more earlier decisions in its workflow run {plural}")
    return reasons


def caps(found: RunLink, *, trace: dict[str, tuple[str, int]] | None = None) -> tuple[str, ...]:
    """The workflow run cap's reasons, by kind: waits, blocked, then another version."""
    waits = [item.id for item in found.upstream if item.state == WAITS]
    blocked = [item.id for item in found.upstream if item.state == BLOCKED]
    other = [item.id for item in found.upstream if item.version == OTHER]
    messages = (
        _said(waits, "waits for a person", "wait for a person"),
        _said(blocked, "was blocked", "were blocked"),
        _said(
            other,
            "was made by another version of the agent",
            "were made by another version of the agent",
        ),
    )
    if trace is not None:
        positions = {entry.id: i for i, entry in enumerate(found.upstream)}
        for group, ids, texts in zip(
            ("workflow_waits", "workflow_blocked", "workflow_other"),
            (waits, blocked, other),
            messages,
            strict=True,
        ):
            for i, text in enumerate(texts):
                if i == MAX_SAID:
                    trace[text] = (group + "_more", len(ids) - MAX_SAID)
                else:
                    trace.setdefault(text, (group, positions[ids[i]]))
    return tuple(message for texts in messages for message in texts)
