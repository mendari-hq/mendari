# SPDX-License-Identifier: Apache-2.0
"""The security log: one JSON line per request and per security event, on stdout (ADR-0005).

Vercel keeps stdout as the function's runtime log, and a self-hosted install sends it to the
site's own log system (a container's stdout is collected by Docker, Kubernetes or journald), so
nothing here needs a table: what must last for years (who read an input, who changed a key, a
client or an approval) is in the hash chain already; this is for incident response.

**Fields come from an allow-list** (`FIELDS`), and anything else is dropped by the formatter:
`ts`, `event`, `outcome`, `reason` (a fixed code), `request_id`, `method` (one a server knows,
else `_OTHER`: a client may send any word as one), `route` (the route's
template, `/api/audit/{decision_id}`: never the raw path or its query), `status`, `actor` (a
`Principal.id`: `user:<hash>`, `key:<id>`, `client:<id>`, `ehr:<hash>` (an EHR launch),
`cds:<id>` (a CDS client's verified token), `open` or `anonymous`), `org`, `ip`,
`ids` (decision, key, client or approval ids; a grading round's id only, never an item's, an
assignment's or a grade's), `count`, `latency_ms`, on an access line `lock_wait_ms` and
`lock_held_ms` (below), and for an unhandled
exception its `error` type and `frames` (file, line, function). Never a credential, a token, an
assertion, a query value, a body, a header, an exception's message or case text: none of them is
a field. Values are JSON-escaped, so a newline in a claim cannot start a forged line.

**The request id** is Vercel's `x-vercel-id` on Vercel, else the client's `X-Request-Id` when it
looks like one (`^[A-Za-z0-9._:-]{8,128}$`; anything else could inject into logs), else a new
uuid4. Every response carries it as `X-Request-Id`, and JSON errors on `/api` as `request_id`, so
a person can quote it and the line be found.

**Access lines** (`event: request`): one per `/api`, `/fhir`, `/cds-services`, `/auth` and
`/smart` request, refused ones included, but not `/api/health`, `/api/health/live` and
`/api/health/ready`
(probes) or static files. Where the agent registry is mounted (`MENDARI_REGISTRY=on`, LP-19d),
one per `/registry/` request too, with the registry's own route template under the mount
(`/registry/v1/agents/{namespace}/{name}`) and `anonymous` as its actor: the engine reads no
credential there, and a publisher token is never a field. An access line whose request opened
exclusive sessions of the audit chain's store says what they waited for the chain's lock and
held it, in milliseconds, summed (`lock_wait_ms`, `lock_held_ms`, ADR-0033: from the server's
own clock where a decision's record gives it, else from the client's), so that a deployment's
log drain can sum the lock's share of each second across every instance with no SDK. A
session the lock refused counts, with its wait and no hold; one whose write's answer was cut
counts its wait, its hold not being known; the registry's own lock is not the chain's, and
none of its sessions counts (`core/db.py`, `LockTimes`).

**Events**: `auth.signin.ok|refused`, `auth.logout`, `auth.credential.refused` (memberships
mode adds the reason `no_organization_record`; a CDS client's token refused, `cds_<reason>`,
with the client its `iss` names as `cds:<id>` once it names one), `auth.permission.refused`
(and the reasons `no_organization`, `org_changed`, `not_a_member`, `cds_only`,
`cds_fhir_server_not_registered` and `open_mode_remote`: open mode's CDS Hooks services asked
from another machine), `cds.jwks.refused` (a CDS client's keys could not be
fetched, `unreachable`, or were not public signing keys, `invalid_keys`),
`auth.organization.selected` and `auth.access.requested` (memberships mode: a person choosing
one of their organizations, and asking to join one, refused as `unknown_organization`, `member`
or `open_requests`),
`auth.invitation.accepted` (memberships mode, refused as `unverified`, `invalid`,
`other_address` or `member`, with no organization),
`admin.invitation.created|revoked`, `admin.membership.roles_changed|removed` and
`admin.access.granted|refused` (an organization's administrators managing its people),
`auth.origin.refused` (another site's request, server/origin.py; or `cds_origin`, a CDS
client's token from a page on an origin that is not the client's, with its `cds:<id>`),
`auth.token.issued|refused`, `smart.launch.ok|refused` (an EHR launch that starts a session,
with its `ehr:<hash>` and, with sign-in on, its organization; or one that does not:
`state_unknown`, `browser`, `token`, `id_token`, `issuer`, `unregistered`, `user_type` and the
like, server/smart_routes.py), `ratelimit.hit` (once per bucket until it has room again),
`quota.reached` (an organization's quota, with the metric as its reason; or a principal's
daily cap, reason `principal_decisions`, once a day per principal per instance),
`admin.key.created|rotated|revoked` (a rotation names the old key and its
replacement), `auth.key.replaced_used` (a rotated key used during its overlap, once per instance),
`admin.registry_namespace.claimed`, `admin.registry_key.added` and
`admin.registry_token.created|revoked` (an organization's administrators in the agent registry
under the engine, LP-19d: the namespace, the key's id or the token's id, never a token),
`admin.registry_claim.approved|refused`, `admin.registry_namespace.publisher_type_set` and
`admin.registry_agent.reviewed|recalled|deleted` (the registry's reviewers, LP-19e: the
reviewer's id, the review organization, and the namespace or `namespace/name@version`),
`admin.client.registered|keys_replaced|revoked`, `governance.approved|revoked`,
`registry_agent.approved|revoked`, `eval.run`,
`export.audit|audit.administrative|feedback`, `phi.inputs.read` (decision ids and a count),
`written.item.read` (a grader shown their next text of a grading round of written output,
ADR-0025: the round's id) and `written.graded` (their grades recorded: the round's id; or
refused as `no_assignment`, with no id), `store.pull.added|refused`
(a version added to an organization's agent store from the deployment's registry,
`server/hub_routes.py`: its digest; or refused as `not_listed`, `key_changed`, `verification`,
`unreachable`, `registry_answer`, `phi` or `checks`, with no id and never the registry's words),
`admin.connection.set|cleared|checked|refused|origin_allowed` (an agent's connection, ADR-0021:
the agent's id and who acted; never its address or its token; a refusal's reason is `checks`,
`origin_not_listed`, `not_operator` or `no_operator_named` (the deployment names no operator
organization, so nobody may allow an origin); `origin_allowed` is an operator allowing an origin
the deployment's list does not name), `auth.first_admin.granted|ignored` (the first-administrator
setting, ADR-0022: it made its administrator, once, with the membership's id; or its address
signed in to a database that no longer takes it), `system.audit.verified`, `audit.order`
(the scheduled checkpoint's verification found a decision or a release past a stop, ADR-0037:
the decisions' ids and a count; `error` for one since `mendari-engine/4`, else `legacy`),
`log.order|untrusted|clock|lagging` (the engine's log, ADR-0039: what its integrator found wrong,
each once an episode and alerted; the kind's last word as the reason, never an event's content),
`alert.unsent` (an alert of the log's that could not be sent or recorded: the error's type),
`system.alert.tested` and `system.ehr.checked` (an operator's actions, `server/system_routes.py`:
who acted and whether it passed), `system.run.unrecorded` (a scheduled job's run could not be
recorded: the error's type), `store.busy` (a wait on the database ran out, ADR-0029: the wait,
`lock`, `statement`, `idle`, `connection` or `row`, a row another transaction held, refused at
once), `decide.shed` (work that calls a model refused for want of a slot, `slots`, or its
organization's share, `org_share`), `decide.unrecorded` (a
decision made and not recorded: its id, the wait, and as `count` the remote calls whose usage the
ledger could not keep either), `eval.unrecorded` (an evaluation, or a job's slice, run and not kept:
a busy store stopped one of its remote calls, or its report could not be saved, with the wait; or
the deployment cut it short, with `stop`, `budget_exhausted`, `quota_exhausted`, `connections`,
`resources`, `outbound`, or its own account or credential refused, `credential_unavailable`,
`insufficient_credit`, `rate_limited` or `unreadable`: `errors.CutReason`; and the same
`count`), `store.partial` (a request answered after it changed something, its store then
busy, with no `Retry-After`: the wait), `stop.cut` (a stop's drain and its margin over with
requests still running, cancelled unanswered: as `count`, how many), and `error.unhandled`.

**Written once a turn** under `mendari serve`: each write and flush lets the worker threads take
the interpreter's lock from the event loop, which then waits for it, and everything ready in the
same turn waits too. A refused request alone makes two lines. So what the loop's thread logs in
one turn is one write, as the next turn begins (`one_write_a_turn`). No line changes, nor their
order. A stop writes every line. A process killed outright (SIGKILL, a crash) loses those of its
last turn, where it could lose the one being written.

**Library loggers** that would log a URL or a connection at INFO (httpx, psycopg's pool: see
`QUIETED`) keep only warnings: on Vercel the runtime gives the root logger INFO and a handler.

**Unhandled exceptions** are logged as their type and stack frames. Under PHI mode `hash` or
`encrypt` the exception that reaches the server (and its own traceback print) is replaced by
one that names only the type, since a message can quote the input; in `off` mode (synthetic
data) the server prints it as before.

**A span and two measurements** for each request, the health probes excepted, where a
deployment listens for them (`core/telemetry.py` `server_request`, ADR-0031): the method, the
route's template and the status, as the access line has them, and the organization of the
principal the guard let through. A caller's `traceparent` is read here, and nothing else of its
trace. In every PHI mode the span names an unhandled exception by its type alone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import threading
import traceback
import uuid
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from contextvars import ContextVar
from typing import Any, Literal, TextIO

from starlette.requests import Request
from starlette.routing import BaseRoute, Match, Mount
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mendari.core import clock
from mendari.core.db import LockTimes, timing_the_lock
from mendari.core.telemetry import UNOBSERVED, Observed, http_method, server_request

LOGGER = "mendari.security"
FIELDS = (
    "ts",
    "event",
    "outcome",
    "reason",
    "request_id",
    "method",
    "route",
    "status",
    "actor",
    "org",
    "ip",
    "ids",
    "count",
    "latency_ms",
    "lock_wait_ms",
    "lock_held_ms",
    "idempotency",
    "error",
    "frames",
)
Outcome = Literal["ok", "refused", "limited", "invalid", "error"]
REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
LOGGED_PREFIXES = ("/api/", "/fhir", "/cds-services", "/auth/", "/smart/")
NOT_LOGGED = frozenset({"/api/health", "/api/health/live", "/api/health/ready"})
MAX_IDS = 500  # the largest page a route answers
MAX_FRAMES = 30
MAX_TEXT = 200  # any one string value: a reason, an id, a route
# Libraries that log a URL or a connection at INFO: httpx every request's URL (a FHIR read's
# Patient id, the alert webhook's secret path), the pool its connections. On Vercel the runtime
# sets the root logger to INFO with its own handler, which would print them all.
QUIETED = ("httpx", "httpcore", "httpx2", "httpcore2", "psycopg.pool")

_request: ContextVar[dict[str, Any] | None] = ContextVar("mendari_request", default=None)
logger = logging.getLogger(LOGGER)


class _Stdout(logging.StreamHandler[TextIO]):
    """stdout as it is when a line is written, not when the handler was made (a test's capture,
    a runtime that swaps it), like logging's own last-resort handler does for stderr.

    Each line is one write and flush, unless a server has its event loop's lines written by
    turns (`one_write_a_turn`): those wait for the turn to end and go as one. Another thread's
    line is written at once, after any that wait, so the log keeps the order its lines were
    made in."""

    def __init__(self) -> None:
        super().__init__(sys.stdout)
        self.held: list[tuple[str, logging.LogRecord]] = []
        # The loop whose lines are held, and its thread.
        self.turns: tuple[asyncio.AbstractEventLoop, int] | None = None

    @property
    def stream(self) -> TextIO:
        return sys.stdout

    @stream.setter
    def stream(self, value: TextIO) -> None:
        pass

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.held.append((self.format(record) + self.terminator, record))
            loop, thread = self.turns or (None, None)
            if loop is None or thread != threading.get_ident() or not loop.is_running():
                self.flush()
            elif len(self.held) == 1:
                loop.call_soon(self.write_held)
        except Exception:
            self.handleError(record)

    def write_held(self) -> None:
        """Write what is held, if anything is. A stdout that fails is said on stderr and raised
        to nobody, as for a line written at once: neither the loop nor the server's stop is to
        end for it."""
        if held := self.held:  # `flush` takes the list and never empties it
            try:
                self.flush()
            except Exception:
                self.handleError(held[0][1])

    def flush(self) -> None:
        """Write what is held (`logging.shutdown` calls it as the process exits)."""
        self.acquire()
        try:
            held, self.held = self.held, []
            if held:
                self.stream.write("".join(line for line, _ in held))
            super().flush()
        finally:
            self.release()


class _JsonLines(logging.Formatter):
    """A record's `fields` as one JSON object on one line: allow-listed keys only."""

    def format(self, record: logging.LogRecord) -> str:
        fields = getattr(record, "fields", {})
        line = {key: fields[key] for key in FIELDS if fields.get(key) is not None}
        return json.dumps(line, ensure_ascii=True, separators=(",", ":"), default=str)


def configure() -> None:
    """Give the security logger its own stdout handler, once: INFO and up, and not passed on to
    the root logger, whose handlers (if a host configures any) would print it again, in their
    own format. Idempotent: `create_app` calls it for every app. The `QUIETED` libraries keep
    only their warnings and errors, whatever level the host gives the root logger."""
    for name in QUIETED:
        logging.getLogger(name).setLevel(logging.WARNING)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.disabled = False  # a dictConfig that disables existing loggers must not mute this
    if not any(isinstance(handler, _Stdout) for handler in logger.handlers):
        handler = _Stdout()
        handler.setFormatter(_JsonLines())
        logger.addHandler(handler)


configure()


def one_write_a_turn(loop: asyncio.AbstractEventLoop | None) -> None:
    """From here on the lines made on `loop`'s thread, which is this one, are written once for
    each turn of the loop; None: each at once again, those held first. For the process that owns
    its loop from start to stop (`mendari serve`), never an app another server runs: a
    platform may suspend the process between two requests, its last line unwritten."""
    for handler in logger.handlers:
        if isinstance(handler, _Stdout):
            handler.turns = None if loop is None else (loop, threading.get_ident())
            handler.write_held()


def event(
    name: str,
    *,
    outcome: Outcome = "ok",
    reason: str | None = None,
    actor: str | None = None,
    org: str | None = None,
    ids: Iterable[str] | None = None,
    count: int | None = None,
    status: int | None = None,
    route: str | None = None,
    latency_ms: int | None = None,
    lock_wait_ms: float | None = None,
    lock_held_ms: float | None = None,
    idempotency: str | None = None,
    error: str | None = None,
    frames: list[str] | None = None,
) -> None:
    """Write one line; the current request's id, method, route and address are added. The
    parameters are the allow-list: there is no way to pass free text."""
    fields: dict[str, Any] = {
        "ts": clock.utc_iso().replace("+00:00", "Z"),
        **(_request.get() or {}),
        "event": name,
        "outcome": outcome,
        "reason": _text(reason),
        "actor": _text(actor),
        "org": _text(org),
        "ids": None if ids is None else [_text(str(i)) for i in list(ids)[:MAX_IDS]],
        "count": count,
        "status": status,
        "latency_ms": latency_ms,
        "lock_wait_ms": lock_wait_ms,
        "lock_held_ms": lock_held_ms,
        "idempotency": idempotency,
        "error": _text(error),
        "frames": frames,
    }
    if route is not None:
        fields["route"] = _text(route)
    level = logging.WARNING if outcome == "error" else logging.INFO
    logger.log(level, name, extra={"fields": fields})


def request_id() -> str | None:
    """The current request's id (None outside a request)."""
    current = _request.get()
    return None if current is None else current.get("request_id")


def request_route() -> tuple[str, str] | None:
    """The method and matched template, independent of whether the request is logged."""
    current = _request.get()
    if current is None or current["route"] is None:
        return None
    return current["method"], current["route"]


def _text(value: str | None) -> str | None:
    return None if value is None else value[:MAX_TEXT]


def outcome_of(status: int) -> Outcome:
    if status < 400:
        return "ok"
    if status in (401, 403):
        return "refused"
    if status == 429:
        return "limited"
    if status >= 500:
        return "error"
    return "invalid"


def new_request_id(scope: Scope, *, on_vercel: bool) -> str:
    """Vercel's id on Vercel (it matches `proxy.vercelId` in a log drain), else a well-formed
    client `X-Request-Id`, else a new uuid4."""
    headers = {key.decode("latin-1"): value.decode("latin-1") for key, value in scope["headers"]}
    vercel = headers.get("x-vercel-id", "") if on_vercel else ""
    candidates = [vercel, headers.get("x-request-id", "")]
    return next((c for c in candidates if REQUEST_ID.fullmatch(c)), str(uuid.uuid4()))


def _traceparent(scope: Scope) -> str | None:
    """The request's `traceparent` header (W3C Trace Context), when it sent exactly one: two
    are no trace to follow."""
    sent = [value for key, value in scope["headers"] if key == b"traceparent"]
    return sent[0].decode("latin-1") if len(sent) == 1 else None


def route_template(routes: Iterable[BaseRoute], scope: Scope) -> str | None:
    """The template of the route a request is for (its path with `{parameters}`), matched the
    way the router matches, so a request the guard refused has one too; None when no route
    matches (a 404's raw path is not logged). As in the router, the first full match wins, else
    the first route with the path but another method (a 405)."""
    partial = None
    for route in routes:
        match, child = route.matches(scope)
        path = getattr(route, "path", None)
        if match is Match.FULL:
            inner = getattr(getattr(route, "app", None), "routes", None)
            if isinstance(route, Mount) and isinstance(path, str) and inner is not None:
                # An app mounted here (the registry, LP-19d): its own route's template, under
                # the mount's path, never the raw path.
                within = route_template(inner, {**scope, **child})
                return None if within is None else path + within
            return path if isinstance(path, str) else None
        if match is Match.PARTIAL and partial is None and isinstance(path, str):
            partial = path
    return partial


def frames_of(error: BaseException) -> list[str]:
    """Where an exception was raised: `file:line function` for each frame, innermost last, the
    file relative to its package; no source line, no locals."""
    summary = traceback.extract_tb(error.__traceback__)[-MAX_FRAMES:]
    return [f"{_short(frame.filename)}:{frame.lineno} {frame.name}" for frame in summary]


def _short(filename: str) -> str:
    for marker in ("/site-packages/", "/src/"):
        if marker in filename:
            return filename.rsplit(marker, 1)[1]
    return filename.rsplit("/", 1)[-1]


class InternalError(Exception):
    """What reaches the server in place of an unhandled exception under PHI mode `hash` or
    `encrypt`: the original's type, without its message (which can quote the input)."""


class RequestLog:
    """Outermost of Mendari's middleware: gives each request its id, returns it in
    `X-Request-Id`, writes the access line, and logs an unhandled exception without its
    message. `ip_of` reads the caller's address (server/limits.py), `routes` are the app's."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        routes: Callable[[], Iterable[BaseRoute]],
        ip_of: Callable[[Request], str],
        open_mode: bool,
        phi_mode: str,
        on_vercel: bool,
        also_logged: tuple[str, ...] = (),
    ) -> None:
        self.app = app
        # Prefixes logged besides `LOGGED_PREFIXES`: what is mounted only on some deployments.
        self.logged_prefixes = LOGGED_PREFIXES + also_logged
        self.routes = routes
        self.ip_of = ip_of
        self.open_mode = open_mode
        self.quiet_errors = phi_mode in ("hash", "encrypt")
        self.on_vercel = on_vercel

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = clock.perf_counter()
        rid = new_request_id(scope, on_vercel=self.on_vercel)
        # The state is shared with the request objects downstream, and with the exception
        # handler that answers a 500 outside this middleware (`_unexpected`).
        scope.setdefault("state", {})["request_id"] = rid
        path: str = scope["path"]
        logged = path.startswith(self.logged_prefixes) and path not in NOT_LOGGED
        context = {
            "request_id": rid,
            # A method no server knows is the caller's own word: named `_OTHER`, never logged.
            "method": http_method(scope["method"]),
            "route": route_template(self.routes(), scope),
            "ip": self.ip_of(Request(scope)),
        }
        token = _request.set(context)
        status = 500

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [*message.get("headers", []), (b"x-request-id", rid.encode())]
            await send(message)

        observed: AbstractContextManager[Observed] = UNOBSERVED  # a probe: nothing is observed
        if path not in NOT_LOGGED:
            observed = server_request(
                scope["method"],
                context["route"],
                traceparent=_traceparent(scope),
                org=lambda: self.actor(scope)[1],
            )
        lock = LockTimes()
        try:
            # Inside it, so that it sees the exception as it was raised, before it is replaced.
            with observed as seen, timing_the_lock() as lock:
                try:
                    await self.app(scope, receive, send_with_id)
                finally:
                    seen.answered(status)
        except Exception as error:
            status = 500
            event(
                "error.unhandled",
                outcome="error",
                error=type(error).__name__,
                frames=frames_of(error),
                status=500,
            )
            if self.quiet_errors:
                raise InternalError(type(error).__name__) from None
            raise
        finally:
            if logged:
                actor, org = self.actor(scope)
                # The chain's lock as the request's exclusive sessions of the chain's store
                # waited for it and held it, summed (ADR-0033): numbers only, none for a
                # request that asked for it in none.
                took = lock.sessions > 0
                event(
                    "request",
                    outcome=outcome_of(status),
                    status=status,
                    actor=actor,
                    org=org,
                    latency_ms=round((clock.perf_counter() - started) * 1000),
                    lock_wait_ms=round(lock.wait_ms, 3) if took else None,
                    lock_held_ms=round(lock.held_ms, 3) if took else None,
                    # What became of an idempotency key the request sent (ADR-0037): a word of
                    # `server/idempotency.py`'s `OUTCOMES`, never the key.
                    idempotency=scope.get("state", {}).get("idempotency"),
                )
            _request.reset(token)

    def actor(self, scope: Scope) -> tuple[str, str | None]:
        """Who the guard let through (`request.state.principal`), `open` in open mode, else
        `anonymous`: a public route, or a refused request."""
        principal = scope.get("state", {}).get("principal")
        if principal is not None:
            return str(principal.id), None if principal.org is None else str(principal.org)
        return ("open", None) if self.open_mode else ("anonymous", None)
