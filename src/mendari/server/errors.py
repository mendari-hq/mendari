# SPDX-License-Identifier: Apache-2.0
"""How the server answers an error, and the handlers that give those answers.

`{"error", "detail"}` on Mendari's own API; an OperationOutcome on FHIR routes (`fhir_route`,
`operation_outcome`); a page where a browser is signing in or was launched from an EHR
(`page_route`); OAuth's shape at the token endpoint (`error_response`, `limited_response`,
`unavailable_response`). A Mendari error's status is its type's (`_STATUS`), a provider's its
code's (`_PROVIDER_STATUS`). `add_error_handlers` registers the handlers: a Mendari error, a
request FastAPI refuses (answered without the `input` it would echo), an HTTP error, and a bug,
which is a `500` that says nothing about the input.

Work that cannot be done now (`Unavailable`) is a `503` in the route's own shape
(`unavailable_response`), whether the guard meets it or a route does: OAuth's
`temporarily_unavailable` at the token endpoint, a page for a browser signing in or launched,
an OperationOutcome on FHIR routes (`transient`; `no-store` for a store that writes nothing,
FHIR R4's code for a persistent store that is unavailable; `processing` for `PartlyDone`, which
is not to be sent again unchanged), else JSON (CDS Hooks give an error no body of their own).
A wait on the database that ran out (`StoreBusy`, ADR-0029), work that calls a model refused for
want of a slot (`Overloaded`), and work a stop cut short (`Stopping`), a wait for a connection to
the services the server calls (`ConnectionsFull`) or a host short of what a connection needs
(`OutOfResources`), carry a `Retry-After` drawn between 1 and 3 s (`retry_after_busy`): a fixed
time would bring back together the callers that failed together; work a daily count cut short
(`Exhausted`) is a `429` until midnight, and one its own account's rate limit cut short
(`AccountRefused`) a `429` with the provider's own time (`provider_s`: a minute where it named
none). The security log says `store.busy` with the wait that ran out, `decide.unrecorded` for a
decision made and not recorded (`DecisionUnrecorded`), or `eval.unrecorded` for an evaluation
run and not kept (`EvaluationUnrecorded`, `EvaluationCut`).

**A `503` with a `Retry-After` kept nothing of the request** (`answered`): the guard keeps a
record of what each request's route commits (`core/db.py` `keeping`), and a busy store met
after the route kept part of its work is answered `PartlyDone`, with no `Retry-After` (its
callers would send it again) and words that say part of it was done (`store.partial` in the
security log), unless the route says what was done in its own shape first.
"""

from __future__ import annotations

import math
import random
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, get_args

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from mendari.core import clock
from mendari.core.db import kept
from mendari.core.https_only import is_local_host
from mendari.errors import (
    AccountRefused,
    AgentNotFoundError,
    AgentValidationError,
    AuthError,
    CdsHooksError,
    ClientError,
    ConnectionsFull,
    Cut,
    DecisionUnrecorded,
    EffectRefused,
    EvaluationCut,
    EvaluationUnrecorded,
    Exhausted,
    FhirError,
    FhirStructureError,
    InputRefused,
    InvitationRefused,
    JobCaseUnfinished,
    JobPaused,
    JobWaiting,
    LabelError,
    LookupUnavailable,
    MendariError,
    NoAssignment,
    NoteError,
    OutOfResources,
    Overloaded,
    PartlyDone,
    PrefetchRequired,
    ProviderError,
    ReviewError,
    ScopeError,
    SmartError,
    Stopping,
    StoreBusy,
    TokenRefused,
    Unavailable,
    UnknownCard,
    WorkflowRunConflict,
    WorkflowRunRefused,
    WritesRefused,
)
from mendari.server import security_log
from mendari.server.backend_services import TOKEN_PATH, oauth_error, throttled, unavailable
from mendari.server.headers import HSTS, SECURITY_HEADERS
from mendari.server.limits import RateLimited
from mendari.server.smart_routes import error_page

_STATUS = {
    AgentNotFoundError: 404,
    ReviewError: 409,
    EffectRefused: 409,  # a start or a receipt refused (ADR-0037, section 5), with its reason
    TokenRefused: 422,
    WorkflowRunConflict: 409,
    WorkflowRunRefused: 422,
    InputRefused: 422,  # nested past the bound (`core/nesting.py`): nothing of it was kept
    NoteError: 422,
    FhirStructureError: 400,  # before FhirError: the first match wins
    PrefetchRequired: 412,  # CDS Hooks 2.0: neither the prefetch nor a fhirServer to read it from
    FhirError: 422,
    AgentValidationError: 422,
    ScopeError: 422,
    ClientError: 422,
    NoAssignment: 404,  # unknown, another's or closed: one answer (a grader's route)
    LabelError: 422,  # names the criterion, never the value
    CdsHooksError: 400,
    UnknownCard: 404,  # card feedback: unknown, another's or another caller's, one answer
    RateLimited: 429,
    # This instance writes nothing to its database (ADR-0028): an older schema nobody told it to
    # migrate, or a newer release's fence. Not the caller's: another instance may take it.
    WritesRefused: 503,
    # A wait on the database ran out (ADR-0029): nothing was changed, and trying again is safe.
    StoreBusy: 503,
    # As much work that calls a model as this process runs at once (ADR-0029): refused at once.
    Overloaded: 503,
}
# The least and the most `Retry-After` a busy store's 503 gives, in whole seconds.
BUSY_RETRY_S = (1, 3)
# The `Retry-After` of work that a service's rate limit on this deployment's own account cut short
# (`AccountRefused`) where the provider named no time of its own: providers count their limits by
# the minute (requests and tokens a minute). And the longest one sent: a day.
RATE_LIMIT_RETRY_S = 60
LONGEST_RETRY_S = 86_400
# A provider that cannot answer: not set up here, or the upstream service failed; never a client
# error.
_PROVIDER_STATUS = {
    "not_configured": 503,
    "credential_unavailable": 503,
    "insufficient_credit": 503,
    "budget_exhausted": 429,
    "quota_exhausted": 429,
    "invalid_input": 400,
}
_PROVIDER_UPSTREAM = 502
# A provider's failure for a daily count that ran out: it starts over at local midnight.
_SPENT = ("budget_exhausted", "quota_exhausted")
# FHIR routes answer errors with an OperationOutcome: its issue type, by HTTP status.
_FHIR_ROUTE = re.compile(r"^/(fhir/|api/agents/[^/]+/[^/]+/fhir/)")


def fhir_route(path: str) -> bool:
    """Whether `path` is a FHIR route: under `/fhir/`, or an agent's `fhir/decide`. FHIR routes
    take and answer FHIR R4 JSON only, and answer an error with an OperationOutcome."""
    return _FHIR_ROUTE.match(path) is not None


_ISSUE_TYPE = {
    400: "invalid",
    401: "login",
    403: "forbidden",
    404: "not-found",
    405: "not-supported",
    408: "timeout",
    409: "conflict",
    413: "too-costly",
    422: "processing",
    429: "throttled",
    502: "transient",
    503: "not-supported",
}


def identified(body: dict[str, Any]) -> dict[str, Any]:
    """A JSON error body with the request's id (`X-Request-Id`), for a person to quote."""
    rid = security_log.request_id()
    return body if rid is None else {**body, "request_id": rid}


def error_response(path: str, status: int, error: MendariError) -> JSONResponse:
    """`{"error", "detail"}` on Mendari's own API (and an invitation refusal's `reason`); an
    OperationOutcome on FHIR routes. A
    sign-in refusal carries its `WWW-Authenticate` challenge, a `429` its `Retry-After`."""
    asked = error.challenge if isinstance(error, AuthError) else None
    headers = {"WWW-Authenticate": asked} if asked else {}
    headers.update(retry_headers(error))
    if not fhir_route(path):
        name = error.error if isinstance(error, JobPaused) else type(error).__name__
        said: dict[str, Any] = {"error": name, "detail": str(error)}
        if isinstance(error, InvitationRefused | EffectRefused | TokenRefused):  # a fixed code
            said["reason"] = error.reason
        if isinstance(error, EffectRefused) and error.start_id is not None:
            said["start_id"] = error.start_id
        if isinstance(error, JobWaiting):  # the seconds to wait, for a caller that reads no header
            said["retry_after"] = provider_s(error.turned.named_s)
        if getattr(error, "paid_again", False):
            said["paid_again"] = True
        return JSONResponse(identified(said), status, headers=headers)
    if isinstance(error, FhirStructureError):
        return operation_outcome(status, [{"code": "structure", **i} for i in error.issues])
    code = _ISSUE_TYPE.get(status, "processing")
    if isinstance(error, AgentNotFoundError):
        code = "not-found"
    if isinstance(error, StoreBusy | Overloaded | Stopping | ConnectionsFull | OutOfResources):
        code = "transient"
    if isinstance(error, WritesRefused):
        code = "no-store"  # FHIR R4: the persistent store is unavailable (a kind of transient)
    if isinstance(error, PartlyDone):
        code = "processing"  # sent again unchanged, it could do twice what was done
    return operation_outcome(status, [{"code": code, "diagnostics": str(error)}], headers)


def retry_after_busy() -> int:
    """A busy store's `Retry-After`: drawn at random between 1 and 3 s, so that callers refused
    together do not come back together."""
    least, most = BUSY_RETRY_S
    return random.randint(least, most)


def provider_s(named: float | None) -> int:
    """The `Retry-After` of work this deployment's own model account's rate limit stopped: the
    provider's own time, in whole seconds (rounded up, a day at most), or a minute where it
    named none: providers count their limits by the minute."""
    if not named or named <= 0:
        return RATE_LIMIT_RETRY_S
    return min(math.ceil(named), LONGEST_RETRY_S)


def retry_headers(error: MendariError) -> dict[str, str]:
    """`Retry-After` (and `no-store`, so no cache keeps the refusal) for a rate limit, for a
    daily budget or quota, which start over at local midnight (and work one cut short,
    `Exhausted`), for work a service's rate limit on this deployment's own account cut short,
    or a job waits for (the provider's own time, a minute where it named none: `provider_s`),
    and for a busy store, a full process, work a stop cut short, a wait for a connection
    to the services the server calls and a host short of what one needs (drawn between 1 and 3
    s: sent again, another instance takes it, or this one once it has room). None where asking
    again soon changes nothing (a store that writes nothing, the deployment's own egress or
    credentials, which a person sets right), and none where it would pay again for calls already
    paid (a job's slice cut part-way through a case, or whose save could not keep its cases:
    `paid_again`), so that no client sends it again by itself (re-check 8, R8-2)."""
    if getattr(error, "paid_again", False):
        return {}
    cause = error.cause if isinstance(error, EvaluationCut) else error
    spent = isinstance(error, ProviderError) and error.code in _SPENT
    if isinstance(error, RateLimited):
        seconds = error.retry_after
    elif spent or isinstance(cause, Exhausted):
        seconds = clock.seconds_until_tomorrow()
    elif isinstance(cause, AccountRefused) and cause.reason == "rate_limited":
        seconds = provider_s(cause.turned.named_s if cause.turned is not None else None)
    elif isinstance(error, JobWaiting):
        seconds = provider_s(error.turned.named_s)
    elif isinstance(
        cause,
        StoreBusy | Overloaded | Stopping | ConnectionsFull | OutOfResources | LookupUnavailable,
    ):
        seconds = retry_after_busy()
    else:
        return {}
    return {"Retry-After": str(seconds), "Cache-Control": "no-store"}


def log_busy(error: StoreBusy) -> None:
    """The security log's line for a busy store's 503: `store.busy` with the wait that ran out;
    for a decision made and not recorded, `decide.unrecorded` with its id, the wait, and the
    remote calls whose usage the ledger could not keep either (`count`; 0: it kept them); for
    an evaluation run and not kept, `eval.unrecorded` with the wait and that count."""
    if isinstance(error, DecisionUnrecorded):
        security_log.event(
            "decide.unrecorded",
            outcome="error",
            reason=error.wait,
            ids=[error.decision_id],
            count=error.calls_unkept,
        )
        return
    if isinstance(error, EvaluationUnrecorded):
        security_log.event(
            "eval.unrecorded", outcome="error", reason=error.wait, count=error.calls_unkept
        )
        return
    security_log.event("store.busy", outcome="error", reason=error.wait)


def log_cut(error: EvaluationCut) -> None:
    """The security log's line for an evaluation the deployment cut short (ADR-0029, point 4):
    `eval.unrecorded` with what cut it (`errors.CutReason`: `stop`, `budget_exhausted`,
    `quota_exhausted`, `connections`, `resources`, `outbound`, or the deployment's own account
    refused: `credential_unavailable`, `insufficient_credit`, `rate_limited`, `unreadable`) and,
    as `count`, the remote calls whose usage the ledger could not keep either."""
    security_log.event(
        "eval.unrecorded", outcome="error", reason=error.reason, count=error.calls_unkept
    )


def log_waiting(seconds: int) -> None:
    """The security log's line for an evaluation job that waits at this deployment's own model
    account's rate limit (ADR-0029, point 4): `eval.waiting`, with the provider's own time
    (`seconds`, as `count`), after which the job goes on."""
    security_log.event("eval.waiting", reason="rate_limited", count=seconds)


def log_job(error: JobWaiting | JobCaseUnfinished) -> None:
    """The security log's line for an evaluation job's slice that ended at this deployment's own
    model account's rate limit (ADR-0029, point 4): `eval.waiting` for one that goes on after
    the provider's own time (`log_waiting`; a slice that kept cases says the same from its
    route, `server/store_routes.py`), `eval.unrecorded` for a case it had paid calls for and
    dropped (`rate_limited`; as `count`, the remote calls whose usage the ledger could not keep
    either); and for one the slice's own time ended part-way, at a wait on its database
    (`time`, re-check 8, R8-1)."""
    if isinstance(error, JobWaiting):
        log_waiting(provider_s(error.turned.named_s))
        return
    reason = "rate_limited" if error.turned is not None else "time"
    security_log.event("eval.unrecorded", outcome="error", reason=reason, count=error.calls_unkept)


def answered(error: Unavailable) -> Unavailable:
    """What a request is answered for work that cannot be done now: `error`, unless it is a
    busy store, or work the deployment cut short (`Cut`, `EvaluationCut`), met after the
    request's route kept part of its work (`core/db.py` `kept`), which is answered `PartlyDone`
    (no `Retry-After`), and said in the security log (`store.partial`, with the wait or the
    cut's reason). So an answer with a `Retry-After` never answers a request that kept
    anything."""
    if isinstance(error, StoreBusy):
        reason: str = error.wait
    elif isinstance(error, Cut | EvaluationCut):
        reason = error.reason
    else:
        return error
    if not kept():
        return error
    security_log.event("store.partial", outcome="error", reason=reason)
    return PartlyDone(reason, busy=isinstance(error, StoreBusy))


def page_route(path: str) -> bool:
    """Whether `path` answers a browser: one signing in or launched from an EHR, under `/auth/`
    or `/smart/`, but the token endpoint, which machines call (OAuth's shape)."""
    return path.startswith(("/auth/", "/smart/")) and path != TOKEN_PATH


def limited_response(path: str, error: RateLimited) -> Response:
    """A `429` in the shape the route speaks: OAuth's at the token endpoint, a page for a
    browser signing in or launched from an EHR, an OperationOutcome on FHIR routes, else JSON.
    Always with `Retry-After` and `no-store`."""
    if path == TOKEN_PATH:
        return oauth_error(throttled(error.retry_after))
    if page_route(path):
        page = error_page(
            f"Too many sign-ins from your network: try again in {error.retry_after} s.", 429
        )
        page.headers.update(retry_headers(error))
        return page
    return error_response(path, 429, error)


def unavailable_response(path: str, error: Unavailable) -> Response:
    """A `503` for work that cannot be done now (`Unavailable`: a busy store, a full process, a
    store that writes nothing), in the shape the route speaks, wherever it was met: OAuth's
    `temporarily_unavailable` at the token endpoint, a page for a browser signing in or launched
    from an EHR, an OperationOutcome on FHIR routes, else JSON. With `Retry-After` and
    `no-store` where trying again soon can work (`retry_headers`): never once the request kept
    part of its work (`answered`). A busy store's is logged (`log_busy`) by whoever met it.
    Its status is the refusal's (`Unavailable.status`): `503`, or `429` for work a daily count
    cut short."""
    error = answered(error)
    if path == TOKEN_PATH:
        seconds = retry_headers(error).get("Retry-After")
        return oauth_error(unavailable(None if seconds is None else int(seconds)))
    if page_route(path):
        page = error_page(str(error), error.status)
        page.headers.update(retry_headers(error))
        return page
    return error_response(path, error.status, error)


def operation_outcome(
    status: int, issues: list[dict[str, str]], headers: Mapping[str, str] | None = None
) -> JSONResponse:
    """A FHIR R4 OperationOutcome of `error` issues ({code, diagnostics, expression?})."""
    body = {
        "resourceType": "OperationOutcome",
        "issue": [
            {
                "severity": "error",
                "code": issue["code"],
                "diagnostics": issue["diagnostics"],
                **({"expression": [issue["expression"]]} if issue.get("expression") else {}),
            }
            for issue in issues
        ],
    }
    return JSONResponse(
        body, status, headers=dict(headers or {}), media_type="application/fhir+json"
    )


def declared_names(annotation: Any, seen: set[type] | None = None) -> Iterator[str]:
    """The name, and the alias, of every field of every model under an annotation."""
    seen = set() if seen is None else seen
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if annotation in seen:
            return
        seen.add(annotation)
        for name, field in annotation.model_fields.items():
            yield name
            yield from (
                alias for alias in (field.alias, field.validation_alias) if isinstance(alias, str)
            )
            yield from declared_names(field.annotation, seen)
    for inner in get_args(annotation):
        yield from declared_names(inner, seen)


def own_words(loc: Sequence[Any], request: Request) -> list[Any]:
    """Where a request was invalid (a validation error's `loc`), in the API's own words only:
    the place (`body`, `query`, `path`), positions, and under a body the names the route's own
    model declares. A key the caller made up (one the model does not take, a key of a map) is
    left out, with a union's branch: an error repeats no value it was sent, and a key is one."""
    if not loc or loc[0] != "body":
        return list(loc)  # a parameter's name is the route's
    field = getattr(request.scope.get("route"), "body_field", None)
    names = set() if field is None else set(declared_names(field.field_info.annotation))
    return ["body", *(part for part in loc[1:] if isinstance(part, int) or part in names)]


def add_error_handlers(app: FastAPI, *, csp: str) -> None:
    """Register the handlers. `csp` is the dashboard's Content-Security-Policy: the answer to
    an unexpected error sets it itself."""

    @app.exception_handler(MendariError)
    async def _error(request: Request, error: MendariError) -> Response:
        if isinstance(error, Unavailable):  # work that cannot be done now: the route's 503
            if isinstance(error, StoreBusy):
                log_busy(error)
            elif isinstance(error, EvaluationCut):
                log_cut(error)
            elif isinstance(error, JobWaiting | JobCaseUnfinished):
                log_job(error)
            return unavailable_response(request.url.path, error)
        status = next((code for kind, code in _STATUS.items() if isinstance(error, kind)), 400)
        if isinstance(error, SmartError | AuthError):
            status = error.status
        if isinstance(error, ProviderError):
            status = _PROVIDER_STATUS.get(error.code, _PROVIDER_UPSTREAM)
        if page_route(request.url.path):
            page = error_page(str(error), status)
            page.headers.update(retry_headers(error))
            return page
        return error_response(request.url.path, status, error)

    @app.exception_handler(RequestValidationError)
    async def _invalid_request(request: Request, error: RequestValidationError) -> Response:
        """FastAPI's 422, without the `input` and `ctx` it would echo, and with no key in `loc`
        but the route's own (`own_words`): a request body can carry case text, and errors end up
        in logs and browser consoles."""
        problems = [
            {
                "type": e.get("type"),
                "loc": own_words(e.get("loc", ()), request),
                "msg": e.get("msg"),
            }
            for e in error.errors()
        ]
        if fhir_route(request.url.path):
            issues = [
                {
                    "code": "structure",
                    "expression": ".".join(map(str, p["loc"][1:])) or "body",
                    "diagnostics": str(p["msg"]),
                }
                for p in problems
            ]
            return operation_outcome(400, issues)
        return JSONResponse(identified({"detail": problems}), 422)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, error: StarletteHTTPException) -> Response:
        if fhir_route(request.url.path):
            code = _ISSUE_TYPE.get(error.status_code, "processing")
            issue = {"code": code, "diagnostics": str(error.detail)}
            return operation_outcome(error.status_code, [issue], error.headers)
        body = identified({"detail": error.detail})
        return JSONResponse(body, error.status_code, error.headers)

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, error: Exception) -> Response:
        """A bug: a JSON 500 that says nothing about the input (the security log has its type
        and frames). It is answered outside the middleware, so it sets the security headers and
        the request id itself."""
        rid = getattr(request.state, "request_id", None)
        headers = {
            **SECURITY_HEADERS,
            "Content-Security-Policy": csp,
            "Cross-Origin-Embedder-Policy": "require-corp",
            "Cache-Control": "no-store",
            **(
                {"Strict-Transport-Security": HSTS}
                if not is_local_host(request.url.hostname)
                else {}
            ),
            **({"X-Request-Id": rid} if rid else {}),
        }
        if fhir_route(request.url.path):
            issue = {"code": "exception", "diagnostics": "internal error"}
            return operation_outcome(500, [issue], headers)
        body = {"error": "InternalError", "detail": "internal error"}
        return JSONResponse({**body, **({"request_id": rid} if rid else {})}, 500, headers=headers)
