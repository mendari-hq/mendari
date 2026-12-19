# SPDX-License-Identifier: Apache-2.0
"""The scheduled jobs' routes, under `/api/internal`: the daily checkpoint, the purge of kept
inputs and notes, a backup's report, the monitor, the log's integration where no thread runs,
and the log's export the one-machine install's jobs write (`jobs.sh log`).

Each answers only `Authorization: Bearer $CRON_SECRET` (`require_cron`), before any database
work: without `CRON_SECRET` it is not found. Its first read is then the store's mark: an
instance that may not write to its store (ADR-0028: fenced by a newer release, or on an older
schema) answers `503` before anything is posted or recorded. None is in the API reference. Each
run is recorded for the System checks (`server/system_routes.py` `scheduled_run`).
`chain_broken_for` makes what a chain that does not verify sets off, for the checkpoint here and
for an operator's own verification there.
"""

from __future__ import annotations

import hmac
import logging
import math
import secrets
import threading
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import Any, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from mendari.alerts import AlertSettings, check_webhook, deliver, retry_due
from mendari.core import clock, tenancy
from mendari.core.agent import Agent
from mendari.core.agent_store import AgentStore
from mendari.core.audit import AuditStore
from mendari.core.db import repeatable, within
from mendari.core.log import export as log_export
from mendari.core.log import runner as log_runner
from mendari.errors import MendariError, StoreBusy, Unavailable
from mendari.evals.monitoring import monitor, post_alerts
from mendari.evals.monitoring import organizations as monitored_organizations
from mendari.server import security_log
from mendari.server.system_routes import scheduled_run
from mendari.settings import LogSettings

# The scheduled monitor's time (the function's `maxDuration` is 300 s, vercel.json). It sends
# pending alerts again for at most MONITOR_RETRY_SECONDS, then starts no organization after
# MONITOR_SECONDS: the last one started keeps time for its monitoring and its alert (three
# tries of 10 s, 10 s of waits between them). Each day starts at another organization, and a
# run leaves what it did not reach to the next (ADR-0028: `monitor_days`), so a day the runs
# finish monitors every organization once.
MONITOR_RETRY_SECONDS = 60.0
MONITOR_SECONDS = 180.0
# A run's time, at most (the function's `maxDuration`): a claim older than this was left by a
# run that is over (it crashed, or was stopped mid-organization), and is taken again.
MONITOR_CLAIM_SECONDS = 300.0
MONITOR_NAMED = 20  # organizations the alert of those a day left names (ids), at most
# How long a scheduled run's first read, the store's mark (`require_cron`), may take: a run
# whose database does not answer in this time fails before it starts.
MARK_READ_S = 10.0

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
        message = (
            "the day's stored checkpoint statement is not one this deployment's key signed for "
            "today: someone with the database changed it; follow the incident runbook"
            if held
            else "the audit chain does not verify from its last checkpoint: run "
            "`mendari audit verify` and follow the incident runbook"
        )
        _alert(alerts, store, "audit.broken", "audit_broken", message)

    return chain_broken


def stops_passed(alerts: AlertSettings | None, store: AuditStore, order: list[Any]) -> None:
    """What the checkpoint's verification found past a stop (`order`, ADR-0037: an automated
    decision or release past a hold, a registry approval's revocation or a risk approval no
    longer in force): the security log's line (`audit.order`, the decisions' ids and a count),
    and, for any finding not `legacy` (written since `mendari-engine/4`, which holds every
    write to its stops under the lock), one alert to MENDARI_ALERT_WEBHOOK (`audit.order`,
    recorded). A legacy finding is a race a chain written before can hold: logged, no alert."""
    current = [finding for finding in order if not finding.get("legacy")]
    named = list(dict.fromkeys(str(finding.get("decision_id")) for finding in order))
    security_log.event(
        "audit.order",
        outcome="error" if current else "ok",
        reason="past_stop" if current else "legacy",
        ids=named,
        count=len(order),
    )
    if current:
        message = (
            "the audit chain holds a decision or an action automated past a stop since "
            "mendari-engine/4: run `mendari audit verify` and follow the incident runbook"
        )
        _alert(alerts, store, "audit.order", "audit_order", message)


def log_alert_for(
    alerts: AlertSettings | None, store: AuditStore, *, apart: bool = True
) -> Callable[[str, str], None]:
    """`alert(kind, why)`: what the log says is wrong (ADR-0039, point 4: `log.order`,
    `log.untrusted`, `log.clock`, `log.lagging`, and `log.failed`, a scheduled integration that
    raised), as the security log's line (the kind, with its
    reason) and one critical alert to MENDARI_ALERT_WEBHOOK (`log_order`, ...), recorded and sent
    again as every alert is. `why` is the integrator's, in the specification's codes, counts and
    seconds: never an event's content. `apart`: posted on a thread of its own, so that the
    integrator's thread never waits on a webhook."""

    def alert(kind: str, why: str) -> None:
        security_log.event(kind, outcome="error", reason=kind.removeprefix("log."))
        message = f"the engine's log: {why}; follow the incident runbook (the log)"
        post = (alerts, store, kind, kind.replace(".", "_"), message)
        if apart:
            threading.Thread(
                target=_posted, args=post, name="mendari-log-alert", daemon=True
            ).start()
        else:
            _alert(*post)

    return alert


def _posted(
    alerts: AlertSettings | None, store: AuditStore, event: str, kind: str, message: str
) -> None:
    """`_alert` on a thread of its own: what it raises is logged by its type, never left to the
    thread's end."""
    try:
        _alert(alerts, store, event, kind, message)
    except Exception as error:
        security_log.event("alert.unsent", outcome="error", reason=type(error).__name__)


def _alert(
    alerts: AlertSettings | None, store: AuditStore, event: str, kind: str, message: str
) -> None:
    """One critical alert to MENDARI_ALERT_WEBHOOK (`alerts`; None: none), recorded in `store`;
    a webhook that is not usable is said in the log, and nothing is posted."""
    webhook = alerts
    if webhook is not None:
        try:
            check_webhook(webhook.webhook)
        except Unavailable:
            raise
        except MendariError:
            monitor_logger.warning("the alert webhook is not usable: no alert is posted")
            webhook = None
    if webhook is None:
        return
    deliver(
        webhook,
        event=event,
        org=None,
        alerts=[{"severity": "critical", "kind": kind, "message": message}],
        lines=[f"[critical] {kind}: {message}"],
        attempts=3,
        timeout=10,
        store=store,
    )


def _named(failed: list[str]) -> str:
    """The failed parts as a run's detail, a code of 64 characters at most (`record_run`): whole
    names, then `more` where they do not all fit. The answer and the log name every one."""
    said = ":".join(failed)
    while len(said) > 64:
        failed = failed[:-1]
        said = ":".join([*failed, "more"])
    return said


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
    log_settings: LogSettings,
    last_exported: log_export.LastExported | None = None,
) -> None:
    """Mount the scheduled jobs' routes. `cron_secret` is their credential (empty: they are
    not found). The checkpoint signs with `checkpoint_signer`, clears `published` (the newest
    signed statement this instance read, `server/audit_routes.py`) and calls `chain_broken`
    when the chain does not hold; the purge deletes what is older than `retention_days`; the
    monitor reports on each served agent (`agents`, with the variant and the model each slot
    runs here) for every organization but `status_org`, and alerts through `alerts`. The log's
    export tells `last_exported` the last head the jobs exported, once it verifies: the server's
    integrator holds the log to it."""

    def require_cron(request: Request, job: str) -> None:
        """A scheduled job's route answers only `Authorization: Bearer $CRON_SECRET`, before any
        database work: without CRON_SECRET set it is not found; a wrong secret (a session or a
        key included) is `401`, logged as `<job>.refused`. Then, before any work, whether this
        instance may write to its store (ADR-0028): a store under a refusal is answered `503`
        with it (`WritesRefused`), and otherwise the run's first read is the store's mark
        (`check_mark`), so a newer release's migration (fenced) or an older store put back
        under it (not migrated) is found before anything is posted or recorded: a job writes
        what the chain's fence does not stop (an alert's delivery, a run, a checkpoint)."""
        if not cron_secret:
            raise HTTPException(404, "Not Found")
        given = request.headers.get("authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {cron_secret}".encode()):
            security_log.event(f"{job}.refused", outcome="refused", reason="secret")
            raise HTTPException(401, "this route is for a scheduled job")
        registry = getattr(app.state, "registry_store", None)
        refused = store.writes_refused or (
            registry.writes_refused if registry is not None else None
        )
        if refused is not None:
            raise refused
        end = clock.monotonic() + MARK_READ_S
        store.ping(MARK_READ_S)  # raises the refusal it finds: answered 503 (server/errors.py)
        if registry is not None:
            left = end - clock.monotonic()
            if left <= 0:
                raise StoreBusy("statement")
            registry.ping(left)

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
        # A scheduled job sent again takes up where it stopped (the day's checkpoint, the purge
        # in batches, the monitor by claimed organizations): what it writes is no part of what a
        # busy store's answer says was kept (ADR-0029), and its `503` is sent again (`jobs.sh`).
        with repeatable():
            status = store.record_checkpoint(signer=checkpoint_signer)
        refused = status.get("statement_refused")
        if status["ok"]:
            published["at"] = -math.inf  # read anew on this instance
        if status.get("order"):
            stops_passed(alerts, store, status["order"])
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
        chains a summary (`retention.purged`); then removes the agent stores' files no version
        names at all (`store_files`: what a request refused under the chain's lock, or a
        process that died, left after its files were kept before it, ADR-0038 point 6), never a
        withdrawn version's. What a source took with it follows: the notes still kept about a
        decision whose input was erased or purged (`later_notes`) and the improvement datasets
        holding such an input (`erased_datasets`). The address of an invitation that ended more
        than 30 days ago is emptied (`invitation_addresses`).
        The separate upload sweep uses its own 24-hour lifetime, the idle job
        sweep fails an evaluation job still running 30 days after it was made (`idle_jobs`), and
        the sweep of sign-in rows and machine tokens uses each row's own expiry
        (`expired_access`). On SQLite it then truncates the store's write-ahead log, waiting for
        its readers (`wal`: `truncated`, or `incomplete`, which makes the run partial); on
        Postgres the log is the installation's, and `wal` is absent.
        All of these run after the kept-input purge commits and its summary is chained. A
        failed one is named in the response and the run is recorded as partial, as it is
        before they start, for a call its host ends during them. Only with
        `Authorization: Bearer $CRON_SECRET`; without CRON_SECRET set it
        is not found."""
        require_cron(request, "retention")
        try:
            with repeatable():  # resumed in its batches when sent again (`scheduled_checkpoint`)
                registry = getattr(app.state, "registry_store", None)
                registry_keys = registry.purge_keys(timeout_s=MARK_READ_S) if registry else 0
                summary = store.purge(retention_days, source="schedule")
                if registry_keys:  # separate store, never part of the engine's chained event
                    summary["registry_keys"] = registry_keys
        except Exception:
            scheduled_run(store, "retention", ok=False, detail="error")
            raise
        security_log.event("retention.purged", count=summary["inputs"] + summary["notes"])
        scheduled_run(store, "retention", ok=True, outcome="partial", detail="cleanup")
        failed = []
        try:
            with repeatable():
                summary["store_files"] = AgentStore(store).purge(orphans=True)
        except Exception as error:  # the next run removes them: nothing kept depends on them
            summary["store_files"] = "failed"
            security_log.event(
                "retention.store_files", outcome="error", reason=type(error).__name__
            )
            failed.append("store_files")
        # Each step fails apart from the others, and the next run finds what it left.
        steps: tuple[tuple[str, Callable[[], int]], ...] = (
            ("later_notes", partial(store.erase_later_notes, retention_days)),
            ("erased_datasets", AgentStore(store).erase_datasets),
            ("invitation_addresses", store.erase_invitation_addresses),
            ("store_uploads", AgentStore(store).purge_uploads),
            ("idle_jobs", AgentStore(store).end_idle_jobs),
            ("expired_access", store.purge_access),
        )
        for name, step in steps:
            try:
                with repeatable():
                    if count := step():
                        summary[name] = count
            except Exception as error:
                summary[name] = "failed"
                security_log.event(
                    f"retention.{name}", outcome="error", reason=type(error).__name__
                )
                failed.append(name)
        # A SQLite store's log still holds what the purge erased until it is folded into the
        # file and truncated, waiting for its readers (the lock's bound). Postgres: nothing.
        try:
            truncated = store.truncate_wal(wait=True)
        except Exception as error:
            truncated = False
            security_log.event("retention.wal", outcome="error", reason=type(error).__name__)
        if truncated is not None:
            summary["wal"] = "truncated" if truncated else "incomplete"
            if not truncated:
                failed.append("wal")
        if failed:
            scheduled_run(store, "retention", ok=True, outcome="partial", detail=_named(failed))
        else:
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
        """The scheduled monitor (LP-21f, ADR-0028): first the alerts still pending sent again
        (`retry_due`, for MONITOR_RETRY_SECONDS at most), then each organization with a
        decision in the last 30 days, on its own, but the status organization
        (`MENDARI_STATUS_ORG`): every served agent's report (`evals/monitoring.py`), and one
        alert for the organization when any report alerts, recorded. The day's organizations
        are listed (`monitor_days`) and taken in order from a different one each day, each
        claimed before it is started, so two runs never take the same one; none is started
        once MONITOR_SECONDS have passed (the function's limit is 300 s), and the next run
        goes on with the rest. A day once finished, a further run monitors nothing. The first
        run of a day says which organizations the day before left, once. The answer holds
        counts only: `left`, the day's organizations not monitored yet, and `monitored`, those
        that were. The run is recorded `ok` when the day is done, `partial` (with `left:<n>`)
        when some are left, `failed` on an error. `Authorization: Bearer $CRON_SECRET` only,
        as the purge."""
        require_cron(request, "monitor")
        try:
            with repeatable():  # resumed by organization when sent again (`scheduled_checkpoint`)
                answered = monitor_each_organization()
        except Exception:
            scheduled_run(store, "monitor", ok=False, detail="error")
            raise
        left = answered["left"]
        if left:
            scheduled_run(store, "monitor", ok=True, outcome="partial", detail=f"left:{left}")
        else:
            scheduled_run(store, "monitor", ok=True)
        return answered

    def sent_apart(kind: str, why: str) -> None:
        """A scheduled integration's alert (`log_alert_for`), sent in the request: what sending
        raises is logged by its type (`alert.unsent`, as `_posted` logs it), never the run's
        answer, which its record already holds."""
        try:
            log_alert_for(alerts, store, apart=False)(kind, why)
        except Exception as error:
            security_log.event("alert.unsent", outcome="error", reason=type(error).__name__)

    @app.get("/api/internal/log", include_in_schema=False)
    def scheduled_log(request: Request) -> dict[str, Any]:
        """The log's integration where no thread of the server's runs (the hosted service,
        `vercel.json`; ADR-0039, point 4): the integrator's turns until none says `more`, none
        started past `LOG_RUN_S`, then a heartbeat where none signed (`run_scheduled`). A turn
        that says what is wrong is alerted (`log_alert_for`), and nothing is signed over it. The
        answer: the leaves made, whether a head was signed, whether more is left for the next
        run, and the alert (None). The run is recorded `ok`, `partial` (`more`) or `failed` (the
        alert's kind). `Authorization: Bearer $CRON_SECRET` only, as the purge."""
        require_cron(request, "log")
        started = clock.monotonic()
        registry = getattr(app.state, "registry_log", None)
        registry_run: dict[str, Any] | None = None
        registry_why = None
        if registry is not None and registry.config.key is not None:
            # Independent logs share one authenticated invocation. Leave the engine most of
            # its time even when a registry is catching up or its database stops answering.
            try:
                with repeatable(), within(started + 45):
                    registry_run, registry_why = registry.scheduled(40)
            except Exception as error:
                registry_run = {"alert": log_runner.FAILED, "signed": False, "more": False}
                registry_why = f"registry integration failed ({type(error).__name__})"
        try:
            with repeatable():  # a turn sent again takes up where the last committed
                if log_settings.archive is not None:
                    from mendari.server import archive_job

                    ran, why = archive_job.run(request, store, log_settings, started)
                elif registry_run is None:
                    ran, why = log_runner.run_scheduled(store, log_settings)
                else:
                    remaining = max(0.0, started + log_runner.LOG_RUN_S - clock.monotonic())
                    with within(started + log_runner.LOG_RUN_S + 10):
                        ran, why = log_runner.run_scheduled(store, log_settings, budget_s=remaining)
                if registry_run is not None:
                    ran["registry"] = registry_run
                    if registry_run["alert"] and not ran["alert"]:
                        ran["alert"], why = registry_run["alert"], registry_why
                    ran["more"] = ran["more"] or registry_run["more"]
        except Exception as error:
            # Record the failure before sending the alert,
            # then said now, as an alert a turn says is, by the error's type alone; neither
            # hides this error, which is raised on (`scheduled_run` never raises).
            scheduled_run(store, "log", ok=False, detail="error")
            sent_apart(
                log_runner.FAILED,
                f"the scheduled integration failed ({type(error).__name__}): no head was "
                "signed this run",
            )
            raise
        if ran["alert"] is not None:
            scheduled_run(store, "log", ok=False, detail=ran["alert"])
            sent_apart(ran["alert"], why or ran["alert"])
        elif ran["more"]:
            scheduled_run(store, "log", ok=True, outcome="partial", detail="more")
        else:
            scheduled_run(store, "log", ok=True)
        return ran

    exported_to = last_exported or log_export.LastExported()

    def log_export_answered(sent: bytes, daily: bool) -> log_export.Archived:
        """The export's answer (`log_export.archived`), the database's log held to the name this
        deployment is configured with (`log_settings.origin`); a refusal is alerted once an
        episode, and a folder of another log's (a restore) is said in the security log."""
        answer = log_export.archived(
            store, sent, daily=daily, told=exported_to.told, origin=log_settings.origin
        )
        refused = answer.refused
        if refused is None:
            exported_to.refusing(None)
            if answer.result == log_export.ANOTHER_LOG:
                security_log.event("log.export", reason="another_log")
            return answer
        security_log.event("log.export", outcome="error", reason=refused.code)
        if exported_to.refusing(answer.result):
            place = "" if refused.at is None else f" at {refused.at}"
            sent_apart(
                "log.export",
                f"the export of the log was refused ({refused.code}{place}): the newest head "
                "does not extend the last one exported, and nothing was written",
            )
        return answer

    @app.post("/api/internal/log/export", include_in_schema=False)
    async def scheduled_log_export(
        request: Request, daily: int = Query(0, ge=0, le=1)
    ) -> StreamingResponse:
        """The log's export to the one-machine install's `backups/log/` (ADR-0039, point 6;
        docs/spec/log.md section 8.2), which the jobs' container writes and the engine cannot:
        the body is the last line of `heads.jsonl` and then `log-keys.json` (nothing before the
        first export), and the answer a tar of what to write, with its `result`
        (`log_export.archived`): what the last export did not hold, once the newest head is
        checked to extend it. `daily=1`: the daily run's, which appends a later head of the same
        size too. A refusal is answered `200` all the same, its `result` saying why, and sent to
        the alert webhook once an episode (`log.export`). Not recorded as a run: it is every
        minute, and `jobs.sh` says each on its own (`.log-status`). It only reads."""
        await run_in_threadpool(require_cron, request, "log_export")
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > log_export.MAX_SENT_BYTES:
            raise HTTPException(413, "the last export's head and keys are past their caps")
        sent = bytearray()
        async for part in request.stream():
            sent += part
            if len(sent) > log_export.MAX_SENT_BYTES:
                raise HTTPException(413, "the last export's head and keys are past their caps")
        answer = await run_in_threadpool(log_export_answered, bytes(sent), daily == 1)
        return StreamingResponse(
            _chunks(answer.archive),
            media_type="application/x-tar",
            headers={"cache-control": "no-store"},
        )

    def monitor_each_organization() -> dict[str, Any]:
        """What the scheduled monitor does (`scheduled_monitor`), and its answer."""
        started = clock.monotonic()
        webhook = alerts
        if webhook is not None:
            try:
                check_webhook(webhook.webhook)
            except Unavailable:
                raise
            except MendariError:
                monitor_logger.warning("the alert webhook is not usable: no alert is posted")
                webhook = None
        counts = {"organizations": 0, "alerting": 0, "delivered": 0, "not_delivered": 0}
        retried = (
            retry_due(store, webhook, deadline=started + MONITOR_RETRY_SECONDS)
            if webhook is not None
            else {"delivered": 0, "pending": 0, "failed": 0, "deferred": 0}
        )
        day = clock.today().isoformat()
        orgs = monitored_organizations(store, skip=status_org)
        if orgs:  # today's first: tomorrow's run starts at the next one
            first = clock.today().toordinal() % len(orgs)
            orgs = orgs[first:] + orgs[:first]
        store.list_monitoring(day, orgs)
        run = secrets.token_hex(8)  # this run, as its claims name it
        claims_end = clock.utc_now() - timedelta(seconds=MONITOR_CLAIM_SECONDS)
        stale_before = claims_end.isoformat(timespec="milliseconds")
        not_reached = 0
        # The day's organizations not monitored yet, in today's order (one listed earlier in
        # the day and no longer among them, last), each claimed before it is started.
        pending = set(store.monitoring_left(day))
        order = [org for org in orgs if org in pending] + sorted(pending.difference(orgs))
        for org in order:
            if clock.monotonic() - started > MONITOR_SECONDS:
                not_reached += 1
                continue
            if not store.claim_monitoring(day, org, run, stale_before=stale_before):
                continue  # done meanwhile, or another run is at it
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
            if any(report["alerts"] for report in reports):
                counts["alerting"] += 1
                if webhook is not None:
                    posted = post_alerts(webhook, org, reports, attempts=3, store=store)
                    counts["delivered" if posted else "not_delivered"] += 1
            store.finish_monitoring(day, org, run)
        # The organizations the last day listed and left: said once, by the first run that
        # sees that day is over, after its own organizations.
        missed = store.missed_monitoring(day)
        if missed is not None and webhook is not None and store.report_missed_monitoring(missed[0]):
            report_missed(webhook, *missed)
        standing = store.monitoring_day(day)
        left = standing["listed"] - standing["done"]
        security_log.event("monitor.ran", count=counts["organizations"])
        return {
            **counts,
            "not_reached": not_reached,
            "left": left,
            "monitored": standing["done"],
            "retried": retried,
        }

    def report_missed(webhook: AlertSettings, day: str, left: list[str], done: int) -> None:
        """One alert, the operator's: the organizations `day` ended with not monitored (ids),
        sent by the first run of a later day that sees it, once. It says what is known, how
        many of the day's organizations were not monitored and which, never why: the runs ran
        out of time, a run that claimed one never finished it while no later run found the
        claim old enough to take again, or no run came."""
        named = ", ".join(left[:MONITOR_NAMED])
        more = f" and {len(left) - MONITOR_NAMED} more" if len(left) > MONITOR_NAMED else ""
        message = (
            f"{len(left)} of {len(left) + done} organization(s) were not monitored on {day} "
            f"({named}{more})"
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


def _chunks(archive: Any, size: int = 64 * 1024) -> Any:
    """An answer's tar, read in parts, and closed once sent (or the answer dropped)."""
    try:
        while part := archive.read(size):
            yield part
    finally:
        archive.close()
