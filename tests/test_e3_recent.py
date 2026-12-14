# SPDX-License-Identifier: Apache-2.0
"""An orthogonal test-only control for early contention and provider occupancy."""

from __future__ import annotations

from contextlib import ExitStack
from typing import Any

import pytest

from mendari.server import app, capacity
from mendari.server.capacity import Reserved, Slot
from tests.support import e3_pressure as trial
from tests.support.round_trips import RoundTrips
from tests.test_e3_pressure import admit, drain
from tests.test_e3_pressure import tick as tick


@pytest.mark.parametrize("width", [2, 3])
def test_mixed_demand_is_limited_before_measured_congestion(
    tick: Any,
    monkeypatch: pytest.MonkeyPatch,
    width: int,
) -> None:
    monkeypatch.setenv("MENDARI_TEST_E3_PRESSURE", f"recent-{width}")
    limits: dict[str, Any] = {}
    trial.install("wire", RoundTrips(lightweight=True), limits, monkeypatch.setattr)
    work = app.ModelWork(32, per_org=16, several=True)
    assert isinstance(work, trial.Recent)
    assert limits["pressure"]["recent_limit"] == width
    initial = [admit(work, "busy") for _ in range(5)]
    # No other confirmed caller yet. Cancellation and unmatched hints cannot invent one.
    cancelled = work.reserve("work", "peer")
    assert isinstance(cancelled, Reserved)
    work.cancel(cancelled)
    work.release(admit(work, "busy"))
    peer = admit(work, "peer")
    work.release(peer)
    while len(initial) > width:
        work.release(initial.pop())
    assert work.reserve("work", "busy") == "org_pressure"
    assert work.take("busy", kind="work") == "org_pressure"
    hint = work.reserve("work", "later")
    assert isinstance(hint, Reserved)
    assert work.claim(hint, "busy") == "org_pressure"
    assert not work.hot
    # A slow call alone cannot renew a peer at the exact cutoff.
    tick.now = 0.5
    initial.extend(admit(work, "busy") for _ in range(5))
    drain(work, *initial)


def test_provisional_starts_are_counted_once_and_removed_on_cancellation(tick: Any) -> None:
    work = trial.Recent(32, per_org=16, several=True, width=2)
    peer = admit(work, "peer")
    a, b, c = (work.reserve("work", "busy") for _ in range(3))
    assert isinstance(a, Reserved) and isinstance(b, Reserved) and isinstance(c, Reserved)
    assert work.reserve("work", "busy") == "org_pressure"
    work.cancel(c)
    first = work.claim(a, "busy")
    assert isinstance(first, Slot)
    work.confirm(first, trial.Signal())
    # Two grants so far including b, even though a has already become a slot.
    third = admit(work, "busy")
    assert work.take("busy", kind="work") == "org_pressure"
    work.cancel(b)
    tick.now = trial.DEMAND_S
    fourth = admit(work, "busy")
    drain(work, first, third, fourth, peer)


def test_long_transport_never_spends_another_local_grant_or_loses_a_paid_return(tick: Any) -> None:
    work = trial.Recent(32, per_org=16, several=True, width=2)
    peer = admit(work, "peer")
    busy = []
    with ExitStack() as sending:
        for _ in range(14):
            slot = admit(work, "busy")
            busy.append(slot)
            sending.enter_context(work.provider(slot))
        assert work.held() == 15 and work.local["busy"] == 0
        busy.extend(admit(work, "busy") for _ in range(2))
        assert work.take("busy", kind="work") == "org_share"
    assert work.held() == 17 and work.local["busy"] == 16
    work.release(busy.pop())
    assert work.reserve("work", "busy") == "org_pressure"
    drain(work, *busy, peer)


def test_unknown_control_is_never_a_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENDARI_TEST_E3_PRESSURE", "recent-0")
    with pytest.raises(ValueError):
        trial.install("wire", RoundTrips(lightweight=True), {}, monkeypatch.setattr)
    assert app.ModelWork is capacity.ModelWork
