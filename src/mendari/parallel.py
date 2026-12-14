# SPDX-License-Identifier: Apache-2.0
"""Thread pools that keep the caller's context.

Worker threads do not inherit context variables. On Vercel, the OIDC token that authenticates
remote providers (the AI Gateway) is read from the request's headers, which live in a context
variable; a decision run in a bare worker thread cannot see it and fails with
`credential_unavailable` unless a key happens to be cached already. Each task here runs in its
own copy of the submitting thread's context.
"""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from typing import TypeVar

T = TypeVar("T")
R = TypeVar("R")


def parallel_map(
    fn: Callable[[T], R],
    items: Iterable[T],
    workers: int,
    *,
    cancelled: Callable[[], None] | None = None,
    executor: ThreadPoolExecutor | None = None,
) -> list[R]:
    """`[fn(item) for item in items]`, on up to `workers` threads, results in input order. An
    error in any item, as soon as it is raised (whichever items before it are still running),
    or Ctrl-C while waiting cancels what has not started (a remote provider is not called for
    the rest of a dataset) and waits only for what is running; the error raised is that of the
    first item in input order that had failed by then. `cancelled` is called then, before that
    wait: what tells the tasks under way to end what they wait for (a run given up ends its
    waits for its model account, `providers.base.Run.abandon`), so that a command told to stop
    does not sit out a minute's wait on each thread.

    A caller can own the pool for a sequence of batches. A failed batch
    still cancels outstanding work and closes that pool before returning."""
    items = list(items)
    if workers <= 1 or len(items) <= 1:
        return [fn(item) for item in items]
    pool = executor if executor is not None else ThreadPoolExecutor(max_workers=workers)
    try:
        futures = [pool.submit(contextvars.copy_context().run, fn, item) for item in items]
        done, _ = wait(futures, return_when=FIRST_EXCEPTION)
        for future in futures:  # in input order: the first that failed, at once
            if future in done and future.exception() is not None:
                future.result()  # raises its error
        results = [future.result() for future in futures]
    except BaseException:
        if cancelled is not None:
            cancelled()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    if executor is None:
        pool.shutdown()
    return results
