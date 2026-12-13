# SPDX-License-Identifier: Apache-2.0
"""ADR-0032. Exercise serving admission, real reducers and in-memory HTTP only."""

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
from mendari.core import tenancy
from mendari.providers.agent import Connection
from mendari.providers.availability import CircuitTable, Window
from mendari.providers.base import Metered, measuring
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


class Watched(CircuitTable):
    """Observe what the real decision settled without replacing either adapter."""

    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []
        self.events: Counter[str] = Counter()

    @contextmanager
    def decision(self, identifier: str) -> Iterator[Window]:
        self.ids.append(identifier)
        with super().decision(identifier) as step:
            self.events = step.events
            yield step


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
    table: CircuitTable | None,
) -> Decision:
    budget = CallBudget(store, {"agent": 100}, org_limits={"agent": 100})
    engine = Decision(
        agent,
        store=store,
        budget=budget,
        connection_source=address,
        deadline_s=60,
        _draws=pool,
        _circuits=table,
    )
    for leaf in engine.agent_providers():
        leaf._client = client
    return engine


def test_repeat_pins_a_decision_and_probes_only_one_draw(
    store: AuditStore, tmp_path: Path, tick: Time, pool: Dispatcher | None
) -> None:
    table = Watched()
    calls: list[str] = []
    current = AGENT_URL

    def fake(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if len(calls) <= 6:
            return httpx.Response(200, stream=Body(tick, 1))
        return httpx.Response(200, json=answer())

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        engine = backed(
            configured(tmp_path), store, pool, client, lambda _: Connection(current), table
        )
        for i in range(3):
            result = engine(REFILL)
            assert table.ids[-1] == result.id
            assert set(result.errors.values()) == {"timeout"}
            assert result.usage["agent"].calls == 2
            assert table.events == ({"open": 1} if i == 2 else {})
        current = "https://agent.test/another-path"
        result = engine(REFILL)
        assert table.events == {"refused": 1}
        assert set(result.errors.values()) == {"provider_unavailable"}
        assert len(calls) == store.usage("agent") == store.org_usage("default")["agent"] == 6
        assert not result.usage
        current = "https://other.test/reader"
        assert engine(REFILL).usage["agent"].calls == 2
        assert not table.events and calls[-2:] == [current, current]
        current = AGENT_URL
        tick.wait(10)
        recovered = engine(REFILL)
        assert table.events == {"probe": 1, "close": 1}
        assert recovered.usage == {"agent": Metered(1, 1, 10, 5, 0.001)}
        assert recovered.outcome.value != "AUTO" and recovered.signals.caps
        assert engine(REFILL).usage == {"agent": Metered(2, 2, 20, 10, 0.002)}
        assert not table.events
    assert store.usage("agent") == store.org_usage("default")["agent"] == len(calls) == 11
    assert sum(row["calls"] for row in store.usage_ledger()) == 11
    assert store.verify()["ok"]


@pytest.mark.parametrize("stalled", ["primary", "checker"])
def test_a_refused_primary_stops_and_a_refused_checker_caps_an_answer(
    store: AuditStore, tmp_path: Path, tick: Time, pool: Dispatcher | None, stalled: str
) -> None:
    table = Watched()
    sent: list[str] = []

    def fake(request: httpx.Request) -> httpx.Response:
        name = json.loads(request.content)["service_id"]
        sent.append(name)
        if name == stalled:
            return httpx.Response(200, stream=Body(tick, 1))
        return httpx.Response(200, json=answer())

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        engine = backed(
            configured(tmp_path, checker=True),
            store,
            pool,
            client,
            lambda _: Connection(AGENT_URL),
            table,
        )
        for i in range(3):
            engine(REFILL)
            assert table.events == ({"open": 1} if i == 2 else {})
        before = len(sent)
        result = engine(REFILL)
        assert result.outcome.value != "AUTO"
        assert table.events == {"refused": 1}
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
    table = Watched()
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
        _circuits=table,
    )
    for leaf in engine.providers.values():
        if isinstance(leaf, LlmProvider):
            leaf.settings = leaf.settings.model_copy(update={"timeout_ms": 1000})
    for i in range(3):
        assert engine(REFILL).usage["llm"].calls == 1
        assert table.events == ({"open": 1} if i == 2 else {})
    assert not engine(REFILL).usage
    tick.wait(10)
    result = engine(REFILL)
    assert table.events == {"probe": 1, "close" if valid_share else "reopen": 1}
    assert result.usage == {"llm": Metered(1, 1, 10, 5, 0.001)}
    assert result.errors["destination"] == "invalid_response"
    assert ("urgency" in result.answers) == valid_share
    assert len(calls) == store.usage("llm") == store.org_usage("default")["llm"] == 4
    assert sum(row["calls"] for row in store.usage_ledger()) == 4
    assert store.verify()["ok"]


@pytest.mark.parametrize("retry", [429, 529])
def test_a_probe_refused_by_quota_is_still_available_and_its_retry_is_one_draw(
    store: AuditStore, tmp_path: Path, tick: Time, pool: Dispatcher | None, retry: int
) -> None:
    table = Watched()
    keys: list[str] = []

    def fake(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers["idempotency-key"])
        if len(keys) <= 6:
            return httpx.Response(200, stream=Body(tick, 1))
        if len(keys) == 7:
            return httpx.Response(retry, headers={"Retry-After": "0"})
        return httpx.Response(200, json=answer())

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        engine = backed(
            configured(tmp_path), store, pool, client, lambda _: Connection(AGENT_URL), table
        )
        for _ in range(3):
            engine(REFILL)
        assert engine.budget is not None
        engine.budget.org_limits["agent"] = 6
        tick.wait(10)
        assert not engine(REFILL).usage
        assert table.events == {"probe": 1}
        assert len(keys) == store.usage("agent") == store.org_usage("default")["agent"] == 6
        engine.budget.org_limits["agent"] = 7
        recovered = engine(REFILL)
        assert table.events == {"probe": 1, "close": 1}
        assert recovered.usage == {"agent": Metered(1, 1, 10, 5, 0.001)}
    assert len(keys) == 8 and keys[-1] == keys[-2]
    assert len(set(keys)) == store.usage("agent") == store.org_usage("default")["agent"] == 7
    assert sum(row["calls"] for row in store.usage_ledger()) == 7
    assert store.verify()["ok"]


@pytest.mark.parametrize("waits", [False, True])
def test_a_second_tenant_and_a_measured_run_never_use_the_first_tenants_probe(
    store: AuditStore, tmp_path: Path, tick: Time, waits: bool
) -> None:
    table = Watched()
    calls: list[str] = []

    def fake(request: httpx.Request) -> httpx.Response:
        calls.append(tenancy.current() or tenancy.DEFAULT_ORG)
        if len(calls) <= 6:
            return httpx.Response(200, stream=Body(tick, 1))
        return httpx.Response(200, json=answer())

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        engine = backed(
            configured(tmp_path), store, None, client, lambda _: Connection(AGENT_URL), table
        )
        with tenancy.acting_for("first"):
            for _ in range(3):
                engine(REFILL)
        with tenancy.acting_for("second"):
            assert engine(REFILL).usage["agent"].calls == 2
        assert not table.events
        with tenancy.acting_for("first"):
            tick.wait(10)
            before = list(table.ids)
            with measuring(waits=waits):
                assert engine(REFILL).usage["agent"].calls == 2
            assert table.ids == before
            assert engine(REFILL).usage["agent"].calls == 1
        assert table.events == {"probe": 1, "close": 1}
    assert calls == ["first"] * 6 + ["second"] * 2 + ["first"] * 3
    assert store.org_usage("first")["agent"] == 9
    assert store.org_usage("second")["agent"] == 2 and store.verify()["ok"]


@pytest.mark.parametrize("failure", ["pool", "malformed"])
def test_an_inconclusive_metered_probe_needs_another_cooldown(
    store: AuditStore, tmp_path: Path, tick: Time, pool: Dispatcher | None, failure: str
) -> None:
    table = Watched()
    calls: list[str] = []

    def fake(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["idempotency-key"])
        if len(calls) <= 6:
            return httpx.Response(200, stream=Body(tick, 1))
        if len(calls) == 7:
            if failure == "pool":
                raise httpx.PoolTimeout("synthetic checkout", request=request)
            return httpx.Response(200, json={"answers": {}})
        return httpx.Response(200, json=answer())

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        engine = backed(
            configured(tmp_path), store, pool, client, lambda _: Connection(AGENT_URL), table
        )
        for _ in range(3):
            engine(REFILL)
        tick.wait(10)
        result = engine(REFILL)
        assert table.events == {"probe": 1, "reopen": 1}
        assert result.usage == {"agent": Metered(calls=1)} and not result.answers
        tick.wait(9.99)
        assert not engine(REFILL).usage
        assert table.events == {"refused": 1} and len(calls) == 7
        # A direct, unconfigured engine cannot see this app's table.
        plain = backed(engine.agent, store, pool, client, lambda _: Connection(AGENT_URL), None)
        assert plain(REFILL).usage["agent"].calls == 2
        tick.wait(0.02)
        assert engine(REFILL).usage["agent"].calls == 1
        assert table.events == {"probe": 1, "close": 1}
    assert len(set(calls)) == len(calls) == store.usage("agent") == 10
    assert store.org_usage("default")["agent"] == 10
    assert sum(row["calls"] for row in store.usage_ledger()) == 10
    assert store.verify()["ok"]


@pytest.mark.parametrize("other", ["early", "invalid", "overloaded", "pool", "valid"])
def test_a_mixed_decision_is_neutral_unless_a_draw_succeeds(
    tmp_path: Path, tick: Time, other: str
) -> None:
    """Only all-full timeouts count. A validated reply also forgets earlier failures."""
    table = Watched()
    calls: list[httpx.URL] = []

    def fake(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        if len(calls) == 6:
            if other == "early":
                return httpx.Response(200, stream=Body(tick, 0.1))
            if other == "invalid":
                return httpx.Response(200, json={"answers": {}})
            if other == "overloaded":
                tick.wait(1)
                return httpx.Response(529, headers={"Retry-After": "100"})
            if other == "pool":
                raise httpx.PoolTimeout("synthetic")
            return httpx.Response(200, json=answer())
        return httpx.Response(200, stream=Body(tick, 1))

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        engine = Decision(
            configured(tmp_path), _circuits=table, connection_source=lambda _: Connection(AGENT_URL)
        )
        [leaf] = engine.agent_providers()
        leaf._client = client
        for _ in range(5 if other == "valid" else 3):
            assert engine(REFILL).usage["agent"].calls == 2
            assert not table.events
        assert engine(REFILL).usage["agent"].calls == 2
        assert table.events == {"open": 1}
        assert not engine(REFILL).usage
        assert table.events == {"refused": 1}
        assert len(calls) == (12 if other == "valid" else 8)


def test_a_probe_after_a_count_that_spent_the_deadline_can_try_again_immediately(
    tmp_path: Path,
    tick: Time,
    store: AuditStore,
) -> None:
    table = Watched()
    sent = []

    def fake(request: httpx.Request) -> httpx.Response:
        sent.append(request.url)
        if len(sent) <= 6:
            return httpx.Response(200, stream=Body(tick, 1))
        return httpx.Response(200, json=answer())

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        engine = backed(
            configured(tmp_path), store, None, client, lambda _: Connection(AGENT_URL), table
        )
        for _ in range(3):
            engine(REFILL)
        tick.wait(10)
        assert engine.budget is not None
        engine.budget.org_limits["agent"] = 7
        engine.budget.on_quota_reached = lambda *_: tick.wait(2)
        engine.deadline_s = 2
        stopped = engine(REFILL)
        assert not stopped.usage and len(sent) == 6
        assert table.events == {"probe": 1} and store.usage("agent") == 7
        engine.budget.org_limits["agent"] = 20
        assert engine(REFILL).usage["agent"].calls == 1
        assert table.events == {"probe": 1, "close": 1}
        assert len(sent) == 7 and store.usage("agent") == 8
        assert sum(row["calls"] for row in store.usage_ledger()) == 7


def test_helper_holds_the_only_probe_until_the_coordinator_has_validated_it(
    tmp_path: Path,
    tick: Time,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While a valid response waits in parsing, a concurrent decision still sees a probe."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from mendari.providers.agent import AgentProvider
    from mendari.providers.base import ProviderOutput

    table = CircuitTable()
    pool = Dispatcher(1, status_org=None)
    sent: list[int] = []
    parsing, release = threading.Event(), threading.Event()
    old = AgentProvider._finish

    def hold(leaf: AgentProvider, raw: Any) -> ProviderOutput:
        assert threading.get_ident() != sent[-1]
        parsing.set()
        assert release.wait(5)
        return old(leaf, raw)

    def fake(request: httpx.Request) -> httpx.Response:
        sent.append(threading.get_ident())
        if len(sent) <= 6:
            return httpx.Response(200, stream=Body(tick, 1))
        return httpx.Response(200, json=answer())

    try:
        with (
            httpx.Client(transport=httpx.MockTransport(fake)) as client,
            ThreadPoolExecutor(1) as other,
        ):
            engine = Decision(
                configured(tmp_path),
                _draws=pool,
                _circuits=table,
                connection_source=lambda _: Connection(AGENT_URL),
            )
            [leaf] = engine.agent_providers()
            leaf._client = client
            for _ in range(3):
                engine(REFILL)
            tick.wait(10)
            with monkeypatch.context() as patch:
                patch.setattr(AgentProvider, "_finish", hold)
                pending = other.submit(engine, REFILL)
                try:
                    assert parsing.wait(5)
                    denied = engine(REFILL)
                    assert set(denied.errors.values()) == {"provider_unavailable"}
                    assert not denied.usage and len(sent) == 7
                finally:
                    release.set()
                assert pending.result(timeout=5).usage["agent"].calls == 1
            assert engine(REFILL).usage["agent"].calls == 2
    finally:
        pool.close()


def test_llm_uses_the_endpoint_of_its_credential_and_the_model_requested_on_the_wire(
    triage_agent: Agent,
    tick: Time,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = Watched()
    sent: list[tuple[str, str]] = []
    original = LlmProvider._token
    one, two = "https://model-one.invalid/v1", "https://model-two.invalid/v1"

    def switched(provider: LlmProvider) -> str | None:
        # Changing configuration after resolution cannot retarget this send or its observation.
        monkeypatch.setenv("LLM_BASE_URL", two)
        return original(provider)

    def fake(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        sent.append((str(request.url), model))
        if len(sent) <= 3:
            return httpx.Response(200, stream=Body(tick, 1))
        return reply(request)

    gateway(monkeypatch, fake)
    monkeypatch.setenv("LLM_API_KEY", "synthetic")
    monkeypatch.setattr(LlmProvider, "_token", switched)
    engine = Decision(triage_agent, providers={"router": "llm"}, _circuits=table)
    leaf = engine.providers["router"]
    assert isinstance(leaf, LlmProvider)
    leaf.settings = leaf.settings.model_copy(update={"timeout_ms": 1000})
    leaf.model = "ask-1"
    for _ in range(3):
        monkeypatch.setenv("LLM_BASE_URL", one)
        assert engine(REFILL).usage["llm"].calls == 1
    assert table.events == {"open": 1}
    assert engine(REFILL).usage["llm"].calls == 1  # new origin
    monkeypatch.setenv("LLM_BASE_URL", one)
    body = leaf.request_body
    with monkeypatch.context() as override:
        # A compatible request-body override changes the requested alias, even when
        # the model seen before the credential lookup is unchanged.
        override.setattr(leaf, "request_body", lambda q, s: {**body(q, s), "model": "ask-2"})
        assert engine(REFILL).usage["llm"].calls == 1
    leaf.settings = leaf.settings.model_copy(update={"timeout_ms": 2000})
    monkeypatch.setenv("LLM_BASE_URL", one)
    assert engine(REFILL).usage["llm"].calls == 1  # a different attempt budget
    leaf.settings = leaf.settings.model_copy(update={"timeout_ms": 1000})
    monkeypatch.setenv("LLM_BASE_URL", one + "/changed-path")
    monkeypatch.setenv("LLM_API_KEY", "rotated")
    assert not engine(REFILL).usage and table.events == {"refused": 1}
    assert sent == [
        *[(one + "/chat/completions", "ask-1")] * 3,
        (two + "/chat/completions", "ask-1"),
        (one + "/chat/completions", "ask-2"),
        (one + "/chat/completions", "ask-1"),
    ]


@pytest.mark.parametrize("replacement", ["timeout", "provider_unavailable", "fallback"])
def test_a_replaced_failure_above_the_transport_is_inconclusive(
    tmp_path: Path,
    tick: Time,
    monkeypatch: pytest.MonkeyPatch,
    replacement: str,
) -> None:
    from mendari.errors import ProviderError
    from mendari.providers import agent

    original = agent.post_json
    table = Watched()

    def replaced(*args: Any, **kwargs: Any) -> Any:
        try:
            return original(*args, **kwargs)
        except ProviderError as error:
            assert error.code == "timeout"
            if replacement == "fallback":
                return answer()
            raise ProviderError(
                "timeout" if replacement == "timeout" else "provider_unavailable"
            ) from None

    monkeypatch.setattr(agent, "post_json", replaced)
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=Body(tick, 1)))
    ) as client:
        engine = Decision(
            configured(tmp_path), _circuits=table, connection_source=lambda _: Connection(AGENT_URL)
        )
        [leaf] = engine.agent_providers()
        leaf._client = client
        for _ in range(4):
            result = engine(REFILL)
            assert result.usage["agent"].calls == 2 and not table.events
            assert set(result.errors.values()) == (
                set() if replacement == "fallback" else {replacement}
            )


def test_one_resolved_service_across_slots_has_one_streak_and_one_probe(
    triage_agent: Agent,
    tick: Time,
) -> None:
    from tests.conftest import CALM_ANSWERS

    table = Watched()
    calls: list[str] = []

    def fake(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body["slot"])
        if len(calls) == 6 or len(calls) > 12:
            answers = {q["key"]: CALM_ANSWERS[q["key"]] for q in body["questions"]}
            return httpx.Response(200, json={"answers": answers})
        return httpx.Response(200, stream=Body(tick, 1))

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        engine = Decision(
            triage_agent,
            providers={"router": "agent", "screen": "agent"},
            connection_source=lambda _: Connection(AGENT_URL),
            _circuits=table,
        )
        for leaf in engine.agent_providers():
            leaf.settings = leaf.settings.model_copy(
                update={"timeout_seconds": 1, "service_id": "one"}
            )
            leaf._client = client
        for _ in range(5):
            assert engine(REFILL).usage["agent"].calls == 2
            assert not table.events
        assert engine(REFILL).usage["agent"].calls == 2
        assert table.events == {"open": 1} and len(table) == 1
        assert not engine(REFILL).usage and table.events == {"refused": 1}
        tick.wait(10)
        probe = engine(REFILL)
        assert probe.answers and probe.errors and probe.usage["agent"].calls == 1
        assert table.events == {"probe": 1, "close": 1}
        assert calls == ["router", "screen"] * 6 + ["router"]


@pytest.mark.parametrize("url", ["https://agent.test:bad/service", "https://agent.test:70000/v1"])
def test_an_unusable_endpoint_neither_charges_nor_observes(
    tmp_path: Path, store: AuditStore, url: str
) -> None:
    table = Watched()
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("invalid address"))
    ) as client:
        engine = backed(configured(tmp_path), store, None, client, lambda _: Connection(url), table)
        result = engine(REFILL)
    assert set(result.errors.values()) == {"invalid_endpoint"}
    assert not result.usage and not table.events
    assert len(table) == store.usage("agent") == 0
