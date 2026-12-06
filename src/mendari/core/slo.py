# SPDX-License-Identifier: Apache-2.0
"""Daily service levels: how each of the last few local days went, for whoever operates the
deployment (`GET /api/system/slo`, `mendari system slo`; ADR-0031, section 6).

This module only computes: the days a report covers and the instants that bound each, the rank
a percentile names, and each day's entry put together from what `AuditStore.daily_service_levels`
read (`core/audit/_statistics.py`). That reads counts, outcomes, latencies, times and fixed codes
of existing tables, in one snapshot: never an input, a note, an id or a hash.

For each local calendar day of the display zone (`MENDARI_TIMEZONE`), the last one today:

- `decisions`, those recorded that day; `available`, those whose every question was answered
  (no provider error recorded: `provider_errors` is 0 or was never set); `availability`, their
  share (null with no decision).
- `latency_ms`, the 50th, 95th and 99th percentiles of the time a decision took, each by the
  nearest rank: the smallest recorded time that at least that share of the day's decisions
  took no longer than. It is a time that was observed, and both databases compute it alike
  (`rank_sql`). Null with no decision.
- `outcomes`, how many decisions ended in each outcome.
- `monitoring`, how many organizations the scheduled monitor listed that day and how many it
  monitored; null for a day before those it keeps (`MONITOR_KEPT_DAYS`): nothing is left to
  tell.

And, as they stand when asked: the decisions that await a person (how many, and how long the
oldest has waited), and the audit chain's continuity (its last event, when it was last verified
and checkpointed, and how those ended)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from mendari.core.spec import Outcome

DEFAULT_DAYS = 7
MAX_DAYS = 90
PERCENTILES = (50, 95, 99)


@dataclass(frozen=True)
class Day:
    """A local calendar day (`date`, YYYY-MM-DD) and the instants that bound it, written as
    stored times are (UTC ISO 8601 to the millisecond, so that they compare as text): `start`,
    its first, and `end`, the next day's first."""

    date: str
    start: str
    end: str


def checked_days(days: int) -> int:
    """`days` when a report may cover that many days (1 to `MAX_DAYS`); ValueError otherwise."""
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"days is 1 to {MAX_DAYS}")
    return days


def local_days(today: date, days: int, zone: ZoneInfo) -> list[Day]:
    """The last `days` calendar days of `zone`, `today` the last, oldest first. Each is bounded
    by its own local midnights taken to UTC, so a day the clocks change on is 23 or 25 hours
    long, and each instant falls in exactly one day."""
    first = today - timedelta(days=checked_days(days) - 1)
    dates = [first + timedelta(days=offset) for offset in range(days + 1)]
    edges = [_midnight(day, zone) for day in dates]
    return [Day(dates[i].isoformat(), edges[i], edges[i + 1]) for i in range(days)]


def _midnight(day: date, zone: ZoneInfo) -> str:
    """The instant `day` begins in `zone`: its local midnight, or, where the clocks skip
    midnight, the moment they skip to."""
    local = datetime.combine(day, time(), tzinfo=zone)
    return local.astimezone(UTC).isoformat(timespec="milliseconds")


def rank_sql(pct: int, count: str) -> str:
    """The rank, from 1 in ascending order, of the `pct`th percentile of `count` values (an
    SQL expression: a column, a number) by the nearest-rank method, as SQL: ceil(pct * count /
    100), in integers, whose division both databases truncate."""
    return f"(({int(pct)} * {count} + 99) / 100)"


def daily(
    days: Sequence[Day],
    counts: Iterable[Mapping[str, Any]],
    percentiles: Iterable[Mapping[str, Any]],
    monitored: Iterable[Mapping[str, Any]],
    *,
    monitored_from: str,
) -> list[dict[str, Any]]:
    """Each day's entry, oldest first, from the rows the store read: `counts`, a day's
    decisions of one outcome (`day`, `outcome`, `decisions`, `available`); `percentiles`, a
    day's latencies at the percentiles' ranks (`day`, and `p50`, `p95`, `p99`); `monitored`, a
    day's organizations (`day`, `listed`, `done`). A day before `monitored_from` (an ISO date)
    has no monitoring left to tell."""
    by_outcome: dict[str, dict[str, int]] = {}
    available: dict[str, int] = {}
    for row in counts:
        on, outcome = str(row["day"]), str(row["outcome"])
        outcomes = by_outcome.setdefault(on, _no_outcomes())
        outcomes[outcome] = outcomes.get(outcome, 0) + int(row["decisions"])
        available[on] = available.get(on, 0) + int(row["available"])
    latencies = {
        str(row["day"]): {f"p{pct}": float(row[f"p{pct}"]) for pct in PERCENTILES}
        for row in percentiles
    }
    listed = {
        str(row["day"]): {"listed": int(row["listed"]), "done": int(row["done"])}
        for row in monitored
    }
    entries = []
    for day in days:
        outcomes = by_outcome.get(day.date) or _no_outcomes()
        decisions, answered = sum(outcomes.values()), available.get(day.date, 0)
        entries.append(
            {
                "date": day.date,
                "decisions": decisions,
                "available": answered,
                "availability": answered / decisions if decisions else None,
                "latency_ms": latencies.get(
                    day.date, dict.fromkeys(f"p{pct}" for pct in PERCENTILES)
                ),
                "outcomes": outcomes,
                "monitoring": (
                    None
                    if day.date < monitored_from
                    else listed.get(day.date, {"listed": 0, "done": 0})
                ),
            }
        )
    return entries


def _no_outcomes() -> dict[str, int]:
    return {outcome.value: 0 for outcome in Outcome}


def waiting(pending: int, oldest: str | None, now: datetime) -> dict[str, Any]:
    """The decisions that await a person: how many, when the oldest was made (`oldest`, as
    stored), and how many whole minutes it has waited by `now` (null with none)."""
    waited = None
    if oldest is not None:
        seconds = (now - datetime.fromisoformat(oldest)).total_seconds()
        waited = max(0, int(seconds // 60))
    return {"pending": pending, "oldest_at": oldest, "waited_minutes": waited}
