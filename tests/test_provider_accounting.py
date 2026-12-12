# SPDX-License-Identifier: Apache-2.0
"""A decision pays for calls even when it cannot use their answers (ADR-0032).

Exercise the real parser, reducers, budget, record and usage ledger. Only the services
are synthetic. A measured run still reports the usage of the answers it used.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import Agent, AuditStore, CallBudget, Decision, load_agent
from mendari.core.decision import DecisionResult
from mendari.evals.harness import declared_dataset, evaluation
from mendari.evals.ledger import Ledger
from mendari.evals.result import result_from_ledger, result_sha256
from mendari.providers.agent import ENDPOINT_ENV
from mendari.providers.base import Metered, ProviderOutput, measuring
from mendari.providers.rules import RulesProvider
from tests.support.confidence_agents import REFILL, answer, live_member, scaffold, serve
from tests.test_llm import completion
from tests.test_usage_ledger import LLM, even, gateway

Copy = Callable[..., Path]
SCREEN = {"urgency": "no", "abusive": "no"}


def reply(request: httpx.Request, *invalid: str, price: float | None = 0.001) -> httpx.Response:
    """The envelope and usage are valid even when a distribution does not sum to one."""
    values = even(request)
    for key in invalid:
        values[key] = dict.fromkeys(values[key], 0.0)
    usage = {"prompt_tokens": 10, "completion_tokens": 5, "cost": price}
    return httpx.Response(200, json=completion(values, usage=usage))


def checked(
    store: AuditStore, result: DecisionResult, cost: float | None, tokens_in: int, tokens_out: int
) -> None:
    """The return value, stored column and chained record all say the same thing."""
    kept = store.get(result.id)
    assert kept is not None
    assert result.cost_usd == kept["cost_usd"] == kept["record"]["cost_usd"] == cost
    assert (result.input_tokens, result.output_tokens) == (tokens_in, tokens_out)
    assert kept["record"]["usage"] == {"input_tokens": tokens_in, "output_tokens": tokens_out}
    assert store.verify(notes=True)["ok"]
    rows = store.usage_ledger()
    assert len(rows) == len(result.usage)
    for row in rows:
        used = result.usage[row["provider_type"]]
        assert row["purpose"] == "decision"
        assert (row["calls"], row["priced_calls"]) == (used.calls, used.priced)
        assert (row["input_tokens"], row["output_tokens"]) == (
            used.input_tokens,
            used.output_tokens,
        )
        assert row["cost_usd"] == (used.cost_usd if used.calls == used.priced else None)


@pytest.mark.parametrize("invalid", [1, 3])
@pytest.mark.parametrize("priced", [True, False])
def test_priced_and_unpriced_bad_repeats_keep_the_tokens_of_every_reply(
    store: AuditStore, agent_copy: Copy, monkeypatch: pytest.MonkeyPatch, invalid: int, priced: bool
) -> None:
    def repeat(manifest: dict[str, Any]) -> None:
        manifest["providers"]["router"]["variants"]["llm"]["repeat"] = 3

    replies = iter(range(3))

    def respond(request: httpx.Request) -> httpx.Response:
        draw = next(replies)
        if draw < invalid:
            return reply(request, "destination", price=0.001 if priced else None)
        return reply(request)

    gateway(monkeypatch, respond)
    budget = CallBudget(store, {"llm": 3}, org_limits={"llm": 3})
    agent = load_agent(agent_copy(manifest=repeat))
    result = Decision(agent, providers={"router": "llm"}, store=store, budget=budget)(REFILL)
    assert store.usage("llm") == store.org_usage("default")["llm"] == 3
    prices = 3 if priced else 3 - invalid
    assert result.usage == {"llm": Metered(3, prices, 30, 15, prices * 0.001)}
    if invalid == 3:
        assert result.errors == {"destination": "invalid_response"}
        assert "destination" not in result.answers and not result.signals.checked
    else:
        assert not result.errors and result.signals.checked[0].extra_calls == 2
    checked(store, result, 0.003 if priced else None, 30, 15)


@pytest.mark.parametrize("first", ["missing", "rules"])
def test_a_batch_has_one_charge_even_when_the_only_valid_share_is_never_read(
    store: AuditStore, agent_copy: Copy, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    def share(manifest: dict[str, Any]) -> None:
        variants = manifest["providers"]["screen"]["variants"]
        primary = {"type": "agent"} if first == "missing" else variants["rules"]
        variants["checked"]["members"] = {"primary": primary, "second": variants["llm"]}

    asked = []

    def respond(request: httpx.Request) -> httpx.Response:
        asked.append(set(even(request)))
        return reply(request, "destination")

    gateway(monkeypatch, respond)
    subject = Decision(
        load_agent(agent_copy(manifest=share)),
        providers={"router": "llm", "screen": "checked"},
        store=store,
    )
    result = subject(REFILL)
    assert asked == [{"destination", "urgency", "abusive"}]
    assert result.usage == {"llm": Metered(1, 1, 10, 5, 0.001)}
    assert result.errors["destination"] == "invalid_response"
    if first == "missing":
        assert not result.answers and not result.signals.checked
        assert all(result.errors[key] == "not_configured" for key in SCREEN)
    else:
        assert set(result.answers) == set(SCREEN) and result.signals.checked
    checked(store, result, 0.001, 10, 5)


def agent_reply(labels: Mapping[str, str], price: float) -> dict[str, Any]:
    return {
        "answers": {key: {"value": label, "confidence": 0.97} for key, label in labels.items()},
        "usage": {"input_tokens": 7, "output_tokens": 3, "cost_usd": price},
    }


def test_a_cached_batch_share_keeps_its_original_float_grouping(
    store: AuditStore, agent_copy: Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first checker sends, but only the second checker's share is valid."""

    def checks(manifest: dict[str, Any]) -> None:
        for slot in manifest["providers"].values():
            variants = slot["variants"]
            members = {"primary": variants["agent"], "second": variants["llm"]}
            variants["checked"] = {"type": "check", "members": members}

    gateway(monkeypatch, lambda request: reply(request, "destination", price=0.3))
    serve(monkeypatch, [agent_reply({"destination": "pharmacy"}, 0.1), agent_reply(SCREEN, 0.2)])
    result = Decision(
        load_agent(agent_copy(manifest=checks)),
        providers={"router": "checked", "screen": "checked"},
        store=store,
    )(REFILL)
    assert result.errors == {"destination": "second:invalid_response"}
    assert result.usage["agent"].calls == 2 and result.usage["llm"].calls == 1
    assert 0.1 + (0.2 + 0.3) != (0.1 + 0.3) + 0.2
    checked(store, result, 0.1 + (0.2 + 0.3), 24, 11)


def test_repeating_then_falling_back_keeps_both_remote_and_canned_usage(
    store: AuditStore, agent_copy: Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = agent_copy()
    canned = {"default": agent_reply(SCREEN, 0.25)}
    (root / "fixtures" / "screen.json").write_text(json.dumps(canned), encoding="utf-8")

    def disconnect(body: dict[str, Any]) -> Any:
        monkeypatch.delenv(ENDPOINT_ENV)
        return agent_reply({**SCREEN, "urgency": "yes"}, 0.125)

    calls = serve(monkeypatch, disconnect)
    subject = Decision(load_agent(root), providers={"screen": "repeated"}, store=store)
    result = subject(REFILL)
    assert len(calls) == 1 and result.answers["urgency"].label == "no"
    assert result.signals.checked[0].canned and result.signals.checked[0].extra_calls == 1
    assert result.usage == {"agent": Metered(1, 1, 7, 3, 0.125)}
    checked(store, result, 0.375, 14, 6)
    offline = subject(REFILL)
    assert not offline.usage
    assert (offline.cost_usd, offline.input_tokens, offline.output_tokens) == (0.25, 7, 3)
    assert len(calls) == 1 and store.usage_ledger()[0]["calls"] == 1


def test_a_failed_checker_counts_its_usage_alongside_local_usage(
    store: AuditStore, agent_copy: Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    def check(manifest: dict[str, Any]) -> None:
        variants = manifest["providers"]["screen"]["variants"]
        variants["checked"]["members"] = {"local": variants["rules"], "other": variants["llm"]}

    original = RulesProvider.answer

    def local(self: RulesProvider, inputs: Mapping[str, Any]) -> ProviderOutput:
        return replace(original(self, inputs), cost_usd=0.25, input_tokens=4, output_tokens=2)

    monkeypatch.setattr(RulesProvider, "answer", local)
    gateway(monkeypatch, lambda request: reply(request, "urgency", price=0.125))
    agent = load_agent(agent_copy(manifest=check))
    result = Decision(agent, providers={"screen": "checked"}, store=store)(REFILL)
    assert result.errors == dict.fromkeys(SCREEN, "other:invalid_response")
    assert result.usage == {"llm": Metered(1, 1, 10, 5, 0.125)}
    checked(store, result, 0.625, 18, 9)


def test_repeat_then_check_and_meter_keep_their_distinct_float_groupings(
    tmp_path: Path, store: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def checks(manifest: dict[str, Any]) -> None:
        reader = manifest["providers"]["reader"]
        members = {name: live_member(manifest, repeat=5) for name in ("first", "second")}
        reader["variants"]["checked"] = {"type": "check", "members": members}
        reader["use"] = "checked"

    calls = serve(monkeypatch, [answer()])
    result = Decision(load_agent(scaffold(tmp_path, edit=checks)), store=store)(REFILL)
    assert len(calls) == 10
    assert result.usage == {"agent": Metered(10, 10, 100, 50, 0.010000000000000002)}
    checked(store, result, 0.01, 100, 50)


def test_unusable_answers_in_a_run_keep_the_original_ledger_and_result(
    triage_agent: Agent, store: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway(monkeypatch, lambda request: reply(request, "destination", "urgency"))
    subject = Decision(triage_agent, providers=LLM)
    dataset = declared_dataset(triage_agent, "test").head(8)
    serial = evaluation(subject, dataset)
    concurrent = evaluation(subject, dataset, workers=8)
    assert concurrent.usage == serial.usage == {"llm": Metered(8, 8, 80, 40, 0.008)}
    original = Ledger(serial.ledger.header, [dict(c, u=[0.0, 0, 0]) for c in serial.ledger.cases])
    assert concurrent.ledger.dumps() == serial.ledger.dumps() == original.dumps()
    expected = result_sha256(result_from_ledger(original))
    assert concurrent.report["result_sha256"] == serial.report["result_sha256"] == expected
    with measuring(waits=False):
        measured = subject(REFILL)
    budget = CallBudget(store, {"llm": 1}).for_evaluation()
    budgeted = Decision(triage_agent, providers=LLM, budget=budget)(REFILL)
    for case in (measured, budgeted):
        assert (case.cost_usd, case.input_tokens, case.output_tokens) == (0.0, 0, 0)
        assert case.usage == {"llm": Metered(1, 1, 10, 5, 0.001)}
    # The same Decision outside a run sees the actual usage, even without a store.
    live = subject(REFILL)
    assert (live.cost_usd, live.input_tokens, live.output_tokens) == (0.001, 10, 5)
