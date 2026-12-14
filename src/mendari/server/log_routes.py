# SPDX-License-Identifier: Apache-2.0
"""The log's routes (ADR-0039, points 2, 5 and 7; docs/spec/log.md sections 8, 9 and 10.5), and
what a decision's answer carries of it.

- `GET /api/log/head`: the newest signed head, as its note.
- `GET /api/log/keys`: the log's keys document (`mendari.log-keys/1`).
- `GET /api/log/receipts/{decision_id}` (`?event=<hex event hash>` for another event of the
  decision): the full receipt, `202` with the pending one (less `answer`) while no head covers its
  leaf; `404` where the caller's organization has no such decision or event, and, with its own
  detail, for one chained before this log was opened.
- `GET /api/log/proof/consistency?from=<size>&to=<size>`: between two trees heads cover.
- `GET /api/log/stream` (`?from=<index>&limit=<n>`): the caller's organization's own leaves with
  their payloads and their inclusion proofs in the newest head; in open mode, any organization's
  (`?org=`, `default` unless named). Another organization's is never served.
- `GET /api/log/tile/<L>/<N>[.p/<W>]`: hashes, cut to the newest head. `/api/log/tile/entries/...`
  is the whole tree's entries, every organization's, served only in open mode;
  `/api/log/tile/org/...` the caller's organization's own, as an organization bundle (§8.2).

Every route is scoped as the audit routes are (`server/auth.py`): whoever may read a decision's
audit record (`GET /api/audit/{decision_id}`, which shows every chained payload) may read its
receipt, and so may a key that asked for the decision and may not read the trail (a decide-scoped
key: `receipt`), of that decision's `decision.created` only. An EHR launch's and a CDS client's
credentials are read on their own routes only, so their organization's readers fetch theirs. An
organization's stream and its bundles hold its administrative events (its keys, people, approvals
and holds), so they are its administrators', as `/api/audit/administrative` is.

**A decision's answer** (`receipt_member`) on the three plain-JSON decide routes
(`log_format.ROUTES`) carries `receipt`: pending, with the answer's salt, or full where the caller
sent `Prefer: wait=<1 to 5>` and a head covered the leaf within it. A caller's own salt comes in
`Mendari-Answer-Salt` (`answering_of`), refused with `400` before anything runs where it is not
32 bytes in base64url. The salt is in the answer only: never stored, never logged.

**A wait** is made only where this process runs the log's integrator and is not stopping (`waits`):
elsewhere nothing would sign a head within it (no key, the hosted service, whose scheduled job
integrates, a drain under way), so the pending receipt is answered at once (RFC 7240 lets a server
ignore a preference). The decision is recorded before it: the request gives its slot for the
model's work back first (`give_back`, `server/capacity.py`), and waits on the event loop, holding
no thread of the pool. Each read of the wait is optional: one that fails leaves the pending
receipt, never an error, since the decision is recorded."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable
from typing import Annotated, Any

import anyio
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from mendari import log_format
from mendari.core import clock, ids, tenancy
from mendari.core.audit import Answering
from mendari.core.decision import DecisionResult
from mendari.core.log.receipts import (
    BEFORE_LOG,
    MOST_STREAM_PAGE,
    MOST_WAIT_S,
    STREAM_PAGE,
    Found,
    Receipts,
    Signal,
    checked_hash,
    salt_text,
    tile_named,
    wait_for,
)
from mendari.errors import MendariError, Unavailable
from mendari.log_format import LogRefused

SALT_HEADER = "mendari-answer-salt"
# An integer, 1 to `MOST_WAIT_S` (a digit): no other value waits, and none is read as a number.
_WAIT = re.compile(rf"\Await=([1-{MOST_WAIT_S}])\Z")
_LEVEL = re.compile(r"\A(?:0|[1-9][0-9]?)\Z")
_OCTETS = "application/octet-stream"
NO_SUCH = "no receipt: no such decision or event"
CHAINED_BEFORE = (
    "no receipt: chained before this log was opened (see log.reopened and mendari audit verify)"
)


class LogAnswers:
    """What the decide routes give their answers of the log: the receipts; the signal the
    integrator's thread tells when it saw a newer head (`app.state.log_signal`); whether a wait
    may end in a full receipt here (`waits`: this process runs the integrator and is not
    stopping); and how a request gives its slot for the model's work back (`give_back`)."""

    def __init__(
        self,
        receipts: Receipts,
        signal: Signal,
        now: Callable[[], float] = clock.monotonic,
        *,
        waits: Callable[[], bool] = lambda: False,
        give_back: Callable[[Request], None] = lambda request: None,
    ):
        self.receipts, self.signal, self._clock = receipts, signal, now
        self._waits, self._give_back = waits, give_back

    async def receipt_member(self, request: Request, result: DecisionResult) -> dict[str, Any]:
        """The answer's `receipt` (section 9.2): pending, naming the committed event, with the
        answer's salt; full, with the salt, where the caller asked to wait, a wait may end here,
        and a head covered the leaf in time. A request waits for the integrator's thread and
        integrates nothing; it waits on the event loop, its slot given back first."""
        assert result.event_hash is not None and result.answer_salt is not None
        salt = result.answer_salt
        pending = self.receipts.pending(result.id, result.event_hash, salt)
        seconds = preferred_wait(request)
        if seconds is None or not self._waits():
            return pending
        self._give_back(request)  # the decision is recorded: the wait calls no model

        def found() -> Found | None:
            try:
                return self.receipts.find(result.id)
            except (LogRefused, Unavailable):  # an answer is never held back for the log
                return None

        async def read() -> Found | None:
            return await anyio.to_thread.run_sync(found)

        held = await wait_for(read, self.signal, seconds, self._clock, self._waits)
        if held is None or not held.full:
            return pending
        full = {**held.document, "answer": {"salt": salt_text(salt)}}
        if "event" in full and len(json.dumps(full).encode()) > log_format.MAX_RECEIPT_BYTES:
            del full["event"]  # a receipt is at most 32 KiB, its salt included (section 9.1)
        return full


def answering_of(request: Request, *, outputs: bool) -> Answering:
    """What the answer is committed to (section 9.3): the caller's salt (`Mendari-Answer-Salt`),
    else one drawn now, once, for the decision, before anything runs; `400`, repeating nothing
    of it, for a value that is not 32 bytes in base64url (no padding). `outputs`: the route's
    answer carries the texts held for a person (`/decide`)."""
    given = request.headers.get(SALT_HEADER)
    if given is None:
        return Answering(ids.token_bytes(log_format.SALT_BYTES), outputs=outputs)
    try:
        salt = log_format.read_salt(given)
    except LogRefused:
        raise HTTPException(
            400,
            f"{SALT_HEADER.title()} is not an answer's salt: 32 bytes from a secure random "
            "source, in base64url with no padding",
        ) from None
    return Answering(salt, outputs=outputs)


def preferred_wait(request: Request) -> int | None:
    """The seconds a caller's `Prefer: wait=<n>` asks for, 1 to `MOST_WAIT_S`: any other value,
    or none, is no wait (RFC 7240 lets a server ignore a preference it does not honor)."""
    for header in request.headers.getlist("prefer"):
        for preference in header.split(","):
            token = preference.split(";", 1)[0].strip().lower().replace(" ", "")
            matched = _WAIT.match(token)
            if matched:
                return int(matched.group(1))
    return None


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _unheld(refused: LogRefused) -> HTTPException:
    """The log's rows do not hold what was asked of them: nothing of them is served."""
    return HTTPException(503, f"the log does not hold here ({refused.code}): see audit verify")


def add_log_routes(
    app: FastAPI,
    receipts: Receipts,
    *,
    asker: Callable[[Request], str | None],
    archive_binding: Callable[[str], dict[str, Any] | None] | None = None,
) -> None:
    """Mount the log's routes, over `receipts`. `asker`: who asked, for a caller who may not
    read the audit trail and may fetch only the receipts of the decisions it asked for (None for
    one who may read it)."""

    if archive_binding is not None:

        @app.get("/api/log/archive", tags=["Audit"], summary="This organization's archive bundles")
        def log_archive(request: Request) -> JSONResponse:
            """A signed-in administrator's bundle ID, count and signed size at the last export.
            No caller selects the organization or supplies storage credentials. The archive
            is null until the job publishes a bundle for this organization."""
            org = tenancy.current()
            if not org:
                raise HTTPException(403, "the archive requires an organization")
            if request.query_params:
                raise HTTPException(422, "the archive takes no parameters")
            try:
                item = archive_binding(org)
            except Unavailable:
                raise
            except MendariError:
                raise HTTPException(503, "the archive binding could not be verified") from None
            return JSONResponse({"archive": item}, headers={"Cache-Control": "no-store"})

    @app.get("/api/log/head", tags=["Audit"], summary="The log's newest head")
    def log_head() -> dict[str, Any]:
        """The newest signed head of the log, as its note (docs/spec/log.md section 7), and the
        log's origin. `404` before the first head is signed."""
        found = receipts.head()
        if found is None:
            raise HTTPException(404, "no head is signed yet")
        origin, note = found
        return {"origin": origin, "note": note}

    @app.get("/api/log/keys", tags=["Audit"], summary="The log's keys")
    def log_keys() -> Response:
        """The log's keys document (`mendari.log-keys/1`, section 7.4): its first key and every
        key introduced since. `404` before the first head."""
        try:
            document = receipts.keys()
        except LogRefused as refused:
            raise _unheld(refused) from None
        if document is None:
            raise HTTPException(404, "no key is in force yet")
        return Response(document, media_type="application/json")

    @app.get(
        "/api/log/receipts/{decision_id}",
        tags=["Audit"],
        summary="A decision's receipt",
        responses={202: {"description": "pending: no signed head covers the event yet"}},
    )
    def log_receipt(request: Request, decision_id: str, event: str | None = None) -> JSONResponse:
        """The receipt of the decision's `decision.created` event (`mendari.log-receipt/1`,
        section 9.1), or of its event whose hash is `event`: its leaf, the leaf's inclusion proof
        and the head it is proved in, and the event's payload. `202` with the pending receipt
        (section 9.2) while no head covers it; `404` where the caller's organization has no such
        decision or event, and, with its own detail, for an event chained before this log was
        opened (before its bridge, or before `mendari log reopen`), which is never a leaf of it
        (`audit verify` proves it). Readable by whoever may read the decision's audit record, and
        by whoever asked for the decision (a decide-scoped key, an EHR launch, a CDS client) for
        its `decision.created` only."""
        if event is not None and not checked_hash(event):
            raise HTTPException(422, "event is an event's hash: 64 lowercase hex digits")
        try:
            found = receipts.find(decision_id, event, asker=asker(request))
        except LogRefused as refused:
            raise _unheld(refused) from None
        if found is None:
            raise HTTPException(404, NO_SUCH)
        if found is BEFORE_LOG:
            raise HTTPException(404, CHAINED_BEFORE)
        return JSONResponse(found.document, status_code=200 if found.full else 202)

    @app.get("/api/log/proof/consistency", tags=["Audit"], summary="A consistency proof")
    def log_consistency(
        first: Annotated[int, Query(alias="from", ge=1)],
        second: Annotated[int, Query(alias="to", ge=1)],
    ) -> dict[str, Any]:
        """The proof that the tree of `to` leaves extends that of `from` (section 6.4), each the
        size of a tree a head covers. `404` past the newest head, or with `from` past `to`."""
        try:
            proof = receipts.consistency(first, second)
        except LogRefused as refused:
            raise _unheld(refused) from None
        if proof is None:
            raise HTTPException(404, "no such pair of trees under the newest head")
        return {"proof": [_b64(hashed) for hashed in proof]}

    @app.get("/api/log/stream", tags=["Audit"], summary="An organization's events in the log")
    def log_stream(
        org: str | None = None,
        start: Annotated[int, Query(alias="from", ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=MOST_STREAM_PAGE)] = STREAM_PAGE,
    ) -> dict[str, Any]:
        """The organization's own leaves from the index `from` on, `limit` at most, each with its
        event's payload and its inclusion proof in the newest head (`head`): what section 10.5
        checks complete. A caller bound to an organization reads its own, whatever `org` says
        (as every route scoped to it does); open mode any (`org`, `default` unless named). `404`
        before the first head."""
        bound = tenancy.current()
        try:
            document = receipts.stream(bound or org or tenancy.DEFAULT_ORG, start, limit)
        except LogRefused as refused:
            raise _unheld(refused) from None
        if document is None:
            raise HTTPException(404, "no head is signed yet")
        return document

    @app.get("/api/log/tile/{path:path}", tags=["Audit"], summary="A tile of the log")
    def log_tile(path: str) -> Response:
        """A tile (section 8.1) of the tree the newest head covers: `<L>/<N>[.p/<W>]`, its hashes;
        `entries/<N>[.p/<W>]`, the whole tree's entries (open mode only: they are every
        organization's); `org/<N>[.p/<W>]`, the caller's organization's own entries, numbered
        from 0 (section 8.2). `404` for a tile, or a width, the newest head does not call for."""
        kind, _, rest = path.partition("/")
        named = tile_named(rest)
        if named is None:
            raise HTTPException(404, "no such tile")
        number, width = named
        try:
            if kind == "entries":
                data = receipts.entries(number, width)
            elif kind == "org":
                data = receipts.org_bundle(number, width)
            elif _LEVEL.match(kind):
                data = receipts.tile(int(kind), number, width)
            else:
                data = None
        except LogRefused as refused:
            raise _unheld(refused) from None
        if data is None:
            raise HTTPException(404, "no such tile")
        return Response(data, media_type=_OCTETS)
