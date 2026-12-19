# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 4: a run waits its own model account's rate limit out, in turn (re-check 4,
R4-3), and none of that time is the service's.

A `429` of the deployment's own model account says nothing of the agent, so a run that counted
the calls it turned away as answers that failed is never kept. But the run was ended at the first
`429` whose `Retry-After` was over 2 s, every answer it had was thrown away, and the next try
started from nothing at the same pace: an account one call short of the dataset never finished,
by any road, and each try was billed. A rule that throws away honest work is a defect too.

A run nobody waits on (`providers.base.Run.waits`) waits the account's own time out and asks
again, more than once (`providers/pace.py`):

- **the provider's own time**, where it names one, and half a second, doubling, where it names
  none; a time named again for the same call is never waited for less than that doubling, so a
  provider that names none, or zero, is not asked again at once for ever;
- **each wait has a bound, and a call's waits in all**: one wait at most `TOLD_WAIT_S` (what a
  limit counted by the minute can honestly name, and a little), a call's waits in all
  `TOLD_WAITS_S` (three such windows). Past either the run is marked (`rate_limited`,
  the deployment's) with the provider's own time, never ended as `timeout`: a limit counted by
  the day is not waited for;
- **in turn**: from the first call the account turns away, the run asks that account one call at
  a time and none before the provider's own time, and at once again after a window with no call
  turned away. Calls that wake together at a window's opening race, and nothing makes the same
  one win twice: eight workers on an account that admits one call a window turned one call away
  for ever. In turn, a call is turned away when it is sent into a full window and admitted at
  the opening. A call's bounds count the waits it was told, never its time in the queue;
- **none of it is the service's time**: each wait, and each try the account turned away, is
  taken off the decision's deadline (`deadline.ours`, `deadline.not_the_agents`);
- **a stop, or another thread's mark, ends every wait** within a step (`STEP_S`).

A live decision, the check of a connection, and every call to the agent's own service keep their
one try more after 2 s at most, inside the deadline: the agent's own service cannot start a wait.

The clock here is the deadlines' own and the pace's sleep (`clock`): time passes only where a
wait is slept, so a minute's window takes none of the test's time and no load on the machine
changes what is measured. Where several threads run at once on it, time passes only while each
of them waits (`steady`): no minute passes under a call in flight. The tests of a stop sleep for
real, against bounds a loaded machine does not reach."""

from __future__ import annotations

import ast
import contextvars
import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

import httpx
import pytest

from mendari.core.agent import Agent
from mendari.core.decision import Decision
from mendari.errors import AccountRefused, ConnectionsFull, ProviderError, Stopping
from mendari.providers import deadline, http, pace
from mendari.providers.base import Patience, Run, measuring
from tests.conftest import message
from tests.test_usage_ledger import completion, even, gateway

URL = "https://model.test/v1/chat/completions"
ACCOUNT = "AI_GATEWAY_API_KEY"
T = TypeVar("T")


class Clock:
    """Time that passes only where a wait is slept: the deadlines' clock and the pace's sleep
    (and the 2 s sleep of a call that does not wait)."""

    def __init__(self) -> None:
        self.at = 1000.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        return self.at

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.at += seconds

    def since(self, began: float) -> float:
        return round(self.at - began, 6)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    made = Clock()
    monkeypatch.setattr(deadline, "_now", made)
    monkeypatch.setattr(pace, "_sleep", made.sleep)
    monkeypatch.setattr(http, "_sleep", made.sleep)
    return made


class Steady(Clock):
    """The test's clock for threads that run at once: its time passes only while every piece of
    work under way (`under_way`) is waiting, for the account's time or for its turn.

    On `Clock` a thread that sleeps moves the time for every thread, in no time of the machine's
    own: under a call another thread has sent and the account has not seen yet, or under an
    answer it has not read yet. A minute then passes inside a call that took a millisecond,
    which no real minute does, and the call lands a window after it was sent: which call the
    account admits, and how often it turns one away, come to depend on which thread the machine
    ran first (with each call or answer held some tens of milliseconds, eight workers' calls
    were turned away three times in 6 runs of 180). Here a sleep waits until nothing under way
    does anything but wait, so every call lands, and every answer is read, in the instant it
    was sent: what a test measures is the pace's own order, whatever the machine's load."""

    def __init__(self) -> None:
        super().__init__()
        self._all_wait = threading.Condition()
        self._busy = 0  # the work under way that is not waiting
        self._mine = threading.local()

    def _counted(self) -> bool:
        return bool(getattr(self._mine, "under_way", False))

    def _busy_by(self, change: int) -> None:
        with self._all_wait:
            self._busy += change
            self._all_wait.notify_all()

    @contextmanager
    def under_way(self) -> Iterator[None]:
        """A piece of work on this thread (a worker's calls, a case's decision): while it does
        anything but wait, no time passes. Inside another, it is the outer one's."""
        if self._counted():
            yield
            return
        self._mine.under_way = True
        self._busy_by(+1)
        try:
            yield
        finally:
            self._busy_by(-1)
            self._mine.under_way = False

    def working(self, work: Callable[..., T]) -> Callable[..., T]:
        """`work`, under way while it runs."""

        def under_way(*args: Any) -> T:
            with self.under_way():
                return work(*args)

        return under_way

    @contextmanager
    def waiting(self) -> Iterator[None]:
        """This thread's work waits for something that is not the time (its turn): the time may
        pass meanwhile."""
        counted = self._counted()
        if counted:
            self._busy_by(-1)
        try:
            yield
        finally:
            if counted:
                self._busy_by(+1)

    def sleep(self, seconds: float) -> None:
        counted = self._counted()
        with self._all_wait:
            if counted:
                self._busy -= 1
                self._all_wait.notify_all()
            while self._busy > 0:
                self._all_wait.wait()
            self.at += seconds
            if counted:
                self._busy += 1

    def turn(self) -> Turn:
        return Turn(self)


class Turn:
    """An account's turn (`pace.Pace.turn`: a lock) whose waiting the clock sees (`Steady`)."""

    def __init__(self, clock: Steady) -> None:
        self._clock, self._lock = clock, threading.Lock()

    def acquire(self, timeout: float = -1) -> bool:
        if self._lock.acquire(blocking=False):
            return True
        with self._clock.waiting():
            return self._lock.acquire(timeout=timeout)

    def release(self) -> None:
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()


def steadied(monkeypatch: pytest.MonkeyPatch) -> Steady:
    """A `Steady` clock set as the deadlines' clock and the pace's sleep, each pace's turn one
    it sees the waiting for. The test says what is under way (`Steady.under_way`)."""
    made = Steady()
    paced = pace.Pace

    def a_pace() -> pace.Pace:
        new = paced()
        new.turn = made.turn()  # type: ignore[assignment]
        return new

    monkeypatch.setattr(deadline, "_now", made)
    monkeypatch.setattr(pace, "_sleep", made.sleep)
    monkeypatch.setattr(http, "_sleep", made.sleep)
    monkeypatch.setattr(pace, "Pace", a_pace)
    return made


@pytest.fixture
def steady(monkeypatch: pytest.MonkeyPatch) -> Steady:
    return steadied(monkeypatch)


@pytest.fixture
def no_stop(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(deadline, "_STOP", None)
    yield
    deadline._STOP = None


def answering(*answers: httpx.Response | int) -> tuple[list[httpx.Request], httpx.Client]:
    """A model endpoint that gives `answers` in turn (a status: an empty answer of that
    status), the last one for ever; and the requests it had."""
    had: list[httpx.Request] = []
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        with lock:
            had.append(request)
            answer = answers[min(len(had), len(answers)) - 1]
        if isinstance(answer, int):
            return httpx.Response(answer, json={})
        return httpx.Response(answer.status_code, headers=answer.headers, json={})

    return had, httpx.Client(transport=httpx.MockTransport(handler))


def turned_away(after: float | str | None = None, *, ms: float | None = None) -> httpx.Response:
    """The account's refusal, naming `after` seconds (or `ms` milliseconds), or no time."""
    headers = {}
    if after is not None:
        headers["retry-after"] = str(after)
    if ms is not None:
        headers["retry-after-ms"] = str(ms)
    return httpx.Response(429, headers=headers)


def ask(client: httpx.Client, account: str | None = ACCOUNT, n: int = 0) -> Any:
    return http.post_json(
        client, URL, {"n": n}, headers={}, timeout_s=30, retries=1, account=account
    )


# -- the provider's own time, more than once ------------------------------------------------------


def test_a_run_waits_its_account_s_own_time_out_and_asks_again_more_than_once(
    clock: Clock,
) -> None:
    had, client = answering(turned_away(30), turned_away(20), turned_away(ms=1500), 200)
    began = clock()
    with measuring(waits=True) as run:
        assert ask(client) == {}
    assert len(had) == 4 and run.cut is None
    # The third time names 1.5 s: named again for the same call, it is not waited for less than
    # the doubling (half a second, twice doubled).
    assert clock.since(began) == pytest.approx(30 + 20 + 2, abs=0.2)


def test_where_the_account_names_no_time_the_wait_doubles_from_half_a_second(
    clock: Clock,
) -> None:
    had, client = answering(429, 429, 429, 429, 200)
    began = clock()
    with measuring(waits=True) as run:
        ask(client)
    assert len(had) == 5 and run.cut is None
    assert clock.since(began) == pytest.approx(0.5 + 1 + 2 + 4, abs=0.25)


@pytest.mark.parametrize("named", [0, "0", "-5"])
def test_an_account_that_names_no_wait_at_all_is_never_asked_again_at_once_for_ever(
    clock: Clock, named: Any
) -> None:
    """The first time named is the provider's, taken as it is; named again for the same call,
    it is never waited for less than the doubling, so the tries are few: here until the call's
    waits in all pass their bound, and the run is marked."""
    had, client = answering(turned_away(named))
    began = clock()
    with measuring(waits=True) as run, pytest.raises(ProviderError) as refused:
        ask(client)
    assert refused.value.code == "rate_limited"
    assert isinstance(run.cut, AccountRefused) and run.cut.turned is not None
    assert run.cut.turned.past == "call"
    # 0, then 1, 2, 4 ... 64 and 65: the doubling, each wait held to one wait's bound.
    assert len(had) == 10
    assert pace.TOLD_WAITS_S - pace.TOLD_WAIT_S < clock.since(began) <= pace.TOLD_WAITS_S


# -- each wait has a bound, and a call's waits in all ---------------------------------------------


@pytest.mark.parametrize("named", [66, 3600, 86_400, "Fri, 31 Dec 2100 23:59:59 GMT"])
def test_a_time_longer_than_a_window_is_not_waited_for_and_marks_the_run(
    clock: Clock, named: Any
) -> None:
    """A limit counted by the hour or the day: the run is marked at once, with the provider's
    own time, where a wait would have held it for as long."""
    had, client = answering(turned_away(named), 200)
    began = clock()
    with measuring(waits=True) as run, pytest.raises(ProviderError) as refused:
        ask(client)
    assert refused.value.code == "rate_limited"
    assert len(had) == 1 and clock.since(began) == 0
    assert isinstance(run.cut, AccountRefused) and run.cut.reason == "rate_limited"
    turned = run.cut.turned
    assert turned is not None and turned.past == "wait" and turned.named_s is not None
    assert turned.named_s > pace.TOLD_WAIT_S and run.cut.status == 429


def test_a_whole_window_is_waited_for(clock: Clock) -> None:
    """What a limit counted by the minute can honestly name: the whole minute, and a second or
    two a provider adds as it rounds."""
    had, client = answering(turned_away(60), turned_away(65), 200)
    with measuring(waits=True) as run:
        ask(client)
    assert len(had) == 3 and run.cut is None


def test_one_call_turned_away_for_three_windows_in_all_marks_the_run(clock: Clock) -> None:
    had, client = answering(turned_away(60))
    began = clock()
    with measuring(waits=True) as run, pytest.raises(ProviderError) as refused:
        ask(client)
    assert refused.value.code == "rate_limited"  # the deployment's, never `timeout`
    assert len(had) == 4 and clock.since(began) == pytest.approx(180, abs=0.3)
    assert isinstance(run.cut, AccountRefused) and run.cut.turned is not None
    assert (run.cut.turned.past, run.cut.turned.named_s) == ("call", 60)


def test_a_run_s_own_bound_on_its_waiting_in_all_marks_it_with_what_the_account_answered(
    clock: Clock,
) -> None:
    """A request's run has a bound on how long its account may be closed to it in all
    (`patience_s`): past it the run is marked, with how many calls the account answered and in
    how long, so that a person can size what to ask for."""
    _, client = answering(
        200, 200, turned_away(60), 200, 200, turned_away(60), 200, turned_away(60)
    )
    with measuring(waits=True, patience_s=130) as run:
        for n in range(5):
            ask(client, n=n)
        with pytest.raises(ProviderError):
            ask(client, n=5)
    assert isinstance(run.cut, AccountRefused) and run.cut.turned is not None
    turned = run.cut.turned
    assert (turned.past, turned.bound_s, turned.answered) == ("run", 130, 5)
    assert turned.in_s == pytest.approx(120, abs=0.3)


def test_calls_turned_away_together_close_the_account_to_the_run_once(steady: Steady) -> None:
    """Re-check 5's check, kept (n7: the line was right, and no test held it). Eight calls of a
    request's run are in flight together and seven are turned away at once, for a minute each.
    How long the account was closed to the run is that one minute, not seven: counted once for
    each refusal, one window spent the run's whole patience and cut it. Each call that waits
    is answered at the opening."""
    inside = threading.Barrier(8, timeout=30)
    lock = threading.Lock()
    had: list[int] = []

    def account(request: httpx.Request) -> httpx.Response:
        with lock:
            had.append(1)
            n = len(had)
        if n <= 8:
            inside.wait()  # all eight in flight before any is answered
            if n > 1:
                return httpx.Response(429, headers={"retry-after": "60"}, json={})
        return httpx.Response(200, json={})

    client = httpx.Client(transport=httpx.MockTransport(account))
    with measuring(waits=True, patience_s=130) as run:
        at_once(steady.working(lambda worker: ask(client, n=worker)), 8)
    assert run.cut is None and len(had) == 15  # eight, and the seven turned away, once more
    assert run.patience is not None and run.patience.used_s == pytest.approx(60, abs=0.5)


def test_a_request_that_is_several_runs_waits_two_windows_in_all_not_for_each(
    clock: Clock,
) -> None:
    """Re-check 5, n5. A request has one patience (`Patience`), whichever of its runs waits: a
    draft's tests are a run for its behaviour tests and one more for each dataset of accepted
    proposals, and each had the whole 130 s, 260 s for one dataset where a request waits 130.
    Here the first run waits a minute and the second a minute; a third minute is not waited,
    and the refusal says the request's bound."""
    patience = Patience(130)
    had, client = answering(turned_away(60), 200, turned_away(60), 200, turned_away(60), 200)
    began = clock()
    with measuring(waits=True, patience=patience) as first:
        assert ask(client) == {}
    with measuring(waits=True, patience=patience) as second:
        assert ask(client, n=1) == {}
        with pytest.raises(ProviderError) as refused:
            ask(client, n=2)
    assert first.cut is None and refused.value.code == "rate_limited"
    assert isinstance(second.cut, AccountRefused) and second.cut.turned is not None
    assert (second.cut.turned.past, second.cut.turned.bound_s) == ("run", 130)
    assert clock.since(began) == pytest.approx(120, abs=0.3) and len(had) == 5
    assert patience.used_s == pytest.approx(120, abs=0.3)
    # A run with a patience of its own has the whole of it, as before.
    with measuring(waits=True, patience_s=130) as alone:
        assert ask(client, n=3) == {}
    assert alone.cut is None and alone.patience is not patience


def test_no_call_is_made_once_the_run_is_marked(clock: Clock) -> None:
    had, client = answering(turned_away(3600), 200)
    with measuring(waits=True):
        with pytest.raises(ProviderError):
            ask(client)
        with pytest.raises(ProviderError) as later:
            ask(client)
    assert later.value.code == "unavailable" and len(had) == 1


# -- none of it is the service's time ---------------------------------------------------------


def test_a_wait_for_the_account_is_never_the_service_s_time_nor_a_timeout(clock: Clock) -> None:
    """Re-check 4's first thing to hold the fix to: a case that waited 50 s of a 120 s deadline
    left its model call 70 s, and one that waited past the deadline was refused as `timeout`,
    the agent's code. Here the deadline is 10 s and the waits are three windows."""
    had, client = answering(turned_away(60), turned_away(60), turned_away(60), 200)
    with measuring(waits=True) as run, deadline.decision_deadline(10):
        assert ask(client) == {}
        left = deadline.remaining()
    assert run.cut is None and len(had) == 4
    assert left is not None and 9.5 < left <= 10
    # What the model call was given is its own time, whole: the 30 s it asked for, held to
    # the decision's 10 s, at its fourth try as at its first.
    assert [round(request.extensions["timeout"]["read"]) for request in had] == [10] * 4


def test_a_try_the_account_turned_away_is_not_the_service_s_time_either(
    clock: Clock,
) -> None:
    """The account takes 4 s to turn each try away: three of them are 12 s, past a deadline of
    10 s. They were the account's, so the call is still made, with its time whole."""
    lock = threading.Lock()
    had: list[float] = []

    def slow_to_refuse(request: httpx.Request) -> httpx.Response:
        with lock:
            had.append(request.extensions["timeout"]["read"])
            if len(had) <= 3:
                clock.sleep(4)
                return httpx.Response(429, headers={"retry-after": "1"}, json={})
        return httpx.Response(200, json={})

    client = httpx.Client(transport=httpx.MockTransport(slow_to_refuse))
    with measuring(waits=True) as run, deadline.decision_deadline(10):
        assert ask(client) == {}
        left = deadline.remaining()
    assert run.cut is None and len(had) == 4
    assert left is not None and 9.5 < left <= 10
    assert [round(given) for given in had] == [10] * 4


def test_a_case_s_latency_counts_neither_the_wait_nor_the_tries_turned_away(
    clock: Clock, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that waited for its account is kept, and its report says how long the agent took:
    the model's own 2 s for the call that answered, not the 4 s the account took to turn the
    first try away, nor the 30 s it then said to wait. A report that counted them would rank
    the variant by its account's pace."""
    lock = threading.Lock()
    tries: list[int] = []

    def account(request: httpx.Request) -> httpx.Response:
        with lock:
            tries.append(1)
            first = len(tries) == 1
        if first:
            clock.sleep(4)
            return httpx.Response(429, headers={"retry-after": "30"}, json={})
        clock.sleep(2)  # the model's own time
        return httpx.Response(200, json=completion(even(request)))

    gateway(monkeypatch, account)
    decision = Decision(triage_agent, providers={"router": "llm", "screen": "llm"}, deadline_s=20)
    began = clock()
    with measuring(waits=True) as run:
        decided = decision.decide(message("a refill"))
    assert run.cut is None and decided.errors == {} and len(tries) == 2
    assert clock.since(began) == pytest.approx(4 + 30 + 2, abs=0.2)  # what passed
    assert decided.latency_ms == pytest.approx(2000, abs=200)  # the agent's side of it


# -- what does not wait: the provider's own overload, the agent's own service, a live decision --


def test_a_provider_s_own_overload_is_the_agent_s_and_tried_once_more_as_before(
    clock: Clock,
) -> None:
    had, client = answering(529)
    began = clock()
    with measuring(waits=True) as run, pytest.raises(ProviderError) as refused:
        ask(client)
    assert refused.value.code == "provider_unavailable" and run.cut is None
    assert len(had) == 2 and clock.since(began) == http.BACKOFF_S
    # Between two refusals of the account, it is still tried once more only.
    had, client = answering(turned_away(5), 529, turned_away(5), 529, 200)
    with measuring(waits=True) as run, pytest.raises(ProviderError) as refused:
        ask(client)
    assert refused.value.code == "provider_unavailable" and run.cut is None and len(had) == 4


@pytest.mark.parametrize(("named", "tries", "slept"), [(30, 1, 0.0), (1, 2, 1.0), (None, 2, 0.5)])
def test_the_agent_s_own_service_cannot_start_a_wait_nor_void_a_run(
    clock: Clock, named: float | None, tries: int, slept: float
) -> None:
    """Every answer of the agent's own service is the agent's, its `429` too (no `account`): it
    is tried once more, after 2 s at most, inside the decision's deadline, in a run that waits
    as anywhere. A service that could start a wait would choose how long its run takes; one
    whose `429` marked the run would void the runs it does badly in."""
    had, client = answering(turned_away(named))
    began = clock()
    with measuring(waits=True) as run, deadline.decision_deadline(10):
        with pytest.raises(ProviderError) as refused:
            ask(client, account=None)
        left = deadline.remaining()
    assert refused.value.code == "rate_limited" and run.cut is None
    assert len(had) == tries and clock.since(began) == slept
    assert left == pytest.approx(10 - slept)  # the service's own time: counted
    assert run.paces == {}


@pytest.mark.parametrize("named", [30, 3])
def test_a_live_decision_and_a_run_that_does_not_wait_keep_one_try_more_and_two_seconds(
    clock: Clock, named: float
) -> None:
    """A live decision's caller waits on it, and so does a person who checks a connection: the
    account's `429` fails the provider (`rate_limited`) after one try more at most, and only
    after a `Retry-After` of 2 s or less. The run that does not wait is marked, as before."""
    had, client = answering(turned_away(named))
    began = clock()
    with deadline.decision_deadline(10), pytest.raises(ProviderError) as refused:
        ask(client)
    assert refused.value.code == "rate_limited"
    assert len(had) == 1 and clock.since(began) == 0
    with measuring() as run, pytest.raises(ProviderError):
        ask(client)
    assert len(had) == 2 and clock.since(began) == 0
    assert isinstance(run.cut, AccountRefused) and run.cut.turned is None and run.paces == {}


# -- in turn ------------------------------------------------------------------------------------


class Account:
    """A model account that admits `limit` calls each window (60 s, on the clock it is given:
    the test's, or the real one), and turns the rest away with the time to the window's end. It
    counts how often it turned each call away (a call is told apart by its body)."""

    def __init__(self, clock: Callable[[], float], limit: int, window_s: float = 60.0) -> None:
        self.clock, self.limit, self.window_s = clock, limit, window_s
        self.lock = threading.Lock()
        self.opened = clock()
        self.admitted = 0
        self.answered = 0
        self.refused: dict[bytes, int] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            now = self.clock()
            if now - self.opened >= self.window_s:
                self.opened, self.admitted = now, 0
            if self.admitted >= self.limit:
                self.refused[request.content] = self.refused.get(request.content, 0) + 1
                left = self.window_s - (now - self.opened)
                return httpx.Response(429, headers={"retry-after-ms": str(left * 1000)}, json={})
            self.admitted += 1
            self.answered += 1
        return httpx.Response(200, json={})


def at_once(work: Callable[[int], object], workers: int) -> None:
    """`work(worker)` on `workers` threads, each in a copy of this context, as a run's workers
    are; the first error any of them raised is raised here."""
    errors: list[BaseException] = []

    def one(worker: int) -> None:
        try:
            work(worker)
        except BaseException as error:  # raised below, on the test's thread
            errors.append(error)

    threads = [
        threading.Thread(target=contextvars.copy_context().run, args=(one, worker))
        for worker in range(workers)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    assert not any(thread.is_alive() for thread in threads), "a worker never ended"
    if errors:
        raise errors[0]


@pytest.mark.parametrize("slow", [False, True])
@pytest.mark.parametrize("limit", [1, 2, 3, 7])
def test_eight_workers_on_an_account_that_admits_fewer_calls_a_window_all_finish_in_turn(
    steady: Steady, limit: int, slow: bool
) -> None:
    """Eight workers, three calls each, on an account that admits `limit` a window: each call
    is answered, and none is turned away more than twice (once sent with the others before the
    account had turned any away, once sent in its turn into a window already full), whatever
    the limit, and the run takes the windows its calls need and no more. And whatever the
    machine does (`slow`: some calls reach the account, and some answers their thread, tens of
    milliseconds late): the clock passes only while every worker waits (`Steady`). What turns
    are for, calls that meet at an opening, is the next test's: on this clock the one call that
    waits runs the time on alone."""
    account = Account(steady, limit)
    late = iter([0.0, 0.03, 0.0, 0.0, 0.01, 0.0, 0.03, 0.0, 0.0, 0.0, 0.01] * 40)
    lock = threading.Lock()

    def reached(request: httpx.Request) -> httpx.Response:
        with lock:
            before, after = (next(late), next(late)) if slow else (0.0, 0.0)
        time.sleep(before)  # sent, and not yet at the account
        answer = account(request)
        time.sleep(after)  # answered, and its answer not yet read
        return answer

    client = httpx.Client(transport=httpx.MockTransport(reached))

    def three_calls(worker: int) -> None:
        for call in range(3):
            ask(client, n=worker * 10 + call)

    with measuring(waits=True) as run:
        at_once(steady.working(three_calls), 8)
    assert run.cut is None
    assert account.answered == 24
    assert max(account.refused.values()) <= 2, account.refused
    # The account's own pace, and no slower: 24 calls take the windows they need.
    assert steady.since(1000.0) <= (24 / limit) * 60 + 1


@pytest.mark.usefixtures("no_stop")
def test_a_call_that_always_arrives_last_is_answered_in_its_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Why turns: the case that proves them, on the real clock and with real threads (on the
    test's clock above, the one call that waits runs the clock on alone, and no two ever meet
    at an opening). The account's minute is a quarter of a second here, and a call's bounds
    with it. It admits one call a window, and one worker's calls always reach it a little
    after the others' (a slow thread: nothing a run chooses).

    Left to race at each opening, such a call loses every window to one that arrived first, is
    told to wait again each time, and at its fourth refusal its waits in all pass their bound:
    the run is cut, and thrown away, for one thread having been slow. In its turn it is sent
    alone at the opening, and answered, however late it arrives.

    However slow the machine, too: the account has turned a call away before the workers start (no
    time passes for it until it has, so the second call meets a full window), so each of their calls
    is sent in its turn from its first try, alone, and is turned away once at the most (sent into a
    window already full); and one call at a time lasts the real minute after each refusal
    (`WINDOW_S` as it is), so no stall of the machine ends it. Nothing here but a call's own bounds
    is measured in quarters of a second."""
    minute = 0.25
    for name in ("TOLD_WAIT_S", "TOLD_WAITS_S", "BACKOFF_S"):
        monkeypatch.setattr(pace, name, getattr(pace, name) * minute / 60)
    account = Account(time.monotonic, 1, window_s=minute)
    account.clock = lambda: time.monotonic() if account.refused else account.opened

    def last_in(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["n"] < 10:  # the first worker's calls: after the others'
            time.sleep(0.05)
        return account(request)

    client = httpx.Client(transport=httpx.MockTransport(last_in))
    with measuring(waits=True) as run:
        for call in (900, 901):  # the window's one call, then one turned away: in turn from here
            ask(client, n=call)
        assert account.refused == {b'{"n":901}': 1}
        at_once(lambda worker: [ask(client, n=worker * 10 + call) for call in range(2)], 8)
    assert run.cut is None and account.answered == 18
    assert max(account.refused.values()) == 1, account.refused


def test_a_call_waits_for_no_turn_until_the_account_turns_one_away(clock: Clock) -> None:
    """On an account that turns nothing away, a run's calls go at once, as its workers ask."""
    inside = threading.Barrier(8, timeout=30)

    def together(request: httpx.Request) -> httpx.Response:
        inside.wait()  # all eight inside at once, or the barrier breaks
        return httpx.Response(200, json={})

    client = httpx.Client(transport=httpx.MockTransport(together))
    with measuring(waits=True) as run:
        at_once(lambda worker: ask(client, n=worker), 8)
    assert run.cut is None and clock.since(1000.0) == 0


def test_after_a_window_with_no_call_turned_away_a_run_asks_at_once_again(
    clock: Clock, turn: Queued
) -> None:
    """One at a time lasts a window past the provider's own time, not the rest of the run: a
    run turned away once early, then held to one call at a time, would take eight times as long
    for nothing."""
    held, release = threading.Event(), threading.Event()
    entered: list[int] = []
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        n = int(request.content[5:-1])
        with lock:
            entered.append(n)
            first = len(entered) == 1
        if first:
            return httpx.Response(429, headers={"retry-after": "5"}, json={})
        if n == 0:  # the call that was turned away, asking again: it holds its turn
            held.set()
            assert release.wait(60)
        return httpx.Response(200, json={})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with measuring(waits=True) as run:
        context = contextvars.copy_context()
        first = threading.Thread(target=context.run, args=(ask, client, ACCOUNT, 0))
        first.start()
        assert held.wait(60)
        context = contextvars.copy_context()
        second = threading.Thread(target=context.run, args=(ask, client, ACCOUNT, 1))
        second.start()
        assert waits_for_its_turn(turn, entered, 2), "a call was sent out of its turn"
        assert entered == [0, 0]
        clock.sleep(pace.WINDOW_S)  # a window passes with no call turned away
        second.join(60)
        assert entered == [0, 0, 1] and not second.is_alive()  # at once: the turn is still held
        release.set()
        first.join(60)
    assert run.cut is None


@pytest.mark.usefixtures("no_stop")
def test_a_call_that_finds_the_account_closed_takes_its_turn_before_it_waits(
    monkeypatch: pytest.MonkeyPatch, clock: Clock, turn: Queued
) -> None:
    """A call that looked for a turn to take just before the account turned another call away
    found none, and then finds the account closed. It takes its turn before it waits: left to
    wait the account's time out on its own, it is sent at the opening beside the call that
    holds the turn, and one of the two loses that window (where the account admits one call a
    window, each such call costs the holder one wait more, towards the bound that cuts the
    run). The order is held here as it happens: the early call's first look is kept from
    returning until the account has turned the other away, and the account's time (the test's
    clock) does not pass for the other until the early call has found the account closed, or a
    thread slow to look would find it open again, and rightly be sent."""
    looked, inside, release = threading.Event(), threading.Event(), threading.Event()
    lock = threading.Lock()
    had: list[int] = []
    in_turn = pace.Pace.in_turn

    def looked_just_before(self: pace.Pace) -> bool:
        found = in_turn(self)
        if threading.current_thread() is early and not looked.is_set():
            looked.set()  # it looked, and no call had been turned away...
            until = time.monotonic() + 60
            while not in_turn(self):  # ...and then the account turns the other call away
                assert time.monotonic() < until, "the other call was never turned away"
                time.sleep(0.001)
        return found

    found_closed = threading.Event()

    def sleep(seconds: float) -> None:
        if threading.current_thread() is early:
            found_closed.set()  # it waits a step: the account is closed to it
        assert found_closed.wait(60), "the early call never found the account closed"
        clock.sleep(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        n = json.loads(request.content)["n"]
        with lock:
            had.append(n)
            first = len(had) == 1
        if first:
            return httpx.Response(429, headers={"retry-after-ms": "300"}, json={})
        if n == 0:  # the call that was turned away, at the opening: it holds the turn
            inside.set()
            assert release.wait(60)
        return httpx.Response(200, json={})

    monkeypatch.setattr(pace.Pace, "in_turn", looked_just_before)
    monkeypatch.setattr(pace, "_sleep", sleep)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    with measuring(waits=True) as run:
        context = contextvars.copy_context()
        early = threading.Thread(target=context.run, args=(ask, client, ACCOUNT, 1))
        early.start()
        assert looked.wait(60)
        context = contextvars.copy_context()
        holder = threading.Thread(target=context.run, args=(ask, client, ACCOUNT, 0))
        holder.start()
        assert inside.wait(60)  # the opening: the holder's call is at the account
        queued = waits_for_its_turn(turn, had, 2)  # the early call: behind it, or beside it
        sent_beside = list(had)
        release.set()
        holder.join(60)
        early.join(60)
    assert sent_beside == [0, 0], "a call was sent at the opening beside the one holding the turn"
    assert queued, "the early call never went for its turn"
    assert had == [0, 0, 1] and run.cut is None
    assert not run.paces[ACCOUNT].turn.locked()


def test_one_run_s_turns_are_its_own(clock: Clock) -> None:
    """Statement 5: nothing of the pace is shared between runs. A run marked at its account's
    limit, or holding its turn, changes nothing of another run on the same account."""
    _, client = answering(turned_away(3600), 200)
    with measuring(waits=True, patience_s=130) as one:
        with pytest.raises(ProviderError):
            ask(client)
        with measuring(waits=True, patience_s=130) as other:
            assert ask(client) == {}
    assert isinstance(one.cut, AccountRefused) and other.cut is None
    assert one.paces[ACCOUNT] is not other.paces[ACCOUNT]
    # Nor is a patience: each run's own, and a wait given up took nothing of either.
    assert isinstance(one, Run) and one.patience is not None and other.patience is not None
    assert one.patience is not other.patience
    assert (one.patience.used_s, other.patience.used_s) == (0, 0)


# What the package calls a pace (`Pace`) and a call's place in it (`Asking`) wherever it reads one:
# `self` in the class itself; a pace as `pace` or `self.pace` in a call's place, which holds one;
# a call's place as `asking`, where a call is made (`providers/http.py`). `test_every_pace_the_
# package_holds_goes_by_one_of_these_names` holds every name the package binds one to.
PACE_NAMES = {("providers/pace.py", "pace"), ("providers/pace.py", "self.pace")}
ASKING_NAMES = {("providers/http.py", "asking")}
# Where a pace is handed on at once and nothing of it read there: a run's table of its paces.
HANDED_ON = {("providers/base.py", "found")}


class _Reads(ast.NodeVisitor):
    """The attributes read (as values) on a pace and on a call's place, in one module of the
    package, by the names it gives them; and every name it binds one to."""

    def __init__(self, module: str) -> None:
        self.module = module
        self.classes: list[str] = []
        self.read: dict[str, set[str]] = {"Pace": set(), "Asking": set()}
        self.bound: set[tuple[str, str]] = set()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.classes.append(node.name)
        self.generic_visit(node)
        self.classes.pop()

    def _kind(self, obj: ast.expr) -> str | None:
        here = self.classes[-1] if self.classes else None
        name = ast.unparse(obj)
        if name == "self" and here in ("Pace", "Asking"):
            return here
        if (self.module, name) in PACE_NAMES and (name != "pace" or here == "Asking"):
            return "Pace"
        if (self.module, name) in ASKING_NAMES:
            return "Asking"
        return None

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load):
            kind = self._kind(node.value)
            if kind is not None:
                self.read[kind].add(node.attr)
        self.generic_visit(node)

    @staticmethod
    def _makes_one(value: ast.expr) -> bool:
        """Whether `value` is a pace or a call's place: made, asked for, or held."""
        if isinstance(value, ast.Call):
            called = value.func
            name = called.attr if isinstance(called, ast.Attribute) else ast.unparse(called)
            return name in ("Pace", "Asking", "pace", "asking")
        if isinstance(value, ast.BoolOp):  # `pace.asking(...) or nullcontext()`
            return any(_Reads._makes_one(each) for each in value.values)
        if isinstance(value, ast.Subscript):
            return ast.unparse(value.value).endswith("paces")
        return ast.unparse(value) == "self.pace"

    def _bind(self, target: ast.expr, value: ast.expr) -> None:
        if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple):
            for each, made in zip(target.elts, value.elts, strict=True):
                self._bind(each, made)
        elif self._makes_one(value):
            self.bound.add((self.module, ast.unparse(target)))

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._bind(target, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self._bind(node.target, node.value)
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            if item.optional_vars is not None:
                self._bind(item.optional_vars, item.context_expr)
        self.generic_visit(node)


def _package_reads() -> list[_Reads]:
    package = Path(pace.__file__).parents[1]
    found = []
    for path in sorted(package.rglob("*.py")):
        reads = _Reads(path.relative_to(package).as_posix())
        reads.visit(ast.parse(path.read_text()))
        found.append(reads)
    return found


def test_every_figure_a_pace_keeps_is_read_by_the_package() -> None:
    """A figure the package keeps and never reads says nothing, and its docstring goes on
    saying it does (re-check 6, n5: `Pace.closed_s`, a run's time closed in all, was written and
    described after the run's patience had taken its place, `Patience.used_s`). Each figure a
    pace, or a call's place in it, is given when it is made is read somewhere in the package as
    a value, not only as what is added to, and read on the object that keeps it: by name alone,
    seven of the thirteen were read as attributes of other objects too, so one that nothing read
    any more still passed (re-check 7, n4: `Pace.answered`, `Pace.began`)."""
    kept: dict[str, set[str]] = {"Pace": set(), "Asking": set()}
    source = ast.parse(Path(pace.__file__).read_text())
    for made in ast.walk(source):
        if isinstance(made, ast.ClassDef) and made.name in kept:
            for node in ast.walk(made):
                if (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.ctx, ast.Store)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "self"
                ):
                    kept[made.name].add(node.attr)
    assert {"turn", "state", "opens", "in_turn_until", "answered", "began"} <= kept["Pace"]
    assert {"run", "account", "counted", "pace", "holds", "told_s", "refusals"} <= kept["Asking"]
    read: dict[str, set[str]] = {"Pace": set(), "Asking": set()}
    for reads in _package_reads():
        for kind in read:
            read[kind] |= reads.read[kind]
    unread = {kind: sorted(kept[kind] - read[kind]) for kind in kept if kept[kind] - read[kind]}
    assert unread == {}, f"kept, and read nowhere in the package on what keeps it: {unread}"


def test_every_pace_the_package_holds_goes_by_one_of_these_names() -> None:
    """What the rule above rests on: the package reads a pace, or a call's place in it, only by
    the names the rule knows, so a read by another name is not missed. Every name the package
    binds one to is one of them, or a place it is handed on at once (a run's table)."""
    bound = set().union(*(reads.bound for reads in _package_reads()))
    assert bound == PACE_NAMES | ASKING_NAMES | HANDED_ON


# -- a stop, or a mark, ends every wait ---------------------------------------------------------

# What a wait ended by a stop or a mark may take on a loaded machine: far under what it was
# told to wait (a minute), and under the drain.
ENDED_WITHIN_S = 20.0


def once_it_waits(run: Run, act: Callable[[], None]) -> threading.Thread:
    """`act`, from another thread, once the run waits for its account: a call was turned away
    and the account's own time is not out yet (`Pace.opens`). When the wait is seen under way,
    never a time after the call was asked for: a timer stood here (0.3 s), which a loaded
    machine runs out before the call is sent, and the stop or the mark then falls before any
    wait (re-check 5, R5-6; `tasks/lessons.md`)."""

    def watch() -> None:
        until = time.monotonic() + 60
        while time.monotonic() < until:
            pace_ = run.paces.get(ACCOUNT)
            if pace_ is not None and pace_.opens > deadline.now():
                act()
                return
            time.sleep(0.002)

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    return thread


class Queued:
    """An account's turn (`pace.Pace.turn`: a lock) that says when a call waits for it
    (`waiting`): it found the turn taken, and waits a step for it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.waiting = threading.Event()

    def acquire(self, timeout: float = -1) -> bool:
        if self._lock.acquire(blocking=False):
            return True
        self.waiting.set()
        return self._lock.acquire(timeout=timeout)

    def release(self) -> None:
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()


@pytest.fixture
def turn(monkeypatch: pytest.MonkeyPatch) -> Queued:
    """The turn of every pace made in the test: one account's, in one run."""
    made = Queued()
    init = pace.Pace.__init__

    def with_this_turn(self: pace.Pace) -> None:
        init(self)
        self.turn = made  # type: ignore[assignment]

    monkeypatch.setattr(pace.Pace, "__init__", with_this_turn)
    return made


def waits_for_its_turn(turn: Queued, sent: list[Any], most: int) -> bool:
    """Whether a call is seen waiting for the account's turn before more than `most` calls were
    sent: waited for, never slept for (a call that is to queue behind another has queued, or
    was sent beside it)."""
    until = time.monotonic() + 60
    while not turn.waiting.is_set() and len(sent) <= most and time.monotonic() < until:
        time.sleep(0.002)
    return turn.waiting.is_set() and len(sent) <= most


@pytest.mark.usefixtures("no_stop")
def test_a_stop_ends_a_wait_the_account_asked_for_and_the_run_is_not_kept() -> None:
    had, client = answering(turned_away(60), 200)
    began = time.monotonic()
    with measuring(waits=True) as run:
        stopping = once_it_waits(run, lambda: deadline.stop_by(time.monotonic() + 30))
        with pytest.raises(ProviderError) as ended:
            ask(client)
    stopping.join(60)
    assert time.monotonic() - began < ENDED_WITHIN_S  # with the signal, not the minute
    assert ended.value.code == "unavailable" and len(had) == 1  # and no call after it
    assert isinstance(run.cut_short(), Stopping)


@pytest.mark.usefixtures("no_stop")
def test_another_thread_s_mark_ends_a_wait_the_account_asked_for() -> None:
    had, client = answering(turned_away(60), 200)
    with measuring(waits=True) as run:
        marking = once_it_waits(run, lambda: run.mark(ConnectionsFull()))
        began = time.monotonic()
        with pytest.raises(ProviderError) as ended:
            ask(client)
        marking.join(60)
    assert time.monotonic() - began < ENDED_WITHIN_S
    assert ended.value.code == "unavailable" and len(had) == 1
    assert isinstance(run.cut, ConnectionsFull)


@pytest.mark.usefixtures("no_stop")
@pytest.mark.parametrize("ended_by", ["a stop", "a mark"])
def test_a_stop_or_a_mark_ends_a_wait_for_a_turn(ended_by: str, turn: Queued) -> None:
    """One call holds its turn, waiting the account's minute; another waits for the turn."""
    had, client = answering(turned_away(60), 200)
    ends: list[tuple[int, str, float]] = []
    began = time.monotonic()

    def asking(n: int) -> None:
        try:
            ask(client, n=n)
        except ProviderError as error:
            ends.append((n, error.code, time.monotonic() - began))

    with measuring(waits=True) as run:
        context = contextvars.copy_context()
        holder = threading.Thread(target=context.run, args=(asking, 0))
        holder.start()
        waited_until = time.monotonic() + 60
        while not run.paces or not run.paces[ACCOUNT].turn.locked():
            assert time.monotonic() < waited_until, "the first call never took its turn"
            time.sleep(0.01)
        context = contextvars.copy_context()
        queued = threading.Thread(target=context.run, args=(asking, 1))
        queued.start()
        assert turn.waiting.wait(60)  # the second call is waiting for its turn: seen, not timed
        assert len(had) == 1 and not ends
        if ended_by == "a stop":
            deadline.stop_by(time.monotonic() + 30)
        else:
            run.mark(ConnectionsFull())
        holder.join(60)
        queued.join(60)
    assert sorted(n for n, _, _ in ends) == [0, 1] and len(had) == 1
    assert {code for _, code, _ in ends} == {"unavailable"}
    assert max(took for _, _, took in ends) < ENDED_WITHIN_S
    assert not run.paces[ACCOUNT].turn.locked()  # the turn was given back


@pytest.mark.usefixtures("no_stop")
@pytest.mark.parametrize("ended_by", ["a stop", "a mark"])
def test_a_wait_for_a_turn_ends_while_the_call_that_holds_it_is_still_being_answered(
    ended_by: str, turn: Queued
) -> None:
    """The turn's holder is not waiting here: its call is under way, and slow. A call queued
    behind it looks for a stop or a mark itself, at each step, so it ends with the signal: left
    to end when it had the turn, it would sit out the other call's whole time."""
    inside, release = threading.Event(), threading.Event()
    lock = threading.Lock()
    had: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        with lock:
            had.append(request.content)
            first = len(had) == 1
        if first:  # turned away: from now the run asks one call at a time
            return httpx.Response(429, headers={"retry-after-ms": "1"}, json={})
        inside.set()
        assert release.wait(120)  # its second try, holding the turn: under way, and slow
        return httpx.Response(200, json={})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    ends: list[str] = []

    def asking(n: int) -> None:
        try:
            ask(client, n=n)
            ends.append(f"{n} answered")
        except ProviderError as error:
            ends.append(f"{n} {error.code}")

    with measuring(waits=True) as run:
        holder = threading.Thread(target=contextvars.copy_context().run, args=(asking, 0))
        holder.start()
        assert inside.wait(60)
        queued = threading.Thread(target=contextvars.copy_context().run, args=(asking, 1))
        queued.start()
        assert turn.waiting.wait(60)  # the second call is waiting for the turn: seen, not timed
        assert len(had) == 2 and not ends
        if ended_by == "a stop":
            deadline.stop_by(time.monotonic() + 30)
        else:
            run.mark(ConnectionsFull())
        queued.join(ENDED_WITHIN_S)
        ended, still_held = list(ends), not release.is_set()
        release.set()
        holder.join(60)
        queued.join(60)
    assert ended == ["1 unavailable"] and still_held  # with the signal, not with the other call
    assert len(had) == 2 and not run.paces[ACCOUNT].turn.locked()
