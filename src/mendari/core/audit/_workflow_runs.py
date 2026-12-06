# SPDX-License-Identifier: Apache-2.0
"""Workflow runs in the audit store: reading a run's columns for a decision that joins it
(`workflow_run_rows`), and reading a whole run in order (`workflow_run`, ADR-0030)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from mendari.core import tenancy
from mendari.core.audit._base import _record, _scope
from mendari.core.audit._decisions import _Decisions
from mendari.core.spec import Outcome
from mendari.core.workflow_runs import MAX_READ, MAX_RUN, RunRow, ordered
from mendari.errors import AgentNotFoundError, WorkflowRunConflict


class _WorkflowRuns(_Decisions):
    def workflow_run_rows(
        self, after: tuple[str, ...], *, agent_id: str
    ) -> tuple[str, list[RunRow]]:
        """Read the workflow run that `after` names, in one snapshot, from `decisions`'s columns
        only (a third statement reads `record` only for rows made before 0.3.0 whose
        `agent_digest` is NULL).

        Always scopes to the organization the new decision will be recorded for
        (`tenancy.current() or tenancy.DEFAULT_ORG`), even in open mode or MCP, so a decision in
        another organization is refused exactly as an unknown id or another agent's is."""
        if not after:
            raise ValueError("after must name at least one decision")
        org = tenancy.current() or tenancy.DEFAULT_ORG
        marks = ", ".join("?" for _ in after)
        with self._db.snapshot() as db:
            named_rows = db.all(
                f"SELECT id, workflow_run_id, agent_id, org FROM decisions "
                f"WHERE id IN ({marks}) AND org = ?",
                (*after, org),
            )
            by_id = {str(row["id"]): row for row in named_rows}
            run_ids: set[str] = set()
            for position, decision_id in enumerate(after):
                found = by_id.get(decision_id)
                if found is None or found["agent_id"] != agent_id:
                    # By its place, never the id sent (ADR-0031, section 3).
                    raise AgentNotFoundError(
                        f"after[{position}] names no decision this agent may follow"
                    )
                run_ids.add(str(found["workflow_run_id"] or found["id"]))
            if len(run_ids) > 1:
                raise WorkflowRunConflict(
                    "after names decisions of two workflow runs; a decision joins one"
                )
            (run_id,) = run_ids
            raw = db.all(
                "SELECT id, created_at, outcome, review_status, after_ids, agent_digest, "
                "held_from FROM decisions WHERE (id = ? OR workflow_run_id = ?) AND org = ? "
                "LIMIT ?",
                (run_id, run_id, org, MAX_RUN + 1),
            )
            missing = [str(row["id"]) for row in raw if row["agent_digest"] is None]
            digests: dict[str, str] = {}
            if missing:
                dmarks = ", ".join("?" for _ in missing)
                for rec in db.all(
                    f"SELECT id, record FROM decisions WHERE id IN ({dmarks}) AND org = ?",
                    (*missing, org),
                ):
                    parsed = _record(rec["record"])
                    agent = parsed.get("agent") if isinstance(parsed, Mapping) else None
                    digests[str(rec["id"])] = (
                        str(agent.get("digest", "")) if isinstance(agent, Mapping) else ""
                    )
        rows = [
            RunRow(
                id=str(row["id"]),
                created_at=str(row["created_at"]),
                outcome=Outcome(row["outcome"]),
                review_status=str(row["review_status"]),
                digest=(
                    str(row["agent_digest"])
                    if row["agent_digest"] is not None
                    else digests.get(str(row["id"]), "")
                ),
                after=tuple(json.loads(row["after_ids"])) if row["after_ids"] else (),
                held_from=None if row["held_from"] is None else Outcome(row["held_from"]),
            )
            for row in raw
        ]
        return run_id, rows

    def workflow_run(self, decision_id: str) -> dict[str, Any] | None:
        """The whole workflow run that `decision_id` belongs to, in `ordered` order, with ids
        and states only (never input or written text); None when `decision_id` is unknown or in
        another organization. On a store whose mark is below 3, returns a run of one."""
        scope, scoped = _scope()
        with self._db.snapshot() as db:
            found = db.one(
                f"SELECT * FROM decisions d WHERE d.id = ? AND {scope}",
                (decision_id, *scoped),
            )
            if found is None:
                return None
            if "workflow_run_id" not in found:
                return {
                    "id": str(found["id"]),
                    "agent_id": str(found["agent_id"]),
                    "shadow": False,
                    "truncated": False,
                    "decisions": [_run_decision(found)],
                }
            run_id = str(found["workflow_run_id"] or found["id"])
            org = str(found["org"])
            raw = db.all(
                "SELECT d.id, d.created_at, d.agent_version, d.outcome, d.recommendation, "
                "d.priority, d.review_status, d.final_label, d.human_override, d.reviewer, "
                "d.resolved_at, d.after_ids, d.held_from "
                "FROM decisions d WHERE (d.id = ? OR d.workflow_run_id = ?) AND d.org = ? "
                "ORDER BY d.created_at, d.id LIMIT ?",
                (run_id, run_id, org, MAX_READ + 1),
            )
        truncated = len(raw) > MAX_READ
        kept = raw[:MAX_READ]
        by_id = {str(row["id"]): row for row in kept}
        order = ordered(
            [
                RunRow(
                    id=str(row["id"]),
                    created_at=str(row["created_at"]),
                    outcome=Outcome(row["outcome"]),
                    review_status=str(row["review_status"]),
                    digest="",
                    after=tuple(json.loads(row["after_ids"])) if row["after_ids"] else (),
                    held_from=None if row["held_from"] is None else Outcome(row["held_from"]),
                )
                for row in kept
            ]
        )
        return {
            "id": run_id,
            "agent_id": str(found["agent_id"]),
            "shadow": any(row["held_from"] is not None for row in kept),
            "truncated": truncated,
            "decisions": [_run_decision(by_id[row.id]) for row in order],
        }


def _run_decision(row: Mapping[str, Any]) -> dict[str, Any]:
    """One decision as a workflow run view shows it: ids and states only."""
    raw_after = row.get("after_ids")
    after = list(json.loads(raw_after)) if raw_after else []
    override = row["human_override"]
    return {
        "id": str(row["id"]),
        "created_at": str(row["created_at"]),
        "agent_version": str(row["agent_version"]),
        "outcome": str(row["outcome"]),
        "recommendation": row["recommendation"],
        "priority": str(row["priority"]),
        "review_status": str(row["review_status"]),
        "final_label": row["final_label"],
        "human_override": None if override is None else bool(override),
        "reviewer": row["reviewer"],
        "resolved_at": row["resolved_at"],
        "after": after,
        "held_from": row.get("held_from"),
    }
