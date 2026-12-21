# SPDX-License-Identifier: Apache-2.0
"""The recovery journal's custodian as a service (`mendari recovery custodian`, ADR-0042), run on
a machine that is not the database's. It puts `FolderCustodian` behind one bearer token and TLS,
and answers with fixed codes: nothing it was sent is repeated, and nothing it holds is a text.

There is no call that changes or deletes a batch."""

from __future__ import annotations

import hmac
import logging
from collections.abc import Callable

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mendari.core.recovery.custodian import SIGN, Custodian, Ended, Moved
from mendari.core.recovery.journal import (
    LANES,
    MALFORMED,
    MAX_BATCH_BYTES,
    MAX_CUT_BYTES,
    JournalRefused,
)

logger = logging.getLogger("mendari.recovery")
_MOST = max(MAX_BATCH_BYTES, MAX_CUT_BYTES) + 1
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", SIGN[0]: SIGN[1]}


def _refused(status: int, code: str) -> Response:
    return JSONResponse({"error": code}, status, headers=_HEADERS)


async def _body(request: Request) -> bytes | None:
    data = bytearray()
    async for part in request.stream():
        data += part
        if len(data) > _MOST:
            return None
    return bytes(data)


def custodian_app(kept: Custodian, *, token: str) -> Starlette:
    """The service over `kept`. `token` is the one credential: whoever has it can add to a
    journal, only as its key signs, and read tags."""
    if len(token) < 32:
        raise ValueError("a custodian's token has at least 32 characters")

    async def answered(request: Request, work: Callable[[], bytes | None]) -> Response:
        try:
            data = await run_in_threadpool(work)
        except Moved:
            return _refused(409, "moved")
        except Ended:
            return _refused(410, "ended")
        except JournalRefused as refused:
            return _refused(422, refused.code)
        except OSError as error:
            logger.error("the journal's folder failed (%s)", type(error).__name__)
            return _refused(503, "folder")
        if data is None:
            return _refused(404, "none")
        return Response(data, 200, headers=_HEADERS, media_type="application/octet-stream")

    def allowed(request: Request) -> bool:
        given = request.headers.get("authorization", "")
        return hmac.compare_digest(given.encode(), f"Bearer {token}".encode())

    def generation(request: Request) -> int | None:
        said = request.path_params["generation"]
        if said == "latest":
            return None
        if not (said.isascii() and said.isdigit() and 0 < len(said) <= 8):
            raise JournalRefused("generation")
        return int(said)

    async def enrol(request: Request) -> Response:
        if not allowed(request):
            return _refused(401, "token")
        body = await _body(request)
        if body is None:
            return _refused(413, "bound")

        def work() -> bytes:
            kept.enrol(body)
            return b""

        return await answered(request, work)

    async def append(request: Request) -> Response:
        if not allowed(request):
            return _refused(401, "token")
        body = await _body(request)
        if body is None:
            return _refused(413, "bound")

        def work() -> bytes:
            number = generation(request)
            if number is None:
                raise JournalRefused("generation")
            kept.append(request.path_params["deployment"], number, body)
            return b""

        return await answered(request, work)

    async def read(request: Request) -> Response:
        if not allowed(request):
            return _refused(401, "token")
        deployment, what = request.path_params["deployment"], request.path_params["what"]

        def work() -> bytes | None:
            number = generation(request)
            if what == "trusted":
                return kept.trusted(deployment, number)
            if what not in LANES or number is None:
                return None
            begin = request.query_params.get("from", "0")
            if not (begin.isascii() and begin.isdigit() and len(begin) <= 10):
                raise JournalRefused(MALFORMED)
            return kept.lane(deployment, number, what, int(begin))

        return await answered(request, work)

    async def live(_: Request) -> Response:
        return Response(b"ok", 200, headers=_HEADERS, media_type="text/plain")

    return Starlette(
        routes=[
            Route("/live", live, methods=["GET"]),
            Route("/v1/{deployment}", enrol, methods=["PUT"]),
            Route("/v1/{deployment}/{generation}", append, methods=["POST"]),
            Route("/v1/{deployment}/{generation}/{what}", read, methods=["GET"]),
        ]
    )
