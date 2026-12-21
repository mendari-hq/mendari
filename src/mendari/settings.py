# SPDX-License-Identifier: Apache-2.0
"""Deployment settings read from the environment, shared by the CLI and the server entrypoints."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mendari import log_format, release_format
from mendari.errors import MendariError
from mendari.release_format import PublicKey

if TYPE_CHECKING:
    from mendari.core.db import Bounds

DEFAULT_LLM_DAILY_LIMIT = 500
DEFAULT_TIMEZONE = "America/New_York"
DEFAULT_MAX_BODY_BYTES = 4 * 1024 * 1024
MIN_MAX_BODY_BYTES = 64 * 1024
DEFAULT_RETENTION_DAYS = 30
MAX_RETENTION_DAYS = 36500  # a century: anything longer is a typo, and overflows a date
# What one request may take on the platform: Vercel stops a function at its `maxDuration`, 300 s
# (vercel.json, held to this by tests/test_job_claim.py). A job's slice is one request, and has
# this less what the request does around it (`evals/store_jobs.py` `SLICE_REQUEST_S`).
REQUEST_LIMIT_S = 300.0
# An LLM call at its 30 s default with one retry takes about 62 s; Vercel stops a function at
# `maxDuration` (`REQUEST_LIMIT_S`), and the longest deadline leaves 30 s for the audit write.
DEFAULT_DECISION_DEADLINE_S = 120
MIN_DECISION_DEADLINE_S = 10
MAX_DECISION_DEADLINE_S = 270
FhirValidation = Literal["off", "warn", "enforce"]


# The prefix the settings had under the project's former name. None is read any more, and a
# deployment that still sets one would run without what it names (sign-in among them), so the
# server refuses to start while one is set.
FORMER_PREFIX = "OPENHEALTH_"


def refuse_former_settings() -> None:
    """Refuse, at startup, a deployment that still sets a setting under the project's former
    name: it is read no more, and sign-in named so would leave the server open. Names only,
    never a value."""
    former = sorted(name for name in os.environ if name.startswith(FORMER_PREFIX))
    if former:
        raise MendariError(
            f"{', '.join(former)}: settings under this name are read no more. Set each under its "
            "MENDARI_ name instead (docs/deploying-with-phi.md lists them), unset these, then "
            "start again."
        )


def display_timezone() -> ZoneInfo:
    """The time zone people see: calendar days, daily counters and displayed times
    ($MENDARI_TIMEZONE, an IANA name; default US Eastern). Stored timestamps stay UTC."""
    name = os.environ.get("MENDARI_TIMEZONE", "").strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise MendariError(f"MENDARI_TIMEZONE {name!r} is not an IANA time zone") from None


def deployment_place() -> tuple[str, str]:
    """Where this server runs and which release it is, for the deployment registry:
    $MENDARI_ENVIRONMENT (else Vercel's environment, else "local") and $MENDARI_RELEASE
    (else the Vercel commit, else the package version)."""
    from mendari import __version__

    environment = (
        os.environ.get("MENDARI_ENVIRONMENT", "").strip()
        or os.environ.get("VERCEL_ENV", "").strip()
        or "local"
    )
    release = (
        os.environ.get("MENDARI_RELEASE", "").strip()
        or os.environ.get("VERCEL_GIT_COMMIT_SHA", "").strip()[:12]
        or f"mendari {__version__}"
    )
    return environment, release


def fhir_validation() -> FhirValidation:
    """US Core checks on FHIR inputs ($MENDARI_FHIR_VALIDATION): `warn` (default) returns and
    audits the issues without changing the decision; `enforce` blocks a non-conforming input
    before any provider sees it; `off` skips the checks."""
    mode = os.environ.get("MENDARI_FHIR_VALIDATION", "").strip().lower() or "warn"
    if mode not in ("off", "warn", "enforce"):
        raise MendariError("MENDARI_FHIR_VALIDATION must be off, warn or enforce")
    return cast(FhirValidation, mode)


def _is_whole(raw: str) -> bool:
    """True only for ASCII decimal digits (`isdigit` alone accepts Unicode superscripts)."""
    return raw.isascii() and raw.isdigit()


def max_body_bytes() -> int:
    """The largest request body the server takes ($MENDARI_MAX_BODY_BYTES; default 4 MiB, under
    Vercel's 4.5 MB, and room for real FHIR Bundles). At least 64 KiB, so a value meant in
    another unit cannot refuse every request."""
    raw = os.environ.get("MENDARI_MAX_BODY_BYTES", "").strip()
    if not raw:
        return DEFAULT_MAX_BODY_BYTES
    if not _is_whole(raw) or int(raw) < MIN_MAX_BODY_BYTES:
        raise MendariError(
            f"MENDARI_MAX_BODY_BYTES must be a number of bytes, {MIN_MAX_BODY_BYTES} or more"
        )
    return int(raw)


def decision_deadline_s() -> float:
    """How long one decision's remote calls may take together ($MENDARI_DECISION_DEADLINE_S,
    whole seconds, 10 to 270; default 120): a call that would start after it is not made, and
    one under way waits at most what remains, either one the provider error `timeout`
    (`providers/deadline.py`). Local providers always answer. An agent cannot set it."""
    raw = os.environ.get("MENDARI_DECISION_DEADLINE_S", "").strip()
    if not raw:
        return float(DEFAULT_DECISION_DEADLINE_S)
    whole = raw.isascii() and raw.isdigit()  # `isdigit` alone takes "²", which `int` refuses
    if not whole or not MIN_DECISION_DEADLINE_S <= int(raw) <= MAX_DECISION_DEADLINE_S:
        raise MendariError(
            "MENDARI_DECISION_DEADLINE_S must be a whole number of seconds, "
            f"{MIN_DECISION_DEADLINE_S} to {MAX_DECISION_DEADLINE_S}"
        )
    return float(raw)


# A wait in seconds: a whole number or a decimal one (`0.5`), never an exponent or a unit.
_SECONDS = re.compile(r"[0-9]{1,6}(\.[0-9]{1,3})?")
# The longest wait a setting takes: anything longer is a value meant in milliseconds.
MAX_WAIT_S = 3600
# The most connections one pool of a store may hold.
MAX_POOL = 100


def _wait_s(name: str, default: float) -> float:
    """A wait in seconds from `$name`, 0 for no bound (its off value); `default` unset."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if not _SECONDS.fullmatch(raw) or float(raw) > MAX_WAIT_S:
        raise MendariError(f"{name} is a number of seconds, 0 (no bound) to {MAX_WAIT_S}")
    return float(raw)


def _count(name: str, default: int, *, least: int, most: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if not _is_whole(raw) or not least <= int(raw) <= most:
        raise MendariError(f"{name} is a whole number, {least} to {most}")
    return int(raw)


def database_bounds() -> Bounds:
    """How long work may wait on a store's database (ADR-0029, `core/db.py` `Bounds`), from
    `MENDARI_DB_LOCK_WAIT_S` (a lock: 5 s), `MENDARI_DB_STATEMENT_S` (a statement: 30 s),
    `MENDARI_DB_IDLE_S` (a transaction idle between statements: 15 s) and
    `MENDARI_DB_CONNECT_WAIT_S` (a free connection: 30 s; a counter's, the lock's bound at most),
    each 0 for no bound of Mendari's; and the size of a store's four pools, `MENDARI_DB_POOL`
    (reads: 4), `MENDARI_DB_WRITERS` (exclusive sessions: 2), `MENDARI_DB_COUNTERS`
    (counters' unchained writes, ADR-0036: 2) and `MENDARI_DB_UNCHAINED` (writes that chain
    nothing and commit together, ADR-0038: 2, opened only while in use). Read by every open of
    a store; a value that is none of these stops it, naming the setting and never its value."""
    from mendari.core.db import Bounds

    default = Bounds()
    return Bounds(
        lock_s=_wait_s("MENDARI_DB_LOCK_WAIT_S", default.lock_s),
        statement_s=_wait_s("MENDARI_DB_STATEMENT_S", default.statement_s),
        idle_s=_wait_s("MENDARI_DB_IDLE_S", default.idle_s),
        connect_s=_wait_s("MENDARI_DB_CONNECT_WAIT_S", default.connect_s),
        readers=_count("MENDARI_DB_POOL", default.readers, least=1, most=MAX_POOL),
        writers=_count("MENDARI_DB_WRITERS", default.writers, least=1, most=MAX_POOL),
        counters=_count("MENDARI_DB_COUNTERS", default.counters, least=1, most=MAX_POOL),
        unchained=_count("MENDARI_DB_UNCHAINED", default.unchained, least=1, most=MAX_POOL),
    )


# The thread pool's size, the threads kept for work that calls no model, and the most work that
# calls a model at once (ADR-0029, `server/capacity.py`), and how many admitted decisions run in
# the process's own code at once (`core/turns.py`; notes/plans/e3-trials/late-cure.md).
DEFAULT_THREADS = 40
THREADS_KEPT = 8
DEFAULT_MAX_DECISIONS = 32
DEFAULT_DECISIONS_AT_WORK = 8
DEFAULT_DRAIN_S = 30.0


def provider_draw_width() -> int:
    """How many draws of one eligible live repeat can overlap. Serial by default."""
    return _count("MENDARI_PROVIDER_DRAW_WIDTH", 1, least=1, most=2)


def provider_breaker() -> bool:
    """Opt in to the process-local provider circuit for served decisions (ADR-0032)."""
    raw = os.environ.get("MENDARI_PROVIDER_BREAKER", "").strip().lower()
    if raw in ("", "off", "on"):
        return raw == "on"
    raise MendariError("MENDARI_PROVIDER_BREAKER is on or off")


def threads() -> int:
    """The size of the server's thread pool ($MENDARI_THREADS; 40), which runs every route and
    the admission check before each: set, not inherited. At least the threads kept for work
    that calls no model, plus one."""
    return _count("MENDARI_THREADS", DEFAULT_THREADS, least=THREADS_KEPT + 1, most=1000)


def max_decisions(threads: int) -> int:
    """How many pieces of work that call a model run at once ($MENDARI_MAX_DECISIONS; 32), never
    more than `threads` less the threads kept for everything else (`THREADS_KEPT`): unset,
    whichever is less. 0 is no bound."""
    most = threads - THREADS_KEPT
    raw = os.environ.get("MENDARI_MAX_DECISIONS", "").strip()
    if not raw:
        return min(DEFAULT_MAX_DECISIONS, most)
    if not _is_whole(raw) or int(raw) > most:
        raise MendariError(
            f"MENDARI_MAX_DECISIONS is a whole number, 0 (no bound) to {most}: MENDARI_THREADS "
            f"({threads}) less the {THREADS_KEPT} kept for everything that calls no model"
        )
    return int(raw)


def max_decisions_per_org(total: int, threads: int) -> int | None:
    """How many of the `total` pieces of work at once one organization holds, where there is
    more than one ($MENDARI_MAX_DECISIONS_PER_ORG; half of them, at least one; 0: no share,
    None). A share is never more than the work it is a share of, which could never reach it.
    With no bound on the total (0), a share holds all the same when it is set, and is never more
    than the total could be (`threads` less the threads kept); unset, there is none."""
    raw = os.environ.get("MENDARI_MAX_DECISIONS_PER_ORG", "").strip()
    most = total or threads - THREADS_KEPT
    if raw and (not _is_whole(raw) or int(raw) > most):
        why = (
            f"the work at once it is a share of (MENDARI_MAX_DECISIONS, {total} here)"
            if total
            else f"what MENDARI_MAX_DECISIONS may be, MENDARI_THREADS ({threads}) less the "
            f"{THREADS_KEPT} kept for everything that calls no model"
        )
        raise MendariError(
            f"MENDARI_MAX_DECISIONS_PER_ORG is a whole number, 0 (no share) to {most}: {why}"
        )
    if not raw:
        return max(1, total // 2) if total else None  # half of no bound is none
    return int(raw) or None


def turns(total: int, threads: int) -> int:
    """How many pieces of busy organizations' work start at once while two organizations ask for
    decisions ($MENDARI_TURNS; 0, off: `core/turns.py`): a trial's. Never more than `total`: the
    decisions at work at once (`decisions_at_work`), or with no such limit the work at once, or
    what that could be where it has no bound."""
    most = total or threads - THREADS_KEPT
    raw = os.environ.get("MENDARI_TURNS", "").strip()
    if not raw:
        return 0
    if not _is_whole(raw) or int(raw) > most:
        raise MendariError(
            f"MENDARI_TURNS is a whole number, 0 (off) to {most}: the decisions at work at once "
            "(MENDARI_DECISIONS_AT_WORK) or, where that is 0, the work that calls a model at once"
        )
    return int(raw)


def decisions_at_work(total: int, threads: int) -> int:
    """How many of the decisions the slots admit run in this process's own code at once
    ($MENDARI_DECISIONS_AT_WORK; 8, 0: no limit; `core/turns.py`, `alone`). The rest wait, and
    one waiting for its agent is not counted. Never more than the work at once (`total`): unset,
    whichever is less, and none where that has no bound (0). Without slots no thread is kept free,
    so decisions coming back from their agents could hold every thread as they wait, while those
    let start wait for a thread: neither goes on until a wait runs out."""
    most = total or threads - THREADS_KEPT
    raw = os.environ.get("MENDARI_DECISIONS_AT_WORK", "").strip()
    if not raw:
        return min(DEFAULT_DECISIONS_AT_WORK, total)
    if not _is_whole(raw) or int(raw) > most:
        raise MendariError(
            f"MENDARI_DECISIONS_AT_WORK is a whole number, 0 (off) to {most}: the work that calls "
            "a model at once"
        )
    return int(raw)


def drain_s() -> float:
    """How long a server told to stop gives the work in flight ($MENDARI_DRAIN_S; 30 s, 0: as
    long as it takes): it takes no new connection, and each decision's deadline falls when the
    time is up (ADR-0029). The container's own grace period is this plus ten seconds."""
    return _wait_s("MENDARI_DRAIN_S", DEFAULT_DRAIN_S)


def drain_set() -> bool:
    """Whether the deployment set its drain ($MENDARI_DRAIN_S), rather than taking the default:
    `mendari serve` refuses a drain the operator set shorter than the work under way at a stop
    may take, and only says so of the default, which no release before 0.2.2 could set."""
    return bool(os.environ.get("MENDARI_DRAIN_S", "").strip())


def retention_days() -> int:
    """How long kept inputs and notes are kept ($MENDARI_RETENTION_DAYS; default 30): what the
    scheduled purge (`/api/internal/retention`) and `mendari phi purge` delete after. At least
    1: deleting everything is asked for on the command line (`--days 0 --yes`), never by a
    setting a typo could make 0."""
    raw = os.environ.get("MENDARI_RETENTION_DAYS", "").strip()
    if not raw:
        return DEFAULT_RETENTION_DAYS
    if not _is_whole(raw) or not 1 <= int(raw) <= MAX_RETENTION_DAYS:
        raise MendariError(
            f"MENDARI_RETENTION_DAYS must be a whole number of days, 1 to {MAX_RETENTION_DAYS}"
        )
    return int(raw)


def status_org() -> str | None:
    """The organization the status checks decide in ($MENDARI_STATUS_ORG; unset: none), which
    the monitor's schedule leaves out: its decisions are synthetic (docs/operations/
    status-checks.md). An id no organization could have fails at startup."""
    from mendari.core.accounts import is_org_id

    raw = os.environ.get("MENDARI_STATUS_ORG", "").strip()
    if not raw:
        return None
    if not is_org_id(raw):
        raise MendariError(
            "MENDARI_STATUS_ORG must be an organization's id: lower-case letters, digits and "
            "hyphens"
        )
    return raw


def registry_mounted() -> bool:
    """Whether the agent registry is served under this engine ($MENDARI_REGISTRY: `on`; unset or
    `off`: nothing is mounted and no registry table is made, LP-19d). Anything else fails at
    startup."""
    raw = os.environ.get("MENDARI_REGISTRY", "").strip().lower()
    if raw in ("", "off"):
        return False
    if raw == "on":
        return True
    raise MendariError("MENDARI_REGISTRY is on or off")


def asked_to_migrate() -> bool:
    """Whether $MENDARI_MIGRATE is `on` (`on` or `off`; unset: off). It migrates nothing: no server
    start does, `mendari serve`'s or the hosted entry point's, and a server that finds it `on` says
    so in its log (ADR-0028, ADR-0040). Only a named step migrates (`mendari migrate`): a server
    opens an older store to read only, says so on readiness and answers a write with a 503. Still
    taken, so that a deployment that sets it starts. Anything else fails at startup."""
    raw = os.environ.get("MENDARI_MIGRATE", "").strip().lower()
    if not raw:
        return False
    if raw in ("on", "off"):
        return raw == "on"
    raise MendariError("MENDARI_MIGRATE is on or off")


def registry_review_org() -> str | None:
    """The one organization whose `registry_reviewer` members review the agent registry
    ($MENDARI_REGISTRY_REVIEW_ORG; unset: nobody reviews through the web, LP-19e). An id no
    organization could have fails at startup; one that is well formed and unused only leaves
    reviewing off (`server/app.py` says so)."""
    from mendari.core.accounts import is_org_id

    raw = os.environ.get("MENDARI_REGISTRY_REVIEW_ORG", "").strip()
    if not raw:
        return None
    if not is_org_id(raw):
        raise MendariError(
            "MENDARI_REGISTRY_REVIEW_ORG must be an organization's id: lower-case letters, "
            "digits and hyphens"
        )
    return raw


def registry_url() -> str | None:
    """The registry the console searches and adds agents from ($MENDARI_REGISTRY_URL, the Agent
    Hub's or a site's own; unset: none, and the console offers neither). The same setting the
    command line's `mendari pull` reads. It is https, or plain http to this machine only, with
    no user or password in it: anything else fails at startup, naming the setting and never
    its value."""
    from mendari.core.https_only import is_https_or_local

    raw = os.environ.get("MENDARI_REGISTRY_URL", "").strip().rstrip("/")
    if not raw:
        return None
    if not is_https_or_local(raw):
        raise MendariError(
            "MENDARI_REGISTRY_URL must be an https address (plain http only for this machine), "
            "with no user or password in it"
        )
    return raw


def operator_org() -> str | None:
    """The organization whose administrators operate this deployment ($MENDARI_OPERATOR_ORG;
    unset: none is named). Its administrators, signed in as people, hold `operate`: the
    deployment's readiness checks and its operator's actions (`/api/system/...`), and the
    deployment's own views (the whole chain's verification, the deployment records). In
    memberships mode nobody holds it through the web without this setting, as before; in claims
    mode every administrator does unless it is set, and then only that organization's. One
    thing needs it set in every mode: allowing an agent's connection an origin the deployment's
    list does not name (`server/connection_routes.py` `may_allow`), which nobody may do while
    no organization is named. A single-hospital install names its one organization
    (`default`). An id no organization could have fails at startup."""
    from mendari.core.accounts import is_org_id

    raw = os.environ.get("MENDARI_OPERATOR_ORG", "").strip()
    if not raw:
        return None
    if not is_org_id(raw):
        raise MendariError(
            "MENDARI_OPERATOR_ORG must be an organization's id: lower-case letters, digits and "
            "hyphens"
        )
    return raw


def bootstrap_admin() -> str | None:
    """The sign-in address of a fresh install's first administrator ($MENDARI_BOOTSTRAP_ADMIN;
    unset: none). Memberships mode honours it once: the first person who signs in with that
    address, verified by the identity provider, becomes an administrator of the operator
    organization (`operator_org`, else `default`), whose record is made if it has none; the
    database is then marked and the setting ignored from there on (`AuditStore.
    first_administrator`). Not an e-mail address: the server does not start."""
    from mendari.core.accounts import normalise_email

    raw = os.environ.get("MENDARI_BOOTSTRAP_ADMIN", "").strip()
    if not raw:
        return None
    try:
        return normalise_email(raw)
    except ValueError as error:
        raise MendariError(f"MENDARI_BOOTSTRAP_ADMIN: {error}") from None


def bootstrap_org_name() -> str | None:
    """What the first administrator's organization is called when the first-administrator
    setting makes its record ($MENDARI_BOOTSTRAP_ORG_NAME, 1 to 200 characters; unset: the
    server names it after its public address). Read with `bootstrap_admin`, and used once."""
    raw = " ".join(os.environ.get("MENDARI_BOOTSTRAP_ORG_NAME", "").split())
    if not raw:
        return None
    if len(raw) > 200:
        raise MendariError("MENDARI_BOOTSTRAP_ORG_NAME is at most 200 characters")
    return raw


def database_target() -> str:
    """The hosted server's database (`mendari.server.vercel`): $DATABASE_URL, required on
    Vercel; elsewhere `var/mendari.db`."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if url:
        return url
    if os.environ.get("VERCEL"):
        raise MendariError(
            "DATABASE_URL is not set. Connect a Postgres database (e.g. Neon) to this Vercel "
            "project with a database of its own for Production and for each Preview (Neon's "
            "integration makes a branch for each), then redeploy (deploy/vercel/README.md). The "
            "first start makes an empty database; one an older release made is brought up to "
            "date only by `mendari migrate`, run by name."
        )
    return "var/mendari.db"


def enabled_agents() -> frozenset[str]:
    """$MENDARI_AGENTS: the agents this server serves (comma-separated ids); empty: every agent
    found. An image built for one agent sets it to that agent."""
    raw = os.environ.get("MENDARI_AGENTS", "")
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def parse_providers(values: Sequence[str] | None) -> dict[str, str]:
    """`slot=variant` pairs from flags, falling back to $MENDARI_PROVIDERS (comma-separated).

    A setting can be scoped to one agent: `mendari/portal-message-agent:reader=rules`.
    """
    items = list(values or [])
    if not items and os.environ.get("MENDARI_PROVIDERS"):
        items = [v for v in os.environ["MENDARI_PROVIDERS"].split(",") if v.strip()]
    overrides = {}
    for item in items:
        slot, sep, variant = item.partition("=")
        if not sep or not slot.strip() or not variant.strip():
            raise MendariError(f"provider override {item!r} must look like slot=variant")
        agent, scoped, name = slot.strip().rpartition(":")
        if scoped and (not agent.strip() or not name.strip()):
            # `:reader=rules` or `ns/name:=rules` names no agent or no slot: it would apply nowhere
            # and say nothing, so a typo would leave the default variant running unnoticed.
            raise MendariError(
                f"provider override {item!r} must look like slot=variant or "
                "namespace/name:slot=variant"
            )
        key = f"{agent.strip()}:{name.strip()}" if scoped else name.strip()
        overrides[key] = variant.strip()
    return overrides


def daily_limits() -> dict[str, int | None]:
    """Per-provider-type daily call budgets for the remote, metered providers. `none` lifts a
    provider's limit; its calls are still counted."""
    limits: dict[str, int | None] = {}
    for provider, variable, default in (
        ("llm", "MENDARI_LLM_DAILY_LIMIT", DEFAULT_LLM_DAILY_LIMIT),
    ):
        raw = os.environ.get(variable, "").strip() or str(default)  # empty: unset, as elsewhere
        if raw.lower() == "none":
            limits[provider] = None
        elif _is_whole(raw):
            limits[provider] = int(raw)
        else:
            raise MendariError(f"{variable} must be a non-negative integer or `none`")
    return limits


# Decisions, the remote calls they make by provider type, and the remote calls the
# organization's evaluations make (`eval_llm`, LP-21h).
# `store_uploads`: the versions an organization adds to its agent store a day (LP-20e).
# `store_jobs`: the evaluation jobs it makes there a day (LP-20g).
# `store_datasets`: the datasets it adds there a day, uploaded or built from its reviews.
ORG_METRICS = (
    "decisions",
    "llm",
    "eval_llm",
    "store_uploads",
    "store_jobs",
    "store_datasets",
)
# What one organization's agent store may keep, in bytes of files (LP-20e, owner decision 14).
DEFAULT_STORE_ORG_BYTES = 256 * 1024 * 1024


def org_daily_limits() -> dict[str, int]:
    """$MENDARI_ORG_DAILY_LIMITS: what each organization may use a day, e.g.
    `decisions=5000,llm=200,eval_llm=20` (decisions, the remote calls
    they make by provider type, and the remote calls its evaluations make: an evaluation counts
    against `eval_*`, never its decisions' quotas, and still spends the deployment's daily
    budgets, which live decisions share). Unset: no per-organization quota (each one left out:
    no limit). Over a decision's quota a decision falls back to human review, as over a
    provider's daily budget; an evaluation that reaches its quota is not kept (ADR-0029, point
    4: the calls it had left are not made, and would read as answers that failed)."""
    limits: dict[str, int] = {}
    for item in os.environ.get("MENDARI_ORG_DAILY_LIMITS", "").split(","):
        if not item.strip():
            continue
        metric, sep, value = (part.strip() for part in item.partition("="))
        if not sep or metric not in ORG_METRICS or not _is_whole(value) or metric in limits:
            raise MendariError(
                "MENDARI_ORG_DAILY_LIMITS must look like "
                "decisions=5000,llm=200,eval_llm=20 "
                f"(each of {', '.join(ORG_METRICS)} at most once, a non-negative integer)"
            )
        limits[metric] = int(value)
    return limits


def store_org_bytes() -> int:
    """$MENDARI_STORE_ORG_BYTES: the bytes of files and datasets one organization's agent store
    may keep (LP-20e); 256 MiB unset. Each file is counted once however many of its versions hold
    it; each dataset as it is kept (sealed, under encrypt)."""
    raw = os.environ.get("MENDARI_STORE_ORG_BYTES", "").strip()
    if not raw:
        return DEFAULT_STORE_ORG_BYTES
    if not _is_whole(raw) or int(raw) < 1:
        raise MendariError("MENDARI_STORE_ORG_BYTES is a positive whole number of bytes")
    return int(raw)


DEFAULT_STORE_MAX_ARCHIVE_BYTES = 32 * 1024 * 1024


def store_max_archive_bytes() -> int:
    """$MENDARI_STORE_MAX_ARCHIVE_BYTES: the largest archive an author uploads to an agent store,
    sent in parts each under the body limit (LP-20f, owner decision 6); 32 MiB unset, and never
    more than an archive's own 100 MB."""
    raw = os.environ.get("MENDARI_STORE_MAX_ARCHIVE_BYTES", "").strip()
    if not raw:
        return DEFAULT_STORE_MAX_ARCHIVE_BYTES
    if not _is_whole(raw) or not 0 < int(raw) <= 100 * 1024 * 1024:
        raise MendariError("MENDARI_STORE_MAX_ARCHIVE_BYTES is 1 to 104857600 bytes")
    return int(raw)


def agent_store_on() -> bool:
    """Whether organizations' agent stores are served ($MENDARI_AGENT_STORE: `on`; unset or
    `off`: no store route is mounted, LP-20f). Anything else fails at startup."""
    raw = os.environ.get("MENDARI_AGENT_STORE", "").strip().lower()
    if raw in ("", "off"):
        return False
    if raw == "on":
        return True
    raise MendariError("MENDARI_AGENT_STORE is on or off")


def principal_daily_limit() -> int | None:
    """$MENDARI_PRINCIPAL_DAILY_LIMIT: how many decisions each principal (a person, an API key, a
    Backend Services client, an EHR launch) may ask for a local calendar day, beside its
    organization's quota (ADR-0008): one per request that decides, one per draft order of a CDS
    Hooks order hook. Past it the request is refused (`429`, until midnight) before any work.
    Unset: no cap. Sign-in only: open mode has no principals."""
    raw = os.environ.get("MENDARI_PRINCIPAL_DAILY_LIMIT", "").strip()
    if not raw:
        return None
    if not _is_whole(raw):
        raise MendariError(
            "MENDARI_PRINCIPAL_DAILY_LIMIT must be a non-negative integer: the decisions each "
            "principal may ask for a day"
        )
    return int(raw)


def applies_to(key: str, agent_id: str, slots: Collection[str], *, named_only: bool) -> bool:
    """Whether a provider setting (`slot` or `namespace/name:slot`) names a slot of this agent: an
    unscoped one any agent with that slot that takes unscoped settings (not `named_only`), a
    scoped one only its own agent."""
    target, sep, slot = key.rpartition(":")
    if sep:
        return target == agent_id and slot in slots
    return not named_only and slot in slots


def providers_for(
    agent_id: str,
    slots: Mapping[str, Collection[str]],
    settings: Mapping[str, str],
    *,
    named_only: bool = False,
) -> tuple[dict[str, str], list[str]]:
    """(the variants to use for this agent, settings that name this agent but cannot apply).

    `slots` maps the agent's slot names to their variants. An unscoped `slot=variant` applies
    only where the agent has that slot *and* variant, so one deployment-wide setting never
    breaks another agent; an agent-scoped setting wins over an unscoped one for the same slot.
    A `named_only` agent takes only the settings scoped to it: an unscoped one does not name it,
    so a deployment pays for such an agent's remote calls only where it chose them by name.
    """
    chosen: dict[str, str] = {}
    skipped: list[str] = []
    for scoped in (False, True) if not named_only else (True,):
        for key, variant in settings.items():
            target, sep, slot = key.rpartition(":")
            if bool(sep) != scoped or (scoped and target != agent_id):
                continue
            if slot in slots and variant in slots[slot]:
                chosen[slot] = variant
            elif scoped or slot in slots:
                skipped.append(f"{key}={variant}")
    return chosen, skipped


# -- release tokens (ADR-0037, section 4) ---------------------------------------------------------
RELEASE_KEY = "MENDARI_RELEASE_KEY"
RELEASE_NEXT_KEY = "MENDARI_RELEASE_NEXT_KEY"
RELEASE_PREVIOUS_KEYS = "MENDARI_RELEASE_PREVIOUS_KEYS"
RELEASE_TTL_S = "MENDARI_RELEASE_TTL_S"
MAX_PREVIOUS_RELEASE_KEYS = 8


@dataclass(frozen=True)
class PreviousReleaseKey:
    """A release key that signs no more: its public key, the introduction it signed of the key
    after it, and the last day it is published (`until`)."""

    key: PublicKey
    introduction: str
    until: date


@dataclass(frozen=True)
class ReleaseSettings:
    """The release key's settings, read and checked: its seed; the next key announced, with its
    introduction (signed by this key, naming it); the previous keys; and a token's lifetime."""

    seed: bytes = field(repr=False)  # a private key: never in a log line or a traceback
    following: tuple[PublicKey, str] | None
    previous: tuple[PreviousReleaseKey, ...]
    ttl_s: int


def release_settings() -> ReleaseSettings | None:
    """The release key's settings (`MENDARI_RELEASE_KEY`, `MENDARI_RELEASE_NEXT_KEY`,
    `MENDARI_RELEASE_PREVIOUS_KEYS`, `MENDARI_RELEASE_TTL_S`; ADR-0037, section 4, point 5), or
    None when no key is set: release tokens are then off. A malformed one stops the server, as
    the checkpoint key's does (a token that cannot be checked is worse than none):

    - the key: 32 random bytes in base64 (`openssl rand -base64 32`), an Ed25519 seed;
    - the next key: the introduction `mendari release-key rotate` printed, signed by this key;
    - the previous keys: the JSON list `mendari release-key rotate` printed, each a public key
      (a JWK), the introduction it signed of the key after it, and its last day published;
    - the lifetime: whole seconds, 10 to 60 (default 60), never above."""
    ttl_s = _release_ttl_s()  # checked even with no key: a typo is said at once
    raw = os.environ.get(RELEASE_KEY, "").strip()
    if not raw:
        others = [n for n in (RELEASE_NEXT_KEY, RELEASE_PREVIOUS_KEYS) if os.environ.get(n)]
        if others:
            raise MendariError(f"{', '.join(others)}: set only beside {RELEASE_KEY}")
        return None
    try:
        seed = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        seed = b""
    if len(seed) != 32:
        raise MendariError(
            f"{RELEASE_KEY} must be 32 random bytes in base64 (openssl rand -base64 32), the "
            "Ed25519 key that signs release tokens"
        )
    current = release_format.ed25519_from_seed(seed).public_key()
    following = None
    text = os.environ.get(RELEASE_NEXT_KEY, "").strip()
    if text:
        try:
            following = (_introduced(text, current, RELEASE_NEXT_KEY), text)
        except release_format.ReleaseRefused:
            raise MendariError(
                f"{RELEASE_NEXT_KEY} must be the introduction `mendari release-key rotate` "
                f"printed, signed by the key in {RELEASE_KEY}"
            ) from None
    return ReleaseSettings(seed, following, _previous_release_keys(), ttl_s)


LOCAL_ISSUER = "mendari"


def release_issuer() -> str:
    """Who signs this deployment's release tokens (`iss`): its public address
    ($MENDARI_PUBLIC_URL, without a trailing slash), else `mendari`, a deployment no one reaches
    by an address of its own. The server and `mendari release-key rotate` read the same."""
    return os.environ.get("MENDARI_PUBLIC_URL", "").strip().rstrip("/") or LOCAL_ISSUER


def _previous_release_keys() -> tuple[PreviousReleaseKey, ...]:
    listed = os.environ.get(RELEASE_PREVIOUS_KEYS, "").strip()
    if not listed:
        return ()
    previous = []
    try:
        items = json.loads(listed)
        if not isinstance(items, list) or len(items) > MAX_PREVIOUS_RELEASE_KEYS:
            raise ValueError("a list")
        for item in items:
            if not isinstance(item, dict) or set(item) != {"jwk", "introduction", "until"}:
                raise ValueError("an item holds jwk, introduction and until")
            key = release_format.key_of(item["jwk"])
            _introduced(item["introduction"], key, RELEASE_PREVIOUS_KEYS)
            until = date.fromisoformat(item["until"])
            previous.append(PreviousReleaseKey(key, item["introduction"], until))
    except (ValueError, TypeError, release_format.ReleaseRefused):
        raise MendariError(
            f"{RELEASE_PREVIOUS_KEYS} must be the JSON list `mendari release-key rotate` printed "
            f"(at most {MAX_PREVIOUS_RELEASE_KEYS}): each a public key, the introduction it "
            "signed of the key after it, and its last day published"
        ) from None
    return tuple(previous)


def _introduced(text: Any, signer: PublicKey, setting: str) -> PublicKey:
    """The key an introduction names, once `signer` signed it for this deployment's issuer
    (`release_issuer`): a runner follows an introduction only for the issuer it pinned, so one
    made for another (`mendari release-key rotate` run where MENDARI_PUBLIC_URL is not the
    server's) would be published and never followed. It stops the server, naming both."""
    issuer, named = release_issuer(), release_format.introduction_issuer(text)
    if named != issuer:
        raise MendariError(
            f"{setting} holds an introduction made for the issuer {named!r}, and this deployment "
            f"signs as {issuer!r} (MENDARI_PUBLIC_URL): no runner would follow it. Run `mendari "
            "release-key rotate` again with MENDARI_PUBLIC_URL set as the server has it"
        )
    trusted = release_format.Trusted(issuer, {release_format.key_id(signer): signer})
    return release_format.introduced(text, trusted)


def _release_ttl_s() -> int:
    raw = os.environ.get(RELEASE_TTL_S, "").strip()
    if not raw:
        return release_format.MAX_TTL_S
    least, most = release_format.MIN_TTL_S, release_format.MAX_TTL_S
    if not _is_whole(raw) or not least <= int(raw) <= most:
        raise MendariError(f"{RELEASE_TTL_S} must be a whole number of seconds, {least} to {most}")
    return int(raw)


# -- the log (ADR-0039) ---------------------------------------------------------------------------
LOG_KEY = "MENDARI_LOG_KEY"
LOG_NEXT_KEY = "MENDARI_LOG_NEXT_KEY"
LOG_BATCH_MS = "MENDARI_LOG_BATCH_MS"
LOG_ORIGIN = "MENDARI_LOG_ORIGIN"
LOG_LAG_ALERT_S = "MENDARI_LOG_LAG_ALERT_S"
REGISTRY_LOG_KEY = "MENDARI_REGISTRY_LOG_KEY"
REGISTRY_LOG_NEXT_KEY = "MENDARI_REGISTRY_LOG_NEXT_KEY"
REGISTRY_LOG_ORIGIN = "MENDARI_REGISTRY_LOG_ORIGIN"
DEFAULT_LOG_BATCH_MS = 200
DEFAULT_LOG_LAG_ALERT_S = 300
# A half-hour hosted integration with up to 15 minutes of jitter leaves a margin of 15 minutes.
HOSTED_LOG_LAG_ALERT_S = 3_600
MOST_LOG_LAG_ALERT_S = 172_800
# The host of a deployment no one reaches by an address of its own, in its log's origin.
LOCAL_HOST = "localhost"


@dataclass(frozen=True, repr=False)
class ArchiveSettings:
    """One general-purpose S3 prefix and its independently configured trust root."""

    url: str
    bucket: str
    region: str
    account: str
    prefix: str
    role_arn: str
    inspector_role_arn: str
    root: log_format.TrustEntry
    mapping_key: bytes


def _archive_settings(
    origin: str | None,
    key: bytes | None,
    following: bytes | None,
    *,
    recovering: bool = False,
) -> ArchiveSettings | None:
    base = "MENDARI_LOG_ARCHIVE_"
    url = os.environ.get("MENDARI_LOG_EXPORT_URL", "").strip()
    if not url and not any(k.startswith(base) for k in os.environ):
        return None
    from mendari.core.log import s3

    def setting(name: str) -> str:
        raw = os.environ.get(base + name, "").strip()
        if not raw:
            raise MendariError(f"the hosted log archive needs {base}{name}")
        return raw

    if (key is None and not recovering) or origin is None:
        raise MendariError("the hosted log archive requires a signed engine log")
    try:
        address = urlsplit(url)
        if (
            address.scheme != "https"
            or not address.hostname
            or address.username is not None
            or address.query
            or address.fragment
            or address.port not in (None, 443)
            or any(c.isspace() for c in url)
            or "\\" in url
        ):
            raise ValueError
        mapping = base64.b64decode(setting("MAPPING_KEY"), validate=True)
        if len(mapping) != 32 or mapping in (key, following):
            raise ValueError
        root = log_format.trust_entry(origin, log_format.ENGINE_LOG, 1, [setting("ROOT")])
        bucket, region, account = setting("BUCKET"), setting("REGION"), setting("ACCOUNT")
        role = setting("ROLE_ARN")
        prefix, inspector, _, _ = s3.destination(
            bucket,
            region,
            account,
            setting("PREFIX"),
            role,
            os.environ.get(base + "INSPECTOR_ROLE_ARN"),
        )
        if address.path.rstrip("/") != "/" + prefix:
            raise ValueError
    except (s3.ArchiveError, ValueError):
        raise MendariError(
            "invalid hosted log archive configuration. Check MENDARI_LOG_EXPORT_URL, "
            "the S3 prefix, account and roles, the public root and the separate mapping key"
        ) from None
    return ArchiveSettings(
        url.rstrip("/"), bucket, region, account, prefix, role, inspector, root, mapping
    )


def archive_recovery_settings() -> ArchiveSettings:
    """An operator can recover a copy without a database or a signing key."""
    if not os.environ.get(LOG_ORIGIN, "").strip():
        raise MendariError(f"archive recovery needs {LOG_ORIGIN}")
    config = _archive_settings(log_origin(), None, None, recovering=True)
    if config is None:
        raise MendariError("configure the hosted log archive before recovery")
    return config


@dataclass(frozen=True)
class LogSettings:
    """How this deployment signs its log: its key's seed (None: the tree is built and no head is
    signed), the seed of the key a rotation introduces, how often a batch is integrated, how old
    the oldest event no signed head covers may grow before `log.lagging` is alerted, and the
    log's name as this deployment's settings hold it (`MENDARI_LOG_ORIGIN`; None: unset), outside
    the database: a head is signed only for a log of that name (ADR-0039, point 12)."""

    key: bytes | None = field(repr=False)  # private keys: never in a log line or a traceback
    next_key: bytes | None = field(repr=False)
    batch_ms: int
    lag_alert_s: int = DEFAULT_LOG_LAG_ALERT_S
    origin: str | None = None
    archive: ArchiveSettings | None = field(default=None, repr=False)


def log_settings() -> LogSettings:
    """The log's settings, read and checked (`MENDARI_LOG_KEY`, `MENDARI_LOG_NEXT_KEY`,
    `MENDARI_LOG_BATCH_MS`, `MENDARI_LOG_LAG_ALERT_S`). A malformed one stops the server, as the
    checkpoint key's does:

    - each key: 32 random bytes in base64 (`openssl rand -base64 32`), an Ed25519 seed; the next
      one only beside the first, and another than it;
    - the batch: whole milliseconds, 50 to 1,000 (default 200);
    - the lag's bound: whole seconds, 60 to 172,800 (default 300; on the hosted service, whose
      half-hour schedule integrates the log, 3,600);
    - the log's name (`MENDARI_LOG_ORIGIN`), where it is set: a log's name (`log_origin`); set
      wherever the key is, since a key signs only the log it names (ADR-0039, point 12): a key
      without it, which would sign nothing while the deployment showed a key, stops the server."""
    key, following = _log_seed(LOG_KEY), _log_seed(LOG_NEXT_KEY)
    if following is not None and key in (None, following):
        raise MendariError(f"{LOG_NEXT_KEY}: set only beside {LOG_KEY}, and to another key")
    if key is not None and not os.environ.get(LOG_ORIGIN, "").strip():
        raise MendariError(
            f"{LOG_KEY} is set without {LOG_ORIGIN}: the key signs only the log that setting "
            f"names. Set {LOG_ORIGIN} to the log's name, such as decide.example.org/mendari/log, "
            "beside the key on every instance, before the upgrade that opens the log: its "
            f"migration names the log from {LOG_ORIGIN}. A log already opened is named in its "
            "database (SELECT value FROM settings WHERE name = 'log.origin'); set that name"
        )
    batch_ms = _count(LOG_BATCH_MS, DEFAULT_LOG_BATCH_MS, least=50, most=1_000)
    bound = HOSTED_LOG_LAG_ALERT_S if os.environ.get("VERCEL") else DEFAULT_LOG_LAG_ALERT_S
    lag_alert_s = _count(LOG_LAG_ALERT_S, bound, least=60, most=MOST_LOG_LAG_ALERT_S)
    origin = log_origin() if os.environ.get(LOG_ORIGIN, "").strip() else None
    archive = _archive_settings(origin, key, following)
    return LogSettings(key, following, batch_ms, lag_alert_s, origin, archive)


@dataclass(frozen=True)
class RecoverySettings:
    """Where this deployment's recovery journal is kept (ADR-0042), and the keys that sign it and
    make its tags. They are kept outside the database and its backups."""

    custodian: str
    token: str = field(repr=False)
    key: bytes = field(repr=False)
    tag_key: bytes = field(repr=False)
    authority: str | None = field(repr=False)  # PEM, where a public one did not sign
    horizon_days: int


def recovery_settings() -> RecoverySettings | None:
    """The recovery journal's settings: none of them set (None, and nothing about the store
    changes), or the custodian's address, its token and the two keys together."""
    from mendari.core.recovery.custodian import custodian_url

    address = os.environ.get("MENDARI_RECOVERY_CUSTODIAN", "").strip()
    token = os.environ.get("MENDARI_RECOVERY_TOKEN", "").strip()
    key, tag_key = _log_seed("MENDARI_RECOVERY_KEY"), _log_seed("MENDARI_RECOVERY_TAG_KEY")
    if not (address or token or key or tag_key):
        return None
    if key is None or tag_key is None or not address or not token:
        raise MendariError(
            "the recovery journal's settings are set together: MENDARI_RECOVERY_CUSTODIAN, "
            "MENDARI_RECOVERY_TOKEN, MENDARI_RECOVERY_KEY and MENDARI_RECOVERY_TAG_KEY"
        )
    if key == tag_key or {_log_seed(LOG_KEY), _log_seed(LOG_NEXT_KEY)} & {key, tag_key}:
        raise MendariError(
            "MENDARI_RECOVERY_KEY and MENDARI_RECOVERY_TAG_KEY are two different keys, used for "
            "nothing else"
        )
    authority = os.environ.get("MENDARI_RECOVERY_CA", "").strip() or None
    if authority is not None:
        try:
            authority = base64.b64decode(authority, validate=True).decode("ascii")
        except ValueError:
            raise MendariError("MENDARI_RECOVERY_CA is a PEM certificate, in base64") from None
    horizon = _count("MENDARI_RECOVERY_HORIZON_DAYS", 0, least=0, most=MAX_RETENTION_DAYS)
    return RecoverySettings(custodian_url(address), token, key, tag_key, authority, horizon)


def _log_seed(name: str) -> bytes | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        seed = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        seed = b""
    if len(seed) != 32:
        raise MendariError(f"{name} must be 32 random bytes in base64 (openssl rand -base64 32)")
    return seed


def log_origin() -> str:
    """The name a log opened now is given for its life (docs/spec/log.md section 7.1):
    $MENDARI_LOG_ORIGIN, else `<host>/mendari/log/<8 hex digits>` of $MENDARI_PUBLIC_URL, else of
    `localhost`. The digits are drawn here, at random, so that two databases opened with the same
    settings (a staging made from a backup of production before its log was opened, and
    production) never share a name, nor so a head or a receipt that verifies in both. No origin
    starts with `mendari.` (the specification keeps it for other texts), as a host often does: that
    host's is `log.<host>/mendari/log/...`, a name under its own.
    Read when a database's log is opened, with its schema, and never after."""
    return _origin_for(LOG_ORIGIN, "log")


def registry_log_origin() -> str:
    """The registry's permanent name, drawn only when its own log opens."""
    name = _origin_for(REGISTRY_LOG_ORIGIN, "registry-log")
    if name == os.environ.get(LOG_ORIGIN, "").strip():
        raise MendariError(f"{REGISTRY_LOG_ORIGIN} must be different from {LOG_ORIGIN}")
    return name


def registry_log_settings() -> LogSettings:
    """A registry signs under its own name and keys, never the engine's or its acceptance key."""
    key, following = _log_seed(REGISTRY_LOG_KEY), _log_seed(REGISTRY_LOG_NEXT_KEY)
    if following is not None and key in (None, following):
        raise MendariError(
            f"{REGISTRY_LOG_NEXT_KEY}: set only beside {REGISTRY_LOG_KEY}, and to another key"
        )
    named = os.environ.get(REGISTRY_LOG_ORIGIN, "").strip()
    # The counter-signing key is independent even before log signing is enabled.
    acceptance = _log_seed("MENDARI_REGISTRY_SIGNING_KEY")
    if key is not None:
        if not named:
            raise MendariError(f"{REGISTRY_LOG_KEY} requires {REGISTRY_LOG_ORIGIN}")
        if acceptance is None:
            raise MendariError(f"{REGISTRY_LOG_KEY} requires MENDARI_REGISTRY_SIGNING_KEY")
        if acceptance in (key, following):
            raise MendariError(
                "the registry log needs a different key from MENDARI_REGISTRY_SIGNING_KEY"
            )
    if acceptance is not None:
        for name in (LOG_KEY, LOG_NEXT_KEY):
            other = _log_seed(name)
            if other is not None and other in (key, following, acceptance):
                raise MendariError(f"the registry needs different signing keys from {name}")
    return LogSettings(
        key, following, DEFAULT_LOG_BATCH_MS, origin=registry_log_origin() if named else None
    )


def _origin_for(setting: str, suffix: str) -> str:
    from mendari.core import ids

    given = os.environ.get(setting, "").strip()
    derived = not given
    if derived:
        address = urlsplit(os.environ.get("MENDARI_PUBLIC_URL", "").strip())
        host = address.netloc.rpartition("@")[2].lower() or LOCAL_HOST
        prefix = "log." if host.startswith("mendari.") else ""
        given = f"{prefix}{host}/mendari/{suffix}/{ids.token_hex(4)}"
    try:
        return log_format.read_head(
            log_format.head_text(log_format.Head(given, 1, bytes(32), 0)), log_format.ENGINE_LOG
        ).origin
    except log_format.LogRefused:
        if derived:  # nobody set it: say which setting gave it
            raise MendariError(
                "the log's name drawn from MENDARI_PUBLIC_URL's host "
                f"(<host>/mendari/{suffix}/<8 hex>) "
                "is no log's name, such as one past 255 characters or one that is not printable "
                f"ASCII: set {setting} to one, such as decide.example.org/mendari/{suffix}"
            ) from None
        raise MendariError(
            f"{setting} must be the log's name, such as decide.example.org/mendari/{suffix}: 1 to "
            "255 printable ASCII characters with no space or +, not starting with mendari."
        ) from None
