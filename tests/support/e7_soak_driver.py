# SPDX-License-Identifier: Apache-2.0
"""Pace the E7 plan in real time against one dispatcher, and score what came back.

`drive` is the open loop: it sends every offer at its own due instant from a pool of workers,
whatever the answers do, and is the scorer's one consumer. `Lane` puts the mixed control's
serial adapter (`e7_mixed.Trial`) behind it with the jobs the plan names. `development` is the
only run offered here: minutes, on a private SQLite copy, never a qualification.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from fractions import Fraction
from queue import Empty, SimpleQueue
from typing import Any, Protocol
from unittest.mock import patch

from tests.support.bench_data import JSON, check_notes, peak_bytes
from tests.support.bench_data_fixture import _row_digest, count, require
from tests.support.bench_mounted import Copy
from tests.support.bench_scale_limits import Stopped
from tests.support.e7_soak import Observation, Sample, Scorer
from tests.support.e7_soak_plan import MINUTE, NS, Minute, Offer, Plan

FORMAT = "mendari.soak-driver/1"
WORKERS = 8
# The control's fixture bounds the load, not this machine: an organization keeps at most 20
# sites for good and a person 500 decisions a day, and the hot owner takes four offers in five.
# 300 offers register 15 sites and make 240 decisions, setup included, across every owner.
MOST_OFFERS = 300
DEVELOPMENT_MINUTES = (5, 10)  # whole five-minute windows only, as the scorer reads them
# What a process may hold open at rest beyond its start: pooled SQLite handles come and go.
DESCRIPTORS = 64


# -- the open loop -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Answer:
    """An offer's end. No observation: its deadline had passed before a worker was free."""

    minute: int
    observation: Observation | None


@dataclass(frozen=True, slots=True)
class Witnessed:
    minute: int
    sample: Sample | None


@dataclass(frozen=True, slots=True)
class Worked:
    """A job's end, kept or failed: its name stays with the witness until the sample."""


Event = Answer | Witnessed | Worked
Inbox = SimpleQueue[Event]


class Clock(Protocol):
    """One monotonic nanosecond clock for the run. `running` is how many tasks have a thread,
    for a clock that moves only when nothing does."""

    @property
    def name(self) -> str: ...
    def now(self) -> int: ...
    def receive(self, inbox: Inbox, until: int, running: int) -> Event | None: ...


class Monotonic:
    name = "monotonic"

    def now(self) -> int:
        return time.monotonic_ns()

    def receive(self, inbox: Inbox, until: int, running: int) -> Event | None:
        """The next event, or None once `until` has come."""
        left = until - self.now()
        try:
            return inbox.get(timeout=left / NS) if left > 0 else inbox.get_nowait()
        except Empty:
            return None


class Witness(Protocol):
    """Everything the scorer is told besides the replies. One thread calls it, in order."""

    def job(self, name: str, minute: Minute) -> None: ...
    def sample(self, minute: Minute, jobs: tuple[str, ...], violations: set[str]) -> Sample: ...


@dataclass(frozen=True, slots=True)
class Driven:
    score: JSON
    offered: int
    answered: int
    stopped: bool
    complete: bool  # every minute sent and sealed, and nothing sent is still out
    elapsed_ns: int


class _Run:
    def __init__(
        self,
        plan: Plan,
        dispatch: Callable[[Offer], Observation],
        witness: Witness,
        clock: Clock,
        workers: int,
        deadline_ns: int,
        stop: threading.Event,
        processes: int = 1,
        only: range | None = None,
    ):
        self.plan, self.dispatch, self.witness, self.clock = plan, dispatch, witness, clock
        self.workers, self.deadline, self.stop = workers, deadline_ns, stop
        self.score = Scorer(plan, processes=processes, deadline_ns=deadline_ns)
        self.inbox: Inbox = SimpleQueue()
        self.out: Counter[int] = Counter()  # offers sent, by minute, whose end is not known
        self.samples: dict[int, Sample | None] = {}
        self.sealed = self.ended = self.offered = self.answered = self.chores = 0
        self.jobs: list[str] = []  # both only on the witness's thread
        self.violations: set[str] = set()
        self.only = range(plan.total_minutes) if only is None else only
        if not self.only or self.only.step != 1 or self.only[-1] >= plan.total_minutes:
            raise ValueError("invalid minutes")
        for _ in range(self.only.start):
            self.score.close_minute(None)
            self.sealed = self.ended = self.sealed + 1

    # On a worker's thread.
    def send(self, offer: Offer) -> None:
        sent, observation = self.clock.now(), None
        if sent - offer.due_ns < self.deadline:
            try:
                observation = self.dispatch(offer)
            except Exception:
                # Nothing of the error may leave: the scorer charges an offer with no answer.
                observation = Observation(
                    offer.minute,
                    offer.slot,
                    offer.due_ns,
                    offer.operation,
                    offer.owner,
                    sent,
                    self.clock.now(),
                    0,
                    False,
                )
        self.inbox.put(Answer(offer.minute, observation))

    # On the witness's thread.
    def work(self, name: str, minute: Minute) -> None:
        try:
            self.witness.job(name, minute)
        except Exception:
            self.violations.add("failed_job")
        else:
            self.jobs.append(name)
        self.inbox.put(Worked())

    def take(self, minute: Minute) -> None:
        jobs, violations = tuple(self.jobs), self.violations
        self.jobs, self.violations = [], set()
        try:
            sample = self.witness.sample(minute, jobs, violations)
        except Exception:
            sample = None
        self.inbox.put(Witnessed(minute.index, sample))

    # On the caller's: the schedule, and the scorer's only consumer.
    def settle(self, event: Event) -> None:
        if not isinstance(event, Answer):
            self.chores -= 1
            if isinstance(event, Witnessed):
                self.samples[event.minute] = event.sample
            return
        self.out[event.minute] -= 1
        if event.observation is not None:
            # Status 0 is a call that failed: charged by the scorer, and no answer.
            self.answered += event.observation.status != 0
            self.score.observe(event.observation)

    def limit(self) -> int:
        """When the oldest open minute is sealed with whatever is in."""
        return self.plan.minute(self.sealed).end_ns + self.deadline

    def seal(self) -> None:
        while self.sealed < self.ended:
            i = self.sealed
            whole = i in self.samples and not self.out[i]
            if not whole and self.clock.now() < self.limit():
                return
            self.score.close_minute(self.samples.pop(i, None))
            self.sealed += 1

    def waiting(self) -> bool:
        return self.sealed < self.ended or self.chores > 0 or any(self.out.values())

    def chore(self, pool: ThreadPoolExecutor, task: Callable[..., None], *args: Any) -> None:
        self.chores += 1
        pool.submit(task, *args)

    def reach(self, until: int, *, drained: bool = False) -> None:
        """Consume until the instant has come or, to drain, until nothing more is awaited."""
        while not drained or self.waiting():
            due = min(until, self.limit()) if self.sealed < self.ended else until
            running = min(self.out.total(), self.workers) + min(self.chores, 1)
            event = self.clock.receive(self.inbox, due, running)
            if event is not None:
                self.settle(event)
            self.seal()
            if event is None and self.clock.now() >= until:
                return

    def run(self) -> Driven:
        plan, start = self.plan, self.clock.now()
        pool = ThreadPoolExecutor(self.workers, "offer")
        chores = ThreadPoolExecutor(1, "witness")
        last = plan.minute(self.only.start).start_ns
        try:
            for i in self.only:
                minute = plan.minute(i)
                self.reach(minute.start_ns)
                if self.stop.is_set():
                    break
                for n, offer in enumerate(plan.offers(i)):
                    self.reach(offer.due_ns)
                    if self.stop.is_set():
                        break
                    self.out[i] += 1
                    self.offered += 1
                    last = offer.due_ns
                    pool.submit(self.send, offer)
                    # Behind the minute's first offer, which a job on one lane would hold up.
                    for name in minute.jobs if n == 0 else ():
                        self.chore(chores, self.work, name, minute)
                self.reach(minute.end_ns)
                if self.stop.is_set():
                    break
                last = minute.end_ns
                self.ended += 1
                self.chore(chores, self.take, minute)
            self.reach(last + self.deadline, drained=True)
            complete = self.sealed == plan.total_minutes and not self.waiting()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            chores.shutdown(wait=False, cancel_futures=True)
        return Driven(
            self.score.finish(),
            self.offered,
            self.answered,
            self.stop.is_set(),
            complete,
            self.clock.now() - start,
        )


def drive(
    plan: Plan,
    dispatch: Callable[[Offer], Observation],
    witness: Witness,
    *,
    clock: Clock,
    workers: int = WORKERS,
    deadline_ns: int = MINUTE,
    stop: threading.Event | None = None,
    processes: int = 1,
    only: range | None = None,
) -> Driven:
    """Send exactly `plan.offers`, each no earlier than its absolute due instant and in due
    order, never waiting for an answer, then seal each minute once its answers and its sample
    are in, or its deadline has come. `stop` ends the sending: the scorer charges the rest.
    `processes`: how many serving processes each sample holds the memory of. `only`: these
    minutes of the plan alone. The scorer charges every other, so such a run is never complete."""
    return _Run(
        *(plan, dispatch, witness, clock, workers, deadline_ns, stop or threading.Event()),
        *(processes, only),
    ).run()


# -- the mixed control behind it ---------------------------------------------------------------


class _Timed:
    """The first request's start and the last one of the mix's end, on the caller's clock, the
    evidence for each included: that is the rate one lane can be asked to keep."""

    def __init__(self, trial: Any, clock: Clock):
        self.trial, self.clock, self.times = trial, clock, [clock.now()]

    def dispatch(self, offer: Offer) -> Observation:
        if len(self.times) == 1:
            self.times[0] = self.clock.now()
        reply: Observation = self.trial.dispatch(offer)
        self.times.append(self.clock.now())
        return reply

    def finish(self) -> dict[str, int]:
        counts: dict[str, int] = self.trial.finish()
        return counts


def measure(clone: Copy, clock: Clock) -> tuple[Fraction, JSON]:
    """Requests a second of the exact mix, unpaced, and the whole control's own evidence."""
    from tests.support.e7_mixed import control_offers, mixed
    from tests.support.mixed_control import WORK, check

    offers = control_offers()
    with mixed(clone, offers, clock_ns=clock.now) as trial:
        timed = _Timed(trial, clock)
        control = check(timed, offers)
    work = sum(WORK.values())
    elapsed = timed.times[work] - timed.times[0]
    require(elapsed > 0, "no capacity measured")
    return Fraction(work * NS, elapsed), control


def ceiling(minutes: int) -> Fraction:
    """The capacity whose 60% offers MOST_OFFERS over these steady minutes."""
    return Fraction(MOST_OFFERS, 36 * minutes)


def development_plan(
    capacity: Fraction, minutes: int, *, start_ns: int = 0, seed: int = 41, jobs: bool = True
) -> Plan:
    """`Plan` itself offers 60% of the capacity it is given: never take the 60% here."""
    if minutes not in DEVELOPMENT_MINUTES:
        raise ValueError("a development run takes 5 or 10 minutes")
    offered = min(capacity, ceiling(minutes))
    return Plan(offered, start_ns=start_ns, control_minutes=minutes, seed=seed, jobs=jobs)


def _rss() -> int:
    """This process's resident bytes now. Its own id only, and no command line."""
    found = subprocess.run(
        ["/bin/ps", "-o", "rss=", "-p", str(os.getpid())],
        env={"LC_ALL": "C"},
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=3,
        check=True,
    ).stdout
    return 1024 * int(found)


def _descriptors() -> list[str]:
    """What each open descriptor names, empty where it names no file."""
    names = []
    for entry in os.listdir("/dev/fd"):
        try:
            if sys.platform == "darwin":
                import fcntl

                raw = fcntl.fcntl(int(entry), fcntl.F_GETPATH, bytes(1024))
                names.append(raw.rstrip(b"\0").decode(errors="replace"))
            else:
                names.append(os.readlink(f"/proc/self/fd/{entry}"))
        except OSError:
            names.append("")  # a socket, a pipe, or the listing's own, closed by now
    return names


class Lane:
    """The serial trial as a server with one lane. Workers and jobs wait for it, so a reply's
    `sent_ns` is when its request really left, and the wait shows as lag and latency."""

    def __init__(self, trial: Any, clone: Copy, plan: Plan, clock: Clock):
        from mendari.core.db import SQLITE_IDLE_KEPT

        self.trial, self.clone, self.plan, self.clock = trial, clone, plan, clock
        self.busy = threading.Lock()
        self.erased = False  # whether a sweep erased notes, which the last check counts
        self.purged: set[str] = set()
        trial._queue = self._queue
        self.database = os.path.realpath(clone.target)
        self.stores = (trial._store, trial._registry)
        # The app opens the same two stores again. Each may keep this many handles idle.
        self.kept = 2 * len(self.stores) * SQLITE_IDLE_KEPT
        with trial._store._db.snapshot() as db:
            # The fixture's own expired reservations are its backlog until the first sweep.
            self.reserved = count(db, "idempotency_keys", "WHERE state = 'reserved'")
        self.descriptors = len(_descriptors())

    @contextmanager
    def serving(self) -> Iterator[None]:
        """Let the served time pass as the run's does. The control stands still at the
        fixture's cut, where an allowance a minute refills (`decide`) would never refill.
        It moves between requests only, so a request and its evidence read one instant."""
        from mendari.core import clock, idempotency

        self.cut = self.now = clock.utc_now()
        with (
            clock.override(
                utc=lambda: self.now,
                monotonic=time.monotonic,
                chain_uses_clock=True,
                process_wide=True,
            ),
            patch.dict(idempotency._NOW_MS),
        ):
            yield

    @contextmanager
    def _turn(self) -> Iterator[None]:
        from mendari.core import clock, idempotency

        with self.busy:
            passed = max(0, self.clock.now() - self.plan.start_ns) // 10**6
            self.now = self.cut + timedelta(milliseconds=passed)
            idempotency._NOW_MS["sqlite"] = str(clock.epoch_ms())
            yield

    def dispatch(self, offer: Offer) -> Observation:
        # The trial was given its offers before anyone could know when the run would start.
        with self._turn():
            declared = replace(offer, due_ns=offer.due_ns - self.plan.start_ns)
            reply: Observation = self.trial.dispatch(declared)
        return replace(reply, due_ns=offer.due_ns)

    def job(self, name: str, minute: Minute) -> None:
        jobs = {
            "integration": self._integration,
            "retention": self._retention,
            "checkpoint": self._checkpoint,
        }
        with self._turn():
            require(self.trial._active, "the trial has failed")
            jobs[name]()  # verification, rotation and faults have no injector: never claimed
            require(self.trial._active, "the trial has failed")

    def _queue(self, op: str, person: Any) -> Any:
        """`Trial._queue`, after a sweep too: a pending decision whose input is gone keeps its
        place, discloses nothing and is no audited read. Every other is checked as before."""
        from mendari.core.canonical import canonical
        from tests.support import bench_data_http as http
        from tests.support.e7_mixed_evidence import _QUEUE_FIELDS

        trial, effects = self.trial, self.trial._effects
        wanted = effects.page(person.org)
        require(wanted, "empty mixed queue")
        kept = [row for row in wanted if row["id"] not in self.purged]
        gone = [row for row in wanted if row["id"] in self.purged]
        reads, arguments = http._expected_reads(trial._store, kept, person.actor)
        audit = http._QueueAudit(trial._store)
        with audit.request(reads):
            reply = trial._send(op, "GET", "/api/review?limit=50", person)
        effects.take(*["input.read"] * len(kept))
        page = reply.json()
        require([item["id"] for item in page] == [row["id"] for row in wanted], "wrong queue order")
        effects.queued([i for i in page if i["id"] not in self.purged], kept, arguments)
        bare = [item for item in page if item["id"] in self.purged]
        http._check_page(bare, gone, False)
        for item in bare:
            row = {k: v for k, v in item.items() if k not in _QUEUE_FIELDS}
            row["record"] = effects.stored_record(item["id"], item["record"])
            if row["after_ids"] is not None:
                row["after_ids"] = canonical(row["after_ids"])
            require(
                _row_digest(row) == effects.rows["decisions", item["id"]], "wrong queue decision"
            )
        trial._counts["audited_reads" if op == "queue" else "probe_audited_reads"] += audit.count
        return reply

    def _integration(self) -> None:
        self.trial._integrate()
        # Later proofs are of the new signed head. Check it covers exactly the witness's events.
        self.trial._effects.head = self.trial._effects.check_heads(self.trial._store)

    def _checkpoint(self) -> None:
        engine, registry = self.stores
        made = engine.record_checkpoint(signer=self.clone.engine.signer("checkpoint"))
        require(made["ok"] and made["signed"], "unsigned checkpoint")
        with registry._db.snapshot() as db:
            head = db.one("SELECT hash FROM hub_events ORDER BY seq DESC LIMIT 1")
        require(registry.checkpoint()["head"] == head["hash"], "wrong registry checkpoint")

    def _retention(self) -> None:
        """One real sweep. What it should remove is read before it, apart from its own code."""
        from mendari.core import clock
        from tests.support import bench_data_engine as engine

        store, effects = self.trial._store, self.trial._effects
        now = replace(self.clone.engine, now=clock.utc_now())
        expected, controls = engine._population(store, now)
        cutoff = (now.now - timedelta(days=engine.DAYS)).isoformat()
        expired = "SELECT key_hash FROM idempotency_keys WHERE expires_at <= ?"
        doomed = {}
        with store._db.snapshot() as db:
            for table, field, where, bound in (
                ("decision_inputs", "decision_id", "created_at < ?", cutoff),
                ("idempotency_keys", "key_hash", "expires_at <= ?", clock.epoch_ms()),
                ("idempotency_parts", "id", f"key_hash IN ({expired})", clock.epoch_ms()),
            ):
                rows = db.all(f"SELECT {field} AS item FROM {table} WHERE {where}", (bound,))
                doomed[table] = {row["item"] for row in rows}
        summary = store.purge(engine.DAYS, source="schedule")
        require(all(summary.get(k, 0) == n for k, n in expected.items()), "wrong sweep")
        events = effects.take(
            *["input.purged"] * expected["inputs"],
            *["note.erased"] * expected["notes"],
            *["written.erased"] * bool(expected["written"]),  # the fixture's one open round
            "retention.purged",
        )
        purged = {e["decision_id"] for e in events if e["event"] == "input.purged"}
        require(purged == doomed["decision_inputs"], "wrong inputs purged")
        for table, items in doomed.items():
            for item in items:
                del effects.rows[table, item]
        left, after = engine._population(store, now)
        require(
            not any(left.values()) and all(after[k] == controls[k] for k in left), "wrong survivors"
        )
        self.purged |= purged
        self.erased |= bool(expected["notes"])

    def sample(self, minute: Minute, jobs: tuple[str, ...], violations: set[str]) -> Sample:
        """Between two requests, so nothing open or unsigned belongs to one under way."""
        found = set(violations)
        with self.busy:
            with self.trial._store._db.snapshot() as db:
                events, peers = count(db, "audit_events"), count(db, "hub_events")
                # Each log also holds its first signer and the one introduction.
                unsigned = (
                    events + peers + 4 - count(db, "log_leaves") - count(db, "hub_log_leaves")
                )
                reserved = count(db, "idempotency_keys", "WHERE state = 'reserved'")
            names = _descriptors()
        try:
            self.clone.guard.check()
        except Stopped as reached:
            found.add("disk" if str(reached) == "disk-reserve" else "scratch")
        if len(names) > self.descriptors + DESCRIPTORS:
            found.add("descriptors")
        rss = _rss()
        return Sample(
            minute=minute.index,
            at_ns=self.clock.now(),
            engine_events=events,
            registry_events=peers,
            jobs=jobs,
            fault=None,
            rss_bytes=(rss,),
            peak_bytes=(max(rss, peak_bytes()),),  # of the whole process so far
            backlog=unsigned,
            leaked_connections=max(0, names.count(self.database) - self.kept),
            abandoned_leases=max(0, reserved - self.reserved),
            violations=tuple(sorted(found)),
        )

    def finish(self) -> dict[str, int]:
        """Drain, close, reopen read-only, verify both chains and compare every row with the
        witness (`Trial.finish`), whose note count expects the sweep only if there was one."""
        from tests.support import e7_mixed

        if not self.erased:
            counts: dict[str, int] = self.trial.finish()
            return counts
        with patch.object(e7_mixed, "check_notes", lambda f, _, c: check_notes(f, "purge", c)):
            counts = self.trial.finish()
        return counts


def development(
    clone: Copy,
    capacity: Fraction,
    minutes: int,
    *,
    clock: Clock | None = None,
    seed: int = 41,
    jobs: bool = True,
    stop: threading.Event | None = None,
) -> JSON:
    """A short paced run on one private copy. The report says what ran and never qualifies."""
    from tests.support.e7_mixed import mixed

    clock = clock or Monotonic()
    declared = development_plan(capacity, minutes, seed=seed, jobs=jobs)
    offers = [offer for i in range(minutes) for offer in declared.offers(i)]
    counts: dict[str, int] | None = None
    driven: Driven | None = None
    try:
        with mixed(clone, offers, clock_ns=clock.now) as trial:
            plan = replace(declared, start_ns=clock.now())
            lane = Lane(trial, clone, plan, clock)
            with lane.serving():
                driven = drive(plan, lane.dispatch, lane, clock=clock, stop=stop)
                counts = lane.finish()
    except ValueError:
        # The trial refused its own evidence. What was paced before it did is still reported.
        if driven is None:
            raise
    return report(driven, capacity, declared, clock, counts)


def report(
    driven: Driven, capacity: Fraction, plan: Plan, clock: Clock, counts: dict[str, int] | None
) -> JSON:
    failures = set(driven.score["failures"])
    if not driven.complete:
        failures.add("incomplete")
    if counts is None:
        failures.add("unreconciled")
    return {
        "format": FORMAT,
        "qualifying": False,
        # Only the whole schedule of a full profile, paced by the real clock, is a soak.
        "observed_soak": plan.control_minutes is None
        and driven.complete
        and isinstance(clock, Monotonic),
        "mode": "development" if plan.control_minutes else "profile",
        "clock": clock.name,
        "capacity": {
            "measured": [capacity.numerator, capacity.denominator],
            "offered_60_percent_of": [plan.capacity.numerator, plan.capacity.denominator],
            "bounded_by_fixture": plan.capacity < capacity,
        },
        "offered": driven.offered,
        "answered": driven.answered,
        "stopped": driven.stopped,
        "elapsed_ns": driven.elapsed_ns,
        "reconciled": counts is not None,
        "counts": counts,
        "checks_ok": not failures,
        "failures": sorted(failures),
        "score": driven.score,
    }
