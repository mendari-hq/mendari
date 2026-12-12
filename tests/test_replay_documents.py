# SPDX-License-Identifier: Apache-2.0
"""Canonical replay envelopes, byte limits, and a detached invocation without a database."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mendari import Decision, load_agent
from mendari.core import replay
from mendari.core import replay_wire as grammar
from mendari.evals.harness import load_dataset
from tests.conftest import DEMO_AGENT_DIR, ROOT
from tests.support.replay_demo import projection
from tests.test_policy_replay import member, wire


@pytest.fixture(scope="module")
def record() -> dict[str, Any]:
    agent = load_agent(DEMO_AGENT_DIR)
    inputs = load_dataset(agent.path("data/test.jsonl"), name="test").records[0]["input"]
    decision = Decision(agent, origin_cap=False).decide(inputs, shadow=True)
    return {
        **decision.to_record(),
        "input": None,
        "record_format": grammar.RECORD,
        "policy_replay": json.loads(projection(agent, decision)),
    }


def test_a_valid_full_record_uses_the_member_without_claiming_authentication(
    record: dict[str, Any],
) -> None:
    report = replay.document(wire(record), candidate=True)
    assert report.status == report.candidate == "same" and not report.authenticated
    assert replay.document(wire({**record, "extra": False})).status == "invalid"
    for key in ("record_format", "policy_replay", "shadow", "id", "created_at", "input"):
        incomplete = {k: value for k, value in record.items() if k != key}
        assert replay.document(wire(incomplete)).status == "invalid", key
    for name, changed in (
        ("agent", {"digest": "sha256:" + "b" * 64}),
        ("outcome", "ABSTAIN" if record["outcome"] != "ABSTAIN" else "BLOCK"),
        ("priority", 3),
        ("rule", []),
        ("recommendation", 0),
        ("shadow", {"held_from": False}),
        ("answers", []),
        ("reasons", "private"),
        ("id", {}),
        ("cost_usd", float("nan")),
        ("input", {"extra": "\ud800"}),
    ):
        report = replay.document(wire({**record, name: changed}))
        assert report.status == "invalid", name
        assert "private" not in repr(report)


@pytest.mark.parametrize("code", ["no_basis", "bounds"])
def test_an_unavailable_marker_never_makes_a_broken_envelope_valid(
    record: dict[str, Any], code: str
) -> None:
    marker = {"format": grammar.FORMAT, "branch": "unavailable", "code": code}
    envelope = {**record, "policy_replay": marker}
    for report in (replay.document(wire(envelope)), replay.verify(wire(marker))):
        assert report.status == "unavailable" and report.exit_code == 2
    for value in (
        {"record_format": grammar.RECORD, "policy_replay": marker},
        {**envelope, "policy_replay": {**marker, "extra": "private"}},
        {**envelope, "policy_replay": {**marker, "code": "private"}},
        {**envelope, "private": 1},
        {**marker, "private": 1},
    ):
        assert replay.document(wire(value)).status == "invalid"


@pytest.mark.parametrize("value", [b'{"format":true}', b"{}", b'{"format":null}', b'{"format":[]}'])
def test_a_malformed_version_is_not_an_unsupported_revision(value: bytes) -> None:
    assert replay.verify(value).status == replay.document(value).status == "invalid"


def test_excess_values_or_lexical_noise_fail_before_constructing_the_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("constructed an unbounded tree")

    monkeypatch.setattr(json, "loads", unexpected)
    # Leading spaces and malformed primitive tokens cannot hide a long array from the counter.
    for raw in (
        b'{"a":' + b"[]," * 100_002 + b"}",
        b' {"a":["' + b"a" * 257 + b'"]}',
        b'{"a":false{"a":"' + b"b" * 257 + b'"}}',
        b'{"a":NaN}',
    ):
        assert replay.verify(raw).status == "invalid"


def test_the_installed_reader_cannot_select_external_code_or_consult_runtime_state(
    tmp_path: Path,
) -> None:
    program = """
import sys, json, socket
from unittest.mock import patch
from mendari.core import clock, ids, policy, decision, replay
from mendari.core.audit import AuditStore
from mendari.core.agent import Agent
from mendari.core.phi import phi_policy
from mendari.providers.base import Provider
def stop(*a, **kw):
    raise AssertionError('not offline')
def audit(event, args):
    if event.startswith(('socket.', 'subprocess.', 'sqlite3.connect')):
        stop()
sys.addaudithook(audit)
raw = sys.stdin.buffer.read()
with (
    patch.object(clock, 'utc_now', stop),
    patch.object(clock, 'monotonic', stop),
    patch.object(ids, 'uuid4', stop),
    patch.object(ids, 'token_bytes', stop),
    patch.object(AuditStore, '__init__', stop),
    patch.object(Agent, '__init__', stop),
    patch.object(decision.Decision, '__init__', stop),
    patch('mendari.core.phi.phi_policy', stop),
    patch.object(policy, 'apply_policy', wraps=policy.apply_policy) as rules,
    patch.object(decision, 'gate_of', wraps=decision.gate_of) as gates,
):
    checked = replay.verify(raw)
    assert rules.call_count and gates.call_count
print(json.dumps(checked.public()))
"""
    completed = subprocess.run(
        [sys.executable, "-I", "-c", program],
        cwd=tmp_path,
        input=wire(member()),
        capture_output=True,
        timeout=30,
        check=True,
    )
    assert json.loads(completed.stdout)["status"] == "same"
    assert not list(tmp_path.iterdir())


def test_schema_matches_the_closed_reader() -> None:
    schema = ROOT / "docs" / "spec" / "policy-replay.schema.json"
    assert json.loads(schema.read_bytes()) == grammar.schema()


@pytest.mark.parametrize("fault", ["depth", "values", "string", "size"])
def test_single_file_checks_member_limits_before_loading_any_tree(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = {
        "depth": b"[" * 16 + b"0" + b"]" * 16,
        "values": b"[" + b"0," * 99_999 + b"0]",
        "string": b'"' + b"x" * 257 + b'"',
        "size": b'"' + b"x" * grammar.MAX_BYTES + b'"',
    }[fault]
    raw = b'{"facts":' + data + b',"format":"mendari.policy-replay/1"}'
    envelope = b'{"policy_replay":' + raw + b',"record_format":"mendari.decision-record/2"}'

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("constructed a member exceeding its limits")

    monkeypatch.setattr(json, "loads", unexpected)
    for item in (raw, envelope):
        assert replay.document(item).status == "invalid"


def test_file_read_failures_are_content_free_and_incomplete(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mendari.cli import main

    for option in ("--record", "--records"):
        missing = str(tmp_path / "private-input-marker")
        assert main(["audit", "replay", option, missing]) == 2
        result = capsys.readouterr()
        assert "private-input-marker" not in result.out + result.err
        assert json.loads(result.out)["status"] == "invalid"


@pytest.mark.parametrize("field", ["actions", "reason type", "outcome type", "extra"])
def test_a_candidate_cannot_drop_fields_or_coerce_types(
    field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def incomplete(facts: grammar.Facts, profile: str) -> dict[str, Any]:
        result = replay.evaluate(facts, profile)
        if field == "actions":
            del result["actions"]
        elif field == "reason type":
            result["reasons"][0]["at"] = False
        elif field == "outcome type":
            result["fallback"] = 0
        else:
            result["untrusted-label"] = "private-input-marker"
        return result

    monkeypatch.setattr(replay, "_CANDIDATE", incomplete)
    result = replay.verify(wire(member()), candidate=True)
    assert result.status == "same" and result.candidate == "changed"
    assert result.exit_code == 1 and not result.runtime_differences
    assert "untrusted-label" not in repr(result) and "private-input-marker" not in repr(result)


@pytest.mark.parametrize(
    "malformation", ["one-label", "action", "workflow", "auto", "kind", "order", "duplicates"]
)
def test_replay_rejects_shapes_the_live_manifest_or_decision_cannot_emit(malformation: str) -> None:
    value = member()
    f = value["facts"]
    p = f["evaluation"]
    if malformation == "one-label":
        p["questions"] = [1]
        p["answers"][0]["probabilities"].pop()
    elif malformation == "action":
        p["proposals"][0]["action"] = 16
    elif malformation == "workflow":
        f["upstream"] = [{"position": 0, "state": "blocked", "version": "same"}]
    elif malformation == "auto":
        p["risk"] = 2
    elif malformation == "kind":
        p["caps"] = [{"kind": "version", "group": 0}]
    elif malformation == "order":
        p["caps"] = [{"kind": "check", "group": 0}, {"kind": "calibration", "group": 1}]
    else:
        p["caps"] = [{"kind": "check", "group": 0}] * 2
    assert replay.verify(wire(value)).status == "invalid"
