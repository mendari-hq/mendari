# SPDX-License-Identifier: Apache-2.0
"""Overlap only the transports of two repeats on an admitted serving thread (ADR-0032).

A slot is either entirely serial or eligible for pairs within each repeated member.
The coordinator alone admits calls, resolves connections and credentials, assigns
upstream keys and reads replies, including usage. A checker still waits for its primary.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import Context, ContextVar, copy_context
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from mendari.core import patterns, tenancy
from mendari.errors import OutOfResources, ProviderError
from mendari.providers import deadline
from mendari.providers.base import METER, RUN, Meter, Provider, ProviderOutput, not_made
from mendari.providers.batch import shared
from mendari.providers.upstream import running

_T = TypeVar("_T")
_Answer = ProviderOutput | ProviderError


@dataclass(frozen=True, repr=False)
class Prepared(Generic[_T]):
    """A single admitted request. Captured request values are never part of its repr."""

    send: Callable[[], Any]
    finish: Callable[[Any], _T]

    def serial(self) -> _T:
        return self.finish(self.send())


_Prepare = Callable[[], Prepared[ProviderOutput]]


class _Draw:
    """Transport and parsing use the same private meter. Only the caller folds it."""

    def __init__(self, index: int, prepare: _Prepare) -> None:
        self.index = index
        self.meter = Meter()
        self.error: BaseException | None = None
        self.reply: Any = None
        with running(index):
            self.prepared = prepare()

    def send(self) -> None:
        token = METER.set(self.meter)
        try:
            with running(self.index):
                deadline.refuse_if_past()
                self.reply = self.prepared.send()
        except BaseException as error:
            self.error = error
        finally:
            METER.reset(token)

    def settle(self, owner: Meter) -> ProviderOutput | BaseException:
        # Only the caller parses prices into the decision's ordered per-leaf groups.
        self.meter.decision = owner.decision
        token = METER.set(self.meter)
        try:
            if self.error is not None:
                return self.error
            with running(self.index):
                return self.prepared.finish(self.reply)
        except BaseException as error:
            return error
        finally:
            METER.reset(token)
            owner.add(self.meter)


def _helper(done: Future[None], draw: _Draw) -> None:
    # A submit can enqueue a task and then raise while starting a new worker.
    # Cancelling the ticket before a late worker enters prevents a second send.
    if not done.set_running_or_notify_cancel():
        return
    try:
        with patterns.transport_only():
            draw.send()
    except BaseException as error:
        draw.error = error
    finally:
        done.set_result(None)


def _join(done: Future[None], draw: _Draw) -> BaseException | None:
    """Stop work that hasn't started at the deadline. Drain a bounded call already sent."""
    interrupted: BaseException | None = None
    while True:
        try:
            left = deadline.remaining() if interrupted is None else 0.0
            if left is not None and left <= 0 and done.cancel():
                draw.error = ProviderError("timeout", deadline.PASSED)
                return interrupted
            # The transport enforces the same deadline even while draining. A running
            # thread cannot be abandoned to update the usage of a completed decision.
            done.result(timeout=min(left, 1.0) if left is not None and left > 0 else 0.1)
            return interrupted
        except TimeoutError:
            continue
        except BaseException as error:
            # Cancellation of the caller does not mean the remote call stopped.
            # Defer it until both completed sends are in the decision's meter.
            interrupted = error
            if done.done():
                return interrupted


def _result(answer: ProviderOutput | BaseException) -> _Answer:
    if isinstance(answer, (ProviderOutput, ProviderError)):
        return answer
    raise answer


def _single(index: int, prepare: _Prepare, owner: Meter) -> _Answer:
    try:
        draw = _Draw(index, prepare)
    except ProviderError as refused:
        return refused
    draw.send()
    return _result(draw.settle(owner))


@dataclass
class _Permit:
    """The executor can still own the prepared payload after logical cancellation."""

    work: Future[None] | None = None


class Dispatcher:
    """One lazy pool per serving application, at most one helper per admitted decision."""

    def __init__(self, helpers: int, *, status_org: str | None) -> None:
        self.status_org = status_org
        self._free = threading.BoundedSemaphore(helpers)
        self._workers = ThreadPoolExecutor(max_workers=helpers, thread_name_prefix="mendari-repeat")
        self._closed = threading.Event()

    def close(self) -> None:
        self._closed.set()
        self._workers.shutdown(wait=True)

    def pair(self, index: int, prepare: _Prepare, owner: Meter) -> tuple[_Answer, _Answer] | None:
        if self._closed.is_set() or not self._free.acquire(blocking=False):
            return None
        permit = _Permit()
        try:
            return self._admit(index, prepare, owner, permit)
        finally:
            if permit.work is None:
                self._free.release()
            else:
                # A cancelled ticket remains in the executor queue until
                # pickup. Keep its capacity charged until the item is done.
                permit.work.add_done_callback(self._released)

    def _released(self, work: Future[None]) -> None:
        self._free.release()

    def _admit(
        self, index: int, prepare: _Prepare, owner: Meter, permit: _Permit
    ) -> tuple[_Answer, _Answer]:
        try:
            first = _Draw(index, prepare)
        except ProviderError as refused:
            # A refusal on one run need not rule out the next.
            return refused, _single(index + 1, prepare, owner)

        done: Future[None] = Future()

        def retired(work: Future[None]) -> None:
            # A sibling submission may have retired the pool while this
            # request was still queued. Wake its owner without a second send.
            if work.cancelled() and done.set_running_or_notify_cancel():
                # An executor callback can run in another caller's context.
                # Live draws have no measured run to mark.
                first.error = Context().run(
                    not_made, OutOfResources(), "the repeat worker did not start"
                )
                done.set_result(None)

        second = None
        try:
            try:
                permit.work = self._workers.submit(copy_context().run, _helper, done, first)
                permit.work.add_done_callback(retired)
            except BaseException:
                # submit() can leave a task queued when the OS refuses a thread.
                # Retire this pool, release queued contexts and keep future
                # requests serial. Each owner still joins any running transport.
                done.cancel()
                self._closed.set()
                self._workers.shutdown(wait=False, cancel_futures=True)
                raise
            try:
                second = _Draw(index + 1, prepare)
            except ProviderError as refused:
                right: ProviderOutput | BaseException = refused
            else:
                second.send()
                if second.error is not None and not isinstance(second.error, ProviderError):
                    raise second.error
        except BaseException:
            # A cancelled coordinator must not start a charge while draining.
            # An ordinary provider failure still contributes to consensus.
            done.cancel()
            raise
        finally:
            if not done.cancelled():
                interrupted = _join(done, first)
                left = first.settle(owner)
            if second is not None:
                right = second.settle(owner)
        if interrupted is not None:
            raise interrupted
        return _result(left), _result(right)


_ACTIVE: ContextVar[tuple[Dispatcher, tuple[Provider, ...]] | None] = ContextVar(
    "mendari_repeat", default=None
)


@contextmanager
def slot(pool: Dispatcher | None, provider: Provider) -> Iterator[None]:
    """Permit only this slot's leaves. A nested inactive decision masks the outer slot."""
    allowed = None
    if (
        pool is not None
        and RUN.get() is None
        and (
            pool.status_org is None or (tenancy.current() or tenancy.DEFAULT_ORG) != pool.status_org
        )
    ):
        leaves = tuple(provider.leaves())
        if all(leaf.can_overlap and not shared(leaf) for leaf in leaves):
            allowed = (pool, leaves)
    token = _ACTIVE.set(allowed)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def ordered(
    provider: Provider, runs: int, ask: Callable[[], ProviderOutput], prepare: _Prepare | None
) -> Iterator[_Answer]:
    """Yield in run order. Only serial slots can stop early on a canned answer."""
    active, owner = _ACTIVE.get(), METER.get()
    # A connection check can borrow the same leaf after its serving slot was entered.
    pool = active[0] if active is not None and RUN.get() is None and provider in active[1] else None
    index = 0
    while index < runs:
        if pool is not None and prepare is not None and owner is not None:
            if index + 1 == runs:
                yield _single(index, prepare, owner)
                return
            token = _ACTIVE.set(None)
            try:
                pair = pool.pair(index, prepare, owner)
            finally:
                _ACTIVE.reset(token)
            if pair is not None:
                yield from pair
                index += 2
                continue
            pool = None  # no idle worker, no further admission to the pool for this repeat
        try:
            with running(index):
                found: _Answer = ask()
        except ProviderError as error:
            found = error
        yield found
        index += 1
