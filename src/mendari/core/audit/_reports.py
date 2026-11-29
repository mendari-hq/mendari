# SPDX-License-Identifier: Apache-2.0
"""Evaluation reports kept for an organization, each chained by its ids and hashes."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from mendari.core import tenancy
from mendari.core.audit._base import _canonical, _scope
from mendari.core.audit._chain import _Chain
from mendari.core.audit._usage import _add_usage
from mendari.core.db import Session as _Session

if TYPE_CHECKING:
    from mendari.providers.base import Metered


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
        with self._db.session(exclusive=True) as db:
            self._insert_report(db, report, run, recorded, org, ledger, usage)

    def _insert_report(
        self,
        db: _Session,
        report: Mapping[str, Any],
        run: Mapping[str, Any],
        recorded: Mapping[str, Any],
        org: str,
        ledger: bytes | None,
        usage: Mapping[str, Metered] | None,
    ) -> None:
        """`save_report`'s writes, in the caller's transaction (an agent store's job writes its
        report with its own state, LP-20g)."""
        db.all(
            "INSERT INTO eval_reports (id, created_at, agent_id, dataset, report, org, ledger) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                run["id"],
                run["created_at"],
                report["agent"]["id"],
                report["dataset"]["name"],
                _canonical(report),
                org,
                None if ledger is None else ledger.decode("ascii"),
            ),
        )
        self._append(db, f"eval:{run['id']}", "eval.recorded", recorded)
        _add_usage(db, org, "evaluation", usage or {})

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
