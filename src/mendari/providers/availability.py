# SPDX-License-Identifier: Apache-2.0
"""Opt-in evidence for an individual provider transport (proposed ADR-0032).

The serving path never creates an observation by default. The observer
sees only clock readings and classifications, never request or reply data.
The caller still has to validate a reply before declaring it successful.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from mendari.providers import deadline
from mendari.providers.base import RUN


@dataclass
class Exchange:
    """One logical call, including its retries, scoped to its transport."""

    attempts: int = 0
    started: bool = False
    full_timeout: bool = False

    def finish(
        self,
        began: float | None,
        timeout_s: float,
        bound: float | None,
        timed_out_at: float | None,
    ) -> None:
        self.attempts += 1
        self.full_timeout = False
        if began is None:
            return
        self.started = True
        # The pool wait is outside the attempt. A stop can arrive during
        # the call. Ties and early exceptions carry no service-time evidence.
        end = began + timeout_s
        stop = deadline.stops_at()
        self.full_timeout = (
            timed_out_at is not None
            and timed_out_at >= end > began
            and (bound is None or end < bound)
            and (stop is None or end < stop)
        )


_EXCHANGE: ContextVar[Exchange | None] = ContextVar("provider_attempts", default=None)


@contextmanager
def observe() -> Iterator[Exchange]:
    """Observe one send on the calling thread, without affecting any enclosing call."""
    seen = Exchange()
    token = _EXCHANGE.set(seen if RUN.get() is None else None)
    try:
        yield seen
    finally:
        _EXCHANGE.reset(token)


def observing() -> Exchange | None:
    """A nested evaluation or connection check cannot feed an outer observation."""
    active = _EXCHANGE.get()
    return active if active is not None and RUN.get() is None else None
