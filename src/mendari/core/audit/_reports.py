# SPDX-License-Identifier: Apache-2.0
"""Evaluation reports kept for an organization, each chained by its ids and hashes."""

from __future__ import annotations

import hashlib
import json
from asyncio import CancelledError
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any, NamedTuple

from mendari.core import idempotency, tenancy
from mendari.core.audit._base import _canonical, _parsed, _scope
from mendari.core.audit._chain import _Chain
from mendari.core.audit._usage import usage_insert
from mendari.core.db import GUARD, Insert, Write
from mendari.core.db import Session as _Session
from mendari.core.idempotency import Claim, KeyRow
from mendari.errors import PartlyDone, StoreBusy, Unavailable
from mendari.log_format import event_hash

if TYPE_CHECKING:
    from mendari.providers.base import Metered


class _ReportRow(NamedTuple):
    id: str
    created_at: str
    agent_id: str
    dataset: str
    report: str
    org: str
    ledger: str | None


REPORT_COLUMNS = _ReportRow._fields


def _report_row(
    report: Mapping[str, Any], run: Mapping[str, Any], org: str, ledger: bytes | None
) -> _ReportRow:
    """A report's row, in `REPORT_COLUMNS`' order."""
    return _ReportRow(
        run["id"],
        run["created_at"],
        report["agent"]["id"],
        report["dataset"]["name"],
        _canonical(report),
        org,
        None if ledger is None else ledger.decode("ascii"),
    )


def _commitment(secret: bytes, key: Claim | KeyRow, report: str, ledger: str) -> str:
    """Bind the exact saved comparison and ledger too. Neither is a case input.

    The report's result hash alone covers neither the comparison nor the run.
    A different claimant can have the same run id and even an identical result.
    """
    scope = key.scope if isinstance(key, Claim) else key
    return idempotency._keyed(
        secret,
        "evaluation-report/1",
        scope.org,
        scope.principal,
        key.key_hash,
        key.route,
        key.fingerprint,
        key.ids[0],
        key.ids[1],
        str(key.generation),
        key.owner if isinstance(key, Claim) else key.claim,
        hashlib.sha256(report.encode()).digest(),
        hashlib.sha256(ledger.encode()).digest(),
    )


def _commit_evaluation(
    db: _Session, claim: Claim, before: str, proof: str, kept: Insert, used: Insert | None
) -> None:
    """Fence the report and staged event while charging either claimant's sends."""
    guard = claim.evaluation_guard(before, proof)
    writes: list[Write] = [guard, replace(kept, when=GUARD)]
    if used is not None:
        writes.append(used)
        claim.evaluation_paid = True
    claim.unconfirmed = True
    try:
        db.commit_with(writes, "")
    except CancelledError:
        claim.unconfirmed = db.commit_started
        raise
    except Exception as error:
        if not db.committed and (isinstance(error, StoreBusy) or db.failed_before_commit(error)):
            claim.unconfirmed = False
        if not db.committed or not isinstance(error, StoreBusy):
            raise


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
        recorded = self.report_record(report, org)
        claim = idempotency.claimed("evaluation")
        row = _report_row(report, run, org, ledger)
        if claim is not None:
            if (
                claim.scope.org != org
                or len(claim.ids) != 2
                or claim.ids[0] != row.id
                or row.ledger is None
            ):
                raise ValueError("this evaluation does not own the reserved report")
            # Hash the large values before taking the chain lock.
            secret = idempotency.derived_key(self.phi.hash_key)
            digest = _commitment(secret, claim, row.report, row.ledger)
        # Nothing to read: the report, its event and its usage in one write sent with its
        # COMMIT (ADR-0038).
        with self._db.session(exclusive=True, reads=[]) as db:
            used = usage_insert(org, "evaluation", usage or {})
            kept = Insert("eval_reports", REPORT_COLUMNS, (row,))
            if claim is None:
                self._append(db, f"eval:{run['id']}", "eval.recorded", recorded)
                db.commit_with([kept] if used is None else [kept, used], "")
                return
            [event] = self._append_many(db, "eval.recorded", [(f"eval:{run['id']}", recorded)])
            proof = idempotency._keyed(secret, "evaluation-event/1", digest, event["hash"])
            _commit_evaluation(db, claim, event["prev_hash"], proof, kept, used)
        # A connection cut can establish COMMIT without the guard's count. Settle
        # outside the writer, and never repeat the unconditional ledger addition.
        claim.finish_reserved(fenced=db.fenced, missing_counts=db.counts is None)
        if db.counts is None:
            try:
                found = self._saved_evaluation(org, run["id"], event["prev_hash"])
            except Unavailable:
                raise PartlyDone("connection") from None
            if (
                found is None
                or found["hash"] != event["hash"]
                or found["report"] != row.report
                or found["ledger"] != row.ledger
                or found["agent_id"] != row.agent_id
                or found["dataset"] != row.dataset
                or found["ran"] != row.created_at
            ):
                raise PartlyDone("connection")

    def _saved_evaluation(self, org: str, run_id: str, before: str) -> dict[str, Any] | None:
        """One indexed read of the organization's report and its exact chained event."""
        if (tenancy.current() or tenancy.DEFAULT_ORG) != org:
            return None
        subject = f"eval:{run_id}"
        with self._db.session(exclusive=False) as db:
            row = db.one(
                "SELECT r.report, r.ledger, r.agent_id, r.dataset, r.created_at AS ran, "
                "e.payload, e.created_at, e.hash FROM eval_reports r JOIN audit_events e "
                "ON e.decision_id = ? AND e.prev_hash = ? AND e.event = 'eval.recorded' "
                "WHERE r.org = ? AND r.id = ?",
                (subject, before, org, run_id),
            )
        if not row or not all(isinstance(value, str) for value in row.values()):
            return None
        if (
            event_hash(before, subject, "eval.recorded", row["payload"], row["created_at"])
            != row["hash"]
        ):
            return None
        return row

    def replay_evaluation(self, key: KeyRow) -> dict[str, Any] | None:
        """Only a verified report can answer. Never consult today's configuration."""
        if key.result_kind != idempotency.EVALUATION_BOUND or len(key.ids) != 4:
            return None
        run_id, _, before, proof = key.ids
        row = self._saved_evaluation(key.org, run_id, before)
        if row is None:
            return None
        secret = idempotency.derived_key(self.phi.hash_key)
        digest = _commitment(secret, key, row["report"], row["ledger"])
        if idempotency._keyed(secret, "evaluation-event/1", digest, row["hash"]) != proof:
            return None
        report = _parsed(row["report"])
        if (
            not isinstance(report, dict)
            or report["run"]["id"] != run_id
            or report["run"]["created_at"] != row["ran"]
            or report["agent"]["id"] != row["agent_id"]
            or report["dataset"]["name"] != row["dataset"]
            or self.report_record(report, key.org) != _parsed(row["payload"])
        ):
            return None
        return report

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
