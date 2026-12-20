# SPDX-License-Identifier: Apache-2.0
"""Idempotency keys on the engine's routes (ADR-0037, sections 2 and 6).

**The rule is one table,** `ROUTES`: each mutating route (`POST`, `PUT`, `PATCH`, `DELETE`) and
each `GET` that writes, by its method and template, with its policy and why:

- `keyed`: the request reserves its key before any work (`core/idempotency.py`), its effect
  commits the key with it, and a resend is answered from the row (a replay rebuilt from the
  record, `409` while another request holds the key, `422` for another request under it);
- `in_write`: the same transaction records the key and the effect as one guarded write;
- `derived`: the CDS hook, whose key, when no header comes, is derived from its `hookInstance`
  (`server/cds_replay.py`), over the call's stable parts only;
- `natural`: the route keys itself on what the request carries (a signed record's nonce, an
  archive's digest, one feedback item's card and time, a scheduled job's day);
- `excluded`: a read, a test post, a session's own setting or ending, OAuth's token endpoint,
  a browser's redirects.

`tests/test_idempotency_routes.py` walks every deployment's routes and the standalone
registry's, and fails on a mutating route not listed here, a listed route that is not there,
and a `GET` that writes and is not listed (measured, not listed by hand).

**The middleware** (`Idempotency`) runs inside the guard, which has signed the caller in and
looked the key up before the model's slot, the rate limit and the daily cap (`look_up_first`:
a replay, or a request another holds, is let through uncharged). For a keyed route it reads the
body, works out the key's hash and the request's fingerprint, and then answers as section 2,
point 6's table says. A request that ran is answered as it was, except where its write found
its key taken (`fenced`, `raced`): then from the row as it stands (a replay, a `422`, or a
`409` with `Retry-After` while another request holds it); where nobody holds it any more (its
row gone, given back or left part way), the request is settled once more as a new one, and a
second time is a `503` with `Retry-After`, never a `409` without a time to wait. A request that
committed nothing releases the key with its ids after upstream work or draft admission.
Other requests with no upstream work can discard an unused reservation.

The fingerprint reads the headers that change what a route does as the query does
(`semantic_query`: `X-Mendari-Shadow`, `X-Mendari-After`).

No key, hash or fingerprint is logged, put in a span, a metric or an error: the access line
says only what became of the key (`OUTCOMES`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, get_args

from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mendari.core import actions, idempotency, store_admin, telemetry, tenancy, upload_lease
from mendari.core.idempotency import (
    Claim,
    Created,
    IdempotencyKeys,
    KeyRefused,
    KeyRow,
    KeyScope,
    Replay,
    claiming,
)
from mendari.core.log.receipts import Receipts
from mendari.errors import (
    MendariError,
    PartlyDone,
    StoreBusy,
    Unavailable,
    WorkflowRunRefused,
)
from mendari.evals import _job_steps
from mendari.log_format import LogRefused
from mendari.providers import deadline
from mendari.server import evaluation_replay, sessions, store_tests
from mendari.server.auth import COOKIE, Auth, InvitationAcceptRequest, OrganizationRequest
from mendari.server.errors import (
    error_response,
    identified,
    log_busy,
    operation_outcome,
    unavailable_response,
)
from mendari.server.shared import principal_of, refuse_links
from mendari.server.smart_replay import SMART_DECIDE, SmartWork

if TYPE_CHECKING:
    from mendari.server.fhir_replay import FhirDecisions, FhirRequest

Policy = Literal["keyed", "in_write", "derived", "natural", "excluded"]
# What became of a request's key, as the access line and the counter say it.
OUTCOMES = ("new", "replayed", "conflict", "mismatch", "takeover", "released", "erased")
HEADER = "idempotency-key"
# Where the guard leaves what its look-up found (a row, or None) for the middleware.
LOOKED = "idempotency_found"
EVALUATION_STARTED = "evaluation_started"
REPLAYED_HEADER = "Idempotent-Replayed"
MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# The tries a request makes to settle its key against others (reserve, fresh read, takeover).
SETTLE_TRIES = 4


@dataclass(frozen=True)
class Route:
    """One route's policy (`ROUTES`): `policy`, why (`reason`: what a replay carries, or why it
    is excluded), what its key's ids name (`result_kind`), the status its answer has, and
    whether it is never shed for its key (a hold checks a busy key in the writer opening)."""

    policy: Policy
    reason: str
    result_kind: str = "record"
    status: int = 200
    never_shed: bool = False
    fhir: bool = False
    registry: bool = False
    store_admin: bool = False
    store_source: str | None = None

    @property
    def admin_write(self) -> bool:
        """People-only administrative operations with a scoped result reader."""
        return self.registry or self.store_admin

    @property
    def store_write(self) -> bool:
        """Signed-in agent store writes with an organization-scoped replay."""
        return self.store_admin or self.store_source is not None

    @property
    def reserved_store(self) -> bool:
        return self.policy == "keyed" and self.store_write

    def key_store(self, request: Request, engine: IdempotencyKeys) -> IdempotencyKeys:
        """Both admission and commit resolve the same store after the optional mount."""
        if self.registry:
            keys: IdempotencyKeys = request.app.state.registry_store.idempotency
            return keys
        return engine


def _registry(operation: str, status: int, reason: str) -> Route:
    return Route("in_write", reason, f"registry.{operation}", status, registry=True)


def _admission(source: str) -> Route:
    return Route(
        "keyed", "the original draft and its checks", store_admin.CREATED, 201, store_source=source
    )


_DECISION = "a decision, rebuilt from its record (ADR-0037, section 2, point 7)"
_JOINING = frozenset({"request_access", "accept_invitation"})
_SIGNED = (
    "natural: a signed record carries its own key (its nonce or its id), and the same nonce is "
    "refused again"
)

ROUTES: dict[tuple[str, str], Route] = {
    # Decisions and actions.
    ("POST", "/api/agents/{namespace}/{name}/decide"): Route("keyed", _DECISION, "decision"),
    ("POST", "/api/agents/{namespace}/{name}/fhir/decide"): Route(
        "keyed", "the original nested decision, proposed Task and receipt", "decision", fhir=True
    ),
    ("POST", "/fhir/$decide"): Route(
        "keyed", "the original collection Bundle and creation Provenance", "decision", fhir=True
    ),
    ("POST", SMART_DECIDE): Route(
        "keyed",
        "the original decision and proposal for this live EHR launch",
        "decision",
        fhir=True,
    ),
    ("POST", "/cds-services/{service_id}"): Route(
        "derived", "one reserved decision per selected order, or a stable hookInstance", "decisions"
    ),
    ("POST", "/api/agents/{namespace}/{name}/actions"): Route(
        "in_write",
        "the proposal and the judgment committed for this particular ask",
        "action",
    ),
    ("POST", "/api/actions/{action_id}/start"): Route(
        "in_write", "the start as first recorded, from its `action.started`", "start"
    ),
    ("POST", "/api/actions/{action_id}/receipt"): Route(
        "in_write", "the receipt as first recorded, from its `action.effected`", "receipt"
    ),
    ("POST", "/cds-services/{service_id}/feedback"): Route(
        "in_write",
        "the ordered coded observations, including earlier matching events",
        "card_feedback",
    ),
    # Holds, reviews, outcomes, feedback, erasure, labelling.
    ("POST", "/api/holds"): Route(
        "in_write", "the hold as set", "hold", status=201, never_shed=True
    ),
    ("DELETE", "/api/holds/{hold_id}"): Route(
        "in_write", "the lift as done (a second lift is no longer `404`)", "lift", status=204
    ),
    ("POST", "/api/review/{decision_id}"): Route(
        "in_write", "the original review and any retrievable note", "review"
    ),
    ("POST", "/api/audit/{decision_id}/outcome"): Route(
        "in_write", "the exact outcome event committed with the key", "outcome"
    ),
    ("POST", "/api/audit/{decision_id}/feedback"): Route(
        "in_write", "the original feedback and any retrievable note", "feedback"
    ),
    ("POST", "/api/audit/{decision_id}/erase"): Route(
        "in_write", "the original group of input and note erasures", "erase"
    ),
    ("POST", "/api/written/labelling/{assignment_id}"): Route(
        "in_write", "the grader's remaining count when the assignment was graded", "grade"
    ),
    # Governance.
    ("POST", "/api/governance"): Route(
        "in_write", "the original approval event", "approval", status=201
    ),
    ("DELETE", "/api/governance/{approval_id}"): Route(
        "in_write", "the original revoke approval event", "revoke_approval", status=204
    ),
    ("POST", "/api/registry-approvals"): Route(
        "in_write", "the original registry approval event", "registry_approval", status=201
    ),
    ("DELETE", "/api/registry-approvals/{approval_id}"): Route(
        "in_write",
        "the original revoke registry approval event",
        "revoke_registry_approval",
        status=204,
    ),
    ("POST", "/api/notice/acknowledge"): Route(
        "in_write", "one acknowledgement per person and version, including a no-op", "notice"
    ),
    # Connections and evaluations.
    ("PUT", "/api/connections/{namespace}/{name}"): Route(
        "in_write", "the original connection revision, without a replaced path", "set_connection"
    ),
    ("DELETE", "/api/connections/{namespace}/{name}"): Route(
        "in_write", "the connection as cleared", "clear_connection", status=204
    ),
    ("POST", "/api/connections/{namespace}/{name}/check"): Route(
        "excluded", "a probe of the service: again is a second check, its purpose"
    ),
    ("POST", evaluation_replay.PATH): Route(
        "keyed", "the original evaluation report, comparison and figures", "evaluation"
    ),
    # The agent store.
    ("POST", "/api/store/agents/{namespace}/{name}/improvement"): Route(
        "keyed",
        "the original improvement dataset metadata and skipped count",
        store_admin.IMPROVEMENT,
        201,
        store_admin=True,
    ),
    ("POST", "/api/store/copies"): _admission("copy"),
    ("POST", "/api/store/datasets"): Route(
        "keyed",
        "the original dataset receipt and checks",
        store_admin.DATASET,
        201,
        store_admin=True,
    ),
    ("POST", "/api/store/jobs"): Route(
        "keyed", "the job as first queued", store_admin.JOB, 201, store_admin=True
    ),
    ("POST", _job_steps.PATH): Route(
        "keyed",
        "the original step, its progress or refusal and wait",
        _job_steps.KIND,
        store_admin=True,
    ),
    ("POST", "/api/store/keys"): Route(
        "in_write", "the original author key registration", "store_key.added", 201, store_admin=True
    ),
    ("DELETE", "/api/store/keys/{key_id}"): Route(
        "in_write", "the original key id and revocation time", "store_key.revoked", store_admin=True
    ),
    ("POST", "/api/store/promotions"): Route(
        "in_write",
        "the original promotion before retirement",
        "store_version.promoted",
        201,
        store_admin=True,
    ),
    ("POST", "/api/store/promotions/{promotion_id}/retire"): Route(
        "in_write", "the promotion as retired", "store_version.retired", store_admin=True
    ),
    ("POST", "/api/store/pulls"): _admission("hub"),
    ("POST", "/api/store/uploads"): Route(
        "in_write", "the original upload receipt", store_admin.BEGUN, 201, store_admin=True
    ),
    ("POST", "/api/store/uploads/{upload_id}/complete"): _admission("complete"),
    ("PUT", "/api/store/uploads/{upload_id}/parts/{n}"): Route(
        "in_write", "the received count at that write", store_admin.PART, store_admin=True
    ),
    ("POST", "/api/store/versions"): _admission("upload"),
    ("DELETE", "/api/store/versions/{digest}"): Route(
        "in_write",
        "the withdrawn draft and its original withdrawal time",
        "store_version.withdrawn",
        store_admin=True,
    ),
    ("POST", "/api/store/versions/{digest}/edits"): _admission("edit"),
    ("POST", store_tests.PATH): Route(
        "keyed",
        "the original pass and fail counts without case details",
        store_admin.TESTS,
        store_admin=True,
    ),
    ("POST", "/api/store/versions/{digest}/proposed-tests/{dataset_id}/{case_id}"): Route(
        "in_write",
        "the original decision on the proposed test",
        store_admin.PROPOSAL,
        store_admin=True,
    ),
    # Accounts.
    ("POST", "/api/auth/access-requests"): Route(
        "keyed",
        "a person's acknowledgement including every masked refusal",
        "request_access",
        status=202,
    ),
    ("POST", "/api/auth/access-requests/{request_id}"): Route(
        "in_write", "the grant and original membership or the refusal", "handle_access_request"
    ),
    ("POST", "/api/auth/invitations"): Route(
        "in_write", "original invitation, with its link shown once", "create_invitation", status=201
    ),
    ("POST", "/api/auth/invitations/accept"): Route(
        "in_write",
        "the original invitation grant without selecting an organization again",
        "accept_invitation",
    ),
    ("DELETE", "/api/auth/invitations/{invitation_id}"): Route(
        "in_write", "the original invitation revocation", "revoke_invitation", status=204
    ),
    ("POST", "/api/auth/keys"): Route(
        "in_write",
        "the issued key's metadata, with its value shown once",
        "create_api_key",
        status=201,
    ),
    ("POST", "/api/auth/keys/{key_id}/rotate"): Route(
        "in_write",
        "the replacement and overlap, with the key shown once",
        "rotate_api_key",
        status=201,
    ),
    ("DELETE", "/api/auth/keys/{key_id}"): Route(
        "in_write", "the original key revocation", "revoke_api_key", status=204
    ),
    ("DELETE", "/api/auth/members/{membership_id}"): Route(
        "in_write", "the membership as ended", "remove_membership", status=204
    ),
    ("PUT", "/api/auth/members/{membership_id}/roles"): Route(
        "in_write", "the roles as assigned on that change", "set_membership_roles"
    ),
    ("POST", "/api/auth/clients"): Route(
        "in_write", "the initial registration and key summaries", "register_client", status=201
    ),
    ("POST", "/api/auth/clients/{client_id}/keys"): Route(
        "in_write", "the key summaries and token count at replacement", "replace_client_keys"
    ),
    ("DELETE", "/api/auth/clients/{client_id}"): Route(
        "in_write", "the original client revocation", "revoke_client", status=204
    ),
    # The registry's people's routes.
    # Only the registry's people routes, using the registry's own chain and key store.
    ("POST", "/api/registry/namespaces"): _registry(
        "claim_namespace", 201, "the original pending, unlisted claim"
    ),
    ("POST", "/api/registry/namespaces/{namespace}/keys"): _registry(
        "add_publisher_key", 201, "the publisher key id and its namespace"
    ),
    ("POST", "/api/registry/review/agents/{namespace}/{name}/{version}"): _registry(
        "review_version", 201, "the review of this digest, even after a later review"
    ),
    ("POST", "/api/registry/review/agents/{namespace}/{name}/{version}/delete"): _registry(
        "delete_version", 200, "the deletion and its version metadata, never the archive"
    ),
    ("POST", "/api/registry/review/agents/{namespace}/{name}/{version}/recall"): _registry(
        "recall_version", 201, "the original signed recall, without signing again"
    ),
    ("POST", "/api/registry/review/namespaces/{namespace}"): _registry(
        "decide_namespace", 200, "the reviewer's original decision and note"
    ),
    ("POST", "/api/registry/review/namespaces/{namespace}/publisher-type"): _registry(
        "set_publisher_type", 200, "the type this request set or confirmed"
    ),
    ("POST", "/api/registry/review/sites/{site_id}"): _registry(
        "decide_site", 200, "the original site decision before any closure"
    ),
    ("POST", "/api/registry/sites"): _registry("register_site", 201, "the initial pending site"),
    ("POST", "/api/registry/sites/{site_id}/keys"): _registry(
        "add_site_key", 201, "the site and key ids at addition"
    ),
    ("DELETE", "/api/registry/sites/{site_id}/keys/{key_id}"): _registry(
        "revoke_site_key", 200, "the site and key ids at revocation"
    ),
    ("POST", "/api/registry/tokens"): _registry(
        "mint_publisher_token", 201, "issuance metadata only, the token is shown once"
    ),
    ("DELETE", "/api/registry/tokens/{token_id}"): _registry(
        "revoke_publisher_token", 204, "the completed revocation, including a no-op"
    ),
    # The registry's own API (standalone, or mounted under /registry).
    ("PUT", "/registry/v1/agents/{namespace}/{name}/{version}"): Route(
        "natural",
        "an existing version is immutable and can return 409 even for the same archive",
    ),
    ("POST", "/registry/v1/agents/{namespace}/{name}/{version}/evaluations"): Route(
        "natural", _SIGNED
    ),
    ("POST", "/registry/v1/agents/{namespace}/{name}/{version}/reports"): Route("natural", _SIGNED),
    ("POST", "/registry/v1/agents/{namespace}/{name}/{version}/yank"): Route("natural", _SIGNED),
    ("POST", "/registry/v1/namespaces/{namespace}/keys"): Route("natural", "publisher key id"),
    ("POST", "/registry/v1/tickets"): Route("natural", _SIGNED),
    ("POST", "/registry/v1/tickets/{ticket_id}/withdraw"): Route("natural", _SIGNED),
    # Scheduled work: keyed by its own design (ADR-0028, point 7).
    ("POST", "/api/internal/backup"): Route(
        "natural", "a backup report updates the last recorded status"
    ),
    ("GET", "/api/internal/checkpoint"): Route("natural", "natural: one checkpoint a date"),
    ("GET", "/api/internal/retention"): Route(
        "natural", "a new purge checks remaining work and can record another summary"
    ),
    ("GET", "/api/internal/monitor"): Route("natural", "natural: the monitor's day claims"),
    ("GET", "/api/internal/log"): Route(
        "natural", "natural: a turn integrates what the last did not, each event once"
    ),
    ("POST", "/api/internal/log/export"): Route(
        "natural", "the export starts at the supplied head and can include later activity"
    ),
    # Reads that record a first sight, found by measuring every GET
    # (tests/test_idempotency_routes.py): each writes once, keyed by what it records.
    ("GET", "/api/agents/{namespace}/{name}"): Route(
        "natural", "natural: an agent's first sight chains its deployment once, by its digest"
    ),
    ("GET", "/fhir/metadata"): Route(
        "natural", "natural: the capability statement's version is kept once a version"
    ),
    # Reads, tests, sessions, OAuth, sign-in.
    ("POST", "/fhir/AuditEvent/_search"): Route("excluded", "a read"),
    ("POST", "/fhir/CodeSystem/_search"): Route("excluded", "a read"),
    ("POST", "/fhir/Provenance/_search"): Route("excluded", "a read"),
    ("POST", "/fhir/Task/_search"): Route("excluded", "a read"),
    ("POST", "/api/system/audit/verify"): Route("excluded", "a fresh check of the chain"),
    ("POST", "/api/system/alerts/test"): Route(
        "excluded", "each test attempts another delivery and can record its result"
    ),
    ("POST", "/api/system/ehr-check"): Route("excluded", "a fresh check of EHR configuration"),
    ("POST", "/api/auth/organization"): Route(
        "excluded", "it sets the caller's own session's organization: again sets the same"
    ),
    ("POST", "/auth/logout"): Route("excluded", "it ends the caller's own session"),
    ("POST", "/api/smart/logout"): Route("excluded", "it ends the caller's own EHR session"),
    ("POST", "/auth/token"): Route(
        "excluded", "OAuth's token endpoint (RFC 6749): asking again is the protocol's retry"
    ),
    ("GET", "/auth/login"): Route("excluded", "a browser's redirect: single-use state"),
    ("GET", "/auth/callback"): Route("excluded", "a browser's redirect: single-use state"),
    ("GET", "/smart/launch"): Route("excluded", "a browser's redirect: single-use state"),
    ("GET", "/smart/callback"): Route("excluded", "a browser's redirect: single-use state"),
}
# The GETs that chain `input.read` for a reader (ADR-0037, Context): reads, whose event is a
# true record of a second read. Listed so the inventory's measure of writing GETs knows them.
READS_THAT_CHAIN = frozenset(
    {
        "/api/audit/{decision_id}",
        "/api/review",
        "/api/feedback",
        "/api/agents/{namespace}/{name}/feedback/export",
        "/api/store/comparisons",
        "/api/store/versions/{digest}/proposed-tests",
    }
)
for _path in READS_THAT_CHAIN:
    ROUTES[("GET", _path)] = Route(
        "excluded", "a read: its `input.read` is a true record of a second read"
    )


class KeyConflict(MendariError):
    """Another request holds this key (`409`)."""


class KeyMismatch(MendariError):
    """This key was used for another request (`422`)."""


class KeyGone(MendariError):
    """The request's content was erased (`410`)."""


def _answer(path: str, status: int, error: MendariError, **headers: str) -> Response:
    found = error_response(path, status, error)
    found.headers.update(headers)
    return found


def _route_of(routes: Sequence[BaseRoute], scope: Scope) -> tuple[str, dict[str, Any]] | None:
    """The template a request's path matches, and its path's parameters."""
    for route in routes:
        matched, child = route.matches(scope)
        if matched == Match.FULL:
            path = getattr(route, "path", None)
            if isinstance(path, str):
                return path, dict(child.get("path_params", {}))
    return None


Replayer = Callable[[KeyRow], "Replay | None"]
InvitationReplayer = Callable[[KeyRow, str | None, str], "Replay | None"]


def _identity(request: Request, route: Route) -> KeyScope | None:
    """Use the same verified membership session for the guard, write and replay."""
    principal = principal_of(request)
    if route.result_kind in _JOINING:
        if (
            principal.kind != "user"
            or not isinstance(getattr(request.state, "member_session", None), dict)
            or not sessions.read(request, COOKIE)
        ):
            return None
        return KeyScope(idempotency.PERSON_SCOPE, principal.id)
    return KeyScope(principal.org or tenancy.DEFAULT_ORG, principal.id)


class Idempotency:
    """The middleware (see the module's docstring). `keys` reads the engine store's key rows;
    `secret` hashes keys and fingerprints (`idempotency.derived_key`); `replays`, by a row's
    `result_kind`, rebuilds an answer; `lease_s` is a keyed request's lease, by its template;
    `ids` draws a keyed request's ids, by its result kind; `routes` are the app's."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        keys: IdempotencyKeys,
        secret: bytes,
        replays: Mapping[str, Replayer],
        fhir: FhirDecisions,
        lease_s: Callable[[str], float],
        ids: Callable[[str], tuple[str, ...]],
        routes: Callable[[], Sequence[BaseRoute]],
        accepted: InvitationReplayer | None = None,
    ) -> None:
        self.app = app
        self.keys = keys
        self.secret = secret
        self.replays = replays
        self.fhir = fhir
        self.lease_s = lease_s
        self.ids = ids
        self.routes = routes
        self.accepted = accepted

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in MUTATING:
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        raw = headers.get(HEADER)
        if raw is None:
            await self.app(scope, receive, send)
            return
        found = _route_of(self.routes(), scope)
        route = None if found is None else ROUTES.get((scope["method"], found[0]))
        if found is None or route is None or route.policy in ("natural", "excluded"):
            await self.app(scope, receive, send)  # the header is not read here (IETF draft)
            return
        path = scope["path"]
        administrative = route.admin_write or route.result_kind in (
            "set_connection",
            "clear_connection",
        )
        contextual = (
            administrative
            or route.store_source is not None
            or route.result_kind in ("evaluation", "card_feedback")
        )
        try:
            if len(headers.getlist(HEADER)) != 1:
                raise KeyRefused("send a single Idempotency-Key header")
            if contextual and len(headers.getlist("x-mendari-org")) > 1:
                raise KeyRefused("send a single organization pin")
            key = idempotency.parse_key(raw)
            if route.result_kind == _job_steps.KIND and _job_steps.PAUSE_HEADER in headers:
                values = headers.getlist(_job_steps.PAUSE_HEADER)
                if len(values) != 1 or not _job_steps.valid_pause(values[0]):
                    raise KeyRefused("send one valid job pause identifier")
        except KeyRefused as refused:
            await _answer(path, 400, refused)(scope, receive, send)
            return
        if route.policy == "derived":
            # The hook must check the authenticated service, FHIR base and local
            # request fields before replay. The handler owns both forms of its key.
            await self.app(scope, receive, send)
            return
        template, params = found
        try:
            body = await _body(receive)
        except StarletteHTTPException as refused:
            if route.fhir and template != SMART_DECIDE:
                capped = operation_outcome(
                    refused.status_code,
                    [{"code": "too-costly", "diagnostics": str(refused.detail)}],
                    refused.headers,
                )
            else:
                capped = JSONResponse(
                    identified({"detail": refused.detail}), refused.status_code, refused.headers
                )
            await capped(scope, receive, send)
            return
        request = Request(scope)
        if template == SMART_DECIDE:
            try:
                refuse_links(request)
            except WorkflowRunRefused as error:
                await _answer(path, 422, error)(scope, receive, send)
                return
        binary = route.store_source == "upload" or route.result_kind == store_admin.PART
        if binary:
            media = headers.get("content-type", "").partition(";")[0].strip().lower()
            if len(headers.getlist("content-type")) > 1 or media not in (
                "",
                "application/octet-stream",
                "application/gzip",
            ):
                await _answer(path, 422, KeyRefused("send the archive or part as bytes"))(
                    scope, receive, send
                )
                return
        elif (contextual or template == SMART_DECIDE) and body and route.status != 204:
            media = headers.get("content-type", "").partition(";")[0].strip().lower()
            if len(headers.getlist("content-type")) > 1 or not (
                media == "application/json"
                or (media.startswith("application/") and media.endswith("+json"))
            ):
                await _answer(path, 422, KeyRefused("send a JSON request body"))(
                    scope, receive, send
                )
                return
        principal = principal_of(request)
        if route.result_kind == store_admin.IMPROVEMENT and not principal.may("read_input"):
            await JSONResponse(
                identified({"detail": "building an improvement dataset requires input access"}), 403
            )(scope, receive, send)
            return
        # A browser's session cookie can change in another window while a reply
        # is in flight. A resend must not become a fresh write for another user.
        if (
            contextual
            and "x-mendari-principal" in headers
            and headers.getlist("x-mendari-principal") != [principal.id]
        ):
            await _answer(
                path, 409, KeyConflict("The signed-in person changed. Reload before retrying.")
            )(scope, receive, send)
            return
        key_scope = _identity(request, route)
        if key_scope is None:
            # No valid person session: let the route return its ordinary sign-in refusal.
            await self.app(scope, _replayed(body), send)
            return
        hashed = idempotency.key_hash(self.secret, key_scope.org, key_scope.principal, key)
        method = scope["method"]
        fhir = None
        if route.fhir:
            try:
                fhir = self.fhir.request(request, template, params, body, self.secret)
                print_ = fhir.fingerprint(method, template, params, semantic_query(request), body)
            except KeyRefused as refused:
                await _answer(path, 400, refused)(scope, receive, send)
                return
        else:
            try:
                print_ = idempotency.fingerprint(
                    self.secret,
                    method,
                    template,
                    params,
                    semantic_query(request),
                    body,
                    binary=binary,
                    ordered_values=route.store_source is not None,
                )
            except (ValueError, RecursionError):
                await _answer(path, 422, KeyRefused("the request cannot be fingerprinted"))(
                    scope, receive, send
                )
                return
        if route.result_kind == _job_steps.KIND and _job_steps.PAUSE_HEADER in headers:
            print_ = idempotency._keyed(
                self.secret, "job-confirmation/1", print_, headers[_job_steps.PAUSE_HEADER]
            )
        state = scope.setdefault("state", {})
        # The guard's look-up, where it made one (`look_up_first`): its row, or none, is not read
        # again; the reservation's fresh read covers a row that came meanwhile.
        looked = LOOKED in state
        first: KeyRow | None = state.pop(LOOKED, None)
        keyed = _Keyed(
            self,
            route,
            key_scope,
            hashed,
            print_,
            f"{method} {template}",
            path,
            state,
            fhir=fhir,
            joining=body if route.result_kind in _JOINING else None,
        )
        if route.registry:
            keyed.keys = route.key_store(request, self.keys)
            keyed.request_replay = partial(request.app.state.registry_replay, request, params, body)
        elif route.result_kind == "set_connection":
            keyed.request_replay = partial(
                request.app.state.connection_replay, request, params, body
            )
        elif route.store_admin:
            keyed.request_replay = partial(request.app.state.store_admin_replay, request)
            if route.result_kind == store_admin.DATASET:
                keyed.work_target = partial(request.app.state.dataset_target, key_scope.org, body)
            elif route.result_kind == _job_steps.KIND:
                keyed.step_reader = principal.may("read_input")
                keyed.work_target = partial(
                    request.app.state.store_step_target, key_scope.org, params["job_id"]
                )
                keyed.request_replay = partial(
                    request.app.state.store_step_replay, request, params["job_id"]
                )
            elif route.result_kind == store_admin.JOB:
                keyed.work_target = partial(request.app.state.store_job_target, key_scope.org, body)
            elif route.result_kind == store_admin.IMPROVEMENT:
                keyed.work_target = partial(
                    request.app.state.improvement_target, key_scope.org, body
                )
        elif route.result_kind == "card_feedback":
            keyed.request_replay = partial(
                request.app.state.card_feedback_replay, params["service_id"], body
            )
        elif route.store_source is not None:
            keyed.request_replay = partial(
                request.app.state.store_version_replay, request, route.store_source
            )
            if route.store_source == "copy":
                keyed.work_target = partial(
                    request.app.state.store_copy_target, key_scope.org, body
                )
            elif route.store_source == "complete":
                keyed.work_target = partial(
                    request.app.state.upload_target, key_scope.org, params["upload_id"]
                )
            elif route.store_source == "hub":
                keyed.work_target = lambda: request.app.state.store_pull_registry
        try:
            settled = await run_in_threadpool(keyed.settle, first, False, looked)
        except StoreBusy as busy:
            if not route.never_shed:
                await self._busy(busy, scope, receive, send)
                return
            # The hold writer can both check the key and read back a prior
            # hold in its opening, without waiting for another reader.
            settled = keyed._claim(None, in_write=True)
            settled.busy_hold = True
        except Unavailable as unavailable:
            await unavailable_response(path, unavailable)(scope, receive, send)
            return
        if isinstance(settled, Response):
            await settled(scope, receive, send)
            return
        held: list[Message] = []

        async def kept(message: Message) -> None:
            held.append(message)

        for again in (False, True):
            claim = settled
            held.clear()
            try:
                with claiming(claim):
                    await self.app(scope, _replayed(body), kept)
            except BaseException:
                # An interrupted decision or admission may have an unknown
                # commit outcome. Preserve its reservation until the lease lapses.
                if claim.result_kind != "decision" and not route.reserved_store:
                    await run_in_threadpool(keyed.given_back, claim)
                raise
            # A refusal before the opening (e.g. a namespace was refused or a
            # version was promoted) may have raced a commit after the guard read.
            if (
                administrative
                and claim.in_write
                and not (claim.committed or claim.raced)
                and held
                and (
                    held[0].get("status") in (404, 409, 429, 503)
                    or (route.result_kind == "set_connection" and held[0].get("status") == 422)
                )
            ):
                try:
                    winner = await run_in_threadpool(keyed.settle, None, True)
                except Unavailable as error:
                    winner = unavailable_response(path, error)
                if isinstance(winner, Response):
                    await winner(scope, receive, send)
                    return
            if not (claim.committed or claim.fenced or claim.raced):
                await run_in_threadpool(keyed.given_back, claim)
            if not (claim.fenced or claim.raced):
                for message in held:
                    await send(message)
                return
            if claim.previous_hold is not None:
                response = keyed.prior_hold(*claim.previous_hold)
                await response(scope, receive, send)
                return
            # Its write found the key taken: answered from the row as it stands now (a replay,
            # a `409` with `Retry-After` while another holds it, a `422`).
            try:
                if claim.result_kind == store_admin.TESTS:
                    # A takeover keeps the UUID and any bound work. An expired
                    # and recycled key can have the same wire fingerprint.
                    keyed.test_work = claim.ids[:-1]
                settled = await run_in_threadpool(keyed.settle, None, True)
                if claim.result_kind == store_admin.TESTS and (
                    isinstance(settled, Claim)
                    or (claim.evaluation_paid and settled.status_code == 409)
                ):
                    # A stale attempt can return the winner's receipt, never its own
                    # case details or permission to silently repeat a paid run.
                    lost_tests = store_tests.TestReservationLost(claim.evaluation_paid)
                    await _answer(path, 409, lost_tests)(scope, receive, send)
                    return
                if isinstance(settled, Claim) and claim.result_kind == "evaluation":
                    # Never start another potentially paid run in this same request.
                    lost = evaluation_replay.EvaluationLeaseLost(claim.evaluation_paid)
                    await _answer(path, 409, lost)(scope, receive, send)
                    return
                if isinstance(settled, Claim) and claim.unconfirmed:
                    await unavailable_response(path, PartlyDone("connection"))(scope, receive, send)
                    return
                if isinstance(settled, Claim) and (
                    route.reserved_store or claim.result_kind == "decision"
                ):
                    # A replacement owner may have given the row back again.
                    # Re-enter the request guard before any new upstream work.
                    break
                if isinstance(settled, Claim) and not again:
                    # Nobody holds the key now (its row gone, past its day, given back or
                    # left part way): the request is settled once more, as a new one.
                    settled = await run_in_threadpool(keyed.settle, None)
            except StoreBusy as busy:
                if claim.result_kind == store_admin.TESTS and claim.evaluation_paid:
                    log_busy(busy)
                    await _answer(path, 503, store_tests.TestReservationLost(True))(
                        scope, receive, send
                    )
                    return
                await self._busy(busy, scope, receive, send)
                return
            except Unavailable as unavailable:
                await unavailable_response(path, unavailable)(scope, receive, send)
                return
            if isinstance(settled, Response):
                await settled(scope, receive, send)
                return
        # Taken twice from under it: a busy key, never a `409` without a time to wait.
        changed = StoreBusy("row", "the key's row changed while the request ran")
        await self._busy(changed, scope, receive, send)

    async def _busy(self, busy: StoreBusy, scope: Scope, receive: Receive, send: Send) -> None:
        """An unsettled key never falls through to a second unkeyed effect."""
        log_busy(busy)
        await unavailable_response(scope["path"], busy)(scope, receive, send)


def semantic_query(request: Request) -> list[tuple[str, str]]:
    """The query a fingerprint reads (ADR-0037, section 2, point 3): the request's, with the
    headers that change what a route does as its query does (`X-Mendari-Shadow` as `shadow`,
    `X-Mendari-After` as `after`), each line split on commas and stripped, as
    `server/shared.py` reads them. The same key sent with and without one is two requests."""
    query = list(request.query_params.multi_items())
    for header, name in (("x-mendari-shadow", "shadow"), ("x-mendari-after", "after")):
        for line in request.headers.getlist(header):
            query.extend((name, value.strip()) for value in line.split(","))
    return query


def _replayed(body: bytes) -> Receive:
    """A receive that gives the body read once, then nothing more."""
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    return receive


async def _body(receive: Receive) -> bytes:
    """A request's whole body, through the body's cap (`BodyCap`)."""
    parts: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        parts.append(message.get("body", b""))
        if not message.get("more_body", False):
            break
    return b"".join(parts)


class _Keyed:
    """One keyed request's dealings with its row."""

    def __init__(
        self,
        owner: Idempotency,
        route: Route,
        scope: KeyScope,
        hashed: str,
        fingerprint: str,
        name: str,
        path: str,
        state: dict[str, Any],
        fhir: FhirRequest | None = None,
        *,
        joining: bytes | None = None,
    ) -> None:
        self.owner, self.route, self.scope = owner, route, scope
        self.hashed, self.fingerprint, self.name, self.path = hashed, fingerprint, name, path
        self.state = state
        self.joining = joining
        self.fhir = fhir
        self.measurement_started = (
            state.pop(EVALUATION_STARTED, deadline.now())
            if route.result_kind in ("evaluation", store_admin.TESTS)
            else None
        )
        self.keys = owner.keys
        self.test_work: tuple[str, ...] = ()
        self.request_replay: Replayer | None = None
        self.work_target: Callable[[], str] | None = None
        self.step_reader = False

    def _said(self, outcome: str) -> None:
        """What became of the key: counted, and said on the request's access line."""
        telemetry.count_idempotency(outcome)
        self.state["idempotency"] = outcome

    def _claim(self, row: KeyRow | None, *, in_write: bool = False) -> Claim:
        claim = Claim(
            keys=self.keys,
            scope=self.scope,
            key_hash=self.hashed,
            fingerprint=self.fingerprint,
            route=self.name,
            result_kind=self.route.result_kind,
            generation=0 if row is None else row.generation,
            owner="" if row is None else row.claim,
            ids=self.owner.ids(self.route.result_kind) if row is None else row.ids,
            parts={} if row is None else row.uncommitted_parts(),
            in_write=in_write,
            status=self.route.status,
        )
        if claim.result_kind == _job_steps.KIND:
            claim.bound = row
        if self.fhir is not None and row is not None:
            self.fhir.prepare(claim, row)
        if self.measurement_started is not None and row is not None:
            evaluation_replay.prepare(claim, row, self.measurement_started)
            if claim.result_kind == store_admin.TESTS:
                claim.bound = row
        return claim

    def _reserved_work(self, row: KeyRow) -> bool:
        return (row.org, row.principal, row.key_hash, row.route, row.fingerprint) == (
            self.scope.org,
            self.scope.principal,
            self.hashed,
            self.name,
            self.fingerprint,
        ) and (
            _job_steps.valid(row)
            if self.route.result_kind == _job_steps.KIND
            else store_admin.reserved_work(
                row,
                kind=self.route.result_kind,
                targeted=self.work_target is not None,
                source=self.route.store_source,
            )
        )

    def settle(
        self, found: KeyRow | None, again: bool = False, looked: bool = False
    ) -> Claim | Response:
        """What the request does with its key: a claim to work under, or its answer. `found`:
        its row as the guard found it, or none where it `looked` and found none."""
        keys = self.keys
        row = found if found is not None or looked else keys.look_up(self.scope, self.hashed)
        for _ in range(SETTLE_TRIES):
            if row is None:
                if again:
                    return self._claim(None)
                if self.route.policy == "in_write":
                    self._said("new")
                    return self._claim(None, in_write=True)
                lease = self.owner.lease_s(self.name)
                if self.route.reserved_store:
                    target = self.work_target() if self.work_target is not None else None
                    reserved_ids = store_admin.work_ids(
                        self.route.result_kind, self.hashed, self.fingerprint, target
                    )
                else:
                    reserved_ids = self.owner.ids(self.route.result_kind)
                row, ours = keys.reserve(
                    self.scope,
                    self.hashed,
                    fingerprint=self.fingerprint,
                    route=self.name,
                    result_kind=self.route.result_kind,
                    ids=reserved_ids,
                    lease_s=lease,
                    # One test run, no child rows. The explicit ordinal
                    # enables exact generation read-back on a cut reserve.
                    part_ids=reserved_ids[:1]
                    if self.route.result_kind == store_admin.TESTS
                    else None,
                )
                if ours:
                    self._said("new")
                    return self._claim(row)
            if self.fhir is not None and (refusal := self.fhir.launch_refusal()) is not None:
                return refusal
            if row.fingerprint != self.fingerprint or (
                self.fhir is not None and row.route != self.name
            ):
                self._said("mismatch")
                return _answer(self.path, 422, KeyMismatch("this key was used for another request"))
            if (
                self.route.result_kind == _job_steps.KIND
                and _job_steps.needs_reader(row)
                and not self.step_reader
            ):
                return JSONResponse(
                    identified({"detail": "running this job requires permission to read inputs"}),
                    403,
                )
            if self.route.result_kind == "evaluation" and not self._valid_evaluation(row):
                return self._missing_evaluation()
            if self.test_work and row.ids[: len(self.test_work)] != self.test_work:
                self._said("conflict")
                return _answer(self.path, 409, store_tests.TestReservationLost(False))
            if self.fhir is not None and (
                (row.org, row.principal, row.key_hash)
                != (self.scope.org, self.scope.principal, self.hashed)
                or not self.fhir.valid(row)
            ):
                self._said("erased")
                return _answer(self.path, 410, KeyGone("the original decision cannot be verified"))
            if row.state == "committed":
                if self.fhir is not None:
                    response = self.fhir.replay(row)
                    # A receipt or a retired agent may have taken another store read.
                    if (refusal := self.fhir.launch_refusal()) is not None:
                        return refusal
                    self._said("erased" if response.status_code == 410 else "replayed")
                    return response
                if self.request_replay is not None:
                    return self._request_result(row)
                return self._replay(row)
            if self.route.reserved_store and not self._reserved_work(row):
                self._said("conflict")
                return _answer(
                    self.path, 410, KeyGone("the reserved store operation cannot be verified")
                )
            if row.live:
                self._said("conflict")
                return _answer(
                    self.path,
                    409,
                    KeyConflict("another request with this key is under way"),
                    **{"Retry-After": str(row.remaining_s)},
                )
            if self.request_replay is not None and self.route.policy == "in_write":
                # These administrative changes reserve only in the committing write.
                raise StoreBusy("row", "the request key has no settled result")
            if again:
                return self._claim(row)
            taken = keys.take_over(
                self.scope, self.hashed, lease_s=self.owner.lease_s(self.name), observed=row
            )
            if taken is not None:
                if (
                    self.fhir is not None
                    or self.measurement_started is not None
                    or self.route.reserved_store
                ) and (
                    taken.fingerprint != self.fingerprint
                    or taken.route != self.name
                    or taken.ids != row.ids
                    or taken.result_kind != row.result_kind
                    or taken.state != "reserved"
                    or (self.fhir is not None and not self.fhir.valid(taken))
                    or (
                        self.route.result_kind == "evaluation" and not self._valid_evaluation(taken)
                    )
                    or (self.route.reserved_store and not self._reserved_work(taken))
                ):
                    row = keys.look_up(self.scope, self.hashed)
                    continue
                self._said("takeover")
                return self._claim(taken)
            row = keys.look_up(self.scope, self.hashed)
        raise StoreBusy("row", "the key's row did not settle")

    def prior_hold(self, row: KeyRow, replay: Replay | None) -> Response:
        """A hold the writer recovered while the reader pool was unavailable."""
        if row.fingerprint != self.fingerprint or row.route != self.name:
            self._said("mismatch")
            return _answer(self.path, 422, KeyMismatch("this key was used for another request"))
        if row.state != "committed" or row.result_kind != "hold":
            self._said("conflict")
            return _answer(
                self.path,
                409,
                KeyConflict("this key is in use"),
                **{"Retry-After": str(row.remaining_s)},
            )
        return self._reply(row, replay)

    def _request_result(self, row: KeyRow) -> Response:
        """Dispatch only by this request's matched route and authenticated context."""
        replay = None
        if (
            self.request_replay is not None
            and row.route == self.name
            and row.result_kind == self.route.result_kind
            and (
                row.status == self.route.status
                or (
                    (
                        self.route.result_kind == store_admin.DATASET
                        or self.route.store_source == "complete"
                    )
                    and upload_lease.refused(row)
                )
                or (self.route.result_kind == _job_steps.KIND and row.status in (429, 503))
            )
            and row.parts == 1
            and row.org == self.scope.org
            and row.principal == self.scope.principal
            and row.key_hash == self.hashed
        ):
            try:
                replay = self.request_replay(row)
            except StarletteHTTPException as error:
                return JSONResponse(
                    identified({"detail": error.detail}), error.status_code, error.headers
                )
        if replay is None:
            self._said("conflict")  # insufficient evidence, no confirmed erasure
            what = "registry" if self.route.registry else "agent store"
            if self.route.result_kind == "set_connection":
                what = "connection"
            if self.route.result_kind == "card_feedback":
                what = "card feedback"
            return _answer(self.path, 410, KeyGone(f"the {what} result cannot be verified"))
        # Only a terminal upload refusal omits the normal replay projection.
        # A settled job refusal keeps the historical wait and pause receipt.
        if (
            row.status is not None
            and row.status != self.route.status
            and self.route.result_kind != _job_steps.KIND
        ):
            self._said("replayed")
            return JSONResponse(identified(replay.body), row.status, {REPLAYED_HEADER: "true"})
        return self._reply(row, replay)

    def _replay(self, row: KeyRow) -> Response:
        if self.route.result_kind == "evaluation":
            original = self.owner.replays["evaluation"](row)
            return self._missing_evaluation() if original is None else self._reply(row, original)
        if self.joining is not None:
            # Only consult these bytes after the keyed fingerprint matched. No address,
            # submitted organization or invitation token belongs in a key row.
            replay = None
            if row.result_kind == self.route.result_kind and row.route == self.name:
                if row.result_kind == "request_access":
                    org = OrganizationRequest.model_validate_json(self.joining).org
                    replay = Replay({"org": org, "requested": True})
                elif self.owner.accepted is not None:
                    token = InvitationAcceptRequest.model_validate_json(self.joining).token
                    replay = self.owner.accepted(
                        row, self.state["member_session"].get("email"), token
                    )
            return self._reply(row, replay)
        kind = "action" if row.result_kind.startswith("action/1/") else row.result_kind
        if kind.startswith("grade/1/"):
            kind = "grade"
        if kind.startswith("notice/1/"):
            kind = "notice"
        replayer = self.owner.replays.get(kind)
        replay = None if replayer is None else replayer(row)
        if kind == row.result_kind == "action" and replay is not None:
            # Older keys did not retain the judgment of a repeated ask.
            self._said("conflict")
            return _answer(
                self.path,
                409,
                KeyConflict("the old key has no recorded judgment. Ask again with a new key"),
            )
        return self._reply(row, replay)

    def _valid_evaluation(self, row: KeyRow) -> bool:
        return (
            row.route == self.name
            and (row.org, row.principal, row.key_hash)
            == (self.scope.org, self.scope.principal, self.hashed)
            and evaluation_replay.valid(row)
        )

    def _missing_evaluation(self) -> Response:
        self._said("conflict")
        return _answer(self.path, 410, KeyGone("the original evaluation cannot be verified"))

    def _reply(self, row: KeyRow, replay: Replay | None) -> Response:
        if replay is None or replay.gone:
            self._said("erased")
            return _answer(
                self.path,
                410,
                KeyGone("the request's content was erased, and its answer will not be rebuilt"),
            )
        self._said("replayed")
        if self.route.result_kind in ("set_connection", "clear_connection"):
            change = self.state.pop("connection_change", None)
            if change is not None and change[0] == row.claim:
                change[1]()
        status = row.status or self.route.status
        headers = {REPLAYED_HEADER: "true"}
        if isinstance(replay, _job_steps.StepReplay) and status != 200:
            headers["Mendari-Job-Step"] = "settled"
            if replay.wait:
                headers.update({"Retry-After": str(replay.wait), "Cache-Control": "no-store"})
            return JSONResponse(identified(replay.replayed()), status, headers=headers)
        if status == 204:
            return Response(status_code=204, headers=headers)
        if self.route.result_kind == "card_feedback":
            return JSONResponse(replay.body, status, headers=headers)
        return JSONResponse(replay.replayed(), status, headers=headers)

    def given_back(self, claim: Claim) -> None:
        """Release an unsuccessful admission or an attempt that called upstream
        with its original ids. Other unused reservations can be forgotten. A busy
        store leaves the lease to run."""
        if claim.in_write or claim.committed or claim.unconfirmed:
            return
        if claim.result_kind == _job_steps.KIND and claim.ids[1:2] == ("working",):
            # An interrupted slice may have spent money, even before any
            # progress could be kept. Never release that uncertainty.
            return
        try:
            if self.route.reserved_store:
                # Keep the UUID and any pinned inputs even after a busy
                # attempt. A lost release can also mean the effect committed.
                if not claim.keys.release(claim):
                    claim.fenced = True
                    return
            elif claim.upstream:
                claim.keys.release(claim)
            else:
                claim.keys.forget(claim)
            self._said("released")
        except StoreBusy:
            pass


def look_up_first(
    keys: IdempotencyKeys, secret: bytes, request: Request, *, auth: Auth
) -> KeyRow | None:
    """The guard's look-up (ADR-0037, section 2, point 6), after sign-in and before the model's
    slot, the rate limit and the daily cap: a keyed request's row when it is committed or held
    by another (a replay, or a `409`), which the guard lets through uncharged. None for anything
    else. What it found, a row or none, is left for the middleware (`LOOKED`), which does not
    read the key again: a new key goes straight to its reservation."""
    if request.method not in MUTATING:
        return None
    key_headers = request.headers.getlist(HEADER)
    if len(key_headers) != 1:
        return None
    found = _route_of(request.app.router.routes, request.scope)
    route = None if found is None else ROUTES.get((request.method, found[0]))
    if found is None or route is None or route.policy not in ("keyed", "in_write", "derived"):
        return None
    if route.result_kind in ("evaluation", store_admin.TESTS):
        # Include key lookup and the body read in the budget for new work.
        request.scope.setdefault("state", {})[EVALUATION_STARTED] = deadline.now()
    try:
        key = idempotency.parse_key(key_headers[0])
    except KeyRefused:
        return None
    if found[0] == SMART_DECIDE:
        # Even in open mode an expired launch or a wrong pin must reach no key.
        request.state.smart_work = SmartWork.admit(request, auth, secret)
    scope = _identity(request, route)
    if scope is None:
        return None
    hashed = idempotency.key_hash(secret, scope.org, scope.principal, key)
    try:
        row = route.key_store(request, keys).look_up(scope, hashed)
    except StoreBusy:
        if (
            route.registry
            or route.policy == "derived"
            or route.store_write
            or route.result_kind == "evaluation"
            or found[0] == SMART_DECIDE
        ):
            raise
        return None
    request.scope.setdefault("state", {})[LOOKED] = row
    if row is None or not (row.state == "committed" or row.live):
        return None
    return row


def decision_replay(
    store: Any,
    notice: Mapping[str, Any],
    *,
    tokens: bool = False,
    receipts: Receipts | None = None,
) -> Replayer:
    """A decision's replay (`/decide`): its record rebuilt, the notice beside it, and the
    original decision's receipt (`receipts`, ADR-0039) without a salt, which Mendari keeps nowhere
    (docs/spec/log.md section 9.3): pending, from the replay's own read of its events, or, once
    the log holds its leaf, full where a head covers it (a read of the log's own). `tokens`: the
    deployment signs release tokens, which a replay names as `not_replayed`."""

    def replay(row: KeyRow) -> Replay | None:
        found: Replay | None = store.replay_decision(row.ids[0], tokens=tokens) if row.ids else None
        if found is not None and not found.gone:
            found.body = {**found.body, **notice}
            if receipts is not None and found.created is not None:
                found.body["receipt"] = replayed_receipt(receipts, row.ids[0], found.created)
        return found

    return replay


def replayed_receipt(receipts: Receipts, decision_id: str, created: Created) -> dict[str, Any]:
    """A replayed decision's receipt: the full one where a head covers its leaf, else the
    pending one (also where the log's rows do not hold, or the database does not answer the
    log's read: an answer is never held back for it)."""
    if created.logged:
        try:
            found = receipts.find(decision_id)
        except (LogRefused, Unavailable):
            found = None
        if found is not None and found.full:
            return found.document
    return receipts.pending(decision_id, created.event_hash)


def action_replay(store: Any, notice: Mapping[str, Any], *, tokens: bool = False) -> Replayer:
    """An action's replay (`/actions`): its first answer, by the action's and the decision's
    ids its row holds. `tokens`: as `decision_replay`'s."""

    def replay(row: KeyRow) -> Replay | None:
        if len(row.ids) != 2:
            return None
        judged: tuple[str, str] | None = None
        check = None
        if row.result_kind != "action":
            fields = row.result_kind.split("/")
            if len(fields) != 5 or fields[:2] != ["action", "1"]:
                return None
            disposition, reason, check = fields[2:]
            if (
                disposition not in get_args(actions.Disposition)
                or reason not in get_args(actions.Reason)
                or check not in ("online", "offline", "none")
            ):
                return None
            judged = (disposition, reason)
        found: Replay | None = store.replay_action(
            row.ids[1], row.ids[0], tokens=False, judged=judged
        )
        if found is not None:
            if judged is not None:
                if check != found.body.get("check", "none"):
                    return None
                if tokens and judged[0] == "released" and check != "none":
                    found.unavailable["release"] = "not_replayed"
            found.body = {**found.body, "repeated": True, **notice}
        return found

    return replay


def effect_replay(store: Any, kind: str) -> Replayer:
    """An online action's start or receipt (`kind`: `action.started`, `action.effected`), as
    first answered, by the start's or the receipt's id and the decision's its row holds."""

    def replay(row: KeyRow) -> Replay | None:
        if len(row.ids) != 2:
            return None
        found: Replay | None = store.replay_effect(row.ids[1], kind, row.ids[0])
        if found is not None and kind == "action.effected":
            found.body = {**found.body, "repeated": True}
        return found

    return replay


def approval_replay(store: Any, kind: str, subject: str) -> Replayer:
    """The grant as made, even where the row is now revoked, or a successful revocation."""

    def replay(row: KeyRow) -> Replay | None:
        event = store.replay_event(row.ids, kind, row.org, administrative=True)
        if event is None:
            return None
        payload = event["payload"]
        if row.ids[0] != f"{subject}:{payload.get('id')}":
            return None
        return Replay(body={} if row.status == 204 else dict(payload))

    return replay


def notice_replay(store: Any) -> Replayer:
    """The original public notice, even when the deployment now asks for another one."""
    from mendari import notices

    def replay(row: KeyRow) -> Replay | None:
        mode = row.result_kind.removeprefix("notice/1/")
        if len(row.ids) != 1 or mode not in ("none", "optional", "required"):
            return None
        (version,) = row.ids
        text = notices.NOTICE if version == notices.VERSION else notices.VERSIONS.get(version)
        if text is None:
            return None
        if mode != "none" and not store.notice_acknowledged(
            notices.chain_id(row.principal, version=version)
        ):
            return None
        return Replay(
            {
                "version": version,
                "text": text,
                "acknowledged": mode != "none",
                "required": mode == "required",
            }
        )

    return replay


def outcome_replay(store: Any) -> Replayer:
    """An outcome's original answer even after another label was observed."""

    def replay(row: KeyRow) -> Replay | None:
        event = store.replay_event(row.ids, "outcome.recorded", row.org)
        if event is None:
            return None
        payload = event["payload"]
        return Replay(
            body={
                "id": row.ids[0],
                "final_label": payload["final_label"],
                "recorded_by": payload["recorded_by"],
            }
        )

    return replay


def hold_replay(store: Any, *, lifted: bool) -> Replayer:
    """A hold's replay: the hold as set, or as lifted."""

    def replay(row: KeyRow) -> Replay | None:
        return store.replay_hold(row.ids[0], lifted=lifted) if row.ids else None

    return replay
