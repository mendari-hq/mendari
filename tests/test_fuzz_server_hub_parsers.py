# SPDX-License-Identifier: Apache-2.0
"""Synthetic request, provider reply and registry record format properties."""

from __future__ import annotations

import base64
import json
from datetime import date
from typing import Any
from urllib.parse import urlencode

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError
from starlette.requests import Request

from mendari import mcp
from mendari.errors import HubError, ProviderError
from mendari.hub import (
    acceptance,
    archive,
    checkpoint,
    evaluations,
    site_reports,
    site_signing,
    yank,
)
from mendari.providers import agent, http, llm
from mendari.server import (
    audit_routes,
    auth,
    backend_services,
    cds_clients,
    limits,
    origin,
    scopes,
    security_log,
    shared,
)
from mendari.standards.search import encode_cursor
from tests.support.parser_cases import documents, parser_settings, word


@parser_settings
@given(name=word, count=st.integers(1, 9999), shadow=st.booleans())
def test_request_fields(name: str, count: int, shadow: bool) -> None:
    query = urlencode({"after": name, "shadow": str(shadow).lower()}).encode()
    rid = f"fixture-{name}"
    req = Request(
        {
            "type": "http",
            "headers": [(b"x-request-id", rid.encode())],
            "query_string": query,
            "client": ("127.0.0.1", 1234),
        }
    )
    assert shared.shadow_mode(req) == shadow
    assert shared.links(req) == [name]
    assert security_log.new_request_id(req.scope, on_vercel=False) == rid
    assert limits.parse_rate(f"{count}/min", "fixture").count == count
    assert limits.client_ip(req) == "127.0.0.1"
    assert auth.safe_next("/" + name) == "/" + name
    assert auth.jwt_credential("Bearer " + name + ".test") == name + ".test"
    assert not scopes.parse_lenient(name).fhir
    url = "https://example.test/" + name
    assert origin.origin_of(url) == "https://example.test"
    http.require_https(url, "fixture")
    cursor = encode_cursor({"subject": name, "hash": "1" * 64})
    assert audit_routes.administrative_cursor(cursor) == (name, "1" * 64)


@parser_settings
@given(value=documents)
def test_protocol_readers(value: Any) -> None:
    raw = json.dumps(value)
    segment = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    obj = value if isinstance(value, dict) else None
    assert backend_services._segment(segment) == cds_clients._json_segment(segment) == obj
    reply = {"choices": [{"message": {"content": raw}}]}
    if value == {}:
        assert llm.validate_response(reply, {})[0] == {}
    else:
        with pytest.raises(ProviderError):
            llm.validate_response(reply, {})
    with pytest.raises(ProviderError):
        agent.validate_response({"synthetic": value}, {})
    mcp._only({"fixture": value}, {"fixture"})
    with pytest.raises(mcp.ToolError):
        mcp._no_arguments({"fixture": value})


@parser_settings
@given(day=st.dates(), raw_key=st.binary(min_size=32, max_size=32), value=documents)
def test_registry_record_readers(day: date, raw_key: bytes, value: Any) -> None:
    key = Ed25519PrivateKey.from_private_bytes(raw_key)
    public = archive.load_public_key(archive.public_pem(key.public_key()))
    signed = checkpoint.sign("a" * 64, day, key)
    assert checkpoint.problem(signed, public) is None
    missing = {"synthetic": value}
    assert acceptance.shape_problem(missing) and yank.shape_problem(missing)
    assert site_signing.shape_problem(missing, "mendari.site-submission/1")
    with pytest.raises(ValidationError):
        site_reports.Submission.model_validate(missing)
    with pytest.raises(HubError):
        evaluations.parse(missing)


@parser_settings
@given(content=word)
def test_unsigned_archive_is_refused(content: str) -> None:
    import io
    import tarfile

    data = io.BytesIO()
    payload = content.encode()
    with tarfile.open(fileobj=data, mode="w:gz") as bundle:
        item = tarfile.TarInfo("agent/fixture.txt")
        item.size = len(payload)
        bundle.addfile(item, io.BytesIO(payload))
    with pytest.raises(HubError, match="no manifest or no signature"):
        archive.verify(data.getvalue(), {})
