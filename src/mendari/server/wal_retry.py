# SPDX-License-Identifier: Apache-2.0
"""What a SQLite server schedules for its write-ahead log: `WalRetry`, a thread of the app's that
finishes what an erasure's truncating checkpoint could not.

Every erasure tries `PRAGMA wal_checkpoint(TRUNCATE)` at once without waiting for anyone, and a
reader holding a snapshot keeps it from completing: the erased text's frames then stay in the
`-wal` file (`core/db.py` `truncate_wal`, counted `incomplete`). Nothing else is scheduled on
SQLite (the scheduled routes run on Vercel and the one-machine install, both Postgres), so every
`RETRY_S` this thread tries the held truncation again (`AuditStore.retry_wal`): as the erasure's
own, with a busy timeout of 0, so a reader or a writer still in the way costs it nothing and
delays nobody; and only while one is held, so a log already truncated is left alone and nothing
is counted. A store that opens on a log another connection kept holds it too (`core/db.py`), so
a restart forgets nothing. Each attempt is counted (`mendari.store.wal_truncations`, attempt
`retry`, outcome `truncated` or `incomplete`), never with what was erased. Started where the
store is SQLite, stopped with the app; Postgres keeps its own log, and nothing runs for it."""

from __future__ import annotations

import logging
import threading
from typing import Protocol

THREAD = "mendari-wal"  # the thread, by name
RETRY_S = 60.0  # how often a held truncation is tried again
STOP_WAIT_S = 5.0  # how long a stop waits for the attempt under way (it never waits itself)

logger = logging.getLogger("mendari.store")


class Retries(Protocol):
    """What the thread asks: the store (`AuditStore.retry_wal`), or a test's stand-in."""

    def retry_wal(self) -> bool | None: ...


class WalRetry:
    """The held truncation tried every `every_s` on a thread of its own (`start`, `stop`), or once
    on the caller's (`step`)."""

    def __init__(self, store: Retries, *, every_s: float | None = None):
        self._store = store
        self._every_s = RETRY_S if every_s is None else every_s
        self._ended = threading.Event()
        self._thread: threading.Thread | None = None

    def step(self) -> bool | None:
        """One attempt, where one is held: whether it completed (None: nothing was held). An
        error is logged by its type and read as incomplete: the next step tries again."""
        try:
            return self._store.retry_wal()
        except Exception as error:  # the next step tries again: the thread never ends on one
            logger.warning(
                "mendari.store.wal_truncations: a retry failed (%s)", type(error).__name__
            )
            return False

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """The thread, started once."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name=THREAD, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """The thread told to end, and waited for `STOP_WAIT_S` at most."""
        self._ended.set()
        if self._thread is not None:
            self._thread.join(STOP_WAIT_S)

    def _run(self) -> None:
        while not self._ended.wait(self._every_s):
            self.step()
