# SPDX-License-Identifier: Apache-2.0
"""Dates as people see them, in the deployment's time zone (see `settings.display_timezone`).

Stored timestamps stay UTC ISO-8601: the audit hash chain covers them, and APIs and FHIR expect
unambiguous instants. Only calendar days ("today", "which day was this decision") and displayed
times use the local zone, so a decision at 9 PM Eastern counts on that Eastern day.
"""

from __future__ import annotations

import math
import time as _time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from threading import RLock
from typing import Literal
from zoneinfo import ZoneInfo

from mendari.settings import display_timezone


@dataclass(frozen=True)
class _Sources:
    utc: Callable[[], datetime]
    monotonic: Callable[[], float]
    chain_uses_clock: bool


_local: ContextVar[_Sources | None] = ContextVar("mendari_clock", default=None)
_shared: _Sources | None = None
_shared_lock = RLock()


@contextmanager
def override(
    *,
    utc: Callable[[], datetime],
    monotonic: Callable[[], float],
    chain_uses_clock: bool = False,
    process_wide: bool = False,
) -> Iterator[None]:
    """Use supplied clocks in this context or across workers for one simulation."""
    global _shared
    sources = _Sources(utc, monotonic, chain_uses_clock)
    if process_wide:
        if not _shared_lock.acquire(blocking=False):
            raise RuntimeError("another thread owns the process-wide clock")
        previous, _shared = _shared, sources
        try:
            yield
        finally:
            _shared = previous
            _shared_lock.release()
    else:
        token = _local.set(sources)
        try:
            yield
        finally:
            _local.reset(token)


def utc_now() -> datetime:
    sources = _local.get() or _shared
    if sources is None:
        return datetime.now(UTC)
    value = sources.utc()
    if value.utcoffset() is None:
        raise ValueError("a clock override must supply an aware datetime")
    return value.astimezone(UTC)


def utc_iso(timespec: Literal["milliseconds", "seconds"] = "milliseconds") -> str:
    return utc_now().isoformat(timespec=timespec)


def epoch_s() -> float:
    return utc_now().timestamp() if _local.get() or _shared else _time.time()


def epoch_ms() -> int:
    return int(epoch_s() * 1000)


def monotonic() -> float:
    sources = _local.get() or _shared
    return sources.monotonic() if sources else _time.monotonic()


def perf_counter() -> float:
    sources = _local.get() or _shared
    return sources.monotonic() if sources else _time.perf_counter()


def chain_timestamp(previous: str | None, database_now: str) -> str:
    sources = _local.get() or _shared
    if sources and sources.chain_uses_clock:
        return utc_iso()
    if previous and datetime.fromisoformat(previous) > datetime.fromisoformat(database_now):
        return previous
    return database_now


def zone() -> ZoneInfo:
    return display_timezone()


def today() -> date:
    return utc_now().astimezone(zone()).date()


def local_date(timestamp: str, tz: ZoneInfo | None = None) -> str:
    """The local calendar day (YYYY-MM-DD) of a stored ISO-8601 timestamp with an offset."""
    return datetime.fromisoformat(timestamp).astimezone(tz or zone()).date().isoformat()


def seconds_until_tomorrow() -> int:
    """Whole seconds until the next local midnight, when daily budgets and quotas start over
    (at least 1: a `Retry-After`)."""
    now = utc_now().astimezone(zone())
    midnight = datetime.combine(now.date() + timedelta(days=1), time(), tzinfo=zone())
    # In UTC: the same zone on both sides would subtract wall-clock times, wrong on DST days.
    return max(1, math.ceil((midnight.astimezone(UTC) - now.astimezone(UTC)).total_seconds()))
