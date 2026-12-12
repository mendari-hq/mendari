# SPDX-License-Identifier: Apache-2.0
"""Open-loop, synthetic offers for the E3 admission replay."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from functools import cache
from itertools import chain
from types import MappingProxyType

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
    expected: tuple[str, ...] = ()


@dataclass(frozen=True)
class Case:
    name: str
    offers: tuple[Offer, ...]
    phases: tuple[Phase, ...]
    limits: Limits = DEFAULTS
    match: str | None = None  # compare fixed shares at this tenant's useful throughput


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
    phase = Phase("mixed", 0, end, ("C",), expected=("A", "B"))
    return Case("third" if not shift_ms else "shifted", offers, (phase,), match="A")


def mixed() -> Case:
    offers = _merge(_rate("B", SPARSE, 40), _rate("A", BUSY, 150))
    phase = Phase("mixed", 0, 6 * SECOND, ("B",), expected=("A",))
    return Case("mixed", offers, (phase,), match="A")


def _clients(
    org: str, schedule: load_job.Schedule, processes: int, work_ms: int
) -> tuple[Offer, ...]:
    """Keep the load driver's interleaving and key parity per client, through warm-up."""
    share = [(at, rate / processes) for at, rate in schedule]
    streams = []
    for index in range(processes):
        shifted = load_job.interleaved(share, index, processes)
        times = load_job.due_times(shifted, 60)
        streams.append(_stream(org, (round(t * SECOND) for t in times), work_ms))
    return _merge(*streams)


def _load_cases() -> tuple[Case, ...]:
    # Only the offered traffic. No stopped writer, probe, client process or measured latency.
    first = -load_job.WARM_S
    clients = load_job.client_processes(BUSY)
    strangers = _clients("strangers", [(first, 0), (15, BUSY), (30, 0)], clients, 1)
    orgs = Case(
        "orgs",
        _merge(
            _clients("B", [(first, SPARSE)], 1, 40),
            (replace(o, credential=None, outcome="auth") for o in strangers),
            _clients("A", [(first, 0), (30, BUSY)], clients, 150),
        ),
        (
            Phase("alone", 0, 15 * SECOND, ("B",), solo=True),
            Phase("strangers", 15 * SECOND, 30 * SECOND, ("B",), expected=("strangers",)),
            Phase("beside", 30 * SECOND, 45 * SECOND, ("B",), expected=("A",)),
            Phase("stopped", 45 * SECOND, 60 * SECOND, ("B",), expected=("A",)),
        ),
        match="A",
    )
    overload = Case(
        "overload",
        _clients(
            "A",
            [(first, CAPACITY / 4), (0, 2 * CAPACITY)],
            load_job.client_processes(2 * CAPACITY),
            150,
        ),
        (Phase("overload", 0, 60 * SECOND, solo=True, expected=("A",)),),
    )
    return (
        orgs,
        replace(orgs, name="orgs-12", limits=Limits(12, 6)),
        overload,
        replace(overload, name="overload-12", limits=Limits(12, 6)),
        replace(overload, name="overload-2", limits=Limits(2, 1)),
        replace(overload, name="known", limits=Limits(several=True)),
    )


def _routed(case: Case, name: str, *, segregate: bool = False) -> Case:
    # Send consecutive pairs to alternate workers so each sees both kinds of keying.
    counts = {"A": 0, "B": 0}
    offers = []
    for o in case.offers:
        worker = int(o.org == "B") if segregate else (counts[o.org] // 2) % 2
        counts[o.org] += 1
        offers.append(replace(o, worker=worker))
    return replace(case, name=name, offers=tuple(offers), match=None)


def _many(rotate: bool) -> Case:
    # More simultaneous callers than slots, and more organizations than fit in history.
    tenants = tuple(f"tenant-{i:02d}" for i in range(64))
    offers = []
    for turn in range(8):
        shift = turn * 9 if rotate else 0
        for org in tenants[shift:] + tenants[:shift]:
            offers.append(
                Offer(turn * 200 * MS, org, 100 * MS, keyed=turn % load_job.KEYED_EVERY == 0)
            )
    phase = Phase("mixed", 0, 1600 * MS, expected=tenants)
    return Case("many" if rotate else "simultaneous", tuple(offers), (phase,))


@cache
def cases() -> Mapping[str, Case]:
    """The same immutable trace goes to every policy and share in a comparison."""
    base = mixed()
    reversed_offers = _merge(_rate("A", SPARSE, 40), _rate("B", BUSY, 150))
    recovery = Case(
        "recovery",
        _merge(_rate("A", BUSY, 150, 60), _rate("B", SPARSE, 40, 40, 20)),
        (
            Phase("before", 0, 20 * SECOND, solo=True, expected=("A",)),
            Phase("mixed", 20 * SECOND, 40 * SECOND, ("B",), expected=("A",)),
            Phase("after", 40 * SECOND, 60 * SECOND, solo=True, expected=("A",)),
        ),
    )
    arrival = _merge(_rate("A", 2 * CAPACITY, 150, 1), _stream("B", (80 * MS, 81 * MS), 40))
    traces = [
        alternating(),
        third(),
        third(36),
        base,
        Case(
            "reversed",
            reversed_offers,
            (Phase("mixed", 0, 6 * SECOND, ("A",), expected=("B",)),),
            match="B",
        ),
        Case("arrival", arrival, (Phase("mixed", 0, SECOND, ("B",), expected=("A",)),)),
        replace(base, name="slow", offers=_merge(_rate("B", SPARSE, 700), _rate("A", BUSY, 150))),
        Case(
            "balanced",
            _merge(_rate("A", BUSY, 40), _rate("B", BUSY, 40)),
            (Phase("mixed", 0, 6 * SECOND, ("A", "B")),),
            match="A",
        ),
        Case(
            "balanced-slow",
            _merge(_rate("A", BUSY, 150), _rate("B", BUSY, 150)),
            (Phase("mixed", 0, 6 * SECOND, expected=("A", "B")),),
            match="A",
        ),
        _routed(base, "split"),
        _routed(base, "segregated", segregate=True),
        recovery,
        _routed(recovery, "recovery-split"),
        _many(False),
        _many(True),
        *[
            replace(base, name=name, limits=limits, match=None)
            for name, limits in (
                ("one", Limits(1, 1)),
                ("no-share", Limits(32, None)),
                ("unlimited", Limits(0, None)),
                ("share-only", Limits(0, 2)),
                ("opt-out", Limits(multi_tenant=False)),
            )
        ],
        *_load_cases(),
    ]
    return MappingProxyType({case.name: case for case in traces})
