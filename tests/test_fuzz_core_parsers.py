# SPDX-License-Identifier: Apache-2.0
"""Round trips across the manifest, workflow, template and sealed-value readers."""

from __future__ import annotations

import datetime
import json
from typing import Any

import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hypothesis import given
from hypothesis import strategies as st

from mendari.core import agent, checkpoint, origin, patterns, phi, templates, text, workflow_runs
from tests.support.parser_cases import documents, parser_settings, word


@parser_settings
@given(value=documents)
def test_serialized_values_keep_their_meaning(value: Any) -> None:
    raw = json.dumps(value).encode()
    assert agent.parse_json(raw, "fixture.json", "synthetic") == value
    assert agent.parse_yaml(yaml.safe_dump(value).encode(), "fixture.yaml", "synthetic") == value
    assert origin.shape_problem(value, "fixture") is None
    assert origin.long_text(value) is None
    assert text.well_formed(value) == value
    key = bytes(range(32))
    sealed = phi.seal_with(key, b"synthetic", value)
    assert phi.open_with([key], b"synthetic", sealed, "fixture") == (value, phi.key_id(key))


@parser_settings
@given(ids=st.lists(st.uuids(version=4), min_size=1, max_size=4), literal=word, day=st.dates())
def test_workflow_names_templates_and_signed_checkpoints(
    ids: list[Any], literal: str, day: datetime.date
) -> None:
    names = [str(i) for i in ids]
    assert workflow_runs.named([" " + i for i in names]) == tuple(dict.fromkeys(names))
    assert patterns.search("^" + literal + "$", literal, bounded=True)
    assert templates.template_problems(literal, ()) == []
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    pub = checkpoint.load_public(checkpoint.public_text(key.public_key()))
    assert checkpoint.problem(checkpoint.sign("a" * 64, day, key), pub) is None


@parser_settings
@given(value=documents)
def test_manifest_loader_and_parser_refusals(value: Any) -> None:
    """A partial synthetic manifest gets an ordinary validation error at the public entry point."""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    import pytest

    from mendari.errors import AgentValidationError

    with TemporaryDirectory() as temp:
        manifest = Path(temp) / "agent.yaml"
        manifest.write_text(json.dumps({"name": value}))
        with pytest.raises(AgentValidationError):
            agent.load_agent(manifest)
    truncated = json.dumps({"value": value}).encode()[:-1]
    with pytest.raises(AgentValidationError):
        agent.parse_json(truncated, "fixture.json", "synthetic")
    with pytest.raises(AgentValidationError):
        agent.parse_yaml(truncated, "fixture.yaml", "synthetic")


@parser_settings
@given(ids=st.lists(st.uuids(version=4), min_size=1, max_size=6, unique=True))
def test_workflow_readers_follow_parents_before_children(ids: list[Any]) -> None:
    from mendari.core.spec import Outcome

    names = list(map(str, ids))
    rows = [
        workflow_runs.RunRow(
            name,
            "2030-01-01",
            Outcome.AUTO,
            "not_required",
            "digest",
            tuple(names[max(i - 1, 0) : i]),
            None,
        )
        for i, name in enumerate(names)
    ]
    assert workflow_runs.ordered(list(reversed(rows))) == rows
    link = workflow_runs.link((names[-1],), names[0], rows, digest="digest", shadow=False)
    assert {u.id for u in link.upstream} == set(names)
    assert all(u.state == "settled" for u in link.upstream)


def test_reviewed_parser_inventory_is_exercised() -> None:
    """Every reviewed module must have a direct parser call in a property test."""
    import ast
    from pathlib import Path

    groups = {
        "core": {
            "core": "agent origin patterns templates workflow_runs text phi checkpoint",
        },
        "standards": {
            "standards": "fhir_structure fhir fhir_search search us_core cds_hooks oidc smart bulk",
        },
        "server_hub": {
            "server": (
                "shared auth backend_services cds_clients scopes origin limits "
                "security_log audit_routes"
            ),
            "providers": "agent llm http",
            "hub": "archive site_reports site_signing evaluations acceptance yank checkpoint",
            "": "mcp",
        },
    }
    for suite, packages in groups.items():
        target = Path(__file__).with_name(f"test_fuzz_{suite}_parsers.py")
        tree = ast.parse(target.read_text())
        imports = {
            item.asname or item.name: f"{node.module}.{item.name}"
            for node in tree.body
            if isinstance(node, ast.ImportFrom)
            for item in node.names
        }
        called = set()
        for test in tree.body:
            if isinstance(test, ast.FunctionDef) and any(
                isinstance(d, ast.Name) and d.id == "parser_settings" for d in test.decorator_list
            ):
                for call in ast.walk(test):
                    if isinstance(call, ast.Call):
                        alias = ast.unparse(call.func).partition(".")[0]
                        if alias in imports:
                            called.add(imports[alias])
        expected = {
            ".".join(filter(None, ("mendari", package, module)))
            for package, names in packages.items()
            for module in names.split()
        }
        assert expected <= called, expected - called
