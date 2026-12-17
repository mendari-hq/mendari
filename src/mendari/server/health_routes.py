# SPDX-License-Identifier: Apache-2.0
"""Health, liveness and readiness: `GET /api/health`, and `GET` or `HEAD` `/api/health/live`
and `/api/health/ready`.

Health is public for load balancers (`status`, `version`, `sign_in`), and adds the deployment's
settings as start-up read them for a principal that may read (`health_details`). The System
checks are worked out from that same answer (`server/system_routes.py`), so the two never
disagree. Liveness (ADR-0029) says only that the process answers: on the event loop, with no
thread, no credential and no database, so slow model calls holding every thread, or a database
that does not answer, never make a liveness probe restart a server that is alive. Readiness is
`server/readiness.py`'s.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from mendari import __version__, notices
from mendari.core import telemetry, tenancy
from mendari.core.agent import Agent
from mendari.core.audit import AuditStore
from mendari.core.checkpoint import key_id
from mendari.core.phi import PhiPolicy
from mendari.core.site_codes import SiteCodeMaps
from mendari.providers import llm
from mendari.server import sessions
from mendari.server.auth import Auth, Principal
from mendari.server.backend_services import BackendSettings
from mendari.server.cds_clients import CdsRegistry
from mendari.server.limits import DailyCap, Limiter
from mendari.server.readiness import Readiness
from mendari.server.recalls import RecallWatch
from mendari.settings import FhirValidation, LogSettings
from mendari.standards.ehr_declarations import EhrDeclarations
from mendari.standards.smart import Registration, SmartSettings

# Liveness's route: the guard lets it through untouched (`server/guard.py`).
LIVE_PATH = "/api/health/live"


def health_details_for(
    auth: Auth,
    store: AuditStore,
    *,
    registry_on: bool,
    agents: dict[str, Agent],
    health_invalid: dict[str, str],
    health_agent_warnings: dict[str, list[str]],
    timezone: str,
    validation: FhirValidation,
    fhir_servers: list[str],
    provider_origins: list[str] | None,
    recall_watch: RecallWatch,
    smart_options: SmartSettings | None,
    backend: BackendSettings | None,
    ehrs: Mapping[str, Registration],
    cds: CdsRegistry | None,
    site_maps: SiteCodeMaps | None,
    declarations: EhrDeclarations | None,
    phi: PhiPolicy,
    retention_days: int,
    cron_secret: str,
    checkpoint_signer: Ed25519PrivateKey | None,
    health_providers: dict[str, dict[str, str]],
    health_without_model: dict[str, list[str]],
    skipped_settings: dict[str, list[str]],
    unused_settings: list[str],
    budget_limits: Mapping[str, int | None] | None,
    limiter: Limiter,
    acknowledgement: notices.Mode,
    session_lifetime: sessions.Lifetime,
    cap: DailyCap | None,
    org_limits: dict[str, int],
    log_settings: LogSettings,
) -> Callable[..., dict[str, Any]]:
    """`health_details`: what `/api/health` adds for a principal that may read, which the
    System checks read too. Every parameter is what `create_app` read or built at start-up,
    under the name it has there; nothing is read from the settings again."""

    def purged(last: dict[str, Any] | None) -> dict[str, Any] | None:
        """The last purge as health shows it: in memberships mode when and by what, not how
        many inputs and notes, which are every organization's."""
        if last is None or not auth.memberships:
            return last
        return {key: value for key, value in last.items() if key not in ("inputs", "notes")}

    def health_details(
        request: Request, principal: Principal, org: str, *, operator: bool = False
    ) -> dict[str, Any]:
        """What `/api/health` adds for a principal that may read: the deployment's settings
        as start-up read them, and its organization's own figures. The operator's checks
        (`/api/system/checks`, `server/system.py`) are worked out from this same answer, so
        the two never disagree. `org` is the organization the caller acts for, which its
        callers checked it has. What it reads of the store it reads in one snapshot
        (`AuditStore.health_figures`). `operator`: asked for the operator's checks, which are
        shown the deployment's own figures in memberships mode too (the log's lag)."""
        capped = cap is not None and principal.kind != "open"
        figures = store.health_figures(
            org=org,
            usage_org=org if principal.kind != "open" else tenancy.DEFAULT_ORG,
            principal=principal.id if capped else None,
            # A total over every organization: the operator's in memberships mode, not shown.
            calls_of=None if auth.memberships else "llm",
            # Every organization's events: the operator's in memberships mode, as the calls are.
            log_lag=operator or not auth.memberships,
        )
        return {
            # The agent registry is served here (MENDARI_REGISTRY=on, LP-19d): only then.
            **({"registry": True} if registry_on else {}),
            "agents": len(agents),
            # How many of them come from where: maintained, hub, local, store.
            "agents_by_origin": dict(Counter(agent.origin for agent in agents.values())),
            "invalid": health_invalid,
            # Served agents that load with problems in their provider configs, prefetch or wording
            # templates (`mendari validate` refuses them; an agent the deployment does not own is
            # refused, under `invalid`).
            "agent_warnings": health_agent_warnings,
            "storage": store.backend,
            # The operator's checks only (`system._replay`; a count over every organization's
            # decisions, never on `/api/health`): since this process started, the decisions it
            # recorded, those whose record keeps no replay member by cause and their share, and
            # those whose member is kept in a record a reader cannot hold whole (`envelope`).
            **({"replay_members": telemetry.replay_tally()} if operator else {}),
            # Calendar days and displayed times use this zone; stored timestamps are UTC.
            "timezone": timezone,
            "fhir_validation": validation,
            # FHIR servers this deployment may read from (CDS Hooks fetch); empty: none.
            "fhir_allowed_servers": fhir_servers,
            # The origins remote providers (LLMs, agents' services) may be called at
            # (MENDARI_PROVIDER_ALLOWED_ORIGINS), read at start-up; null: no list is set.
            "provider_allowed_origins": provider_origins,
            # Each registry a served agent came from: its last recall check's age, and how many
            # versions it recalls (LP-18e).
            "registry_recalls": recall_watch.status(),
            "smart_launch": smart_options is not None,
            # SMART Backend Services: its token endpoint when it is on (public in discovery
            # too), None when off. The dashboard's Clients tab is shown only when it is on.
            "backend_services": (
                {"token_endpoint": backend.token_url} if backend is not None else None
            ),
            # The EHRs registered to launch (MENDARI_SMART_EHRS), the caller's organization's
            # only (every one in open mode): base, organization and level.
            "smart_ehrs": [
                {"base": ehr.base, "org": ehr.org, "level": ehr.level}
                for ehr in sorted(ehrs.values(), key=lambda ehr: ehr.base)
                if principal.kind == "open" or ehr.org == org
            ],
            # The CDS clients whose own tokens are verified here (MENDARI_CDS_CLIENTS), by id,
            # the caller's organization's only (every one in open mode); None: none registered.
            "cds_clients": (
                None if cds is None else cds.ids(None if principal.kind == "open" else org)
            ),
            # The caller's organization's site code map (MENDARI_SITE_CODES, LP-23i): the version
            # and SHA-256 its FHIR decisions record; None: no code is translated for it.
            "site_codes": (
                None
                if site_maps is None or (found_map := site_maps.for_org(org)) is None
                else found_map.stamp()
            ),
            # What the caller's organization's EHRs do not offer (MENDARI_EHR_DECLARATIONS), by
            # FHIR base: each declaration's version, SHA-256, who attested it and where, and the
            # types; None: nothing is declared here.
            "ehr_declarations": (None if declarations is None else declarations.for_org(org)),
            "phi_mode": phi.mode,
            # Under `encrypt`, the ids of the PHI keys (never a key): the one that seals, and
            # those it only opens with (MENDARI_PHI_READ_KEYS, during a rotation).
            **({"phi_keys": phi.key_ids} if phi.mode == "encrypt" else {}),
            # Kept inputs and notes are deleted after this many days (MENDARI_RETENTION_DAYS),
            # by `mendari phi purge` or, with CRON_SECRET set, the scheduled purge.
            "retention_days": retention_days,
            "retention_scheduled": bool(cron_secret),
            # The id of the key that signs the daily checkpoint (MENDARI_CHECKPOINT_KEY, LP-21k;
            # never the key), or None when it is not set: the dashboard then asks for none.
            "checkpoint_key": (
                key_id(checkpoint_signer.public_key()) if checkpoint_signer is not None else None
            ),
            # When, how many, and by what (None: never); in memberships mode not how many, a
            # total of every organization's (the operator's, ADR-0008).
            "last_purge": purged(figures.last_purge),
            # How far the log is behind the chain (ADR-0039, point 4): the events no signed head
            # covers (counted to 10,000), how long since the oldest was chained, whether a key
            # signs here (MENDARI_LOG_KEY, never set without the log's name, MENDARI_LOG_ORIGIN:
            # `settings.log_settings` refuses that), and the bound past which it alerts
            # (MENDARI_LOG_LAG_ALERT_S). Counts and seconds only; the lag is every organization's,
            # so in memberships mode only the operator's checks show it.
            "log": {
                "signing": log_settings.key is not None,
                **({"archiving": True} if log_settings.archive is not None else {}),
                **(figures.log_lag or {}),
                "alert_s": log_settings.lag_alert_s,
            },
            # How new records' input hashes are made: `hmac-sha256:<key id>` under
            # MENDARI_INPUT_HASH_KEY (required in PHI modes hash and encrypt), else `sha256`.
            "input_hash": phi.hash_kind,
            "providers": health_providers,
            # Slots running without a model although their agent offers one (the offline floor).
            "without_model": health_without_model,
            # Deployment provider settings that name a slot or variant an agent does not have.
            "provider_settings_skipped": skipped_settings,
            # ...and those that apply to no served agent at all (a typo, an agent not served).
            "provider_settings_unused": unused_settings,
            "llm": {
                **llm.deployment_info(),
                **({} if figures.calls_today is None else {"calls_today": figures.calls_today}),
                "daily_limit": (budget_limits or {}).get("llm"),
            },
            "rate_limits": limiter.describe(request),
            # Automation holds in force for the caller's organization (and the deployment's).
            "holds": figures.holds,
            # The notice people acknowledge before taking data in (mendari.notices).
            "notice": {"version": notices.VERSION, "acknowledgement": acknowledgement},
            # Browser sessions: ended after this long without a request, and at most after.
            "sessions": {
                "idle_minutes": session_lifetime.idle // 60,
                "max_hours": session_lifetime.absolute // 3600,
            },
            # The caller's own daily cap (MENDARI_PRINCIPAL_DAILY_LIMIT), with what it used today.
            **(
                {
                    "principal_quota": {
                        "daily_limit": cap.limit,
                        "used_today": figures.principal_used,
                    }
                }
                if cap is not None and principal.kind != "open"
                else {}
            ),
            # The caller's organization only: another's usage is its own business.
            "org_quotas": {
                "daily_limits": org_limits,
                "used_today": figures.org_used,
            },
        }

    return health_details


def add_health_routes(
    app: FastAPI,
    auth: Auth,
    *,
    health_details: Callable[[Request, Principal, str], dict[str, Any]],
    readiness: Readiness,
) -> None:
    """Mount health and readiness. `health_details` is `health_details_for`'s; `readiness`
    answers whether the database answers and the agents loaded."""

    @app.get(
        "/api/health",
        tags=["Service"],
        summary="Deployment health and settings",
    )
    def health(request: Request) -> dict[str, Any]:
        """Public, for load balancers: `status`, `version` and `sign_in`, and nothing else
        without a credential (no database work either). A principal that may `read` (everyone
        in open mode) also gets the deployment's settings: agents (and how many come from
        where), storage, the FHIR validation mode, the FHIR and provider allow-lists, PHI mode,
        the input hash's kind and key id, which provider answers each agent's questions, today's
        remote calls (in memberships mode the operator's, `mendari usage`, as the last purge's
        counts are), the rate limits (where the caller's address is read, and the address seen
        on this request), the session policy, the organization's daily quotas with what it used
        today, whether SMART Backend Services is on (`backend_services`: its token endpoint,
        or null), the registered CDS clients of the caller's organization (`cds_clients`: their
        ids, or null when none is registered), the site code map of the caller's organization
        (`site_codes`: its version and SHA-256, or null), what its EHRs do not offer
        (`ehr_declarations`: by FHIR base, each declaration's version, SHA-256, who attested it,
        its reference and the types, or null when nothing is declared), and the id of the key
        that signs the daily checkpoint (`checkpoint_key`, or null).

        The agents' state (which provider each runs, the settings skipped, an agent that could not
        be built, the problems an owned agent loads with, `agent_warnings`) is
        computed at start-up: health builds no agent and records no deployment (a signed-in
        caller's session may still be refreshed, as on any route).
        """
        public = {"status": "ok", "version": __version__, "sign_in": auth.enabled}
        principal = auth.principal(request)  # no credential: no lookup
        if principal is None or principal.org is None or not principal.may("read"):
            return public  # a person of no organization (memberships mode) too
        if principal.grant is not None:
            return public  # a scoped key or token reaches only the routes its scope names
        return {**public, **health_details(request, principal, principal.org)}

    @app.get(
        LIVE_PATH,
        tags=["Service"],
        summary="Liveness: the process answers",
    )
    async def live() -> Response:
        """Public, for liveness probes, with `GET` or `HEAD`: `status` (`ok`) and `version`,
        always `200` while the process answers at all. It is answered on the event loop, with
        no thread, no credential and no database: decisions waiting on a slow model, or a
        database that does not answer, never hold it up, so a probe never restarts a server
        that is alive. Whether the server can serve is readiness's question
        (`/api/health/ready`)."""
        return JSONResponse({"status": "ok", "version": __version__})

    app.add_api_route(LIVE_PATH, live, methods=["HEAD"], include_in_schema=False)

    @app.get(
        "/api/health/ready",
        tags=["Service"],
        summary="Readiness: the database answers and the agents loaded",
        responses={503: {"description": "Not ready: the database did not answer, or no agent"}},
    )
    def ready() -> Response:
        """Public, for status pages, uptime checks and readiness probes (`server/readiness.py`),
        with `GET` or `HEAD`: `status` (`ready`, `degraded` or `unready`), `version` and
        `checks`: `database` (`ok` or `unreachable`) and `agents` (`ok`; `degraded` while an agent
        did not load or build, which signed-in `/api/health` lists under `invalid`; `none` when
        no agent is served). `503` when unready. Fixed codes only: no error text, no agent ids,
        no counts.

        When the registry is mounted, `checks.registry` reports its own writer mark.
        A refusal on either store makes this instance unready. A skipped probe reads
        `unchecked`. An instance reads each store at most once every 5 s. The two
        reads share a 3.5 s bound. A caller that comes during a check gets the last answer,
        so readiness holds one request thread at most, through any outage. Liveness is
        `/api/health/live`, which takes no thread and does no database work.
        """
        answer = readiness.answer()
        return JSONResponse(answer.body, answer.status_code)

    # `HEAD`, as uptime checks often send it: the same answer without its body (one operation in
    # the reference, so the two methods never share an operation id).
    app.add_api_route("/api/health/ready", ready, methods=["HEAD"], include_in_schema=False)
