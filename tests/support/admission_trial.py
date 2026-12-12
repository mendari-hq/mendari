# SPDX-License-Identifier: Apache-2.0
"""E3 admission replay, entirely in memory. Time is in integer microseconds.

The real ModelWork owns each physical slot and all ordinary refusals. A single
event loop serializes offers, simulated sign-ins and releases, including ties.
There is no service, timer, sleep, queue of waiting work or database.
"""

from __future__ import annotations

import heapq
from collections import Counter, OrderedDict
from dataclasses import dataclass
from itertools import islice
from typing import Literal

from mendari.server.capacity import Kind, ModelWork, Reserved, Seen, Slot

MS = 1000
SECOND = 1000 * MS
RECENT = 100 * MS
PEER = 500 * MS
# Batch 8 observed saturation at about eight concurrent decisions on one install.
# A sensitivity check, not an estimate of reader or writer utilization.
PRESSURE_CALLS = 8
PRESSURE_US = 100 * MS
Outcome = Literal["work", "auth", "limit", "replay", "cancel"]
Pressure = Literal["occupancy", "denials"]


@dataclass(frozen=True)
class Limits:
    total: int = 32
    per_org: int | None = 16
    several: bool = False
    multi_tenant: bool = True


@dataclass(frozen=True)
class Policy:
    """A pressure condition can restrict an enabled burst rule. It never sheds by itself."""

    spare: bool = False
    burst: int = 0  # H, 0 disables the burst rule
    pressure: Pressure | None = None


DEFAULTS = Limits()
CONTROL = Policy()


@dataclass(frozen=True)
class Offer:
    at: int
    org: str
    duration: int
    keyed: bool = False  # fresh idempotency key, independent of the API credential
    worker: int = 0
    credential: str | None = None
    kind: Kind = "work"
    lookup: int = 0
    outcome: Outcome = "work"


@dataclass(frozen=True)
class Result:
    ordinal: int
    offer: Offer
    reason: str
    stage: str
    occupied: int  # shared slots held by others, including reservations
    ended: int


@dataclass
class Cost:
    checks: int = 0
    rollbacks: int = 0
    history_peak: int = 0
    evictions: int = 0
    provisional_peak: int = 0
    pressure_episodes: int = 0
    shortest_pressure_us: int | None = None  # at an actual burst refusal
    shortest_denials_us: int | None = None


@dataclass
class Run:
    results: tuple[Result, ...]
    costs: dict[int, Cost]


class _Rule:
    """Only shared work reaches this experiment. Held hooks still count to ModelWork's share."""

    def __init__(self, policy: Policy, shared: int):
        self.policy = policy
        self.shared = shared
        self.cost = Cost()
        self.held: Counter[str] = Counter()
        self.active = 0
        self.since: int | None = None
        self.provisional: dict[str, dict[int, int]] = {}
        self.pending_count = 0
        # In confirmation order, storing the last pass and the three latest *grant* times.
        self.history: OrderedDict[str, tuple[int, tuple[int, ...]]] = OrderedDict()
        self.denials: dict[str, tuple[int, int]] = {}  # subset of history, first and latest

    def denied(self, org: str, now: int) -> None:
        """Only an ordinary slot/share refusal can extend evidence of unmet demand."""
        if self.policy.pressure != "denials" or self.since is None or org not in self.history:
            return
        first, last = self.denials.get(org, (now, now))
        if first < self.since or now - last >= PRESSURE_US:
            first = now
        self.denials[org] = first, now

    def check(self, org: str, now: int) -> str | None:
        self.cost.checks += 1
        pending = self.provisional.get(org, {})
        n = self.held[org] + len(pending)
        if self.policy.spare and n >= self.shared - 1:
            return "org_spare"
        if not self.policy.burst or n < self.policy.burst:
            return None
        if self.policy.pressure and (self.since is None or now - self.since < PRESSURE_US):
            return None
        # The last distinct peer, if any, is one of the two newest entries.
        peer = next((p for p in reversed(self.history) if p != org), None)
        if peer is None or now - self.history[peer][0] >= PEER:
            return None
        confirmed = self.history.get(org, (0, ()))[1]
        recent = sum(now - t < RECENT for t in confirmed)
        recent += sum(now - t < RECENT for t in islice(reversed(pending.values()), 3))
        if recent < 3:
            return None
        if self.policy.pressure == "denials":
            first, last = self.denials.get(org, (now, now))
            span = last - first
            if (
                self.since is None
                or first < self.since
                or span < PRESSURE_US
                or now - last >= PRESSURE_US
            ):
                return None
            previous = self.cost.shortest_denials_us
            self.cost.shortest_denials_us = span if previous is None else min(span, previous)
        if self.since is not None:
            age = now - self.since
            shortest = self.cost.shortest_pressure_us
            self.cost.shortest_pressure_us = age if shortest is None else min(age, shortest)
        return "org_burst"

    def forget(self, org: str, i: int) -> None:
        pending = self.provisional[org]
        del pending[i]
        self.pending_count -= 1
        if not pending:
            del self.provisional[org]

    def start(self, org: str, granted: int, now: int) -> None:
        self.held[org] += 1
        if self.policy.pressure:
            self.active += 1
            if self.active == PRESSURE_CALLS:
                self.since = now
                self.cost.pressure_episodes += 1
        if not self.policy.burst:
            return
        _, previous = self.history.pop(org, (0, ()))
        if len(self.history) == self.shared * 2:
            evicted, _ = self.history.popitem(last=False)
            self.denials.pop(evicted, None)
            self.cost.evictions += 1
        self.history[org] = now, tuple(sorted((*previous, granted))[-3:])
        self.cost.history_peak = max(self.cost.history_peak, len(self.history))

    def finish(self, org: str) -> None:
        if self.policy.pressure:
            self.active -= 1
            if self.active < PRESSURE_CALLS:
                self.since = None
        self.held[org] -= 1
        if not self.held[org]:
            del self.held[org]


class _Worker:
    def __init__(self, limits: Limits, policy: Policy):
        self.work = ModelWork(limits.total, per_org=limits.per_org, several=limits.several)
        self.seen = Seen()
        shared = limits.total - self.work.kept
        enabled = limits.multi_tenant and limits.per_org is not None and shared >= 2
        self.rule = _Rule(policy, shared) if enabled and (policy.spare or policy.burst) else None
        # Reserved and Slot compare by value. Use the offer's ordinal for identity.
        self.pending: dict[int, Reserved] = {}
        self.running: dict[int, Slot] = {}

    def arrive(self, i: int, o: Offer) -> Result | None:
        likely = self.seen.of(o.credential)
        if likely is not None:
            before = self.work._shared
            reserved = self.work.reserve(o.kind, likely)
            if not isinstance(reserved, Reserved):
                if self.rule and o.kind == "work":
                    self.rule.denied(likely, o.at)
                return Result(i, o, reserved, "reserve", before, o.at)
            # Make the ordinary decision first. Undo a denied grant in this same
            # event, before any other event can observe it or sign-in can start.
            rule = self.rule
            if rule and not reserved.kept:
                reason = rule.check(likely, o.at)
                if reason:
                    self.work.cancel(reserved)
                    rule.cost.rollbacks += 1
                    return Result(i, o, reason, "reserve", before, o.at)
                rule.provisional.setdefault(likely, {})[i] = o.at
                rule.pending_count += 1
                rule.cost.provisional_peak = max(rule.cost.provisional_peak, rule.pending_count)
            self.pending[i] = reserved
        return None

    def authenticate(self, i: int, o: Offer) -> Result:
        now = o.at + o.lookup
        reserved = self.pending.pop(i, None)
        rule = self.rule
        if rule and reserved and not reserved.kept:
            assert reserved.likely is not None
            rule.forget(reserved.likely, i)
        before = self.work._shared - int(bool(reserved and not reserved.kept and self.work.total))
        if o.outcome in ("auth", "cancel", "replay"):
            if reserved:
                self.work.cancel(reserved)
            return Result(i, o, o.outcome, "lookup", before, now)
        self.seen.saw(o.credential, o.org)
        stage = "claim" if reserved else "take"
        slot = self.work.claim(reserved, o.org) if reserved else self.work.take(o.org, kind=o.kind)
        if not isinstance(slot, Slot):
            if rule and o.kind == "work":
                rule.denied(o.org, now)
            return Result(i, o, slot, stage, before, now)
        if rule and not slot.kept and (not reserved or reserved.likely != o.org):
            reason = rule.check(o.org, now)
            if reason:
                self.work.release(slot)
                rule.cost.rollbacks += 1
                return Result(i, o, reason, stage, before, now)
        if o.outcome == "limit":
            self.work.release(slot)
            return Result(i, o, "limit", "limits", before, now)
        if rule and not slot.kept:
            rule.start(o.org, o.at if reserved else now, now)
        self.running[i] = slot
        return Result(i, o, "served", stage, before, now + o.duration)

    def finish(self, i: int) -> None:
        slot = self.running.pop(i)
        self.work.release(slot)
        if self.rule and not slot.kept:
            self.rule.finish(slot.org)

    def check_drained(self) -> None:
        assert not self.running and not self.pending
        assert not self.work._pending and not self.work._by_org
        assert self.work.held() == self.work._shared == self.work._hooks == 0
        if self.rule:
            assert not self.rule.provisional and not self.rule.held
            assert self.rule.pending_count == 0
            assert self.rule.cost.provisional_peak <= self.rule.shared
            assert self.rule.active == 0 and self.rule.since is None
            assert self.rule.denials.keys() <= self.rule.history.keys()


def replay(offers: tuple[Offer, ...], policy: Policy = CONTROL, limits: Limits = DEFAULTS) -> Run:
    """At a tie, release completed work, finish earlier lookups, then admit in input order."""
    workers = {w: _Worker(limits, policy) for w in sorted({o.worker for o in offers})}
    results: dict[int, Result] = {}
    events: list[tuple[int, bool, int]] = []  # time, lookup (release sorts first), ordinal

    def authenticate(i: int) -> None:
        o = offers[i]
        result = workers[o.worker].authenticate(i, o)
        results[i] = result
        if result.reason == "served":
            heapq.heappush(events, (result.ended, False, i))

    def drain(until: int | None) -> None:
        while events and (until is None or events[0][0] <= until):
            _, lookup, i = heapq.heappop(events)
            if lookup:
                authenticate(i)
            else:
                workers[offers[i].worker].finish(i)

    for i, o in enumerate(offers):
        if o.duration <= 0 or o.lookup < 0 or (i and o.at < offers[i - 1].at):
            raise ValueError("expected ordered offers, positive work and nonnegative lookups")
        drain(o.at)
        refusal = workers[o.worker].arrive(i, o)
        if refusal:
            results[i] = refusal
        elif o.lookup:
            heapq.heappush(events, (o.at + o.lookup, True, i))
        else:
            authenticate(i)
    drain(None)
    for worker in workers.values():
        worker.check_drained()
    costs = {w: worker.rule.cost if worker.rule else Cost() for w, worker in workers.items()}
    return Run(tuple(results[i] for i in range(len(offers))), costs)
