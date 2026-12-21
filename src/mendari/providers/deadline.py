# SPDX-License-Identifier: Apache-2.0
"""One wall-clock deadline across a decision's remote calls (LP-16b).

A decision's remote providers (an LLM, an agent's service) each have a timeout of their own,
and some retry, so a decision with several of them could hold its request past what the
platform allows (Vercel stops a function at `maxDuration`, before the audit is written). The
deployment sets one deadline per decision (`settings.decision_deadline_s`), which
`Decision.decide` starts at its provider loop (`decision_deadline`). A FHIR decision that reads
linked data (`standards/linked.py`, a CDS hook's or the SMART launch's) starts it before those
reads instead, and its providers get what the reads left (`due`, `deadline_until`): one clock
for the EHR's linked reads and the remote providers together. It does not cover everything a
request does: the audit write is outside it. A keyed SMART decision starts its deadline
at reservation, before the focus and prefetch reads. Other prefetch reads (a CDS
hook's fetch or an unkeyed SMART decision, threat-model D14) run under the FHIR
client's own timeouts; and a linked read's wait applies to each step (connecting, then the
answer's headers), the clocks being checked only once its body arrives.

- a remote call that would start after it is not made, before any credential is fetched or any
  budget charged (`refuse_if_past`);
- a call under way waits at most what remains of it: each HTTP attempt's timeout is clamped
  to it (`clamp`) and holds for the attempt whole, each step of its connection included
  (`http.Budgeted`), no retry waits past it, and a response read in chunks stops at it;
- either way the provider fails with `timeout`, from the closed set, and the policy holds the
  decision for a person (a failure never automates; a missing primary abstains).

Local providers (rules) never look at it: they always answer, so a safety screen's keyword
rules still fire after the deadline has passed.

The deadline lives in a context variable per decision, measured on `time.monotonic`, never on
the shared `Decision` object (one serves every request's thread). It is not the CPU time budget
of a bounded agent's patterns (`core/patterns.py`), which counts the decision thread's own
work and nothing it waits for.

**A stop** (ADR-0029). When the server is told to stop it drains for `MENDARI_DRAIN_S` before
its container is cut (`stop_by`): from then on every deadline, those of the decisions in flight
included, falls at the end of the drain at the latest, so a decision ends as a recorded one
with a provider that failed (`timeout`), not as a cut connection; and the tries of its record
end then too (`within_stop`).

**The agent's side only** (ADR-0029, point 4). A live decision's deadline is one clock: its
caller, and its platform, wait on the whole of it. A run's figures are an agent's
(`providers.base.Run`: an evaluation, a job's slice), nobody waits on one of its cases, and a
run counts a call the deadline refused or cut as an answer that failed: there, a wait of
Mendari's own that the deadline counted (its store asked for the organization's connection or
the budget's count, the time its own model account says to wait) would be taken from the
service's time, and a call never made would read as the agent's `timeout`. So in a run that
waits (`agents_side_only`, which `providers.base.measuring` opens), each such wait is a block
of Mendari's own (`ours`) and the deadline's instant moves by what the block took
(`not_the_agents`): the service has the time a live decision gives it on a free store, and a
`timeout` in a kept run is the service's own. Nothing says how long such a wait may be before it
counts: the block is timed, and that time is not the deadline's. Each wait keeps a bound of its
own (the store's, which run out as `store_busy`; the account's, `providers/pace.py`), and a
stop's drain is never moved. A case's latency there counts the agent's side only as well
(`own_s`, which `Decision.decide` takes off): a report kept after its run waited a minute for
its account says how long the agent took, not how long the account was closed.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from mendari.core import clock, patterns
from mendari.errors import ProviderError

_DEADLINE: ContextVar[float | None] = ContextVar("decision_deadline", default=None)
# An entire synchronous evaluation's absolute deadline. Unlike the agent's
# own clock below, neither a database wait nor a rate limit can move it.
_WORK_END: ContextVar[float | None] = ContextVar("evaluation_deadline", default=None)
PASSED = "the decision's deadline passed"
# When this process stops (`stop_by`), an instant of `time.monotonic`; None while it serves.
_STOP: float | None = None


def _now() -> float:
    """The clock the deadlines are read on, under its one name here: this module holds no other
    way to the time, so nothing in it reads another clock, and every other module reads this one
    through `now` (`tests/test_decision_deadline.py`). It asks the engine's clock each time it is
    called, so whatever moves that clock (`clock.override`, a test that replaces
    `clock.monotonic`) moves the deadlines with every other reader."""
    return clock.monotonic()


def now() -> float:
    """The instant now, on the clock the deadlines are read on."""
    return _now()


def stop_by(instant: float) -> None:
    """The process stops at `instant`: every deadline falls then at the latest, from now on,
    those already running included (each reads it as it goes)."""
    global _STOP
    _STOP = instant if _STOP is None else min(_STOP, instant)


def stopping() -> bool:
    """Whether the process was told to stop (`stop_by`)."""
    return _STOP is not None


def stops_at() -> float | None:
    """When this process stops (`stop_by`), an instant of `time.monotonic`; None while it
    serves. Every wait on the database that begins after it was told to stop ends by then
    (`core/db.py` `within`)."""
    return _STOP


def within_stop(instant: float) -> float:
    """`instant`, or the process's stop when that comes first."""
    return instant if _STOP is None else min(instant, _STOP)


def due(seconds: float | None) -> float | None:
    """The instant (`time.monotonic`) `seconds` from now; None for no deadline."""
    return None if seconds is None else _now() + seconds


@contextmanager
def deadline_until(instant: float | None) -> Iterator[None]:
    """A deadline at `instant` (`due`) for the remote calls made inside the block (None: none):
    one deadline, opened around the blocks it covers in turn. Inside another deadline, the
    earlier of the two holds."""
    if instant is None:
        yield
        return
    outer = _DEADLINE.get()
    began = instant if outer is None else min(instant, outer)
    token = _DEADLINE.set(began)
    try:
        yield
    finally:
        moved = (_DEADLINE.get() or began) - began  # by its blocks of Mendari's own (`ours`)
        _DEADLINE.reset(token)
        if moved and outer is not None:
            _DEADLINE.set(outer + moved)  # which the deadline around it did not count either


@contextmanager
def decision_deadline(seconds: float | None) -> Iterator[None]:
    """A deadline `seconds` from now for the remote calls made inside the block (None: none).
    Inside another deadline, the earlier of the two holds."""
    with deadline_until(due(seconds)):
        yield


@contextmanager
def work_deadline(instant: float) -> Iterator[None]:
    """Also clamp each case's remote calls to the time left for the whole run."""
    outer = _WORK_END.get()
    token = _WORK_END.set(instant if outer is None else min(outer, instant))
    try:
        yield
    finally:
        _WORK_END.reset(token)


def work_past() -> bool:
    end = _WORK_END.get()
    return end is not None and _now() >= end


def bound() -> float | None:
    """Absolute decision or work deadline. The process can start draining at any time."""
    deadline = _DEADLINE.get()
    end = _WORK_END.get()
    if end is not None:
        deadline = end if deadline is None else min(end, deadline)
    return deadline


def remaining() -> float | None:
    """Seconds left before the deadline (0 or less once it has passed), or None outside one: the
    process's stop when that comes first."""
    deadline = bound()
    return None if deadline is None else within_stop(deadline) - _now()


def past() -> bool:
    left = remaining()
    return left is not None and left <= 0


def refuse_if_past() -> None:
    """Raise `timeout` once the deadline has passed (remote providers call this before they
    fetch a credential or charge a budget)."""
    if past():
        raise ProviderError("timeout", PASSED)


def clamp(timeout_s: float) -> float:
    """`timeout_s`, or what remains of the deadline when that is less; `timeout` once it has
    passed."""
    left = remaining()
    if left is None:
        return timeout_s
    if left <= 0:
        raise ProviderError("timeout", PASSED)
    return min(timeout_s, left)


# Whether the decisions being made count only the agent's side of their deadline
# (`agents_side_only`): a run's that waits. Each thread of the run sees it (`parallel_map` copies
# the context it is set in).
_AGENTS_SIDE: ContextVar[bool] = ContextVar("deadline_agents_side_only", default=False)
# Inside a block of Mendari's own (`ours`): a block inside another is the outer one's.
_OURS: ContextVar[bool] = ContextVar("deadline_block_of_ours", default=False)
# The seconds that were Mendari's own so far, in this context, where only the agent's side counts
# (`not_the_agents`): each case of a run reads it before and after (`own_s`).
_OWN: ContextVar[float] = ContextVar("deadline_mendaris_own_s", default=0.0)
# When the block of Mendari's own under way began (`ours`), where only the agent's side counts:
# its time so far moves the deadline's instant once it ends (`agents_left`).
_BLOCK: ContextVar[float | None] = ContextVar("deadline_block_began", default=None)
# The seconds this context waited for turns so far (`waited_its_turn`).
_TURNS: ContextVar[float] = ContextVar("deadline_turns_waited_s", default=0.0)


@contextmanager
def agents_side_only() -> Iterator[None]:
    """The deadlines of the decisions made in the block count the agent's side only: a block of
    Mendari's own inside one (`ours`) moves its instant by what the block took. For a run nobody
    waits on (`providers.base.measuring`), never for a live decision."""
    token = _AGENTS_SIDE.set(True)
    try:
        yield
    finally:
        _AGENTS_SIDE.reset(token)


@contextmanager
def ours() -> Iterator[None]:
    """A wait of Mendari's own before a call or between its tries: its store asked what the call
    needs, the time its own model account says to wait, a turn at that account. Where only the
    agent's side counts (`agents_side_only`), what the block took is not the deadline's
    (`not_the_agents`), however it ends; elsewhere the block changes nothing of the deadline,
    which is one clock.

    The block runs on the deciding thread, and its waits are stepped there: what it takes of
    that thread's CPU is not a bounded agent's patterns' either (`core/patterns.py`
    `outside_the_budget`), in a run and in a live decision alike (re-check 5, R5-3). That
    block is the outer one here, so the reads of the deadline's clock that take this one's time
    off the deadline are inside it: its own bookkeeping is the block's too."""
    if _OURS.get():
        yield
        return
    with patterns.outside_the_budget():
        token = _OURS.set(True)
        began = _now()
        block = _BLOCK.set(began if _AGENTS_SIDE.get() else None)
        try:
            yield
        finally:
            _BLOCK.reset(block)
            _OURS.reset(token)
            not_the_agents(_now() - began)


def not_the_agents(seconds: float, cpu_s: float = 0.0) -> None:
    """`seconds` that just passed were Mendari's own, not the agent's: where only the agent's
    side counts, the deadline's instant moves by them, and they are counted as such (`own_s`).
    For a span known for Mendari's own only once it ends (a try its own account turned away); a
    wait known beforehand is a block (`ours`), and inside one nothing is taken off twice.
    `cpu_s` is what the span took of the deciding thread's CPU, which is not a bounded agent's
    patterns' either (`core/patterns.py` `not_the_patterns`)."""
    if _OURS.get():
        return
    patterns.not_the_patterns(cpu_s)
    if not _AGENTS_SIDE.get() or seconds <= 0:
        return
    _OWN.set(_OWN.get() + seconds)
    instant = _DEADLINE.get()
    if instant is not None:
        _DEADLINE.set(instant + seconds)


def waited_its_turn(seconds: float) -> None:
    """The decision waited `seconds` for its turn at this process's own work
    (`core/turns.py`), which is no remote call: its deadline moves by them, so that a turn takes
    nothing from a call still to come. One decision's waits are 5 s at most in all, and a stop's
    drain is never moved."""
    _TURNS.set(_TURNS.get() + max(0.0, seconds))
    instant = _DEADLINE.get()
    if instant is not None and seconds > 0:
        _DEADLINE.set(instant + seconds)


def turns_waited_s() -> float:
    """The seconds this context waited for turns so far (`waited_its_turn`). An instant kept
    outside the deadline's block, for a block still to open, moves by those since it was fixed."""
    return _TURNS.get()


def agents_left() -> float | None:
    """What the decision under way still owes its agent's side, in seconds (0 or less once its
    deadline has passed); None outside a deadline. Where only the agent's side counts, a block of
    Mendari's own under way (`ours`) is Mendari's from its start, since the instant moves by its
    whole time once it ends: the agent is owed what was left when the block began. The stop's
    drain is not counted: it ends the work anyway. What a job's slice holds its own waits by, so
    that the agent's whole side, after them, still ends inside the slice's time
    (`evals/store_jobs.py`)."""
    instant = _DEADLINE.get()
    if instant is None:
        return None
    began = _BLOCK.get()
    return instant - (_now() if began is None else began)


def own_s() -> float:
    """The seconds that were Mendari's own so far, in this context, where only the agent's side
    counts (0 anywhere else: a live decision's time is one clock). A case of a run reads it
    before and after it decides: the difference is what its latency does not count."""
    return _OWN.get()
