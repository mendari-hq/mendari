# SPDX-License-Identifier: Apache-2.0
"""An opt-in, per-process admission experiment for the disposable E3 wire server only."""

from __future__ import annotations

import os
import threading
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, cast

from mendari.core import clock
from mendari.server import capacity
from mendari.server.capacity import Kind, ModelWork, Reserved, Shed, Slot
from tests.support import e3_latency_wire as wire
from tests.support.round_trips import RoundTrips, SessionTrips

SUSTAIN_S = 0.025
EXPIRE_S = 0.250
DEMAND_S = 0.100
WAIT_S = 0.0005
WALL_S = 0.004


@dataclass
class Signal:
    """At most one vote per passed guard. Only sessions common to both kinds of offer."""

    reader_wait_s: float = 0
    counter_wait_s: float = 0
    reader_s: float = 0
    counter_s: float = 0

    def observe(self, session: SessionTrips) -> None:
        site = wire._CALLERS.get(session.site)
        wall = session.done - session.asked
        if site == "credential":
            self.reader_wait_s = max(self.reader_wait_s, session.queued_s)
            self.reader_s = max(self.reader_s, wall)
        elif site == "rate":
            self.counter_wait_s = max(self.counter_wait_s, session.queued_s)
            self.counter_s = max(self.counter_s, wall)


@dataclass
class History:
    starts: tuple[float, ...] = ()
    first: float | None = None
    last: float | None = None


def _drop(counts: Counter[str], org: str) -> None:
    counts[org] -= 1
    if not counts[org]:
        del counts[org]


class Adaptive(ModelWork):
    """Keep the shipping hard checks and undo a soft denial before exposing the grant."""

    def __init__(self, total: int, *, per_org: int, several: bool = False):
        super().__init__(total, per_org=per_org, several=several)
        # The outer critical section includes the original ModelWork operation and any
        # rollback. Serialize grant accounting too, never the work or the provider call.
        self._lock = threading.RLock()  # type: ignore[assignment]
        self.local: Counter[str] = Counter()  # includes provisional attribution, no kept hooks
        self.active: Counter[str] = Counter()  # passed guard, currently outside transport
        self.grants: dict[int, tuple[str | None, float]] = {}  # unsettled slots only
        self.confirmed: set[int] = set()  # equal Slot values need independent identities
        self.history: OrderedDict[str, History] = OrderedDict()
        self.hot: OrderedDict[str, float] = OrderedDict()
        self.stats = dict.fromkeys(
            (
                "confirmed",
                "readers",
                "counters",
                "reader_wait",
                "counter_wait",
                "reader_wall",
                "counter_wall",
                "slow",
                "slow_overlap",
                "sustained",
                "providers",
                "shed_reserve",
                "shed_claim",
                "shed_take",
                "at_two",
                "at_three",
            ),
            0,
        )

    def confirm(self, slot: Slot, signal: Signal) -> None:
        """Only after sign-in, key lookup and limits pass. Denials cannot renew pressure."""
        with self._lock:
            org, now = slot.org, clock.monotonic()
            overlap = len(self.confirmed) > self.active[org]
            self.confirmed.add(id(slot))
            self.active[org] += 1
            state = self.history.pop(org, History())
            # Slow sign-ins can finish together or out of order. Date demand at the
            # physical grant and attribute it only to the organization that passed.
            _, granted = self.grants.pop(id(slot))
            state.starts = tuple(sorted((*state.starts, granted))[-3:])
            self.history[org] = state
            if len(self.history) > 2 * (self.total - self.kept):
                evicted, _ = self.history.popitem(last=False)
                self.hot.pop(evicted, None)

            self.stats["confirmed"] += 1
            self.stats["readers"] += int(signal.reader_s > 0)
            self.stats["counters"] += int(signal.counter_s > 0)
            slow = False
            for name, duration, limit in (
                ("reader_wait", signal.reader_wait_s, WAIT_S),
                ("counter_wait", signal.counter_wait_s, WAIT_S),
                ("reader_wall", signal.reader_s, WALL_S),
                ("counter_wall", signal.counter_s, WALL_S),
            ):
                if duration >= limit:
                    self.stats[name] += 1
                    slow = True
            if not slow:
                return
            self.stats["slow"] += 1
            if not overlap:
                return
            self.stats["slow_overlap"] += 1
            if state.last is None or now - state.last >= EXPIRE_S:
                state.first = now
            state.last = now
            if state.first is not None and now - state.first >= SUSTAIN_S:
                self.stats["sustained"] += 1
                self.hot[org] = now
                self.hot.move_to_end(org)
                if len(self.hot) > 2:  # two newest distinct witnesses answer any peer check
                    self.hot.popitem(last=False)

    def _excess(self, org: str, stage: str) -> bool:
        if self.local[org] < 2 or not self.hot:
            return False
        state, now = self.history.get(org), clock.monotonic()
        if not state or len(state.starts) < 3 or now - state.starts[0] >= DEMAND_S:
            return False
        if not any(who != org and 0 <= now - at < EXPIRE_S for who, at in self.hot.items()):
            return False
        peer = len(self.confirmed) > self.active[org]
        if self.local[org] < (2 if peer else 3):
            return False
        self.stats["at_two" if peer else "at_three"] += 1
        self.stats[stage] += 1
        return True

    @staticmethod
    def _shed() -> Shed:
        # The product union is deliberately unchanged. The guard handles any non-grant.
        capacity.count_shed("org_pressure")
        return cast(Shed, "org_pressure")

    def reserve(self, kind: Kind, likely: str | None = None) -> Reserved | Shed:
        with self._lock:
            grant = super().reserve(kind, likely)
            if isinstance(grant, Reserved) and not grant.kept:
                if likely is not None:
                    if self._excess(likely, "shed_reserve"):
                        super().cancel(grant)
                        return self._shed()
                    self.local[likely] += 1
                self.grants[id(grant)] = likely, clock.monotonic()
            return grant

    def _forget(self, reserved: Reserved) -> float | None:
        if reserved.kept:
            return None
        if reserved.likely is not None:
            _drop(self.local, reserved.likely)
        return self.grants.pop(id(reserved))[1]

    def cancel(self, reserved: Reserved) -> None:
        with self._lock:
            super().cancel(reserved)
            self._forget(reserved)

    def _grant(
        self, slot: Slot | Shed, stage: str, *, matched: bool = False, granted: float | None = None
    ) -> Slot | Shed:
        if isinstance(slot, Slot) and not slot.kept:
            if not matched and self._excess(slot.org, stage):
                super().release(slot)
                return self._shed()
            self.local[slot.org] += 1
            self.grants[id(slot)] = slot.org, clock.monotonic() if granted is None else granted
        return slot

    def claim(self, reserved: Reserved, org: str) -> Slot | Shed:
        with self._lock:
            slot = super().claim(reserved, org)  # always recheck the authenticated hard share
            granted = self._forget(reserved)
            return self._grant(slot, "shed_claim", matched=reserved.likely == org, granted=granted)

    def take(self, org: str, *, kind: Kind) -> Slot | Shed:
        with self._lock:
            return self._grant(super().take(org, kind=kind), "shed_take")

    def _leave(self, slot: Slot) -> None:
        _drop(self.local, slot.org)
        if id(slot) in self.confirmed:
            self.confirmed.remove(id(slot))
            _drop(self.active, slot.org)

    def release(self, slot: Slot) -> None:
        with self._lock:
            super().release(slot)
            if not slot.kept:
                self.grants.pop(id(slot), None)  # a later limit refused it before confirm
                self._leave(slot)

    @contextmanager
    def provider(self, slot: Slot) -> Iterator[None]:
        with self._lock:
            self.stats["providers"] += 1
            self._leave(slot)
        try:
            yield
        finally:
            # Resume even above the target. No new admission decision on paid work.
            with self._lock:
                self.local[slot.org] += 1
                self.active[slot.org] += 1
                self.confirmed.add(id(slot))


class Recent(Adaptive):
    """Compare early admission at a busy owner with the previous reactive control."""

    def __init__(self, total: int, *, per_org: int, several: bool, width: int):
        if width not in (2, 3):
            raise ValueError("expected two or three local grants")
        super().__init__(total, per_org=per_org, several=several)
        self.width = width
        self.stats["recent_limit"] = width

    def _excess(self, org: str, stage: str) -> bool:
        if self.local[org] < self.width:
            return False
        now = clock.monotonic()
        # Provisional demand can restrict only that same hinted organization.
        # Only a confirmed grant can supply evidence of another caller.
        history = self.history.get(org)
        confirmed = sum(0 <= now - at < DEMAND_S for at in history.starts) if history else 0
        tentative = sum(who == org and 0 <= now - at < DEMAND_S for who, at in self.grants.values())
        if confirmed + tentative < 3:
            return False
        if not any(
            who != org and 0 <= now - state.starts[-1] < 0.5 for who, state in self.history.items()
        ):
            return False
        self.stats[stage] += 1
        self.stats["at_two" if self.width == 2 else "at_three"] += 1
        return True


def install(
    meter: str,
    counter: RoundTrips | None,
    limits: dict[str, Any],
    patch: Callable[[Any, str, Any], None] = setattr,
) -> None:
    """After the wire observer, before app creation. Only the trial imports this hook."""
    enabled = os.environ.get("MENDARI_TEST_E3_PRESSURE")
    if enabled is None:
        return
    if (
        enabled not in ("1", "recent-2", "recent-3")
        or meter != "wire"
        or counter is None
        or not counter.lightweight
    ):
        raise ValueError("select pressure 1, recent-2 or recent-3 with --wire --lightweight")

    from mendari.providers import http
    from mendari.server import app, guard

    def create(total: int, *, per_org: int | None, several: bool = False) -> ModelWork:
        if per_org is None or total - capacity.cds_slots(total) < 2:
            return ModelWork(total, per_org=per_org, several=several)
        work = (
            Adaptive(total, per_org=per_org, several=several)
            if enabled == "1"
            else Recent(total, per_org=per_org, several=several, width=int(enabled[-1]))
        )
        limits["pressure"] = work.stats
        return work

    measuring: ContextVar[Signal | None] = ContextVar("e3_guard", default=None)
    current: ContextVar[tuple[Adaptive, Slot] | None] = ContextVar("e3_work", default=None)
    admit, post = guard.run_in_threadpool, http._post_once

    def observed(session: SessionTrips) -> None:
        if (signal := measuring.get()) is not None:
            signal.observe(session)

    async def admitted(fn: Any, request: Any) -> Any:
        signal = Signal()
        token = measuring.set(signal)
        try:
            refusal = await admit(fn, request)
        finally:
            measuring.reset(token)
        slot = getattr(request.state, "model_slot", None)
        work = request.app.state.model_work
        if refusal is None and isinstance(work, Adaptive) and slot is not None and not slot.kept:
            work.confirm(slot, signal)
            # guard.to_its_threads_end gives each request its own task. AnyIO copies that
            # context to the route worker and drains it before the original guard releases.
            current.set((work, slot))
        return refusal

    def attempt(*args: Any, **kwargs: Any) -> Any:
        bound = current.get()
        if bound is None:
            return post(*args, **kwargs)
        work, slot = bound
        with work.provider(slot):
            return post(*args, **kwargs)

    counter.listen(observed)
    patch(app, "ModelWork", create)
    patch(guard, "run_in_threadpool", admitted)
    patch(http, "_post_once", attempt)
