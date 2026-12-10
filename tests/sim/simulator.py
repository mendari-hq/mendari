# SPDX-License-Identifier: Apache-2.0
"""A deterministic simulation of one deployment (ADR-0031): real decisions, reviews, actions
and holds on a real database, by several workers a seed interleaves, beside the reference
model.

**What runs.** The engine itself, unchanged: `Decision`, `AuditStore` and, in a served run,
`start_serving`, on file-based SQLite (WAL) or Postgres. A run has one or two *instances* (each
its own store handle and its own built decisions, as two processes of a deployment have), and
several *workers*, each doing a few *operations* on its instance: a decision (alone, or after
earlier ones), an action asked for afterwards, a hold set or lifted, a review (a right one, a
wrong one, one of a decision that awaits none), an outcome, a rating, a wait, a turn of the log's
integrator (ADR-0039). What each does
next is drawn from the seed, from what the run has made so far.

**How it is one run.** The workers are threads of a baton scheduler (`tests/sim/scheduler.py`):
one runs at a time, and hands over at the engine's fail points (`core/failpoints.py`), where
the seed says who runs next. Time is the scheduler's (`clock.override`: a tick is a
millisecond), every id, salt and nonce is drawn from the seed (`ids.seeded`), and the chain is
stamped with the engine's clock. So the same seed gives the same hand-overs, the same records
and the same chain head, each time, on each database: that is `Run.same_as`.

**No worker waits while it holds the baton.** A session about to take the chain's lock says so
at its fail point (`db.session.open`, `lock`), and its worker is not chosen while the lock is
held. Whether it is held, the scheduler asks the database itself (`Reader.lock_held`: SQLite's
write lock, Postgres's advisory lock), never a book of its own: so a product that took no lock
would not be made to wait for one, and its writers would interleave (the first planted fault).
The engine's own lock path is the one that runs: nothing in `core/db.py` knows of a simulation.

**The oracle.** Each operation takes effect at one instant, the commit of the one exclusive
session it makes, and the scheduler sees each such commit as it happens (`db.commit.after`,
with no other worker running). There, in that order, the reference model
(`tests/sim/reference_model.py`) is told of the operation and says what the store must now
hold; what the engine then answers is held to it. An operation the engine refuses is held to
the model's refusal. At the end of a run: the chain verifies, no stop was passed
(`check_stop_order`, the product's), every decision is in the store as the model has it (the
state machine's own comparison, `Steps.check`), and the store holds the decisions and the
holds the model holds, no more and no fewer. Last, the log: an integrator that begins there takes
what is left, each committed event is then exactly one leaf, in the chain's order, and the
specification's own verifier takes the whole log. So any plan's chain is a log's, and in the plan
`log` integrators race and crash beside the decisions.

**What a decision may read late.** Version 0.3.0 reads the holds, and the state of the
decisions a new one follows, before it takes the chain's lock. So a decision is held to the
model as it stood at *some* moment between the operation's start and its commit: one that
went to a person because a hold was in force when it looked is right, though the hold was
lifted since. One that was *automated* though a hold was in force at its commit is a hold
passed: a finding (`hold passed`), which the chain shows too. Those are the three live faults
of 0.3.0 (ADR-0031), found from committed seeds until wave E4 closes them.

**Crashes.** An operation may be told to crash at a fail point (the seed's choice). The
instance it ran on is then dead: every other operation under way on it dies where it next
would have gone on, and the instance is opened again (a new store handle, new decisions,
nothing kept in memory) before its workers go on. What had committed is in the model; what had
not is nowhere. An operation may also be told to meet a commit that ran out of time (the engine
tries a decision's record and a hold again, on the run's clock) or one that failed. On Postgres a
decision may be told to meet a cut of the round trip that carries its write and its `COMMIT`
(`db.commit.sent`, ADR-0033), once the server has completed it: its connection's socket is shut
as a network that drops the answer would, the record looks the write up
(`PostgresBackend.outcome`, one step of its operation), and the answer is held to the model as
any is.

**Limits.** What a run does not show:

- *One agent, one organization, no sign-in, PHI mode off.* The fixture agent's answers are
  canned, so no provider is called and the upstream fail points are never reached: a run says
  nothing of a slow or failing service, a budget, a quota, tenancy or sealed inputs.
- *Hand-overs are at fail points only.* Two workers interleave between statements, never
  inside one, and a reader never waits: what only a lock inside the database orders (two
  statements racing on one row) is the database's, and is not explored.
- *The oracle is the model's reach.* What the reference model does not hold (a record's bytes
  beyond what `Steps.check` reads, the usage ledger, notes' texts) is checked by the chain's
  verification alone.
- *A late read of the holds is excused for as long as it can be late.* On a served instance
  that is `HOLD_SECONDS` back, whichever instance set the hold: a decision that went to a
  person on a hold its own instance had already lifted is not told from one that read late.
  The other way (automated past a hold) is always a finding.
- *A crash is the process's, not the machine's.* What had committed stays committed: no loss
  of a commit the database acknowledged, no torn page, no failover.
- *Seeds are searched, not proved.* A run that finds nothing says nothing of the runs no seed
  made.
"""

from __future__ import annotations

import copy
import json
import os
import random
import sqlite3
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Literal
from unittest import mock

from mendari import AuditStore, Decision, load_agent
from mendari.core import clock, failpoints, ids
from mendari.core import db as db_module
from mendari.core.audit import HOLD_TRIES_S
from mendari.core.audit._order import check_stop_order
from mendari.core.db import PostgresBackend, retried
from mendari.core.log.integrator import Integrator
from mendari.core.phi import PhiPolicy
from mendari.errors import ReviewError, StoreBusy, WorkflowRunConflict
from mendari.log_format import EventLeaf, LogRefused
from mendari.server.serving import HOLD_SECONDS, Serving, start_serving
from tests.conftest import message, postgres_target
from tests.sim.reference_model import (
    AGENT,
    LABELS,
    ORG,
    Expected,
    Hold,
    Model,
    Refused,
    canonical,
)
from tests.sim.review_machine import (
    FAULTS,
    MENU,
    MESSAGES,
    NAMING,
    PROPOSED_BY_LETTER,
    QUEUE,
    SCOPES,
    TEMPLATE,
    TEXTS,
    Entry,
    Steps,
)
from tests.sim.scheduler import Scheduler, Stuck, Worker
from tests.support import log_tables

# The fail points a worker hands the baton back at. A statement's `after` adds nothing its next
# `before` (or the commit) does not, and the upstream points are not reached: no agent here
# calls out.
YIELDS = frozenset(
    {
        "db.session.open",
        "db.statement.before",
        "db.commit.before",
        "db.commit.after",
        "decision.hold.after_read",
        "decision.authorize.after_hold_read",
        "decision.record.before",
        "decision.record.after",
        "log.integrate.read",
        "log.sign",
        "log.integrate.write",
    }
)
# Where an operation may be told to crash.
CRASH_AT = (
    "db.statement.before",
    "db.commit.before",
    "db.commit.after",
    "decision.record.before",
    "decision.record.after",
)
# Where a turn of the integrator may be.
LOG_CRASH_AT = ("log.integrate.read", "log.sign", "log.integrate.write")
LOG_KEY = bytes(range(32))  # every instance's, as a deployment's
# A hold's scope by name (`review_machine.SCOPES`): the last four cover the first version of
# the agent in this organization, the first four cover nothing of it.
COVERING = SCOPES[4:]
# How long a cut waits, on the operating system's clock, for the server to complete the write it
# cuts (`Simulation.cut`): past it, the cut is a finding.
CUT_WAIT_S = 10.0


class CommitFailed(Exception):
    """A commit the database refused, which the simulation made happen: no `StoreBusy`, so
    nothing tries it again."""


@dataclass(frozen=True)
class Plan:
    """What a run is made of. `weights` says how often each kind of operation is drawn, among
    those that can be done (`Simulation.choose`); `first` is each worker's first operation.
    `served`: each instance is built as a server builds it (`start_serving`), so its look-up
    of the holds is kept a few seconds; otherwise each decision reads the holds from its store.
    `crash`, `busy` and `fail` are how many operations in a thousand are told to crash, to
    meet a commit that ran out of time, and to meet a commit that failed; `cut`, on Postgres,
    how many decisions in a thousand are told to meet a cut of the round trip that carries
    their write and its `COMMIT`, which the server completes (drawn only where it is not 0, so
    that no other plan's draws move)."""

    workers: int = 3
    ops: int = 6
    instances: int = 1
    served: bool = False
    first: str = "decide"
    weights: Mapping[str, int] = field(default_factory=dict)
    kinds: Mapping[str, int] = field(default_factory=lambda: {"refill": 5, "letter": 3})
    crash: int = 0
    busy: int = 0
    fail: int = 0
    cut: int = 0
    stay: float | None = None


EVERYTHING = {
    "decide": 6,
    "decide_after": 4,
    "ask": 5,
    "hold": 2,
    "lift": 2,
    "review": 5,
    "review_again": 1,
    "review_wrongly": 1,
    "outcome": 1,
    "feedback": 1,
    "wait": 1,
}
ALL_KINDS = {"refill": 5, "letter": 4, "vague": 2, "rude": 2}
PLANS: dict[str, Plan] = {
    # Everything a deployment does with one agent, on one instance, with crashes and commits
    # that fail: what the replay is held on.
    "mixed": Plan(weights=EVERYTHING, kinds=ALL_KINDS, crash=60, busy=40, fail=40),
    # The same on two served instances.
    "served": Plan(
        instances=2, served=True, workers=4, ops=5, weights=EVERYTHING, kinds=ALL_KINDS, crash=40
    ),
    # No hold at all, so that unchanged code leaves nothing to find: what the planted faults
    # are found against.
    "reviews": Plan(
        ops=7,
        weights={k: v for k, v in EVERYTHING.items() if k not in ("hold", "lift", "wait")},
        kinds=ALL_KINDS,
    ),
    # The same with commits that fail (the sixth planted fault).
    "failing": Plan(
        ops=6,
        weights={"decide": 5, "ask": 3, "review": 3, "outcome": 1, "feedback": 1},
        kinds=ALL_KINDS,
        fail=300,
    ),
    # The live hold faults of 0.3.0, a plan each: decisions beside holds; actions asked of
    # automated decisions beside holds; decisions on one served instance, holds on the other.
    "decide beside holds": Plan(
        ops=6, weights={"decide": 6, "hold": 3, "lift": 3}, kinds={"refill": 1}
    ),
    "ask beside holds": Plan(
        ops=6, weights={"ask_released": 6, "hold": 3, "lift": 3}, kinds={"refill": 1}
    ),
    "two instances": Plan(
        instances=2,
        served=True,
        workers=2,
        ops=6,
        weights={"decide": 5, "hold": 3, "lift": 1},
        kinds={"refill": 1},
    ),
    # The same with two workers on each instance: decisions beside the holds their own
    # instance sets.
    "two workers an instance": Plan(
        instances=2,
        served=True,
        workers=4,
        ops=6,
        weights={"decide": 6, "hold": 3, "lift": 2},
        kinds={"refill": 1},
    ),
    # Integrators on two instances, racing each other beside decisions, and dying where they are.
    "log": Plan(
        instances=2,
        workers=4,
        ops=8,
        weights={"decide": 4, "ask": 2, "review": 2, "integrate": 6},
        kinds=ALL_KINDS,
        crash=150,
        fail=40,
    ),
}
# What an automated decision releases on its own word, and a hold stops: an action asked for
# afterwards whose arguments are a menu.
RELEASED_ALONE: tuple[Entry, ...] = (TEMPLATE, QUEUE, PROPOSED_BY_LETTER)


class Lenient(Model):
    """The reference model, which can also be asked what it would say had the engine read the
    holds, or the state of a workflow run, at another moment (`reading`)."""

    read_stopped: bool | None = None
    read_capped: bool | None = None

    def stopped(self, digest: str) -> bool:
        return super().stopped(digest) if self.read_stopped is None else self.read_stopped

    def caps(self, after: Sequence[str], digest: str, *, shadow: bool) -> bool:
        if self.read_capped is None:
            return super().caps(after, digest, shadow=shadow)
        return self.read_capped

    @contextmanager
    def reading(self, *, stopped: bool | None = None, capped: bool | None = None) -> Iterator[None]:
        self.read_stopped, self.read_capped = stopped, capped
        try:
            yield
        finally:
            self.read_stopped = self.read_capped = None


@dataclass(frozen=True)
class Finding:
    """Something a run found: `kind` is `hold passed` (a decision automated, or an action
    released on its own word, though a hold was in force at its commit), `hold order` (the
    same, read from the chain), `model` (the store, or an answer, is not what the reference
    model says), `verify` (the chain does not verify), `kept` (the store holds more or less
    than was committed), `error` (an operation failed with an error nothing planted), `cut` (a
    write told to meet a cut that the server did not commit in time, `Simulation.cut`), `log`
    (an integrator refused the log or its events, an event is not exactly one leaf, or the log does
    not verify) or `stuck`."""

    kind: str
    what: str


@dataclass
class Op:
    """One operation of one worker, and what became of it."""

    n: int
    worker: str
    instance: str
    kind: str
    label: str
    run: Callable[[Instance], Any]
    chosen: int  # ticks: when it was drawn, when it began, committed and ended
    began: int | None = None
    committed: int | None = None
    ended: int | None = None
    told: tuple[str, str, int] | None = None  # what it is told to meet: (how, point, which time)
    reached: Counter[str] = field(default_factory=Counter)
    generation: int = 0  # of its instance, when it began
    answer: Any = None
    error: BaseException | None = None
    crashed: str | None = None  # the point it died at
    ids: dict[str, str] = field(default_factory=dict)  # what it made: decision, hold, action
    digest: str = ""  # the version of the agent it asks, for a decision or an action
    after: tuple[str, ...] = ()
    shadow: bool = False
    capped_seen: set[bool] = field(default_factory=set)
    on_commit: Callable[[Op], None] | None = None
    on_answer: Callable[[Op], None] | None = None
    expect: Any = None  # what its commit says its answer must be
    result: str = ""


class Reader:
    """The simulation's own reads of the database, on a connection of its own: what the oracle
    reads on the scheduler's thread, and whether the chain's lock is held now."""

    def __init__(self, target: str, lock_key: int | None):
        self.postgres = target.startswith(("postgres://", "postgresql://"))
        self.lock_key = lock_key
        self._connection: Any
        if self.postgres:
            import psycopg
            from psycopg.rows import dict_row

            self._connection = psycopg.connect(target, autocommit=True, row_factory=dict_row)
        else:
            self._connection = sqlite3.connect(
                target, timeout=0.0, isolation_level=None, check_same_thread=False
            )
            self._connection.row_factory = sqlite3.Row

    def all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        if self.postgres:
            return list(self._connection.execute(sql.replace("?", "%s"), tuple(params)).fetchall())
        return [dict(row) for row in self._connection.execute(sql, tuple(params)).fetchall()]

    def lock_held(self) -> bool:
        """Whether a session holds the lock an exclusive session takes: asked of the database,
        and given back at once when it was free."""
        if self.postgres:
            free = self._connection.execute(
                "SELECT pg_try_advisory_lock(%s) AS free", (self.lock_key,)
            ).fetchone()["free"]
            if free:
                self._connection.execute("SELECT pg_advisory_unlock(%s)", (self.lock_key,))
            return not free
        try:
            self._connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return True
        self._connection.execute("ROLLBACK")
        return False

    def close(self) -> None:
        self._connection.close()


class Instance:
    """One process of the deployment: its own store handle and decisions, and, served, what a
    server keeps in memory between requests (its look-up of the holds among it)."""

    def __init__(self, simulation: Simulation, name: str):
        self.simulation = simulation
        self.name = name
        self.dead = False
        self.restarting = False
        self.generation = 0
        self.store: AuditStore
        self.agents: list[Decision]
        self.serving: Serving | None = None
        self.integrators: dict[str, Integrator] = {}  # a worker's own: a turn is one thread's
        self.open()

    def open(self) -> None:
        """Open the instance, or open it again: what it held is gone (its pools closed: an
        operation still under way on them dies where it next goes on, and gives back a
        connection that is then closed)."""
        simulation = self.simulation
        if self.generation or self.dead:
            with suppress(Exception):
                self.store.close()
        self.store = AuditStore(simulation.target)
        self.integrators = {}
        simulation.stores.append(self.store)
        if not simulation.plan.served:
            self.agents = [
                Decision(load_agent(folder), store=self.store, hold_source=self.on_hold)
                for folder in simulation.folders
            ]
            return
        self.serving = start_serving(
            store=self.store,
            agents_paths=[simulation.folders[0]],
            providers=None,
            default_providers=None,
            datasets_dir=None,
            sign_in=None,
            ehrs={},
            cds=None,
            phi=PhiPolicy(),
            budget=None,
            validation="warn",
            deadline_s=120.0,
            connection_for=lambda agent_id: None,
            recall_background=False,
        )
        self.agents = [self.serving.decision_for(AGENT)]

    def on_hold(self, agent: Any) -> str | None:
        return "a drill" if self.store.hold_for(agent.id, agent.digest, ORG) else None

    def forget_holds(self) -> None:
        """What the route that sets or lifts a hold does on its own instance."""
        if self.serving is not None:
            self.serving.forget_holds()


@dataclass
class Passage:
    """A hold passed, as the chain shows it: the event that passed it (`what`: a `decision`
    automated, or an `action` released on its own word), the operation that wrote it, and the
    operation that set the hold (the oldest in force that covers it). `in_flight`: the
    operation had begun when the hold was
    committed (it read the holds before, and wrote after). `across`: the hold was set on
    another instance. `unforgotten`: it had begun when the hold's operation was done."""

    what: Literal["decision", "action"]
    seq: int
    op: Op | None
    hold: Op | None

    @property
    def in_flight(self) -> bool:
        if self.op is None or self.hold is None:
            return False
        began, held = self.op.began, self.hold.committed
        return began is not None and held is not None and began <= held

    @property
    def across(self) -> bool:
        if self.op is None or self.hold is None:
            return False
        return self.op.instance != self.hold.instance

    @property
    def unforgotten(self) -> bool:
        """The operation began before the one that set the hold was done: on that instance,
        before it had forgotten what it kept of the holds."""
        if self.op is None or self.hold is None:
            return False
        began, done = self.op.began, self.hold.ended
        return began is not None and done is not None and began <= done


@dataclass
class Run:
    """One run: what was scheduled, what was written, and what was found."""

    seed: int
    plan: Plan
    trace: list[tuple[int, str, str]]  # the hand-overs: (tick, worker, where)
    log: list[str]  # each operation as it was drawn, committed and answered
    events: list[dict[str, Any]]  # the chain, in order
    rows: dict[str, dict[str, Any]]  # each decision's row
    latencies: dict[str, float]
    findings: list[Finding]
    ops: list[Op]

    @property
    def head(self) -> str | None:
        return self.events[-1]["hash"] if self.events else None

    def found(self, *kinds: str) -> list[Finding]:
        return [finding for finding in self.findings if not kinds or finding.kind in kinds]

    def written(self) -> list[tuple[Any, ...]]:
        """Every chained event as its bytes decide it: what `same_as` compares."""
        return [
            (event["event"], event["decision_id"], event["created_at"], event["hash"])
            for event in self.events
        ]

    def same_as(self, other: Run) -> bool:
        """Whether two runs are one: the same hand-overs, the same operations with the same
        answers, the same chain to the byte, the same latencies."""
        return (
            self.trace == other.trace
            and self.log == other.log
            and self.written() == other.written()
            and self.latencies == other.latencies
            and [str(found) for found in self.findings] == [str(found) for found in other.findings]
        )

    def passages(self) -> list[Passage]:
        """Each hold the chain shows passed (as `check_stop_order` finds them, by operation)."""
        by_id = {made: op for op in self.ops for made in op.ids.values()}
        active: dict[str, Mapping[str, Any]] = {}
        passed = []
        for event in self.events:
            payload, kind = event["payload"], event["event"]
            if kind == "automation.held":
                active[payload["id"]] = payload
            elif kind == "automation.lifted":
                active.pop(payload["id"], None)
            elif kind in ("decision.created", "action.proposed"):
                row = self.rows[event["decision_id"]]
                if kind == "decision.created":
                    automated, made = row["outcome"] == "AUTO", event["decision_id"]
                else:
                    released = payload["disposition"] == "released"
                    automated = released and payload["effect"] in ("write", "contact", "order")
                    made = payload["action_id"]
                covering = [
                    hold
                    for hold in active.values()
                    if all(hold[k] in (None, row[k]) for k in ("org", "agent_id", "agent_digest"))
                ]
                if automated and covering:
                    what: Literal["decision", "action"] = (
                        "decision" if kind == "decision.created" else "action"
                    )
                    # Against the oldest hold in force (the chain's order): begun after that
                    # one was committed, the operation read no hold where one was.
                    passed.append(
                        Passage(what, event["seq"], by_id.get(made), by_id.get(covering[0]["id"]))
                    )
        return passed


@dataclass
class Hand:
    """What the simulation keeps of one worker: its instance, the operation it is on, whether
    the session it has open takes the chain's lock, whether it is opening its instance again
    (one step, whatever it reaches), and whether it is looking a cut write up (`_looking_up`:
    one step too)."""

    name: str
    instance: Instance
    op: Op | None = None
    locked: bool = False
    quiet: bool = False
    looking: bool = False


class Simulation:
    """One run under way: the instances, the workers' hands, the model and the books."""

    def __init__(self, target: str, folders: Sequence[Path], seed: int, plan: Plan):
        self.target, self.folders, self.seed, self.plan = target, list(folders), seed, plan
        self.planner = random.Random(f"plan/{seed}")
        self.model = Lenient()
        self.findings: list[Finding] = []
        self.log: list[str] = []
        self.ops: list[Op] = []
        self.stores: list[AuditStore] = []
        self.instances: list[Instance] = []
        self.hands: dict[Worker, Hand] = {}
        self.under_way: list[Op] = []
        self.known_actions: set[str] = set()
        # For each version of the agent, each time a hold began or stopped covering it:
        # (tick, whether one does from then on).
        self.holding: dict[str, list[tuple[int, bool]]] = {}
        self.digests: list[str] = []
        self.reader: Reader  # the run's own connection, once its stores are open
        self.scheduler = Scheduler(seed, stay=plan.stay, held=self.held, seen=self.seen)

    # -- the run ---------------------------------------------------------------------------

    def run(self) -> None:
        scheduler = self.scheduler
        with (
            _bounds(self.plan),
            ids.seeded(self.seed),
            clock.override(
                utc=scheduler.utc,
                monotonic=scheduler.monotonic,
                sleep=scheduler.sleep,
                chain_uses_clock=True,
            ),
            failpoints.install(every=self.reached),
            _looking_up(self),
        ):
            self.instances = [Instance(self, f"i{n}") for n in range(self.plan.instances)]
            first = self.instances[0]
            self.digests = [agent.agent.digest for agent in first.agents]
            lock_key = getattr(first.store._db, "lock_key", None)
            self.reader = Reader(self.target, lock_key)
            for n in range(self.plan.workers):
                instance = self.instances[n % len(self.instances)]
                hand = Hand(f"w{n}", instance)
                self.hands[scheduler.spawn(hand.name, partial(self.work, hand))] = hand
            try:
                scheduler.run()
            except Stuck as stuck:
                self.findings.append(Finding("stuck", str(stuck)))
        for worker in self.hands:
            if worker.error is not None:
                self.found("error", f"{worker.name} ended with {type(worker.error).__name__}")

    def found(self, kind: str, what: str) -> None:
        self.findings.append(Finding(kind, what))
        self.log.append(f"FOUND {kind}: {what}")

    # -- what a worker does, on its own thread ---------------------------------------------------

    def work(self, hand: Hand) -> None:
        scheduler = self.scheduler
        for _ in range(self.plan.ops):
            self.revive(hand)
            scheduler.pause("op")  # the scheduler's thread draws the operation (`seen`)
            op = hand.op
            assert op is not None
            op.began, op.generation = scheduler.now, hand.instance.generation
            try:
                op.answer = op.run(hand.instance)
            except failpoints.Crash as crash:
                op.crashed = crash.point
            except Exception as error:
                op.error = error
            scheduler.pause("answered")  # and settles it

    def revive(self, hand: Hand) -> None:
        """Before a worker's next operation, its instance is alive: opened again by the first
        of its workers to come here after it died, waited for by the others."""
        instance = hand.instance
        while instance.dead:
            if instance.restarting:
                self.scheduler.pause("restart", wants=("restart", instance.name))
                continue
            instance.restarting = True
            hand.quiet = True
            try:
                instance.open()  # nothing a process kept in memory is kept
            finally:
                hand.quiet = False
                instance.restarting = False
            instance.generation += 1
            instance.dead = False
            self.log.append(f"{hand.name} opened {instance.name} again")

    def reached(self, name: str, context: Mapping[str, Any]) -> None:
        """The engine is at a fail point: a worker hands the baton back there, and, once it
        has it again, dies there if it was told to, or if its instance died meanwhile."""
        worker = self.scheduler.current()
        hand = self.hands.get(worker) if worker is not None else None
        if hand is None or hand.looking:
            return  # a cut write's look-up is one step of its operation (`_looking_up`)
        if name == "db.commit.sent":
            self.cut(hand, context)
            return
        if name not in YIELDS:
            return
        if name == "db.session.open":
            hand.locked = bool(context["lock"])
            # About to take the chain's lock: it goes on once the database says it is free.
            self.scheduler.pause(name, wants="the chain's lock" if hand.locked else None)
            self.after_pause(hand, name)
            return
        if hand.quiet or (name.startswith("db.commit.") and not hand.locked):
            return  # an open is one step; a read's commit (Postgres has one) is none
        self.scheduler.pause(name)
        self.after_pause(hand, name)

    def after_pause(self, hand: Hand, name: str) -> None:
        op, instance = hand.op, hand.instance
        if op is None or hand.quiet:
            return
        if instance.dead or op.generation != instance.generation:
            raise failpoints.Crash(name)  # the process this operation ran in is gone
        op.reached[name] += 1
        if op.told is not None and op.told[1:] == (name, op.reached[name]):
            how = op.told[0]
            if how == "crash":
                instance.dead = True
                raise failpoints.Crash(name)
            if how == "busy":
                raise StoreBusy("statement")
            raise CommitFailed

    def cut(self, hand: Hand, context: Mapping[str, Any]) -> None:
        """A decision's write and its `COMMIT` were sent in one round trip and their answer is
        not yet read (`db.commit.sent`, ADR-0033). An operation told to meet a cut there has the
        socket of its session's connection shut once the server has committed the write, read
        on the run's own connection (`pg_xact_status`, on the operating system's clock, at most
        `CUT_WAIT_S`), as a network that drops the answer would: its record looks the write up
        and is answered from what the database kept."""
        op = hand.op
        # The integrator writes outside the chain's lock (ADR-0039): its write is cut all the same.
        if op is None or hand.quiet or not (hand.locked or op.kind == "integrate"):
            return
        op.reached["db.commit.sent"] += 1
        if op.told != ("cut", "db.commit.sent", op.reached["db.commit.sent"]):
            return
        session = context["session"]
        xid = (session.opened or {}).get("xid")
        waited_until = time.monotonic() + CUT_WAIT_S
        while True:
            found = self.reader.all("SELECT pg_xact_status(?::xid8) AS status", (xid,))
            if found and found[0]["status"] == "committed":
                break
            if time.monotonic() > waited_until:
                self.found("cut", f"#{op.n}'s write was not committed within {CUT_WAIT_S:g} s")
                break
            time.sleep(0.002)
        db_module._shut(session.connection)
        self.log.append(f"{op.worker} cut #{op.n} once sent")

    def held(self, lock: Any) -> bool:
        """Whether a lock a worker waits for is held now: the chain's, asked of the database;
        an instance being opened again, of the instance."""
        if lock == "the chain's lock":
            return self.reader.lock_held()
        # Its opening again: once nobody is at it, whoever waits sees to it (`revive`).
        return any(found.restarting for found in self.instances if ("restart", found.name) == lock)

    # -- the books, on the scheduler's thread, with no worker running ---------------------------

    def seen(self, worker: Worker) -> None:
        hand = self.hands[worker]
        if worker.done:
            return
        at, op = worker.at, hand.op
        if at == "op":
            hand.op = self.choose(hand)
        elif op is None:
            return
        elif at == "db.commit.after" and hand.locked and not hand.quiet:
            self.commit(op)
        elif at == "answered":
            self.settle(op)
            hand.op = None

    def commit(self, op: Op) -> None:
        """An exclusive session of `op` committed: the instant the operation takes effect."""
        if op.committed is not None or op.on_commit is None:
            return  # only its first, the one that writes what it is for
        op.committed = self.scheduler.now
        op.on_commit(op)
        self.log.append(f"{op.worker} committed #{op.n} {op.result}".rstrip())
        self.observe()

    def settle(self, op: Op) -> None:
        """`op` ended: answered, refused, failed or dead."""
        op.ended = self.scheduler.now
        if op in self.under_way:
            self.under_way.remove(op)
        if op.crashed is not None:
            ending = f"died at {op.crashed}"
        elif op.error is not None:
            ending = f"raised {type(op.error).__name__}"
        else:
            ending = "answered"
        if op.crashed is None and op.on_answer is not None:
            op.on_answer(op)
        self.log.append(f"{op.worker} #{op.n} {ending} {op.result}".rstrip())
        self.observe()

    def observe(self) -> None:
        """The model may have moved: whether a hold covers each version of the agent from now
        on, and what each decision under way could now read of the workflow run it follows."""
        for digest in self.digests:
            history = self.holding.setdefault(digest, [(0, False)])
            covered = self.model.stopped(digest)
            if history[-1][1] != covered:
                history.append((self.scheduler.now, covered))
        for op in self.under_way:
            if op.after and all(parent in self.model.decisions for parent in op.after):
                op.capped_seen.add(self.model.caps(op.after, op.digest, shadow=op.shadow))

    def holds_read(self, op: Op) -> list[bool]:
        """What `op` could have read of the holds: each state they were in since it was drawn,
        and, on a served instance, for as long before as an instance keeps what it read
        (`HOLD_SECONDS`): a hold set on another instance is not seen for that long."""
        kept = int(HOLD_SECONDS * 1000) if self.plan.served else 0
        since = op.chosen - kept
        history = self.holding.get(op.digest, [(0, False)])
        read = {covered for tick, covered in history if tick >= since}
        earlier = [covered for tick, covered in history if tick < since]
        read.update(earlier[-1:])
        return sorted(read | {self.model.stopped(op.digest)})

    # -- drawing an operation ----------------------------------------------------------------

    def choose(self, hand: Hand) -> Op:
        plan, draw = self.plan, self.planner
        first = not any(op.worker == hand.name for op in self.ops)
        if first:
            kind = plan.first
        else:
            kinds = sorted(plan.weights)
            kind = draw.choices(kinds, weights=[plan.weights[k] for k in kinds])[0]
        made = None
        for attempt in (kind, "decide"):
            made = getattr(self, f"op_{attempt}")(hand)
            if made is not None:
                kind = attempt
                break
        assert made is not None
        label, run, on_commit, on_answer, about = made
        op = Op(
            n=len(self.ops),
            worker=hand.name,
            instance=hand.instance.name,
            kind=kind,
            label=label,
            run=run,
            chosen=self.scheduler.now,
            on_commit=on_commit,
            on_answer=on_answer,
            **about,
        )
        rates = [("crash", plan.crash), ("busy", plan.busy), ("fail", plan.fail)]
        # A decision's record is cut, and a turn of the integrator's write (Postgres only).
        if plan.cut and kind in ("decide", "decide_after", "integrate"):
            rates.append(("cut", plan.cut))
        for how, rate in rates:
            if op.told is None and kind != "wait" and draw.randrange(1000) < rate:
                if how == "crash":
                    point = draw.choice(LOG_CRASH_AT if kind == "integrate" else CRASH_AT)
                else:
                    point = "db.commit.sent" if how == "cut" else "db.commit.before"
                nth = draw.randint(1, 6) if point == "db.statement.before" else 1
                op.told = (how, point, nth)
        self.ops.append(op)
        self.under_way.append(op)
        told = f" [{op.told[0]} at {op.told[1]} #{op.told[2]}]" if op.told else ""
        self.log.append(f"{op.worker} drew #{op.n} on {op.instance}: {label}{told}")
        self.observe()
        return op

    def some(self, where: Callable[[Expected], bool] | None = None) -> str | None:
        """One of the decisions the model holds (those `where` holds for), drawn."""
        ids_ = [i for i, made in self.model.decisions.items() if where is None or where(made)]
        return self.planner.choice(ids_) if ids_ else None

    def version_of(self, digest: str, hand: Hand, *, other: bool = False) -> int | None:
        """Which of the instance's decisions is the version `digest` (or, `other`, another
        one), None when the instance has no such version (a served one has one)."""
        digests = [agent.agent.digest for agent in hand.instance.agents]
        if digest not in digests:
            return None
        version = digests.index(digest)
        if not other:
            return version
        return (version + 1) % len(digests) if len(digests) > 1 else None

    # Each `op_<kind>` returns None when it cannot be done now, else the operation's label,
    # what runs it on an instance, what its commit and its answer are held to, and what it is
    # about (`Op`'s fields).

    def op_decide(self, hand: Hand, after: Sequence[str] = (), shadow: bool | None = None) -> Any:
        plan, draw = self.plan, self.planner
        kinds = sorted(plan.kinds)
        kind = draw.choices(kinds, weights=[plan.kinds[k] for k in kinds])[0]
        versions = len(hand.instance.agents)
        version = 1 if versions > 1 and draw.randrange(8) == 0 else 0
        if after:
            parent = self.model.decisions[after[0]]
            found = self.version_of(parent.digest, hand, other=draw.randrange(6) == 0)
            version = version if found is None else found
        if shadow is None:
            shadow = draw.randrange(8) == 0
        digest = self.digests[version] if not plan.served else self.digests[0]
        text = message(MESSAGES[kind])
        after = tuple(dict.fromkeys(after))

        def run(instance: Instance) -> Any:
            return instance.agents[version].decide(text, shadow=shadow, after=list(after))

        def on_commit(op: Op) -> None:
            known = set(self.model.decisions)
            new = [
                row
                for row in self.reader.all("SELECT id, outcome, held_from FROM decisions")
                if row["id"] not in known
            ]
            if len(new) != 1:
                self.found("kept", f"#{op.n}'s commit left {len(new)} new decisions, not one")
                return
            row = new[0]
            want = self.decided(op, kind, row)
            if isinstance(want, Refused):
                self.found("model", f"#{op.n} recorded a decision the model refuses: {want.why}")
                return
            self.model.made(row["id"], want)
            op.ids["decision"] = row["id"]
            # The actions it proposed are its own: released with it, they pass what it passed.
            for n, proposed in enumerate(self.action_ids(row["id"])):
                self.known_actions.add(proposed)
                op.ids[f"proposed {n}"] = proposed
            op.result = f"{row['outcome']} {row['id']}"

        def on_answer(op: Op) -> None:
            if isinstance(op.error, WorkflowRunConflict):
                refused = self.model.decide(kind, digest, shadow=shadow, after=after)
                if not isinstance(refused, Refused):
                    self.found("model", f"#{op.n} was refused a workflow run the model allows")
                op.result = "refused"
                return
            if op.error is not None:
                self.failed(op)
                return
            if op.committed is None:
                self.found("kept", f"#{op.n} was answered a decision that no commit kept")
            elif op.answer.id != op.ids.get("decision"):
                self.found("kept", f"#{op.n} was answered another decision than it committed")
            else:
                op.result = f"{op.answer.outcome.value} {op.answer.id} {op.answer.latency_ms:g}ms"

        how = f"{' shadow' if shadow else ''}{f' after {len(after)}' if after else ''}"
        about = {"digest": digest, "after": after, "shadow": shadow}
        return f"decide {kind} v{version}{how}", run, on_commit, on_answer, about

    def decided(self, op: Op, kind: str, row: Mapping[str, Any]) -> Expected | Refused:
        """What the model holds a decision to that committed as `row`: what it says now, or
        what it would have said at a moment the decision could have read the holds and its
        workflow run. A decision more automated than the model allows at its commit is a
        finding."""
        model = self.model
        strict = model.decide(kind, op.digest, shadow=op.shadow, after=op.after)
        if isinstance(strict, Refused):
            return strict
        now_stopped = model.stopped(op.digest)
        now_capped = bool(op.after) and model.caps(op.after, op.digest, shadow=op.shadow)
        actual = (row["outcome"], row["held_from"])
        if (strict.outcome, strict.held_from) == actual:
            return strict
        for stopped in self.holds_read(op):
            for capped in sorted(op.capped_seen | {now_capped}):
                with model.reading(stopped=stopped, capped=capped):
                    read = model.decide(kind, op.digest, shadow=op.shadow, after=op.after)
                if isinstance(read, Refused) or (read.outcome, read.held_from) != actual:
                    continue
                # A shadow decision is never automated: read late, only what it says it was
                # held from is out of date.
                if now_stopped and not stopped and row["outcome"] == "AUTO":
                    self.found(
                        "hold passed", f"#{op.n} ({op.label}) was automated with a hold in force"
                    )
                return read
        self.found(
            "model",
            f"#{op.n} ({op.label}) was decided {actual[0]}, held from {actual[1]}: the model "
            f"says {strict.outcome}, held from {strict.held_from}",
        )
        return strict

    def op_decide_after(self, hand: Hand) -> Any:
        first = self.some()
        if first is None:
            return None
        draw, after = self.planner, [first]
        if draw.randrange(4) == 0:
            # After a second: of the same run mostly; of any now and then (two runs: refused).
            run = self.model.run_of(first)
            same = [i for i in self.model.decisions if self.model.run_of(i) == run]
            after.append(draw.choice(same) if draw.randrange(4) else self.some() or first)
        mixed = draw.randrange(10) == 0  # a live run and a shadow one never join: refused
        return self.op_decide(hand, after=after, shadow=self.model.decisions[first].shadow != mixed)

    def op_ask(self, hand: Hand) -> Any:
        ident = self.some()
        if ident is None:
            return None
        entry = self.planner.choice(list(MENU))
        return self.asking(hand, ident, entry, other=self.planner.randrange(8) == 0)

    def op_ask_released(self, hand: Hand) -> Any:
        """An action an automated decision releases on its own word, not asked of it yet where
        there is one: what a hold stops."""
        ident = self.some(lambda made: made.outcome == "AUTO")
        if ident is None:
            return None
        asked = {(action.name, action.arguments) for action in self.model.decisions[ident].actions}
        fresh = [entry for entry in RELEASED_ALONE if (entry[0], canonical(entry[1])) not in asked]
        return self.asking(hand, ident, self.planner.choice(fresh or list(RELEASED_ALONE)))

    def asking(self, hand: Hand, ident: str, entry: Entry, *, other: bool = False) -> Any:
        """An action asked of a decision: of the version of the agent that made it, or
        (`other`) of another one, where the instance has one."""
        name, arguments = entry
        want = self.model.decisions[ident]
        version = self.version_of(want.digest, hand, other=other)
        if version is None:
            version = self.version_of(want.digest, hand) or 0
        digest = hand.instance.agents[version].agent.digest

        def run(instance: Instance) -> Any:
            return instance.agents[version].authorize_action(ident, name, arguments)

        def on_commit(op: Op) -> None:
            op.result = self.asked(op, ident, name, arguments)

        def on_answer(op: Op) -> None:
            if op.error is not None:
                self.failed(op)
            elif op.committed is None:
                self.found("kept", f"#{op.n} was answered an action that no commit kept")
            else:
                answer = op.answer
                said = (answer["name"], answer["effect"], answer["disposition"], answer["reason"])
                if (said, answer["repeated"]) != op.expect:
                    self.found("model", f"#{op.n} ({op.label}) was answered {said}: {op.expect}")

        label = f"ask {name} of {ident}{' by another version' if digest != want.digest else ''}"
        return label, run, on_commit, on_answer, {"digest": digest}

    def asked(self, op: Op, ident: str, name: str, arguments: Mapping[str, Any]) -> str:
        """The model is told of an action asked for, as the engine could have read the holds:
        now, or at a moment since the operation began. Released on its own word with a hold
        in force at its commit, it is a finding."""
        model = self.model
        now_stopped = model.stopped(op.digest)
        read: dict[bool, tuple[Any, bool]] = {}
        for stopped in self.holds_read(op):
            trial = copy.deepcopy(model)
            with trial.reading(stopped=stopped):
                action, again = trial.ask(ident, name, arguments, op.digest)
            read[stopped] = (action.shown()[:4], again)
        chosen = now_stopped
        if len(set(read.values())) > 1:
            # What the engine answered depends on when it read the holds: the chain says which.
            last = self.reader.all(
                "SELECT payload FROM audit_events WHERE decision_id = ? AND event = ? "
                "ORDER BY seq DESC LIMIT 1",
                (ident, "action.proposed"),
            )
            payload = json.loads(last[0]["payload"]) if last else {}
            wrote = (payload.get("disposition"), payload.get("reason"))
            matching = [s for s, (shown, _) in read.items() if shown[2:] == wrote]
            if now_stopped not in matching and matching:
                chosen = matching[0]
                if now_stopped and not chosen:
                    self.found(
                        "hold passed",
                        f"#{op.n} ({op.label}) was released on its own word with a hold in force",
                    )
        with model.reading(stopped=chosen):
            action, again = model.ask(ident, name, arguments, op.digest)
        op.expect = (action.shown()[:4], again)
        if not again:
            last = self.reader.all(
                "SELECT payload FROM audit_events WHERE decision_id = ? AND event = ? "
                "ORDER BY seq DESC LIMIT 1",
                (ident, "action.proposed"),
            )
            made = json.loads(last[0]["payload"])["action_id"] if last else None
            if made is not None and made not in self.known_actions:
                self.known_actions.add(made)
                op.ids["action"] = made
        return f"{action.disposition}/{action.reason}{' again' if again else ''}"

    def op_hold(self, hand: Hand) -> Any:
        setting = sum(1 for op in self.under_way if op.kind == "hold")
        if len(self.model.holds) + setting >= 2:
            return None
        draw = self.planner
        scope = draw.choice(COVERING if draw.randrange(3) else SCOPES)
        found = {
            "everyone": Hold(None, None, None),
            "organization": Hold(ORG, None, None),
            "agent": Hold(ORG, AGENT, None),
            "this version": Hold(None, AGENT, self.digests[0]),
            "that version": Hold(None, AGENT, self.digests[-1]),
            "elsewhere": Hold("another-organization", None, None),
            "another agent": Hold(None, "mendari-test/another", None),
            "no version": Hold(ORG, AGENT, "sha256:" + "0" * 64),
        }[scope]

        def run(instance: Instance) -> Any:
            # As the route that sets a hold: its id drawn once, tried again with it while the
            # store is busy (one hold, however many tries), then this instance forgets what it
            # kept of the holds.
            hold_id = ids.token_hex(8)
            made = retried(
                lambda: instance.store.hold_automation(
                    org=found.org,
                    agent_id=found.agent_id,
                    agent_digest=found.agent_digest,
                    reason="a synthetic drill",
                    set_by="test",
                    hold_id=hold_id,
                ),
                until=clock.monotonic() + HOLD_TRIES_S,
            )
            instance.forget_holds()
            return made

        def on_commit(op: Op) -> None:
            known = set(self.model.holds)
            new = [
                row["id"]
                for row in self.reader.all(
                    "SELECT id FROM automation_holds WHERE lifted_at IS NULL"
                )
                if row["id"] not in known
            ]
            if len(new) != 1:
                self.found("kept", f"#{op.n}'s commit left {len(new)} new holds, not one")
                return
            self.model.hold(new[0], found)
            op.ids["hold"] = new[0]
            op.result = new[0]

        def on_answer(op: Op) -> None:
            if op.error is not None:
                self.failed(op)
            elif op.answer["id"] != op.ids.get("hold"):
                self.found("kept", f"#{op.n} was answered a hold that no commit kept")

        return f"hold {scope}", run, on_commit, on_answer, {}

    def op_lift(self, hand: Hand) -> Any:
        if not self.model.holds:
            return None
        hold_id = self.planner.choice(sorted(self.model.holds))

        def run(instance: Instance) -> Any:
            lifted = instance.store.lift_hold(hold_id, lifted_by="test", org=None)
            instance.forget_holds()
            return lifted

        def on_commit(op: Op) -> None:
            op.expect = hold_id in self.model.holds  # lifted by another worker meanwhile: False
            if op.expect:
                self.model.lift(hold_id)
            op.result = f"{'lifted' if op.expect else 'none such'}"

        def on_answer(op: Op) -> None:
            if op.error is not None:
                self.failed(op)
            elif op.committed is not None and op.answer is not op.expect:
                self.found("model", f"#{op.n} ({op.label}) answered {op.answer}: {op.expect}")

        return f"lift {hold_id}", run, on_commit, on_answer, {}

    def action_ids(self, ident: str) -> list[str]:
        """A decision's actions, in the order the chain holds them (the model's own)."""
        rows = self.reader.all(
            "SELECT payload FROM audit_events WHERE decision_id = ? AND event = ? ORDER BY seq",
            (ident, "action.proposed"),
        )
        return [json.loads(row["payload"])["action_id"] for row in rows]

    def reviewing(
        self,
        ident: str,
        label: str,
        verdicts: Mapping[str, str],
        release: Sequence[int],
        deny: Sequence[int],
        ids_: Sequence[str],
        said: str,
    ) -> Any:
        """A review of `ident` as given, held to the model at its commit, or to the model's
        refusal."""

        def run(instance: Instance) -> Any:
            return instance.store.resolve_review(
                ident,
                final_label=label,
                reviewer="a reviewer",
                texts=dict(verdicts) or None,
                release_actions=[ids_[position] for position in release],
                deny_actions=[ids_[position] for position in deny],
            )

        def on_commit(op: Op) -> None:
            refused = self.model.review(ident, label, texts=verdicts, release=release, deny=deny)
            if refused is not None:
                self.found(
                    "model", f"#{op.n} ({op.label}) was taken: the model refuses it, {refused.why}"
                )
            op.result = "resolved"

        def on_answer(op: Op) -> None:
            if isinstance(op.error, ReviewError):
                trial = copy.deepcopy(self.model)
                if trial.review(ident, label, texts=verdicts, release=release, deny=deny) is None:
                    self.found("model", f"#{op.n} ({op.label}) was refused: the model takes it")
                op.result = "refused"
            elif op.error is not None:
                self.failed(op)
            elif op.committed is None:
                self.found("kept", f"#{op.n} was answered a review that no commit kept")
            else:
                want = self.model.decisions[ident]
                by_id = dict(zip(self.action_ids(ident), want.actions, strict=False))
                for action in op.answer.get("actions", []):
                    held = by_id.get(action["id"])
                    stands = None if held is None else (held.disposition, held.reason)
                    if stands != (action["disposition"], action["reason"]):
                        self.found(
                            "model",
                            f"#{op.n} ({op.label}) resolved {action['name']} as "
                            f"{action['disposition']}/{action['reason']}: {stands}",
                        )

        return f"review {ident} {said}", run, on_commit, on_answer, {}

    def op_review(self, hand: Hand) -> Any:
        ident = self.some(lambda made: made.status == "pending")
        if ident is None:
            return None
        draw, want = self.planner, self.model.decisions[ident]
        confirm = draw.randrange(3) > 0
        texts, naming = draw.choice(TEXTS), draw.choice(NAMING)
        salt = draw.randrange(1000)
        label = LABELS[salt % len(LABELS)]
        if want.recommendation is not None:
            others = [found for found in LABELS if found != want.recommendation]
            label = want.recommendation if confirm else others[salt % len(others)]
        verdicts = {
            name: ("release", "withhold")[n % 2] if texts == "mixed" else texts
            for n, name in enumerate(sorted(want.texts), start=salt)
        }
        held = want.held()
        release = {"all": held, "some": held[::2]}.get(naming, [])
        deny = {"deny": held, "some": held[1::2]}.get(naming, [])
        said = f"{'confirm' if confirm else 'override'} texts {texts} actions {naming}"
        return self.reviewing(ident, label, verdicts, release, deny, self.action_ids(ident), said)

    def op_review_again(self, hand: Hand) -> Any:
        """A decision that awaits no review takes none."""
        ident = self.some(lambda made: made.status != "pending")
        if ident is None:
            return None
        label = self.planner.choice(LABELS)
        return self.reviewing(ident, label, {}, [], [], self.action_ids(ident), "that awaits none")

    def op_review_wrongly(self, hand: Hand) -> Any:
        """A review whose verdicts are not the held texts', or that names an action the
        decision does not hold, or one to release and to deny: refused whole."""
        ident = self.some(lambda made: made.status == "pending" and bool(made.texts))
        if ident is None:
            return None
        draw, want = self.planner, self.model.decisions[ident]
        fault, salt = draw.choice(FAULTS), draw.randrange(1000)
        label = want.recommendation or "other"
        verdicts: dict[str, str] = dict.fromkeys(want.texts, "release")
        release: list[int] = []
        deny: list[int] = []
        ids_ = [*self.action_ids(ident), "no-such-action"]
        if fault == "no verdicts":
            verdicts = {}
        elif fault == "a verdict short":
            verdicts.pop(sorted(verdicts)[salt % len(verdicts)])
        elif fault == "another text":
            verdicts["a_text_it_does_not_hold"] = "release"
        elif fault == "not held":
            free = [n for n in range(len(ids_)) if n not in want.held()]
            release = [free[salt % len(free)]]
        elif want.held():
            release = deny = want.held()[:1]
        else:
            return None  # nothing is held to name twice
        return self.reviewing(ident, label, verdicts, release, deny, ids_, f"wrongly: {fault}")

    def op_outcome(self, hand: Hand) -> Any:
        ident = self.some()
        if ident is None:
            return None
        label = self.planner.choice(LABELS)

        def run(instance: Instance) -> Any:
            instance.store.record_outcome(
                ident, final_label=label, source="ehr", recorded_by="test"
            )

        def on_commit(op: Op) -> None:
            if self.model.outcome(ident, label) is not None:
                self.found("model", f"#{op.n} ({op.label}) was taken: its review is awaited")
            op.result = "recorded"

        def on_answer(op: Op) -> None:
            if isinstance(op.error, ReviewError):
                if copy.deepcopy(self.model).outcome(ident, label) is None:
                    self.found("model", f"#{op.n} ({op.label}) was refused: the model takes it")
                op.result = "refused"
            elif op.error is not None:
                self.failed(op)

        return f"outcome {label} of {ident}", run, on_commit, on_answer, {}

    def op_feedback(self, hand: Hand) -> Any:
        ident = self.some()
        if ident is None:
            return None
        rating: Literal["up", "down"] = self.planner.choice(("up", "down"))

        def run(instance: Instance) -> Any:
            instance.store.record_feedback(ident, rating=rating, reporter="a reviewer")

        def on_commit(op: Op) -> None:
            self.model.feedback(ident, rating)
            op.result = "rated"

        def on_answer(op: Op) -> None:
            if op.error is not None:
                self.failed(op)

        return f"rate {rating} {ident}", run, on_commit, on_answer, {}

    def op_integrate(self, hand: Hand) -> Any:
        def run(instance: Instance) -> Any:
            integrator = instance.integrators.setdefault(
                hand.name, Integrator(instance.store, LOG_KEY)
            )
            return integrator.turn()

        def on_answer(op: Op) -> None:
            if op.error is not None:
                self.failed(op)
            elif op.answer.alert is not None:
                self.found("log", f"#{op.n} said {op.answer.alert}: {op.answer.why}")
            else:
                op.result = f"{op.answer.leaves} leaves" if op.answer.ran else "gave way"

        return "a turn of the integrator", run, None, on_answer, {}

    def op_wait(self, hand: Hand) -> Any:
        seconds = self.planner.choice((0.2, 1.5, 6.0))  # the last: longer than a hold is kept

        def run(instance: Instance) -> Any:
            self.scheduler.sleep(seconds)

        return f"wait {seconds:g} s", run, None, None, {}

    def failed(self, op: Op) -> None:
        """An operation that ended with an error: one the simulation made (a commit that failed,
        or ran out of time, which leaves nothing kept), or a finding."""
        made = op.told is not None and op.told[0] in ("busy", "fail")
        if made and isinstance(op.error, CommitFailed | StoreBusy) and op.committed is None:
            op.result = "failed as told"
            return
        self.found("error", f"#{op.n} ({op.label}) raised {type(op.error).__name__}: {op.error}")

    # -- the end of the run ------------------------------------------------------------------

    def close(self) -> None:
        """Close what the run opened: its own connection and every store. More than once is
        the same as once."""
        reader: Reader | None = getattr(self, "reader", None)
        if reader is not None:
            with suppress(Exception):
                reader.close()
        for store in self.stores:
            with suppress(Exception):
                store.close()

    def judged(self) -> Run:
        """The run, once over: the chain verifies, no hold was passed, every decision is in the
        store as the model has it, and the store holds what was committed and no more."""
        self.close()
        with AuditStore(self.target) as store:
            verified = store.verify()
            if verified["ok"] is not True:
                said = {key: value for key, value in verified.items() if key != "ok"}
                self.found("verify", f"the chain does not verify: {str(said)[:300]}")
            with store._db.session(exclusive=False) as db:
                events = [
                    {**row, "payload": json.loads(row["payload"])}
                    for row in db.all(
                        "SELECT seq, decision_id, event, payload, created_at, hash "
                        "FROM audit_events ORDER BY seq"
                    )
                ]
                rows = {
                    row["id"]: row
                    for row in db.all(
                        "SELECT id, outcome, org, agent_id, agent_digest, latency_ms FROM decisions"
                    )
                }
                holds = {
                    row["id"]
                    for row in db.all("SELECT id FROM automation_holds WHERE lifted_at IS NULL")
                }
            for finding in check_stop_order(events, rows):
                self.found(
                    "hold order",
                    f"the chain shows a {finding.stop} passed by a {finding.event} "
                    f"of {finding.decision_id}",
                )
            if set(rows) != set(self.model.decisions):
                extra = sorted(set(rows) - set(self.model.decisions))
                missing = sorted(set(self.model.decisions) - set(rows))
                self.found("kept", f"decisions nobody committed {extra}, or lost {missing}")
            if holds != set(self.model.holds):
                self.found("kept", f"the store holds {sorted(holds)}: {sorted(self.model.holds)}")
            checker = Steps(store, [], closes=False)
            checker.model = self.model
            for ident in sorted(set(rows) & set(self.model.decisions)):
                try:
                    checker.check([ident])
                except AssertionError:
                    item, want = store.get(ident) or {}, self.model.decisions[ident]
                    held = [
                        (a["name"], a["disposition"], a["reason"]) for a in item.get("actions", [])
                    ]
                    self.found(
                        "model",
                        f"{ident} is not as the model has it: the store holds "
                        f"{item.get('outcome')}, {item.get('review_status')}, actions {held}; "
                        f"the model {want.outcome}, {want.status}, actions "
                        f"{[(a.name, a.disposition, a.reason) for a in want.actions]}",
                    )
            if verified["ok"] is True:
                self.judge_log(store, [event["seq"] for event in events])
        return Run(
            seed=self.seed,
            plan=self.plan,
            trace=list(self.scheduler.trace),
            log=list(self.log),
            events=events,
            rows=rows,
            latencies={ident: row["latency_ms"] for ident, row in sorted(rows.items())},
            findings=list(self.findings),
            ops=list(self.ops),
        )

    def judge_log(self, store: AuditStore, seqs: list[int]) -> None:
        """The log, once an integrator that begins here took what is left: each committed event is
        exactly one leaf, in the chain's order, and the whole verifies."""
        last = Integrator(store, LOG_KEY)
        said = last.turn()
        while said.more:
            said = last.turn()
        if said.alert is not None:
            self.found("log", f"the last turn said {said.alert}: {said.why}")
            return
        made = [leaf.seq for leaf in log_tables.leaves(self.target) if isinstance(leaf, EventLeaf)]
        if made != seqs:
            self.found("log", f"the log holds the events {made}, the chain {seqs}")
        try:
            log_tables.verified(self.target, LOG_KEY)
        except LogRefused as refused:
            self.found("log", f"the log does not verify: {refused}")


@contextmanager
def _looking_up(simulation: Simulation) -> Iterator[None]:
    """A cut write's look-up (`PostgresBackend.outcome`, ADR-0033) as one step of the operation
    whose write was cut, as an instance's opening again is one: the reader it looks on reaches
    the fail points of a session, which neither say that the operation's own session holds no
    lock nor commit the operation. It runs unchanged."""
    outcome = PostgresBackend.outcome

    def looked_up(backend: PostgresBackend, xid: str, pid: int) -> Any:
        worker = simulation.scheduler.current()
        hand = simulation.hands.get(worker) if worker is not None else None
        if hand is None:
            return outcome(backend, xid, pid)
        hand.looking = True
        try:
            return outcome(backend, xid, pid)
        finally:
            hand.looking = False

    with mock.patch.object(PostgresBackend, "outcome", looked_up):
        yield


@contextmanager
def _bounds(plan: Plan) -> Iterator[None]:
    """The deployment's database bounds for a run's stores: a pool that holds a connection for
    every worker at once, on each instance (a worker that waits holds one); a short wait for a
    lock, which no session of a run should ever wait for (one that did fails soon); and no
    bound on a transaction's idle time, which here is the scheduler's doing."""
    wanted = {
        "MENDARI_DB_POOL": str(max(8, plan.workers + 2)),
        "MENDARI_DB_WRITERS": str(max(4, plan.workers)),
        "MENDARI_DB_COUNTERS": str(max(4, plan.workers)),  # ADR-0036: a worker's counters
        "MENDARI_DB_LOCK_WAIT_S": "1",
        # A worker that waits its turn inside a transaction is idle for as long as the others
        # run, on the operating system's clock: no idle bound, or a slow machine ends it.
        "MENDARI_DB_IDLE_S": "0",
    }
    before = {name: os.environ.get(name) for name in wanted}
    os.environ.update(wanted)
    try:
        yield
    finally:
        for name, value in before.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def run_on(kind: str, base: Path, folders: Sequence[Path], seed: int, plan: Plan | str) -> Run:
    """One run on an empty database of its own: a SQLite file under `base`, or a Postgres
    schema dropped afterwards (the test is skipped where no Postgres is given)."""
    if kind == "sqlite":
        return simulate(str(base / f"{uuid.uuid4().hex}.db"), folders, seed, plan)
    with postgres_target() as target:
        return simulate(target, folders, seed, plan)


def simulate(target: str, folders: Sequence[Path], seed: int, plan: Plan | str = "mixed") -> Run:
    """One run of `plan` from `seed`, on the empty database at `target` (a SQLite file's path,
    never `:memory:`, or a Postgres URL), with the two versions of the fixture agent in
    `folders` (`review_machine.versions`)."""
    if target == ":memory:":
        raise ValueError("a simulation runs on a database file: SQLite in memory is one connection")
    simulation = Simulation(target, folders, seed, PLANS[plan] if isinstance(plan, str) else plan)
    try:
        simulation.run()
        return simulation.judged()
    finally:
        simulation.close()  # however it ended: no connection is left to the collector
