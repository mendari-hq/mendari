# SPDX-License-Identifier: Apache-2.0
"""The scheduled jobs' routes, under `/api/internal`: the daily checkpoint, the purge of kept
inputs and notes, a backup's report and the monitor.

Each answers only `Authorization: Bearer $CRON_SECRET` (`require_cron`), before any database
work: without `CRON_SECRET` it is not found. None is in the API reference. Each run is recorded
for the System checks (`server/system_routes.py` `scheduled_run`). `chain_broken_for` makes
what a chain that does not verify sets off, for the checkpoint here and for an operator's own
verification there.
"""

from __future__ import annotations

import hmac
import logging
import math
import time
from collections.abc import Callable
from typing import Any, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException, Request

from mendari.alerts import AlertSettings, check_webhook, deliver, retry_due
from mendari.core import clock, tenancy
from mendari.core.agent import Agent
from mendari.core.audit import AuditStore
from mendari.errors import MendariError
from mendari.evals.monitoring import monitor, post_alerts
from mendari.evals.monitoring import organizations as monitored_organizations
from mendari.server import security_log
from mendari.server.system_routes import scheduled_run

# The scheduled monitor's time (the function's `maxDuration` is 300 s, vercel.json). It sends
# pending alerts again for at most MONITOR_RETRY_SECONDS, then starts no organization after
# MONITOR_SECONDS: the last one started keeps time for its monitoring, its alert (three tries
# of 10 s, 10 s of waits between them) and the alert naming those left, which an alert says
# were not reached. Each day starts at another organization, so none is left every day.
MONITOR_RETRY_SECONDS = 60.0
MONITOR_SECONDS = 180.0
MONITOR_NAMED = 20  # organizations the alert of those not reached names (ids), at most

monitor_logger = logging.getLogger("mendari.monitor")


def chain_broken_for(
    alerts: AlertSettings | None, store: AuditStore
) -> Callable[[bool, str], None]:
    """`chain_broken`: the security log's line and the alert for an audit chain that does not
    verify. `alerts` is the alert webhook's settings (None: no webhook); the alert is recorded
    in `store`."""

    def chain_broken(held: bool, reason: str) -> None:
        """The audit chain does not verify (`held` False), or it holds and the day's stored
        checkpoint statement is not one this deployment's key signed (`held` True): the
        security log's line (`audit.chain.broken`, with the fixed `reason`) and one alert to
        MENDARI_ALERT_WEBHOOK (`audit.broken`, recorded), the operator's, with no position or
        count. From the scheduled checkpoint, and from an operator's own verification
        (`POST /api/system/audit/verify`)."""
        security_log.event("audit.chain.broken", outcome="error", reason=reason)
        webhook = alerts
        if webhook is not None:
            try:
                check_webhook(webhook.webhook)
            except MendariError:
                monitor_logger.warning("the alert webhook is not usable: no alert is posted")
                webhook = None
        if webhook is None:
            return
        message = (
            "the day's stored checkpoint statement is not one this deployment's key signed for "
            "today: someone with the database changed it; follow the incident runbook"
            if held
            else "the audit chain does not verify from its last checkpoint: run "
            "`mendari audit verify` and follow the incident runbook"
        )
        deliver(
            webhook,
            event="audit.broken",
            org=None,
            alerts=[{"severity": "critical", "kind": "audit_broken", "message": message}],
            lines=[f"[critical] audit_broken: {message}"],
            attempts=3,
            timeout=10,
            store=store,
        )

    return chain_broken


def add_scheduled_routes(
    app: FastAPI,
    store: AuditStore,
    *,
    cron_secret: str,
    retention_days: int,
    status_org: str | None,
    checkpoint_signer: Ed25519PrivateKey | None,
    published: dict[str, Any],
    chain_broken: Callable[[bool, str], None],
    alerts: AlertSettings | None,
    agents: dict[str, Agent],
    health_providers: dict[str, dict[str, str]],
    running_models: dict[str, dict[str, str | None]],
) -> None:
    """Mount the scheduled jobs' routes. `cron_secret` is their credential (empty: they are
    not found). The checkpoint signs with `checkpoint_signer`, clears `published` (the newest
    signed statement this instance read, `server/audit_routes.py`) and calls `chain_broken`
    when the chain does not hold; the purge deletes what is older than `retention_days`; the
    monitor reports on each served agent (`agents`, with the variant and the model each slot
    runs here) for every organization but `status_org`, and alerts through `alerts`."""

    def require_cron(request: Request, job: str) -> None:
        """A scheduled job's route answers only `Authorization: Bearer $CRON_SECRET`, before any
        database work: without CRON_SECRET set it is not found; a wrong secret (a session or a
        key included) is `401`, logged as `<job>.refused`."""
        if not cron_secret:
            raise HTTPException(404, "Not Found")
        given = request.headers.get("authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {cron_secret}".encode()):
            security_log.event(f"{job}.refused", outcome="refused", reason="secret")
            raise HTTPException(401, "this route is for a scheduled job")

    @app.get("/api/internal/checkpoint", include_in_schema=False)
    def scheduled_checkpoint(request: Request) -> dict[str, Any]:
        """The scheduled checkpoint (LP-21j, LP-21k): verifies the chain from its last
        checkpoint and, when it holds, records the head as the next one and, with
        MENDARI_CHECKPOINT_KEY, signs the day's statement (published at
        `/api/audit/checkpoint`). A chain that does not verify records and signs nothing: it is
        logged (`audit.chain.broken`) and alerted to MENDARI_ALERT_WEBHOOK (`audit.broken`,
        recorded), the operator's, with no position or count. So is a day's stored statement
        that is not this key's for today (someone with the database put it there), which is
        never published as signed. The answer says only whether it held and what was recorded
        and signed. `Authorization: Bearer $CRON_SECRET` only, as the purge."""
        require_cron(request, "checkpoint")
        status = store.record_checkpoint(signer=checkpoint_signer)
        refused = status.get("statement_refused")
        if status["ok"]:
            published["at"] = -math.inf  # read anew on this instance
        if status["ok"] and refused is None:
            security_log.event("audit.checkpoint", outcome="ok")
            scheduled_run(store, "checkpoint", ok=True, detail="since_checkpoint")
        else:
            reason = "statement" if status["ok"] else str(status.get("reason", "chain"))
            chain_broken(bool(status["ok"]), reason)
            scheduled_run(store, "checkpoint", ok=False, detail=reason)
        return {
            "ok": status["ok"] and refused is None,
            "recorded": status["recorded"] is not None,
            "signed": status.get("signed") is not None,
        }

    @app.get("/api/internal/retention", include_in_schema=False)
    def scheduled_retention(request: Request) -> dict[str, Any]:
        """The scheduled purge (Vercel Cron, `vercel.json`): deletes kept inputs and erases
        notes older than MENDARI_RETENTION_DAYS in batches, as `mendari phi purge` does, and
        chains a summary (`retention.purged`). Only with `Authorization: Bearer $CRON_SECRET`;
        without CRON_SECRET set it is not found."""
        require_cron(request, "retention")
        try:
            summary = store.purge(retention_days, source="schedule")
        except Exception:
            scheduled_run(store, "retention", ok=False, detail="error")
            raise
        security_log.event("retention.purged", count=summary["inputs"] + summary["notes"])
        scheduled_run(store, "retention", ok=True)
        return summary

    @app.post("/api/internal/backup", include_in_schema=False)
    def backup_reported(request: Request, outcome: Literal["ok", "failed"]) -> dict[str, Any]:
        """A backup of the database, reported by the schedule that made it (the one-install
        template's nightly dump, `deploy/site`): when it ran and whether the backup file could
        be read back, kept for the operator's checks (`system_runs`, outside the chain). The
        engine makes no backup itself and learns nothing else about one. `Authorization:
        Bearer $CRON_SECRET` only, as the purge; `outcome` is `ok` or `failed`."""
        require_cron(request, "backup")
        scheduled_run(store, "backup", ok=outcome == "ok")
        security_log.event("backup.reported", outcome="ok" if outcome == "ok" else "error")
        return {"recorded": True}

    @app.get("/api/internal/monitor", include_in_schema=False)
    def scheduled_monitor(request: Request) -> dict[str, Any]:
        """The scheduled monitor (LP-21f): first the alerts still pending sent again
        (`retry_due`, for MONITOR_RETRY_SECONDS at most), then each organization with a
        decision in the last 30 days, on its own, but the status organization
        (`MENDARI_STATUS_ORG`): every served agent's report (`evals/monitoring.py`), and one
        alert for the organization when any report alerts, recorded. The organizations are
        taken in order from a different one each day, and none is started once
        MONITOR_SECONDS have passed (the function's limit is 300 s): the ones left are counted,
        and an alert names them. The answer holds counts only. `Authorization: Bearer
        $CRON_SECRET` only, as the purge."""
        require_cron(request, "monitor")
        try:
            answered = monitor_each_organization()
        except Exception:
            scheduled_run(store, "monitor", ok=False, detail="error")
            raise
        scheduled_run(store, "monitor", ok=True)
        return answered

    def monitor_each_organization() -> dict[str, Any]:
        """What the scheduled monitor does (`scheduled_monitor`), and its answer."""
        started = time.monotonic()
        webhook = alerts
        if webhook is not None:
            try:
                check_webhook(webhook.webhook)
            except MendariError:
                monitor_logger.warning("the alert webhook is not usable: no alert is posted")
                webhook = None
        counts = {"organizations": 0, "alerting": 0, "delivered": 0, "not_delivered": 0}
        retried = (
            retry_due(store, webhook, deadline=started + MONITOR_RETRY_SECONDS)
            if webhook is not None
            else {"delivered": 0, "pending": 0, "failed": 0, "deferred": 0}
        )
        left: list[str] = []
        orgs = monitored_organizations(store, skip=status_org)
        if orgs:  # today's first: tomorrow's run starts at the next one
            first = clock.today().toordinal() % len(orgs)
            orgs = orgs[first:] + orgs[:first]
        for org in orgs:
            if time.monotonic() - started > MONITOR_SECONDS:
                left.append(org)
                continue
            counts["organizations"] += 1
            with tenancy.acting_for(org):
                reports = [
                    monitor(
                        store,
                        agent,
                        providers=health_providers.get(agent.id),
                        models=running_models.get(agent.id),
                    )
                    for agent in agents.values()
                ]
            if not any(report["alerts"] for report in reports):
                continue
            counts["alerting"] += 1
            if webhook is None:
                continue
            posted = post_alerts(webhook, org, reports, attempts=3, store=store)
            counts["delivered" if posted else "not_delivered"] += 1
        if left and webhook is not None:
            named = ", ".join(left[:MONITOR_NAMED])
            more = f" and {len(left) - MONITOR_NAMED} more" if len(left) > MONITOR_NAMED else ""
            message = (
                f"{len(left)} organization(s) not monitored: the schedule ran out of time "
                f"after {counts['organizations']} ({named}{more})"
            )
            incomplete = {"severity": "warning", "kind": "monitor_incomplete", "message": message}
            deliver(
                webhook,
                event="monitor.incomplete",
                org=None,
                alerts=[incomplete],
                lines=[f"[warning] monitor_incomplete: {message}"],
                attempts=1,
                timeout=10,
                store=store,
            )
        security_log.event("monitor.ran", count=counts["organizations"])
        return {**counts, "not_reached": len(left), "retried": retried}
