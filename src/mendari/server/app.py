# SPDX-License-Identifier: Apache-2.0
"""HTTP surface: REST decisions, FHIR in/out, CDS Hooks, review queue, audit, evals, dashboard.

v0.1 has no authentication of its own and is meant for synthetic data only. Locally it binds
to localhost; on Vercel it sits behind Vercel Authentication (deployment protection).

`create_app` reads the settings, opens the store, builds the agents (`serving.py`) and mounts
the routes, each from its module: `health_routes.py`, `agent_routes.py`, `decide_routes.py`,
`governance_routes.py`, `audit_routes.py`, `scheduled_routes.py`, `feedback_routes.py`,
`fhir_routes.py`, `written_routes.py` and `pages.py`, with those that were modules already
(`auth.py`, `registry_routes.py`, `store_routes.py`, `hub_routes.py`, `connection_routes.py`,
`backend_services.py`, `smart_routes.py`, `system_routes.py`). The review queue's routes are
mounted here, with `ReviewRequest`. What a request passes before its route is `guard.py`'s,
the headers of every answer `headers.py`'s, an error's answer `errors.py`'s.

The routes are mounted in the order they were in when they were all here, which decides which
one answers a path: a module's routes are a run of that order, and a module with more than one
run mounts each with a function of its own.
"""

from __future__ import annotations

import contextvars
import logging
import math
import os
import threading
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.openapi.utils import get_openapi
from pydantic import BaseModel, Field, field_validator
from starlette.middleware import Middleware

from mendari import __version__, notices, settings
from mendari.alerts import AlertSettings, alert_settings, check_webhook, deliver
from mendari.core import accounts, actions, clock, idempotency, tenancy
from mendari.core import ids as engine_ids
from mendari.core.agent import Agent
from mendari.core.agent_store import AgentStore
from mendari.core.audit import AuditStore
from mendari.core.checkpoint import checkpoint_key
from mendari.core.connections import ConnectionStore
from mendari.core.connections import enabled as connections_enabled
from mendari.core.db import CLIENT_MARGIN_S, READ_BACK_S, WAIT_ROOM_S, time_left
from mendari.core.decision import RECORD_FIRST_S, CallBudget, Decision, QuotaReached
from mendari.core.log.export import LastExported
from mendari.core.log.receipts import Receipts, Signal
from mendari.core.log.runner import LogRunner
from mendari.core.phi import phi_policy, require_protection
from mendari.core.registry import SearchPath
from mendari.core.releases import Releases
from mendari.core.spec import MAX_OUTPUTS
from mendari.core.telemetry import FASTAPI_ARGUMENTS
from mendari.core.turns import Turns
from mendari.core.written import WrittenStore
from mendari.errors import MendariError, NotMigrated, Unavailable, WriterFenced
from mendari.providers import availability, draws, provider_allow_list
from mendari.providers import http as provider_http
from mendari.server import api_docs, evaluation_replay, security_log, sessions, store_tests
from mendari.server.action_routes import add_action_routes
from mendari.server.agent_routes import (
    add_agent_report_routes,
    add_agent_routes,
    add_eval_routes,
    declared_actions,
    evaluation_answer,
    jobs_on_a_model,
)
from mendari.server.asgi import Handled
from mendari.server.audit_routes import add_audit_routes, newest_signed_for
from mendari.server.auth import Auth, add_auth_routes, auth_settings
from mendari.server.backend_services import add_backend_routes, backend_settings
from mendari.server.capacity import ModelWork, most_calls
from mendari.server.cds_clients import CdsOpenMode, cds_clients, cds_sandbox
from mendari.server.connection_routes import add_connection_routes
from mendari.server.cors import Cors
from mendari.server.decide_routes import add_cds_routes, add_decide_routes
from mendari.server.erasures import guard_for
from mendari.server.errors import add_error_handlers, error_response
from mendari.server.feedback_routes import _NOTE, add_feedback_routes
from mendari.server.fhir_replay import FhirDecisions
from mendari.server.fhir_routes import MAX_SEARCH_FORM_BYTES, add_fhir_media_types, add_fhir_routes
from mendari.server.governance_routes import add_governance_routes
from mendari.server.guard import BodyCap, add_guard, body_within_s, give_slot_back
from mendari.server.headers import (
    HSTS,
    SECURITY_HEADERS,
    add_security_headers,
    content_security_policy,
)
from mendari.server.health_routes import add_health_routes, health_details_for
from mendari.server.hub_routes import add_hub_routes
from mendari.server.idempotency import (
    ROUTES,
    Idempotency,
    action_replay,
    approval_replay,
    decision_replay,
    effect_replay,
    hold_replay,
    look_up_first,
    notice_replay,
    outcome_replay,
)
from mendari.server.limits import DailyCap, Limiter, client_ip, limit_settings
from mendari.server.log_routes import LogAnswers, add_log_routes
from mendari.server.origin import OriginCheck, trusted_origins
from mendari.server.pages import (
    DASHBOARD_DIR,
    VENDOR_DIR,
    add_console_pages,
    add_static_pages,
    versioned_page,
)
from mendari.server.readiness import Stop
from mendari.server.scheduled_routes import add_scheduled_routes, chain_broken_for, log_alert_for
from mendari.server.serving import (
    Promoted,
    agent_providers_for,
    kept_connections,
    longest_call,
    longest_wait,
    start_serving,
    unbounded_waits,
)
from mendari.server.shared import (
    DEMO_AGENT,
    NOTICE,
    REGISTRY_PREFIX,
    AgentFilter,
    PendingByAgent,
    TrailRecord,
    acting_as,
    input_reader,
    logged_reads_for,
    mounted_routes,
    principal_of,
    runs_deployment_for,
)
from mendari.server.smart_routes import add_smart_routes
from mendari.server.system_routes import add_system_routes, system_deployment_for
from mendari.server.wal_retry import WalRetry
from mendari.server.written_routes import (
    CriterionGuidance,
    LabelRecorded,
    LabelRequest,
    WrittenCase,
    WrittenRound,
    WrittenText,
    add_written_routes,
)
from mendari.settings import FhirValidation
from mendari.standards.fhir_client import allowed_servers
from mendari.standards.smart import smart_ehrs, smart_settings

# What callers import from here. The names that are another module's are the ones the rest of
# the code and the tests take from this module, as they did when everything was here.
__all__ = [
    "DASHBOARD_DIR",
    "DEMO_AGENT",
    "HSTS",
    "MAX_SEARCH_FORM_BYTES",
    "SECURITY_HEADERS",
    "VENDOR_DIR",
    "CriterionGuidance",
    "LabelRecorded",
    "LabelRequest",
    "ReviewRequest",
    "WrittenCase",
    "WrittenRound",
    "WrittenText",
    "create_app",
    "declared_actions",
    "error_response",
    "mounted_routes",
    "quota_alert",
    "session_cookie_name",
]

# The scheduled jobs' bearer secret (CRON_SECRET, as Vercel Cron sends it): its least length.
CRON_LEAST_CHARS = 16
# The longest a quota's alert holds the decision that reached the quota: one try.
QUOTA_ALERT_TIMEOUT_S = 5.0


class ReviewRequest(BaseModel):
    final_label: str = Field(min_length=1, max_length=200)
    reviewer: str = Field(
        min_length=1,
        max_length=200,
        description="open mode: who reviews, an identifier (no spaces, at most 100 characters); "
        "with sign-in on, the review is recorded for whoever is signed in, whatever this says",
        examples=["sandbox-nurse"],
    )
    note: str | None = Field(
        default=None,
        max_length=2000,
        description=_NOTE,
    )
    deny_actions: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        default=[],
        max_length=actions.MAX_PROPOSED * 4,
        description="ids of this decision's held actions to refuse while confirming its "
        "recommendation: each is denied (`reviewer_denied`), and `human_override` stays what "
        "the label makes it. A held action whose kept arguments cannot be opened here "
        "(`arguments_status: unreadable` or `missing` in the review queue) has to be named here "
        "to confirm the label: nothing denies it unsaid, since its arguments may be opened again. "
        "An id that is no held action of this decision refuses the review (409)",
    )
    texts: dict[str, Literal["release", "withhold"]] = Field(
        default={},
        max_length=MAX_OUTPUTS,
        description="your verdict on each text the agent wrote that this decision holds for a "
        "person (its `outputs` in the review queue), by the output's name: `release` (it may "
        "be sent or filed as written) or `withhold` (it may not). Every held text needs one, "
        "also where the text is not kept here and you read the draft where your own system "
        "shows it; one left out, or a name the decision does not hold, refuses the review "
        "(409). So does `release` for a text that was kept and that nobody can read: erased "
        "before this review, or not opened here (its `text_status` is `erased`, `unreadable` or "
        "`missing`). Withhold it. Leave it out for a decision that holds no text",
        examples=[{"acknowledgement": "release"}],
    )
    release_actions: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        default=[],
        max_length=actions.MAX_PROPOSED * 4,
        description="ids of this decision's held actions to release by name while confirming "
        "its recommendation. Confirming the label releases a held action by itself only when "
        "it came with the agent's answer, its arguments hold no free text and no text of the "
        "decision is withheld. A held action whose arguments can hold free text (`free_text` "
        "in the review queue), one a caller asked for after the decision was made (`source: "
        "request` there: its reviewer may never have been shown it), and every held action "
        "once a text is withheld, is released only when named here, and is denied otherwise "
        "(`not_named`). A held action whose arguments were erased while it waited "
        "(`arguments_status: erased` in the review queue) is never released, since nobody can "
        "read them: leave it out, and confirming the label denies it (`text_erased`). Nor is "
        "one whose arguments cannot be opened here (`unreadable` or `missing`): name it in "
        "`deny_actions`, or put back the PHI key or the PHI mode they were kept under and review "
        "then. An id of such an action, one that is no held action of this decision, or one also "
        "in `deny_actions`, refuses the review (409)",
    )

    @field_validator("texts", mode="before")
    @classmethod
    def _verdicts_by_name(cls, value: Any) -> Any:
        """Anything but a verdict by an output's name is refused whole, in fixed words. A
        caller may send a text where a name or a verdict belongs, and the answer to what a
        field's own type refuses says where in the body it is: for an object, the key sent."""
        if (
            not isinstance(value, dict)
            or len(value) > MAX_OUTPUTS
            or not all(isinstance(name, str) and actions.NAME.match(name) for name in value)
            or not all(verdict in ("release", "withhold") for verdict in value.values())
        ):
            raise ValueError(
                "texts gives each held text a verdict by its output's name: release or withhold"
            )
        return value


def receipt_asker(request: Request) -> str | None:
    """Who asked, for a caller who may fetch a receipt and not read the audit trail: only its own
    decisions' receipts are its. Every scoped credential is one (no scope reaches the trail's
    routes, `scopes.needed`, even one that gives `read` through a FHIR type), as are an EHR
    launch and a CDS client (`receipt` without `read`). None for a caller who may read the trail
    (unscoped, with `read`); "" (which asked for nothing) for one the chain names nobody as."""
    principal = principal_of(request)
    if principal.grant is None and principal.may("read"):
        return None
    return tenancy.requester() or ""


def create_app(
    *,
    db_path: str | Path = "var/mendari.db",
    migrate_url: str | None = None,
    providers: Mapping[str, str] | None = None,
    default_providers: Mapping[str, Mapping[str, str]] | None = None,
    datasets_dir: Path | None = None,
    agents_paths: Sequence[Path | SearchPath] | None = None,
    budget_limits: Mapping[str, int | None] | None = None,
    fhir_validation: FhirValidation | None = None,
) -> FastAPI:
    """`providers` are the deployment's provider settings (`settings.parse_providers`);
    `default_providers` (agent id -> slot -> variant) fill each slot those settings choose
    nothing for, before the agent's own default. An empty database is made at start. A store an
    older release made is opened to read only, whatever `MENDARI_MIGRATE` says: only a step run by
    name migrates one (ADR-0028)."""
    settings.refuse_former_settings()  # a setting under the former name stops startup here
    timezone = clock.zone().key  # an invalid MENDARI_TIMEZONE fails here, at startup
    validation = fhir_validation or settings.fhir_validation()  # likewise
    fhir_servers = sorted(allowed_servers())  # likewise
    # The origins remote providers may be called at (None: no list): a malformed list, or an
    # LLM or agent endpoint the deployment set that it leaves out, fails here, at startup.
    provider_origins = provider_allow_list()
    smart_options = smart_settings()
    # The EHRs whose launches are principals: only a malformed value, or a base off the FHIR
    # allow-list, fails here; every other SMART check refuses a launch, never the server.
    ehrs = smart_ehrs()
    sign_in = auth_settings()  # an invalid sign-in setting fails here, at startup
    backend = backend_settings(sign_in)  # likewise: on, it needs sign-in and a public URL
    trusted = trusted_origins()  # this site's other origins: a malformed one fails here
    # The CDS clients whose own signed tokens are principals (LP-23b): unset, none; anything
    # wrong in the list (or a missing public URL) fails here, at startup, naming the entry.
    cds = cds_clients(signed_in=sign_in is not None, ehrs=ehrs, trusted=trusted)
    # Open mode answers CDS Hooks on this machine only, or from anywhere under the sandbox flag
    # (LP-23c), which fails here on Vercel or with sign-in on.
    cds_open = CdsOpenMode(sandbox=cds_sandbox(signed_in=sign_in is not None))
    phi = phi_policy()  # a bad PHI setting (or a missing key) fails here, at startup
    launch = smart_options is not None  # a launch fetches the patient's record
    # and plaintext where it must not be: never with sign-in, never on the hosted site
    require_protection(phi, sign_in=sign_in is not None, launch=launch)
    retention_days = settings.retention_days()  # likewise
    status_org = settings.status_org()  # likewise
    # The agent registry under this engine (LP-19d): off unless MENDARI_REGISTRY=on.
    registry_on = settings.registry_mounted()  # likewise
    # Organizations' agent stores (LP-20f, ADR-0016): off unless MENDARI_AGENT_STORE=on.
    store_on = settings.agent_store_on()  # likewise
    # Its reviewers' organization (LP-19e): unset, nobody reviews through the web. Checked once
    # the store is open, below.
    review_org = settings.registry_review_org()  # likewise
    # The registry the console finds agents in and adds them from (`server/hub_routes.py`):
    # unset, none; an address that is not https (or this machine's) fails here.
    hub_registry = settings.registry_url()  # likewise
    # Whether organizations set their agents' connections in the console (ADR-0021): on unless
    # MENDARI_AGENT_CONNECTIONS=off.
    connections_on = connections_enabled()  # likewise
    # The organization whose administrators operate the deployment (`MENDARI_OPERATOR_ORG`), and
    # a fresh install's first administrator (`MENDARI_BOOTSTRAP_ADMIN`): a malformed one fails
    # here, and so does a first administrator where no membership could be given.
    operator_org = settings.operator_org()  # likewise
    first_admin = settings.bootstrap_admin()  # likewise
    first_admin_org_name = settings.bootstrap_org_name()  # likewise
    if first_admin is not None and (sign_in is None or sign_in.accounts != "memberships"):
        raise MendariError(
            "MENDARI_BOOTSTRAP_ADMIN names a first administrator, which needs memberships mode "
            "(MENDARI_ACCOUNTS=memberships, with sign-in on): in claims mode your identity "
            "provider's roles say who administers. Turn memberships mode on, or take the "
            "setting out."
        )
    registry_app: FastAPI | None = None  # mounted with the routes, below
    if settings.asked_to_migrate():  # likewise: a value it does not take stops startup here
        store_logger.warning(
            "MENDARI_MIGRATE=on has no effect on an existing store: no server start migrates one. "
            "Run `mendari migrate --db <the database>` by name (docs/operations/upgrades.md), "
            "and take the setting out."
        )
    cron_secret = os.environ.get("CRON_SECRET", "")  # the scheduled jobs' credential
    if cron_secret and (len(cron_secret) < CRON_LEAST_CHARS or cron_secret != cron_secret.strip()):
        # An optional job never stops the server: the jobs stay off, and health says so.
        phi_logger.warning(
            "CRON_SECRET is not used, so the scheduled purge, monitor and checkpoint are off: it "
            "needs at least %d random characters, with no spaces around them (Vercel Cron sends "
            "it as it is stored)",
            CRON_LEAST_CHARS,
        )
        cron_secret = ""
    body_limit = settings.max_body_bytes()  # likewise
    body_s = body_within_s(body_limit)  # likewise: a malformed decision deadline stops it
    deadline_s = settings.decision_deadline_s()  # likewise
    rate_limits = limit_settings(sign_in=sign_in is not None)  # likewise
    org_limits = settings.org_daily_limits()  # likewise
    principal_limit = settings.principal_daily_limit()  # likewise
    session_lifetime = sessions.lifetime()  # likewise
    # The thread pool's size and the work that calls a model at once (ADR-0029): a total over
    # the threads less those kept for the rest, or a share over the total, fails here.
    threads = settings.threads()
    most_work = settings.max_decisions(threads)
    work_share = settings.max_decisions_per_org(most_work, threads)
    # Each pool the remote calls go out through holds one connection for every call the slots
    # admit at once, so that no call waits for one: a wait there is the deployment's (ADR-0029).
    width = settings.provider_draw_width()
    breaker = settings.provider_breaker()
    provider_http.size_pools(most_calls(most_work, threads, width))
    # How many decisions run at once, in all (`MENDARI_DECISIONS_AT_WORK`, 8, or none where the
    # slots are off) and between organizations (`MENDARI_TURNS`, a trial, off): none where both
    # are 0 (`core/turns.py`).
    alone = settings.decisions_at_work(most_work, threads)  # likewise
    pair = settings.turns(alone or most_work, threads)  # likewise
    turns = Turns(alone=alone, pair=pair) if alone or pair else None
    # What a stop gives the work in flight (ADR-0029): `mendari serve` begins it at the signal.
    stop = Stop(settings.drain_s(), turns)  # likewise
    security_log.configure()
    if launch and phi.mode == "off":  # sign-in is off: with it on, `off` never starts
        phi_logger.warning(
            "the EHR launch is on and PHI mode is off: inputs are kept in plaintext, "
            "so use synthetic data only (docs/deploying-with-phi.md)"
        )
    alerts = alert_settings()  # likewise: its format and signing secret
    checkpoint_signer = checkpoint_key()  # likewise: a malformed MENDARI_CHECKPOINT_KEY stops it
    # Likewise a malformed MENDARI_RELEASE_KEY (or its next or previous keys): ADR-0037, section 4.
    release_keys = settings.release_settings()
    # Likewise a malformed MENDARI_LOG_KEY, MENDARI_LOG_NEXT_KEY, MENDARI_LOG_BATCH_MS or
    # MENDARI_LOG_LAG_ALERT_S (ADR-0039).
    log_settings = settings.log_settings()
    if log_settings.archive is not None and (
        not os.environ.get("VERCEL")
        or os.environ.get("VERCEL_ENV") != "production"
        or not cron_secret
    ):
        raise MendariError("the hosted log archive requires Vercel production and CRON_SECRET")
    if registry_on:
        # Check the whole configured key set before startup can make either store.
        settings.registry_log_settings()
    releases = (
        None if release_keys is None else Releases(release_keys, issuer=settings.release_issuer())
    )
    if org_limits and alerts is not None:
        check_webhook(alerts.webhook)  # likewise: a quota's alert must be able to leave
    memberships = sign_in is not None and sign_in.accounts == "memberships"
    store = AuditStore(db_path, migrate_url=migrate_url, phi=phi)
    watch_store(store)  # what its open did, and the fence when it meets one
    store.ready_to_keep()  # never `off` on a protected database, nor a retired PHI key
    if store_on:
        # The store needs memberships mode, and what it rests on, checked by running it: a
        # missing one stops the server here, before any route is mounted (LP-20f).
        from mendari.core.agent_store import prerequisites

        mode = "open" if sign_in is None else sign_in.accounts
        unmet = prerequisites(mode)
        if unmet:
            raise MendariError(
                "MENDARI_AGENT_STORE is on, but the agent store cannot open: " + "; ".join(unmet)
            )
    if review_org is not None:
        # An optional feature never stops the server (as CRON_SECRET above): reviewing stays
        # off, and the log says why.
        why_not = (
            "MENDARI_REGISTRY is not on"
            if not registry_on
            else "reviewers are memberships (MENDARI_ACCOUNTS=memberships with sign-in on)"
            if not memberships
            else f"no organization {review_org!r} has a record (mendari access org create)"
            if store.organization(review_org) is None
            else None
        )
        if why_not is not None:
            phi_logger.warning(
                "MENDARI_REGISTRY_REVIEW_ORG is not used, so nobody reviews the agent registry "
                "through the web (the operator's `mendari registry` commands still do): %s",
                why_not,
            )
            review_org = None
        else:
            # Said at every start: a membership that held the role before this organization
            # was named (the operator's command gives any role anywhere) reviews from now.
            holding = sum(
                accounts.REGISTRY_REVIEWER in member["roles"]
                for member in store.memberships(org=review_org)
            )
            phi_logger.info(
                "the agent registry's reviewers are the %d member(s) of %r holding %s",
                holding,
                review_org,
                accounts.REGISTRY_REVIEWER,
            )
    acknowledgement = notices.mode()  # read once; a bad value fails at startup
    acknowledged: set[str] = set()  # chain ids found acknowledged: an acknowledgement stays
    # Each organization's connections for its agents (ADR-0021, `core/connections.py`), read
    # for each decision and kept a few seconds on this instance, as holds are: one set or
    # cleared here takes effect at once, one set on another instance within HOLD_SECONDS.
    connection_store = ConnectionStore(store)
    forget_connections, connection_for = kept_connections(
        connection_store, connections_on=connections_on
    )

    auth = Auth(
        sign_in,
        store,
        tokens=backend is not None,
        lifetime=session_lifetime,
        ehrs=ehrs if smart_options is not None else None,
        cds=cds,
        cds_open=cds_open,
        registry=registry_on,
        review_org=review_org,
        agent_store=store_on,
        operator_org=operator_org,
        first_admin=first_admin,
        # Its record's name when the setting makes it: as given, else the public address's host.
        first_admin_org_name=first_admin_org_name
        or (urlsplit(sign_in.public_url).hostname if sign_in and sign_in.public_url else None),
    )
    if first_admin is not None:
        if store.first_admin() is not None:
            phi_logger.info(
                "MENDARI_BOOTSTRAP_ADMIN is ignored: this database's first administrator was made "
                "at their first sign-in, once. The setting can be taken out."
            )
        elif operator_org is None:
            phi_logger.warning(
                "MENDARI_BOOTSTRAP_ADMIN is set without MENDARI_OPERATOR_ORG: the first "
                "administrator will administer `default`, and nobody will see the deployment's "
                "checks in the console"
            )
    cds_origins = frozenset() if cds is None else cds.origins  # what CORS serves (LP-23c)
    origins = OriginCheck(
        open_mode=not auth.enabled, trusted=trusted, cds_origins=cds_origins, registry=registry_on
    )
    limiter = Limiter(store, rate_limits)
    # The process's slots for work that calls a model (`server/capacity.py`): where organizations
    # are records, more than one of them shares the slots from the start.
    model_work = ModelWork(
        most_work,
        per_org=work_share,
        several=memberships and work_share is not None and len(store.organizations()) > 1,
    )
    # The daily cap per principal (MENDARI_PRINCIPAL_DAILY_LIMIT): sign-in only.
    cap = DailyCap(store, principal_limit) if principal_limit is not None and auth.enabled else None
    if principal_limit is not None and cap is None:
        quota_logger.warning("MENDARI_PRINCIPAL_DAILY_LIMIT is ignored in open mode: no principals")
    for provider_type, limit in (budget_limits or {}).items():
        # Evaluations share the deployment's budget with live decisions (LP-21h): one
        # organization's evaluation quota as large spends every organization's day.
        quota = org_limits.get(f"eval_{provider_type}")
        if limit is not None and quota is not None and quota >= limit:
            quota_logger.warning(
                "eval_%s=%d in MENDARI_ORG_DAILY_LIMITS is not below the deployment's daily %s "
                "budget (%d): one organization's evaluations can use it all, and live decisions "
                "then go to people until midnight",
                provider_type,
                quota,
                provider_type,
                limit,
            )
    budget = (
        CallBudget(
            store,
            budget_limits or {},
            org_limits=org_limits,
            on_quota_reached=quota_alert(alerts, store),
        )
        if budget_limits or org_limits
        else None
    )
    # Every served agent, found and built once, here, and never in a request
    # (`server/serving.py`).
    draw_pool = (
        draws.Dispatcher(most_work or threads, status_org=status_org) if width == 2 else None
    )
    serving = start_serving(
        store=store,
        agents_paths=agents_paths,
        providers=providers,
        default_providers=default_providers,
        datasets_dir=datasets_dir,
        sign_in=sign_in,
        ehrs=ehrs,
        cds=cds,
        phi=phi,
        budget=budget,
        validation=validation,
        deadline_s=deadline_s,
        connection_for=connection_for,
        draw_pool=draw_pool,
        circuits=availability.CircuitTable() if breaker else None,
        status_org=status_org,
    )
    agents, served_here = serving.agents, serving.served_here
    agent_or_404, decision_for = serving.agent_or_404, serving.decision_for
    variants_for, question_labels = serving.variants_for, serving.question_labels
    promoted_source, forget_promoted = serving.promoted_source, serving.forget_promoted
    site_maps, declarations = serving.site_maps, serving.declarations
    recall_watch, not_taken = serving.recall_watch, serving.not_taken
    logged_reads = logged_reads_for(phi)

    default_agent = DEMO_AGENT if DEMO_AGENT in agents else next(iter(sorted(agents)), None)
    # The log's integrator on a thread of the server's (ADR-0039, point 4): started with the app
    # where a key signs and a process outlives its requests (not on Vercel, whose scheduled job
    # integrates instead), stopped when the drain begins and with the app. The signal it tells
    # when a turn signed a head is what an answer that waits for its receipt (`Prefer: wait`)
    # waits for: no request integrates anything itself.
    log_signal = Signal()
    # The newest head the site's jobs exported (`backups/log/`), as the export's route last
    # verified it: the integrator holds the log to it (ADR-0039, point 4).
    last_exported = LastExported()
    log_runner = LogRunner(
        store,
        log_settings,
        exported=last_exported,
        signal=log_signal,
        alert=log_alert_for(alerts, store),
        stopping=lambda: stop.stopping,
    )
    runs_log = log_settings.key is not None and not os.environ.get("VERCEL")
    # On SQLite, the truncation of the write-ahead log an erasure could not complete (a reader's
    # snapshot held it), tried again on a thread of the server's, never waiting for anyone
    # (`server/wal_retry.py`); Postgres keeps its own log.
    wal_retry = WalRetry(store) if store._db.kind == "sqlite" else None
    # Where the store is in a recovery journal (ADR-0042): whether a restore brought back what
    # was erased, asked before anything is served. None without one.
    erasures = guard_for(store)
    if erasures is not None:
        serving.readiness.watch_erasures(erasures)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if runs_log:
            log_runner.start()
        if wal_retry is not None:
            wal_retry.start()
        if erasures is not None:
            erasures.start()
        try:
            # A mounted FastAPI app has no lifespan of its own.
            if registry_app is not None:
                registry_app.state.registry_log.start()
            yield
        finally:
            if draw_pool is not None:
                draw_pool.close()
            if registry_app is not None:
                registry_app.state.registry_log.stop()
            log_runner.stop()
            if wal_retry is not None:
                wal_retry.stop()
            if erasures is not None:
                erasures.stop()

    app = FastAPI(
        lifespan=lifespan,
        title="Mendari",
        version=__version__,
        summary="Run, review, audit and evaluate healthcare decisions.",
        description=api_docs.description(
            sign_in=auth.enabled,
            default_agent=default_agent,
            token_url=None if backend is None else backend.token_url,
            rate_limits=(
                {name: str(rate) for name, rate in rate_limits.rates.items()}
                if limiter.mode == "on"
                else None
            ),
        ),
        openapi_tags=api_docs.TAGS,
        # FastAPI's own pages load Swagger UI and ReDoc from a CDN, unpinned, into this origin.
        # Mendari serves its reference from vendored files instead (/docs/reference).
        docs_url=None,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
        # FastAPI's own telemetry off: its spans carry the raw path and query, its log records
        # an exception's message. The request's span is Mendari's (`server/security_log.py`).
        **FASTAPI_ARGUMENTS,
    )
    app.state.provider_settings_not_taken = not_taken  # `mendari serve --provider`
    # The log as callers read it (ADR-0039, `server/log_routes.py`), and the signal its
    # integrator's thread tells when a turn signed a head (phase 2b-2's seam): an answer that
    # waits for its receipt (`Prefer: wait`) waits for that, and integrates nothing itself.
    receipts = Receipts(store)
    receipts.prime()  # the log's name, read once: no answer's pending receipt reads it again
    app.state.log_signal = log_signal
    app.state.log_runner = log_runner
    app.state.wal_retry = wal_retry  # None on Postgres
    app.state.erasures = erasures  # None without a recovery journal
    # A wait ends in a full receipt only where this process's runner signs heads and is not
    # stopping: elsewhere the pending receipt is answered at once, as RFC 7240 allows.
    log_answers = LogAnswers(
        receipts,
        log_signal,
        waits=lambda: runs_log and log_runner.running and not stop.stopping,
        give_back=lambda request: give_slot_back(request, model_work),
    )
    app.state.recall_watch = recall_watch  # read by tests and the readiness of recalls
    app.state.model_work = model_work  # the slots for work that calls a model, held now
    app.state.turns = turns  # None unless either setting is set
    app.state.stop = stop  # begun by the server's handler of the stop signal (`mendari serve`)
    # The longest one remote call an agent here may make (each held to the decision's deadline),
    # and the longest one wait on the database a decision may have under way: a stop leaves each
    # the time it began with, so the drain is to cover both (ADR-0029, `mendari serve`).
    app.state.longest_call = longest_call(serving.built, store=store_on, deadline_s=deadline_s)
    app.state.longest_wait = longest_wait(store._db.bounds, store._db.kind)
    # The waits a decision may have under way whose bound is off: no drain covers them.
    app.state.unbounded_waits = unbounded_waits(store._db.bounds, store._db.kind)

    def limit_class(method: str, path: str) -> str | None:
        return limiter.classify(method, path, auth.permission(method, path))

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            generated = get_openapi(
                title=app.title,
                version=app.version,
                summary=app.summary,
                description=app.description,
                routes=app.routes,
                tags=app.openapi_tags,
            )
            app.openapi_schema = api_docs.document(
                generated,
                agents=agents,
                default_agent=default_agent,
                permission_for=auth.permission if auth.enabled else None,
                token_url=None if backend is None else backend.token_url,
                limit_for=limit_class if limiter.mode == "on" else None,
                session_cookie=session_cookie_name(),
                launch_cookie=session_cookie_name(sessions.SMART),
            )
            if registry_app is not None:  # mounted below; its routes are described here
                api_docs.mounted(
                    app.openapi_schema,
                    registry_app.openapi(),
                    prefix=REGISTRY_PREFIX.rstrip("/"),
                )
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]

    # The routes, in the order they have always been mounted in, which decides which one
    # answers a path: each call below mounts one module's run of that order.
    runs_deployment = runs_deployment_for(auth)
    health_details = health_details_for(
        auth,
        store,
        registry_on=registry_on,
        agents=agents,
        health_invalid=serving.health_invalid,
        health_agent_warnings=serving.health_agent_warnings,
        timezone=timezone,
        validation=validation,
        fhir_servers=fhir_servers,
        provider_origins=provider_origins,
        recall_watch=recall_watch,
        smart_options=smart_options,
        backend=backend,
        ehrs=ehrs,
        cds=cds,
        site_maps=site_maps,
        declarations=declarations,
        phi=phi,
        retention_days=retention_days,
        cron_secret=cron_secret,
        checkpoint_signer=checkpoint_signer,
        health_providers=serving.health_providers,
        health_without_model=serving.health_without_model,
        skipped_settings=serving.skipped_settings,
        unused_settings=serving.unused_settings,
        budget_limits=budget_limits,
        limiter=limiter,
        acknowledgement=acknowledgement,
        session_lifetime=session_lifetime,
        cap=cap,
        org_limits=org_limits,
        log_settings=log_settings,
    )
    add_health_routes(app, auth, health_details=health_details, readiness=serving.readiness)
    add_agent_routes(
        app,
        store,
        served_here=served_here,
        agent_or_404=agent_or_404,
        decision_for=decision_for,
        local_datasets=serving.local_datasets,
        dataset_for=serving.dataset_for,
        acknowledgement=acknowledgement,
        acknowledged=acknowledged,
    )
    add_decide_routes(
        app,
        agent_or_404=agent_or_404,
        decision_for=decision_for,
        store=store,
        releases=releases,
        log=log_answers,
    )

    def archive_binding(org: str) -> dict[str, Any] | None:
        if log_settings.archive is None:
            return None
        from mendari.core.log.archive_session import binding

        return binding(store, log_settings.archive, org)

    add_log_routes(
        app,
        receipts,
        asker=receipt_asker,
        archive_binding=archive_binding if auth.enabled else None,
    )
    add_action_routes(app, store, decision_for=decision_for, releases=releases)
    add_agent_report_routes(
        app,
        auth,
        store,
        agent_or_404=agent_or_404,
        decision_for=decision_for,
        health_providers=serving.health_providers,
        running_models=serving.running_models,
        recall_watch=recall_watch,
        runs_deployment=runs_deployment,
        sign_in=sign_in,
        phi=phi,
        retention_days=retention_days,
        cron_secret=cron_secret,
        session_lifetime=session_lifetime,
        checkpoint_signer=checkpoint_signer,
        alerts=alerts,
        provider_origins=provider_origins,
    )
    add_governance_routes(
        app,
        auth,
        store,
        agents=agents,
        agent_or_404=agent_or_404,
        promoted_here=serving.promoted_here,
        forget_holds=serving.forget_holds,
    )
    add_eval_routes(
        app,
        store,
        decision_for=decision_for,
        dataset_for=serving.dataset_for,
        budget=budget,
        deadline_s=deadline_s,
        connection_for=connection_for,
        connections=connection_store if connections_on else None,
        jobs_served=jobs_on_a_model(store_on=store_on, org_limits=org_limits),
    )

    # The review queue and its resolution, mounted here: `ReviewRequest` is this module's
    # (the API reference names its schema by its module where the registry's own is served).

    @app.get(
        "/api/review/summary",
        tags=["Review and feedback"],
        summary="Pending review counts by agent",
        responses={200: {"model": list[PendingByAgent]}},
    )
    def review_summary() -> list[dict[str, Any]]:
        """Pending and urgent review counts across every agent in this organization (aggregate
        counts only, no inputs or PHI)."""
        return store.pending_by_agent()

    @app.get(
        "/api/review",
        tags=["Review and feedback"],
        summary="The review queue",
        responses={200: {"model": list[TrailRecord]}},
    )
    def review_queue(
        request: Request, agent_id: AgentFilter = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Decisions waiting for a human (`HUMAN_REVIEW`, `ABSTAIN`), most urgent first. One
        that holds text the agent wrote has `outputs`: each text's `name`, its `state` (`held`)
        and, for whoever may read inputs, its `text` (`text_status` says why there is none:
        `sealed`, `erased`, or `not_kept` where the input is not kept; `unreadable` where it was
        kept and this deployment cannot open it, its PHI key or mode gone or its note damaged;
        `missing` where its note is gone with no erasure). One with proposed
        actions has `actions`, each as it stands, with `free_text` when its arguments can hold
        free text and `source`: `answer` when it came with the agent's answer, `request` when
        a caller asked for it afterwards. A review releases those two kinds only by name, and
        never one whose `arguments_status` is `erased`, `unreadable` or `missing`: nobody can
        read what it would do. Nor does one release a text that stands so. A decision whose kept
        input this deployment cannot open is listed all the same, its input withheld and
        `input_status` `unreadable`."""
        limit = min(max(limit, 0), 500)  # never negative: SQLite reads LIMIT -1 as no limit
        queue = store.pending_reviews(
            agent_id, limit=limit, reader=input_reader(request), followers=True
        )
        logged_reads(request, queue)
        return queue

    @app.post(
        "/api/review/{decision_id}",
        tags=["Review and feedback"],
        summary="Resolve a review",
    )
    def resolve(decision_id: str, request: ReviewRequest, http: Request) -> dict[str, Any]:
        """Record a reviewer's final label for a decision in the queue: one of the labels of the
        decision's question. A note is kept apart from the audit chain; the answer repeats it.

        A decision that holds text the agent wrote (its `outputs` in the queue) needs your
        verdict on each, in `texts`: **`release` or `withhold`**. A review that leaves one out
        is refused, and so is one that releases a text that was kept and that nobody can read:
        erased before the review, or not opened here (`unreadable` or `missing` in the queue).
        Withhold it. The answer lists each under `outputs`, when there were any.

        The decision's held actions are resolved with it: **confirming the recommendation
        releases them, overriding it denies them**, and `deny_actions` refuses some of them
        while confirming the label. **Free text is released by name**, and so is what a
        reviewer may not have been shown: a held action whose arguments can hold free text
        (`free_text` in the queue), one a caller asked for after the decision was made
        (`source: request` in the queue), and every held action once a text is withheld, is
        released only when `release_actions` names it, and is denied otherwise (`not_named`).
        **What was erased is never released**: a held action whose arguments were erased while
        it waited is denied when you confirm the label (`text_erased`), and a review that names
        it in `release_actions` is refused. **What cannot be opened here is neither released
        nor denied unsaid** (`unreadable` or `missing` in the queue): put back the PHI key or
        the PHI mode it was kept under and review then, or name the action in `deny_actions`; a
        review that confirms the label and does neither is refused.
        The answer lists each under `actions`, when there were any. A release is final."""
        return store.resolve_review(
            decision_id,
            final_label=request.final_label,
            reviewer=acting_as(http, request.reviewer) or "",
            note=request.note,
            labels=question_labels,
            deny_actions=request.deny_actions,
            texts=request.texts,
            release_actions=request.release_actions,
        )

    newest_signed = newest_signed_for(store, checkpoint_signer)
    # The newest signed statement, reused on one instance for CHECKPOINT_SECONDS (the route that
    # publishes it is public); the scheduled checkpoint clears it when it signs.
    published: dict[str, Any] = {"at": -math.inf, "statement": None}
    add_audit_routes(
        app,
        auth,
        store,
        checkpoint_signer=checkpoint_signer,
        newest_signed=newest_signed,
        published=published,
        store_lock=serving.store_lock,
        runs_deployment=runs_deployment,
        logged_reads=logged_reads,
    )
    chain_broken = chain_broken_for(alerts, store)
    add_scheduled_routes(
        app,
        store,
        cron_secret=cron_secret,
        retention_days=retention_days,
        status_org=status_org,
        checkpoint_signer=checkpoint_signer,
        published=published,
        chain_broken=chain_broken,
        alerts=alerts,
        agents=agents,
        health_providers=serving.health_providers,
        running_models=serving.running_models,
        log_settings=log_settings,
        last_exported=last_exported,
    )
    add_feedback_routes(
        app,
        store,
        agent_or_404=agent_or_404,
        question_labels=question_labels,
        logged_reads=logged_reads,
        phi=phi,
    )
    keys = store.idempotency
    key_secret = idempotency.derived_key(phi.hash_key)
    # A decision's lease: its deadline, its record's first try, its read back and the client's
    # margin (ADR-0037, section 2, point 5). Evaluations bound the entire run separately.
    decision_lease_s = deadline_s + RECORD_FIRST_S + READ_BACK_S + CLIENT_MARGIN_S
    fhir_decisions = FhirDecisions(
        store,
        serving.installed_by_digest,
        site_maps,
        connection_store if connections_on else None,
        receipts,
        deadline_s,
    )
    add_cds_routes(
        app,
        store,
        fhir=fhir_decisions,
        secret=key_secret,
        lease_s=decision_lease_s,
        served_here=served_here,
        decision_for=decision_for,
        cds=cds,
        declarations=declarations,
        limiter=limiter,
        cap=cap,
        ehrs=ehrs,
        smart_options=smart_options,
    )
    add_fhir_routes(
        app,
        auth,
        store,
        agents=agents,
        agent_or_404=agent_or_404,
        decision_for=decision_for,
        backend=backend,
        terms=serving.terms,
    )

    # -- dashboard ---------------------------------------------------------------------------

    page = versioned_page("index.html")
    # The API reference: Swagger UI from vendored files, which needs no inline style.
    reference = versioned_page("docs/reference.html")
    reference_csp = content_security_policy(reference, inline_styles=False)

    # Idempotency keys (ADR-0037, section 2): innermost of all, inside the body's cap (whose
    # limits its read of a keyed request's body meets) and inside the guard (which has signed the
    # caller in, and looked the key up before the model's slot and the limits).
    decision_routes = {
        f"{method} {path}"
        for (method, path), route in ROUTES.items()
        if route.policy == "keyed" and route.result_kind == "decision"
    }
    leases = dict.fromkeys(decision_routes, decision_lease_s)
    leases[f"POST {evaluation_replay.PATH}"] = evaluation_replay.LEASE_S
    leases[f"POST {store_tests.PATH}"] = evaluation_replay.LEASE_S
    app.add_middleware(
        Idempotency,
        keys=keys,
        secret=key_secret,
        accepted=store.replay_accepted,
        fhir=fhir_decisions,
        replays={
            "evaluation": lambda row: evaluation_answer(store, row),
            "decision": decision_replay(
                store, NOTICE, tokens=releases is not None, receipts=receipts
            ),
            "action": action_replay(store, NOTICE, tokens=releases is not None),
            "outcome": outcome_replay(store),
            "review": lambda row: store.replay_review(row.ids, row.org),
            "feedback": lambda row: store.replay_feedback(row.ids, row.org),
            "erase": lambda row: store.replay_erasure(row.ids, row.org),
            "grade": WrittenStore(store).replay_grade,
            "notice": notice_replay(store),
            "create_api_key": store.replay_api_key,
            "rotate_api_key": store.replay_api_key,
            "create_invitation": lambda row: store.replay_invitation(row, auth.review_org),
            "handle_access_request": lambda row: store.replay_access_handled(row, auth.review_org),
            "set_membership_roles": lambda row: store.replay_roles(row, auth.review_org),
            "register_client": lambda row: store.replay_client(
                row, None if backend is None else backend.token_url
            ),
            "replace_client_keys": lambda row: store.replay_client(row, None),
            "clear_connection": lambda row: store.replay_removal(
                row.ids, row.org, "agent_connection.cleared"
            ),
            "revoke_api_key": lambda row: store.replay_removal(row.ids, row.org, "key.revoked"),
            "revoke_invitation": lambda row: store.replay_removal(
                row.ids, row.org, "invitation.revoked"
            ),
            "revoke_client": lambda row: store.replay_removal(row.ids, row.org, "client.revoked"),
            "remove_membership": lambda row: store.replay_removal(
                row.ids, row.org, "membership.removed"
            ),
            "approval": approval_replay(store, "governance.approved", "governance"),
            "revoke_approval": approval_replay(store, "governance.revoked", "governance"),
            "registry_approval": approval_replay(
                store, "registry_agent.approved", "registry_approval"
            ),
            "revoke_registry_approval": approval_replay(
                store, "registry_agent.revoked", "registry_approval"
            ),
            "hold": hold_replay(store, lifted=False),
            "lift": hold_replay(store, lifted=True),
            "start": effect_replay(store, actions.STARTED),
            "receipt": effect_replay(store, actions.EFFECTED),
        },
        lease_s=lambda name: leases.get(name, 60.0),
        ids=lambda kind: (str(engine_ids.uuid4()),) if kind in ("decision", "evaluation") else (),
        routes=lambda: app.router.routes,
    )
    # Innermost, so the route reads through it directly: Starlette's `@app.middleware("http")`
    # would wrap the 413 it raises mid-body in an exception group, which FastAPI answers with a
    # 400. The engine's own middleware is plain ASGI (`server/asgi.py`); the registry's is not.
    app.add_middleware(
        BodyCap,
        limit=body_limit,
        within_s=body_s,
        counted_within=(REGISTRY_PREFIX,) if registry_on else (),
    )
    add_fhir_media_types(app)  # inside the guard, so sign-in answers first
    add_guard(
        app,
        auth,
        store,
        origins=origins,
        limiter=limiter,
        cap=cap,
        acknowledgement=acknowledgement,
        acknowledged=acknowledged,
        work=model_work,
        threads=threads,
        turns=turns,
        keyed=partial(look_up_first, keys, key_secret, auth=auth),
    )

    # Outside the guard, whose sign-in reads the store: while a restore's erasures wait, nothing
    # but `server/erasures.py` `OPEN` is answered.
    if erasures is not None:
        app.add_middleware(Handled, handle=erasures.handle)

    # Outside the guard, so a registered origin's preflight is answered before it and its
    # refusals carry CORS too; inside the security headers and the request log (LP-23c).
    app.add_middleware(Cors, origins=cds_origins)

    csp = content_security_policy(page)
    # The handlers for errors (`server/errors.py`): here, where `csp` is known, which the
    # answer to an unexpected error sets itself.
    add_error_handlers(app, csp=csp)
    # The mounted registry's own headers, for what the engine answers under it. Imported here
    # only, as below: `mendari.hub.registry` imports this module.
    registry_headers: Mapping[str, str] | None = None
    if registry_on:
        from mendari.hub.registry import REGISTRY_HEADERS

        registry_headers = REGISTRY_HEADERS
    add_security_headers(app, csp=csp, registry_headers=registry_headers)

    # Outermost: every request gets its id first and its access line last, refusals included
    # (server/security_log.py). The routes are read per request: some are added below.
    app.add_middleware(
        security_log.RequestLog,
        routes=lambda: app.router.routes,
        ip_of=client_ip,
        open_mode=not auth.enabled,
        phi_mode=phi.mode,
        on_vercel=bool(os.environ.get("VERCEL")),
        also_logged=(REGISTRY_PREFIX,) if registry_on else (),
    )

    add_auth_routes(app, auth)
    if registry_on:
        # Imported here only: `mendari.hub.registry` imports this module.
        from mendari.hub.registry import RegistryStore, create_registry_app
        from mendari.server.registry_routes import add_registry_review_routes, add_registry_routes

        # One store, on the engine's database, for the mounted registry and the people's
        # routes. The mounted registry is public to the guard and checks its own publisher
        # tokens; it holds no shared secret (LP-19g).
        registry_store = RegistryStore(db_path, migrate_url=migrate_url)
        watch_store(registry_store)
        serving.readiness.mount_registry(registry_store.ping, lambda: registry_store.writes_refused)
        registry_app = create_registry_app(store=registry_store)
        app.state.registry_log = registry_app.state.registry_log
        # The engine's body limit, innermost in the registry too (as above, and for the same
        # reason): the registry's own routes read through it directly. A declared length over
        # the limit never gets this far.
        registry_app.user_middleware.append(Middleware(BodyCap, limit=body_limit, within_s=body_s))
        app.mount(REGISTRY_PREFIX.rstrip("/"), registry_app, name="registry")
        app.state.registry_store = registry_store  # closed by whoever closes the app (tests)
        if auth.enabled:  # the people's routes need someone signed in
            add_registry_routes(app, auth, registry_store)
            if review_org is not None:  # memberships mode, and the organization has a record
                add_registry_review_routes(app, auth, registry_store, review_org)

    if store_on:
        # An organization's agent store (LP-20f): its authors' routes. A namespace an
        # organization holds by an approved registry claim is its too.
        from mendari.server.store_routes import add_store_routes, held_retry_s

        def claimed_namespace(org: str, namespace: str) -> bool:
            if not registry_on:
                return False
            claims = app.state.registry_store.claims(org=org, namespace=namespace)
            return any(claim["status"] == "approved" for claim in claims)

        from mendari.evals import _job_steps
        from mendari.evals.store_jobs import SLICE_REQUEST_S, JobStore

        leases[f"POST {_job_steps.PATH}"] = (
            SLICE_REQUEST_S + RECORD_FIRST_S + READ_BACK_S + CLIENT_MARGIN_S
        )

        agent_store = AgentStore(store)
        app.state.agent_store = agent_store

        def job_decision(agent: Agent, variants: Mapping[str, str]) -> Decision:
            """A store job's Decision: the deployment's choice for the agent, then the job's,
            each decision under the deadline and the evaluation quotas (LP-20g)."""
            return Decision(
                agent,
                providers={**variants_for(agent)[0], **variants},
                budget=None if budget is None else budget.for_evaluation(),
                deadline_s=deadline_s,
                origin_cap=False,  # an evaluation measures the agent's own policy
                connection_source=connection_for,  # the service that answers here (ADR-0021)
            )

        store_jobs = JobStore(agent_store, served=lambda: agents, decision_for=job_decision)

        def promoted_versions(org: str) -> Promoted:
            """`org`'s promoted versions, each loaded on its own: one that no longer loads (an
            engine upgrade, a file gone, a covered file that holds a NUL byte: ADR-0034) is left
            out and logged with why, never the request's failure. Those left out are read with
            those served (`left_out_of`): the System view names its organization's."""
            served: dict[str, tuple[Agent, str, bool]] = {}
            left_out: list[str] = []
            for agent_id, (digest, promotion, automate) in agent_store.promoted(org).items():
                try:
                    served[agent_id] = (agent_store.load(org, digest), promotion, automate)
                except Unavailable:
                    raise
                except MendariError as error:  # its words name no folder (`without_folder`)
                    providers_logger.warning(
                        "promoted store version %s of %s (%s) is not served: %r",
                        digest,
                        org,
                        agent_id,
                        str(error),
                    )
                    left_out.append(agent_id)
            return Promoted(served, tuple(sorted(left_out)))

        promoted_source.append(promoted_versions)
        add_store_routes(
            app,
            auth,
            agent_store,
            served=lambda: agents,
            claimed=claimed_namespace,
            deadline_s=deadline_s,
            test_budget=None if budget is None else budget.for_evaluation(),
            jobs=store_jobs,
            limits=lambda: org_limits,
            on_promotion=forget_promoted,
            held_wait_s=held_retry_s(rate_limits.rates["store"]),
        )
    # Finding an agent in the deployment's registry and adding it to an organization's store
    # (`server/hub_routes.py`): `GET /api/hub` always; the rest where a registry is named.
    kept_store: AgentStore | None = getattr(app.state, "agent_store", None)
    add_hub_routes(
        app,
        auth,
        registry=hub_registry,
        served=lambda: agents,
        served_here=served_here,
        store=kept_store,
    )
    agent_providers = agent_providers_for(
        serving, kept_store, deadline_s=deadline_s, connection_for=connection_for
    )
    add_connection_routes(
        app,
        auth,
        connection_store,
        enabled=connections_on,
        agents=lambda org: sorted(served_here()),
        providers=agent_providers,
        changed=forget_connections,
    )
    if backend is not None:
        add_backend_routes(app, backend, store, limiter if limiter.on else None)
    add_smart_routes(
        app,
        settings=smart_options,
        store=store,
        agents=agents,
        agent_or_404=agent_or_404,
        decision_for=decision_for,
        default_agent=default_agent,
        auth=auth,
        lifetime=session_lifetime,
        site_codes=site_maps,
        declarations=declarations,
        log=log_answers,
    )

    # The System routes (`server/system_routes.py`): the deployment's readiness as checks, and
    # its operator's actions. Mounted in every mode: `operate` says who reaches them.
    system_deployment = system_deployment_for(
        auth,
        store,
        release_key=None if releases is None else releases.key_id,
        health_details=health_details,
        readiness=serving.readiness,
        newest_signed=newest_signed,
        served_here=served_here,
        not_served=serving.left_out_of,
        recall_watch=recall_watch,
        kept_store=kept_store,
        sign_in=sign_in,
        operator_org=operator_org,
        first_admin=first_admin,
        cron_secret=cron_secret,
        alerts=alerts,
    )
    add_system_routes(
        app,
        auth,
        store,
        deployment=system_deployment,
        alerts=alerts,
        ehrs=ehrs,
        chain_broken=chain_broken,
        status_org=status_org,
    )

    add_console_pages(app, auth, page=page, reference=reference, reference_csp=reference_csp)

    # Written output (ADR-0025): a grader's routes and the rounds' reports. Memberships mode
    # (graders are members holding `labeller`) under PHI mode `encrypt` (a round's texts are
    # sealed under the PHI key; `hash` keeps none, and sign-in never runs `off`).
    if auth.memberships and phi.mode == "encrypt":
        add_written_routes(app, auth, WrittenStore(store))
    # The status page, the developer landing and the dashboard's files, last: the landing
    # lists every route.
    add_static_pages(app, auth, smart_options=smart_options, backend=backend, agents=agents)
    return app


quota_logger = logging.getLogger("mendari.limits")
phi_logger = logging.getLogger("mendari.phi")
providers_logger = logging.getLogger("mendari.providers")
store_logger = logging.getLogger("mendari.store")


def watch_store(store: AuditStore | Any) -> None:
    """Say what opening a store found (ADR-0028): an older schema left as it was, which this server
    reads and does not write to (`store.not_migrated`, and a warning that says the step), in the
    security log; and say the fence the first time the database refuses this server's writes
    (`writer.fenced`)."""
    name = store.store_name
    refused = store.writes_refused
    if isinstance(refused, NotMigrated):
        security_log.event("store.not_migrated", outcome="error", reason=f"{name}/{refused.found}")
        store_logger.warning("%s", refused)

    def fenced(error: WriterFenced) -> None:
        security_log.event("writer.fenced", outcome="error", reason=name)
        store_logger.error("%s", error)

    store.on_fenced(fenced)


def quota_alert(alerts: AlertSettings | None, store: AuditStore) -> QuotaReached:
    """What happens when an organization reaches a daily quota (once a day, whichever instance
    counts that call; again only where that call's count was given back and the quota reached
    again, `CallBudget`): a `quota.reached` line in the security log (the limit as its
    `count`) and, with `MENDARI_ALERT_WEBHOOK`, one alert (`mendari.alerts`) with the
    organization, the metric and the limit (no case data), recorded. One try on the decision's
    path (its timeout QUOTA_ALERT_TIMEOUT_S); one that fails stays `pending` for `retry_due`
    (the monitor's schedule, LP-21f). Never fails the decision: a webhook that is down delays
    the alert, not the request.

    Where the call's waits have a time of their own to end by (`db.time_left`: a job's slice,
    whose claim covers its time, or a stop's drain), the call waits for the post no longer than
    that, less a first try of a wait (`db.WAIT_ROOM_S`), which the call's own waits after it keep
    (re-check 8, R8-1: an alert that took what was left of a slice's time left the next count of
    its case a millisecond): the post goes on, on a thread of its own, and is recorded when it
    ends (re-check 7, R7-1: a webhook that said nothing held a slice past what its time left,
    and its name's lookup is bounded by nothing of the post's own)."""

    def alert(org: str, metric: str, limit: int) -> None:
        security_log.event("quota.reached", outcome="limited", reason=metric, org=org, count=limit)
        if alerts is None:
            return
        then = (
            "evaluations make no more of these calls"
            if metric.startswith("eval_")
            else "decisions fall back to human review"
        )
        message = f"daily {metric} quota of {limit} reached; until midnight, {then}"

        def post() -> None:
            deliver(
                alerts,
                event="quota.reached",
                org=org,
                alerts=[{"severity": "warning", "kind": "quota_reached", "message": message}],
                lines=[f"[warning] quota_reached: {message}"],
                attempts=1,
                timeout=QUOTA_ALERT_TIMEOUT_S,
                store=store,
            )

        left = time_left()
        if left is None:
            post()
            return
        # A thread starts with no context of its own: run the post in this one's copy, so that
        # the alert carries the trace it was posted for (`traceparent`), as one posted inline.
        posting = threading.Thread(
            target=contextvars.copy_context().run,
            args=(post,),
            name="mendari-quota-alert",
            daemon=True,
        )
        posting.start()
        posting.join(max(left - WAIT_ROOM_S, 0.0))

    return alert


def session_cookie_name(base: str = sessions.SESSION) -> str:
    """The session (or launch) cookie's name for the API reference, which is one document for
    every host: the plain name only when `MENDARI_PUBLIC_URL` is a local host
    (server/sessions.py)."""
    host = urlsplit(os.environ.get("MENDARI_PUBLIC_URL", "").strip()).hostname
    return sessions.cookie_name(base, host or "public.invalid")
