# SPDX-License-Identifier: Apache-2.0
"""Evaluation reports kept for an organization, each chained by its ids and hashes."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from mendari.core import tenancy
from mendari.core.audit._base import _canonical, _scope
from mendari.core.audit._chain import _Chain
from mendari.core.audit._usage import usage_insert
from mendari.core.db import Insert, Write
from mendari.core.db import Session as _Session

if TYPE_CHECKING:
    from mendari.providers.base import Metered


# An evaluation report's row (`eval_reports`), its columns in order.
REPORT_COLUMNS = ("id", "created_at", "agent_id", "dataset", "report", "org", "ledger")


def _report_row(
    report: Mapping[str, Any], run: Mapping[str, Any], org: str, ledger: bytes | None
) -> tuple[Any, ...]:
    """A report's row, in `REPORT_COLUMNS`' order."""
    return (
        run["id"],
        run["created_at"],
        report["agent"]["id"],
        report["dataset"]["name"],
        _canonical(report),
        org,
        None if ledger is None else ledger.decode("ascii"),
    )


class _Reports(_Chain):
    def save_report(
        self,
        report: Mapping[str, Any],
        *,
        ledger: bytes | None = None,
        usage: Mapping[str, Metered] | None = None,
    ) -> None:
        """Keep an evaluation report, and the ledger its result is computed from, for the
        organization; chained as `eval.recorded` with ids and hashes only (which report, result
        and ledger, of which agent digest and dataset). The run's remote calls (`usage`) go to
        the usage ledger in the same transaction, as the organization's evaluations."""
        run = report["run"]
        org = tenancy.current() or tenancy.DEFAULT_ORG
        recorded = {
            "report": run["id"],
            "result_sha256": report.get("result_sha256"),
            "ledger": (report.get("ledger") or {}).get("id"),
            "agent_id": report["agent"]["id"],
            "agent_digest": report["agent"].get("digest"),
            "dataset_sha256": report["dataset"].get("sha256"),
            "org": org,
        }
        # Nothing to read: the report, its event and its usage in one write sent with its
        # COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=[]) as db:
            self._append(db, f"eval:{run['id']}", "eval.recorded", recorded)
            used = usage_insert(org, "evaluation", usage or {})
            kept = Insert("eval_reports", REPORT_COLUMNS, (_report_row(report, run, org, ledger),))
            db.commit_with([kept] if used is None else [kept, used], "")

    def _insert_report(
        self,
        db: _Session,
        report: Mapping[str, Any],
        run: Mapping[str, Any],
        recorded: Mapping[str, Any],
        org: str,
        ledger: bytes | None,
        usage: Mapping[str, Metered] | None,
    ) -> list[Write]:
        """`save_report`'s writes, for the caller's converted session to send with its own
        (an agent store's job writes its report with its own state, LP-20g): its event staged,
        and the report's row and its usage returned."""
        self._append(db, f"eval:{run['id']}", "eval.recorded", recorded)
        used = usage_insert(org, "evaluation", usage or {})
        kept = Insert("eval_reports", REPORT_COLUMNS, (_report_row(report, run, org, ledger),))
        return [kept] if used is None else [kept, used]

    def report_record(self, report: Mapping[str, Any], org: str) -> dict[str, Any]:
        """What `eval.recorded` chains of a report, as `save_report` builds it."""
        run = report["run"]
        return {
            "report": run["id"],
            "result_sha256": report.get("result_sha256"),
            "ledger": (report.get("ledger") or {}).get("id"),
            "agent_id": report["agent"]["id"],
            "agent_digest": report["agent"].get("digest"),
            "dataset_sha256": report["dataset"].get("sha256"),
            "org": org,
        }

    def reports(self, agent_id: str | None = None) -> list[dict[str, Any]]:
        scope, scoped = _scope()
        agents = ("AND agent_id = ?", (agent_id,)) if agent_id else ("", ())
        with self._db.session(exclusive=False) as db:
            rows = db.all(
                f"SELECT report FROM eval_reports d WHERE {scope} {agents[0]} "
                "ORDER BY created_at DESC",
                (*scoped, *agents[1]),
            )
        return [json.loads(row["report"]) for row in rows]
