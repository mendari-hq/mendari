# SPDX-License-Identifier: Apache-2.0
"""Synthetic wire and storage observations. Rejections include changes under the same keys."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from typing import Any

import pytest
from scripts import check_contracts as check

from tests.support import contract_http


def test_genuine_hash_only_decisions_match_the_record_committed_by_their_events() -> None:
    cases = check.release("0.5.0")["decisions"]["cases"]
    for name, outcome in (("auto", "AUTO"), ("review", "HUMAN_REVIEW")):
        case = cases[name]
        kept = case["record"]
        assert kept["outcome"] == outcome
        assert kept["input"] is None
        assert "policy_replay" not in kept and "record_format" not in kept
        made = case["events"][0]
        assert made["subject"] == kept["id"] and made["kind"] == "decision.created"
        raw = json.dumps(kept, sort_keys=True, separators=(",", ":")).encode()
        assert made["payload"]["record_sha256"] == hashlib.sha256(raw).hexdigest()
        assert any(row["kind"] == "action.proposed" for row in case["events"])
    assert cases["review"]["review_status"] == "pending"
    assert cases["auto"]["review_status"] == "not_required"


def test_the_engine_and_the_kit_exercised_both_message_variants() -> None:
    agent = check.release("0.5.0")["agent"]
    request = agent["minimal"]["request"]
    assert "actions" not in request and "outputs" not in request
    full = agent["declared"]
    assert full["request"]["slot"] != full["request"]["service_id"]
    assert full["request"]["questions"][0]["choices"] == ["z", "a"]
    assert full["request"]["questions"][1]["levels"]["first"]["score"] == 0
    assert full["response"]["answers"]["route"]["value"] == "z"
    assert full["validated"]["service_version"] == full["response"]["service_version"]
    assert full["validated"]["actions"] and full["request"]["outputs"]
    assert agent["refusals"]["incomplete"] == "invalid_response"
    assert agent["refusals"]["probability"] == "invalid_response"
    assert agent["refusals"]["arguments"] == "invalid_response"


def test_every_world_including_hidden_operations_has_an_inventory() -> None:
    http = check.release("0.5.0")["http"]
    routes = http["operations"]
    decision = "POST /api/agents/{namespace}/{name}/decide"
    assert set(routes[decision]) >= {"open", "claims", "memberships", "registry"}
    assert "smart" in routes["POST /auth/token"]
    assert "standalone" in routes["GET /v1/health"]
    assert "registry" in routes["GET /registry/v1/health"]
    assert "GET /api/internal/log" in routes
    assert http["retry"][decision]["policy"] == "keyed"
    assert http["retry"]["GET /fhir/metadata"]["policy"] == "natural"
    assert "GET /api/audit/{decision_id}" in http["retry"]
    assert http["probes"]["replay"]["same_decision"] is True
    assert http["probes"]["replay"]["mismatch"] == 422
    assert http["probes"]["fhir"]["resourceType"] == "CapabilityStatement"


def test_closed_local_references_bind_nested_changes_and_refuse_unknown_targets() -> None:
    target = {"type": "string", "enum": ["a", "b"]}
    doc: dict[str, Any] = {"components": {"schemas": {"Value": target}}}
    ref = {"$ref": "#/components/schemas/Value"}
    before = contract_http.fingerprint(ref, doc)
    target["enum"] = ["b"]
    assert contract_http.fingerprint(ref, doc) != before
    for bad in ("#/components/schemas/Gone", "https://example.invalid/x", "file:///tmp/x", "#"):
        with pytest.raises(ValueError):
            contract_http.fingerprint({"$ref": bad}, doc)


@pytest.mark.parametrize(
    ("path", "replacement"),
    [
        (("agent", "minimal", "request", "actions"), []),
        (("agent", "declared", "request", "slot"), "private-sentinel"),
        (("agent", "declared", "request", "questions", 0, "choices"), ["a", "z"]),
        (("agent", "declared", "response", "answers", "route", "value"), None),
        (("decisions", "cases", "auto", "events", 1, "payload", "free_text"), "false"),
        (("decisions", "cases", "review", "events", 0, "subject"), "another"),
        (("events", "engine", "kinds", "key.revoked"), []),
        (("events", "registry", "kinds", "made.up"), []),
        (("http", "retry", "GET /fhir/metadata", "status"), 201),
        (("http", "probes", "replay", "same_decision"), 1),
        (("http", "operations", "POST /auth/token", "smart"), None),
        (("http", "operations", "GET /fhir/metadata", "open"), {"unknown": True}),
    ],
)
def test_undeclared_differences_are_rejected_without_a_payload_dump(
    path: tuple[str | int, ...], replacement: Any
) -> None:
    before = check.release("0.5.0")
    changed = deepcopy(before)
    value: Any = changed
    for part in path[:-1]:
        value = value[part]
    value[path[-1]] = replacement
    with pytest.raises(ValueError) as caught:
        check.compare(before, changed, changes=[])
    assert str(path[0]) in str(caught.value)
    assert "private-sentinel" not in str(caught.value)
    assert len(str(caught.value)) < 300


def test_a_missing_operation_fails_even_if_its_declaration_was_hidden() -> None:
    before = check.release("0.5.0")
    changed = deepcopy(before)
    del changed["http"]["operations"]["GET /api/internal/log"]
    with pytest.raises(ValueError, match="http"):
        check.compare(before, changed, changes=[])


@pytest.mark.parametrize("fault", ["private", "source", "subject", "writer", "order", "missing"])
def test_public_statements_are_closed_and_bound_to_distinct_private_sources(fault: str) -> None:
    data = check.release("0.5.0")
    groups = check.read(check.BASE / "registry-4.json")
    events = data["events"]
    events["registry"]["mark"] = "mendari-registry/4"
    publication = next(
        field["after"]
        for group in groups
        for field in group["fields"]
        if field["path"] == ["events", "publication"]
    )
    events["publication"] = publication
    check.compare(data, data, changes=[])
    if fault == "private":
        publication[1]["payload"]["by"] = "operator"
    elif fault == "source":
        publication[1]["payload"]["source_sha256"] = publication[2]["payload"]["row"]["sha256"]
    elif fault == "subject":
        publication[3]["subject"] = "other/agent@1.0.0"
    elif fault == "writer":
        historical = check.release("0.5.0")["events"]["publication"][0]
        publication[1] = {**historical, "writer": 4}
    elif fault == "order":
        publication.reverse()
    else:
        del publication[0]
    with pytest.raises(ValueError, match="registry"):
        check.compare(data, data, changes=[])


def test_a_difference_cannot_be_ignored_twice_or_by_a_pattern() -> None:
    changes = check.read(check.BASE / "registry-4.json")
    before = check.release("0.5.0")
    for damaged in (
        [*changes, changes[0]],
        [{"reason": "all", "fields": [{"path": ["http", "*"]}]}],
    ):
        with pytest.raises(ValueError, match="transition"):
            check.compare(before, before, changes=damaged)


def test_no_empty_pair_or_equal_unknown_sample_is_success() -> None:
    with pytest.raises(ValueError):
        check.compare({}, {}, changes=[])
    empty: dict[str, Any] = {kind: {} for kind in ("agent", "http", "events", "decisions")}
    with pytest.raises(ValueError):
        check.compare(empty, empty, changes=[])
