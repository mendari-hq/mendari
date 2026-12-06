# SPDX-License-Identifier: Apache-2.0
"""The pages the server serves and the dashboard's files: the console, the API reference, the
invitation page, the status page, the developer landing, the favicon and `/static`.

A page under `dashboard/` is served with each asset's URL versioned (`versioned_page`), so a
deploy that changes a file is never served stale, and under a Content-Security-Policy worked
out from its own HTML (`server/headers.py`). `create_app` mounts the pages last, in two parts
(`add_console_pages`, `add_static_pages`): the routes of written output are mounted between
them, and the developer landing lists every route, so it is built once all are mounted.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from html import escape
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from mendari import __version__, notices
from mendari.core.agent import Agent
from mendari.server import landing
from mendari.server.auth import Auth
from mendari.server.backend_services import BackendSettings
from mendari.server.headers import content_security_policy
from mendari.server.shared import mounted_routes
from mendari.standards.smart import SmartSettings

DASHBOARD_DIR = Path(__file__).resolve().parents[1] / "dashboard"
VENDOR_DIR = DASHBOARD_DIR / "vendor"  # third-party front-end code (scripts/vendor_docs_ui.py)
_IMPORT_MAP = '<script type="importmap"></script>'
_NOTICE_MARKER = "<!-- mendari:notice -->"  # where a page shows the notice (mendari.notices)
_ASSET = re.compile(r'\b(src|href)="(/static/[^"?#]+\.(?:js|css))"')
_VERSIONED_FILE = re.compile(r"^[^/]+/\d+\.\d+\.\d+/[^/]+\Z")  # <package>/<version>/<file>
_ENTRY_MODULE = re.compile(r'<script type="module" src="/static/([^"/?#]+\.js)"')
_IMPORT = re.compile(r'^import (?:[^"\n]* from )?"\./([^"/]+\.js)";$', re.M)


def versioned_page(name: str) -> str:
    """A page under dashboard/ with each asset URL versioned, so a deploy that changes a file
    can never be served stale from a browser or CDN cache: Mendari's own modules and stylesheets
    are stamped with a hash of their content (`?v=`), and a vendored file
    (`/static/vendor/<package>/<file>`) is sent to the path of its package's version.

    Dashboard modules import each other by plain URL ("./ui.js"): a page with an empty import
    map gets one that sends each module its page's scripts reach to its stamped URL, and a
    modulepreload link per module fetches that graph in parallel (the dashboard's whole graph
    from main.js; the /docs landing only docs.js, theme.js and ui.js)."""
    page = (DASHBOARD_DIR / name).read_text(encoding="utf-8")
    page = page.replace(
        _NOTICE_MARKER, f'<p class="preview-notice" role="note">{escape(notices.NOTICE)}</p>'
    )
    if _IMPORT_MAP in page:
        stamped = {
            f"/static/{module}": f"/static/{module}?v={_digest(DASHBOARD_DIR / module)}"
            for module in _module_graph(_ENTRY_MODULE.findall(page))
        }
        preload = "".join(
            f'\n  <link rel="modulepreload" href="{url}">' for url in stamped.values()
        )
        import_map = json.dumps({"imports": stamped})
        page = page.replace(_IMPORT_MAP, f'<script type="importmap">{import_map}</script>{preload}')
    vendored = _vendored()

    def versioned(match: re.Match[str]) -> str:
        attribute, url = match[1], match[2]
        if url.startswith("/static/vendor/"):
            if url not in vendored:
                raise RuntimeError(f"{name}: {url} is in no vendored package's manifest.json")
            return f'{attribute}="{vendored[url]}"'
        return f'{attribute}="{url}?v={_digest(DASHBOARD_DIR / url.removeprefix("/static/"))}"'

    return _ASSET.sub(versioned, page)


def _module_graph(entries: list[str]) -> list[str]:
    """Every dashboard module the entry modules import, directly or not, themselves included
    (static `import … from "./x.js"` lines: the modules use no other kind)."""
    reached: set[str] = set()
    waiting = list(entries)
    while waiting:
        module = waiting.pop()
        if module not in reached:
            reached.add(module)
            waiting.extend(_IMPORT.findall((DASHBOARD_DIR / module).read_text(encoding="utf-8")))
    return sorted(reached)


def _vendored() -> dict[str, str]:
    """`/static/vendor/<package>/<file>` -> the file's URL under its package's version, from
    each package's manifest.json (scripts/vendor_docs_ui.py writes it, and checks the files)."""
    urls: dict[str, str] = {}
    for path in sorted(VENDOR_DIR.glob("*/manifest.json")):
        manifest = json.loads(path.read_text(encoding="utf-8"))
        package = f"/static/vendor/{path.parent.name}"
        urls.update(
            {f"{package}/{f}": f"{package}/{manifest['version']}/{f}" for f in manifest["files"]}
        )
    return urls


class _Static(StaticFiles):
    """The dashboard's files. A vendored file's path names its package's version, so its content
    never changes there: browsers keep it a year without asking again."""

    def file_response(
        self, full_path: os.PathLike[str] | str, *args: Any, **kwargs: Any
    ) -> Response:
        response = super().file_response(full_path, *args, **kwargs)
        path = Path(full_path)
        if path.is_relative_to(VENDOR_DIR) and _VERSIONED_FILE.match(
            path.relative_to(VENDOR_DIR).as_posix()
        ):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def add_console_pages(
    app: FastAPI, auth: Auth, *, page: str, reference: str, reference_csp: str
) -> None:
    """Mount the console (`page`, the dashboard), the API reference (`reference`, under its
    own policy `reference_csp`) and, in memberships mode, the invitation page."""

    @app.get("/", include_in_schema=False)
    def dashboard() -> HTMLResponse:
        return HTMLResponse(page, headers={"cache-control": "no-cache"})

    @app.get("/docs/reference", include_in_schema=False)
    def api_reference() -> HTMLResponse:
        headers = {"cache-control": "no-cache", "content-security-policy": reference_csp}
        return HTMLResponse(reference, headers=headers)

    # The invitation page, memberships mode only (open and claims mode: 404): public and static,
    # never a redirect (auth.py `_RULES`). Its own policy allows its own inline scripts (the one
    # that takes the token out of the address before anything loads, the theme, the import map)
    # and no inline style; never stored, as it holds a token for a moment.
    if auth.memberships:
        invite_page = versioned_page("invite.html")
        invite_csp = content_security_policy(invite_page, inline_styles=False)

        @app.get("/invite", include_in_schema=False)
        def invitation_page() -> HTMLResponse:
            headers = {"cache-control": "no-store", "content-security-policy": invite_csp}
            return HTMLResponse(invite_page, headers=headers)


def add_static_pages(
    app: FastAPI,
    auth: Auth,
    *,
    smart_options: SmartSettings | None,
    backend: BackendSettings | None,
    agents: dict[str, Agent],
) -> None:
    """Mount the status page, the developer landing (with the redirect from FastAPI's ReDoc
    page, which is gone), the favicon and the dashboard's files. Called once every other route
    is mounted: the landing lists them. `smart_options`, `backend` and `agents` say what the
    landing shows: whether the EHR launch and SMART Backend Services are on, and the served
    agents."""

    # The status page (LP-21b): public and static, the same for everyone; it reads readiness
    # (`/api/health/ready`) in the browser, so serving it does no database work. Its own policy
    # allows its inline scripts (the theme, the import map) and no inline style.
    status_page = versioned_page("status.html")
    status_csp = content_security_policy(status_page, inline_styles=False)

    @app.get("/status", include_in_schema=False)
    def status_view() -> HTMLResponse:
        headers = {"cache-control": "no-cache", "content-security-policy": status_csp}
        return HTMLResponse(status_page, headers=headers)

    # Bookmarks and links to FastAPI's ReDoc page, which is gone.
    @app.get("/redoc", include_in_schema=False)
    def to_api_reference() -> RedirectResponse:
        return RedirectResponse("/docs/reference", status_code=308)

    # The developer landing: public and static (server/landing.py). It lists every route, so it
    # is built once all are mounted, from settings only.
    @app.get("/docs", include_in_schema=False)
    def developer_landing() -> HTMLResponse:
        headers = {"cache-control": "no-cache", "content-security-policy": landing_csp}
        return HTMLResponse(landing_page, headers=headers)

    # Browsers ask for /favicon.ico on any page without an icon link (e.g. raw JSON responses).
    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(
            DASHBOARD_DIR / "favicon.ico",
            media_type="image/x-icon",
            headers={"cache-control": "public, max-age=86400"},
        )

    landing_page = landing.page(
        versioned_page("docs.html"),
        version=__version__,
        sign_in=auth.enabled,
        smart_launch=smart_options is not None,
        token_url=None if backend is None else backend.token_url,
        routes=mounted_routes(app),
        permission_for=auth.permission,
        cards=None
        if auth.enabled
        else {agent_id: landing.CardLink(p.manifest.name) for agent_id, p in agents.items()},
    )
    # No style attribute anywhere, so no inline style; its inline scripts (the theme script and
    # the import map) by hash.
    landing_csp = content_security_policy(landing_page, inline_styles=False)

    app.mount("/static", _Static(directory=DASHBOARD_DIR), name="static")
