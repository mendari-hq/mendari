# SPDX-License-Identifier: Apache-2.0
"""Offline ADR-0032 state transitions. No operational setting or real service."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime
from typing import Literal

import httpx
import pytest

from mendari.core import clock
from mendari.errors import ProviderError
from mendari.providers import availability
from mendari.providers.availability import CircuitTable, Window
from mendari.providers.base import measuring
from tests.test_provider_availability import Body, Time, send

ORG = "synthetic-caller"
ORIGIN = "https://dispatch.invalid"
KIND = ("reader", "requested")


@pytest.fixture
def tick() -> Iterator[Time]:
    source = Time()
    with clock.override(
        utc=lambda: datetime(2026, 12, 12, tzinfo=UTC),
        monotonic=lambda: source.now,
        sleep=source.wait,
        process_wide=True,
    ):
        yield source


def subject(table: CircuitTable, timeout_s: float = 1) -> bytes:
    return table.subject(ORG, "agent", ORIGIN, KIND, timeout_s)


Reply = Literal["ok", "timeout", "error", "early", "unsent"]


def draw(window: Window, key: bytes, tick: Time, outcome: Reply) -> bool:
    allowed = window.admit(key)
    if allowed is None:
        return False
    if outcome == "unsent":
        return True  # quota, cancellation or deadline before the first send
    with allowed.transport():
        if outcome in ("timeout", "early"):
            with pytest.raises(ProviderError):
                send(httpx.Response(200, stream=Body(tick, 1 if outcome == "timeout" else 0.01)))
        elif outcome == "error":
            with pytest.raises(ProviderError):
                send(httpx.Response(200, content=b"malformed"))
        else:
            assert send(httpx.Response(200, json={"accepted": True})) == {"accepted": True}
    if outcome == "ok":
        allowed.accept()
    return True


def timeout(table: CircuitTable, tick: Time, key: bytes, *names: str) -> None:
    for name in names:
        with table.decision(name) as requests:
            assert draw(requests, key, tick, "timeout")


def test_only_distinct_decisions_contribute_and_a_grant_is_fixed(tick: Time) -> None:
    table = CircuitTable()
    key = subject(table)
    with table.decision("lost-reply") as decision:
        for _ in range(10):
            assert draw(decision, key, tick, "timeout")
    timeout(table, tick, key, "lost-reply", "second")
    with table.decision("third") as third:
        assert draw(third, key, tick, "timeout")
        assert draw(third, key, tick, "unsent")
    assert third.events == {"open": 1}
    with table.decision("blocked") as blocked:
        assert not draw(blocked, key, tick, "ok")
        tick.wait(10)
        assert not draw(blocked, key, tick, "ok")
        assert blocked.events == {"refused": 1}
    with table.decision("first-probe") as probing:
        assert draw(probing, key, tick, "ok")
        assert not draw(probing, key, tick, "ok")  # one ordinary call, no sibling
    assert probing.events["probe"] == probing.events["close"] == 1
    with table.decision("next") as fresh:
        assert all(draw(fresh, key, tick, "ok") for _ in range(3))
    with pytest.raises(RuntimeError):
        fresh.admit(key)


@pytest.mark.parametrize("other", ["error", "ok", "early", "unsent"])
def test_neutral_sent_outcomes_do_not_count_and_only_a_valid_reply_resets(
    tick: Time, other: Reply
) -> None:
    table = CircuitTable()
    key = subject(table)
    timeout(table, tick, key, "first", "second")
    with table.decision("mixed") as mixed:
        assert draw(mixed, key, tick, "timeout")
        assert draw(mixed, key, tick, other)
    with table.decision("fourth") as fourth:
        assert draw(fourth, key, tick, "timeout") is (other != "unsent")
    with table.decision("fifth") as fifth:
        assert draw(fifth, key, tick, "ok") is (other == "ok")


@pytest.mark.parametrize("age", [59.999, 60.0, 60.001])
def test_duplicate_failure_cannot_extend_the_window(tick: Time, age: float) -> None:
    table = CircuitTable()
    key = subject(table)
    timeout(table, tick, key, "first")
    at = tick.now
    tick.wait(20)
    timeout(table, tick, key, "first", "second")
    tick.now = at + age - 1
    timeout(table, tick, key, "third")
    with table.decision("next") as fourth:
        assert draw(fourth, key, tick, "ok") is (age >= 60)


@pytest.mark.parametrize("failure", ["timeout", "error", "early"])
def test_failed_or_inconclusive_probe_restores_cooldown(tick: Time, failure: Reply) -> None:
    table = CircuitTable()
    key = subject(table)
    timeout(table, tick, key, "a", "b", "c")
    reopened = tick.now + 10
    tick.now = reopened - 0.001
    with table.decision("too-soon") as denied:
        assert denied.admit(key) is None
    tick.now = reopened
    with table.decision("failed") as probe:
        assert draw(probe, key, tick, failure)
    assert probe.events["reopen"] == 1
    with table.decision("too-soon-again") as still:
        assert still.admit(key) is None
    tick.wait(10)
    with table.decision("back") as recovered:
        assert draw(recovered, key, tick, "ok")


def test_an_unsent_or_cancelled_probe_does_not_delay_the_next_probe(tick: Time) -> None:
    table = CircuitTable()
    key = subject(table)
    timeout(table, tick, key, "first", "second", "third")
    tick.wait(10)
    with pytest.raises(RuntimeError, match="synthetic"), table.decision("lost") as lost:
        assert draw(lost, key, tick, "unsent")
        raise RuntimeError("synthetic cancellation")
    with table.decision("quota") as quota:
        assert draw(quota, key, tick, "unsent")
    with table.decision("granted") as ready:
        assert draw(ready, key, tick, "ok")
    assert ready.events["probe"] == 1


@pytest.mark.parametrize("idle", [0.0, 59.999, 60.0])
def test_an_unsent_probe_renews_inactivity_without_renewing_cooldown(
    tick: Time, idle: float
) -> None:
    table = CircuitTable()
    key = subject(table)
    timeout(table, tick, key, "first", "second", "third")
    tick.wait(10 + 59.75)
    with table.decision("cancelled") as cancelled:
        assert cancelled.admit(key) is not None and cancelled.events == {"probe": 1}
        tick.wait(0.25)
    tick.wait(idle)
    with table.decision("next") as ready:
        assert ready.admit(key) is not None
        assert (ready.admit(key) is not None) is (idle >= 60)
    assert ready.events == ({} if idle >= 60 else {"probe": 1})


def test_an_old_completion_cannot_reopen_or_close_a_new_generation(tick: Time) -> None:
    table = CircuitTable()
    key = subject(table)
    with table.decision("old-timeout") as old:
        with table.decision("old-success") as earlier:
            assert draw(earlier, key, tick, "ok")
            assert draw(old, key, tick, "timeout")
            timeout(table, tick, key, "a", "b", "c")
            assert draw(old, key, tick, "timeout")
        with table.decision("still-open") as denied:
            assert denied.admit(key) is None
        tick.wait(10)
        with table.decision("recovered") as recovered:
            assert draw(recovered, key, tick, "ok")
        timeout(table, tick, key, "fresh-1", "fresh-2")
    with table.decision("after") as last:
        assert draw(last, key, tick, "ok")


def test_one_of_32_decisions_gets_the_only_probe_and_no_other_sends(tick: Time) -> None:
    table = CircuitTable()
    key = subject(table)
    timeout(table, tick, key, "first", "second", "third")
    tick.wait(10)
    start = threading.Barrier(32, timeout=30)
    claimed = threading.Barrier(32, timeout=30)

    def ask(n: int) -> int:
        start.wait()
        with table.decision(str(n)) as turn:
            grant = turn.admit(key)
            claimed.wait()
            if grant is None:
                return 0
            assert turn.admit(key) is None
            with grant.transport():
                send(httpx.Response(200, json={"valid": 1}))
            grant.accept()
            return 1

    with ThreadPoolExecutor(max_workers=32) as workers:
        assert sum(workers.map(ask, range(32))) == 1


def test_identity_is_scoped_and_includes_the_effective_attempt_timeout(tick: Time) -> None:
    table = CircuitTable()
    key = subject(table)
    other = [
        subject(table, 30),
        table.subject("other", "agent", ORIGIN, KIND, 1),
        table.subject(ORG, "llm", ORIGIN, KIND, 1),
        table.subject(ORG, "agent", ORIGIN + ":4040", KIND, 1),
        table.subject(ORG, "agent", ORIGIN, ("reader", "different"), 1),
        table.subject(ORG, "agent", ORIGIN, ("readerrequested",), 1),
        table.subject(ORG, "agent", ORIGIN, ("reade", "rrequested"), 1),
    ]
    assert len(set([key, *other])) == len(other) + 1
    assert key == subject(table, 1.0) and key != subject(CircuitTable())
    timeout(table, tick, key, "a", "b", "c")
    with table.decision("one") as attempt:
        assert attempt.admit(key) is None
        assert all(attempt.admit(other_key) is not None for other_key in other)
    assert all(text not in repr(vars(table)) for text in (*KIND, ORG, ORIGIN))


def test_a_full_table_does_not_evict_grants_probes_or_live_cooldowns(tick: Time) -> None:
    table = CircuitTable(limit=1)
    key, other = subject(table), subject(table, 2)
    with table.decision("old") as old:
        assert draw(old, key, tick, "unsent")
        tick.wait(100)
        with table.decision("bypass") as full:
            assert all(draw(full, other, tick, "timeout") for _ in range(5))
        assert full.events == {"untracked": 1} and len(table) == 1
    timeout(table, tick, key, "a", "b", "c")
    with table.decision("active") as crowded:
        assert draw(crowded, other, tick, "ok")
    assert crowded.events["untracked"] == 1
    tick.wait(10)
    with table.decision("probing") as probe:
        assert draw(probe, key, tick, "unsent")
        tick.wait(100)
        with table.decision("next") as candidate:
            assert draw(candidate, other, tick, "ok")
            assert candidate.events["untracked"] == 1
    tick.wait(70)
    timeout(table, tick, other, "other-1", "other-2", "other-3")
    with table.decision("tracked") as denied:
        assert denied.admit(other) is None and len(table) == 1


def test_measured_work_neither_checks_nor_changes_the_live_circuit(tick: Time) -> None:
    table = CircuitTable()
    key = subject(table)
    timeout(table, tick, key, "a", "b", "c")
    for waits in (True, False):
        with measuring(waits=waits), table.decision("excluded") as blocked:
            assert draw(blocked, key, tick, "ok")
        assert not blocked.events
    with table.decision("still") as blocked:
        assert blocked.admit(key) is None


def test_reclaim_only_expired_entries_and_respect_the_fixed_bound(tick: Time) -> None:
    table = CircuitTable()
    with ExitStack() as scope:
        request = scope.enter_context(table.decision("one"))
        for i in range(1025):
            assert request.admit(subject(table, i + 1)) is not None
        assert len(table) == 1024 and request.events == {"untracked": 1}
    tick.wait(60)
    with table.decision("next") as second:
        assert second.admit(subject(table, 1026)) is not None
    assert len(table) <= 1024 and second.events["untracked"] == 0


def test_default_path_has_no_listener() -> None:
    assert availability.observing() is None


def test_an_exactly_expired_noninteger_clock_sample_never_counts(tick: Time) -> None:
    table = CircuitTable()
    key = subject(table)
    tick.now = 99.003
    timeout(table, tick, key, "one")
    assert tick.now == 100.003
    tick.now = 120
    timeout(table, tick, key, "two")
    tick.now = 159.003
    timeout(table, tick, key, "three")
    assert tick.now == 160.003
    with table.decision("still-closed") as steps:
        assert draw(steps, key, tick, "ok")


def pool_timeout(steps: Window, key: bytes) -> None:
    permit = steps.admit(key)
    assert permit

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.PoolTimeout("local pool full")

    with (
        httpx.Client(transport=httpx.MockTransport(refuse)) as client,
        pytest.raises(ProviderError) as refused,
        permit.transport(),
    ):
        from mendari.providers import http

        http.post_json(client, "https://trial.invalid/", {}, headers={}, timeout_s=1, allowed=True)
    assert refused.value.code == "unavailable"
    assert permit.exchange and not permit.exchange.started and permit.exchange.attempts == 1


def test_a_metered_pool_refusal_is_a_logical_call_without_an_attempt_start(tick: Time) -> None:
    table = CircuitTable()
    key = subject(table)
    timeout(table, tick, key, "one", "two")
    with table.decision("mixed") as mixed:
        assert draw(mixed, key, tick, "timeout")
        pool_timeout(mixed, key)
    assert not mixed.events["open"]
    timeout(table, tick, key, "three")
    tick.wait(10)
    with table.decision("probe") as probe:
        pool_timeout(probe, key)
    assert probe.events == {"probe": 1, "reopen": 1}
    with table.decision("not-yet") as denied:
        assert not denied.admit(key)


@pytest.mark.parametrize("limit", [0, 1025, True])
def test_invalid_table_bounds_are_refused(limit: int) -> None:
    with pytest.raises(ValueError, match="capacity"):
        CircuitTable(limit=limit)


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), True])
def test_invalid_timeouts_do_not_get_a_shared_entry(timeout: float) -> None:
    table = CircuitTable()
    with pytest.raises(ValueError, match="identity"):
        subject(table, timeout)
    assert len(table) == 0


def test_an_unreported_transport_is_never_a_validated_success(tick: Time) -> None:
    table = CircuitTable()
    with table.decision("test") as steps:
        with pytest.raises(ValueError, match="subject"):
            steps.admit(b"")
        permit = steps.admit(subject(table))
        assert permit is not None
        with pytest.raises(RuntimeError):
            permit.accept()
        with pytest.raises(ProviderError), permit.transport():
            send(httpx.Response(200, content=b"not-json"))
        with pytest.raises(RuntimeError):
            permit.accept()
        with pytest.raises(RuntimeError), permit.transport():
            pytest.fail("a permit must never run a second transport")


def test_success_is_recorded_once_only_after_transport_and_validation(tick: Time) -> None:
    table = CircuitTable()
    with table.decision("active") as steps:
        permit = steps.admit(subject(table))
        assert permit
        with permit.transport():
            send(httpx.Response(200, json={"valid": True}))
            with pytest.raises(RuntimeError):
                permit.accept()
        permit.accept()
        with pytest.raises(RuntimeError):
            permit.accept()
    with pytest.raises(RuntimeError):
        permit.accept()


def test_a_cancelled_probe_with_a_started_call_reopens_for_the_full_interval(tick: Time) -> None:
    table = CircuitTable()
    key = subject(table)
    timeout(table, tick, key, "a", "b", "c")
    tick.wait(10)
    with pytest.raises(RuntimeError, match="cancelled"), table.decision("probe") as steps:
        grant = steps.admit(key)
        assert grant
        with grant.transport():
            send(httpx.Response(200, json={"valid": True}))
            raise RuntimeError("cancelled before validation")
    assert steps.events["reopen"] == 1
    with table.decision("denied") as new:
        assert new.admit(key) is None
    tick.wait(10)
    with table.decision("recovered") as recovered:
        assert draw(recovered, key, tick, "ok")


def test_an_untracked_permit_cannot_be_used_after_the_window_ends(tick: Time) -> None:
    table = CircuitTable(limit=1)
    with table.decision("one") as steps:
        assert steps.admit(subject(table)) is not None
        limited = steps.admit(subject(table, 5))
        assert limited is not None
    with pytest.raises(RuntimeError), limited.transport():
        pytest.fail("the window has already ended")
