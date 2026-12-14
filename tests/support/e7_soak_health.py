# SPDX-License-Identifier: Apache-2.0
"""Minute witnesses, uninterrupted RSS samples and five-minute recovery deadlines."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from tests.support.e7_soak_plan import MINUTE, Minute

MIB = 1 << 20
VIOLATIONS = frozenset(
    (
        "lost",
        "duplicate_effect",
        "foreign",
        "late_release",
        "exposed",
        "failed_job",
        "missed_signal",
        "lock_cap",
        "request_cap",
        "descriptors",
        "scratch",
        "queue_cap",
        "disk",
        "cleanup",
    )
)


@dataclass(frozen=True, slots=True, kw_only=True)
class Sample:
    """Observed jobs and fault, process-indexed RSS and peak during this interval,
    growing event counts and residual leaks *after* the configured expiry and drain.
    During recovery fault_pending counts the fault's remaining items in backlog.
    Only closed violation codes are accepted. No error text or resource identities.
    """

    minute: int
    at_ns: int
    engine_events: int
    registry_events: int
    jobs: tuple[str, ...]
    fault: str | None
    rss_bytes: tuple[int, ...]
    peak_bytes: tuple[int, ...]
    backlog: int
    leaked_connections: int
    abandoned_leases: int
    fault_pending: int | None = None
    restarted: tuple[int, ...] = ()
    violations: tuple[str, ...] = ()


def _median_twice(values: list[int] | deque[int]) -> int:
    ordered = sorted(values)
    return ordered[14] + ordered[15]


@dataclass
class _Process:
    peak: int = 0
    restart_peak: int = 0
    restarts: int = 0
    samples: int = 0
    first: list[int] = field(default_factory=list)
    last: deque[int] = field(default_factory=lambda: deque(maxlen=30))
    segments: list[dict[str, Any]] = field(default_factory=list)

    def cut(self) -> None:
        if not self.samples:
            return
        segment: dict[str, Any] = {"steady_samples": self.samples, "trend": "insufficient"}
        if self.samples >= 60:
            early, late = _median_twice(self.first), _median_twice(self.last)
            within = 10 * late <= 11 * early + 20 * 16 * MIB
            segment.update(
                first_median_bytes=early / 2,
                last_median_bytes=late / 2,
                trend="within" if within else "excess",
            )
        self.segments.append(segment)
        self.samples = 0
        self.first.clear()
        self.last.clear()

    def add(self, steady: bool, current: int, peak: int, restart: bool) -> None:
        self.peak = max(self.peak, peak)
        if restart:
            self.restarts += 1
            self.restart_peak = max(self.restart_peak, peak)
            self.cut()
        elif steady:
            self.samples += 1
            if self.samples <= 30:
                self.first.append(current)
            self.last.append(current)

    def finish(self, required: bool, failures: set[str]) -> dict[str, Any]:
        self.cut()
        trends = {s["trend"] for s in self.segments}
        trend = "insufficient"
        if "excess" in trends:
            trend = "excess"
            failures.add("rss_growth")
        elif "within" in trends:
            trend = "within"
        elif required:
            failures.add("rss_continuity")
        return {
            "steady_samples": sum(s["steady_samples"] for s in self.segments),
            "peak_bytes": self.peak,
            "restart_peak_bytes": self.restart_peak,
            "restarts": self.restarts,
            "segments": self.segments,
            "trend": trend,
        }


def _counts(data: tuple[int, ...], minimum: int = 0) -> bool:
    return type(data) is tuple and all(type(x) is int and minimum <= x < 2**63 for x in data)


def _valid(s: Sample, count: int) -> bool:
    return (
        _counts((s.engine_events, s.registry_events), 1)
        and _counts((s.backlog, s.leaked_connections, s.abandoned_leases))
        and (
            s.fault_pending is None
            or (type(s.fault_pending) is int and 0 <= s.fault_pending <= s.backlog)
        )
        and _counts(s.rss_bytes, 1)
        and _counts(s.peak_bytes, 1)
        and len(s.rss_bytes) == len(s.peak_bytes) == count
        and all(r <= p for r, p in zip(s.rss_bytes, s.peak_bytes, strict=True))
        and _counts(s.restarted)
        and len(s.restarted) == len(set(s.restarted))
        and all(i < count for i in s.restarted)
        and type(s.violations) is tuple
        and all(type(code) is str and code in VIOLATIONS for code in s.violations)
    )


class Health:
    def __init__(self, processes: int):
        self.processes = [_Process() for _ in range(processes)]
        self.steady = 0
        self.sizes = (0, 0)
        self.backlog: int | None = None
        self.recovery: list[dict[str, Any]] = []

    def _drain(self, m: Minute, s: Sample | None, failures: set[str]) -> None:
        if m.fault:
            self.recovery.append(
                {
                    "minute": m.index,
                    "fault": m.fault,
                    "fault_end_ns": m.end_ns,
                    "baseline": self.backlog,
                    "drained": False,
                }
            )
        elif m.mode == "recovery":
            r = self.recovery[-1]
            deadline = r["fault_end_ns"] + 5 * MINUTE
            if (
                s is not None
                and r["baseline"] is not None
                and s.backlog <= r["baseline"]
                and (s.backlog == 0 or s.fault_pending == 0)
                and s.at_ns <= deadline
                and not r["drained"]
            ):
                r.update(drained=True, drain_ns=s.at_ns - r["fault_end_ns"])
            if m.end_ns == deadline and not r["drained"]:
                failures.add("recovery")
        self.backlog = s.backlog if s is not None else None

    def add(self, m: Minute, s: Sample | None, failures: set[str]) -> dict[str, Any] | None:
        self.steady += m.mode == "steady"
        if s is None:
            failures.add("missing_sample")
        elif (
            type(s.minute) is not int
            or s.minute != m.index
            or type(s.at_ns) is not int
            or not m.end_ns <= s.at_ns < m.end_ns + MINUTE
        ):
            failures.add("sample_clock")
            s = None
        elif not _valid(s, len(self.processes)):
            failures.add("sample")
            s = None
        self._drain(m, s, failures)
        if s is None:
            for process in self.processes:
                process.cut()
            return None
        if (
            type(s.jobs) is not tuple
            or len(s.jobs) != len(m.jobs)
            or not all(type(j) is str for j in s.jobs)
            or (sorted(s.jobs) != sorted(m.jobs))
        ):
            failures.add("jobs")
        if (s.fault is not None and type(s.fault) is not str) or s.fault != m.fault:
            failures.add("fault")
        failures.update(s.violations)
        if s.engine_events < self.sizes[0] or s.registry_events < self.sizes[1]:
            failures.add("growth")
        self.sizes = (s.engine_events, s.registry_events)
        if s.leaked_connections:
            failures.add("connections")
        if s.abandoned_leases:
            failures.add("leases")
        if max(s.peak_bytes) > 512 * MIB:
            failures.add("rss_cap")
        for i, process in enumerate(self.processes):
            process.add(m.mode == "steady", s.rss_bytes[i], s.peak_bytes[i], i in s.restarted)
        return {
            "at_ns": s.at_ns,
            "engine_events": s.engine_events,
            "registry_events": s.registry_events,
            "backlog": s.backlog,
            "fault_pending": s.fault_pending,
            "jobs_confirmed": "jobs" not in failures,
            "fault_confirmed": "fault" not in failures,
            "rss_bytes": list(s.rss_bytes),
            "peak_bytes": list(s.peak_bytes),
            "restarted": list(s.restarted),
            "leaked_connections": s.leaked_connections,
            "abandoned_leases": s.abandoned_leases,
        }

    def finish(self, failures: set[str]) -> list[dict[str, Any]]:
        if any(not r["drained"] for r in self.recovery):
            failures.add("recovery")
        return [p.finish(self.steady >= 60, failures) for p in self.processes]
