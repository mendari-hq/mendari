# SPDX-License-Identifier: Apache-2.0
"""ADR-0041 §6. Random access to a seeded open loop, in the caller's monotonic ns."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import KW_ONLY, dataclass, field
from fractions import Fraction
from hashlib import sha256
from heapq import merge
from operator import attrgetter

NS = 10**9
MINUTE = 60 * NS
FAULTS = (
    "interrupted_rotation",
    "stalled_row",
    "dropped_commit_reply",
    "cache_expiry",
    "manager_outage",
    "signer_restart",
)
# Separately counted checks alongside overload. A hold and its lift use a dedicated owner.
# operation, owner index, frequency in Hz, offset in ns
PROBES = (
    ("live", -1, 5, 0),
    ("queue_probe", 0, 4, 0),
    ("hold", 64, 4, 0),
    ("lift", 64, 4, NS // 8),
)
PROBE_COUNT = sum(60 * hz for _, _, hz, _ in PROBES)


@dataclass(frozen=True, slots=True)
class Offer:
    minute: int
    slot: int
    due_ns: int
    operation: str
    owner: int


@dataclass(frozen=True, slots=True)
class Minute:
    index: int
    start_ns: int
    end_ns: int
    mode: str
    jobs: tuple[str, ...]
    fault: str | None
    first: int  # workload ordinal, excluding probes, reset once after warmup
    workload: int

    @property
    def count(self) -> int:
        return self.workload + (PROBE_COUNT if self.mode == "burst" else 0)


def _cycle(seed: int) -> tuple[tuple[str, int], ...]:
    """One 100-position period. Each 20 has 16 hot, 2 second, 1 small and 1 rotating.
    One in five moves both extra non-hot slots to decisions, for exactly 48/6/6.
    A step coprime to 20 permutes the recipe without changing any complete mix.
    """
    rng = sha256(seed.to_bytes(4, "big")).digest()
    step = (3, 7, 9, 11, 13, 17)[rng[0] % 6]
    ops = ("decision",) * 12 + ("queue",) * 3 + ("review",) * 2 + ("retry", "proof", "registry")
    cycle = []
    for n in range(100):
        group = n // 20
        position = (n * step + rng[1]) % 20
        if position == 0:
            owner = 2
        elif position in (1, (12, 15, 17, 19, 2)[group]):
            owner = 1
        elif position == (13, 16, 18, 14, 3)[group]:
            owner = 3
        else:
            owner = 0
        cycle.append((ops[position], owner))
    return tuple(cycle)


def _probes(m: Minute, slot: int, op: str, owner: int, hz: int, offset: int) -> Iterator[Offer]:
    for n in range(hz * 60):
        yield Offer(m.index, slot + n, m.start_ns + offset + n * NS // hz, op, owner)


@dataclass(frozen=True, slots=True)
class Plan:
    """Capacity is the populated control's measured requests/second, supplied as an
    exact ratio. The optional short control has no warmup and can never qualify.
    """

    capacity: int | Fraction
    _: KW_ONLY
    start_ns: int = 0
    hours: int = 6
    seed: int = 41
    jobs: bool = True
    control_minutes: int | None = None
    cycle: tuple[tuple[str, int], ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        short = self.control_minutes
        if (
            type(self.capacity) not in (int, Fraction)
            or not 0 < self.capacity <= 100_000  # bounds the two active minute bitmaps
            or type(self.hours) is not int
            or self.hours not in (6, 24)
            or type(self.start_ns) is not int
            or self.start_ns < 0
            or type(self.seed) is not int
            or not 0 <= self.seed < 2**32
            or type(self.jobs) is not bool
            or (
                short is not None and (type(short) is not int or not 5 <= short <= 360 or short % 5)
            )
        ):
            raise ValueError("invalid soak recipe")
        object.__setattr__(self, "cycle", _cycle(self.seed))

    @property
    def warmup(self) -> int:
        return 15 if self.control_minutes is None else 0

    @property
    def total_minutes(self) -> int:
        return self.control_minutes or (self.warmup + 60 * self.hours)

    @property
    def end_ns(self) -> int:
        return self.start_ns + MINUTE * self.total_minutes

    def _credit(self, i: int) -> int:
        # Cumulative work in units of 1 / capacity.denominator. Do not round a rate
        # or discard fractional arrivals at a minute, job, burst or hour boundary.
        elapsed = i if i < self.warmup else i - self.warmup
        bursts = (elapsed + 29) // 60 if i >= self.warmup else 0
        return (36 * elapsed + 84 * bursts) * self.capacity.numerator

    def minute(self, i: int) -> Minute:
        if type(i) is not int or not 0 <= i < self.total_minutes:
            raise ValueError("invalid soak minute")
        hour, minute = divmod(i - self.warmup, 60)
        jobs = ["integration"] if self.jobs else []
        fault = None
        mode = "warmup" if hour < 0 else "steady"
        if hour >= 0:
            if minute == 30:
                mode = "burst"
            if self.jobs:
                if minute % 5 == 0:
                    jobs.append("retention")
                if minute % 15 == 0:
                    jobs.append("checkpoint")
                if minute == 15:
                    jobs.extend(("verification", "rotation"))
                    mode = "fault"
                    fault = FAULTS[hour % len(FAULTS)]
                elif 16 <= minute <= 20:
                    mode = "recovery"
        start = self.start_ns + i * MINUTE
        credit = self._credit(i)
        end = credit + (120 if mode == "burst" else 36) * self.capacity.numerator
        d = self.capacity.denominator
        first = -(-credit // d)
        return Minute(
            i, start, start + MINUTE, mode, tuple(jobs), fault, first, -(-end // d) - first
        )

    def _work(self, m: Minute) -> Iterator[Offer]:
        credit = self._credit(m.index)
        d = self.capacity.denominator
        per_minute = self.capacity.numerator * (120 if m.mode == "burst" else 36)
        for slot in range(m.workload):
            n = m.first + slot
            at = m.start_ns + (n * d - credit) * MINUTE // per_minute
            operation, owner = self.cycle[n % 100]
            if owner == 3:
                owner += (n // 100 + 13 * (n // 20 % 5)) % 60
            yield Offer(m.index, slot, at, operation, owner)

    def offers(self, i: int) -> Iterator[Offer]:
        """In due order. Request identities are (minute, slot), independent of send order."""
        m = self.minute(i)
        work = self._work(m)
        if m.mode != "burst":
            return work
        streams = [work]
        slot = m.workload
        for op, owner, hz, offset in PROBES:
            streams.append(_probes(m, slot, op, owner, hz, offset))
            slot += 60 * hz
        return merge(*streams, key=attrgetter("due_ns"))
