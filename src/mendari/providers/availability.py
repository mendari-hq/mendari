# SPDX-License-Identifier: Apache-2.0
"""Opt-in evidence for an individual provider transport (proposed ADR-0032).

The serving path never creates an observation by default. The observer
sees only clock readings and classifications, never request or reply data.
The caller still has to validate a reply before declaring it successful.
"""

from __future__ import annotations

import hashlib
import math
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal

from mendari.core import clock, ids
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


# Offline policy experiment. No serving entry point constructs a table.
_LIMIT = 1024
_WINDOW = 60.0
_COOLDOWN = 10.0
_THRESHOLD = 3
_Mode = Literal["closed", "probe", "refused", "untracked"]


@dataclass
class _Entry:
    touched: float
    epoch: int = 0
    active: int = 0
    until: float | None = None
    probing: bool = False
    failures: dict[bytes, float] = field(default_factory=dict, repr=False)

    def expired(self, now: float) -> bool:
        # An unsent probe is activity even when the cooldown has already
        # elapsed. The next caller still gets only one probe.
        at = self.touched if self.until is None else max(self.touched, self.until)
        return not self.active and now >= at + _WINDOW


@dataclass
class Permit:
    """One ordinary call. Its helper measures transport. The coordinator validates it."""

    tracked: bool
    exchange: Exchange | None = field(default=None, init=False)
    valid: bool = field(default=False, init=False)
    _taken: bool = field(default=False, init=False)
    _returned: bool = field(default=False, init=False)
    _done: bool = field(default=False, init=False)

    @contextmanager
    def transport(self) -> Iterator[None]:
        """Enter at the logical send, after preflight and quota admission.

        A local pool refusal can count as a metered send without starting
        an attempt clock. It is inconclusive for remote availability.
        """
        if self._done or self._taken:
            raise RuntimeError("provider permit has already been used")
        self._taken = True
        if self.tracked:
            with observe() as evidence:
                self.exchange = evidence
                yield
        else:
            yield
        self._returned = True

    def accept(self) -> None:
        """Only the provider adapter can confirm a valid reply after parsing it."""
        if (
            self._done
            or self.valid
            or not self._returned
            or (
                self.tracked
                and (not self.exchange or not self.exchange.started or self.exchange.full_timeout)
            )
        ):
            raise RuntimeError("no completed provider response to accept")
        self.valid = True


@dataclass
class _Grant:
    mode: _Mode
    entry: _Entry | None = None
    epoch: int = 0
    calls: list[Permit] = field(default_factory=list, repr=False)


class Window:
    """The coordinator's grants for one logical decision, stable through all its draws."""

    def __init__(self, table: CircuitTable | None, decision: bytes):
        self._table = table
        self._decision = decision
        self._grants: dict[bytes, _Grant] = {}
        self.events: Counter[str] = Counter()
        self._closed = False

    def admit(self, key: bytes) -> Permit | None:
        """A refusal precedes any budget or quota charge. A probe admits a single draw."""
        if self._closed:
            raise RuntimeError("decision already ended")
        if self._table is None or RUN.get() is not None:
            return Permit(False)
        grant = self._grants.get(key)
        if grant is None:
            grant = self._grants[key] = self._table._take(key)
            if grant.mode != "closed":
                self.events[grant.mode] += 1
        if grant.mode == "refused" or (grant.mode == "probe" and grant.calls):
            return None
        call = Permit(grant.entry is not None)
        grant.calls.append(call)
        return call

    def _settle(self) -> None:
        self._closed = True
        if self._table is None:
            return
        for grant in self._grants.values():
            # Callers have joined all started helpers. No transport, parsing or
            # callback runs under the table lock.
            for call in grant.calls:
                call._done = True
            if grant.entry is None:
                continue
            sent = [call for call in grant.calls if call._taken]
            valid = any(call.valid for call in sent)
            failed = bool(sent) and all(
                call.exchange is not None and call.exchange.full_timeout for call in sent
            )
            event = self._table._finish(grant, self._decision, bool(sent), valid, failed)
            if event:
                self.events[event] += 1
        self._grants.clear()


class CircuitTable:
    """One process's bounded trial table. All stored identities are opaque."""

    def __init__(self, *, limit: int = _LIMIT) -> None:
        if type(limit) is not int or not 1 <= limit <= _LIMIT:
            raise ValueError("invalid circuit capacity")
        self._limit = limit
        self._lock = threading.Lock()
        self._entries: dict[bytes, _Entry] = {}
        self._salt = ids.token_bytes(32)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def _digest(self, *fields: str) -> bytes:
        digest = hashlib.blake2b(key=self._salt, digest_size=32)
        for value in fields:
            body = value.encode("utf-8")
            digest.update(len(body).to_bytes(4, "big"))
            digest.update(body)
        return digest.digest()

    def subject(
        self,
        org: str,
        provider: Literal["agent", "llm"],
        origin: str,
        identity: tuple[str, ...],
        timeout_s: float,
    ) -> bytes:
        """Use the verified organization, resolved origin and configured service identity."""
        if (
            not org
            or not origin
            or not identity
            or not all(identity)
            or provider not in ("agent", "llm")
            or type(timeout_s) not in (int, float)
            or not math.isfinite(timeout_s)
            or timeout_s <= 0
        ):
            raise ValueError("incomplete circuit identity")
        return self._digest("service", org, provider, origin, float(timeout_s).hex(), *identity)

    @contextmanager
    def decision(self, identifier: str) -> Iterator[Window]:
        if RUN.get() is None:
            window = Window(self, self._digest("decision", identifier))
        else:
            window = Window(None, b"")
        try:
            yield window
        finally:
            window._settle()

    def _take(self, key: bytes) -> _Grant:
        if type(key) is not bytes or len(key) != 32:
            raise ValueError("invalid circuit subject")
        with self._lock:
            now = clock.monotonic()
            entry = self._entries.get(key)
            if entry is None or entry.expired(now):
                if entry is None and len(self._entries) >= self._limit:
                    stale = next((k for k, v in self._entries.items() if v.expired(now)), None)
                    if stale is None:
                        return _Grant("untracked")
                    del self._entries[stale]
                self._entries[key] = entry = _Entry(now)
            if entry.until is not None:
                if entry.probing or now < entry.until:
                    return _Grant("refused")
                entry.probing = True
            entry.active += 1
            return _Grant("probe" if entry.probing else "closed", entry, entry.epoch)

    def _finish(
        self, grant: _Grant, decision: bytes, sent: bool, valid: bool, failed: bool
    ) -> str | None:
        entry = grant.entry
        assert entry is not None
        with self._lock:
            entry.active -= 1
            if entry.epoch != grant.epoch:
                return None
            now = entry.touched = clock.monotonic()
            if grant.mode == "probe":
                entry.probing = False
                if not sent:
                    return None
                entry.epoch += 1
                entry.until = None if valid else now + _COOLDOWN
                return "close" if valid else "reopen"
            if valid:
                entry.failures.clear()
            elif failed:
                entry.failures = {k: at for k, at in entry.failures.items() if now < at + _WINDOW}
                entry.failures.setdefault(decision, now)
                if len(entry.failures) == _THRESHOLD:
                    entry.failures.clear()
                    entry.epoch += 1
                    entry.until = now + _COOLDOWN
                    return "open"
            return None
