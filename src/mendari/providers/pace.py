# SPDX-License-Identifier: Apache-2.0
"""A run's pace on the deployment's own model account (ADR-0029, point 4; re-check 4, R4-3).

A model provider that turns a call away at the rate limit of the deployment's own account
(`429`, `rate_limited`) says nothing of the agent, and says when to ask again. A live decision
has a caller waiting: it asks once more, after 2 s at most (`providers/http.py`), and the
decision goes to a person. A run's figures are an agent's and nobody waits on one of its cases
(`providers.base.Run.waits`: an evaluation, a job's slice, a probe, a calibration's fit): a run
that counted the calls turned away as answers that failed is never kept, and one ended at the
first refusal throws away every answer it had, starts again from nothing at the same pace, and is
billed for each try. So such a run waits the account's own time out and asks again, as often as
it takes, here.

**The provider's own time.** The seconds its refusal names (`Retry-After`, `retry-after-ms`),
taken as they are the first time; where it names none, half a second, doubling; and a time named
again for the same call is never waited for less than that doubling, so a provider that names
none, or zero, is not asked again at once for ever. Half a second, doubling, is where the two
largest providers' own Python clients begin where the API names no time (OpenAI's and
Anthropic's, read on 2026-12-01: `INITIAL_RETRY_DELAY = 0.5`, doubled for each retry).

**Each wait has a bound, and a call's waits in all**, so that a case's time stays bounded and a
limit counted by the day is not waited for. One wait: `TOLD_WAIT_S`, what a limit counted by the
minute can honestly name (the whole minute) and a little for a provider that rounds up. Nothing
else sets it: of those two clients one waits any time it is told and the other up to two
minutes, and neither is a run. A call's waits in all: `TOLD_WAITS_S`, three such windows: asked
in its turn (below), a call is turned away once by an honest window and admitted at its opening,
so a second and a third window are for an account something else is using too. Past either, past
a run's own bound on its waiting in all (`Run.patience`: a request's, which a platform may end,
one for all its runs), or where a job's slice says a wait does not fit (`Run.fits`), the call
fails as
`rate_limited`, the deployment's: the run is marked with the provider's own time and what the
account had answered (`account_refused`, `TurnedAway`), makes no other call, and is never kept.
Never `timeout`.

**In turn.** Calls that wake together at a window's opening race for it, and nothing makes the
same one lose only once: with eight workers on an account that admits one call a window, a call
loses a window seven times in eight, and one whose thread is the slowest loses every time. Any
bound on a call's waits is then reached, for a run that did nothing wrong
(`tests/test_account_pace.py` shows it with real threads). So from the first call an account
turns away, the run asks that account one call at a time: a call takes the account's turn (a
lock) before its first try and keeps it across its own tries, the waits between them too,
until it is answered or fails.
No call is sent before the provider's own time (`opens`), and none waits for that time without
its turn: a call that looked for a turn just before another was turned away finds the account
closed, and goes for its turn within a step (`Asking.wait`). After a window with no call turned
away (`WINDOW_S` past that time) the run asks at once again: held to one call at a time for
its rest, a run turned away once early would take eight times as long for nothing. Which call
has the turn next is whichever takes the lock: a call's bounds count only the waits it was told
itself, never its time waiting for the turn, so the order changes no figure and ends no call,
and a run's calls are finite, so each has the turn in the end.

**The state is the run's** (`Run.paces`), one pace an account: two runs on one account race each
other at the provider as two clients do, and neither holds the other's turn nor learns its time.

**None of it is the service's time.** Each wait here, for a turn or for the provider's time, is
a block of Mendari's own (`deadline.ours`), and a try the account turned away is taken off the
decision's deadline once it is known for one (`deadline.not_the_agents`): after any number of
waits a call has its own time whole, what is left of its decision's deadline is what the
agent's side left, and the case's latency counts none of them (`deadline.own_s`).

**Nor a bounded agent's second.** The waits are stepped on the deciding thread, and an agent
the deployment does not own has one second of that thread's CPU for its patterns
(`core/patterns.py`). What the steps take of it (0.1 to 1.2 ms a second waited, with no bound
on a call's time waiting for its turn) and what a try the account turned away takes are given
back to that budget, as the block and the span give their time back to the deadline: the agent's
rules never stop for what Mendari's own waiting took (re-check 5, R5-3).

**Every wait ends at a stop and at a mark.** Each is waited in steps of `STEP_S`, and each step
looks (`refuse_if_cut`): the process told to stop, or another thread's mark (a busy store, a
daily count, a command ended by Ctrl-C), ends a wait within a step, and a call so ended is not
made. Stepping, there is no wake-up to lose.
"""

from __future__ import annotations

import threading

# The one name this module sleeps by (a test that moves time replaces it, with the deadlines'
# clock: `tests/test_decision_deadline.py`).
from time import sleep as _sleep

from mendari.errors import ProviderError, TurnedAway
from mendari.providers import deadline
from mendari.providers.base import (
    Run,
    account_refused,
    paid_before,
    refuse_if_cut,
    waiting_run,
)

# What model providers count their rate limits by: a minute.
WINDOW_S = 60.0
# The longest one wait for the account: what a window can honestly name, and a little for a
# provider that rounds up or whose clock runs a second apart.
TOLD_WAIT_S = 65.0
# The waits one call is told in all: three such windows.
TOLD_WAITS_S = 3 * TOLD_WAIT_S
# The first wait where the provider names no time; it doubles with each refusal of the call.
BACKOFF_S = 0.5
# How long a wait goes without looking for a stop or a mark.
STEP_S = 0.05


class Pace:
    """One account of the deployment's as one run asks it (the module's docstring): the turn,
    the instant the provider said to ask again (`opens`), until when the run asks it one call at
    a time (`in_turn_until`), and how many of the run's calls it answered since the run first
    asked it (`answered`, `began`). How long it has been closed to the run in all is the run's
    patience's to count (`Run.patience`, `Patience.used_s`), one for all the runs of a
    request."""

    def __init__(self) -> None:
        self.turn = threading.Lock()  # held by the one call that may ask, across its tries
        self.state = threading.Lock()  # guards what follows
        self.opens = 0.0
        self.in_turn_until = 0.0
        self.answered = 0
        self.began = deadline.now()

    def in_turn(self) -> bool:
        """Whether the run asks this account one call at a time now."""
        return deadline.now() < self.in_turn_until


def asking(account: str | None, counted: object = None) -> Asking | None:
    """The place of the call being made in its run's pace on `account`, or None for a call that
    does not wait: one that is not on the deployment's own account (`account` is None: the
    agent's own service, whatever the run, since a service that could start a wait would choose
    how long its run takes), or one outside a run that waits (a live decision, the check of a
    connection: `providers.base.waiting_run`). `counted` is what the deployment's budget
    counted for the call (`Provider.charge`; None: nothing did)."""
    if account is None:
        return None
    run = waiting_run()
    return None if run is None else Asking(run, account, counted)


class Asking:
    """One call of a run that waits, on the deployment's own account (`providers/http.py`
    `_posted`): `wait` before each of its tries, `turned_away` when the account's rate limit
    refuses one, `answered` when the account answers. Leaving it gives the turn back."""

    def __init__(self, run: Run, account: str, counted: object = None) -> None:
        self.run, self.account, self.counted = run, account, counted
        self.pace: Pace = run.pace(account, Pace)
        self.holds = False  # the account's turn
        self.told_s = 0.0  # the waits this call was told, in all
        self.refusals = 0

    def __enter__(self) -> Asking:
        return self

    def __exit__(self, *raised: object) -> None:
        if self.holds:
            self.holds = False
            self.pace.turn.release()

    def wait(self) -> None:
        """Before each try: the account's turn, while the run asks it one call at a time, then
        the provider's own time. Mendari's own, both (`deadline.ours`), and each ends within a
        step at a stop or a mark, the call not made (`refuse_if_cut`).

        Each step looks for the turn again before it waits for the time: a call that found no
        turn to take, and then the account closed (another call was turned away between its two
        looks), has slept a step at the most when it goes for its turn. Waiting the time out on
        its own, it was sent at the opening beside the call that held the turn, and one of the
        two lost that window."""
        pace = self.pace
        with deadline.ours():
            while True:
                refuse_if_cut()
                if not self.holds and pace.in_turn():
                    self.holds = pace.turn.acquire(timeout=STEP_S)
                    continue
                left = pace.opens - deadline.now()
                if left <= 0:
                    return
                _sleep(min(STEP_S, left))

    def turned_away(self, named: float | None, took: float, cpu_s: float = 0.0) -> None:
        """The account's rate limit refused a try that took `took` seconds, and `cpu_s` of the
        deciding thread's CPU, naming `named` seconds (None: no time). The try was the
        account's, not the agent's: neither its time nor its CPU is counted as the agent's
        (`deadline.not_the_agents`). The wait it asks for is recorded for the run (`opens`), or
        the call fails as `rate_limited`, the deployment's, and marks the run with the provider's
        own time: a wait past one wait's bound, past the call's waits in all, past the run's own
        bound, or one a job's slice says does not fit."""
        deadline.not_the_agents(took, cpu_s)
        pace, run = self.pace, self.run
        doubling = min(BACKOFF_S * 2 ** min(self.refusals, 16), TOLD_WAIT_S)
        if named is None:
            wait = doubling
        elif not self.refusals:
            wait = named  # the provider's own time, taken as it is the first time
        else:
            wait = max(named, doubling)
        mid_case = paid_before()
        past: tuple[str, float] | None = None
        if named is not None and named > TOLD_WAIT_S:
            past = ("wait", TOLD_WAIT_S)
        elif self.told_s + wait > TOLD_WAITS_S:
            past = ("call", TOLD_WAITS_S)
        elif run.fits is not None and not self._fits(wait, mid_case):
            past = ("run", 0.0)
        with pace.state:
            now = deadline.now()
            if past is None:
                opens = max(pace.opens, now + wait)
                more = opens - max(pace.opens, now)  # how much longer it is closed to the run
                if run.patience is not None and not run.patience.take(more):
                    past = ("run", run.patience.total_s)
                else:
                    pace.opens = opens
                    pace.in_turn_until = max(pace.in_turn_until, opens + WINDOW_S)
            answered, in_s = pace.answered, now - pace.began
        if past is not None:
            turned = TurnedAway(
                past=past[0],  # type: ignore[arg-type]
                bound_s=past[1],
                named_s=named,
                answered=answered,
                in_s=in_s,
                mid_case=mid_case,
                counted=self.counted,
            )
            raise account_refused(
                ProviderError("rate_limited", "HTTP 429"), self.account, turned=turned
            )
        self.told_s += wait
        self.refusals += 1

    def _fits(self, wait: float, mid_case: bool) -> bool:
        """A job's slice's own word on this wait (`Run.fits`), which may ask its store (it holds
        its claim for the wait): Mendari's own time."""
        assert self.run.fits is not None
        with deadline.ours():
            return self.run.fits(wait, mid_case)

    def answered(self) -> None:
        """The account answered a try: counted, for what a refusal says of the account."""
        with self.pace.state:
            self.pace.answered += 1
