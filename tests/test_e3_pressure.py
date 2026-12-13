# SPDX-License-Identifier: Apache-2.0
"""Only in-memory work, fake provider attempts and synthetic session timings."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest

from mendari.core import clock
from mendari.providers import http
from mendari.server import app, capacity, guard
from mendari.server.capacity import Reserved, Slot
from tests.support import e3_pressure as p
from tests.support.round_trips import RoundTrips, SessionTrips


@pytest.fixture
def tick(monkeypatch: pytest.MonkeyPatch) -> Any:
    tick = SimpleNamespace(now=0.0)
    monkeypatch.setattr(clock, "monotonic", lambda: tick.now)
    return tick


def admit(work: p.Adaptive, org: str, signal: p.Signal | None = None) -> Slot:
    slot = work.take(org, kind="work")
    assert isinstance(slot, Slot)
    work.confirm(slot, signal or p.Signal())
    return slot


def drain(work: p.Adaptive, *slots: Slot) -> None:
    for slot in slots:
        work.release(slot)
    assert work.held() == work._shared == work._hooks == 0
    assert not work._pending and not work._by_org
    assert not work.local and not work.active and not work.confirmed


def mixed(work: p.Adaptive, tick: Any, signal: p.Signal) -> tuple[list[Slot], Slot]:
    busy = [admit(work, "x") for _ in range(3)]
    work.release(admit(work, "y", signal))
    tick.now += 0.03125
    return busy, admit(work, "y", signal)


@pytest.mark.parametrize("source", ["reader_wait_s", "counter_wait_s", "reader_s", "counter_s"])
def test_repeated_overlap_tightens_only_new_work_and_opens_between_peers(
    tick: Any, source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    shed: list[str] = []
    monkeypatch.setattr(capacity, "count_shed", shed.append)
    work = p.Adaptive(32, per_org=16)
    signal = p.Signal(**{source: 0.010})
    busy, peer = mixed(work, tick, signal)
    assert work.held() == 4  # a tighter target never evicts a grant
    work.release(busy.pop())
    assert work.reserve("work", "x") == "org_pressure"
    assert work.take("x", kind="work") == "org_pressure"
    assert shed == ["org_pressure"] * 2 and work.held() == 3
    assert not work._pending
    # Neither a first nor a second sparse overlap is excess.
    second = admit(work, "y")
    third = admit(work, "z")
    for slot in (peer, second, third):
        work.release(slot)
    busy.append(admit(work, "x"))
    assert work.reserve("work", "x") == "org_pressure"
    assert work.stats["shed_reserve"] == 2 and work.stats["shed_take"] == 1
    drain(work, *busy)


@pytest.mark.parametrize("order", [("x", "y"), ("y", "x")])
def test_two_busy_peers_each_keep_progress_and_share_the_same_rule(
    tick: Any, order: tuple[str, str]
) -> None:
    work = p.Adaptive(32, per_org=16)
    held: dict[str, list[Slot]] = {org: [] for org in order}
    for _ in range(3):
        for org in order:
            held[org].append(admit(work, org, p.Signal(counter_wait_s=0.002)))
        tick.now += 0.03125
    for org in order:
        work.release(held[org].pop())
        assert work.reserve("work", org) == "org_pressure"
        work.release(held[org].pop())
        held[org].append(admit(work, org))
    drain(work, *held["x"], *held["y"])


def test_slow_solo_one_sparse_overlap_and_fast_interleaved_work_do_not_trigger(tick: Any) -> None:
    work = p.Adaptive(32, per_org=16, several=True)
    slow = p.Signal(reader_s=0.020, counter_wait_s=0.010)
    held = [admit(work, "x", slow) for _ in range(4)]
    lone = admit(work, "y", slow)
    for _ in range(6):
        tick.now += 0.03125
        work.release(admit(work, "x", slow))
    work.release(lone)
    drain(work, *held)
    tick.now += 1
    for _ in range(4):
        for org in ("x", "y"):
            group = [admit(work, org, slow) for _ in range(4)]
            drain(work, *group)
            tick.now += 0.102
    busy, peer = mixed(work, tick, p.Signal(reader_s=0.0004, counter_s=0.0005))
    drain(work, *busy, peer, admit(work, "x"))


def test_short_burst_idle_expiry_and_tenant_churn(tick: Any) -> None:
    work = p.Adaptive(12, per_org=6)
    slow = p.Signal(reader_wait_s=0.005)
    busy = [admit(work, "x") for _ in range(3)]
    for _ in range(5):
        work.release(admit(work, "y", slow))
    work.release(admit(work, "x"))  # simultaneous observations have no duration
    tick.now += p.SUSTAIN_S
    work.release(admit(work, "y", slow))
    assert work.reserve("work", "x") == "org_pressure"
    tick.now += p.EXPIRE_S
    for _ in range(3):  # rebuild own recent demand without any new peer signal
        work.release(admit(work, "x"))
    work.release(admit(work, "y", slow))
    work.release(admit(work, "x"))
    for i in range(100):
        work.release(admit(work, str(i), slow))
        tick.now += 0.03125
    assert len(work.history) <= 2 * (work.total - work.kept)
    assert len(work.hot) <= 2
    drain(work, *busy)


def test_claim_changes_org_or_preserves_grant_and_cancellations_do_not_confirm(tick: Any) -> None:
    work = p.Adaptive(32, per_org=16)
    reserved = [work.reserve("work", "x") for _ in range(3)]
    assert all(isinstance(r, Reserved) for r in reserved)
    first, second, third = reserved
    assert isinstance(first, Reserved) and isinstance(second, Reserved)
    assert isinstance(third, Reserved) and first == second and first is not second
    work.cancel(second)
    work.cancel(third)
    assert not work.history and work.local == {"x": 1}
    busy, peer = mixed(work, tick, p.Signal(reader_s=0.010))
    same = work.claim(first, "x")
    assert isinstance(same, Slot)
    work.release(same)  # declined by a later guard check
    for hint in (None, "elsewhere"):
        changed = work.reserve("work", hint)
        assert isinstance(changed, Reserved)
        assert work.claim(changed, "x") == "org_pressure"
    assert work.stats["shed_claim"] == 2 and "elsewhere" not in work.history
    assert work.local == {"x": 3, "y": 1} and not work._pending
    drain(work, *busy, peer)


def test_parallel_provisional_grants_kept_hooks_and_hard_limits(tick: Any) -> None:
    work = p.Adaptive(12, per_org=6, several=True)
    busy, peer = mixed(work, tick, p.Signal(counter_s=0.012))
    work.release(busy.pop())
    work.release(busy.pop())
    barrier = threading.Barrier(4)

    def reserve() -> Reserved | capacity.Shed:
        barrier.wait(timeout=5)
        return work.reserve("work", "x")

    with ThreadPoolExecutor(4) as pool:
        results = [f.result() for f in [pool.submit(reserve) for _ in range(4)]]
    assert results.count("org_pressure") == 3
    (winner,) = [r for r in results if isinstance(r, Reserved)]
    assert work._pending == {"x": 1}
    extra = work.claim(winner, "x")
    assert isinstance(extra, Slot)
    hooks = []
    for _ in range(work.kept):
        hook = work.reserve("cds", "x")
        assert isinstance(hook, Reserved) and hook.kept
        slot = work.claim(hook, "x")
        assert isinstance(slot, Slot) and slot.kept
        hooks.append(slot)
    assert work.reserve("cds", "x") == "org_pressure"  # overflow is shared
    drain(work, *busy, peer, extra, *hooks)

    small = p.Adaptive(4, per_org=2, several=True)
    a, b = admit(small, "x"), admit(small, "x")
    assert small.reserve("work", "x") == "org_share"
    wrong = small.reserve("work", "y")
    assert isinstance(wrong, Reserved) and small.claim(wrong, "x") == "org_share"
    c = admit(small, "y")
    assert small.reserve("work", "z") == "slots"
    drain(small, a, b, c)


def test_remote_time_does_not_compete_or_free_a_slot_even_on_timeout(tick: Any) -> None:
    work = p.Adaptive(12, per_org=4, several=True)
    busy, peer = mixed(work, tick, p.Signal(reader_s=0.015))
    with pytest.raises(TimeoutError), work.provider(busy[1]):
        assert work.active == work.local == {"x": 2, "y": 1}
        assert work.reserve("work", "x") == "org_pressure"
        with work.provider(busy[0]):
            extra = admit(work, "x")
            assert work.held() == work._shared == 5
            assert work.reserve("work", "x") == "org_share"
            work.release(extra)
        tick.now += 2
        raise TimeoutError
    assert work.local == work.active == {"x": 3, "y": 1}
    assert work.held() == 4
    with work.provider(peer):
        for _ in range(5):
            tick.now += 0.03125
            work.release(admit(work, "x", p.Signal(counter_s=0.1)))
        assert not work.hot or "x" not in work.hot
    drain(work, *busy, peer)


def test_opt_in_requires_the_disposable_wire_counter(monkeypatch: pytest.MonkeyPatch) -> None:
    limits: dict[str, Any] = {}
    monkeypatch.delenv("MENDARI_TEST_E3_PRESSURE", raising=False)
    p.install("wire", RoundTrips(lightweight=True), limits, monkeypatch.setattr)
    assert app.ModelWork is capacity.ModelWork and not limits
    monkeypatch.setenv("MENDARI_TEST_E3_PRESSURE", "1")
    for meter, counter in (("off", None), ("wire", None), ("wire", RoundTrips())):
        with pytest.raises(ValueError, match=r"wire.*lightweight"):
            p.install(meter, counter, limits, monkeypatch.setattr)
    p.install("wire", RoundTrips(lightweight=True), limits, monkeypatch.setattr)
    for total, share in ((1, 1), (0, 3), (12, None)):
        assert type(app.ModelWork(total, per_org=share)) is capacity.ModelWork
    assert isinstance(app.ModelWork(32, per_org=16), p.Adaptive)
    assert limits["pressure"]["shed_reserve"] == 0


def test_trial_samples_only_common_guard_sites_and_wraps_each_attempt(
    tick: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from anyio.to_thread import run_sync

    calls: list[int] = []

    def post() -> None:
        calls.append(work.held())
        assert not work.active and not work.local
        tick.now += 1
        raise TimeoutError

    monkeypatch.setattr(http, "_post_once", post)
    monkeypatch.setenv("MENDARI_TEST_E3_PRESSURE", "1")
    limits: dict[str, Any] = {}
    counter = RoundTrips(lightweight=True)
    p.install("wire", counter, limits, monkeypatch.setattr)
    work = app.ModelWork(32, per_org=16)
    assert isinstance(work, p.Adaptive)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(model_work=work)))
    request.state = SimpleNamespace()

    def admit_fake(req: Any) -> None:
        for site, duration in (
            ("mendari.core.audit._machines:_Machines.api_key", 0.001),
            ("mendari.core.idempotency:IdempotencyKeys.look_up", 0.100),
            ("mendari.core.rate_buckets:RateBuckets.rate_take", 0.001),
        ):
            event = SessionTrips("shared", site, False, opening=1, asked=1, first_sent=1.00001)
            event.done = 1 + duration
            for listener in counter._listeners:
                listener(event)
        req.state.model_slot = work.take("x", kind="work")

    async def exercise() -> None:
        await guard.run_in_threadpool(admit_fake, request)
        assert work.active == {"x": 1}
        attempt: Any = http._post_once
        with pytest.raises(TimeoutError):
            await run_sync(attempt)
        assert work.active == {"x": 1}
        guard.give_slot_back(request, work)

    asyncio.run(guard.to_its_threads_end(exercise))
    drain(work)
    stats = limits["pressure"]
    assert calls == [1] and stats["providers"] == 1
    assert stats["readers"] == stats["counters"] == 1
    assert stats["slow"] == 0
