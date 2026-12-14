# SPDX-License-Identifier: Apache-2.0
"""Paired synthetic decisions through the real admission and recording paths (ADR-0032).

Run in a clean shell. Both applications use fresh local databases and in-process
clients. Only the upstream transport is replaced. No external endpoint is accepted.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import socket
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.providers import agent as remote
from mendari.providers import upstream
from mendari.server.app import create_app
from tests.support.confidence_agents import AGENT_URL, REFILL, answer, live_member, scaffold

SHAPES = ("1", "3", "5", "1+1", "2+3", "3+3", "5+5")
WARM = 2
JSON = dict[str, Any]


@dataclass
class Calls:
    delay_ms: int
    active: int = 0
    peak: int = 0
    keys: list[str] = field(default_factory=list, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def send(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) != AGENT_URL or request.method != "POST":
            raise AssertionError("unexpected call")
        with self.lock:
            self.keys.append(request.headers["idempotency-key"])
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.delay_ms:
                time.sleep(self.delay_ms / 1000)
            return httpx.Response(200, json=answer())
        finally:
            with self.lock:
                self.active -= 1


@dataclass
class Arm:
    client: TestClient
    db: AuditStore
    width: int
    calls: Calls = field(repr=False)
    timings: list[float] = field(default_factory=list)
    outcomes: Counter[str] = field(default_factory=Counter)
    durations: list[float] = field(default_factory=list)
    peak: int = 0
    keys: set[str] = field(default_factory=set, repr=False)
    sends: int = 0
    replay_sends: int = 0

    def decide(self, counts: list[int], i: int) -> tuple[Any, ...]:
        path = "/api/agents/clinic/repeat-trial/decide"
        headers = {"Idempotency-Key": f"repeat-trial-{self.width}-{i}"}
        self.calls.keys.clear()
        self.calls.peak = 0
        began = time.perf_counter_ns()
        response = self.client.post(path, headers=headers, json=REFILL)
        elapsed = (time.perf_counter_ns() - began) / 1e6
        if (
            response.status_code != 200
            or self.calls.active
            or not 1 <= self.calls.peak <= self.width
        ):
            raise AssertionError("incomplete decision or missing worker settlement")
        body = response.json()
        expected = [
            upstream.derive(body["id"], "reader", purpose, n, 0)
            for purpose, total in zip(("answer", "check"), counts, strict=True)
            for n in range(total)
        ]
        if sorted(expected) != sorted(self.calls.keys) or self.keys.intersection(expected):
            raise AssertionError("a draw used the wrong upstream identity")
        self.keys.update(expected)
        self.peak = max(self.peak, self.calls.peak)
        self.sends += len(expected)
        self.outcomes[body["outcome"]] += 1
        original = self.db.get(body["id"])
        if not original:
            raise AssertionError("missing decision")
        kept = original["record"]
        total = sum(counts)
        if kept["usage"] != {"input_tokens": 10 * total, "output_tokens": 5 * total} or kept[
            "cost_usd"
        ] != sum(sum([0.001] * n) for n in counts):
            raise AssertionError("record and draw costs disagree")
        began = time.perf_counter_ns()
        repeated = self.client.post(path, headers=headers, json=REFILL)
        replay_ms = (time.perf_counter_ns() - began) / 1e6
        self.replay_sends += len(self.calls.keys) - total
        if (
            repeated.status_code != 200
            or repeated.headers.get("idempotent-replayed") != "true"
            or repeated.json()["id"] != body["id"]
            or self.replay_sends
        ):
            raise AssertionError("the committed operation did not replay")
        if i >= WARM:
            self.timings.append(round(elapsed, 3))
            self.durations.append(round(replay_ms, 3))
        return tuple(
            kept[k]
            for k in (
                "outcome",
                "rule",
                "priority",
                "recommendation",
                "answers",
                "reasons",
                "cost_usd",
                "usage",
            )
        )

    def report(self) -> JSON:
        count = sum(self.outcomes.values())
        verified = self.db.verify(notes=True)
        rows = self.db.usage_ledger()
        charges = self.db.usage("agent")
        if (
            not verified["ok"]
            or len(rows) != 1
            or rows[0]["calls"] != self.sends
            or charges != self.sends
            or self.db.org_usage("default")["decisions"] != count
            or rows[0]["priced_calls"] != charges
            or not math.isclose(rows[0]["cost_usd"], charges * 0.001)
            or len(self.timings) != count - WARM
        ):
            raise AssertionError("inconsistent usage or verification")
        samples = sorted(self.timings)
        return {
            "width": self.width,
            "decisions": count,
            "replays": count,
            "sends": self.sends,
            "distinct_keys": len(self.keys),
            "replay_sends": self.replay_sends,
            "charges": charges,
            "peak": self.peak,
            "tokens_in": rows[0]["input_tokens"],
            "tokens_out": rows[0]["output_tokens"],
            "cost_usd": rows[0]["cost_usd"],
            "verified": verified["ok"],
            "events": verified["events"],
            "outcomes": dict(self.outcomes),
            "samples_ms": self.timings,
            "replays_ms": self.durations,
            "median_ms": samples[math.ceil(len(samples) / 2) - 1],
            "p95_ms": samples[math.ceil(len(samples) * 0.95) - 1],
        }


def _agent(folder: Path, counts: list[int]) -> Path:
    def configure(manifest: JSON) -> None:
        def leaf(n: int) -> JSON:
            return live_member(manifest, **({"repeat": n} if n > 1 else {}))

        first, second = counts
        reader = manifest["providers"]["reader"]
        reader["use"] = "trial"
        reader["variants"]["trial"] = (
            leaf(first)
            if not second
            else {"type": "check", "members": {"one": leaf(first), "two": leaf(second)}}
        )

    with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink):
        return scaffold(folder, "repeat-trial", configure)


@contextlib.contextmanager
def _trial(counts: list[int], delay_ms: int, limit: int) -> Iterator[list[Arm]]:
    def offline(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("no external transport in this trial")

    with (
        tempfile.TemporaryDirectory() as scratch,
        pytest.MonkeyPatch.context() as patch,
        contextlib.ExitStack() as stack,
    ):
        folder = Path(scratch)
        for key in tuple(os.environ):
            if key.startswith(
                ("MENDARI_", "LLM_", "VERCEL", "AI_GATEWAY", "DATABASE_", "PG", "CRON_SECRET")
            ):
                patch.delenv(key)
        patch.setenv("MENDARI_CONFIG_DIR", str(folder / "config"))
        patch.setenv("MENDARI_CACHE_DIR", str(folder / "cache"))
        patch.setattr(socket, "getaddrinfo", offline)
        patch.setattr(socket.socket, "connect", offline)
        agent = _agent(folder, counts)
        patch.setenv("MENDARI_AGENT_URL", AGENT_URL)
        patch.setenv("MENDARI_ORG_DAILY_LIMITS", f"decisions={limit // sum(counts)}")
        arms = []
        original = remote.AgentProvider.__init__
        for width in (1, 2):
            calls = Calls(delay_ms)
            client = stack.enter_context(httpx.Client(transport=httpx.MockTransport(calls.send)))

            def start(
                self: remote.AgentProvider, *args: Any, local: httpx.Client = client, **kwargs: Any
            ) -> None:
                original(self, *args, **{**kwargs, "client": local})

            patch.setattr(remote.AgentProvider, "__init__", start)
            patch.setenv("MENDARI_PROVIDER_DRAW_WIDTH", str(width))
            target = folder / f"w{width}.db"
            app = create_app(
                db_path=target, agents_paths=[agent.parent], budget_limits={"agent": limit}
            )
            front = stack.enter_context(TestClient(app))
            db = stack.enter_context(AuditStore(target))
            arms.append(Arm(front, db, width, calls))
        yield arms


def run(shape: str, rounds: int, *, delay_ms: int) -> JSON:
    if shape not in SHAPES or not 1 <= rounds <= 100 or not 0 <= delay_ms <= 100:
        raise ValueError("invalid trial settings")
    counts = [int(x) for x in shape.split("+")]
    if len(counts) == 1:
        counts.append(0)
    before = os.getloadavg()[0]
    with _trial(counts, delay_ms, sum(counts) * (rounds + WARM)) as arms:
        for i in range(WARM + rounds):
            first, second = arms if i % 2 == 0 else reversed(arms)
            if first.decide(counts, i) != second.decide(counts, i):
                raise AssertionError("changed judgment for identical replies")
        return {
            "shape": shape,
            "delay_ms": delay_ms,
            "warmups": WARM,
            "external": False,
            "load": [before, os.getloadavg()[0]],
            "arms": [a.report() for a in arms],
        }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--rounds", type=int, default=31)
    cli.add_argument("--delay-ms", type=int, default=20)
    cli.add_argument("--shape", choices=SHAPES)
    args = cli.parse_args()
    for choice in (args.shape,) if args.shape else SHAPES:
        # The local application emits one operational line per request.
        # Keep the actual formatting cost without mixing any per-request
        # metadata into the aggregate evidence on this command's stdout.
        with open(os.devnull, "w", encoding="utf-8") as sink, contextlib.redirect_stdout(sink):
            observation = run(choice, args.rounds, delay_ms=args.delay_ms)
        print(json.dumps(observation, sort_keys=True, allow_nan=False), flush=True)
