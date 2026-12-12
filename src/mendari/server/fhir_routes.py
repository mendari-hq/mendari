# SPDX-License-Identifier: Apache-2.0
"""The `/fhir` routes: the `$decide` operation, the conformance resources, and decisions and
their audit trail, read and searched.

Mendari is a decision engine, not a FHIR data server: it serves no clinical resources. FHIR
routes take and answer FHIR R4 JSON only: `add_fhir_media_types` mounts the check
(`fhir_media_refusal`), which `create_app` puts inside the guard, so sign-in answers first.
An error on a FHIR route is an OperationOutcome (`server/errors.py`).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from email.utils import format_datetime
from typing import Any
from urllib.parse import parse_qsl

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Receive, Scope, Send

from mendari import settings
from mendari.core import clock
from mendari.core.agent import Agent
from mendari.core.audit import AuditStore
from mendari.core.db import read_back
from mendari.core.decision import Decision
from mendari.errors import AgentNotFoundError, Unavailable
from mendari.server.asgi import Handled
from mendari.server.auth import Auth, credential_in_url_or_form, names_a_credential, read_body
from mendari.server.backend_services import DISCOVERY_PATH, BackendSettings
from mendari.server.errors import fhir_route, operation_outcome
from mendari.server.fhir_contract import FhirCollection
from mendari.server.fhir_replay import original_work
from mendari.server.shared import (
    AfterQuery,
    JsonBody,
    ShadowQuery,
    links,
    mounted_routes,
    shadow_mode,
)
from mendari.standards import audit_fhir, capability, decide_op, fhir_search
from mendari.standards.search import SPECS, SearchError, handling, searchset
from mendari.standards.search import parse as parse_search
from mendari.standards.terminology import Terminology

_JSON_FORMATS = {"json", "application/json", "application/fhir+json", "text/json"}
_JSON_ACCEPTED = {"*/*", "application/*", "application/json", "application/fhir+json"}
_R4_VERSIONS = {"4.0", "4.0.1"}


def fhir_media_refusal(request: Request) -> JSONResponse | None:
    """R4 content negotiation (http.html): only JSON is offered, so `_format` or an Accept
    header that excludes it is a `406`, a request body in another format a `415`, and a
    `fhirVersion` media type parameter other than R4 is refused the same way. A search's body
    (`POST [type]/_search`) is a form, and only there is a form accepted; a `_format` in that
    form is checked by the route, which reads the body."""
    requested = request.query_params.get("_format")
    if requested is not None and not _offered(requested):
        return _refuse(406, "only JSON is offered: _format must be json")
    accept = request.headers.get("accept")
    if accept and not any(_takes_json(media) for media in accept.split(",")):
        return _refuse(406, "only application/fhir+json (FHIR R4) is offered")
    sent = request.headers.get("content-type")
    if sent and request.method in ("POST", "PUT", "PATCH"):
        media, params = _media_type(sent)
        if request.url.path.endswith("/_search"):
            if media != _FORM:
                return _refuse(415, f"send the search parameters as a form ({_FORM})")
        elif media not in ("application/json", "application/fhir+json"):
            return _refuse(415, "send application/fhir+json: other formats are not accepted")
        if params.get("fhirversion", "4.0") not in _R4_VERSIONS:
            return _refuse(415, "this server speaks FHIR R4 (fhirVersion=4.0)")
    return None


def _offered(format_parameter: str) -> bool:
    """Whether a `_format` value asks for JSON, the only format offered."""
    return format_parameter.split(";")[0].strip().lower() in _JSON_FORMATS


def _takes_json(media_range: str) -> bool:
    media, params = _media_type(media_range)
    try:
        weight = float(params.get("q", "1"))
    except ValueError:
        weight = 1.0
    return (
        media in _JSON_ACCEPTED and weight > 0 and params.get("fhirversion", "4.0") in _R4_VERSIONS
    )


def _media_type(value: str) -> tuple[str, dict[str, str]]:
    media, *rest = value.split(";")
    params = {}
    for part in rest:
        name, _, setting = part.partition("=")
        params[name.strip().lower()] = setting.strip().strip('"')
    return media.strip().lower(), params


def _refuse(status: int, diagnostics: str) -> JSONResponse:
    return operation_outcome(status, [{"code": "not-supported", "diagnostics": diagnostics}])


MAX_SEARCH_FORM_BYTES = 256 * 1024


def form_items(body: bytes) -> list[tuple[str, str]]:
    """A search's form body as (name, value) pairs, in order and with empty values kept (the
    parser decides what an empty value means)."""
    try:
        return parse_qsl(body.decode("utf-8"), keep_blank_values=True, max_num_fields=1000)
    except UnicodeDecodeError:
        problem = "the form body is not UTF-8"
    except ValueError:
        problem = "the form body has more than 1000 parameters"
    raise SearchError([{"code": "invalid", "diagnostics": problem}])


def fhir_base(request: Request) -> str:
    """The absolute FHIR base that served resources refer to and Bundle links use: under
    `MENDARI_PUBLIC_URL` when it is set (behind a proxy, the request's own host may be an
    internal one), else under the request's."""
    public = os.environ.get("MENDARI_PUBLIC_URL", "").strip().rstrip("/")
    return f"{public or str(request.base_url).rstrip('/')}/fhir"


def served(resource: Mapping[str, Any]) -> JSONResponse:
    """A read's answer (R4 http.html): the ETag is the version (`W/"n"`), Last-Modified its
    time. Nothing answers `If-None-Match` with a 304: a version is derived on read, and a
    release may render it differently, so a client's copy is never confirmed as current."""
    meta = resource["meta"]
    modified = datetime.fromisoformat(meta["lastUpdated"]).astimezone(UTC)
    headers = {
        **PRIVATE,
        "etag": f'W/"{meta["versionId"]}"',
        "last-modified": format_datetime(modified, usegmt=True),
    }
    return JSONResponse(dict(resource), media_type="application/fhir+json", headers=headers)


# Tenant-scoped FHIR answers: a shared cache (a CDN, a proxy) must never keep one, and a browser
# must ask again before reusing its own copy.
PRIVATE = {"cache-control": "private, no-cache"}
_FORM = "application/x-www-form-urlencoded"
# What each searchable type searches, and in which order (standards/fhir_search.py).
SEARCHES = {
    "Task": ("decisions as Tasks", "newest first (authoredOn, then id)"),
    "AuditEvent": ("the audit trail", "in chain order, oldest first: the feed to sync from"),
    "Provenance": ("decision provenance", "in chain order, oldest first"),
    "CodeSystem": ("Mendari's CodeSystems", "by id"),
}


def _search_description(resource: str, what: str, order: str) -> str:
    spec = SPECS[resource]
    names = ", ".join(
        f"`{p.name}`" + "".join(f" (`:{m}`)" for m in sorted(p.modifiers)) for p in spec.params
    )
    scope = (
        "The same for every organization."
        if resource == "CodeSystem"
        else "Only your organization's."
    )
    return (
        f"A `searchset` Bundle of {what}, {order}. {scope} Parameters: {names} (definitions in "
        "`/fhir/metadata`). `_count` is 50 by default and at most 500; follow the `next` link "
        "for more. `_total=accurate` adds `total`; `_summary=count` (or `_count=0`) gives only "
        "it. A parameter R4 does not define for the type is ignored, with a warning entry; a "
        "standard one Mendari does not support (`patient`, `subject`, `_sort`, ...) is a `400` "
        "unless `Prefer: handling=lenient`, and `Prefer: handling=strict` refuses unknown ones "
        "too. Dates are UTC: a date alone is that UTC day, a time needs a zone, and `ap` is not "
        "supported."
    )


def _search_parameters(resource: str) -> list[dict[str, Any]]:
    """The type's search parameters as OpenAPI query parameters, for "Try it out"."""
    return [
        {
            "name": name,
            "in": "query",
            "required": False,
            "schema": {"type": "string"},
            "description": documentation,
        }
        for name, documentation in _search_fields(resource)
    ]


def _search_form(resource: str) -> dict[str, Any]:
    properties = {
        name: {"type": "string", "description": documentation}
        for name, documentation in _search_fields(resource)
    }
    schema = {"type": "object", "properties": properties}
    return {"required": False, "content": {_FORM: {"schema": schema}}}


def _search_fields(resource: str) -> list[tuple[str, str]]:
    fields = [
        (f"{p.name}:{modifier}" if modifier else p.name, p.documentation)
        for p in SPECS[resource].params
        for modifier in ("", *sorted(p.modifiers))
    ]
    return [
        *fields,
        ("_count", "Entries per page: 50 by default, at most 500; 0 for the total only."),
        ("_total", "accurate adds Bundle.total (none and estimate give none)."),
        ("_summary", "count: the total and no entries."),
        ("cursor", "Where a page starts: copy it from a next link, never build it."),
    ]


def add_fhir_routes(
    app: FastAPI,
    auth: Auth,
    store: AuditStore,
    *,
    agents: dict[str, Agent],
    agent_or_404: Callable[[str], Agent],
    decision_for: Callable[[str], Decision],
    backend: BackendSettings | None,
    terms: Terminology,
) -> None:
    """Mount the `/fhir` routes. `agents`, `agent_or_404` and `decision_for` are
    `server/serving.py`'s; `backend` says whether SMART Backend Services is on (the
    CapabilityStatement says so); `terms` holds the CodeSystems and NamingSystems the served
    agents need."""

    # -- FHIR: the $decide operation and conformance resources --------------------------------

    @app.post(
        "/fhir/$decide",
        tags=["FHIR and CDS Hooks"],
        summary="$decide: a decision as FHIR",
        responses={200: {"model": FhirCollection}},
    )
    def fhir_decide(
        http: Request,
        payload: JsonBody,
        after: AfterQuery = None,
        shadow: ShadowQuery = None,
    ) -> JSONResponse:
        """Mendari's FHIR operation (system level, POST only): `Parameters` in (`agent`, `version`,
        `data` as a Bundle, `focus`), a `collection` Bundle out. Its first entry, a
        `GuidanceResponse`, is the decision; act on `outputParameters.outcome`, never on
        `status`. Then a RequestGroup and the Task (under BLOCK and ABSTAIN, the agent's fallback),
        the answers as Parameters, an OperationOutcome when there are findings, and the audit
        trail's Provenance, read back once the decision is recorded. A database still busy then
        never holds the answer back: the Bundle comes without the Provenance, and an
        OperationOutcome issue (`information`, `incomplete`) says so and where to read it
        (`GET /fhir/Provenance?target=Task/{id}`). The definition:
        `/fhir/OperationDefinition/decide`. Errors are OperationOutcomes.

        Reuse the same `Idempotency-Key` and Parameters to recover the original decision for
        one day. A replay carries creation Provenance and reports unavailable fields as
        informational issues. If the original proposal cannot be targeted safely, a terminal
        `409` OperationOutcome identifies the decision without proposing another Task.

        Pass `?after=<id>` or header `X-Mendari-After` (at most 16) to link into an existing
        workflow run (`422` malformed/empty/full, `404` unknown/other org/other agent, `409` two
        runs or shadow/live mix), and `?shadow=true` or `X-Mendari-Shadow: 1` for shadow mode;
        read the workflow run at `GET /api/workflow-runs/{decision_id}`."""
        after_ids = links(http)
        is_shadow = shadow_mode(http)
        request = decide_op.parse(payload)
        with original_work() as keyed:
            agent = agent_or_404(request.agent)
            if request.version is not None and request.version != agent.version:
                # The caller's version is not repeated (ADR-0031 §3: no error repeats a value of
                # the body), only the one served.
                raise AgentNotFoundError(
                    f"{agent.id} is served here at version {agent.version}, "
                    "not the version asked for"
                )
            decision = decision_for(agent.id)
            if keyed and agent.digest != decision.agent.digest:
                # A promotion raced the version check. Do not decide under one
                # digest and render another digest's displays and labels.
                raise HTTPException(409, "The served agent changed during version selection.")
            focus = decide_op.focus_in(request.data, request.focus)
            result, task = decision.decide_fhir(
                request.data, focus=focus, shadow=is_shadow, after=after_ids
            )
        try:
            record = read_back(lambda: store.get(result.id))  # recorded: answered from it
        except Unavailable:
            # Recorded, so answered all the same (ADR-0039, point 5): without its Provenance.
            bundle = decide_op.response(result, task, agent, None, request.data)
            return JSONResponse(bundle, media_type="application/fhir+json")
        if record is None:  # every decision this server makes is recorded
            raise RuntimeError(f"decision {result.id} is not in the audit trail")
        created = next(e for e in record["events"] if e["event"] == "decision.created")
        event = {**created, **{k: record[k] for k in ("agent_id", "agent_version", "record")}}
        provenance = audit_fhir.provenance({**event, "decision_id": result.id})
        bundle = decide_op.response(result, task, agent, provenance, request.data)
        return JSONResponse(bundle, media_type="application/fhir+json")

    @app.get(
        "/fhir/metadata",
        tags=["FHIR and CDS Hooks"],
        summary="CapabilityStatement",
    )
    def fhir_metadata(request: Request) -> Response:
        """What this deployment's FHIR routes do, built from the routes that are mounted. Mendari
        is a decision engine, not a FHIR data server: it serves no clinical resources. `version`
        changes with any change to the statement and `date` is when that version went live
        here; the ETag follows the content."""
        place = settings.deployment_place()
        statement = capability.capability_statement(
            mounted_routes(app),
            agents,
            sign_in=auth.enabled,
            backend_services=backend is not None,
            since=lambda version: store.capability_since(place[0], version),
            public_url=os.environ.get("MENDARI_PUBLIC_URL", "").strip() or None,
            place=place,
        )
        body = json.dumps(statement, separators=(",", ":"))
        etag = f'W/"{hashlib.sha256(body.encode()).hexdigest()[:16]}"'
        headers = {"etag": etag, "cache-control": "no-cache"}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return Response(body, media_type="application/fhir+json", headers=headers)

    @app.get(
        "/fhir/CodeSystem/{resource_id}",
        tags=["FHIR and CDS Hooks"],
        summary="Read a Mendari CodeSystem",
    )
    def fhir_code_system(resource_id: str) -> JSONResponse:
        """One of the CodeSystems Mendari's FHIR uses (decision outcomes, audit events, agents,
        work queues, each agent's question labels), generated from the code and the served
        agents. Its canonical `url` is on mendari.co; each deployment serves its own copy."""
        return conformance(terms.get("CodeSystem", resource_id))

    @app.get(
        "/fhir/NamingSystem/{resource_id}",
        tags=["FHIR and CDS Hooks"],
        summary="Read a Mendari NamingSystem",
    )
    def fhir_naming_system(resource_id: str) -> JSONResponse:
        """One of the identifier systems Mendari's FHIR uses (decision ids, workflow run ids,
        input hashes, agent versions)."""
        return conformance(terms.get("NamingSystem", resource_id))

    @app.get(
        "/fhir/OperationDefinition/{resource_id}",
        tags=["FHIR and CDS Hooks"],
        summary="Read the $decide OperationDefinition",
    )
    def fhir_operation_definition(resource_id: str) -> JSONResponse:
        """The definition of `$decide` (id `decide`)."""
        return conformance(decide_op.operation_definition() if resource_id == "decide" else None)

    def conformance(resource: Mapping[str, Any] | None) -> JSONResponse:
        if resource is None:
            raise HTTPException(404, "no such resource here")
        return JSONResponse(dict(resource), media_type="application/fhir+json")

    # -- FHIR: decisions and their audit trail, read and searched ------------------------------
    # Read-only and scoped to the caller's organization in SQL (another organization's resource
    # is a 404, as an unknown one is); no read writes to the audit trail, whatever the PHI mode.

    @app.get(
        "/fhir/Task/{resource_id}",
        tags=["FHIR and CDS Hooks"],
        summary="Read a decision as a Task",
    )
    def fhir_task(request: Request, resource_id: str) -> Response:
        """A Mendari decision as a FHIR Task (ADR-0003): the decision itself, not the work item it
        routes. `requested` while it waits for a reviewer in Mendari, `completed` once its answer
        is final, `failed` when the input was refused; `businessStatus` is the outcome. The
        latest version; the ETag is `W/"{versionId}"`. No conditional read: an `If-None-Match`
        always gets the resource."""
        versions = fhir_search.task(store, resource_id, base=fhir_base(request))
        if versions is None:
            raise HTTPException(404, "no such Task here")
        return served(versions[-1])

    @app.get(
        "/fhir/Task/{resource_id}/_history/{version_id}",
        tags=["FHIR and CDS Hooks"],
        summary="Read a version of a decision's Task",
    )
    def fhir_task_version(request: Request, resource_id: str, version_id: str) -> Response:
        """One version of a decision's Task (vread). Its versions are the events that changed
        the decision: 1 when it was made, then each review resolved and outcome recorded, in
        chain order; each version's Provenance is in `relevantHistory`."""
        versions = fhir_search.task(store, resource_id, base=fhir_base(request))
        number = int(version_id) if re.fullmatch(r"[1-9]\d{0,8}", version_id) else 0
        if versions is None or not 1 <= number <= len(versions):
            raise HTTPException(404, "no such Task version here")
        return served(versions[number - 1])

    @app.get(
        "/fhir/AuditEvent/{resource_id}",
        tags=["FHIR and CDS Hooks"],
        summary="Read an audit event",
    )
    def fhir_audit_event(request: Request, resource_id: str) -> Response:
        """One event of a decision's hash-chained audit trail (id `{decision id}-{chain
        position}`), with its hashes; `entity` refers to the decision's Task."""
        resource = fhir_search.audit_event(store, resource_id, base=fhir_base(request))
        if resource is None:
            raise HTTPException(404, "no such AuditEvent here")
        return served(resource)

    @app.get(
        "/fhir/Provenance/{resource_id}",
        tags=["FHIR and CDS Hooks"],
        summary="Read a decision's provenance",
    )
    def fhir_provenance(request: Request, resource_id: str) -> Response:
        """Who made a version of a decision's Task, and how (id `{decision id}-p{chain
        position}`): the engine created it, a reviewer verified or changed it, a downstream
        system recorded what really happened. `target` is the Task version it made."""
        resource = fhir_search.provenance(store, resource_id, base=fhir_base(request))
        if resource is None:
            raise HTTPException(404, "no such Provenance here")
        return served(resource)

    def search_page(request: Request, resource: str, items: list[tuple[str, str]]) -> Response:
        """One `searchset` page: the URL's parameters, then a POST body's (R4 http.html)."""
        search = parse_search(
            SPECS[resource], items, handling(", ".join(request.headers.getlist("prefer")) or None)
        )
        base = fhir_base(request)
        found = fhir_search.find(store, search, base=base, terminology=terms)
        bundle = searchset(
            base=base,
            search=search,
            resources=found.resources,
            total=found.total,
            next_key=found.next_key,
            timestamp=clock.utc_iso(),
        )
        return JSONResponse(bundle, media_type="application/fhir+json", headers=PRIVATE)

    def search_get(resource: str) -> Callable[[Request], Response]:
        def endpoint(request: Request) -> Response:
            return search_page(request, resource, request.query_params.multi_items())

        return endpoint

    def search_post(resource: str) -> Callable[[Request], Awaitable[Response]]:
        """Async only to read the form body; the search runs in the thread pool, as every sync
        route does, so the event loop never waits on the database."""

        async def endpoint(request: Request) -> Response:
            body = await read_body(request, MAX_SEARCH_FORM_BYTES)
            if body is None:
                kib = MAX_SEARCH_FORM_BYTES // 1024
                issue = {"code": "too-costly", "diagnostics": f"a search form is {kib} KiB at most"}
                return operation_outcome(413, [issue])
            form = form_items(body)
            if names_a_credential(name for name, _ in form):
                raise credential_in_url_or_form()
            items = [*request.query_params.multi_items(), *form]
            if any(name == "_format" and not _offered(value) for name, value in items):
                return _refuse(406, "only JSON is offered: _format must be json")
            return await run_in_threadpool(search_page, request, resource, items)

        return endpoint

    for resource, (what, order) in SEARCHES.items():
        app.add_api_route(
            f"/fhir/{resource}",
            search_get(resource),
            methods=["GET"],
            tags=["FHIR and CDS Hooks"],
            summary=f"Search {what}",
            description=_search_description(resource, what, order),
            openapi_extra={"parameters": _search_parameters(resource)},
        )
        app.add_api_route(
            f"/fhir/{resource}/_search",
            search_post(resource),
            methods=["POST"],
            tags=["FHIR and CDS Hooks"],
            summary=f"Search {what} (POST)",
            description=f"`GET /fhir/{resource}` with its parameters in a form body "
            "(`application/x-www-form-urlencoded`), so they stay out of URLs and logs. "
            "Parameters in the URL count too, before the body's. The form is 256 KiB at most "
            "(a `413` otherwise).",
            openapi_extra={"requestBody": _search_form(resource)},
        )


def add_fhir_media_types(app: FastAPI) -> None:
    """Mount the check of a FHIR request's media types."""

    async def _fhir_media_types(app_: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
        """FHIR routes speak FHIR R4 JSON only. Inside the guard, so sign-in answers first. The
        SMART configuration is plain JSON whatever the client accepts (SMART App Launch 2.2)."""
        request = Request(scope, receive)
        if fhir_route(request.url.path) and request.url.path != DISCOVERY_PATH:
            refused = fhir_media_refusal(request)
            if refused is not None:
                await refused(scope, receive, send)
                return
        await app_(scope, receive, send)

    app.add_middleware(Handled, handle=_fhir_media_types)  # plain ASGI: `server/asgi.py`
