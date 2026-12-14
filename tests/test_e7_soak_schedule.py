# SPDX-License-Identifier: Apache-2.0
"""ADR-0041 §6. Arithmetic and small virtual controls only. No clock or target."""

from __future__ import annotations

from collections import Counter
from fractions import Fraction
from itertools import islice
from math import ceil
from typing import Any

import pytest

from tests.support.e7_soak import Plan

NS = 10**9
MINUTE = 60 * NS
MIX = {"decision": 60, "queue": 15, "review": 10, "retry": 5, "proof": 5, "registry": 5}


@pytest.mark.parametrize("hours", [6, 24])
def test_whole_trial_counts_by_arithmetic_only(hours: int) -> None:
    rate = Fraction(835, 7)
    base = 2**58 + 7
    plan = Plan(rate, start_ns=base, hours=hours)
    assert plan.total_minutes == 15 + hours * 60
    assert plan.end_ns == base + plan.total_minutes * MINUTE
    credit = Fraction()
    faults = []
    bursts = []
    retention = []
    warmup = 0
    for i in range(plan.total_minutes):
        minute = plan.minute(i)
        assert minute.index == i
        assert minute.start_ns == base + i * MINUTE
        assert minute.end_ns == base + (i + 1) * MINUTE
        if i == 15:
            warmup = ceil(credit)
            credit = Fraction()
        assert (minute.mode == "warmup") == (i < 15)
        assert minute.first == ceil(credit)
        burst = i >= 15 and (i - 15) % 60 == 30
        assert (minute.mode == "burst") == burst
        credit += rate * (120 if burst else 36)
        assert minute.first + minute.workload == ceil(credit)
        assert minute.count == minute.workload + (1020 if burst else 0)
        if burst:
            bursts.append(i - 15)
        if minute.fault:
            faults.append(minute.fault)
            assert minute.mode == "fault"
            assert {"integration", "retention", "checkpoint", "verification", "rotation"} == set(
                minute.jobs
            )
            assert all(plan.minute(i + j).mode == "recovery" for j in range(1, 6))
            assert plan.minute(i + 6).mode == "steady"
        if i >= 15:
            assert "integration" in minute.jobs
            if "retention" in minute.jobs:
                retention.append(i - 15)
    assert warmup == ceil(15 * 36 * rate)
    assert credit == hours * (59 * 36 + 120) * rate
    assert bursts == [30 + 60 * i for i in range(hours)]
    assert retention == list(range(0, hours * 60, 5))
    assert faults == [
        "interrupted_rotation",
        "stalled_row",
        "dropped_commit_reply",
        "cache_expiry",
        "manager_outage",
        "signer_restart",
    ] * (hours // 6)


def test_seeded_exact_mix_and_hot_second_small_and_tail_assignments() -> None:
    plan = Plan(3, seed=41)
    stream = list(islice(plan.offers(15), 100))
    assert stream == list(islice(Plan(3, seed=41).offers(15), 100))
    assert stream != list(islice(Plan(3, seed=4101).offers(15), 100))
    for start in range(0, 100, 20):
        assert Counter(x.operation for x in stream[start : start + 20]) == {
            k: n // 5 for k, n in MIX.items()
        }
    for rows, expected in (
        (stream, (80, 10, 10)),
        ([o for o in stream if o.operation == "decision"], (48, 6, 6)),
    ):
        counts = Counter(min(2, o.owner) for o in rows)
        assert (counts[0], counts[1], counts[2]) == expected
        assert any(o.owner == 2 for o in rows)
        assert all(0 <= o.owner < 63 for o in rows)
    assert all(any(o.owner == 2 for o in plan.offers(i)) for i in range(15, 25))


def test_fractional_clock_carries_across_burst_and_arbitrary_seek() -> None:
    rate = Fraction(61, 7)
    start = 2**56 + 9
    plan = Plan(rate, start_ns=start, jobs=False)
    for i in (46, 44, 45, 15, 374, 0):
        m = plan.minute(i)
        assert not m.jobs and m.fault is None
        offers = list(plan.offers(i))
        assert [o.due_ns for o in offers] == sorted(o.due_ns for o in offers)
        assert sorted(o.slot for o in offers) == list(range(m.count))
        assert all(o.minute == i and m.start_ns <= o.due_ns < m.end_ns for o in offers)
        previous = i if i < 15 else i - 15
        bursts = (previous + 29) // 60 if i >= 15 else 0
        credit = rate * (36 * previous + 84 * bursts)
        speed = rate * (2 if m.mode == "burst" else Fraction(3, 5))
        for o in offers:
            if o.slot < m.workload:
                due = (ceil(credit) + o.slot - credit) * NS / speed
                assert o.due_ns == m.start_ns + int(due)
        if m.mode == "burst":
            assert Counter(o.operation for o in offers if o.slot >= m.workload) == {
                "live": 300,
                "queue_probe": 240,
                "hold": 240,
                "lift": 240,
            }
            assert sum(o.owner == 0 for o in offers if o.slot < 1000) == 800
    assert plan.minute(30).mode == "steady"
    assert list(plan.offers(45)) == list(Plan(rate, start_ns=start).offers(45))


def test_no_eager_materialization_to_seek_24h_tail() -> None:
    plan = Plan(10_000, hours=24)
    i = plan.total_minutes - 1
    offers = plan.offers(i)
    assert iter(offers) is offers
    assert next(offers).due_ns == plan.minute(i).start_ns
    assert plan.minute(i).workload == 360_000
    for index in (-1, plan.total_minutes, True):
        with pytest.raises(ValueError):
            plan.minute(index)


@pytest.mark.parametrize(
    "bad",
    [
        {"capacity": 0},
        {"capacity": -1},
        {"capacity": True},
        {"capacity": 1.2},
        {"capacity": 10**9},
        {"hours": 0},
        {"hours": 1},
        {"hours": 6.0},
        {"jobs": 1},
        {"seed": True},
        {"seed": -1},
        {"start_ns": -1},
        {"start_ns": 0.0},
        {"control_minutes": 0},
        {"control_minutes": 6},
    ],
)
def test_closed_recipe(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        Plan(**{"capacity": 10, **bad})
