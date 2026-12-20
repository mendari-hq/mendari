# SPDX-License-Identifier: Apache-2.0
"""The System routes (`/api/system/...`): the deployment's readiness and its operator's actions,
which needed a terminal before.

- `GET /api/system/checks`: readiness as a list of checks (`server/system.py`).
- `GET /api/system/slo`: daily service levels (`core/slo.py`): each of the last days'
  decisions, their availability, latency percentiles and outcomes, the monitor's days, the review
  backlog, and the audit chain's continuity, as `mendari system slo` reports them.
- `POST /api/system/audit/verify`: verify the whole audit chain now. When and how it ended is
  recorded outside the chain (`system_runs`), so the checks say when it was last verified; a
  chain that does not verify raises the same alert as the scheduled checkpoint's.
- `POST /api/system/alerts/test`: one test alert to the alert webhook, as `mendari alerts test`
  sends it, recorded with the alerts (`alert_deliveries`) as delivered or failed, never left to
  be sent again.
- `POST /api/system/ehr-check`: what a launch from one of the organization's registered EHRs
  would meet here, as `mendari smart check` reports it. Only the EHR's own servers are called,
  and only one registered to the caller's organization is checked.

**Who.** `operate` (`server/auth.py`): an administrator, signed in as a person, of the
organization that operates the deployment; never a key, a token or another organization's
administrator. In open mode, everyone, as everything. Holding all automation and erasing a
decision's kept input, which the System view offers beside these, are the organization's own
routes (`POST /api/holds`, `POST /api/audit/{id}/erase`), under their own permissions.

**Scope.** The checks are the deployment's, but what they show of an organization (its EHRs,
its CDS clients, its holds) is the caller's organization's only, as `/api/health` shows it. The
service levels' decisions, backlog and monitoring are the caller's organization's only (open
mode: every organization's but the status checks', `MENDARI_STATUS_ORG`, named under
`excluded`), and the chain's last event, a count of every organization's events, is left out;
`mendari system slo` gives the deployment's. The EHR check refuses a base that is
not registered to the caller's organization as it refuses an unknown one.

**Limits.** The three actions count against `label` (`server/limits.py`): per person, at a
person's pace. Reading the checks and the service levels is not limited.

**Recorded.** Each action writes a line to the security log (`system.audit.verified`,
`system.alert.tested`, `system.ehr.checked`, with a fixed reason and no address): what must last
is already in the chain (a hold, an erasure), and these three change nothing an organization
owns.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from mendari import __version__
from mendari.alerts import AlertSettings, check_webhook, send_test
from mendari.core import accounts, clock, slo
from mendari.core.agent import Agent
from mendari.core.agent_store import AgentStore
from mendari.core.audit import AuditStore
from mendari.core.recovery.lane import UNKNOWN
from mendari.errors import MendariError, Unavailable
from mendari.server import security_log, smart_check, system
from mendari.server.auth import Auth, AuthSettings, Principal, org_of
from mendari.server.readiness import Readiness
from mendari.server.recalls import RecallWatch
from mendari.server.shared import DEMO_AGENT
from mendari.standards.smart import Registration, normalize_base

SYSTEM_TEST_LINE = "a test alert from the System view: nothing to do"
MAX_DETAIL = 500  # a finding's detail may quote the EHR's own configuration: bounded


class Verified(BaseModel):
    """What verifying the whole audit chain came to."""

    ok: bool = Field(description="False: an event was changed, removed or added out of order.")
    events: int = Field(description="How many events were checked.")
    verified_at: str
    reason: str | None = Field(
        default=None,
        description="When it failed, which check did: `chain` (an event's hash), `checkpoint` "
        "(a checkpoint's event, or a checkpoint that names none), `organization`, `decision` (a "
        "decision row against what its events chained), `store`, `written`, `payload` (an event "
        "it cannot read: a payload that is not the JSON a check reads, or a column that is not "
        "text).",
    )
    broken_at: int | None = Field(
        default=None, description="The place in the chain of the first event that fails."
    )


class TestAlert(BaseModel):
    """What one test alert came to."""

    __test__ = False  # a model, not a test class

    delivered: bool
    status: int | None = Field(
        default=None, description="The webhook's HTTP status; null without an answer."
    )
    error: str | None = Field(
        default=None, description="A fixed code when it was not delivered; never an address."
    )
    delivery: str = Field(description="The alert's id, as the receiver saw it.")


class EhrCheckRequest(BaseModel):
    base: str = Field(
        min_length=1,
        max_length=2000,
        description="The FHIR base of an EHR registered to your organization to launch Mendari.",
    )


class EhrFinding(BaseModel):
    status: Literal["ok", "warn", "unknown", "fail"]
    check: str
    detail: str


class EhrCheck(BaseModel):
    """What a launch from this EHR would meet here."""

    base: str
    ok: bool = Field(description="False when a finding is `fail`: launches would be refused.")
    findings: list[EhrFinding]


class Latencies(BaseModel):
    """A day's latency percentiles, in milliseconds, each by the nearest rank: a time one of
    the day's decisions took. Null with no decision."""

    p50: float | None
    p95: float | None
    p99: float | None


class MonitoredDay(BaseModel):
    listed: int = Field(description="The organizations the scheduled monitor listed that day.")
    done: int = Field(description="Those it monitored.")


class ServiceDay(BaseModel):
    """One local calendar day (`MENDARI_TIMEZONE`)."""

    date: str = Field(description="The day, YYYY-MM-DD.")
    decisions: int = Field(description="The decisions recorded that day.")
    available: int = Field(
        description="Those whose every question was answered: no provider error recorded."
    )
    availability: float | None = Field(description="`available` over `decisions`.")
    latency_ms: Latencies
    outcomes: dict[str, int] = Field(
        description="How many ended in each outcome (`AUTO`, `HUMAN_REVIEW`, `ABSTAIN`, `BLOCK`)."
    )
    monitoring: MonitoredDay | None = Field(
        description="Null for a day before those the monitor keeps (the last 7 before today)."
    )


class ReviewBacklog(BaseModel):
    pending: int = Field(description="The decisions awaiting a person now.")
    oldest_at: str | None = Field(description="When the oldest of them was made.")
    waited_minutes: int | None = Field(description="How long it has waited, in whole minutes.")


class JobRun(BaseModel):
    ran_at: str
    outcome: Literal["ok", "partial", "failed"]
    detail: str | None = Field(description="A fixed code: a verification's reason, a step.")


class ChainHead(BaseModel):
    seq: int = Field(description="The last event's place in the chain.")
    at: str = Field(description="When it was chained.")


class AuditContinuity(BaseModel):
    head: ChainHead | None = Field(
        description="The chain's last event: with the deployment's figures only (open mode, "
        "`mendari system slo`), null with an organization's."
    )
    verified: JobRun | None = Field(description="The chain's last full verification.")
    checkpointed: JobRun | None = Field(description="The checkpoint job's last run.")
    checkpoint_at: str | None = Field(description="When the last checkpoint was recorded.")


class ServiceLevels(BaseModel):
    """How each of the last days went, and how the review backlog and the audit chain stand."""

    generated_at: str
    zone: str = Field(description="The time zone whose calendar days these are.")
    scope: Literal["deployment", "organization"] = Field(
        description="Whose decisions: every organization's, or your organization's."
    )
    excluded: list[str] = Field(
        description="The organizations the deployment's figures leave out, by id: the status "
        "checks' (`MENDARI_STATUS_ORG`), whose synthetic decisions wait in review for ever. "
        "Empty with an organization's figures."
    )
    days: int
    daily: list[ServiceDay] = Field(description="Oldest first; the last is today.")
    review: ReviewBacklog
    audit: AuditContinuity


def add_system_routes(
    app: FastAPI,
    auth: Auth,
    store: AuditStore,
    *,
    deployment: Callable[[Request, Principal], system.Deployment],
    alerts: AlertSettings | None,
    ehrs: Mapping[str, Registration],
    chain_broken: Callable[[bool, str], None],
    status_org: str | None = None,
) -> None:
    """Mount the System routes. `deployment` gathers what the checks read for a request and
    its principal (`system_deployment_for`, below); `alerts` is the alert webhook's settings
    (None: no webhook); `ehrs` the EHRs registered to launch, by FHIR base; `chain_broken` what
    the scheduled checkpoint does when the chain does not verify (the security log's line and
    the alert), called with whether the chain itself held and the fixed reason; `status_org`
    the organization the status checks decide in, which the deployment's service levels leave
    out."""

    def operator(request: Request) -> Principal:
        return auth.acting(request)

    def logged(request: Request, event: str, *, ok: bool, reason: str | None = None) -> None:
        principal = operator(request)
        security_log.event(
            event,
            outcome="ok" if ok else "error",
            reason=reason,
            actor=principal.id,
            org=principal.org,
        )

    @app.get(
        "/api/system/checks",
        tags=["System"],
        summary="The deployment's readiness, as checks",
    )
    def system_checks(request: Request) -> system.SystemChecks:
        """Whether this deployment is set up to be relied on, as a list of checks in the order
        to act on them: sign-in, who runs it, the public address, patient data mode and its
        sealing key, the database, the audit chain and its checkpoints, the scheduled jobs and
        backups, alerts, limits, the EHR connection, the agent registry, the agents and the
        engine's version. Each has a `state` (`ok`, `attention`, `not_set` or
        `not_applicable`), one sentence on what is so, what to do about it, and when what it
        reports last happened.

        `setup.fresh` says no decision was ever made here and only the bundled demo agent is
        served; the console then opens on "Finish setting up" until `setup.finished`.
        `recalls` lists the served versions a registry recalled: they no longer automate.

        Worked out from what signed-in `/api/health` and `/api/health/ready` say, never from
        a second reading of the settings. Nothing secret is in it: a key is named by its id,
        the alert webhook only as set or not, a registry by its origin. What it shows of an
        organization (its EHRs, its CDS clients) is your organization's only."""
        principal = operator(request)
        return system.answer(deployment(request, principal), version=__version__)

    @app.get(
        "/api/system/slo",
        tags=["System"],
        summary="Daily service levels",
    )
    def service_levels(
        days: Annotated[
            int,
            Query(
                ge=1,
                le=slo.MAX_DAYS,
                description=f"How many local days, today the last (1 to {slo.MAX_DAYS}).",
            ),
        ] = slo.DEFAULT_DAYS,
    ) -> ServiceLevels:
        """How each of the last `days` calendar days went in the deployment's time zone
        (`MENDARI_TIMEZONE`): the decisions recorded, how many had every question answered
        (`availability`), the 50th, 95th and 99th percentiles of the time they took, each by
        the nearest rank, their outcomes, and how many organizations the scheduled monitor
        listed and monitored. Then the decisions awaiting a person and how long the oldest has
        waited, and the audit chain's continuity: its last full verification, its checkpoint
        job's last run and when the last checkpoint was recorded.

        Signed in, the decisions, the backlog and the monitoring are your organization's
        only, and the chain's last event, a count of every organization's events, is left out
        (`audit.head` is null); `mendari system slo` gives the deployment's, as open mode does.
        The deployment's leave out the status checks' organization (`MENDARI_STATUS_ORG`),
        whose synthetic decisions wait in review for ever, and name it under `excluded`.
        Counts, times and fixed codes: never an input, an id or a hash. Read in one snapshot of
        existing tables."""
        return ServiceLevels.model_validate(store.daily_service_levels(days, status_org=status_org))

    @app.post(
        "/api/system/audit/verify",
        tags=["System"],
        summary="Verify the whole audit chain now",
    )
    def verify_chain(request: Request) -> Verified:
        """Recompute the hash chain over every event and check each decision's record against
        it, as `mendari audit verify` does. `ok: false` means the trail was altered: the
        answer says which check failed and where, the alert webhook is told (`audit.broken`),
        and the checks show it until a verification passes again. When it ran and how it
        ended is kept outside the chain; nothing is chained, and no checkpoint is recorded
        (the daily job records those)."""
        status = store.verify()
        ok = bool(status["ok"])
        reason = None if ok else str(status.get("reason") or "chain")
        run = store.record_run("audit.verify", "ok" if ok else "failed", "full" if ok else reason)
        logged(request, "system.audit.verified", ok=ok, reason=reason)
        if reason is not None:
            chain_broken(False, reason)
        broken_at = status.get("broken_at")
        return Verified(
            ok=ok,
            events=int(status.get("events") or 0),
            verified_at=str(run["ran_at"]),
            reason=reason,
            broken_at=broken_at if isinstance(broken_at, int) else None,
        )

    @app.post(
        "/api/system/alerts/test",
        tags=["System"],
        summary="Send a test alert",
        responses={409: {"description": "No alert webhook is set here"}},
    )
    def test_alert(request: Request) -> TestAlert:
        """One test alert (`alerts.test`, with no alerts in it: a receiver treats it as nothing
        to do) to the alert webhook, in its format and signed with its secret as every alert
        is. Tried once. It is recorded with the alerts as delivered or failed, so the checks
        say when an alert last arrived, and it is never sent again by itself. The answer names
        the webhook's HTTP status or a fixed error code, never its address. `409` when no
        webhook is set."""
        if alerts is None:
            raise HTTPException(409, "no alert webhook is set here (MENDARI_ALERT_WEBHOOK)")
        try:
            check_webhook(alerts.webhook)
        except Unavailable:
            raise
        except MendariError as error:  # its own words name no address
            logged(request, "system.alert.tested", ok=False, reason="webhook_unusable")
            raise HTTPException(409, str(error)) from None
        sent = send_test(alerts, store=store, line=SYSTEM_TEST_LINE)
        logged(request, "system.alert.tested", ok=sent.delivered, reason=sent.error)
        return TestAlert(
            delivered=sent.delivered, status=sent.status, error=sent.error, delivery=sent.id
        )

    @app.post(
        "/api/system/ehr-check",
        tags=["System"],
        summary="Check an EHR's connection",
        responses={404: {"description": "No EHR with this FHIR base is registered to you"}},
    )
    def ehr_check(request: Request, body: EhrCheckRequest) -> EhrCheck:
        """What a launch from an EHR registered to your organization would meet here, with this
        deployment's settings as they are: its registration and the allow-list, the SMART
        client, the EHR's own configuration, the scopes it publishes, PKCE and its signing
        keys. Each finding is `ok`, `warn` (works, but check it), `unknown` (the EHR does not
        say: ask it) or `fail` (launches will be refused). Only the EHR's own servers are
        called, for their public configuration and keys: no launch, no token, no patient's
        record. A base that is not registered to your organization is a `404`, as an unknown
        one is."""
        principal = operator(request)
        key = normalize_base(body.base)
        registered = None if key is None else ehrs.get(key)
        if registered is None or (principal.kind != "open" and registered.org != principal.org):
            raise HTTPException(404, "no EHR with this FHIR base is registered to you")
        findings = [
            EhrFinding.model_validate(
                {"status": found.status, "check": found.check, "detail": found.detail[:MAX_DETAIL]}
            )
            for found in smart_check.check(registered.base)
        ]
        ok = not any(found.status == "fail" for found in findings)
        store.record_run("ehr.check", "ok" if ok else "failed")
        logged(request, "system.ehr.checked", ok=ok, reason=None if ok else "fail")
        return EhrCheck(base=registered.base, ok=ok, findings=findings)


def system_deployment_for(
    auth: Auth,
    store: AuditStore,
    *,
    health_details: Callable[..., dict[str, Any]],
    readiness: Readiness,
    newest_signed: Callable[[], dict[str, Any] | None],
    served_here: Callable[[], dict[str, Agent]],
    not_served: Callable[[str], Sequence[str]],
    recall_watch: RecallWatch,
    kept_store: AgentStore | None,
    sign_in: AuthSettings | None,
    operator_org: str | None,
    first_admin: str | None,
    cron_secret: str,
    alerts: AlertSettings | None,
    release_key: str | None = None,
) -> Callable[[Request, Principal], system.Deployment]:
    """`system_deployment`, the `deployment` the System routes read. `health_details` is
    signed-in health's own answer (`server/health_routes.py`) and `readiness` readiness's;
    `newest_signed` the newest signed checkpoint (`server/audit_routes.py`); `served_here`,
    `not_served` and `recall_watch` what the caller's organization is served, the agent ids
    of its promoted store versions that did not load (read with those served, as
    `serving.left_out_of` keeps them), and what a registry recalled;
    `kept_store` the agent store (None: none here); the rest is what `create_app` read of the
    deployment's settings at start-up (`release_key`: the release key's id, None where tokens
    are off)."""
    registry_probe = system.RegistryProbe(os.environ.get("MENDARI_REGISTRY_URL"))
    first_admin_used = [False]  # once the database is marked, it stays marked: read until then

    def monitoring_summary() -> Mapping[str, Any] | None:
        """The scheduled monitor's days, for its check; None from a store that is not this
        release's (an older schema not migrated has no such table)."""
        if store.writes_refused is not None:
            return None
        return store.monitoring_summary(clock.today().isoformat())

    def system_deployment(request: Request, principal: Principal) -> system.Deployment:
        """What the checks read (`server/system.py`), for this request: signed-in health's own
        answer and readiness's, then what only an operator is shown (each job's last run, the
        last checkpoint, the last alerts, who administers the operator organization)."""
        named, administrators = None, None
        if auth.memberships and operator_org is not None:
            record = store.organization(operator_org)
            named = None if record is None else str(record["name"])
            administrators = sum(
                accounts.ADMIN in member["roles"] and member["user_id"] is not None
                for member in store.memberships(org=operator_org)
            )
        if first_admin is not None and not first_admin_used[0]:
            first_admin_used[0] = store.first_admin() is not None
        signed = newest_signed()
        signed_day = None if signed is None else str(signed["date"])
        runs = store.runs()
        sent = store.last_alerts()
        public = {"status": "ok", "version": __version__, "sign_in": auth.enabled}
        # What this organization is served: the deployment's agents and its own store's, and
        # (read after, which refreshes it) what of its own store's did not load.
        served = served_here()
        left_out = not_served(org_of(principal))
        # The recovery journal's guard, where there is one (`server/erasures.py`).
        erasures = getattr(request.app.state, "erasures", None)
        return system.Deployment(
            health={
                **public,
                **health_details(request, principal, org_of(principal), operator=True),
            },
            ready=readiness.answer().body,
            now=clock.utc_now(),
            accounts="open"
            if not auth.enabled
            else "memberships"
            if auth.memberships
            else "claims",
            operator_org=operator_org,
            operator_org_name=named,
            administrators=administrators,
            first_admin=(
                "unset" if first_admin is None else "used" if first_admin_used[0] else "waiting"
            ),
            public_url=(sign_in.public_url if sign_in is not None else None)
            or os.environ.get("MENDARI_PUBLIC_URL", "").strip()
            or None,
            forwarded=bool(request.headers.get("x-forwarded-for")),
            scheduled=bool(cron_secret),
            log_job=bool(cron_secret) and bool(os.environ.get("VERCEL")),
            runs=runs,
            checkpoint=store.last_checkpoint(),
            statement_day=signed_day,
            alerts=system.Alerts(
                webhook=alerts is not None,
                signed=alerts is not None and alerts.secret is not None,
                last=sent["last"],
                delivered=sent["delivered"],
            ),
            registry=registry_probe.state(),
            agent_store=kept_store is not None,
            served=len(served),
            served_from_registry=sum(agent.origin == "hub" for agent in served.values()),
            not_served=tuple(left_out),
            journal_away=None if erasures is None or not erasures.away else UNKNOWN[erasures.away],
            any_decision=store.any_decision(),
            demo_only=set(served) == {DEMO_AGENT},
            recalls=[
                {"agent": agent.id, "version": agent.version, "reason": why}
                for agent in served.values()
                if (why := recall_watch.recalled(agent)) is not None
            ],
            ehr_checked=runs.get("ehr.check"),
            monitoring=monitoring_summary(),
            release_key=release_key,
            effects=store.unresolved_effects(now=clock.utc_now()),
        )

    return system_deployment


def scheduled_run(
    store: AuditStore,
    job: str,
    *,
    ok: bool,
    detail: str | None = None,
    outcome: str | None = None,
) -> None:
    """Record a scheduled job's run for the checks (`AuditStore.record_run`): `ok` or `failed`,
    or the `outcome` given (`partial`: a run that left part of its work to the next). A job
    never fails because its run could not be recorded: the checks then show it as not run,
    which is what a person should look into."""
    try:
        store.record_run(job, outcome or ("ok" if ok else "failed"), detail)
    except Exception as error:
        security_log.event("system.run.unrecorded", outcome="error", reason=type(error).__name__)
