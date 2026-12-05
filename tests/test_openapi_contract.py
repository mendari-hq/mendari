# SPDX-License-Identifier: Apache-2.0
"""Drive the surface described by each local deployment's own OpenAPI document."""

from __future__ import annotations

import json
import re
import socket
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from mendari.server.app import create_app
from mendari.server.errors import fhir_route
from mendari.standards import fhir_structure
from tests.conftest import TRIAGE_DIR, encrypt_mode, encrypted_store, member, signed_in
from tests.test_registry_mount import APP, IDP

MARKER = "synthetic_contract_value_81374"


def sample(schema: dict[str, Any], document: dict[str, Any]) -> Any:
    """Construct a small JSON value from OpenAPI 3.1's request schema."""
    if "$ref" in schema:
        target = document
        for key in schema["$ref"].removeprefix("#/").split("/"):
            target = target[key]
        return sample(target, document)
    for key in ("const", "default"):
        if key in schema:
            return schema[key]
    for key in ("enum", "examples"):
        if schema.get(key):
            return schema[key][0]
    for key in ("anyOf", "oneOf"):
        if key in schema:
            return sample(schema[key][0], document)
    kind = schema.get("type")
    if kind == "object":
        return {
            key: sample(schema["properties"][key], document) for key in schema.get("required", [])
        }
    if kind == "array":
        return [sample(schema.get("items", {}), document) for _ in range(schema.get("minItems", 0))]
    if kind == "string":
        if schema.get("pattern") == r"^ohi_[A-Za-z0-9_-]{43}$":
            return "ohi_" + "a" * 43
        length = max(1, schema.get("minLength", 0))
        if schema.get("pattern") in {r"^[0-9a-f]{16}$", r"^[0-9a-f]{64}$"}:
            length = int(schema["pattern"].split("{")[1].split("}")[0])
        if length <= len(MARKER) <= schema.get("maxLength", len(MARKER)) and re.search(
            schema.get("pattern", ".*"), MARKER
        ):
            return MARKER
        return "a" * length
    if kind in ("integer", "number"):
        return schema.get("minimum", 1)
    if kind == "boolean":
        return False
    return None if kind == "null" else {}


@pytest.mark.parametrize("mode", ["open", "claims", "memberships", "registry"])
def test_every_documented_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    if mode != "open":
        monkeypatch.setenv("MENDARI_ACCOUNTS", "memberships" if mode == "registry" else mode)
        monkeypatch.setenv("MENDARI_OIDC_ISSUER", IDP)
        monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "contract")
        monkeypatch.setenv("MENDARI_PUBLIC_URL", APP)
        encrypt_mode(monkeypatch)
    if mode == "registry":
        monkeypatch.setenv("MENDARI_REGISTRY", "on")
        monkeypatch.setenv("MENDARI_AGENT_STORE", "on")
        monkeypatch.setenv("MENDARI_REGISTRY_REVIEW_ORG", "contract")

    def offline(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("the contract test attempted a network connection")

    monkeypatch.setattr(socket, "create_connection", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    headers = {}
    if mode != "open":
        with encrypted_store(tmp_path / "contract.db") as store:
            headers = (
                signed_in(store, role="admin")
                if mode == "claims"
                else member(store, org="contract", roles=["admin"])
            )
    app = create_app(db_path=tmp_path / "contract.db", agents_paths=[TRIAGE_DIR])
    doc = app.openapi()
    for schema in doc["components"]["schemas"].values():
        Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(doc)
    checked = 0
    echoed: list[str] = []
    with TestClient(app, base_url=APP, follow_redirects=False, headers=headers) as client:
        for path, operations in doc["paths"].items():
            for method, operation in operations.items():
                url = re.sub(
                    r"\{([^}]+)\}",
                    lambda m: {"namespace": "mendari-test", "name": "triage"}.get(m[1], "contract"),
                    path,
                )
                query = {
                    p["name"]: MARKER for p in operation.get("parameters", []) if p["in"] == "query"
                }
                body = operation.get("requestBody", {}).get("content", {})
                for boundary in (False, True):
                    args: dict[str, Any] = {}
                    if body:
                        media, description = next(iter(body.items()))
                        schema = description.get("schema", {})
                        value = {"contract_probe": MARKER} if boundary else sample(schema, doc)
                        if not boundary:
                            validator.evolve(schema=schema).validate(value)
                        if media == "application/json":
                            args["json"] = value
                        elif media == "application/x-www-form-urlencoded":
                            args["data"] = value
                        else:
                            args.update(content=b"", headers={"content-type": media})
                    params = {
                        p["name"]: sample(p.get("schema", {}), doc)
                        for p in operation.get("parameters", [])
                        if p["in"] == "query" and p.get("required")
                    }
                    answer = client.request(
                        method,
                        url,
                        params={**(query if boundary else params), "contract_probe": MARKER},
                        **args,
                    )
                    label = f"{mode} {method.upper()} {path} -> {answer.status_code}"
                    assert answer.status_code < 500, label
                    assert answer.headers.get("x-request-id"), label
                    checked += 1
                    if answer.status_code >= 400:
                        if MARKER in answer.text:
                            echoed.append(f"{label}: {answer.text[:160]}")
                        if path.startswith("/api/") and not fhir_route(url):
                            assert {"detail", "request_id"} <= answer.json().keys(), label
                    if answer.status_code == 204:
                        assert not answer.content, label
                    elif fhir_route(url) and "json" in answer.headers.get("content-type", ""):
                        assert not fhir_structure.blocking(fhir_structure.check(answer.json())), (
                            label
                        )
                    elif answer.is_success and path.startswith(("/api/", "/registry/")):
                        content = operation["responses"][str(answer.status_code)].get("content", {})
                        media = answer.headers.get("content-type", "").split(";")[0]
                        if "ndjson" in media:
                            for line in answer.iter_lines():
                                json.loads(line)
                        elif "json" in media and media in content:
                            validator.evolve(schema=content[media]["schema"]).validate(
                                answer.json()
                            )
    assert not echoed, "\n".join(echoed)
    assert checked == 2 * {"open": 88, "claims": 88, "memberships": 103, "registry": 176}[mode]


def test_missing_agent_query_stays_out_of_error_detail(tmp_path: Path) -> None:
    case = json.loads(
        (Path(__file__).parent / "fixtures/contract/missing-agent-query.json").read_text()
    )
    app = create_app(db_path=tmp_path / "audit.db", agents_paths=[TRIAGE_DIR])
    with TestClient(app) as client:
        answer = client.get(case["path"], params=case["query"])
    assert answer.status_code == case["status"]
    assert case["query"]["agent_id"] not in answer.text
