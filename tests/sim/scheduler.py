# SPDX-License-Identifier: Apache-2.0
"""A seeded baton scheduler (ADR-0031): several workers, one running at a time, and a seed
that says which runs next.

Each worker is a thread, but only the one that holds the baton runs. A worker hands the baton
back wherever it is told to (`pause`: the engine's fail points, through `core/failpoints.py`),
and the scheduler gives it to the next worker, drawn from a source the seed fixes. So a run is
its seed: the same seed interleaves the same workers at the same places, and what they wrote
is the same, byte for byte. The order of the hand-overs is the run's `trace`.

**Time is the scheduler's.** One tick is one millisecond of simulated time, and one passes
each time the baton is handed on (`monotonic`, `utc`: what a clock override reads). A worker
that sleeps (`sleep`) does not run until its time has come; when nobody else can run, the time
jumps to the soonest such worker. Nothing here waits on the operating system's clock but the
scheduler's own patience (`patience_s`), which ends a run that hangs.

**No worker waits while it holds the baton.** A worker about to take a lock another worker may
hold says so (`pause(..., wants=...)`), and is not chosen while the lock is held: whether it
is, the scheduler asks (`held`: the database itself, in a simulation), before each choice. A
run where nobody can run and nobody sleeps is stuck (`Stuck`), and says who waits for what.
"""

from __future__ import annotations

import contextvars
import math
import random
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

# The instant a run begins at, on both of its clocks.
EPOCH = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
BEGAN_S = 1_000.0


class Stuck(AssertionError):
    """A run that cannot go on: no worker can run and none sleeps, or one did not hand the
    baton back in time."""


class Stopped(BaseException):
    """What ends a worker of a run that was given up: no `Exception`, so nothing takes it for
    an error of the work."""


class Worker:
    """One thread of a run: where it waits (`at`), what it waits for, and how it ended."""

    def __init__(self, name: str, body: Callable[[], None]):
        self.name = name
        self.body = body
        self.at = "start"
        self.wants: Any = None  # a lock that must be free before it runs on
        self.wakes: int | None = None  # the tick it sleeps until
        self.done = False
        self.error: BaseException | None = None  # what its body raised, if it raised
        self._go = threading.Semaphore(0)
        self._thread: threading.Thread | None = None


class Scheduler:
    """Workers (`spawn`), run one at a time until all have ended (`run`), in an order `seed`
    fixes. `stay` is how likely the worker that just ran runs again (0: each choice is even;
    close to 1: long stretches of one worker, which is what lets one whole piece of work fall
    between two steps of another); drawn from the seed when not given. `held` says whether a
    lock a worker wants is held now. `seen`, if given, is called on the scheduler's own thread
    each time a worker hands the baton back, with that worker: where a simulation keeps its
    books, with no worker running."""

    def __init__(
        self,
        seed: int,
        *,
        stay: float | None = None,
        held: Callable[[Any], bool] = lambda lock: False,
        seen: Callable[[Worker], None] | None = None,
        patience_s: float = 120.0,
    ):
        self.random = random.Random(f"schedule/{seed}")
        self.stay = self.random.choice((0.0, 0.5, 0.8, 0.9, 0.95)) if stay is None else stay
        self.held = held
        self.seen = seen
        self.patience_s = patience_s
        self.now = 0  # ticks: simulated milliseconds since the run began
        self.trace: list[tuple[int, str, str]] = []  # (tick, worker, where it handed back)
        self.workers: list[Worker] = []
        self._back = threading.Semaphore(0)
        self._local = threading.local()
        self._last: Worker | None = None
        self._stopped = False

    # -- the run's clocks ----------------------------------------------------------------------

    def monotonic(self) -> float:
        return BEGAN_S + self.now / 1000

    def utc(self) -> datetime:
        return EPOCH + timedelta(milliseconds=self.now)

    # -- what a worker calls, on its own thread --------------------------------------------------

    def current(self) -> Worker | None:
        """The worker this thread is, None for any other thread (the scheduler's own, a
        thread of a library): what such a thread does is never part of the schedule."""
        return getattr(self._local, "worker", None)

    def pause(self, at: str, *, wants: Any = None) -> None:
        """Hand the baton back at `at`, and go on when it comes again. `wants`: a lock this
        worker is about to take, so that it goes on only while the lock is free. Nothing, on
        a thread that is no worker."""
        worker = self.current()
        if worker is None:
            return
        worker.at, worker.wants = at, wants
        self._back.release()
        worker._go.acquire()
        worker.wants = None
        if self._stopped:
            raise Stopped

    def sleep(self, seconds: float) -> None:
        """Go on once `seconds` of the run's time have passed (a tick at the least)."""
        worker = self.current()
        if worker is None:
            return
        worker.wakes = self.now + max(1, math.ceil(seconds * 1000))
        self.pause("sleep")

    # -- what the run's owner calls ------------------------------------------------------------

    def spawn(self, name: str, body: Callable[[], None]) -> Worker:
        """A worker that will run `body`, in a copy of the context this is called in (so what
        the caller installed, seeded and overrode holds in the worker)."""
        worker = Worker(name, body)
        context = contextvars.copy_context()
        worker._thread = threading.Thread(
            target=context.run, args=(self._main, worker), name=f"sim-{name}", daemon=True
        )
        self.workers.append(worker)
        worker._thread.start()
        return worker

    def run(self) -> None:
        """Run the workers, one at a time, until each has ended. Raises `Stuck` when the run
        cannot go on; a worker's own error is kept on it (`Worker.error`)."""
        try:
            while True:
                worker = self._next()
                if worker is None:
                    return
                self.now += 1
                worker.wakes = None
                self._last = worker
                worker._go.release()
                if not self._back.acquire(timeout=self.patience_s):
                    raise Stuck(
                        f"{worker.name} did not hand the baton back in {self.patience_s:g} s "
                        f"(it last waited at {worker.at})"
                    )
                self.trace.append((self.now, worker.name, "end" if worker.done else worker.at))
                if self.seen is not None:
                    self.seen(worker)
        finally:
            self._stop()

    # -- the scheduler's own -------------------------------------------------------------------

    def _main(self, worker: Worker) -> None:
        self._local.worker = worker
        worker._go.acquire()
        try:
            if not self._stopped:
                worker.body()
        except Stopped:
            pass
        except BaseException as error:  # a crash is one: the run's owner reads it
            worker.error = error
        finally:
            worker.done = True
            self._back.release()

    def _next(self) -> Worker | None:
        """The worker that runs next, None when all have ended. Time jumps to the soonest
        sleeper when nobody else can run."""
        while True:
            left = [worker for worker in self.workers if not worker.done]
            if not left:
                return None
            asked: dict[Any, bool] = {}  # each lock is asked about once a choice

            def free(lock: Any, asked: dict[Any, bool] = asked) -> bool:
                if lock not in asked:
                    asked[lock] = not self.held(lock)
                return asked[lock]

            awake = [worker for worker in left if worker.wakes is None or worker.wakes <= self.now]
            ready = [worker for worker in awake if worker.wants is None or free(worker.wants)]
            if ready:
                if self._last in ready and self.random.random() < self.stay:
                    return self._last
                return self.random.choice(ready)
            asleep = [worker.wakes for worker in left if worker.wakes is not None]
            later = [wakes for wakes in asleep if wakes > self.now]
            if not later:
                waits = ", ".join(f"{worker.name} at {worker.at}" for worker in left)
                raise Stuck(f"nobody can run: each waits for a lock that stays held ({waits})")
            self.now = min(later)

    def _stop(self) -> None:
        """End every worker that has not ended: each stops where it waits."""
        self._stopped = True
        for worker in self.workers:
            if not worker.done:
                worker._go.release()
        for worker in self.workers:
            if worker._thread is not None:
                worker._thread.join(timeout=self.patience_s)
