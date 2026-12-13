# SPDX-License-Identifier: Apache-2.0
"""ADR-0032. Compose the offline circuit with real reducers and in-memory HTTP only."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import Agent, AuditStore, CallBudget, Decision, load_agent
from mendari.providers.agent import Connection
from mendari.providers.availability import CircuitTable, Window
from mendari.providers.base import Metered
from mendari.providers.draws import Dispatcher
from mendari.providers.llm import LlmProvider
from tests.support.confidence_agents import (
    AGENT_URL,
    REFILL,
    answer,
    live_member,
    scaffold,
    variant,
)
from tests.test_provider_accounting import reply
from tests.test_provider_availability import Body, Time
from tests.test_provider_circuits import tick as tick
from tests.test_usage_ledger import LLM, gateway


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*a: Any, **kw: Any) -> None:
        pytest.fail("outside the synthetic transport")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", never)


@pytest.fixture(params=[1, 2], ids=["serial", "pair"])
def pool(request: pytest.FixtureRequest) -> Iterator[Dispatcher | None]:
    if request.param == 1:
        yield None
    else:
        dispatch = Dispatcher(1, status_org=None)
        try:
            yield dispatch
        finally:
            dispatch.close()


@contextmanager
def trial(table: CircuitTable, name: str) -> Iterator[Window]:
    with table.decision(name) as window:
        yield window


def configured(folder: Path, *, checker: bool = False) -> Agent:
    def edit(manifest: dict[str, Any]) -> None:
        slot = manifest["providers"]["reader"]
        if checker:
            members = {
                part: live_member(manifest, repeat=2, timeout_seconds=1, service_id=part)
                for part in ("primary", "checker")
            }
            slot["variants"]["checked"] = {"type": "check", "members": members}
            slot["use"] = "checked"
        else:
            chosen = variant(manifest)
            chosen.update(repeat=2, timeout_seconds=1)
            del chosen["mock_file"]

    return load_agent(scaffold(folder, edit=edit))


def backed(
    agent: Agent,
    store: AuditStore,
    pool: Dispatcher | None,
    client: httpx.Client,
    address: Callable[[str], Connection],
) -> Decision:
    budget = CallBudget(store, {"agent": 100}, org_limits={"agent": 100})
    engine = Decision(
        agent, store=store, budget=budget, connection_source=address, deadline_s=60, _draws=pool
    )
    for leaf in engine.agent_providers():
        leaf._client = client
    return engine


def test_repeat_pins_a_decision_and_probes_only_one_draw(
    store: AuditStore, tmp_path: Path, tick: Time, pool: Dispatcher | None
) -> None:
    table = CircuitTable()
    calls: list[str] = []
    current = AGENT_URL

    def fake(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if len(calls) <= 6:
            return httpx.Response(200, stream=Body(tick, 1))
        return httpx.Response(200, json=answer())

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        engine = backed(configured(tmp_path), store, pool, client, lambda _: Connection(current))
        for i in range(3):
            with trial(table, str(i)) as step:
                result = engine(REFILL)
            assert set(result.errors.values()) == {"timeout"}
            assert result.usage["agent"].calls == 2
            assert step.events == ({"open": 1} if i == 2 else {})
        current = "https://agent.test/another-path"
        with trial(table, "cooldown") as blocked:
            result = engine(REFILL)
        assert blocked.events == {"refused": 1}
        assert set(result.errors.values()) == {"provider_unavailable"}
        assert len(calls) == store.usage("agent") == store.org_usage("default")["agent"] == 6
        assert not result.usage
        current = "https://other.test/reader"
        with trial(table, "other origin") as alternate:
            assert engine(REFILL).usage["agent"].calls == 2
        assert not alternate.events and calls[-2:] == [current, current]
        current = AGENT_URL
        tick.wait(10)
        with trial(table, "probe") as probe:
            recovered = engine(REFILL)
        assert probe.events == {"probe": 1, "close": 1}
        assert recovered.usage == {"agent": Metered(1, 1, 10, 5, 0.001)}
        assert recovered.outcome.value != "AUTO" and recovered.signals.caps
        with trial(table, "ordinary") as closed:
            assert engine(REFILL).usage == {"agent": Metered(2, 2, 20, 10, 0.002)}
        assert not closed.events
    assert store.usage("agent") == store.org_usage("default")["agent"] == len(calls) == 11
    assert sum(row["calls"] for row in store.usage_ledger()) == 11
    assert store.verify()["ok"]


@pytest.mark.parametrize("stalled", ["primary", "checker"])
def test_a_refused_primary_stops_and_a_refused_checker_caps_an_answer(
    store: AuditStore, tmp_path: Path, tick: Time, pool: Dispatcher | None, stalled: str
) -> None:
    table = CircuitTable()
    sent: list[str] = []

    def fake(request: httpx.Request) -> httpx.Response:
        name = json.loads(request.content)["service_id"]
        sent.append(name)
        if name == stalled:
            return httpx.Response(200, stream=Body(tick, 1))
        return httpx.Response(200, json=answer())

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        engine = backed(
            configured(tmp_path, checker=True), store, pool, client, lambda _: Connection(AGENT_URL)
        )
        for i in range(3):
            with trial(table, str(i)) as step:
                engine(REFILL)
            assert step.events == ({"open": 1} if i == 2 else {})
        before = len(sent)
        with trial(table, "blocked") as blocked:
            result = engine(REFILL)
        assert result.outcome.value != "AUTO"
        assert blocked.events == {"refused": 1}
        if stalled == "primary":
            assert not result.answers and not result.usage
            assert set(result.errors.values()) == {"provider_unavailable"}
            assert sent == ["primary"] * 6
        else:
            assert result.answers["request"].label == "refill"
            assert sent[before:] == ["primary", "primary"]
            assert Counter(sent) == {"primary": 8, "checker": 6}
            assert result.usage == {"agent": Metered(2, 2, 20, 10, 0.002)}
    assert len(sent) == store.usage("agent") == store.org_usage("default")["agent"]
    assert sum(row["calls"] for row in store.usage_ledger()) == len(sent)
    assert store.verify()["ok"]


@pytest.mark.parametrize("valid_share", [False, True])
def test_shared_llm_probe_requires_one_valid_share_and_one_charge(
    store: AuditStore,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    tick: Time,
    valid_share: bool,
) -> None:
    calls: list[str] = []
    table = CircuitTable()
    invalid = ["destination"] if valid_share else ["destination", "urgency"]

    def fake(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content)["model"])
        if len(calls) <= 3:
            return httpx.Response(200, stream=Body(tick, 1))
        return reply(request, *invalid)

    gateway(monkeypatch, fake)
    engine = Decision(
        triage_agent,
        providers=LLM,
        store=store,
        budget=CallBudget(store, {"llm": 100}, org_limits={"llm": 100}),
        deadline_s=60,
    )
    for leaf in engine.providers.values():
        if isinstance(leaf, LlmProvider):
            leaf.settings = leaf.settings.model_copy(update={"timeout_ms": 1000})
    for i in range(3):
        with trial(table, str(i)) as step:
            assert engine(REFILL).usage["llm"].calls == 1
        assert step.events == ({"open": 1} if i == 2 else {})
    with trial(table, "blocked"):
        assert not engine(REFILL).usage
    tick.wait(10)
    with trial(table, "probe") as probe:
        result = engine(REFILL)
    assert probe.events == {"probe": 1, "close" if valid_share else "reopen": 1}
    assert result.usage == {"llm": Metered(1, 1, 10, 5, 0.001)}
    assert result.errors["destination"] == "invalid_response"
    assert ("urgency" in result.answers) == valid_share
    assert len(calls) == store.usage("llm") == store.org_usage("default")["llm"] == 4
    assert sum(row["calls"] for row in store.usage_ledger()) == 4
    assert store.verify()["ok"]
