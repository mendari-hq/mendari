# SPDX-License-Identifier: Apache-2.0
"""The headers every response carries, and the middleware that sets them.

`SECURITY_HEADERS` and `HSTS` go on every answer, a page's or the API's. A page's
Content-Security-Policy is worked out from its HTML (`content_security_policy`); any other
answer gets the dashboard's. `add_security_headers` mounts the middleware that sets them,
outside the guard (`server/guard.py`), so the guard's refusals carry them too. The answer to an
unexpected error is made outside every middleware and sets the same headers itself
(`server/errors.py`), and the mounted agent registry reads `SECURITY_HEADERS` and `HSTS` for
its own answers (`hub/registry.py`).
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Mapping

from fastapi import FastAPI, Request
from starlette.datastructures import URL, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mendari.core.https_only import is_local_host
from mendari.server.asgi import Handled
from mendari.server.auth import challenge
from mendari.server.shared import NOTICE_HEADER, REGISTRY_PREFIX

# Every response: no MIME sniffing, no referrer, no framing, no powerful browser features, and
# cross-origin isolation (no other site shares a browsing context or embeds a response).
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}


# Two years, this host only: a custom domain's siblings (the Hub, the website) decide their own.
HSTS = "max-age=63072000"


def content_security_policy(page: str, *, inline_styles: bool = True) -> str:
    """A page's policy: nothing but its own origin. Its inline scripts are allowed by hash, not
    'unsafe-inline' (the dashboard has two: the theme script that runs before first paint, and
    the import map). The dashboard's style attributes (data-driven bar widths) need
    'unsafe-inline' for styles; a page without any passes `inline_styles=False`."""
    inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", page, re.S)
    hashes = " ".join(
        f"'sha256-{base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()}'"
        for script in inline
    )
    styles = "'self' 'unsafe-inline'" if inline_styles else "'self'"
    return "; ".join(
        [
            "default-src 'self'",
            f"script-src 'self' {hashes}".strip(),
            f"style-src {styles}",
            "img-src 'self' data:",
            "connect-src 'self'",
            "font-src 'self'",
            "object-src 'none'",
            "base-uri 'none'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        ]
    )


def add_security_headers(
    app: FastAPI, *, csp: str, registry_headers: Mapping[str, str] | None
) -> None:
    """Mount the middleware that sets the security headers. `csp` is the dashboard's
    Content-Security-Policy, which every answer that sets none of its own gets;
    `registry_headers` the mounted agent registry's own headers (None: no registry is mounted
    here)."""

    def secure(headers: MutableHeaders, status: int, url: URL) -> None:
        """Every response gets a CSP and COEP: a page sets its own policy (computed from its
        HTML), anything else gets the dashboard's. Any host but this machine also gets HSTS."""
        path = url.path
        if registry_headers is not None and path.startswith(REGISTRY_PREFIX):
            # What the engine answers for the mounted registry before the registry is reached
            # (the origin check, the body limit, a 500): the registry's own headers too, so
            # every answer under it carries the policy that loads nothing (LP-19d).
            for name, value in registry_headers.items():
                headers.setdefault(name, value)
        for name, value in SECURITY_HEADERS.items():
            headers.setdefault(name, value)
        if path.startswith("/api/"):  # data, often an organization's: never stored anywhere
            headers["Cache-Control"] = "no-store"
        elif path.startswith(("/auth/", "/smart/", "/cds-services/")) or path == "/fhir/$decide":
            headers.setdefault("Cache-Control", "no-store")
        api = path.startswith(("/api/", "/fhir/")) or path == "/fhir"
        if api and status in (401, 403) and NOTICE_HEADER not in headers:
            headers.setdefault("WWW-Authenticate", challenge())  # RFC 7235 and 6750
        headers.setdefault("Content-Security-Policy", csp)
        headers.setdefault("Cross-Origin-Embedder-Policy", "require-corp")
        if not is_local_host(url.hostname):  # browsers ignore it over plain http
            headers.setdefault("Strict-Transport-Security", HSTS)

    async def _security_headers(app_: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
        """Outside the guard, so refusals from the guard get the headers too: set on the start
        of the answer, as it is sent, whatever follows it (a body streamed in parts too)."""
        url = Request(scope).url

        async def secured(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])  # optional in ASGI: none sent, none yet
                secure(MutableHeaders(scope=message), message["status"], url)
            await send(message)

        await app_(scope, receive, secured)

    app.add_middleware(Handled, handle=_security_headers)  # plain ASGI: `server/asgi.py`
