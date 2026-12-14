# SPDX-License-Identifier: Apache-2.0
"""Incremental arithmetic checks for the proposed E7 soak. No I/O or clock.

The driver supplies facts, including whether a successful response was independently
witnessed. The scorer never consumes its offer iterator or trusts its denominators.
Seal minutes in order, after observing their last replies. Completions from the next
minute may arrive before a seal. The report has no per-request records.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from heapq import heappush, heappushpop
from math import ceil
from typing import Any

from tests.support.e7_soak_health import Health, Sample
from tests.support.e7_soak_plan import FAULTS, MINUTE, NS, PROBES, Minute, Offer, Plan

__all__ = ["Minute", "Observation", "Offer", "Plan", "Sample", "Scorer"]

MS = NS // 1000
PROBE_NAMES = tuple(op for op, *_ in PROBES)
OWNERS = ("hot", "second", "sparse", "other")
CELLS = (
    "work",
    *OWNERS,
    "hot_decision",
    "decision",
    "queue",
    "review",
    "retry",
    "proof",
    "registry",
)
Counts = dict[str, Counter[str]]
Report = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Observation(Offer):
    """Actual operation and owner, monotonic send and full-read timestamps, HTTP
    status (zero for no response), witnessed success, and validated Retry-After.
    """

    sent_ns: int
    end_ns: int
    status: int
    useful: bool
    retry_after: bool = False


def _groups(op: str, owner: int) -> tuple[str, ...]:
    if op in PROBE_NAMES:
        return (op,)
    groups = ("work", op, OWNERS[min(owner, 3)])
    return (*groups, "hot_decision") if owner == 0 and op == "decision" else groups


def _prior(plan: Plan, index: int) -> int:
    """Seconds at full capacity equivalent to all preceding work in this phase."""
    hour, minute = divmod(index - plan.warmup, 60)
    if hour < 0:
        return 36 * index
    return (59 * 36 + 120) * hour + 36 * minute + 84 * (minute > 30)


def _reference(plan: Plan, index: int, failures: set[str]) -> Minute:
    """Reconstruct the calendar and denominator, even for a wholly missing suffix.
    An issuer cannot relax a steady window by labeling it a fault or a warmup.
    """
    hour, position = divmod(index - plan.warmup, 60)
    warm = hour < 0
    loaded = plan.jobs and not warm
    burst = not warm and position == 30
    fault = FAULTS[hour % len(FAULTS)] if loaded and position == 15 else None
    jobs = tuple(
        name
        for name, due in (
            ("integration", plan.jobs),
            ("retention", loaded and position % 5 == 0),
            ("checkpoint", loaded and position in (0, 15, 30, 45)),
            ("verification", loaded and position == 15),
            ("rotation", loaded and position == 15),
        )
        if due
    )
    if warm:
        mode = "warmup"
    elif burst:
        mode = "burst"
    elif fault:
        mode = "fault"
    elif loaded and 15 < position <= 20:
        mode = "recovery"
    else:
        mode = "steady"
    elapsed = _prior(plan, index)
    first = ceil(elapsed * plan.capacity)
    end = ceil((elapsed + (120 if burst else 36)) * plan.capacity)
    start = plan.start_ns + index * MINUTE
    expected = Minute(index, start, start + MINUTE, mode, jobs, fault, first, end - first)
    if expected != plan.minute(index):
        failures.add("schedule")
    return expected


def _expected(plan: Plan, m: Minute, slot: int) -> tuple[int, str, int] | None:
    """Inverse lookup from a logical slot. No cursor, observed spacing or driver clock."""
    if type(slot) is not int or slot < 0:
        return None
    if slot >= m.workload:
        if m.mode != "burst":
            return None
        j = slot - m.workload
        for op, owner, hz, offset in PROBES:
            if j < 60 * hz:
                return m.start_ns + offset + j * (NS // hz), op, owner
            j -= 60 * hz
        return None
    n = m.first + slot
    # Elapsed capacity-seconds before this slot, minus all prior minutes.
    numerator = n * plan.capacity.denominator - _prior(plan, m.index) * plan.capacity.numerator
    rate = (10 if m.mode == "burst" else 3) * plan.capacity.numerator
    due = m.start_ns + 5 * NS * numerator // rate
    op, owner = plan.cycle[n % 100]
    if owner == 3:
        owner = 3 + (n // 100 + n % 100 // 20 * 13) % 60
    return due, op, owner


def _scheduled(plan: Plan, m: Minute) -> Counts:
    """At most one cycle even for an entirely absent 24-hour run."""
    counts: Counts = {name: Counter(scheduled=0, observed=0, useful=0, refused=0) for name in CELLS}
    full, suffix = divmod(m.workload, 100)
    for i in range(min(m.workload, 100)):
        op, owner = plan.cycle[(m.first + i) % 100]
        for key in _groups(op, owner):
            counts[key]["scheduled"] += full + (i < suffix)
    if m.mode == "burst":
        for op, _, hz, _ in PROBES:
            counts[op] = Counter(scheduled=60 * hz, observed=0, useful=0, refused=0)
    return counts


def _merge(dest: Counts, src: Counts) -> None:
    for key, counts in src.items():
        dest.setdefault(key, Counter()).update(counts)


def _p99(counts: Counter[str], tail: list[int]) -> int | None:
    # Non-useful or missing requests rank after every successful response.
    rank = counts["scheduled"] // 100 - (counts["scheduled"] - counts["useful"])
    return sorted(tail, reverse=True)[rank] if 0 <= rank < len(tail) else None


class _Interval:
    def __init__(self, plan: Plan, index: int):
        self.failures: set[str] = set()
        self.minute = _reference(plan, index, self.failures)
        self.cells = _scheduled(plan, self.minute)
        self.unexpected = 0
        self.drop_slot = None
        if self.minute.fault == "dropped_commit_reply":
            self.drop_slot = next(
                (
                    slot
                    for slot in range(min(100, self.minute.workload))
                    if plan.cycle[(self.minute.first + slot) % 100] == ("decision", 0)
                ),
                None,
            )
        self.seen = bytearray()
        self.tails: dict[str, list[int]] = {
            key: []
            for key in ("decision", "queue", "sparse", "hot", *PROBE_NAMES)
            if key in self.cells
        }

    def observe(self, plan: Plan, o: Observation, deadline_ns: int) -> None:
        m = self.minute
        expected = _expected(plan, m, o.slot)
        if expected is None:
            self.unexpected += 1
            self.failures.add("unexpected")
            return
        due, op, owner = expected
        groups = _groups(op, owner)

        def count(code: str) -> None:
            for group in groups:
                self.cells[group][code] += 1

        def reject(code: str) -> None:
            count(code)
            self.failures.add(code)

        if not self.seen:
            self.seen = bytearray((m.count + 7) // 8)
        index, bit = divmod(o.slot, 8)
        if self.seen[index] & (1 << bit):
            reject("duplicate")
            return
        self.seen[index] |= 1 << bit
        count("observed")
        if type(o.due_ns) is not int or o.due_ns != due:
            reject("schedule")
            return
        if (
            type(o.owner) is not int
            or o.owner != owner
            or type(o.operation) is not str
            or o.operation != op
        ):
            reject("misrouted")
            return
        if type(o.sent_ns) is not int or type(o.end_ns) is not int or o.end_ns < o.sent_ns:
            reject("clock")
            return
        if o.sent_ns < due:
            reject("early")
            return
        if o.sent_ns - due > 50 * MS:
            count("late")
        if o.sent_ns >= m.end_ns:
            reject("spill")
            return
        if (
            type(o.status) is not int
            or type(o.useful) is not bool
            or type(o.retry_after) is not bool
        ):
            reject("outcome")
            return
        elapsed = o.end_ns - due
        if elapsed > deadline_ns:
            reject("deadline")
            return
        if 200 <= o.status < 300:
            if not o.useful:
                reject("unverified")
                return
            count("useful")
            if (op == "decision" and elapsed > 750 * MS) or (op == "queue" and elapsed > 500 * MS):
                self.cells[op]["over_limit"] += 1
            for key in groups:
                if key in self.tails:
                    tail = self.tails[key]
                    # The largest floor(N/100)+1 durations suffice for exact nearest rank.
                    if len(tail) <= self.cells[key]["scheduled"] // 100:
                        heappush(tail, elapsed)
                    else:
                        heappushpop(tail, elapsed)
        elif o.status == 503 and not o.useful:
            count("refused")
            if not o.retry_after:
                reject("retry_advice")
            if elapsed > 100 * MS:
                count("slow_refused")
            if elapsed > 250 * MS:
                reject("refusal_limit")
            if owner == 2:
                reject("sparse_refusal")
            if op in PROBE_NAMES:
                reject("probe_refusal")
        elif o.status == 0 and not o.useful and o.slot == self.drop_slot:
            count("dropped")
        else:
            reject("outcome")

    def judge(self) -> dict[str, int | None]:
        for counts in self.cells.values():
            counts["missing"] = counts["scheduled"] - counts["observed"]
            if counts["missing"]:
                self.failures.add("missing")
            if 100 * counts["late"] > counts["scheduled"]:
                self.failures.add("lag")
        ranks = {key: _p99(self.cells[key], tail) for key, tail in self.tails.items()}
        if not self.cells["hot_decision"]["useful"]:
            self.failures.add("no_hot_decision")
        if not self.cells["sparse"]["useful"]:
            self.failures.add("no_sparse_decision")
        work = self.cells["work"]
        if work["slow_refused"] * 1000 > work["refused"]:
            self.failures.add("slow_refusal")
        if self.minute.mode == "burst":
            for name in PROBE_NAMES:
                rank = ranks[name]
                if rank is None or rank >= 500 * MS:
                    self.failures.add(f"{name}_p99")
        return ranks


def _steady(cells: Counts, failures: set[str]) -> None:
    """Judge exactly at nearest rank even when a small cell has fewer than 100 rows."""
    work = cells["work"]
    if 1000 * work["useful"] < 999 * work["scheduled"]:
        failures.add("steady_success")
    for op in ("decision", "queue"):
        c = cells[op]
        over = c["scheduled"] - c["useful"] + c["over_limit"]
        if not c["scheduled"] or 100 * over > c["scheduled"]:
            failures.add(f"{op}_p99")


class Scorer:
    """Single-consumer API. Only the oldest unsealed minute and its successor are open."""

    def __init__(
        self,
        plan: Plan,
        *,
        processes: int = 1,
        deadline_ns: int = MINUTE,
        alone_p99_ns: int | None = None,
    ):
        if (
            type(processes) is not int
            or not 1 <= processes <= 64
            or type(deadline_ns) is not int
            or not 0 < deadline_ns <= MINUTE
            or (alone_p99_ns is not None and (type(alone_p99_ns) is not int or alone_p99_ns <= 0))
        ):
            raise ValueError("invalid observation bounds")
        self.plan = plan
        self.deadline_ns = deadline_ns
        self.alone = alone_p99_ns
        self.health = Health(processes)
        self._open: dict[int, _Interval] = {}
        self._minutes: list[Report] = []
        self._windows: list[Report] = []
        self._totals: Counts = {}
        self._modes: dict[str, Counts] = {}
        self._invalid: Counter[str] = Counter()
        self._failures: set[str] = set()
        self._finished = False

    def _interval(self, i: int) -> _Interval:
        if i not in self._open:
            self._open[i] = _Interval(self.plan, i)
        return self._open[i]

    def observe(self, observation: Observation) -> None:
        if self._finished:
            raise ValueError("scorer already finished")
        i = observation.minute
        if type(i) is not int or not 0 <= i < self.plan.total_minutes:
            self._invalid["unexpected"] += 1
        elif i < len(self._minutes):
            self._invalid["sealed"] += 1
        elif i > len(self._minutes) + 1:
            self._invalid["ahead"] += 1
        else:
            self._interval(i).observe(self.plan, observation, self.deadline_ns)

    def close_minute(self, sample: Sample | None) -> None:
        """Seal the next due minute, even if its sample is missing (None)."""
        index = len(self._minutes)
        if self._finished or index == self.plan.total_minutes:
            raise ValueError("no open minute")
        interval = self._interval(index)
        del self._open[index]
        m = interval.minute
        ranks = interval.judge()
        health = self.health.add(m, sample, interval.failures)
        if interval.unexpected:
            self._invalid["unexpected"] += interval.unexpected
        self._minutes.append(
            {
                "minute": index,
                "mode": m.mode,
                "jobs": list(m.jobs),
                "fault": m.fault,
                "cells": interval.cells,
                "unexpected": interval.unexpected,
                "p99_ns": ranks,
                "sample": health,
                "failures": sorted(interval.failures),
            }
        )
        _merge(self._totals, interval.cells)
        _merge(self._modes.setdefault(m.mode, {}), interval.cells)
        if len(self._minutes) % 5 == 0:
            self._close_window()

    def _close_window(self) -> None:
        modes: dict[str, Counts] = {}
        failures: set[str] = set()
        for minute in self._minutes[-5:]:
            _merge(modes.setdefault(minute["mode"], {}), minute["cells"])
            failures.update(minute["failures"])
        for mode in ("steady", "recovery"):
            if mode in modes:
                _steady(modes[mode], failures)
        self._failures.update(failures)
        self._windows.append(
            {"first": len(self._minutes) - 5, "modes": modes, "failures": sorted(failures)}
        )

    def _isolation(self) -> Report:
        """Compare each stall against the adjacent pre-stall sparse population.
        E3's proposed beside/alone margin is advisory and never a qualification.
        """
        pairs = []
        for i, minute in enumerate(self._minutes):
            if minute["fault"] != "stalled_row":
                continue
            beside = self._minutes[i - 1]["p99_ns"]["sparse"]
            stalled = minute["p99_ns"]["sparse"]
            over = (
                beside is None or stalled is None or stalled > beside + max(beside // 5, 250 * MS)
            )
            if over:
                self._failures.add("stalled")
            pairs.append({"minute": i, "beside_ns": beside, "stalled_ns": stalled, "over": over})
        return {
            "qualified": False,
            "alone_p99_ns": self.alone,
            "beside_over_20_percent": (
                any(p["beside_ns"] is None or p["beside_ns"] * 5 > self.alone * 6 for p in pairs)
                if self.alone is not None and pairs
                else None
            ),
            "stalled_over_bound": any(p["over"] for p in pairs) if pairs else None,
            "pairs": pairs,
        }

    def finish(self) -> Report:
        if self._finished:
            raise ValueError("scorer already finished")
        plan = self.plan
        while len(self._minutes) < plan.total_minutes:
            self.close_minute(None)
        self._finished = True
        self._failures.update(self._invalid)
        rss = self.health.finish(self._failures)
        isolation = self._isolation()
        measured: Counts = {}
        for mode, cells in self._modes.items():
            if mode != "warmup":
                _merge(measured, cells)
        return {
            "format": "mendari-e7-soak/1",
            "evidence": "synthetic-control" if plan.control_minutes else "schedule-check",
            "qualified": False,
            "observed_soak": False,
            "plan": {
                "capacity": [plan.capacity.numerator, plan.capacity.denominator],
                "seed": plan.seed,
                "start_ns": plan.start_ns,
                "warmup_minutes": plan.warmup,
                "measured_minutes": plan.total_minutes - plan.warmup,
                "jobs": plan.jobs,
                "deadline_ns": self.deadline_ns,
            },
            "checks_ok": not self._failures,
            "failures": sorted(self._failures),
            "invalid": dict(self._invalid),
            "minutes": self._minutes,
            "windows": self._windows,
            "totals": self._totals,
            "measured": measured,
            "modes": self._modes,
            "rss": rss,
            "recovery": self.health.recovery,
            "isolation": isolation,
        }
