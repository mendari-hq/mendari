# SPDX-License-Identifier: Apache-2.0
"""Small, synthetic reproductions of the design review cases, on the predecessor only."""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

from mendari import AuditStore, Decision, load_agent
from mendari.core import ids
from mendari.core.phi import PhiPolicy
from mendari.core.policy import apply_policy, matches
from mendari.core.spec import Condition, LabelPolicy
from mendari.providers.base import Answer, ProviderInfo
from tests.conftest import ROOT, message

MINI = ROOT / "tests/fixtures/mini-agents/actions-mini"
PROVIDER = ProviderInfo("reader", "agent", "agent")


def _precision() -> dict[str, list[bool]]:
    p = math.nextafter(0.9, 0.0)
    answer = Answer("q", "a", p, {"a": p, "b": 1 - p}, PROVIDER, value=math.nextafter(2.0, 0.0))
    shown = answer.to_dict()
    rounded = replace(
        answer,
        confidence=shown["confidence"],
        probabilities=shown["probabilities"],
        value=shown["value"],
    )
    bounds = {
        "confidence": Condition(question="q", labels=["a"], min_confidence=0.9),
        "probability": Condition(question="q", labels=["a"], min_probability=0.9),
        "score": Condition(question="q", min_score=2.0),
    }
    return {k: [matches(bound, answer), matches(bound, rounded)] for k, bound in bounds.items()}


def _left_fold(order: str) -> str:
    """Explicit binary64 additions. No reliance on this interpreter's sum or set iteration."""
    probabilities = {"a": 0.1, "b": 0.2, "c": 0.3, "d": 0.4}
    mass = 0.0
    for label in order:
        mass += probabilities[label]
    return mass.hex()


def _prohibited(label: Any) -> str:
    """Model the unsafe adapter, not a manifest the runtime accepts from a caller.

    A hypothetical adapter substituted the integer ordinal in BOTH the label
    mapping and the answer. The existing cap looks up 'recommendation or ""'.
    """
    manifest = load_agent(MINI).manifest
    policy = manifest.policy.model_copy(update={"labels": {label: LabelPolicy(allow_auto=False)}})
    synthetic = manifest.model_copy(update={"policy": policy})
    answer = Answer("request", label, 1.0, {label: 1.0}, PROVIDER)
    return apply_policy(synthetic, {"request": answer}, {}).outcome.value


def _request_time_action(folder: Path) -> dict[str, Any]:
    """Record starts only. No runner or target is involved, even in the bad cases."""
    live, restored = folder / "live.db", folder / "cut.db"
    original = PhiPolicy(mode="hash", hash_key=b"a" * 32)
    rotated = PhiPolicy(mode="hash", hash_key=b"b" * 32)
    with AuditStore(live, phi=original) as store:
        decide = Decision.from_path(MINI, store=store)
        made = decide(message("Could you refill my lisinopril?"))
    with closing(sqlite3.connect(live)) as source, closing(sqlite3.connect(restored)) as backup:
        source.backup(backup)
    starts = []
    hashes = []
    for target, policy in ((live, original), (restored, original), (live, rotated)):
        with AuditStore(target, phi=policy) as store:
            decide = Decision.from_path(MINI, store=store)
            asked = decide.authorize_action(made.id, "send_template", {"template": "refill_queued"})
            if asked["repeated"] or asked["disposition"] != "released":
                raise ValueError("historical proposal was not independently released")
            started = decide.start_action(
                made.id,
                asked["id"],
                digest=made.agent_digest,
                runner="synthetic",
                start_id=str(ids.uuid4()),
            )
            if not store.verify()["ok"]:
                raise ValueError("historical action chain does not verify")
            starts.append(started)
            hashes.append(asked["arguments_hash"])
    return {
        "same_decision": all(s["decision_id"] == made.id for s in starts),
        "distinct_action_ids": len({s["action_id"] for s in starts}),
        "distinct_start_ids": len({s["start_id"] for s in starts}),
        "same_hash_after_restore": hashes[0] == hashes[1],
        "changed_hash_after_rotation": hashes[0] != hashes[2],
    }


def observe(folder: Path) -> dict[str, Any]:
    return {
        "precision": _precision(),
        "left_fold": {order: _left_fold(order) for order in ("cab", "cba")},
        "prohibited_first_label": {"named": _prohibited("refill"), "raw_zero": _prohibited(0)},
        "request_time_action": _request_time_action(folder),
    }
