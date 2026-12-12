# SPDX-License-Identifier: Apache-2.0
"""Open-loop, synthetic offers for the E3 admission replay."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import chain

from tests.support import load_job
from tests.support.admission_trial import DEFAULTS, MS, SECOND, Limits, Offer

# Freeze the install's reference share even on a worker with fewer slots.
CAPACITY = load_job.capacity(
    json.loads(load_job.BASELINE.read_text()), load_job.SHAPES["install"], "direct"
)
BUSY = 2 * load_job.org_share(CAPACITY, 32, 16, 4)
SPARSE = CAPACITY / 10


@dataclass(frozen=True)
class Phase:
    name: str
    start: int
    end: int
    protected: tuple[str, ...] = ()
    solo: bool = False


@dataclass(frozen=True)
class Case:
    name: str
    offers: tuple[Offer, ...]
    phases: tuple[Phase, ...]
    limits: Limits = DEFAULTS


def _merge(*streams: Iterable[Offer]) -> tuple[Offer, ...]:
    return tuple(sorted(chain(*streams), key=lambda o: o.at))


def _stream(org: str, times: Iterable[int], work_ms: int) -> tuple[Offer, ...]:
    return tuple(
        Offer(at, org, work_ms * MS, keyed=i % load_job.KEYED_EVERY == 0, credential=org)
        for i, at in enumerate(times)
    )


def _rate(org: str, rate: float, work_ms: int, end: int = 6, start: int = 0) -> tuple[Offer, ...]:
    times = load_job.due_times([(start, rate)], end)
    return _stream(org, (round(t * SECOND) for t in times), work_ms)


def alternating() -> Case:
    def groups(offset: int) -> Iterable[int]:
        return (
            (base + delta) * MS for base in range(offset, 2040, 204) for delta in (0, 5, 10, 15)
        )

    offers = _merge(_stream("A", groups(0), 40), _stream("B", groups(102), 40))
    return Case("alternating", offers, (Phase("alternating", 0, 2040 * MS, ("A", "B")),))


def third(shift_ms: int = 0) -> Case:
    end = 10_200 * MS
    offers = _merge(
        _stream("A", range(0, end, 51 * MS), 700),
        _stream("B", range(MS, end, 51 * MS), 700),
        _stream("C", range((665 + shift_ms) * MS, end, 1020 * MS), 40),
    )
    return Case("third" if not shift_ms else "shifted", offers, (Phase("mixed", 0, end, ("C",)),))


def mixed() -> Case:
    offers = _merge(_rate("B", SPARSE, 40), _rate("A", BUSY, 150))
    return Case("mixed", offers, (Phase("mixed", 0, 6 * SECOND, ("B",)),))
