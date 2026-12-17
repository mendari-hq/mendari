# SPDX-License-Identifier: Apache-2.0
"""Detached synthetic policy facts. No service, input, agent folder or secret is required."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from mendari import __version__
from mendari.core import replay
from mendari.core.canonical import canonical
from mendari.core.replay_arithmetic import bits


def member() -> dict[str, Any]:
    """Every first ordinal is zero. The label cap must still apply."""
    return {
        "format": "mendari.policy-replay/1",
        "policy": "mendari.policy/1",
        "engine": __version__,
        "arithmetic": "left64/1",
        "spec": "0.4",
        "agent_digest": "sha256:" + "4" * 64,
        "branch": "policy",
        "facts": {
            "shadow": False,
            "priority": "routine",
            "fallback": True,
            "rejections": 0,
            "unreadable": 0,
            "limits": [],
            "upstream": [],
            "after": [],
            "declares_actions": True,
            "outputs": [0],
            "evaluation": {
                "primary": 0,
                "risk": 0,
                "questions": [2],
                "labels": [{"label": 0, "allow_auto": False, "threshold": None}],
                "review": bits(0.5),
                "auto": bits(0.8),
                "rules": [
                    {
                        "question": 0,
                        "labels": [0, 0],
                        "min_confidence": bits(0.0),
                        "min_probability": bits(0.8),
                        "min_score": None,
                        "max_score": None,
                        "order": [0],
                        "mass": bits(0.9),
                        "outcome": "AUTO",
                        "recommendation": 0,
                        "priority": None,
                    }
                ],
                "answers": [
                    {
                        "question": 0,
                        "label": 0,
                        "confidence": bits(0.9),
                        "score": None,
                        "probabilities": [
                            {"label": 0, "p": bits(0.9)},
                            {"label": 1, "p": bits(0.1)},
                        ],
                    }
                ],
                "failures": [],
                "variants": [{"slot": 0, "allowed": [0], "running": 0}],
                "governance": None,
                "holds": [],
                "origin": [],
                "quota": False,
                "translated": [],
                "canned": False,
                "caps": [],
                "proposals": [
                    {
                        "action": 0,
                        "effect": "contact",
                        "allow_auto": True,
                        "refusal": None,
                        "disputed": False,
                        "free_text": False,
                    }
                ],
            },
        },
        "observed": {
            "outcome": "HUMAN_REVIEW",
            "recommendation": 0,
            "priority": "routine",
            "rule": 0,
            "fallback": False,
            "held_from": None,
            "review": "pending",
            "reasons": [{"code": "rule", "at": 0}, {"code": "label", "at": 0, "changed": True}],
            "outputs": [{"output": 0, "state": "held"}],
            "actions": [
                {
                    "position": 0,
                    "disposition": "held",
                    "reason": "awaiting_review",
                    "check": "online",
                }
            ],
        },
    }


def wire(value: Any) -> bytes:
    return canonical(value).encode()


def test_first_ordinals_are_real_references_not_an_absent_choice() -> None:
    report = replay.verify(wire(member()), candidate=True)
    assert report.status == "same" and not report.differences
    assert report.candidate == "same" and not report.authenticated


def test_every_engine_version_uses_the_policy_its_member_names() -> None:
    example = member()
    for version in ("0.5.1", "0.5.2", "0.5.3"):
        result = replay.verify(wire({**example, "engine": version}), candidate=True)
        assert (result.status, result.candidate) == ("same", "same")
        assert not (
            result.differences or result.candidate_differences or result.runtime_differences
        )
    later = {**example, "engine": "0.5.3", "policy": "mendari.policy/2"}
    assert replay.verify(wire(later)).status == "unsupported"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("facts.evaluation.primary", 1),
        ("facts.evaluation.review", bits(0.81)),
        ("facts.evaluation.labels.0.label", 2),
        ("facts.evaluation.labels.0.threshold", bits(0.49)),
        ("facts.evaluation.variants.0.allowed", []),
        ("facts.evaluation.rules.0.labels", [2]),
        ("facts.evaluation.rules.0.labels", []),
        ("facts.evaluation.rules.0.recommendation", 2),
        ("facts.evaluation.rules.0.min_probability", None),
        ("facts.evaluation.proposals.0.action", None),
        ("facts.evaluation.proposals.0.effect", None),
        ("facts.outputs", [8]),
        ("observed.actions.0.position", 1),
        ("observed.recommendation", 2),
        ("observed.rule", 1),
        ("bindings", {"questions": [{"question": 0, "labels": [0, 2]}], "outputs": [0]}),
        ("bindings", {"questions": [{"question": 0, "labels": [0, 1]}], "outputs": []}),
        ("engine", False),
    ],
)
def test_an_inconsistent_policy_projection_is_invalid_before_evaluation(
    path: str, value: Any
) -> None:
    current = member()
    container: Any = current
    *parents, leaf = path.split(".")
    for name in parents:
        container = container[int(name) if isinstance(container, list) else name]
    container[leaf] = value
    answer = replay.verify(wire(current), candidate=True)
    assert answer.status == "invalid" and not answer.differences and answer.candidate is None


def test_one_action_ordinal_cannot_describe_two_distinct_effects() -> None:
    data = member()
    proposals = data["facts"]["evaluation"]["proposals"]
    proposals.append({**proposals[0], "allow_auto": False})
    assert replay.verify(wire(data)).status == "invalid"


@pytest.mark.parametrize(("position", "prefix"), [(1, None), (0, 1)])
def test_workflow_reason_order_cannot_point_ahead(position: int, prefix: int | None) -> None:
    data = member()
    facts = data["facts"]
    facts["upstream"] = [
        {"position": position, "prefix": prefix, "state": "waits", "version": "same"}
    ]
    facts["after"] = [position]
    assert replay.verify(wire(data)).status == "invalid"


def test_observations_cannot_steer_an_evaluation() -> None:
    changed = member()
    changed["observed"]["outcome"] = "AUTO"
    answer = replay.verify(wire(changed))
    assert answer.status == "changed" and answer.differences == ("outcome",)
    changed = member()
    changed["facts"]["evaluation"]["labels"][0]["allow_auto"] = True
    report = replay.verify(wire(changed))
    assert report.status == "changed" and set(report.differences) == {
        "outcome",
        "review",
        "reasons",
        "actions",
        "outputs",
    }


@pytest.mark.parametrize(
    "fault",
    [
        "label",
        "variant",
        "boolean",
        "unknown",
        "cycle",
        "duplicate",
        "size",
        "deep",
        "canonical",
        "line",
        "utf8",
        "number",
        "numeric-alias",
        "lexeme",
        "traversal",
        "saved-mass",
        "future",
        "action",
        "output",
        "branch",
        "count",
        "bytes",
        "reference",
        "rule",
        "probabilities",
        "epoch",
    ],
)
def test_inconsistent_or_unbounded_facts_are_refused_without_echoing_them(fault: str) -> None:
    value = member()
    facts = value["facts"]
    policy = facts["evaluation"]
    if fault == "label":
        policy["answers"][0]["label"] = 2
    elif fault == "variant":
        policy["variants"] *= 2
    elif fault == "boolean":
        policy["primary"] = False
    elif fault == "unknown":
        policy["reason"] = "synthetic-private-marker"
    elif fault == "cycle":
        facts["upstream"] = [{"position": 0, "state": "waits", "version": "same"}] * 2
    elif fault == "traversal":
        policy["rules"][0]["order"] = [0, 0]
    elif fault == "saved-mass":
        policy["rules"][0]["mass"] = bits(0.7)
    elif fault == "action":
        policy["proposals"][0]["effect"] = None
    elif fault == "output":
        facts["outputs"] = [0, 0]
    elif fault == "branch":
        facts["unreadable"] = 1
    elif fault == "reference":
        facts["after"] = [1]
    elif fault == "rule":
        policy["rules"][0]["min_probability"] = bits(0.0)
    elif fault == "probabilities":
        policy["answers"][0]["probabilities"] *= 2
    elif fault == "numeric-alias":
        policy["review"] = "800000000000000A"
    elif fault == "future":
        value["format"] = "mendari.policy-replay/99"
    elif fault == "epoch":
        value["policy"] = "mendari.policy/2"
    raw = wire(value)
    invalid = {
        "duplicate": b'{"branch":"policy",' + raw[1:],
        "size": b" " * 1_048_577,
        "count": b"[" + b"0," * 100_000 + b"0]",
        "bytes": b'{"a":"' + b"x" * 257 + b'"}',
        "deep": b"[" * 17 + b"]" * 17,
        "canonical": json.dumps(value).encode(),
        "line": raw + b"\n",
        "utf8": raw + b"\xff",
        "number": raw.replace(b'"primary":0', b'"primary":NaN'),
        "lexeme": raw.replace(b'"primary":0', b'"primary":0.0'),
    }.get(fault, raw)
    report = replay.verify(invalid)
    assert report.status == ("unsupported" if fault in ("future", "epoch") else "invalid")
    assert "synthetic-private-marker" not in repr(report)


def test_adjacent_operands_need_independent_integrity_evidence() -> None:
    import math

    value = member()
    other = copy.deepcopy(value)
    other["facts"]["evaluation"]["answers"][0]["confidence"] = bits(math.nextafter(0.9, 1.0))
    assert wire(other) != wire(value)
    for item in (value, other):
        checked = replay.verify(wire(item))
        assert checked.status == "same" and not checked.authenticated


@pytest.mark.parametrize(
    ("rejected", "unreadable", "outcome"), [(1, 0, "BLOCK"), (2, 1, "BLOCK"), (0, 1, "ABSTAIN")]
)
def test_pre_policy_does_not_invoke_policy(
    rejected: int, unreadable: int, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core import policy

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("a pre-policy refusal ran policy")

    monkeypatch.setattr(policy, "apply_policy", forbidden)
    value = member()
    value["branch"] = "refused" if rejected else "unreadable"
    value["facts"].update(
        evaluation=None, shadow=True, rejections=rejected, unreadable=unreadable, outputs=[]
    )
    reasons = [
        {"code": name, "at": None}
        for name, n in (("refused", rejected), ("unreadable", unreadable))
        if n
    ]
    value["observed"].update(
        outcome=outcome,
        review="not_required" if rejected else "pending",
        fallback=True,
        held_from=outcome,
        outputs=[],
        actions=[],
        recommendation=None,
        rule=None,
        reasons=reasons,
    )
    result = replay.verify(wire(value), candidate=True)
    assert result.status == "no_policy" and result.exit_code == 0


def test_replay_can_check_one_record_or_bounded_rows_without_echoing_input(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from mendari.cli import main

    stored = tmp_path / "one.json"
    stored.write_bytes(wire(member()) + b"\n")
    assert main(["audit", "replay", "--record", str(stored), "--candidate"]) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["status"] == "same" and reply["candidate"] == "same" and not reply["authenticated"]
    changed = member()
    changed["observed"]["outcome"] = "BLOCK"
    stored.write_bytes(wire(changed))
    assert main(["audit", "replay", "--record", str(stored)]) == 1
    assert json.loads(capsys.readouterr().out)["differences"] == ["outcome"]
    rows = tmp_path / "rows.jsonl"
    rows.write_bytes(
        b"\n".join(
            [wire(member()), wire(changed), b"private-marker" + b"x" * 1_048_576, wire(member())]
        )
        + b"\n"
    )
    assert main(["audit", "replay", "--records", str(rows)]) == 2
    said = capsys.readouterr()
    assert "private-marker" not in said.out + said.err
    items = list(map(json.loads, said.out.splitlines()))
    assert [r["status"] for r in items[:-1]] == ["same", "changed", "invalid", "same"]
    assert items[-1] == {"rows": 4, "counts": {"same": 2, "changed": 1, "invalid": 1}}


def test_a_legacy_record_is_never_reconstructed_from_rounded_fields() -> None:
    record = {
        "id": "synthetic",
        "agent": {"digest": member()["agent_digest"]},
        "outcome": "AUTO",
        "answers": {},
        "reasons": [],
    }
    report = replay.document(wire(record))
    assert report.status == "legacy" and report.exit_code == 2
    assert (
        replay.document(wire({**record, "record_format": "mendari.decision-record/2"})).status
        == "invalid"
    )
    assert (
        replay.document(wire({**record, "record_format": "mendari.decision-record/3"})).status
        == "unsupported"
    )
    assert replay.document(wire({**record, "policy_replay": member()})).status == "invalid"


@pytest.mark.parametrize("shadow", [False, True])
def test_the_600_demo_decisions_match_the_pre_bridge_answers_and_replay_offline(
    shadow: bool,
) -> None:
    import hashlib
    from datetime import UTC, datetime

    from mendari import Decision, load_agent
    from mendari.core import clock, ids
    from mendari.evals.harness import load_dataset
    from tests.conftest import DEMO_AGENT_DIR
    from tests.support.replay_demo import projection

    agent = load_agent(DEMO_AGENT_DIR)
    dataset = load_dataset(agent.path("data/test.jsonl"), name="test")
    assert len(dataset.records) == 600
    hashes, inputs = [], []
    automated = 0
    with (
        clock.override(
            utc=lambda: datetime(2026, 12, 12, 8, 1, 2, tzinfo=UTC), monotonic=lambda: 0.0
        ),
        ids.seeded(600),
    ):
        engine = Decision(agent, origin_cap=False)
        for row in dataset.records:
            decision = engine.decide(row["input"], shadow=shadow)
            automated += decision.outcome.value == "AUTO"
            hashes.append(hashlib.sha256(wire(decision.to_dict())).hexdigest())
            inputs.append(projection(agent, decision))
    # Measured on fe4493bf before a replay reader or policy view existed. Include the
    # rendered reasons, original evidence, texts, actions and every other answer field.
    expected = (
        "31061cfea7cfe600042788d51778a729226230e461cf7e41119c468356ce7e65"
        if shadow
        else "a0dbb330e58441d295def67700384fdb7652877b46130791d45fa2d64259580c"
    )
    assert hashlib.sha256("".join(hashes).encode()).hexdigest() == expected
    assert automated == (0 if shadow else 326)
    del engine, dataset, decision, agent
    for n, raw in enumerate(inputs):
        for text in (b"assign_queue", b"urgent_symptoms", b"send_acknowledgement", b"refill"):
            assert text not in raw
        checked = replay.verify(raw, candidate=True)
        assert (checked.status, checked.candidate, checked.exit_code) == ("same", "same", 0), (
            n,
            checked,
        )
