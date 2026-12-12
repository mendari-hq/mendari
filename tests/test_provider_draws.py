# SPDX-License-Identifier: Apache-2.0
"""Bounded overlap inside one live repeat. Only the synthetic transport can change order."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import AuditStore, CallBudget, Decision, load_agent, settings
from mendari.core import patterns, tenancy
from mendari.errors import MendariError, ProviderError
from mendari.providers import deadline, upstream
from mendari.providers.agent import ENDPOINT_ENV
from mendari.providers.base import METER, Metered, measuring
from mendari.server.capacity import most_calls
from tests.support.confidence_agents import (
    AGENT_URL,
    REFILL,
    answer,
    live_member,
    scaffold,
    variant,
)
from tests.test_provider_accounting import checked, reply
from tests.test_provider_settlement import ledger
from tests.test_usage_ledger import gateway


@pytest.fixture
def pool() -> Iterator[Any]:
    from mendari.providers.draws import Dispatcher

    workers = Dispatcher(1, status_org="status")
    try:
        yield workers
    finally:
        workers.close()


def subject(
    folder: Path,
    runs: int,
    *,
    canned: bool = False,
    check: bool = False,
) -> Path:
    def edit(manifest: dict[str, Any]) -> None:
        if check:
            members = {name: live_member(manifest, repeat=runs) for name in ("first", "second")}
            reader = manifest["providers"]["reader"]
            reader["variants"]["checked"] = {"type": "check", "members": members}
            reader["use"] = "checked"
        else:
            chosen = variant(manifest)
            chosen["repeat"] = runs
            if not canned:
                del chosen["mock_file"]

    return scaffold(folder, edit=edit)


def fake(monkeypatch: pytest.MonkeyPatch, ask: Callable[[str], Any]) -> None:
    def post(client: object, url: str, body: dict[str, Any], **kwargs: Any) -> Any:
        assert url == AGENT_URL
        return ask(kwargs["headers"]["idempotency-key"])

    monkeypatch.setenv(ENDPOINT_ENV, AGENT_URL)
    monkeypatch.setattr("mendari.providers.agent.post_json", post)


def key(run: int, purpose: str = "answer") -> str:
    return upstream.derive("test-case", "reader", purpose, run, 0)


def test_draw_width_is_opt_in_and_bounds_the_entire_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert settings.provider_draw_width() == 1
    assert most_calls(32, 40) == most_calls(32, 40, 1) == 228
    for width in ("", "1", "2"):
        monkeypatch.setenv("MENDARI_PROVIDER_DRAW_WIDTH", width)
        assert settings.provider_draw_width() == int(width or "1")
    for wrong in ("0", "3", "1.5", "-1", "on"):
        monkeypatch.setenv("MENDARI_PROVIDER_DRAW_WIDTH", wrong)
        with pytest.raises(MendariError, match="MENDARI_PROVIDER_DRAW_WIDTH"):
            settings.provider_draw_width()
    assert most_calls(32, 40, 2) == 232
    assert most_calls(0, 40, 2) == most_calls(0, 40) == 320


@pytest.mark.parametrize("runs", range(2, 6))
@pytest.mark.parametrize("check", [False, True])
def test_reverse_finishes_keep_first_draw_ties_and_checkers_wait(
    pool: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runs: int, check: bool
) -> None:
    coordinator = threading.get_ident()
    keys = [key(i, side) for side in ("answer", "check")[: 1 + int(check)] for i in range(runs)]
    seen: list[str] = []
    sent = {k: threading.Event() for k in keys}
    done = {k: threading.Event() for k in keys}
    meters = []

    def ask(k: str) -> dict[str, Any]:
        i = keys.index(k)
        run = i % runs
        if i >= runs:
            assert all(done[primary].is_set() for primary in keys[:runs])
        assert tenancy.current() == "clinic"
        assert deadline.remaining() is not None
        assert METER.get() is not None
        meters.append(METER.get())
        helper = run % 2 == 0 and run + 1 < runs
        assert (threading.get_ident() != coordinator) == helper
        assert patterns.budget_active() == (not helper)
        assert not sent[k].is_set()
        sent[k].set()
        if helper:
            assert done[keys[i + 1]].wait(3)
        if run % 2:
            assert sent[keys[i - 1]].wait(3)
        seen.append(k)
        done[k].set()
        return answer("appointment" if run % 2 else "refill", cost=0.001)

    fake(monkeypatch, ask)
    agent = load_agent(subject(tmp_path, runs, check=check))
    with tenancy.acting_for("clinic"), upstream.scoped("test-case"), patterns.time_budget(5):
        result = Decision(agent, deadline_s=10, _draws=pool)(REFILL)
    assert result.answers["request"].label == "refill"
    assert result.signals.caps
    assert len(seen) == len(set(seen)) == len(keys)
    assert len(set(meters)) == len(keys)
    assert METER.get() is None and not patterns.budget_active()
    for i in range(0, runs - 1, 2):
        assert seen.index(keys[i + 1]) < seen.index(keys[i])
    assert result.cost_usd == sum([0.001] * runs) * (1 + int(check))
    assert result.input_tokens == len(keys) * 10


@pytest.mark.parametrize("limit", [1, 2, 3, 4, 5])
def test_draw_admission_in_run_order_and_no_speculative_checker(
    pool: Any, tmp_path: Path, store: AuditStore, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    calls: list[str] = []
    coordinator = threading.get_ident()
    original = upstream.upstream_key

    def allocate(slot: str) -> str:
        assert threading.get_ident() == coordinator
        calls.append(original(slot))
        return calls[-1]

    monkeypatch.setattr("mendari.providers.agent.upstream_key", allocate)
    fake(monkeypatch, lambda _: answer())
    agent = load_agent(subject(tmp_path, 3, check=True))
    budget = CallBudget(store, {"agent": 6}, org_limits={"agent": limit})
    with upstream.scoped("test-case"):
        result = Decision(agent, budget=budget, store=store, _draws=pool)(REFILL)
    assert calls == [key(i, s) for s in ("answer", "check") for i in range(3)][:limit]
    assert store.usage("agent") == store.org_usage("default")["agent"] == limit
    assert result.usage["agent"].calls == limit
    assert result.signals.caps
    checked(
        store,
        result,
        sum([0.001] * min(3, limit)) + sum([0.001] * (limit - 3)),
        10 * limit,
        5 * limit,
    )


def test_all_failed_primary_draws_keep_the_first_error_and_never_ask_the_checker(
    pool: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def fail(k: str) -> None:
        seen.append(k)
        raise ProviderError("timeout" if k == key(0) else "invalid_response", "synthetic")

    fake(monkeypatch, fail)
    with upstream.scoped("test-case"):
        result = Decision(load_agent(subject(tmp_path, 2, check=True)), _draws=pool)(REFILL)
    assert set(seen) == {key(0), key(1)}
    assert set(result.errors.values()) == {"timeout"}
    assert result.cost_usd is None


@pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError])
@pytest.mark.parametrize("side", [0, 1])
def test_unexpected_exit_still_drains_and_prices_the_other_reply(
    pool: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    store: AuditStore,
    failure: type[BaseException],
    side: int,
) -> None:
    sent = threading.Barrier(2)
    finished = threading.Event()

    def ask(k: str) -> dict[str, Any]:
        sent.wait(3)
        if k == key(side):
            raise failure("stop")
        finished.set()
        return answer()

    fake(monkeypatch, ask)
    agent = load_agent(subject(tmp_path, 4))
    with upstream.scoped("test-case"), pytest.raises(failure, match="stop"):
        Decision(agent, store=store, _draws=pool)(REFILL)
    assert finished.is_set() and METER.get() is None
    assert ledger(store) == {"agent": Metered(2, 1, 10, 5)}
    assert store.verify()["ok"]


@pytest.mark.parametrize("mode", ["none", "shadow", "status", "canned", "measuring", "evaluation"])
def test_calls_outside_live_repeat_never_touch_a_helper(
    pool: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    active = []
    coordinator = threading.get_ident()

    def ask(k: str) -> dict[str, Any]:
        assert threading.get_ident() == coordinator
        active.append(k)
        return answer()

    fake(monkeypatch, ask)
    agent = load_agent(subject(tmp_path, 2, canned=mode == "canned"))
    engine = Decision(agent, _draws=None if mode == "none" else pool)
    with (
        tenancy.acting_for("status" if mode == "status" else "clinic"),
        upstream.scoped("test-case"),
        measuring(waits=mode == "evaluation")
        if mode in {"evaluation", "measuring"}
        else nullcontext(),
    ):
        engine.decide(REFILL, shadow=mode == "shadow")
    assert active == [key(0), key(1)]


def test_llm_repeat_overlaps_without_losing_the_first_priced_invalid_draw(
    pool: Any, store: AuditStore, agent_copy: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def repeat(manifest: dict[str, Any]) -> None:
        manifest["providers"]["router"]["variants"]["llm"]["repeat"] = 2

    both = threading.Barrier(2)
    caller = threading.get_ident()

    def respond(request: httpx.Request) -> httpx.Response:
        both.wait(3)
        return reply(request) if caller == threading.get_ident() else reply(request, "destination")

    gateway(monkeypatch, respond)
    agent = load_agent(agent_copy(manifest=repeat))
    result = Decision(agent, providers={"router": "llm"}, store=store, _draws=pool)(REFILL)
    assert result.usage == {"llm": Metered(2, 2, 20, 10, 0.002)}
    assert result.signals.caps
    checked(store, result, 0.002, 20, 10)
