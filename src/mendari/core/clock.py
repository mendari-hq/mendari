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
    sleep: Callable[[float], None] | None = None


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
    sleep: Callable[[float], None] | None = None,
) -> Iterator[None]:
    """Use supplied clocks in this context or across workers for one simulation. `sleep`,
    if given, is what waiting on the clock does (`sleep`, below): a simulation's moves its own
    time and hands the run on, where the operating system's would stand still."""
    global _shared
    sources = _Sources(utc, monotonic, chain_uses_clock, sleep)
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


def sleep(seconds: float) -> None:
    """Wait `seconds` on the engine's clock: the operating system's, or what an override gave
    for it (`override`'s `sleep`). What waits between two tries of a write the store refused
    (`core/db.py` `retried`), so that a clock that is moved by hand never waits for real."""
    sources = _local.get() or _shared
    if sources is not None and sources.sleep is not None:
        sources.sleep(seconds)
    else:
        _time.sleep(seconds)


class UncomparableTime(ValueError):
    """A stored time that cannot be set against an instant, and why: it `is not a time`, or it
    `has no offset`."""


def chain_timestamp(previous: str | None, database_now: str) -> str:
    """The time a chained event is stamped with: the database's own (`database_now`), or the
    time of the event before it (`previous`; None for a chain's first) where that is the later
    of the two, so that a chain's time never goes back; under an override that says so
    (`chain_uses_clock`), the engine's clock. A `previous` that cannot be compared raises
    `UncomparableTime`: only an altered database holds one."""
    sources = _local.get() or _shared
    if sources and sources.chain_uses_clock:
        return utc_iso()
    if previous is not None and _instant(previous) > datetime.fromisoformat(database_now):
        return previous
    return database_now


def chain_now(database_now: str) -> str:
    """The time now on the clock the chain is stamped with (`chain_timestamp`): the database's
    own (`database_now`, read in the statement that needs it), or, under an override that says
    so (`chain_uses_clock`), the engine's. What compares a time with the chain's (the log's lag,
    `log.alive`) reads it so, never one machine's clock against another's."""
    sources = _local.get() or _shared
    if sources and sources.chain_uses_clock:
        return utc_iso()
    return database_now


def _instant(stored: str) -> datetime:
    """The instant a stored ISO-8601 time names; `UncomparableTime` where it names none."""
    try:
        instant = datetime.fromisoformat(stored)
    except (TypeError, ValueError):
        raise UncomparableTime("is not a time") from None
    if instant.utcoffset() is None:
        raise UncomparableTime("has no offset")
    return instant


def before(stored: str, cutoff: datetime) -> bool:
    """A known instant strictly earlier than the cutoff, regardless of fractional precision.

    A missing time or offset cannot establish that a retention period has elapsed.
    """
    try:
        return _instant(stored) < cutoff
    except UncomparableTime:
        return False


def zone() -> ZoneInfo:
    return display_timezone()


def today() -> date:
    return utc_now().astimezone(zone()).date()


def local_date(timestamp: str, tz: ZoneInfo | None = None) -> str:
    """The local calendar day (YYYY-MM-DD) of a stored ISO-8601 timestamp with an offset."""
    return datetime.fromisoformat(timestamp).astimezone(tz or zone()).date().isoformat()


def seconds_until_tomorrow() -> int:
    """Whole seconds until the local day changes, when daily budgets and quotas start over (at
    least 1: a `Retry-After`): until the next local midnight, or where a zone's clock is moved
    across one, until the day really changes (`next_day`)."""
    now = utc_now()
    return max(1, math.ceil((next_day(now, zone()) - now).total_seconds()))


def next_day(now: datetime, tz: ZoneInfo) -> datetime:
    """The first instant after `now` (aware) at which the local date in `tz` is a later one than
    it is at `now`, in UTC. Most days that is the next local midnight. A midnight that comes
    twice, the clock put back across it (Antarctica/Casey, 2010-03-04: 02:00 put back to 23:00
    of the day before), is the one still to come; one that never comes, the clock put forward
    over it (America/Sao_Paulo, 2018-11-04: 00:00 to 01:00; Pacific/Apia skipped 2011-12-30),
    is the instant the clock moves."""
    today = now.astimezone(tz).date()
    midnight = datetime.combine(today + timedelta(days=1), time())
    # The instants that read `midnight` with the offset before and after a change (one, on a
    # day with none): `fold` picks which (PEP 495).
    readings = sorted({midnight.replace(tzinfo=tz, fold=fold).astimezone(UTC) for fold in (0, 1)})
    if all(_wall(reading, tz) != midnight for reading in readings):
        return _offset_change(readings[0], readings[-1], tz)  # never read: the clock skips it
    return next((reading for reading in readings if reading > now), readings[-1])


def _wall(instant: datetime, tz: ZoneInfo) -> datetime:
    """What a clock in `tz` reads at `instant`, without its zone."""
    return instant.astimezone(tz).replace(tzinfo=None)


def _offset_change(before: datetime, after: datetime, tz: ZoneInfo) -> datetime:
    """The instant between `before` and `after` (UTC, a whole number of seconds apart) at which
    `tz`'s offset from UTC changes: found to the second, as every change falls on one."""
    offset = before.astimezone(tz).utcoffset()
    while after - before > timedelta(seconds=1):
        middle = before + timedelta(seconds=(after - before) // timedelta(seconds=2))
        if middle.astimezone(tz).utcoffset() == offset:
            before = middle
        else:
            after = middle
    return after
