# SPDX-License-Identifier: Apache-2.0
"""Small offline ADR-0032 rehearsal. No target, credentials, arbitrary input or live mode.

Call run() in a single test worker. The four apps share a synthetic allowance and
take turns at the same REST endpoint. Only a pair of repeat draws may overlap.
"""

from __future__ import annotations

import io
import json
import os
import socket
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.core import clock, telemetry
from mendari.providers import http, upstream
from mendari.server.app import create_app
from tests.support.confidence_agents import (
    AGENT_URL,
    SERVICE_ID,
    VERSION,
    answer,
    edit_manifest,
    variant,
)
from tests.support.provider_repeat_trial import JSON, _agent
from tests.test_provider_availability import Body, Time

ARMS = (("serial", 1, False), ("width2", 2, False), ("circuit", 1, True), ("both", 2, True))
SHAPES = {"3": (3, 0), "1+1": (1, 1), "3+3": (3, 3)}
MODEL = "synthetic-reader-1"
PATH = "/api/agents/clinic/repeat-trial/decide"


@dataclass(frozen=True)
class Attempt:
    """Conservative ceilings even for a timeout or the first attempt of a retry."""

    input_tokens: int
    output_tokens: int
    microusd: int


@dataclass(frozen=True)
class Limits:
    charges: int
    attempts: int
    input_tokens: int
    output_tokens: int
    microusd: int


class Envelope:
    """One gross reservation across shapes, apps, warmups, recovery and retries."""

    def __init__(self, limits: Limits | None, attempt: Attempt | None):
        if limits is None or attempt is None:
            raise ValueError("a budget and a bounded price per attempt are required")
        for bound in (limits, attempt):
            for name, value in asdict(bound).items():
                if type(value) is not int or value <= 0:
                    raise ValueError(f"{name} must be a positive integer")
        self.limits = limits
        self.attempt = attempt
        self._keys: Counter[str] = Counter()
        self._lock = threading.Lock()
        self.used = Limits(0, 0, 0, 0, 0)

    def check(self, charges: int, attempts: int) -> Limits:
        unit = self.attempt
        needed = Limits(
            charges,
            attempts,
            attempts * unit.input_tokens,
            attempts * unit.output_tokens,
            attempts * unit.microusd,
        )
        for name, amount in asdict(needed).items():
            if amount > getattr(self.limits, name):
                raise ValueError(f"insufficient {name} for the trial")
        return needed

    def admit(self, key: str) -> int:
        """Run in the HTTP request hook, before MockTransport, including on every retry."""
        with self._lock:
            if not key or self._keys[key] >= 2:
                raise ValueError("missing key or unexpected extra retry")
            self.used = self.check(
                len(self._keys) + int(key not in self._keys), self.used.attempts + 1
            )
            self._keys[key] += 1
            return self._keys[key]


@dataclass(frozen=True)
class Case:
    # The input and truth come from the scaffold's labelled examples. The mock
    # has its own script, with a misroute and a missed critical flag on purpose.
    id: str
    said: str = "refill"
    urgent: str = "no"
    step: str = ""


CASES = (
    Case("ex-02", step="warmup"),
    Case("ex-01"),
    Case("ex-04"),
    Case("ex-09", "other", "yes"),
    Case("ex-05", "appointment", step="retry"),
    Case("ex-03", step="timeout"),
    Case("ex-07", step="timeout"),
    Case("ex-08", step="timeout"),
    Case("ex-06", "appointment", step="refused"),
    Case("ex-11", step="probe"),
    Case("ex-12", "appointment"),
)


def _usage(body: JSON, bound: Attempt) -> Attempt:
    """Check the entire script up front, then each actual answer, including losing draws."""
    if body.get("service_version") != VERSION or body.get("model") != MODEL:
        raise ValueError("unverified service or model version")
    usage = body.get("usage") or {}
    cost = usage.get("cost_usd")
    if type(cost) not in (int, float, Decimal):
        raise ValueError("missing or invalid synthetic price")
    price = Decimal(str(cost))
    if not price.is_finite() or price <= 0:
        raise ValueError("missing or invalid synthetic price")
    numerator, denominator = price.as_integer_ratio()
    amount, remainder = divmod(numerator * 1_000_000, denominator)
    if remainder or amount > bound.microusd:
        raise ValueError("price outside the integer microdollar ceiling")
    for token in ("input_tokens", "output_tokens"):
        n = usage.get(token)
        if type(n) is not int or not 0 <= n <= getattr(bound, token):
            raise ValueError(f"invalid or excessive {token}")
    return Attempt(usage["input_tokens"], usage["output_tokens"], amount)


@dataclass
class _Exchange:
    """One decision. The caller reads the counters only after all draws have settled."""

    envelope: Envelope
    case: Case
    inputs: JSON
    reply: JSON
    tick: Time
    keys: Counter[str] = field(default_factory=Counter)
    events: Counter[str] = field(default_factory=Counter)
    draws: Counter[str] = field(default_factory=Counter)
    versions: Counter[str] = field(default_factory=Counter)
    amounts: Counter[str] = field(default_factory=Counter)
    lock: threading.Lock = field(default_factory=threading.Lock)
    barrier: threading.Barrier | None = None

    def before(self, request: httpx.Request) -> None:
        if request.method != "POST" or str(request.url) != AGENT_URL:
            raise ValueError("unexpected destination")
        data = json.loads(request.content)
        if data["input"] != self.inputs or data["service_id"] != SERVICE_ID:
            raise ValueError("unmatched case or service")
        key = request.headers["idempotency-key"]
        with self.lock:
            number = self.envelope.admit(key)
            if number != self.keys[key] + 1 or (number == 2 and self.case.step != "retry"):
                raise ValueError("unexpected reuse of a draw identity")
            self.keys[key] = number
            request.extensions["ordinal"] = len(self.keys)

    def respond(self, request: httpx.Request) -> httpx.Response:
        if self.barrier is not None and request.extensions["ordinal"] <= 2:
            self.barrier.wait()
        if self.case.step == "retry" and self.keys[request.headers["idempotency-key"]] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        if self.case.step == "timeout":
            duration = request.extensions["timeout"]["read"]
            with self.lock:
                self.amounts["full_timeouts" if duration == 1 else "clipped_timeouts"] += 1
            return httpx.Response(200, stream=Body(self.tick, duration))
        return httpx.Response(200, json=self.reply)

    def after(self, response: httpx.Response) -> None:
        if response.status_code == 429 or self.case.step == "timeout":
            return
        body = response.json(parse_float=Decimal)
        amount = _usage(body, self.envelope.attempt)
        with self.lock:
            self.versions[body["service_version"]] += 1
            self.amounts.update(asdict(amount))

    def draw(self, agent: str, slot: str, variant: str, outcome: str, attempts: int) -> None:
        self.draws[outcome] += 1
        self.draws["attempts"] += attempts

    def check(self, body: JSON, counts: tuple[int, int], breaker: bool) -> None:
        first, second = counts
        if self.case.step == "timeout":
            second = 0  # primary failed
        refused = 0
        if breaker and self.case.step in ("refused", "probe"):
            first, second = int(self.case.step == "probe"), 0
            refused = sum(counts) - 1 if first else counts[0]
        tries = 2 if self.case.step == "retry" else 1
        expected = {
            upstream.derive(body["id"], "reader", purpose, index, 0): tries
            for purpose, count in (("answer", first), ("check", second))
            for index in range(count)
        }
        if self.keys != expected:
            raise AssertionError("wrong draw identities or attempt count")
        timeouts = self.amounts["full_timeouts"]
        if self.amounts["clipped_timeouts"] or self.versions.total() + timeouts != len(expected):
            raise AssertionError("unexpected timeout or missing verified response")
        if breaker and self.draws != Counter(
            ok=self.versions.total(), attempts=self.keys.total(), timeout=timeouts, refused=refused
        ):
            raise AssertionError("circuit telemetry and transport disagree")
        error = None
        if timeouts:
            error = "timeout"
        elif breaker and self.case.step == "refused":
            error = "provider_unavailable"
        elif breaker and self.case.step == "probe" and counts[1]:
            error = "two:provider_unavailable"
        if body["errors"] != (
            dict.fromkeys(("request", "urgent_symptoms"), error) if error else {}
        ):
            raise AssertionError("unexpected provider errors")
        usage = {name: self.amounts[name] for name in ("input_tokens", "output_tokens")}
        price = None if timeouts else self.amounts["microusd"] / 1_000_000
        if body["usage"] != usage or body["cost_usd"] != price:
            raise AssertionError("decision and synthetic usage disagree")
        model = ("one:" if counts[1] else "") + MODEL
        if any(a["provider"]["model"] != model for a in body["answers"].values()):
            raise AssertionError("wrong model in the served decision")


@dataclass(frozen=True)
class _Observation:
    id: str
    outcome: str
    correct: bool
    critical: bool
    errors: int
    ms: float
    cause: str

    @property
    def auto(self) -> bool:
        return self.outcome == "AUTO"


def _times(values: list[float]) -> JSON:
    samples = sorted(values)
    n = len(samples)
    return {"n": n, **{f"p{p}": round(samples[(p * n - 1) // 100], 3) for p in (50, 95, 99)}}


@dataclass
class _Arm:
    name: str
    width: int
    breaker: bool
    client: TestClient
    db: AuditStore
    tick: Time = field(default_factory=Time)
    rows: list[_Observation] = field(default_factory=list)
    totals: Counter[str] = field(default_factory=Counter)
    versions: Counter[str] = field(default_factory=Counter)
    events: Counter[str] = field(default_factory=Counter)
    opened: float | None = None
    recovery: float | None = None

    def decide(self, shape: str, call: _Exchange, labels: JSON, ids: set[str]) -> tuple[str, str]:
        case = call.case
        counts = SHAPES[shape]
        if case.step == "warmup" and self.width == 2 and counts[0] > 1:
            # Force the first pair to meet without using a latency threshold.
            call.barrier = threading.Barrier(2, timeout=5)
        if case.step == "probe":
            self.tick.wait(10)
        with (
            httpx.Client(
                transport=httpx.MockTransport(call.respond),
                event_hooks={"request": [call.before], "response": [call.after]},
                trust_env=False,
            ) as provider,
            pytest.MonkeyPatch.context() as patch,
            clock.override(utc=_utc, monotonic=lambda: self.tick.now, process_wide=True),
        ):
            patch.setattr(http, "_shared_client", lambda: provider)
            patch.setattr(telemetry, "count_provider_draw", call.draw)
            patch.setattr(telemetry, "count_breaker", lambda event: call.events.update([event]))
            headers = {"Idempotency-Key": f"offline-{shape}-{self.name}-{case.id}"}
            start = time.perf_counter_ns()
            response = self.client.post(PATH, headers=headers, json=call.inputs)
            ms = (time.perf_counter_ns() - start) / 1e6
        if response.status_code != 200 or "idempotent-replayed" in response.headers:
            raise AssertionError("decision refused or replayed")
        body = response.json()
        if body["id"] in ids:
            raise AssertionError("reused decision identity")
        ids.add(body["id"])
        call.check(body, counts, self.breaker)
        row = self.db.get(body["id"])
        fields = ("agent", "outcome", "answers", "errors", "input_hash", "usage", "cost_usd")
        if not row or any(row["record"][name] != body[name] for name in fields):
            raise AssertionError("served and recorded decisions differ")
        self.totals.update(call.amounts)
        self.totals.update(
            charges=len(call.keys), attempts=call.keys.total(), refused=call.draws["refused"]
        )
        self.versions.update(call.versions)
        self.events.update(call.events)
        if call.events["open"]:
            self.opened = self.tick.now
        if call.events["close"] and self.opened is not None:
            self.recovery = self.tick.now - self.opened
        if case.step != "warmup":
            said = {name: a["label"] for name, a in body["answers"].items()}
            cause = next((e for e in ("refused", "probe") if call.events[e]), "")
            self.rows.append(
                _Observation(
                    case.id,
                    body["outcome"],
                    said == labels,
                    labels["urgent_symptoms"] == "yes",
                    len(body["errors"]),
                    ms,
                    cause,
                )
            )
        return body["agent"]["digest"], body["input_hash"]

    def report(self) -> JSON:
        t = self.totals
        charges = t["charges"]
        [ledger] = self.db.usage_ledger()
        paid = ledger["priced_calls"]  # the synthetic contract prices every answer above zero
        if (
            not self.db.verify(notes=True)["ok"]
            or self.db.usage("agent") != charges
            or self.db.org_usage("default") != {"decisions": len(CASES)}
            or ledger["calls"] != charges
            or self.versions.total() != paid
            or ledger["input_tokens"] != t["input_tokens"]
            or ledger["output_tokens"] != t["output_tokens"]
            or (ledger["cost_usd"] is None) != (charges != paid)
        ):
            raise AssertionError("inconsistent charges, ledger or audit chain")
        expected = Counter(open=1, refused=1, probe=1, close=1) if self.breaker else Counter()
        if self.events != expected:
            raise AssertionError("unexpected circuit history")
        auto = [row for row in self.rows if row.auto]
        wrong = sum(not row.correct for row in auto)
        return {
            "width": self.width,
            "breaker": self.breaker,
            "verified": True,
            "service_versions": dict(self.versions),
            "model": MODEL,
            "charges": charges,
            "attempts": t["attempts"],
            "retries": t["attempts"] - charges,
            "paid_calls": paid,
            "unknown_calls": charges - paid,
            "input_tokens": t["input_tokens"],
            "output_tokens": t["output_tokens"],
            "priced_microusd": t["microusd"],
            "cost_microusd": t["microusd"] if paid == charges else None,
            "events": dict(self.events),
            "refused_draws": t["refused"],
            "recovery_simulated_s": self.recovery,
            "full_timeouts": t["full_timeouts"],
            "clipped_timeouts": t["clipped_timeouts"],
            "labelled": len(self.rows),
            "automated": len(auto),
            "wrong_automated": wrong,
            "wrong_per_labelled": wrong / len(self.rows),
            "wrong_per_automated": wrong / len(auto) if auto else None,
            "critical_labelled": sum(row.critical for row in self.rows),
            "critical_automated": sum(row.critical for row in auto),
            "review": sum(row.outcome == "HUMAN_REVIEW" for row in self.rows),
            "abstain": sum(row.outcome == "ABSTAIN" for row in self.rows),
            "provider_errors": sum(row.errors for row in self.rows),
            "endpoint_ms": _times([row.ms for row in self.rows]),
        }


def _paired(control: _Arm, other: _Arm) -> JSON:
    pairs = list(zip(control.rows, other.rows, strict=True))
    changes = []
    for a, b in pairs:
        if a.id != b.id:
            raise AssertionError("unmatched cases")
        if (a.outcome, a.correct) != (b.outcome, b.correct):
            if not b.cause:
                raise AssertionError("unexplained outcome change")
            changes.append({"id": b.id, "from": a.outcome, "to": b.outcome, "cause": b.cause})
    gained = [b for a, b in pairs if b.auto and not a.auto]
    lost = [a for a, b in pairs if a.auto and not b.auto]
    extra = sum(b.auto and b.correct for _, b in pairs) - sum(
        a.auto and a.correct for a, _ in pairs
    )
    known = all(arm.totals["charges"] == arm.versions.total() for arm in (control, other))
    delta = other.totals["microusd"] - control.totals["microusd"]
    return {
        "n": len(pairs),
        "changes": changes,
        "newly_automated": len(gained),
        "newly_wrong": sum(not b.correct for b in gained),
        "lost_correct": sum(a.correct for a in lost),
        "avoided_wrong": sum(not a.correct for a in lost),
        "cost_per_extra_correct_microusd": delta / extra if known and extra > 0 else None,
        "endpoint_delta_ms": _times([b.ms - a.ms for a, b in pairs]),
    }


def _utc() -> datetime:
    return datetime(2026, 12, 12, tzinfo=UTC)


class _Pipe(io.FileIO):
    """Use a POSIX pipe even for the TestClient event loop's internal wakeup."""

    recv = io.FileIO.read
    send = io.FileIO.write

    def setblocking(self, flag: bool) -> None:
        os.set_blocking(self.fileno(), flag)


def _pipe() -> tuple[_Pipe, _Pipe]:
    read, write = os.pipe()
    return _Pipe(read, "rb"), _Pipe(write, "wb")


def _forbidden(*args: Any, **kwargs: Any) -> None:
    raise AssertionError("offline provider trial")


@contextmanager
def _offline() -> Iterator[Path]:
    with (
        tempfile.TemporaryDirectory() as temp,
        pytest.MonkeyPatch.context() as patch,
        clock.override(utc=_utc, monotonic=time.monotonic, process_wide=True),
        open(os.devnull, "w", encoding="utf-8") as sink,
        redirect_stdout(sink),
    ):
        folder = Path(temp)
        patch.setattr(socket, "getaddrinfo", _forbidden)
        patch.setattr(socket, "socketpair", _pipe)
        patch.setattr(socket.socket, "__init__", _forbidden)
        patch.setattr(httpx.HTTPTransport, "handle_request", _forbidden)
        patch.setattr(
            os,
            "environ",
            {
                "HOME": temp,
                "MENDARI_CONFIG_DIR": str(folder / "config"),
                "MENDARI_CACHE_DIR": str(folder / "cache"),
                "MENDARI_AGENT_URL": AGENT_URL,
                "MENDARI_DECISION_DEADLINE_S": "30",
            },
        )
        previous = http.pool_size()
        try:
            yield folder
        finally:
            http.size_pools(previous)


def _one_second(manifest: JSON) -> None:
    chosen = variant(manifest, "trial")
    for member in chosen.get("members", {"one": chosen}).values():
        member["timeout_seconds"] = 1


def _shape(folder: Path, shape: str, envelope: Envelope, replies: JSON, ids: set[str]) -> JSON:
    folder.mkdir()
    counts = SHAPES[shape]
    agent = _agent(folder, list(counts))
    edit_manifest(agent, _one_second)
    examples = (agent / "data/examples.jsonl").read_text(encoding="utf-8").splitlines()
    data = {row["id"]: row for row in map(json.loads, examples)}
    limit = len(CASES) * sum(counts)
    os.environ["MENDARI_ORG_DAILY_LIMITS"] = f"decisions={len(CASES)}"
    with ExitStack() as stack:
        arms = []
        for name, width, breaker in ARMS:
            os.environ["MENDARI_PROVIDER_DRAW_WIDTH"] = str(width)
            os.environ["MENDARI_PROVIDER_BREAKER"] = "on" if breaker else "off"
            path = folder / f"{name}.db"
            app = create_app(db_path=path, agents_paths=[folder], budget_limits={"agent": limit})
            client = stack.enter_context(TestClient(app))
            db = stack.enter_context(AuditStore(path))
            arms.append(_Arm(name, width, breaker, client, db))

        digests: set[str] = set()
        for index, case in enumerate(CASES):
            sample = data[case.id]
            inputs: set[str] = set()
            start = index % len(arms)
            for arm in arms[start:] + arms[:start]:
                call = _Exchange(envelope, case, sample["input"], replies[case.id], arm.tick)
                digest, sent = arm.decide(shape, call, sample["labels"], ids)
                digests.add(digest)
                inputs.add(sent)
                if len(digests) != 1 or len(inputs) != 1:
                    raise AssertionError("different agent or input within a matched set")
        return {
            "agent_digest": digests.pop(),
            "warmups_per_arm": 1,
            "arms": {arm.name: arm.report() for arm in arms},
            "paired_vs_serial": {arm.name: _paired(arms[0], arm) for arm in arms[1:]},
        }


def run(
    limits: Limits | None, *, attempt: Attempt | None, shapes: tuple[str, ...] = ("3",)
) -> JSON:
    """Refuse an unbounded or incomplete plan before creating even the first app."""
    if not shapes or len(set(shapes)) != len(shapes) or any(s not in SHAPES for s in shapes):
        raise ValueError("expected distinct supported shapes")
    envelope = Envelope(limits, attempt)
    charges = len(ARMS) * len(CASES) * sum(sum(SHAPES[s]) for s in shapes)
    required = envelope.check(charges, 2 * charges)
    replies = {}
    for case in CASES:
        reply = {**answer(case.said, urgent=case.urgent), "model": MODEL}
        _usage(reply, envelope.attempt)
        replies[case.id] = reply
    ids: set[str] = set()
    with _offline() as folder:
        results = {s: _shape(folder / s, s, envelope, replies, ids) for s in shapes}
    arms = [arm for result in results.values() for arm in result["arms"].values()]
    if any(
        sum(arm[field] for arm in arms) != getattr(envelope.used, field)
        for field in ("charges", "attempts")
    ):
        raise AssertionError("combined arm counts disagree with the shared envelope")
    return {
        "external": False,
        "qualifying": False,
        "decisions": len(ids),
        "limits": asdict(envelope.limits),
        "per_attempt": asdict(envelope.attempt),
        "required": asdict(required),
        "reserved": asdict(envelope.used),
        "shapes": results,
    }
