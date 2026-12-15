# SPDX-License-Identifier: Apache-2.0
"""Observe the app, including hidden routes, on the interpreter under test.

Loaded by filename in the isolated driver. All Mendari and fixture imports below
come from that interpreter and the corresponding source tree.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Mount

from mendari.hub.registry import create_registry_app
from mendari.server import auth, idempotency

Document = dict[str, Any]


def digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def closure(operation: Document, doc: Document) -> list[Document]:
    """The operation and its closed reference graph, including siblings.

    Only the local component references used here are supported. Keep a graph,
    rather than recursively duplicating definitions or losing recursive edges.
    """
    definitions: Document = {}
    pending: list[Any] = [operation]
    for _ in range(20_000):
        if not pending:
            return [operation, definitions]
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            pending.extend(item.values())
            if "$dynamicRef" in item or "$recursiveRef" in item:
                raise ValueError("unsupported OpenAPI reference")
            if "$ref" in item:
                ref = item["$ref"]
                if not isinstance(ref, str) or not re.fullmatch(
                    r"#/components/[A-Za-z]+/[A-Za-z0-9_.-]{1,256}", ref
                ):
                    raise ValueError("unsupported OpenAPI reference")
                if ref not in definitions:
                    _, _, group, name = ref.split("/")
                    try:
                        target = doc["components"][group][name]
                    except (TypeError, KeyError) as exc:
                        raise ValueError("missing OpenAPI reference") from exc
                    if not isinstance(target, dict) or len(definitions) >= 256:
                        raise ValueError("invalid or excessive OpenAPI components")
                    definitions[ref] = target
                    pending.append(target)
    raise ValueError("OpenAPI operation exceeds observation limit")


def fingerprint(operation: Document, doc: Document) -> str:
    return digest(closure(operation, doc))


def _walk(routes: Any, prefix: str = "") -> Iterator[tuple[str, str, str]]:
    for route in routes:
        if isinstance(route, Mount):
            if route.routes:
                yield from _walk(route.routes, prefix + route.path)
            elif route.path != "/static":
                raise ValueError("unclassified HTTP mount")
        else:
            if not getattr(route, "methods", None):
                raise ValueError("unclassified HTTP route")
            for method in sorted(route.methods):
                yield method, prefix + route.path, prefix + route.path_format


def _inventory(data: Document, mode: str, app: Any, documents: Document) -> None:
    doc = app.openapi()
    paths = {
        (method.upper(), path): operation
        for path, methods in doc["paths"].items()
        for method, operation in methods.items()
    }
    if not paths or len(paths) > 512:
        raise ValueError("invalid HTTP inventory size")
    # World-level security can change without altering an operation.
    schemes = doc.get("components", {}).get("securitySchemes", {})
    documents[digest(schemes)] = schemes
    data["worlds"][mode] = {
        "openapi": doc["openapi"],
        "security": doc.get("security"),
        "schemes": digest(schemes),
    }
    for method, path, shown in _walk(app.routes):
        key = f"{method} {path}"
        actual = data["operations"].setdefault(key, {})
        if mode in actual or len(data["operations"]) > 512:
            raise ValueError("duplicate or excessive HTTP routes")
        declared = paths.pop((method, shown), None)
        actual[mode] = "hidden"
        if declared is not None:
            graph = closure(declared, doc)
            actual[mode] = digest(graph)
            documents[actual[mode]] = graph
        if mode != "standalone":
            permission = auth.permission_for(method, path, registry=mode == "registry")
            data["permissions"].setdefault(key, {}).setdefault(permission, []).append(mode)
            if method in idempotency.MUTATING and (method, path) not in idempotency.ROUTES:
                raise ValueError("unclassified mutating route")
    if paths:
        raise ValueError("documented HTTP operation has no route")


def _probes(client: TestClient) -> Document:
    """Only structural and protocol facts leave this process, never an HTTP body."""
    from tests.conftest import message

    path = "/api/agents/mendari/portal-message-agent/decide"
    headers = {"Idempotency-Key": '"synthetic-contract-key"'}
    request = message("Please refill my lisinopril, I am running low.", subject="Refill")
    first = client.post(path, headers=headers, json=request)
    again = client.post(path, headers=headers, json=request)
    other = client.post(path, headers=headers, json=message("Another synthetic request."))
    if (first.status_code, again.status_code, other.status_code) != (200, 200, 422):
        raise ValueError("unexpected HTTP replay result")
    capability = client.get("/fhir/metadata")
    discovery = client.get("/cds-services")
    fhir, cds = capability.json(), discovery.json()
    if not cds["services"] or not fhir["rest"]:
        raise ValueError("empty protocol discovery")
    return {
        "replay": {
            "status": first.status_code,
            "first_fields": sorted(first.json()),
            "repeat_fields": sorted(again.json()),
            "same_decision": first.json()["id"] == again.json()["id"],
            "outcome": first.json()["outcome"],
            "replayed": again.headers["idempotent-replayed"],
            "mismatch": other.status_code,
            "error": other.json()["error"],
            "error_fields": sorted(other.json()),
        },
        "fhir": {
            "status": capability.status_code,
            "media": capability.headers["content-type"],
            "resourceType": fhir["resourceType"],
            "version": fhir["fhirVersion"],
            "formats": fhir["format"],
            "resources": sorted(r["type"] for rest in fhir["rest"] for r in rest["resource"]),
        },
        "cds": {
            "status": discovery.status_code,
            "services": sorted([s["id"], s["hook"], sorted(s)] for s in cds["services"]),
        },
    }


def observe(folder: Path, documents: Document) -> Document:
    """The observation. Put what each operation's digest commits to in `documents`, by digest."""
    from tests.support.contract_world import MODES, World

    data: Document = {
        "operations": {},
        "permissions": {},
        "worlds": {},
        "retry": {f"{m} {p}": asdict(rule) for (m, p), rule in idempotency.ROUTES.items()},
        "roles": {role: sorted(perms) for role, perms in auth.PERMISSIONS.items()},
        "auth_rules": digest([(m, p.pattern, p.flags, role) for m, p, role in auth._RULES]),
    }
    for mode in (*MODES, "smart", "hub"):
        path = folder / mode
        path.mkdir()
        with pytest.MonkeyPatch.context() as patch:
            if mode == "open":
                patch.setenv("MENDARI_CDS_SANDBOX", "1")
            elif mode == "smart":
                patch.setenv("MENDARI_BACKEND_SERVICES", "on")
            elif mode == "hub":
                patch.setenv("MENDARI_AGENT_STORE", "on")
                patch.setenv("MENDARI_REGISTRY_URL", "https://registry.example.test")
            base = {"smart": "claims", "hub": "memberships"}.get(mode, mode)
            with World(base, path, patch) as world:
                _inventory(data, mode, world.app, documents)
                if mode == "open":
                    data["probes"] = _probes(world.client)
                elif mode == "smart":
                    discovery = world.client.get("/fhir/.well-known/smart-configuration")
                    refused = world.client.get("/api/review")
                    data["probes"]["smart"] = {
                        "status": discovery.status_code,
                        "discovery": digest(discovery.json()),
                        "scopes": discovery.json()["scopes_supported"],
                        "refusal": refused.status_code,
                        "challenge": refused.headers["www-authenticate"],
                        "error": refused.json()["error"],
                    }
    app = create_registry_app(folder / "standalone.db")
    with TestClient(app) as client:
        _inventory(data, "standalone", app, documents)
        health = client.get("/v1/health")
        data["probes"]["standalone"] = {
            "status": health.status_code,
            "fields": sorted(health.json()),
        }
    if data["retry"].keys() - data["operations"].keys():
        raise ValueError("a retry policy has no observed HTTP route")
    return data
