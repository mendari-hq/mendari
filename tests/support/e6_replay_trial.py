# SPDX-License-Identifier: Apache-2.0
"""Small, in-memory phase-1 exercise. No released corpus or replay-producing writer."""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mendari import Agent, AuditStore, Decision, load_agent
from mendari.core import clock, ids, replay, replay_wire
from mendari.core import replay_arithmetic as math64
from mendari.core.actions import Proposed
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.canonical import canonical
from mendari.core.phi import PhiPolicy
from mendari.core.spec import AgentManifest
from mendari.providers import PROVIDER_TYPES, Provider, ProviderOutput
from tests.support import stored_contracts
from tests.support.child_env import measured
from tests.support.replay_demo import projection

ROOT = Path(__file__).resolve().parents[2]
CASES = ("filled", "below", "stacked", "shadow")
PRIVATE = "E6-PRIVATE-"


@dataclass(frozen=True)
class Case:
    stored: bytes = field(repr=False)
    member: bytes = field(repr=False)
    record_sha256: str = field(repr=False)


def encode(value: Any) -> bytes:
    return canonical(value).encode()


def _agent() -> Agent:
    """Borrow the demo's action schemas and output. Give the in-memory fixture its own id."""
    demo = load_agent(ROOT / "agents/portal-message-agent")
    raw = demo.manifest.model_dump()
    raw.update(id="mendari-test/replay-trial", evaluation={}, rubrics={}, cds_hooks=None)
    raw["questions"] = {
        "request": {
            "type": "score",
            "instructions": "Choose a synthetic level.",
            "levels": {k: {"score": i, "criterion": k} for i, k in enumerate("abcd")},
        },
    }
    raw["providers"]["reader"]["answers"] = ["request"]
    raw["policy"].update(
        labels={"b": {"allow_auto": False}},
        rules=[
            {
                "name": "score",
                "reason": "First.",
                "when": {"question": "request", "min_score": 2.0},
                "outcome": "BLOCK",
                "recommendation": "a",
                "priority": "stat",
            },
            {
                "name": "mass",
                "reason": "Second.",
                "when": {
                    "question": "request",
                    "labels": ["a", "b", "c", "a"],
                    "min_probability": 0.6000000000000001,
                },
                "outcome": "AUTO",
                "priority": "urgent",
            },
        ],
    )
    # This is a synthetic identity, never the digest of the unmodified demo.
    return replace(demo, manifest=AgentManifest.model_validate(raw), digest="sha256:" + "4" * 64)


class _Reader(Provider):
    """Stand in only for the provider. Decision fills the missing score and checks proposals."""

    type = "agent"
    proposes = True

    def answer(self, inputs: Mapping[str, Any]) -> ProviderOutput:
        name = inputs["message"]["body"].removeprefix(PRIVATE)
        probabilities = {"a": 0.1, "b": 0.2, "c": 0.3, "d": 0.4}
        if name in ("stacked", "shadow"):
            probabilities = {"b" if name == "stacked" else "a": 1.0}
        answer = self.make_answer("request", probabilities, (PRIVATE + "evidence",))
        if name == "below":
            answer = replace(answer, value=math.nextafter(2.0, 0.0))
        actions = [Proposed("assign_queue", {"queue": "refill"}, slot="reader")]
        if name == "stacked":
            actions.append(
                Proposed("send_acknowledgement", {"template": "received"}, slot="reader")
            )
        return ProviderOutput(
            {"request": answer},
            actions=tuple(actions),
            outputs={"acknowledgement": PRIVATE + "text"},
        )


def capture() -> dict[str, Case]:
    """Retain only the exact hash-mode row bytes and the separate test projection in memory."""
    agent = _agent()
    cases = {}
    with (
        clock.override(
            utc=lambda: datetime(2026, 12, 12, tzinfo=UTC),
            monotonic=lambda: 0.0,
            chain_uses_clock=True,
        ),
        ids.seeded(406),
        AuditStore(":memory:", phi=PhiPolicy("hash", hash_key=bytes(32))) as store,
        # The rows as the writer before mendari-engine/6 kept them (no member, no tag): the
        # trial pairs them with the test's own projection.
        stored_contracts.earlier_records(),
    ):
        with patch.dict(PROVIDER_TYPES, agent=_Reader):
            engine = Decision(agent, store=store)
        for name in CASES:
            result = engine.decide(
                {"message": {"body": PRIVATE + name}}, shadow=name in ("stacked", "shadow")
            )
            with store._db.snapshot() as db:
                row = db.one(
                    "SELECT d.record, e.writer, e.payload FROM decisions d JOIN audit_events e "
                    "ON e.decision_id = d.id WHERE d.id = ? AND e.event = 'decision.created'",
                    (result.id,),
                )
            assert row and row["writer"] == ENGINE_SCHEMA.version
            stored = row["record"].encode()
            committed = json.loads(row["payload"])["record_sha256"]
            assert hashlib.sha256(stored).hexdigest() == committed
            member = projection(agent, result)
            assert PRIVATE.encode() not in stored + member
            record = json.loads(stored)
            assert (
                record["input"] is None and not {"policy_replay", "record_format"} & record.keys()
            )
            cases[name] = Case(stored, member, committed)
    return cases


def _bridge(name: str, case: Case) -> replay.Report:
    # The caller can swap both halves of a pair without breaking agreement.
    # Check the named synthetic input and the original event digest separately.
    assert hashlib.sha256(case.stored).hexdigest() == case.record_sha256
    record = json.loads(case.stored)
    expected = PhiPolicy("hash", hash_key=bytes(32)).input_hash(
        {"message": {"body": PRIVATE + name}}
    )
    assert record["input_hash"] == expected
    # Only the actual writer bytes count here. Separately borrow the proposed
    # envelope's common-field check to reject a projection paired with the wrong row.
    report = replay.document(case.stored, candidate=True)
    assert report == replay.Report("legacy") and report.exit_code == 2
    paired = replay_wire.Stored.model_validate(
        {
            **record,
            "record_format": replay_wire.RECORD,
            "policy_replay": json.loads(case.member),
        }
    )
    member = replay_wire.read(case.member)
    assert paired.agrees(member)
    assert member.observed.held_from == {"stacked": "HUMAN_REVIEW", "shadow": "AUTO"}.get(name)
    return report


def _controls(cases: dict[str, Case]) -> tuple[bytes, bytes]:
    swapped = json.loads(cases["stacked"].member)
    reasons = swapped["observed"]["reasons"]
    reasons[-2:] = reversed(reasons[-2:])
    # The first rule won. Even this unvisited rule must have its exact saved mass.
    damaged = json.loads(cases["filled"].member)
    rule = damaged["facts"]["evaluation"]["rules"][1]
    rule["mass"] = f"{int(rule['mass'], 16) ^ 1:016x}"
    return encode(swapped), encode(damaged)


def cold(members: list[bytes], python: str, seed: int) -> dict[str, Any]:
    """Run this checkout's reader in a fresh interpreter for the supplied synthetic members."""
    # -I ignores PYTHONHASHSEED. Suppress the script directory and user site
    # explicitly. Pass the local source path, requested seed and coverage settings.
    reader = Path(__file__).with_name("e6_replay_trial_reader.py")
    process = subprocess.run(
        [python, "-B", "-P", "-s", str(reader)],
        input=b"\n".join(members) + b"\n",
        env=measured({"PYTHONHASHSEED": str(seed), "PYTHONPATH": str(ROOT / "src")}),
        capture_output=True,
        timeout=30,
        check=True,
    )
    assert not process.stderr
    result: dict[str, Any] = json.loads(process.stdout)
    assert result["target"]["seed"] == seed
    assert len(result["rows"]) == len(members)
    return result


# Hand-derived field order from the two possible transitions out of BLOCK.
TO_AUTO = ["outcome", "recommendation", "priority", "rule", "fallback", "reasons", "actions"]
TO_ABSTAIN = [
    "outcome",
    "recommendation",
    "priority",
    "rule",
    "review",
    "reasons",
    "outputs",
    "actions",
]
MASS = ["rules[1].mass"]
AUTO_ABSTAIN = [
    "outcome",
    "recommendation",
    "priority",
    "rule",
    "fallback",
    "review",
    "reasons",
    "outputs",
    "actions",
    *MASS,
]


def _upper(profile: str, order: list[int]) -> bool:
    # For [.1, .2, .3] left-to-right is low only when .2 and .3 are the first pair.
    # Compensated addition is low for all six permutations.
    assert profile in (math64.LEFT, math64.COMPENSATED)
    return profile == math64.LEFT and order[-1] != 0


def _check_rows(rows: list[Any], source: str, target: str, order: list[int]) -> None:
    """Expect mass drift in both arithmetic cases, but a changed winner only after rule 0."""
    high = _upper(source, order)
    drift = high != _upper(target, order)
    runtime = {"filled": MASS, "below": AUTO_ABSTAIN} if drift else {}

    def expected(policy: list[str], native: list[str]) -> dict[str, Any]:
        return {
            "status": "same",
            "branch": "policy",
            "differences": [],
            "authenticated": False,
            "source_profile": source,
            "target_profile": target,
            "candidate": "changed" if policy or native else "same",
            "candidate_differences": policy,
            "runtime_differences": native,
            "exit": int(bool(policy or native)),
        }

    for name, (installed, control) in zip(CASES, rows[:-2], strict=True):
        assert installed == expected([], runtime.get(name, [])), (name, installed)
        if name == "filled":
            # The stricter score bound sends this case down the same path as "below".
            assert control == expected(TO_AUTO if high else TO_ABSTAIN, runtime.get("below", []))
        else:
            assert control == installed
    reordered, invalid = rows[-2:]
    for report in reordered:
        assert report["status"] == "changed" and report["differences"] == ["reasons"]
        assert report["exit"] == 1 and report["candidate"] is None and not report["authenticated"]
    for report in invalid:
        assert report["status"] == "invalid" and report["exit"] == 2
        assert report["candidate"] is None and not report["authenticated"]


def run(cases: dict[str, Case], python: str, seed: int) -> dict[str, Any]:
    """Check every row before returning a content-free summary for one source/target pair."""
    if not __debug__:
        raise RuntimeError("the replay trial requires assertions")
    assert tuple(cases) == CASES
    assert len({case.stored for case in cases.values()}) == len(CASES)
    members = [case.member for case in cases.values()]
    assert len(set(members)) == len(CASES)
    bridge = [_bridge(name, case) for name, case in cases.items()]

    source = math64.native_profile()
    order = ["abcd".index(k) for k in frozenset(["a", "b", "c", "a"])]
    high = _upper(source, order)
    mass = "3fe3333333333334" if high else "3fe3333333333333"
    for key, winner in (("filled", 0), ("below", 1 if high else None)):
        member = json.loads(cases[key].member)
        rule = member["facts"]["evaluation"]["rules"][1]
        assert rule["order"] == order and rule["mass"] == mass
        assert member["observed"]["rule"] == winner

    result = cold([*members, *_controls(cases)], python, seed)
    rows = result["rows"]
    _check_rows(rows, source, result["target"]["profile"], order)
    reordered, invalid = rows[-2:]
    normal = [row[0] for row in rows[:-2]]
    source_seed = os.getenv("PYTHONHASHSEED", "")
    return {
        "scope": "synthetic",
        "release_evidence": False,
        "source": {
            "python": platform.python_version(),
            "seed": int(source_seed) if source_seed.isdecimal() else None,
            "profile": source,
            "order": order,
            "mass": mass,
        },
        "target": result["target"],
        "bridge": {
            "writer": ENGINE_SCHEMA.version,
            "rows": len(bridge),
            "legacy": sum(r.status == "legacy" for r in bridge),
            "replayed": sum(r.status == "same" for r in bridge),
        },
        "detached": {
            "rows": len(normal),
            "same": sum(r["status"] == "same" for r in normal),
            "policy_changes": sum(bool(r["candidate_differences"]) for r in normal),
            "runtime_changes": sum(bool(r["runtime_differences"]) for r in normal),
        },
        "runtime_differences": {
            name: r["runtime_differences"]
            for name, r in zip(CASES, normal, strict=True)
            if r["runtime_differences"]
        },
        "controls": {
            "reordered": reordered[0]["differences"],
            "bad_mass": invalid[0]["status"],
            "threshold": rows[0][1]["candidate_differences"],
            "threshold_runtime": rows[0][1]["runtime_differences"],
        },
    }


if __name__ == "__main__":
    samples = capture()
    for executable in sys.argv[1:] or [sys.executable]:
        for target_seed in (0, 2):
            print(canonical(run(samples, executable, target_seed)))
