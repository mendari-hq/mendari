# SPDX-License-Identifier: Apache-2.0
"""What every request passes before its route: where it was started, sign-in, the notice, the
rate limits and the daily cap (`add_guard`); and the limits on a request's body (`BodyCap`): its
size, how deep it nests when it is JSON (`core/nesting.py`), and how long it takes to arrive.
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
reserved before sign-in, on the event loop (`ModelWork.reserve`), for a request sent with an
API key this process has seen sign in (`Seen`: a key's organization is fixed when it is made),
and claimed for the organization sign-in names (`claim`), so that such work refused for want of
one waits for no credential's look-up, and work of an organization that holds its share is
refused there and holds none meanwhile. A request with an idempotency key reserves as any other
and, found a replay after sign-in, gives its reservation back and is answered uncharged. Every
other credential (unknown, a session's, a token) takes its slot after sign-in, as before: one
that signs in as nobody holds no slot while it is looked up. The slot is given back when the
route has answered, as its answer starts: a caller slow to read the answer's body holds no slot
meanwhile. The thread pool's size is set here too (`MENDARI_THREADS`), on each request, since
each event loop has a pool of its own. Liveness
(`/api/health/live`) passes through untouched: it takes no thread and reads no credential.

A request the server cancels (uvicorn, at the end of a stop's drain: `cli.py` `_server`) while
its route's thread runs waits for that thread before it ends (`to_its_threads_end`): a thread
cannot be stopped, so until it ends the request keeps its slot, the organization it acts for
and the record of what it kept, and its caller is given no answer while the work may still
commit.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable

import anyio
import anyio.to_thread
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mendari import notices, settings
from mendari.core import clock, tenancy
from mendari.core.audit import AuditStore
from mendari.core.db import keeping
from mendari.core.nesting import TOO_DEEP, TextDepth
from mendari.core.turns import TURN, Turn, Turns
from mendari.errors import (
    AuthError,
    NoticeNotAcknowledged,
    Overloaded,
    SmartError,
    StoreBusy,
    WritesRefused,
)
from mendari.server import security_log
from mendari.server.asgi import Handled
from mendari.server.auth import (
    KEY_PREFIX,
    Auth,
    credential_in_url_or_form,
    names_a_credential,
    path_is_whole,
)
from mendari.server.capacity import ModelWork, Reserved, Seen, Slot, model_work, takes_turn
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
# The slowest a body may arrive at, for the largest body a server takes (`body_within_s`):
# 256 KiB/s, 2 Mbit/s, a slow link (the rate the outbound reads hold an answer to, a Bulk file
# and a registry's archive).
BODY_FLOOR_BYTES_PER_S = 256 * 1024
# What a refusal of a body still unread says (a `408`, a `413`, a `422` in its middle): the
# connection is closed after it, not kept for the rest of a body nobody reads (RFC 9110, 15.5.9).
CLOSE = {"connection": "close"}


def body_within_s(limit: int) -> float:
    """How long a request's body may take to arrive, for a server whose largest body is `limit`
    bytes: the decision deadline (`MENDARI_DECISION_DEADLINE_S`, 120 s by default), so a body
    holds the slot it may have taken for work that calls a model no longer than that work's own
    remote calls may take; or `limit` at `BODY_FLOOR_BYTES_PER_S`, if that is longer, so a large
    body on a slow link still arrives (the default 4 MiB takes 16 s at it; a registry's 100 MiB
    archive 400 s)."""
    return max(settings.decision_deadline_s(), limit / BODY_FLOOR_BYTES_PER_S)


class BodyCap:
    """No request body over `limit` bytes (MENDARI_MAX_BODY_BYTES), none that is JSON nested
    more than `nesting.MAX_DEPTH` deep, and none that takes longer than `within_s` to arrive
    (`body_within_s`), whatever the route. It reads nothing itself: a declared
    length over the limit is refused before anything is read, and the bytes a route reads,
    chunked or not, are counted as they arrive, in size and in depth (`nesting.TextDepth`, which
    parses nothing and keeps nothing). They stop with a `413` once they pass the size, and with
    a `422` in words at the part of the body whose brackets pass the depth: no route has such a
    body whole, to parse it, check it or keep any of it. It runs inside the guard, so sign-in
    answers first and no body is read before the sign-in check.

    Time: from the route's first asking for the body, each part is waited for no longer than
    what is left of `within_s` (on the engine's clock, which the simulator moves), in the
    route's own task (`asyncio.timeout`), and past it the body stops with a `408`, whether the
    client sends a byte at a time or stops sending (httpx's and uvicorn's timeouts bound
    neither: the server's, between requests only). A wait for the request's turn after a part
    (`core/turns.py`, `Turns.receiving`) is this process's, not the caller's: outside that
    timeout, and `within_s` moves by it. Once the body is whole, what the route waits
    for after it (a client gone, `http.disconnect`) passes untouched. Once the answer has begun
    (a route that streams it without reading its body, whose wait for the client's going reads
    it), a body past its time or its size is the client gone (`http.disconnect`): a status can
    no longer be sent. A refusal mid-body closes the connection (`CLOSE`). With `limit` None (a
    registry served on its own, whose routes cap their own bodies), only the time is held."""

    def __init__(
        self,
        app: ASGIApp,
        limit: int | None,
        within_s: float,
        counted_within: tuple[str, ...] = (),
    ) -> None:
        self.app = app
        self.limit = limit
        self.within_s = within_s
        # Paths an app mounted there counts itself, with a `BodyCap` of its own inside its
        # middleware (the registry, LP-19d): raised from here mid-body, the 413 would pass
        # through that app's middleware as an exception group, and be answered as a 500.
        self.counted_within = counted_within

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = Headers(scope=scope).get("content-length", "")
        limit = self.limit
        if (
            limit is not None
            and declared.isascii()
            and declared.isdigit()
            and int(declared) > limit
        ):
            await self.too_large(scope["path"])(scope, receive, send)
            return
        if self.counted_within and scope["path"].startswith(self.counted_within):
            await self.app(scope, receive, send)
            return
        received = 0
        depth = TextDepth()
        deadline: float | None = None
        arrived = 0.0  # when the last part did
        whole = False
        started = False  # the answer has begun: a status can no longer be sent

        def refused(status: int, detail: str) -> Message:
            if started:  # no status can be sent now: the body ends as the client gone
                return {"type": "http.disconnect"}
            raise StarletteHTTPException(status, detail, CLOSE)  # answered by `_http_error`

        async def arriving() -> Message:
            """The next part, within the time the body has left."""
            nonlocal arrived
            assert deadline is not None
            async with asyncio.timeout(deadline - clock.monotonic()):
                message = await receive()
            arrived = clock.monotonic()
            return message

        turn = TURN.get()
        next_part = arriving if turn is None else turn.turns.receiving(turn, arriving)

        async def counted() -> Message:
            nonlocal received, deadline, whole
            if whole:  # the body is in: a wait for the client's going, never bounded here
                return await receive()
            if deadline is None:
                deadline = clock.monotonic() + self.within_s
            if deadline <= clock.monotonic():
                return refused(408, self.late)
            try:
                message = await next_part()
            except TimeoutError:
                return refused(408, self.late)
            deadline += clock.monotonic() - arrived  # a wait for a turn is not the caller's
            if message["type"] == "http.request":
                part = message.get("body", b"")
                received += len(part)
                whole = not message.get("more_body", False)
                if limit is not None and received > limit:
                    return refused(413, self.detail)
                if limit is not None and depth.fed(part, last=whole):
                    return refused(422, TOO_DEEP_BODY)
            return message

        async def sent(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        await self.app(scope, counted, sent)

    @property
    def detail(self) -> str:
        limit = self.limit or 0
        size = f"{limit // 2**20} MiB" if limit % 2**20 == 0 else f"{limit} bytes"
        return f"a request body is {size} at most"

    @property
    def late(self) -> str:
        return f"a request body arrives within {self.within_s:g} s"

    def too_large(self, path: str) -> JSONResponse:
        """The `413` a route gives (`_http_error`): an OperationOutcome on FHIR routes."""
        if fhir_route(path):
            issue = {"code": "too-costly", "diagnostics": self.detail}
            return operation_outcome(413, [issue], CLOSE)
        return JSONResponse(identified({"detail": self.detail}), 413, CLOSE)


def credential_of(request: Request) -> str | None:
    """The API key a request signs in with, as the hint of its organization is keyed (`Seen`):
    its one `Authorization: Bearer ohk_...` header. None for any other credential: a session's
    cookie names whatever organization its person last chose (`POST /api/auth/organization`
    keeps the session), an access token its client's organization as it stands now, and a CDS
    client's token is new on every call; only a key's organization is fixed when it is made."""
    headers = request.headers.getlist("authorization")
    if len(headers) != 1:
        return None
    scheme, _, credential = headers[0].strip().partition(" ")
    if scheme.lower() != "bearer" or not credential.strip().startswith(KEY_PREFIX):
        return None
    return credential.strip()


def end_turn(request: Request) -> None:
    """The request's turn at this process's work, if it has one (`core/turns.py`), over: wherever
    its slot or its reservation is given back."""
    turn: Turn | None = getattr(request.state, "model_turn", None)
    if turn is not None:
        request.state.model_turn = None
        turn.end()


def give_slot_back(request: Request, work: ModelWork) -> None:
    """The request's slot for work that calls a model, if it holds one, given back: as its answer
    starts, however it ends, or before, by a route whose model work is over and that waits for
    something else (a receipt's head, `server/log_routes.py`)."""
    end_turn(request)
    slot: Slot | None = getattr(request.state, "model_slot", None)
    if slot is not None:
        request.state.model_slot = None
        work.release(slot)


async def to_its_threads_end(work: Callable[[], Awaitable[None]]) -> None:
    """Run `work` (a request, its route included) in a task of its own, and, if this task is
    cancelled, cancel `work` as a task group would, and wait for it to end before ending too.

    A sync route runs in a thread, which nothing can stop. Cancelled as asyncio cancels a task,
    the request's wait on its thread would end at once while the thread ran on: its slot would
    be counted free, the organization it acts for and what it kept left behind, and its caller
    answered (uvicorn's 500) while the work might still commit. The scope's cancellation is
    anyio's, which the wait on a thread is shielded from: it ends `work` at the first wait after
    the thread has ended, as Starlette's `@app.middleware("http")` did through its task group.
    Not cancelled, `work`'s outcome is this task's, its exception unwrapped."""
    scope = anyio.CancelScope()

    async def scoped() -> None:
        with scope:
            await work()

    task = asyncio.ensure_future(scoped())  # a copy of this context: nothing it sets leaks
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        scope.cancel()
        while not task.done():  # however often this task is asked to stop meanwhile
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait((task,))
        if not task.cancelled():
            task.exception()  # retrieved, so never logged as lost: the cancellation goes on
        raise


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
    turns: Turns | None = None,
    keyed: Callable[[Request], object | None] | None = None,
) -> None:
    """Mount the guard. `origins` checks where a request was started; `limiter` and `cap` are
    the rate limits and the principal's daily cap (None: no cap); `acknowledgement` says whether
    the notice is asked for, and `acknowledged` holds the chain ids found to have acknowledged
    it (`create_app`'s set, which the notice's own routes add to). `work` holds the process's
    slots for work that calls a model, and `threads` is the thread pool's size. `turns` is None
    where `MENDARI_DECISIONS_AT_WORK` is 0 (set so, or the slots are off) and no `MENDARI_TURNS`
    is set (`core/turns.py`).
    `keyed` looks a request's idempotency key up (`server/idempotency.py` `look_up_first`): a
    replay, or a request whose key another holds, is let through without a slot, a rate unit or a
    cap unit (ADR-0037, section 2, point 6)."""

    seen = Seen()  # each credential's last organization, a hint `reserve` may refuse by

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
        give_slot_back(request, work)
        reserved: Reserved | None = getattr(request.state, "model_reserved", None)
        if reserved is not None:  # refused before `admit` claimed it, or never claimed
            request.state.model_reserved = None
            work.cancel(reserved)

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
        charged = kind is not None or limiter.on or cap is not None
        # A slot reserved before sign-in stays in the request's state until it is claimed or
        # cancelled here: whatever raises first (the key's look-up, the principal's) leaves it
        # for `give_back`, as the request ends, to cancel. Never held only in a local.
        reserved: Reserved | None = getattr(request.state, "model_reserved", None)
        if charged and keyed is not None and keyed(request) is not None:
            if reserved is not None:  # reserved before sign-in: given back, the replay is free
                request.state.model_reserved = None
                end_turn(request)
                work.cancel(reserved)
            return None  # a replay, or a key another request holds: answered uncharged
        if kind is not None:
            org = principal_of(request).org or tenancy.DEFAULT_ORG
            seen.saw(credential_of(request), org)
            request.state.model_reserved = None
            taken = work.take(org, kind=kind) if reserved is None else work.claim(reserved, org)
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

    async def _guard(app_: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
        """Every request passes the sign-in guard (a no-op in open mode) and the rate limits.
        First, a request another site started reaches only a public route or a page, to read
        (`server/origin.py`). Then a credential in a URL is refused, in every mode: it would end
        up in logs and histories. No body is read here: the routes that read a form refuse a
        credential in it, after this check. A path with an encoded `?` or `#` in it is refused
        before any of them, as a route that does not exist is (`path_is_whole`): every check
        decides on the path the router routes. That comes first of all, liveness included:
        `request.url` drops a line break or a tab from the path, so `/api/health/live%0A` would
        read as the liveness path."""
        request = Request(scope, receive)
        if not path_is_whole(request):
            await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
            return
        if request.url.path == LIVE_PATH and request.method in ("GET", "HEAD"):
            # Liveness: no thread, no credential, no database. Any other method meets every
            # check below, as on every route.
            await app_(scope, receive, send)
            return
        refused = pre_thread_refusal(request)
        if refused is not None:
            await refused(scope, receive, send)
            return
        pool = anyio.to_thread.current_default_thread_limiter()
        if pool.total_tokens != threads:  # each event loop has a pool of its own
            pool.total_tokens = threads
        # A slot for work that calls a model, taken in `admit`, is given back as the route's
        # answer starts (the route has answered: none of those routes streams), and otherwise
        # however the request ends: refused after it, failed, or cut.

        async def answered(message: Message) -> None:
            if message["type"] == "http.response.start":
                give_back(request)
            await send(message)

        async def run() -> None:
            try:
                await guarded(request, app_, scope, receive, answered)
            finally:
                give_back(request)

        try:
            await to_its_threads_end(run)
        finally:
            give_back(request)

    async def guarded(
        request: Request, app_: ASGIApp, scope: Scope, receive: Receive, send: Send
    ) -> None:
        reserved: Reserved | None = getattr(request.state, "model_reserved", None)
        # Between organizations (`MENDARI_TURNS`) a known key's piece waits before sign-in, holding
        # no thread. With `MENDARI_DECISIONS_AT_WORK` alone, as by default, it waits once it is
        # admitted (below), so that a replay, or a refusal in `admit`, never waits behind the
        # decisions at work.
        early = turns is not None and turns.pair > 0
        if early and reserved is not None and reserved.likely is not None:
            await take_turn(request, reserved.likely, reserved.kept)
        refused = await refusal(request)
        if refused is not None:
            await refused(scope, receive, send)
            return
        slot: Slot | None = getattr(request.state, "model_slot", None)
        if slot is not None:  # as sign-in says whose it is, whatever the key's hint said
            await take_turn(request, slot.org, slot.kept)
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
            await app_(scope, receive, send)

    async def take_turn(request: Request, org: str, kept: bool) -> None:
        """The request's turn, as a piece of `org`'s work (`core/turns.py`): the one it has, or
        one asked for now and waited for; none where turns are off or its work takes none. The
        body's waits give it up (`BodyCap`)."""
        kind = model_work(request.method, request.url.path)
        if turns is None or kind is None or not takes_turn(kind, request.url.path):
            return
        turn: Turn | None = getattr(request.state, "model_turn", None)
        if turn is None or turn.org != org:
            end_turn(request)
            turn = request.state.model_turn = await turns.start(org, kept=kept)
            TURN.set(turn)  # this request's own task: its threads see it, and no other request

    def pre_thread_refusal(request: Request) -> Response | None:
        """Checks that need no thread and no database, answered directly on the event loop
        without spawning a request task."""
        try:
            origins.check(request)
            if names_a_credential(request.query_params):
                raise credential_in_url_or_form()
            writes_refused = store.writes_refused
            peer = getattr(app.state, "registry_store", None)
            if writes_refused is None and peer is not None:
                writes_refused = peer.writes_refused
            if writes_refused is not None and request.method not in ("GET", "HEAD", "OPTIONS"):
                return unavailable_response(request.url.path, writes_refused)
            # Work that calls a model, sent with an API key this process has seen sign in,
            # reserves its slot here, on the event loop: refused while every slot is taken, or
            # its key's organization holds its share, before the key's look-up waits for a
            # thread and a reader's connection behind the work in the slots. Keyed or not: a
            # replay gives its reservation back after sign-in (`admit`), and is refused here
            # only while every slot is taken, which it may retry. Any other credential (unknown,
            # a session's, a token) takes its slot after sign-in: one that signs in as nobody
            # holds no slot meanwhile, and is told so (401), not that the server is full.
            kind = model_work(request.method, request.url.path)
            likely = seen.of(credential_of(request)) if kind is not None else None
            if kind is not None and likely is not None:
                reserved = work.reserve(kind, likely)
                if not isinstance(reserved, Reserved):
                    security_log.event("decide.shed", outcome="limited", reason=reserved)
                    return unavailable_response(request.url.path, Overloaded())
                request.state.model_reserved = reserved  # claimed in `admit`, or given back
            return None
        except AuthError as error:
            return error_response(request.url.path, error.status, error)

    async def refusal(request: Request) -> Response | None:
        """The guard's answer to a request it refuses before its route; None: it passes."""
        try:
            # A credential lookup and a limit are database work: in the thread pool, as sync
            # routes are, so a slow database never stalls the event loop.
            return await run_in_threadpool(admit, request)
        except (AuthError, SmartError) as error:
            return error_response(request.url.path, error.status, error)
        except WritesRefused as error:  # a session's refresh, a limit's bucket: writes
            return unavailable_response(request.url.path, error)
        except StoreBusy as error:  # a credential's look-up, a limit's bucket: bounded waits
            log_busy(error)
            return unavailable_response(request.url.path, error)

    # Plain ASGI (`server/asgi.py`): the route runs inside the organization it acts for, in one
    # task with no stream between (`to_its_threads_end`), and its answer, streamed or not,
    # passes through as it was sent.
    app.add_middleware(Handled, handle=_guard)
