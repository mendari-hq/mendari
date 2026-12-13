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
from mendari.providers.draws import Dispatcher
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
def pool() -> Iterator[Dispatcher]:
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
    pool: Dispatcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runs: int, check: bool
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
    pool: Dispatcher, tmp_path: Path, store: AuditStore, monkeypatch: pytest.MonkeyPatch, limit: int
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
    if limit == 3:
        # Complete agreement in the primary. The checker failed as a whole.
        assert set(result.errors) == {"request", "urgent_symptoms"}
        assert not result.signals.caps
    else:
        assert result.signals.caps
    assert result.outcome.value != "AUTO"
    checked(
        store,
        result,
        sum([0.001] * min(3, limit)) + sum([0.001] * (limit - 3)),
        10 * limit,
        5 * limit,
    )


def test_all_failed_primary_draws_keep_the_first_error_and_never_ask_the_checker(
    pool: Dispatcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
    pool: Dispatcher,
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
    pool: Dispatcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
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
    pool: Dispatcher,
    store: AuditStore,
    agent_copy: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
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


@pytest.mark.parametrize("width", ["1", "2"])
def test_the_setting_reaches_only_served_decisions_and_drains_on_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, width: str
) -> None:
    from fastapi.testclient import TestClient

    from mendari.server.app import create_app

    root = subject(tmp_path, 2)
    started: list[threading.Thread] = []
    together = threading.Barrier(2)

    def ask(k: str) -> dict[str, Any]:
        started.append(threading.current_thread())
        if width == "2":
            together.wait(5)
        return answer()

    monkeypatch.setenv("MENDARI_PROVIDER_DRAW_WIDTH", width)
    fake(monkeypatch, ask)
    app = create_app(db_path=tmp_path / "served.db", agents_paths=[root.parent])
    with TestClient(app) as client:
        response = client.post("/api/agents/clinic/agent/decide", json=REFILL)
        assert response.status_code == 200
        assert len(started) == 2 and len(set(started)) == int(width)
        assert app.state.model_work.held() == 0
    assert not any(t.is_alive() for t in started if t.name.startswith("mendari-repeat"))
    started.clear()
    monkeypatch.setenv("MENDARI_PROVIDER_DRAW_WIDTH", "2")
    width = "1"
    Decision(load_agent(root))(REFILL)
    assert started == [threading.current_thread()] * 2


def test_evaluation_budget_without_a_run_cannot_enter_dispatch(
    pool: Dispatcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: Any) -> None:
        raise AssertionError("a measured call reached the serving pool")

    monkeypatch.setattr(pool, "pair", refuse)
    fake(monkeypatch, lambda _: answer())
    with AuditStore(":memory:") as db:
        budget = CallBudget(db, {"agent": 2}, org_limits={"eval_agent": 2}, evaluation=True)
        result = Decision(load_agent(subject(tmp_path, 2)), _draws=pool, budget=budget)(REFILL)
        assert result.usage["agent"].calls == db.org_usage("default")["eval_agent"] == 2


def test_an_occupied_pool_keeps_the_other_decision_serial_without_queueing(
    pool: Dispatcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    started = threading.Event()
    release = threading.Event()
    other: list[str] = []
    caller = threading.get_ident()

    def ask(k: str) -> dict[str, Any]:
        if k == key(0):
            started.set()
            assert release.wait(5)
        elif threading.get_ident() == caller:
            other.append(k)
        return answer()

    fake(monkeypatch, ask)
    engine = Decision(load_agent(subject(tmp_path, 2)), _draws=pool)

    def work() -> None:
        with upstream.scoped("test-case"):
            engine(REFILL)

    with ThreadPoolExecutor(max_workers=1) as coordinator:
        held = coordinator.submit(work)
        try:
            assert started.wait(5)
            with upstream.scoped("other"):
                engine(REFILL)
            assert other == [upstream.derive("other", "reader", "answer", i, 0) for i in range(2)]
            assert not held.done()
        finally:
            release.set()
        held.result(timeout=6)


@pytest.mark.parametrize("mode", ["late", "queued", "started"])
def test_ambiguous_submission_never_sends_twice_and_always_settles(
    pool: Dispatcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    late: list[Callable[[], Any]] = []
    called: list[str] = []
    submit = pool._workers.submit
    entered = threading.Event()
    flushed = threading.Event()

    def asked(k: str) -> dict[str, Any]:
        called.append(k)
        entered.set()
        if mode == "started":
            assert flushed.wait(4)
        return answer()

    def uncertain(fn: Callable[..., Any], *args: Any) -> None:
        if mode == "started":
            submit(fn, *args)
            assert entered.wait(4)
            flushed.set()
        elif mode == "queued":
            late.append(lambda: fn(*args))
        raise RuntimeError("submission failed")

    fake(monkeypatch, asked)
    monkeypatch.setattr(pool._workers, "submit", uncertain)
    with AuditStore(":memory:") as db, upstream.scoped("test-case"):
        with pytest.raises(RuntimeError, match="submission failed"):
            Decision(load_agent(subject(tmp_path, 3)), store=db, _draws=pool)(REFILL)
        for pending in late:
            pending()
        if mode == "started":
            assert called == [key(0)]
            assert ledger(db) == {"agent": Metered(1, 1, 10, 5, 0.001)}
        else:
            assert not called and not ledger(db)
        assert pool._free.acquire(blocking=False)
        pool._free.release()


def test_latest_deadline_blocks_a_queued_draw_after_admission(
    pool: Dispatcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import Future
    from datetime import UTC, datetime

    from mendari.core import clock

    queued: list[Callable[[], None]] = []
    now = [0.0]
    sends = []

    def delay(fn: Callable[..., None], *args: Any) -> Future[None]:
        queued.append(lambda: fn(*args))
        return Future()

    def ask(k: str) -> dict[str, Any]:
        sends.append(k)
        now[0] += 2
        return answer()

    fake(monkeypatch, ask)
    monkeypatch.setattr(pool._workers, "submit", delay)
    with (
        AuditStore(":memory:") as store,
        upstream.scoped("test-case"),
        clock.override(utc=lambda: datetime(2026, 2, 4, tzinfo=UTC), monotonic=lambda: now[0]),
    ):
        budget = CallBudget(store, {"agent": 3})
        result = Decision(
            load_agent(subject(tmp_path, 3)), store=store, budget=budget, deadline_s=1, _draws=pool
        )(REFILL)
        assert len(queued) == 1
        queued[0]()
        assert sends == [key(1)]
        assert result.signals.caps and result.usage["agent"].calls == 1
        assert store.usage("agent") == 2
        checked(store, result, 0.001, 10, 5)


def test_every_repeat_and_check_shape_matches_serial_decisions_until_either_limit(
    pool: Dispatcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """390 decisions at each width with both limits counted by a real transaction."""
    from collections import Counter

    admitted: list[str] = []
    original = upstream.upstream_key

    def allocate(slot: str) -> str:
        admitted.append(original(slot))
        return admitted[-1]

    monkeypatch.setattr("mendari.providers.agent.upstream_key", allocate)
    fake(monkeypatch, lambda _: answer())
    shapes = outcomes = sends = 0
    totals: Counter[str] = Counter()

    def member(manifest: dict[str, Any], count: int) -> dict[str, Any]:
        return live_member(manifest, **({"repeat": count} if count > 1 else {}))

    def variant_of(primary: int, checker: int) -> Callable[[dict[str, Any]], None]:
        def edit(manifest: dict[str, Any]) -> None:
            config = member(manifest, primary)
            if checker:
                members = {"one": config, "two": member(manifest, checker)}
                config = {"type": "check", "members": members}
            reader = manifest["providers"]["reader"]
            reader["variants"]["trial"] = config
            reader["use"] = "trial"

        return edit

    for primary in range(1, 6):
        for checker in range(6):
            shapes += 1
            root = scaffold(tmp_path, f"shape-{primary}-{checker}", variant_of(primary, checker))
            agent = load_agent(root)
            wanted = [key(i) for i in range(primary)] + [key(i, "check") for i in range(checker)]
            for available in range(primary + checker + 1):
                for account in ("deployment", "org"):
                    compared = []
                    high = primary + checker + 1
                    for workers in (None, pool):
                        admitted.clear()
                        with AuditStore(":memory:") as db, upstream.scoped("test-case"):
                            budget = CallBudget(
                                db,
                                {"agent": available if account == "deployment" else high},
                                org_limits={"agent": available if account == "org" else high},
                            )
                            result = Decision(agent, budget=budget, store=db, _draws=workers)(
                                REFILL
                            )
                            assert admitted == wanted[:available]
                            assert (
                                db.usage("agent")
                                == db.org_usage("default").get("agent", 0)
                                == available
                            )
                            assert db.verify(notes=True)["ok"]
                            compared.append(
                                (
                                    result.outcome,
                                    result.recommendation,
                                    result.answers,
                                    result.errors,
                                    result.signals,
                                    result.rule,
                                    result.reasons,
                                    result.priority,
                                    result.input_tokens,
                                    result.output_tokens,
                                    result.cost_usd,
                                    result.usage,
                                    ledger(db),
                                )
                            )
                    assert compared[0] == compared[1], (primary, checker, account, available)
                    totals[result.outcome.value] += 1
                    outcomes += 1
                    sends += len(admitted)
    assert (shapes, outcomes, sends) == (30, 390, 1220)
    assert totals == {"ABSTAIN": 60, "HUMAN_REVIEW": 270, "AUTO": 60}


def test_an_interrupt_while_joining_cannot_leave_a_charge_behind(
    pool: Dispatcher,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import Future

    from mendari.providers import draws

    arrived = threading.Event()
    interrupted = threading.Event()
    finished = threading.Event()

    class Interrupted(Future[None]):
        def result(self, timeout: float | None = None) -> None:
            if not interrupted.is_set():
                assert arrived.wait(3)
                interrupted.set()
                raise asyncio.CancelledError("during drain")
            return super().result(timeout)

    def send(k: str) -> dict[str, Any]:
        if k == key(0):
            arrived.set()
            assert interrupted.wait(3)
            finished.set()
        else:
            assert arrived.wait(3)
        return answer()

    fake(monkeypatch, send)
    monkeypatch.setattr(draws, "Future", Interrupted)
    engine = load_agent(subject(tmp_path, 3))
    with AuditStore(":memory:") as store, upstream.scoped("test-case"):
        with pytest.raises(asyncio.CancelledError, match="during drain"):
            Decision(engine, store=store, _draws=pool)(REFILL)
        assert ledger(store) == {"agent": Metered(2, 2, 20, 10, 0.002)}
        assert finished.is_set()


@pytest.mark.parametrize("other", ["rules", "batched", "canned"])
def test_one_ineligible_member_keeps_a_composite_wholly_serial(
    pool: Dispatcher, agent_copy: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    from tests.test_provider_accounting import SCREEN, agent_reply

    def change(manifest: dict[str, Any]) -> None:
        variants = manifest["providers"]["screen"]["variants"]
        repeated = {"type": "agent", "repeat": 2}
        peer = variants[{"rules": "rules", "batched": "llm", "canned": "agent"}[other]]
        variants["checked"]["members"] = {"primary": repeated, "second": peer}

    def unexpected(*args: Any) -> None:
        raise AssertionError("an ineligible composite touched the helper pool")

    monkeypatch.setattr(pool, "pair", unexpected)
    fake(monkeypatch, lambda _: agent_reply(SCREEN, 0.001))
    gateway(monkeypatch, reply)
    agent = load_agent(agent_copy(manifest=change))
    route = "llm" if other == "batched" else "rules"
    result = Decision(agent, providers={"screen": "checked", "router": route}, _draws=pool)(REFILL)
    assert all(k in result.answers for k in SCREEN)
    assert result.usage["agent"].calls == (3 if other == "canned" else 2)
    if other == "batched":
        assert result.usage["llm"].calls == 1


def test_a_nested_library_call_stays_serial_and_does_not_spend_the_outer_meter(
    pool: Dispatcher,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = subject(tmp_path, 2)
    compiled = load_agent(root)
    inner = Decision(compiled)
    outer = Decision(compiled, _draws=pool)
    asked = []
    together = threading.Barrier(2)
    coordinator = threading.get_ident()

    def send(k: str) -> dict[str, Any]:
        asked.append(k)
        if k in (key(0), key(1)):
            together.wait(4)
            if k == key(1):
                with upstream.scoped("inner"):
                    reply = inner(REFILL)
                assert reply.usage["agent"].calls == 2
        else:
            assert threading.get_ident() == coordinator
        return answer()

    fake(monkeypatch, send)
    with upstream.scoped("test-case"):
        result = outer(REFILL)
    assert result.usage["agent"] == Metered(2, 2, 20, 10, 0.002)
    assert asked[-2:] == [upstream.derive("inner", "reader", "answer", i, 0) for i in range(2)]


@pytest.mark.parametrize("primary_late", [True, False])
def test_an_http_retry_keeps_its_draw_key_and_charges_once(
    pool: Dispatcher, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, primary_late: bool
) -> None:
    from collections import Counter

    from mendari.providers.agent import AgentProvider

    keys: Counter[str] = Counter()
    gate = threading.Barrier(2)
    second = threading.Event()

    def transport(request: httpx.Request) -> httpx.Response:
        used = request.headers["idempotency-key"]
        assert used in (key(0), key(1))
        keys[used] += 1
        if keys[used] == 1:
            gate.wait(5)
            return httpx.Response(429, headers={"Retry-After": "0"})
        if (used == key(0)) == primary_late:
            assert second.wait(5)
        else:
            second.set()
        return httpx.Response(200, json=answer())

    monkeypatch.setenv(ENDPOINT_ENV, AGENT_URL)
    engine = Decision(load_agent(subject(tmp_path, 2)), _draws=pool)
    agent = engine.providers["reader"]
    assert isinstance(agent, AgentProvider)
    with (
        httpx.Client(transport=httpx.MockTransport(transport)) as client,
        upstream.scoped("test-case"),
    ):
        monkeypatch.setattr(agent, "_client", client)
        result = engine(REFILL)
    assert keys == {key(0): 2, key(1): 2}
    assert result.usage["agent"] == Metered(2, 2, 20, 10, 0.002)
    assert not result.errors


@pytest.mark.parametrize("stage", ["prepare", "send"])
def test_cancellation_removes_a_queued_sibling_before_joining(
    monkeypatch: pytest.MonkeyPatch, pool: Dispatcher, tmp_path: Path, stage: str
) -> None:
    from concurrent.futures import Future

    from mendari.providers import draws
    from mendari.providers.agent import AgentProvider

    pending: list[Callable[[], None]] = []
    sends: list[str] = []

    def later(fn: Callable[..., None], *args: Any) -> Future[None]:
        pending.append(lambda: fn(*args))
        return Future()

    def send(k: str) -> None:
        sends.append(k)
        if k == key(1):
            raise asyncio.CancelledError("interrupted")

    prepare = AgentProvider._prepare_draw

    def make(*args: Any, **kwargs: Any) -> Any:
        if pending and stage == "prepare":
            raise asyncio.CancelledError("interrupted")
        return prepare(*args, **kwargs)

    original = draws._join

    def joining(*args: Any, **kw: Any) -> Any:
        pending[0]()
        return original(*args, **kw)

    fake(monkeypatch, send)
    monkeypatch.setattr(AgentProvider, "_prepare_draw", make)
    monkeypatch.setattr(pool._workers, "submit", later)
    monkeypatch.setattr(draws, "_join", joining)
    with AuditStore(":memory:") as store, upstream.scoped("test-case"):
        with pytest.raises(asyncio.CancelledError, match="interrupted"):
            Decision(load_agent(subject(tmp_path, 2)), store=store, _draws=pool)(REFILL)
        assert len(pending) == 1
        if not sends or sends == [key(1)]:
            pending[0]()
        assert sends == ([key(1)] if stage == "send" else [])
        assert ledger(store) == ({"agent": Metered(1)} if stage == "send" else {})


@pytest.mark.parametrize("measured", [False, True])
def test_a_serial_header_refusal_keeps_its_historical_usage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, measured: bool
) -> None:
    from mendari.providers.agent import TOKEN_ENV

    def denied(k: str) -> None:
        pytest.fail("invalid local settings should have stopped before the transport")

    fake(monkeypatch, denied)
    monkeypatch.setenv(TOKEN_ENV, "not a header")
    with AuditStore(":memory:") as store:
        limits = CallBudget(store, {"agent": 1}, org_limits={"agent": 1}, evaluation=measured)
        engine = Decision(
            load_agent(subject(tmp_path, 2)), store=None if measured else store, budget=limits
        )
        with measuring() if measured else nullcontext() as run:
            answer = engine(REFILL)
        assert store.usage("agent") == 1
        assert answer.cost_usd is None
        assert answer.usage == {"agent": Metered(1)}
        if run is not None:
            assert run.cut_counted and run.paid_calls(answer.usage) == 0
        else:
            assert ledger(store) == answer.usage


def test_start_failure_cannot_leave_queued_payloads_or_allow_an_unbounded_retry_loop(
    monkeypatch: pytest.MonkeyPatch, pool: Dispatcher, tmp_path: Path
) -> None:
    import gc
    import weakref

    from mendari.providers import draws

    calls: list[str] = []

    def send(k: str) -> dict[str, Any]:
        calls.append(k)
        return answer()

    fake(monkeypatch, send)
    engine = Decision(load_agent(subject(tmp_path, 2)), _draws=pool)
    created = []
    init = draws._Draw.__init__

    def traced(self: Any, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        created.append(weakref.ref(self))

    def broken() -> None:
        raise RuntimeError("worker unavailable")

    monkeypatch.setattr(draws._Draw, "__init__", traced)
    monkeypatch.setattr(pool._workers, "_adjust_thread_count", broken)
    with pytest.raises(RuntimeError, match="worker unavailable"):
        engine(REFILL)
    gc.collect()
    assert created and all(ref() is None for ref in created)
    assert not calls
    # A retired pool takes no work. The coordinator still handles serial requests.
    result = engine(REFILL)
    assert len(calls) == 2 and result.usage["agent"].calls == 2


@pytest.mark.parametrize("provider", ["agent", "llm"])
@pytest.mark.parametrize("overlap", [True, False])
def test_expiry_during_body_construction_never_charges(
    tmp_path: Path,
    agent_copy: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    pool: Dispatcher,
    provider: str,
    overlap: bool,
) -> None:
    from datetime import UTC, datetime

    from mendari.core import clock
    from mendari.providers import agent, llm

    now = [0.0]

    def early(request: Any) -> Any:
        pytest.fail("no transport after the deadline")

    if provider == "agent":
        fake(monkeypatch, early)
        built = load_agent(subject(tmp_path, 2))
        use = {}
        owner: Any = agent
    else:
        gateway(monkeypatch, early)

        def repeat(manifest: dict[str, Any]) -> None:
            manifest["providers"]["router"]["variants"]["llm"]["repeat"] = 2

        built = load_agent(agent_copy(manifest=repeat))
        use = {"router": "llm"}
        owner = llm.LlmProvider
    body = owner.request_body

    def slow(*args: Any, **kwargs: Any) -> Any:
        now[0] += 2
        return body(*args, **kwargs)

    monkeypatch.setattr(owner, "request_body", slow)
    with (
        AuditStore(":memory:") as store,
        clock.override(utc=lambda: datetime(2026, 3, 14, tzinfo=UTC), monotonic=lambda: now[0]),
    ):
        limits = CallBudget(store, {provider: 2}, org_limits={provider: 2})
        result = Decision(
            built, providers=use, budget=limits, deadline_s=1, _draws=pool if overlap else None
        )(REFILL)
        assert result.errors and set(result.errors.values()) == {"timeout"}
        assert not result.usage and store.usage(provider) == 0
        assert store.org_usage("default").get(provider, 0) == 0


def test_each_llm_draw_resolves_its_destination_once_on_the_coordinator(
    pool: Dispatcher, agent_copy: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.providers import llm

    def edit(manifest: dict[str, Any]) -> None:
        manifest["providers"]["router"]["variants"]["llm"]["repeat"] = 2

    gateway(monkeypatch, reply)
    engine = Decision(
        load_agent(agent_copy(manifest=edit)), providers={"router": "llm"}, _draws=pool
    )
    seen = []
    caller = threading.get_ident()

    def local(self: Any) -> str:
        seen.append(threading.get_ident())
        return llm.GATEWAY_URL

    monkeypatch.setattr(llm.LlmProvider, "base_url", property(local))
    assert engine(REFILL).usage["llm"].calls == 2
    assert seen == [caller] * 3  # one preflight and one resolution per draw


def test_the_permit_follows_a_cancelled_queue_item_until_the_worker_takes_it(
    pool: Dispatcher, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from concurrent.futures import Future

    queue: list[tuple[Callable[[], None], Future[None]]] = []
    sent: list[str] = []

    def hold(fn: Callable[..., None], *args: Any) -> Future[None]:
        future: Future[None] = Future()
        queue.append((lambda: fn(*args), future))
        return future

    def ask(k: str) -> dict[str, Any]:
        sent.append(k)
        if k == key(1):
            raise asyncio.CancelledError("cancel")
        return answer()

    monkeypatch.setattr(pool._workers, "submit", hold)
    fake(monkeypatch, ask)
    engine = Decision(load_agent(subject(tmp_path, 2)), _draws=pool)
    with upstream.scoped("test-case"), pytest.raises(asyncio.CancelledError):
        engine(REFILL)
    assert sent == [key(1)]
    assert len(queue) == 1 and not pool._free.acquire(blocking=False)
    with upstream.scoped("other"):
        assert engine(REFILL).usage["agent"].calls == 2
    assert len(queue) == 1 and len(sent) == 3
    fn, physical = queue.pop()
    fn()
    assert len(sent) == 3
    physical.set_result(None)
    assert pool._free.acquire(blocking=False)
    pool._free.release()


def test_a_retired_workers_refusal_does_not_mark_the_thread_that_closed_the_pool(
    pool: Dispatcher, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from concurrent.futures import Future

    queued: Future[None] = Future()
    sent: list[str] = []

    def answer_and_retire(k: str) -> dict[str, Any]:
        sent.append(k)
        # The executor can cancel queued work from an unrelated thread's
        # context. The original live decision owns this refusal.
        with measuring() as unrelated:
            assert queued.cancel()
            assert unrelated.cut_short() is None
        return answer()

    monkeypatch.setattr(pool._workers, "submit", lambda *args: queued)
    fake(monkeypatch, answer_and_retire)
    engine = Decision(load_agent(subject(tmp_path, 2)), _draws=pool)
    with upstream.scoped("test-case"):
        result = engine(REFILL)
    assert sent == [key(1)]
    assert result.usage["agent"].calls == 1 and result.outcome != "AUTO"


def test_legacy_llm_body_override_stays_callable_on_both_widths(
    pool: Dispatcher, agent_copy: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.providers.llm import LlmProvider

    old = LlmProvider.request_body
    invoked = []

    def override(self: LlmProvider, questions: Any, state: Any) -> dict[str, Any]:
        invoked.append(threading.get_ident())
        return old(self, questions, state)

    def edit(manifest: dict[str, Any]) -> None:
        manifest["providers"]["router"]["variants"]["llm"]["repeat"] = 2

    monkeypatch.setattr(LlmProvider, "request_body", override)
    gateway(monkeypatch, reply)
    agent = load_agent(agent_copy(manifest=edit))
    for permitted in (None, pool):
        engine = Decision(agent, providers={"router": "llm"}, _draws=permitted)
        assert engine(REFILL).usage["llm"].calls == 2
    assert invoked == [threading.get_ident()] * 4
