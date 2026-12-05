# SPDX-License-Identifier: Apache-2.0
"""Generated cases for FHIR references, resources, bulk exports and SMART URLs."""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from mendari.standards import (
    bulk,
    cds_hooks,
    fhir,
    fhir_search,
    fhir_structure,
    oidc,
    search,
    smart,
    us_core,
)
from tests.support.parser_cases import parser_settings, word


@parser_settings
@given(ident=word, seq=st.integers(1, 2**63 - 1), provenance=st.booleans())
def test_resource_identifiers_and_events(ident: str, seq: int, provenance: bool) -> None:
    ref = "Patient/" + ident
    assert fhir.link_target(ref) == ("Patient", ident)
    assert fhir_search.event_key(f"{ident}-{'p' if provenance else ''}{seq}", provenance) == (
        ident,
        seq,
    )
    assert search.token("urn:synthetic|" + ident) == search.Token("urn:synthetic", ident)
    resource = {"resourceType": "Patient", "id": ident}
    assert not fhir_structure.blocking(fhir_structure.check(resource))
    issues = us_core.validate([resource])
    if issues:
        assert us_core.operation_outcome(issues)["resourceType"] == "OperationOutcome"


@parser_settings
@given(name=word, seconds=st.integers(1, 86400))
def test_service_inputs(name: str, seconds: int) -> None:
    url = "https://example.test/" + name
    assert smart.normalize_base(url + "/") == url
    assert bulk._outputs({"output": [{"url": url}]}) == [{"url": url}]
    assert bulk._retry_after(str(seconds)) == seconds
    assert cds_hooks._token({"fhirAuthorization": {"access_token": name}}) == name
    assert not oidc._valid_jwk({"use": "enc", "kid": name}, "RS256")


@parser_settings
@given(ids=st.lists(word, min_size=1, max_size=6))
def test_bulk_ndjson_round_trip(ids: list[str]) -> None:
    import json
    from pathlib import Path
    from tempfile import TemporaryDirectory

    resources = [{"resourceType": "Patient", "id": ident} for ident in ids]
    with TemporaryDirectory() as temp:
        directory = Path(temp)
        (directory / "patients.ndjson").write_text("\n".join(map(json.dumps, resources)))
        assert list(bulk.read_ndjson(directory)) == resources


@parser_settings
@given(incomplete=word)
def test_incomplete_identity_documents_are_refused_offline(incomplete: str) -> None:
    from unittest.mock import create_autospec

    import pytest

    from mendari.errors import AuthError
    from mendari.standards.fhir_client import GuardedHttp

    http = create_autospec(GuardedHttp, instance=True)
    with pytest.raises(AuthError):
        oidc.verify_id_token(
            incomplete,
            issuer="synthetic",
            audience="fixture",
            nonce="fixture",
            jwks_uri="https://example.test/keys",
            http=http,
        )
    http.get_json.assert_not_called()
