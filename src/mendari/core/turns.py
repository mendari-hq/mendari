# SPDX-License-Identifier: Apache-2.0
"""Turns at a process's own work, so that one organization's decisions do not slow another's
(statement 5 of docs/engineering-standard.md; notes/plans/e3-trials/org-isolation.md), and so that
all of them together leave the event loop its time. Two limits: `alone`
(`MENDARI_DECISIONS_AT_WORK`, 8 unless set, or none where the slots are off) and `pair`
(`MENDARI_TURNS`, a trial, off unless set).
With both 0 there is no `Turns`, and every function here returns at once.

**`alone`: the most at work at once, whoever asks.** Every slot's decision runs in threads that
share the interpreter's lock with the event loop, which refuses what the slots do not admit. With
32 running the loop waits behind them, and on slow machines the refusals were late (the trial and
its cost: notes/plans/e3-trials/late-cure.md). With `alone`, that many stretches run and the other
admitted decisions wait, in the order below: nobody is light and nobody steps aside. It is a limit
on starts, not a strict bound: a hook's kept slot, a light piece (with `pair`) and a wait that ran
out run past it, and hold a place while they run. A piece asks once it is admitted: sign-in and
the checks after it are not counted, and a replay or a refusal there waits for nothing. A remote
call is no stretch, so slow agents still overlap up to the slots. Work that is no piece (below) is
not counted at all. It adds at most `PIECE_WAIT_S` to a decision, `WAIT_S` at a time.

**`pair`: the rest of this page**, and the limit in force instead of `alone` while two organizations
are at work.

A process serves its capacity with about one decision at a time (the interpreter's lock, two
processors), and the slots (`server/capacity.py`) admit 32. So a busy organization's admitted
decisions all run together, and another's waits among them at every round trip. With turns, while
two organizations are at work, the busy ones start no more than `pair` pieces at once between them,
and none while a lightly loaded one runs. The rest wait their turn. Nothing is refused here,
but where a piece mostly waits (a starved machine, a database far away) so few at once do less work
in all, and the slots fill and refuse sooner, a lightly loaded organization's too.

- **A piece** is one request for a decision (`server/capacity.py` `takes_turn`): the decide
  routes and CDS Hooks. Evaluations, job slices, draft tests and connection checks take no turn.
- **A stretch** is a piece's work in this process, its database sessions included. The time it
  waits for a remote call (`away`) or for its caller's body (`Turns.receiving`) is not.
- **At work**: an organization with a piece running or waiting, or that had one in the last
  `HOLD_S`. One alone meets `alone` only, so another's request holds it to
  `pair` for `HOLD_S` at most.
- **Light or busy**, as a piece asks: the organizations seen in the last `REMEMBER_S` share `pair`
  by max-min. In order of demand (the pieces each has had in hand, averaged over `TAU_S`), one
  that asks for no more than an equal part of what is left is light, and the first that asks for
  more makes itself and every one after it busy. A new organization counts as busy until its
  demand is seen to be small. The average is slow to see a burst after a pause, so a light
  organization's piece is light only while fewer than `pair` of its own run and none waits: the
  rest of them wait as a busy one's do.
- **The rule.** A light piece starts at once. A busy one starts while fewer than `pair` busy
  stretches run, no light one does and nobody waits. As a stretch ends, a new organization is
  next, then one whose demand is light, then the one granted least recently, what resumes before
  what starts.
- **A busy piece steps aside** as it opens a database session (`step`), where a light one runs or
  more than `pair` do while another organization waits: never while it holds a session, so that no
  wait here holds a connection, a row or the chain's lock.
- **A light piece keeps its turn** through the first `KEEP_S` of a remote call, so that a fast
  agent's service does not let a busy organization in half way through its decision. Either keeps
  it as long for its body, which has nearly always arrived.
- **Every wait ends** after `WAIT_S`, or sooner with its work's own time (`core/db.py`
  `time_left`), and one piece's waits after `PIECE_WAIT_S` in all. The piece then runs all the
  same, and is counted (`mendari.turns.forced`). What a decision waits here is not taken from the
  deadline its remote calls share (`providers/deadline.py` `waited_its_turn`), so a wait makes no
  call fail that would have had its time.
- **A slot that CDS Hooks keep** never waits: it counts in its organization's demand and as
  running.
- **A stop** (`open`) limits nothing from then on.

Each process knows its own traffic alone: organizations served by two processes still meet at the
database. A turn decides when a piece runs, never whether, nor anything it decides or records but
its times. An error in here limits nothing from then on and is logged once."""

from __future__ import annotations

import asyncio
import logging
import math
import threading
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, MutableMapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from typing import Any, Literal

from mendari.core import clock
from mendari.core.telemetry import turn_waited

logger = logging.getLogger("mendari.turns")

WAIT_S = 1.0
PIECE_WAIT_S = 5.0
KEEP_S = 0.010
TAU_S = 2.0
# How long an organization's demand is remembered, and how long after its last piece it still
# limits the busy ones: several times the pause between a lightly loaded one's requests, and no
# longer, since they lose throughput meanwhile.
REMEMBER_S = 60.0
HOLD_S = 2.0
# The organizations remembered, at most, but for those with a piece in hand.
ORGS_MOST = 256

# When a piece waited: before its work began, as it came back from a call (or with its body), or
# where it stepped aside.
At = Literal["start", "return", "session"]
Message = MutableMapping[str, Any]
Wake = Callable[[], None]


class _Org:
    """What is known of one organization's pieces."""

    __slots__ = ("back", "demand", "granted", "n", "new", "running", "seen")

    def __init__(self, now: float, demand: float) -> None:
        self.n = 0  # its pieces running or waiting for a turn
        self.running = 0  # those running
        self.demand = demand  # the mean of `n`, as of `seen`
        self.seen = now  # when `n` last changed
        self.granted = 0  # the place of its last turn in the order turns were given
        self.back: deque[Turn] = deque()  # resuming
        self.new: deque[Turn] = deque()  # starting

    def demand_at(self, now: float) -> float:
        return self.n + (self.demand - self.n) * math.exp((self.seen - now) / TAU_S)

    def moved(self, now: float, by: int) -> None:
        self.demand, self.seen = self.demand_at(now), now
        self.n += by


class Turn:
    """One piece of work and where it stands. Everything here is read and written under its
    `Turns`' lock."""

    __slots__ = ("ended", "kept", "light", "loop", "org", "outs", "state", "trip", "turns",
                 "waited_s", "wake")  # fmt: skip

    def __init__(self, turns: Turns, org: str, kept: bool, loop: asyncio.AbstractEventLoop) -> None:
        self.turns = turns
        self.org = org
        self.kept = kept  # in a slot CDS Hooks keep: never waits
        self.loop = loop
        self.state: Literal["out", "waiting", "running"] = "out"
        self.light = False  # as its stretch began
        self.outs = 0  # its remote calls under way
        self.trip = 0  # which time out of the process this is: what a late timer is checked by
        self.wake: Wake = _nothing
        self.ended = False
        self.waited_s = 0.0

    def end(self) -> None:
        self.turns.end(self)


def _nothing() -> None:
    return None


# The piece this context works for: the thread pool copies it to the request's threads.
TURN: ContextVar[Turn | None] = ContextVar("mendari_turn", default=None)
# The database sessions this work holds open (`holding`).
_HOLDING: ContextVar[int] = ContextVar("mendari_turn_sessions", default=0)


class Turns:
    """The turns of one process: at most `alone` stretches at once, and at most `pair` of busy
    organizations while two are at work (0: no such limit)."""

    def __init__(self, *, alone: int = 0, pair: int = 0) -> None:
        if min(alone, pair) < 0 or not (alone or pair):
            raise ValueError("turns are of one piece at least")
        if alone and pair > alone:
            raise ValueError("two organizations are never let more at once than one")
        self.alone = alone
        self.pair = pair
        self.opened = False
        self._lock = threading.Lock()
        self._orgs: dict[str, _Org] = {}
        self._heavy = 0  # stretches of busy organizations running
        self._light = 0  # and of light ones
        self._given = 0
        self._said = False

    # -- a piece ---------------------------------------------------------------------------------

    async def start(self, org: str, *, kept: bool = False) -> Turn:
        """A turn for a piece of `org`'s work, waited for on the event loop: it holds no thread.
        Cancelled while it waits, the piece is out of its queue."""
        loop = asyncio.get_running_loop()
        turn = Turn(self, org, kept, loop)
        with self._never_failing():
            await self._ask_on_loop(turn, "start")
        return turn

    def end(self, turn: Turn) -> None:
        """The piece is over, from any thread. Ending twice does nothing."""
        with self._never_failing():
            with self._lock:
                if turn.ended:
                    return
                turn.ended = True
                woken = self._leave(turn)
            _wake(woken)

    def open(self) -> None:
        """Limit nothing from now on (a stop). Only a flag, since a signal's handler sets it and
        could have interrupted the lock's holder: whoever waits is let go as the next stretch
        ends, and waits `WAIT_S` at most."""
        self.opened = True

    def receiving(
        self, turn: Turn, receive: Callable[[], Awaitable[Message]]
    ) -> Callable[[], Awaitable[Message]]:
        """`receive`, the wait for each part of the request's body no part of its stretch past
        `KEEP_S`: a caller slow to send holds no turn. `receive` bounds its own time
        (`server/guard.py` `BodyCap`): a wait for the turn, after it, is none of the caller's.
        Once the body is whole, or the caller gone, `receive` as it is."""
        whole = False

        async def received() -> Message:
            nonlocal whole
            if whole:
                return await receive()
            with self._never_failing():
                self._out(turn, keep=True)
            # Cut here (the caller too slow, the request cancelled), the piece stays out: it
            # takes no turn again, and is about to end.
            message = await receive()
            whole = not message.get("more_body", False)
            with self._never_failing():
                if self._in(turn):
                    await self._ask_on_loop(turn, "return")
            return message

        return received

    def counts(self) -> dict[str, int]:
        """What is in hand now: stretches running of each kind, pieces waiting, and pieces
        running or waiting by what each organization counts."""
        with self._lock:
            return {
                "heavy": self._heavy,
                "light": self._light,
                "waiting": sum(len(org.back) + len(org.new) for org in self._orgs.values()),
                "pieces": sum(org.n for org in self._orgs.values()),
            }

    # -- out of the process, and back ------------------------------------------------------------

    def _out(self, turn: Turn, *, keep: bool) -> None:
        """The piece waits for something outside the process. Of parallel waits only the first
        gives its turn up, at once or after `KEEP_S`."""
        woken: list[Wake] = []
        with self._lock:
            turn.outs += 1
            if turn.ended or turn.outs > 1:
                return
            turn.trip += 1
            trip = turn.trip
            keeping = turn.state == "running" and keep
            if not keeping:
                woken = self._leave(turn)
        if keeping:
            # A loop already closed runs no timer: the piece's end gives its turn back.
            with suppress(RuntimeError):
                turn.loop.call_soon_threadsafe(turn.loop.call_later, KEEP_S, self._late, turn, trip)
        _wake(woken)

    def _late(self, turn: Turn, trip: int) -> None:
        """The time a piece keeps its turn while away is up: given up, if it is still on that
        trip. One lock for this and the return (`_in`), so neither sees half of the other."""
        with self._never_failing():
            with self._lock:
                woken = self._leave(turn) if turn.outs and turn.trip == trip else []
            _wake(woken)

    def _in(self, turn: Turn) -> bool:
        """One of the piece's waits outside is over: whether it needs a turn again."""
        with self._lock:
            turn.outs -= 1
            if turn.outs or turn.ended:
                return False
            turn.trip += 1  # a timer still to come is of the trip before
            return turn.state == "out"

    # -- the waits -------------------------------------------------------------------------------

    async def _ask_on_loop(self, turn: Turn, at: At) -> None:
        loop, granted = turn.loop, asyncio.Event()

        def wake() -> None:
            with suppress(RuntimeError):  # the loop is closed: nobody waits on it
                loop.call_soon_threadsafe(granted.set)

        if self._ask(turn, wake, at):
            return
        began, forced = clock.monotonic(), False
        try:
            async with asyncio.timeout(self._patience(turn)):
                await granted.wait()
        except TimeoutError:
            forced = self._force(turn)
        except BaseException:
            with self._lock:
                woken = self._leave(turn)
            _wake(woken)
            raise
        self._waited(turn, at, clock.monotonic() - began, forced)

    def _ask_on_thread(self, turn: Turn, at: At) -> None:
        granted = threading.Event()
        if not self._ask(turn, granted.set, at):
            self._wait_on_thread(turn, granted, at)

    def _wait_on_thread(self, turn: Turn, granted: threading.Event, at: At) -> None:
        from mendari.core import idempotency  # each reads what reads this module
        from mendari.providers import deadline

        began, forced = clock.monotonic(), False
        if not granted.wait(self._patience(turn)):
            forced = self._force(turn)
        waited = clock.monotonic() - began
        self._waited(turn, at, waited, forced)
        deadline.waited_its_turn(waited)
        claim = idempotency.claimed("decision")
        if claim is not None and claim.decision_deadline is not None:
            claim.decision_deadline += waited  # a keyed decision's, fixed as its key was reserved

    def _patience(self, turn: Turn) -> float:
        """How long this wait may last."""
        from mendari.core.db import time_left  # it calls `step`

        left = min(WAIT_S, PIECE_WAIT_S - turn.waited_s)
        work = time_left()
        return max(0.0, left if work is None else min(left, work))

    def _waited(self, turn: Turn, at: At, seconds: float, forced: bool) -> None:
        turn.waited_s += seconds
        turn_waited(at, seconds, forced=forced)

    def _force(self, turn: Turn) -> bool:
        """The wait ran out: the piece runs all the same. False if it was let go meanwhile."""
        with self._lock:
            if turn.state != "waiting":
                return False
            self._unqueue(turn)
            self._grant(turn, light=False)
            return True

    def _step(self, turn: Turn) -> None:
        granted = threading.Event()
        with self._lock:
            if turn.state != "running" or turn.light or turn.kept or turn.outs or self.opened:
                return
            others = any(
                org.back or org.new for name, org in self._orgs.items() if name != turn.org
            )
            if not (self.pair and (self._light or (self._heavy > self.pair and others))):
                return
            org = self._orgs[turn.org]
            self._heavy -= 1
            org.running -= 1
            turn.state, turn.wake = "waiting", granted.set
            org.back.appendleft(turn)
            woken = self._next()
        _wake(woken)
        self._wait_on_thread(turn, granted, "session")

    # -- the rule (the lock held) ----------------------------------------------------------------

    def _ask(self, turn: Turn, wake: Wake, at: At) -> bool:
        now = clock.monotonic()
        with self._lock:
            if turn.ended or turn.state != "out":
                return True
            org = self._org(turn.org, now)
            org.moved(now, 1)
            paired = self._paired(now)
            light = (
                paired
                and org.running < self.pair
                and not (org.back or org.new)
                and org.demand_at(now) <= self._light_most(now)
            )
            if (
                light
                or not (paired or self.alone)
                or turn.kept
                or self.opened
                or (
                    self._room(paired)
                    and not any(each.back or each.new for each in self._orgs.values())
                )
            ):
                self._grant(turn, light=light)
                return True
            turn.state, turn.wake = "waiting", wake
            (org.new if at == "start" else org.back).append(turn)
            return False

    def _org(self, name: str, now: float) -> _Org:
        org = self._orgs.get(name)
        if org is None:
            if len(self._orgs) >= ORGS_MOST:
                idle = [(each.seen, other) for other, each in self._orgs.items() if not each.n]
                if idle:
                    del self._orgs[min(idle)[1]]
            org = self._orgs[name] = _Org(now, float(self.pair or self.alone))
        return org

    def _paired(self, now: float) -> bool:
        """Whether `pair` is the limit in force: two organizations are at work. Those not seen for
        long are forgotten."""
        for name, org in list(self._orgs.items()):
            if not org.n and now - org.seen >= REMEMBER_S:
                del self._orgs[name]
        at_work = sum(org.n > 0 or now - org.seen < HOLD_S for org in self._orgs.values())
        return self.pair > 0 and at_work > 1

    def _light_most(self, now: float) -> float:
        """The most an organization's demand may be for it to be light, by max-min."""
        left, many = float(self.pair or self.alone), len(self._orgs)
        for demand in sorted(org.demand_at(now) for org in self._orgs.values()):
            if demand > left / many or many == 1:
                break
            left -= demand
            many -= 1
        return left / many

    def _room(self, paired: bool) -> bool:
        if paired:
            return self._heavy < self.pair and not self._light
        return not self.alone or self._heavy + self._light < self.alone

    def _grant(self, turn: Turn, *, light: bool) -> None:
        turn.state, turn.light, turn.wake = "running", light, _nothing
        if light:
            self._light += 1
        else:
            self._heavy += 1
        self._given += 1
        org = self._orgs[turn.org]
        org.running += 1
        org.granted = self._given

    def _unqueue(self, turn: Turn) -> None:
        org = self._orgs[turn.org]
        (org.back if turn in org.back else org.new).remove(turn)

    def _leave(self, turn: Turn) -> list[Wake]:
        """The piece neither runs nor waits from now on. Who was let go by it, itself included
        where it waited (another of its threads, then, which goes on without a turn)."""
        if turn.state == "out":
            return []
        woken: list[Wake] = []
        org = self._orgs[turn.org]
        if turn.state == "waiting":
            self._unqueue(turn)
            woken.append(turn.wake)
        else:
            org.running -= 1
            if turn.light:
                self._light -= 1
            else:
                self._heavy -= 1
        turn.state = "out"
        org.moved(clock.monotonic(), -1)
        return [*woken, *self._next()]

    def _next(self) -> list[Wake]:
        """Who runs now that there may be room."""
        woken: list[Wake] = []
        now = clock.monotonic()

        def place(org: _Org) -> tuple[bool, bool, int]:
            return org.granted > 0, org.demand_at(now) > light_most, org.granted

        while waiting := [org for org in self._orgs.values() if org.back or org.new]:
            if not (self.opened or self._room(self._paired(now))):
                break
            light_most = self._light_most(now)
            org = min(waiting, key=place)
            turn = (org.back or org.new).popleft()
            woken.append(turn.wake)  # called once the lock is given back
            self._grant(turn, light=False)
        return woken

    @contextmanager
    def _never_failing(self) -> Iterator[None]:
        """A decision never fails for its turn: an error in here limits nothing from then on."""
        try:
            yield
        except Exception as error:
            self.opened = True
            if not self._said:
                self._said = True
                logger.error("turns failed and are off until a restart (%s)", type(error).__name__)


def _wake(woken: list[Wake]) -> None:
    for wake in woken:
        wake()


# -- where the work passes --------------------------------------------------------------------


@contextmanager
def away() -> Iterator[None]:
    """A remote call, which is no part of its piece's stretch. Nothing without a turn."""
    turn = TURN.get()
    if turn is None:
        yield
        return
    turns = turn.turns
    with turns._never_failing():
        turns._out(turn, keep=turn.light)
    try:
        yield
    finally:
        with turns._never_failing():
            if turns._in(turn):
                turns._ask_on_thread(turn, "return")


def step() -> None:
    """A busy piece about to open a database session, holding none, lets a light organization's
    work go first. Nothing without a turn."""
    turn = TURN.get()
    if turn is not None and not _HOLDING.get():
        with turn.turns._never_failing():
            turn.turns._step(turn)


@contextmanager
def holding() -> Iterator[None]:
    """A database session is open: the work in the block steps aside for nobody (`step`)."""
    if TURN.get() is None:
        yield
        return
    token = _HOLDING.set(_HOLDING.get() + 1)
    try:
        yield
    finally:
        _HOLDING.reset(token)
