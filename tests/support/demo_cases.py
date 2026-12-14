# SPDX-License-Identifier: Apache-2.0
"""Run with an isolated, installed interpreter. Only synthetic per-case hashes leave it."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any


def offline(event: str, args: tuple[Any, ...]) -> None:
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        raise RuntimeError("the demo must run entirely offline")


def main() -> None:
    sys.addaudithook(offline)
    from mendari import Decision, __version__, load_agent
    from mendari.evals.harness import build_evaluation, load_dataset

    agent = load_agent(Path(__file__).resolve().parents[2] / "agents/portal-message-agent")
    data = load_dataset(agent.path("data/test.jsonl"), name="test")
    decision = Decision(agent, origin_cap=False)
    results = [decision.decide(row["input"]) for row in data.records]
    report = build_evaluation(decision, data, results).report
    cases = []
    for row, result in zip(data.records, results, strict=True):
        record = result.to_dict()
        for transient in ("id", "created_at", "latency_ms"):
            del record[transient]
        for action in record.get("actions", []):
            del action["id"]
        payload = json.dumps(
            [row, record, result.outputs], sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        cases.append(hashlib.sha256(payload.encode()).hexdigest())
    print(
        json.dumps(
            {
                "version": __version__,
                "cases": cases,
                "automated": report["decisions"]["outcome_counts"]["AUTO"],
                "wrong": report["proportions"]["false_automation"]["k"],
            }
        )
    )


if __name__ == "__main__":
    main()
