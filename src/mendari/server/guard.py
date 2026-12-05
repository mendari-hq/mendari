# SPDX-License-Identifier: Apache-2.0
"""What every request passes before its route: where it was started, sign-in, the notice, the
rate limits and the daily cap (`add_guard`); and the limits on a request's body (`BodyCap`): its
size, and how deep it nests when it is JSON (`core/nesting.py`).
While the store writes nothing (ADR-0028: an older schema not migrated, or a newer release's
fence), a request that writes (POST, PUT, PATCH, DELETE) is answered with a 503 first, before
its body is read or a provider is called, and so is any request whose checks would write. Each
503 the guard gives (that, a busy store, no slot) is in the route's own shape, as a route's
own is (`server/errors.py` `unavailable_response`): OAuth's at the token endpoint, a page for a
browser signing in or launched from an EHR, an OperationOutcome on FHIR routes, else JSON.

`create_app` mounts them in this order, innermost first: `BodyCap`, the FHIR media types
(`server/fhir_routes.py`), the guard, CORS (`server/cors.py`), the security headers
(`server/headers.py`) and the request log (`server/security_log.py`). A request the guard
refuses reads no body, calls no provider and writes nothing to the chain.

Work that calls a model takes one of the process's slots (`server/capacity.py`, ADR-0029)
once sign-in says whose it is, and before the rate limit and the daily cap: one that finds
none is refused at once (`Overloaded`, a `503`), having spent nothing of either. The slot is
given back when the route has answered. The thread pool's size is set here too
(`MENDARI_THREADS`), on each request, since each event loop has a pool of its own. Liveness
(`/api/health/live`) passes through untouched: it takes no thread and reads no credential.
"""

from __future__ import annotations

from typing import Any

import anyio.to_thread
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mendari import notices
from mendari.core import tenancy
from mendari.core.audit import AuditStore
from mendari.core.db import keeping
from mendari.core.nesting import TOO_DEEP, text_too_deep
from mendari.errors import AuthError, NoticeNotAcknowledged, Overloaded, StoreBusy, WritesRefused
from mendari.server.auth import Auth, credential_in_url_or_form, names_a_credential, path_is_whole
from mendari.server.capacity import ModelWork, Slot, model_work
from mendari.server.errors import (
    error_response,
    fhir_route,
    identified,
    limited_response,
    log_busy,
    operation_outcome,
    unavailable_response,
)
from mendari.server.health_routes import LIVE_PATH
from mendari.server.limits import DailyCap, Limiter
from mendari.server.origin import OriginCheck
from mendari.server.shared import NOTICE_HEADER, log_event, principal_of

# What a request whose JSON body nests past the bound is answered (`BodyCap`), on every route.
TOO_DEEP_BODY = f"a request body {TOO_DEEP}"


class BodyCap:
    """No request body over `limit` bytes (MENDARI_MAX_BODY_BYTES), and none that is JSON nested
    more than `nesting.MAX_DEPTH` deep, whatever the route. It reads nothing by itself: a
    declared length over the limit is refused before anything is read, and a route that reads
    its body is given it whole, once it was read within the limit (a `413` at the byte that
    passes it) and found within the depth (a `422`, in words, before the route sees any of it:
    the route's parser, its checks and whatever it would keep never meet the body). It runs
    inside the guard, so sign-in answers first and no body is read before the sign-in check."""

    def __init__(self, app: ASGIApp, limit: int, counted_within: tuple[str, ...] = ()) -> None:
        self.app = app
        self.limit = limit
        # Paths an app mounted there counts itself, with a `BodyCap` of its own inside its
        # middleware (the registry, LP-19d): raised from here mid-body, the 413 would pass
        # through that app's middleware as an exception group, and be answered as a 500.
        self.counted_within = counted_within

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = Headers(scope=scope).get("content-length", "")
        if declared.isascii() and declared.isdigit() and int(declared) > self.limit:
            await self.too_large(scope["path"])(scope, receive, send)
            return
        if self.counted_within and scope["path"].startswith(self.counted_within):
            await self.app(scope, receive, send)
            return
        chunks: list[bytes] = []
        received = 0
        handed_over = False

        async def checked() -> Message:
            """The body, read whole and checked, the first time the route asks for any of it; a
            refusal is raised here, where a route's handler answers it (`_http_error`). A read
            given up part-way (an app that asks whether the client left gives up at once) is
            taken up where it was the next time: what was read is kept, and counted."""
            nonlocal received, handed_over
            if handed_over:
                return await receive()
            more = True
            while more:
                message = await receive()
                if message["type"] != "http.request":
                    break  # the client left: the route's to meet
                chunks.append(message.get("body", b""))
                received += len(chunks[-1])
                more = received <= self.limit and message.get("more_body", False)
            handed_over = True
            body = b"".join(chunks)
            chunks.clear()  # the route holds the body from here on, or nothing does
            if message["type"] != "http.request":
                return message
            if received > self.limit:
                raise StarletteHTTPException(413, self.detail)
            if text_too_deep(body):
                raise StarletteHTTPException(422, TOO_DEEP_BODY)
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, checked, send)

    @property
    def detail(self) -> str:
        size = f"{self.limit // 2**20} MiB" if self.limit % 2**20 == 0 else f"{self.limit} bytes"
        return f"a request body is {size} at most"

    def too_large(self, path: str) -> JSONResponse:
        """The `413` a route gives (`_http_error`): an OperationOutcome on FHIR routes."""
        if fhir_route(path):
            return operation_outcome(413, [{"code": "too-costly", "diagnostics": self.detail}])
        return JSONResponse(identified({"detail": self.detail}), 413)


def add_guard(
    app: FastAPI,
    auth: Auth,
    store: AuditStore,
    *,
    origins: OriginCheck,
    limiter: Limiter,
    cap: DailyCap | None,
    acknowledgement: notices.Mode,
    acknowledged: set[str],
    work: ModelWork,
    threads: int,
) -> None:
    """Mount the guard. `origins` checks where a request was started; `limiter` and `cap` are
    the rate limits and the principal's daily cap (None: no cap); `acknowledgement` says whether
    the notice is asked for, and `acknowledged` holds the chain ids found to have acknowledged
    it (`create_app`'s set, which the notice's own routes add to). `work` holds the process's
    slots for work that calls a model, and `threads` is the thread pool's size."""

    def notice_refusal(request: Request) -> Response | None:
        """A signed-in person who may decide or review takes data in only once they have
        acknowledged the current notice (`mendari.notices`; the dashboard asks when it opens).
        Keys, clients, EHR launches and open mode are never asked."""
        principal = principal_of(request)
        if acknowledgement == "off" or principal.kind != "user":
            return None
        route = (request.method, request.url.path)
        permission = auth.permission(*route)
        minting = request.method == "POST" and permission == notices.MINTING_PERMISSION
        if permission not in notices.GATED and not minting:
            return None
        if request.url.path == "/api/notice/acknowledge":  # what the refusal asks for
            return None
        key = notices.chain_id(principal.id)
        if key in acknowledged or store.notice_acknowledged(key):
            acknowledged.add(key)
            return None
        log_event(request, "notice.refused", outcome="refused", reason=f"version {notices.VERSION}")
        error = NoticeNotAcknowledged(
            "acknowledge the notice first (POST /api/notice/acknowledge): "
            + notices.ACKNOWLEDGEMENT
        )
        refused = error_response(request.url.path, 403, error)
        refused.headers[NOTICE_HEADER] = notices.VERSION  # not a sign-in challenge
        return refused

    def give_back(request: Request) -> None:
        """The request's slot for work that calls a model, if it holds one, given back."""
        slot: Slot | None = getattr(request.state, "model_slot", None)
        if slot is not None:
            request.state.model_slot = None
            work.release(slot)

    def admit(request: Request) -> Response | None:
        """The sign-in check, then, for work that calls a model, one of the process's slots
        (`server/capacity.py`), then the rate limit and the principal's daily cap
        (server/limits.py), all before the route: a refused request reads no body, calls no
        provider and writes nothing to the chain, and one refused for want of a slot spends
        nothing of its rate or its day."""
        refused = auth.check(request) or notice_refusal(request)
        if refused is not None:
            return refused
        kind = model_work(request.method, request.url.path)
        if kind is not None:
            taken = work.take(principal_of(request).org or tenancy.DEFAULT_ORG, kind=kind)
            if not isinstance(taken, Slot):
                log_event(request, "decide.shed", outcome="limited", reason=taken)
                return unavailable_response(request.url.path, Overloaded())
            request.state.model_slot = taken  # given back when the request ends (`_guard`)
        if not (limiter.on or cap):
            return None
        permission = auth.permission(request.method, request.url.path)
        principal = principal_of(request)
        over = limiter.check(request, permission, principal.id) if limiter.on else None
        decides = DailyCap.counts(request.method, request.url.path)
        if over is None and cap is not None and principal.kind != "open" and decides:
            over = cap.check(principal.id, principal.org)
        return None if over is None else limited_response(request.url.path, over)

    @app.middleware("http")
    async def _guard(request: Request, call_next: Any) -> Response:
        """Every request passes the sign-in guard (a no-op in open mode) and the rate limits.
        First, a request another site started reaches only a public route or a page, to read
        (`server/origin.py`). Then a credential in a URL is refused, in every mode: it would end
        up in logs and histories. No body is read here: the routes that read a form refuse a
        credential in it, after this check. A path with an encoded `?` or `#` in it is refused
        before any of them, as a route that does not exist is (`path_is_whole`): every check
        decides on the path the router routes."""
        if request.url.path == LIVE_PATH and request.method in ("GET", "HEAD"):
            # Liveness: no thread, no credential, no database. Any other method meets every
            # check below, as on every route.
            liveness: Response = await call_next(request)
            return liveness
        pool = anyio.to_thread.current_default_thread_limiter()
        if pool.total_tokens != threads:  # each event loop has a pool of its own
            pool.total_tokens = threads
        if not path_is_whole(request):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        # A slot for work that calls a model, taken in `admit`, is given back however the
        # request ends: answered (a route's work is done by then: none of them streams), refused
        # after it, failed, or cancelled while the admission's thread ran.
        try:
            return await guarded(request, call_next)
        finally:
            give_back(request)

    async def guarded(request: Request, call_next: Any) -> Response:
        try:
            origins.check(request)
            if names_a_credential(request.query_params):
                raise credential_in_url_or_form()
            writes_refused = store.writes_refused
            if writes_refused is not None and request.method not in ("GET", "HEAD", "OPTIONS"):
                return unavailable_response(request.url.path, writes_refused)
            # A credential lookup and a limit are database work: in the thread pool, as sync
            # routes are, so a slow database never stalls the event loop.
            refused = await run_in_threadpool(admit, request)
        except AuthError as error:
            return error_response(request.url.path, error.status, error)
        except WritesRefused as error:  # a session's refresh, a limit's bucket: writes
            return unavailable_response(request.url.path, error)
        except StoreBusy as error:  # a credential's look-up, a limit's bucket: bounded waits
            log_busy(error)
            return unavailable_response(request.url.path, error)
        if refused is not None:
            return refused
        principal = getattr(request.state, "principal", None)
        # Who asked, as the chain names them, rides along with the organization (open mode: none,
        # but for a CDS client's verified token, which is `default`'s).
        # A person of no organization (memberships mode) acts for nobody: any organization data
        # a route reaches through tenancy is refused, never read for all of them or `default`.
        who = principal if principal is not None and principal.kind != "open" else None
        acting = (
            tenancy.acting_for_nobody(who.actor)
            if who is not None and (who.org is None or tenancy.is_blank(who.org))
            else tenancy.acting_for(who.org if who else None, who.actor if who else None)
        )
        # What the route commits is recorded (`core/db.py` `keeping`): a busy store it meets
        # after keeping part of its work is never answered as one that kept nothing.
        with acting, keeping():
            response: Response = await call_next(request)
        return response
