# SPDX-License-Identifier: Apache-2.0
"""Canonical replay envelopes, byte limits, and a detached invocation without a database."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mendari import Decision, load_agent
from mendari.core import replay
from mendari.core import replay_wire as grammar
from mendari.core.spec import AgentManifest, Condition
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


@pytest.mark.parametrize(
    "content",
    [
        b"]",
        b'{"policy_replay":42}',
        b'{"policy_replay":{"facts":',
        b'{"record_format":false}',
        b'{"id": "private"}',
        b'{"agent":{},"answers":{},"id":"1","outcome":"AUTO","policy_replay":{},"reasons":[]}',
        b"[" * 66 + b"]" * 66,
    ],
)
def test_incomplete_outer_records_cannot_downgrade_to_legacy(content: bytes) -> None:
    result = replay.document(content, candidate=True)
    assert result.status == "invalid" and result.candidate is None and not result.authenticated


@pytest.mark.parametrize("field", ["shadow", "written", "promotion", "workflow_run"])
def test_optional_record_fields_are_absent_or_present_with_a_value(
    record: dict[str, Any], field: str
) -> None:
    assert replay.document(wire({**record, field: None})).status == "invalid"


def test_repeated_rule_names_preserve_the_ordinal_of_the_matching_rule() -> None:
    agent = load_agent(DEMO_AGENT_DIR)
    inputs = load_dataset(agent.path("data/test.jsonl"), name="test").records[0]["input"]
    first = Decision(agent, origin_cap=False).decide(inputs)
    policy = agent.manifest.policy
    label = first.answers[policy.primary].label
    other = next(key for key in agent.manifest.questions[policy.primary].labels if key != label)
    manifest = agent.manifest.model_dump()
    manifest["policy"]["rules"] = [
        {
            **policy.rules[0].model_dump(),
            "when": Condition(question=policy.primary, labels=[choice]).model_dump(),
        }
        for choice in (other, label)
    ]
    changed = replace(agent, manifest=AgentManifest.model_validate(manifest))
    decision = Decision(changed, origin_cap=False).decide(inputs)
    assert decision.rule == policy.rules[0].name
    data = projection(changed, decision)
    assert json.loads(data)["observed"]["rule"] == 1
    assert replay.verify(data, candidate=True).status == "same"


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


@pytest.mark.parametrize(
    "change",
    [
        "no-answers",
        "no-binding",
        "primary",
        "selected",
        "probability",
        "score",
        "answer-extra",
        "confidence",
        "primary-confidence",
        "workflow",
        "recommendation",
        "missing-output",
        "failure",
        "binding-alias",
        "reported-model-type",
    ],
)
def test_a_projection_cannot_explain_a_contradictory_stored_record(
    record: dict[str, Any], change: str
) -> None:
    value = copy.deepcopy(record)
    current = value["answers"][value["primary"]]
    assert current["label"] == value["recommendation"] and current["confidence"]
    alternate = next(name for name in current["probabilities"] if name != current["label"])
    if change == "no-answers":
        value["answers"] = {}
    elif change == "no-binding":
        value["policy_replay"].pop("bindings", None)
    elif change == "primary":
        value["primary"] = "unrelated"
    elif change == "selected":
        current["label"] = alternate
    elif change == "probability":
        current["probabilities"][alternate] = 1.0
    elif change == "score":
        current["value"] = -100.0
    elif change == "answer-extra":
        current["extra"] = 0
    elif change == "confidence":
        current["confidence"] = 0.0
    elif change == "primary-confidence":
        value["confidence"] = 0.0
    elif change == "workflow":
        value["workflow_run"] = {
            "id": "1",
            "after": ["previous"],
            "upstream": [{"id": "previous", "state": "blocked", "version": "same"}],
        }
    elif change == "recommendation":
        value["recommendation"] = alternate
    elif change == "missing-output":
        value.pop("written")
    elif change == "failure":
        value["errors"] = {value["primary"]: "timeout"}
    elif change == "binding-alias":
        value["policy_replay"]["bindings"] = {"questions": [1, 1], "labels": [], "outputs": []}
    else:
        current["provider"]["model"] = False
    assert replay.document(wire(value)).status == "invalid"


def test_a_workflow_binding_preserves_prefix_equality_and_actual_predecessors(
    record: dict[str, Any],
) -> None:
    value = copy.deepcopy(record)
    ids = ["12345678-0000-4000-8000-00000000000" + str(i) for i in range(2)]
    rows = [{"state": "settled", "version": "same", "id": ident} for ident in ids]
    value["workflow_run"] = {
        "id": ids[0],
        "after": ids[1:],
        "upstream": rows,
    }
    facts = value["policy_replay"]["facts"]
    facts["upstream"] = [
        {"position": n, "prefix": 0, "state": "settled", "version": "same"} for n in range(2)
    ]
    facts["after"] = [1]
    assert replay.document(wire(value)).status == "same"
    rows[1]["id"] = "invalid"
    assert replay.document(wire(value)).status == "invalid"
    rows[1]["id"] = ids[1]
    value["workflow_run"]["upstream"] = rows[:1]
    assert replay.document(wire(value)).status == "invalid"
    value["workflow_run"]["upstream"] = rows
    rows[0]["state"] = "waits"
    assert replay.document(wire(value)).status == "invalid"
    rows[0]["state"] = "settled"
    value["workflow_run"]["after"] = ids[:1]
    assert replay.document(wire(value)).status == "invalid"
    value["workflow_run"]["after"] = ids[1:]
    rows[1]["id"] = "87654321" + ids[1][8:]
    assert replay.document(wire(value)).status == "invalid"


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


@pytest.mark.parametrize("changed", [False, None, 1, "yes"])
def test_a_stored_override_and_the_effective_policy_must_agree(
    record: dict[str, Any], changed: Any
) -> None:
    value = copy.deepcopy(record)
    grant = {"approved_by": "operator", "reference": "synthetic", "allow_auto": True}
    value["governance"] = grant
    assert replay.document(wire(value)).status == "invalid"
    projection = value["policy_replay"]
    policy = projection["facts"]["evaluation"]
    policy.update(governance={"source": "stored", "allow_auto": True})
    # A grant can be present even when the selected rule does not need it.
    assert replay.document(wire(value)).status == "same"
    grant["allow_auto"] = changed
    assert replay.document(wire(value)).status == "invalid"
    value["governance"] = None
    assert replay.document(wire(value)).status == "invalid"


@pytest.mark.parametrize(
    "change", ["self", "uppercase", "empty", "unrelated", "earlier", "duplicate"]
)
def test_a_detached_workflow_must_describe_a_possible_ancestry(
    record: dict[str, Any], change: str
) -> None:
    value = copy.deepcopy(record)
    ids = [f"abcd567{i}-0000-4000-8000-000000000000" for i in range(3)]
    link: dict[str, Any] = {
        "id": ids[0],
        "after": [ids[-1]],
        "upstream": [{"state": "settled", "version": "same", "id": name} for name in ids],
    }
    value["workflow_run"] = link
    facts = value["policy_replay"]["facts"]
    facts["upstream"] = [{"position": i, "state": "settled", "version": "same"} for i in range(3)]
    facts["after"] = [2]
    assert replay.document(wire(value)).status == "same"
    if change == "self":
        value["id"] = ids[1]
    elif change == "uppercase":
        value["id"] = ids[1].upper()
    elif change == "empty":
        value["id"] = ""
    elif change == "unrelated":
        link["id"] = ids[1]
    elif change == "earlier":
        link["after"] = ids[:1]
        facts["after"] = [0]
    else:
        link["upstream"][1]["id"] = ids[0]
    assert replay.document(wire(value)).status == "invalid"


def test_a_read_error_after_one_record_retains_the_completed_counts(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from io import BytesIO

    from mendari.cli import main

    class Stops(BytesIO):
        def readline(self, size: int | None = -1) -> bytes:
            if self.tell():
                raise OSError("private-input-marker")
            return super().readline(size)

    monkeypatch.setattr(Path, "open", lambda *a, **kw: Stops(wire(member()) + b"\n"))
    assert main(["audit", "replay", "--candidate", "--records", "unused.jsonl"]) == 2
    said = capsys.readouterr()
    assert "private-input-marker" not in said.out + said.err
    row, summary = map(json.loads, said.out.splitlines())
    assert row["row"] == 1 and row["status"] == "same"
    assert summary == {
        "rows": 1,
        "counts": {"same": 1},
        "candidates": {"same": 1},
        "runtime_changes": 0,
        "policy_changes": 0,
        "incomplete": True,
    }


def test_no_provider_bindings_or_errors_belong_to_a_pre_policy_record(
    record: dict[str, Any],
) -> None:
    value = copy.deepcopy(record)
    original = value["policy_replay"]
    original["branch"] = "unreadable"
    facts = original["facts"]
    facts.update(evaluation=None, outputs=[], unreadable=1)
    original.pop("bindings", None)
    projection = replay.evaluate(grammar.Facts.model_validate(facts), original["arithmetic"])
    original["observed"] = projection
    value.update(
        outcome=projection["outcome"],
        recommendation=None,
        confidence=None,
        rule=None,
        answers={},
        errors={},
        shadow={"held_from": projection["held_from"]},
        fallback="synthetic" if projection["fallback"] else None,
    )
    value.pop("written", None)
    checked = replay.document(wire(value), candidate=True)
    assert checked.status == "no_policy"
    assert checked.public()["branch"] == "unreadable"
    for key in ("approved_by", "reference"):
        value["governance"] = {
            "approved_by": "synthetic",
            "reference": "synthetic",
            "allow_auto": True,
            key: "  ",
        }
        assert replay.document(wire(value)).status == "invalid"
    value["governance"] = None
    value["errors"] = {"question": "timeout"}
    assert replay.document(wire(value)).status == "invalid"
    value["errors"] = {}
    original["bindings"] = {"questions": [{"question": 1, "labels": []}], "outputs": [0]}
    assert replay.document(wire(value)).status == replay.verify(wire(original)).status == "invalid"


def test_a_supplied_detached_binding_names_every_visible_question_and_label() -> None:
    value = member()
    projection = {"questions": [{"question": 0, "labels": [0, 1]}], "outputs": [0]}
    value["bindings"] = projection
    assert replay.verify(wire(value)).status == "same"
    for links in ([], [{"question": 0, "labels": [0]}], [{"question": 0, "labels": [1]}]):
        value["bindings"] = {**projection, "questions": links}
        assert replay.verify(wire(value)).status == "invalid"


def test_a_broken_output_stops_the_stream_without_claiming_an_extra_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari import cli

    stream = tmp_path / "members.jsonl"
    stream.write_bytes((wire(member()) + b"\n") * 3)
    emitted = []
    calls = []

    def broken(line: str) -> None:
        calls.append(line)
        if len(calls) == 2:
            raise OSError("synthetic write error")
        emitted.append(json.loads(line))

    monkeypatch.setattr(cli, "print", broken, raising=False)
    assert cli.main(["audit", "replay", "--records", str(stream)]) == 2
    assert len(calls) == 2 and len(emitted) == 1
    assert emitted[0]["row"] == 1 and emitted[0]["status"] == "same"
