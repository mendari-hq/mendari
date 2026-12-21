# SPDX-License-Identifier: Apache-2.0
"""A deployment's recovery journal for a test: the real service over a folder, reached by the
real client, with keys made for the tests and no network."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx
from starlette.testclient import TestClient

from mendari.core.recovery.custodian import FolderCustodian, HttpCustodian
from mendari.core.recovery.lane import ErasureLane
from mendari.server.custodian import custodian_app

TOKEN = "synthetic-custodian-token-" + "7" * 16
KEY, TAG_KEY = b"synthetic-journal-signing-seed-1", b"synthetic-journal-tag-key-seed-1"
ADDRESS = "https://custodian.example"


class Line:
    """The way to the custodian, which a test can cut: `down` before a request arrives, `lost`
    after it was done, `instead` answered by something else at its address."""

    def __init__(self, folder: Path):
        self.kept = FolderCustodian(folder)
        self.down = False
        self.lost: Callable[[str], bool] = lambda _: False
        self.instead: tuple[int, bytes] | None = None
        served = TestClient(custodian_app(self.kept, token=TOKEN), base_url=ADDRESS)
        line = self

        class Through(httpx.BaseTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                if line.down:
                    raise httpx.ConnectError("down", request=request)
                if line.instead is not None:
                    status, page = line.instead
                    return httpx.Response(status, content=page, request=request)
                said = served.request(
                    request.method,
                    request.url.raw_path.decode(),
                    headers={"Authorization": request.headers["authorization"]},
                    content=request.read(),
                )
                if line.lost(request.method):
                    raise httpx.ReadTimeout("lost", request=request)
                return httpx.Response(
                    said.status_code, headers=said.headers, content=said.content, request=request
                )

        self.client = httpx.Client(transport=Through())

    def lane(self, *, key: bytes = KEY, tag_key: bytes = TAG_KEY, days: int = 0) -> ErasureLane:
        return ErasureLane(
            HttpCustodian(ADDRESS, TOKEN, client=self.client), key, tag_key, horizon_days=days
        )
