# SPDX-License-Identifier: Apache-2.0
"""The integrator as a server runs it (ADR-0039, point 4, "When it runs"): `LogRunner`, a thread of
the app's that turns a batch every `MENDARI_LOG_BATCH_MS`, and `run_scheduled`, what the hosted
service's scheduled job does where no thread outlives its request.

**A batch** (`LogRunner.step`) turns the integrator, again at once while a turn says `more`; tells
the app's signal once after a batch in which a turn signed a head or saw a newer committed head
than the signal was last told of, another engine's on the same database among them (a request that
waits for its receipt waits for that, `core/log/receipts.py`); and signs a heartbeat where no head
was signed for `HEARTBEAT_S`. A turn that raises ends the batch, never the runner: it is logged by
its type, the lag is read all the same (so an integrator that fails every turn is alerted as
lagging), and the next batch turns again. Nothing a batch raises ends the thread: the stop alone
does. A process that dies mid-turn leaves nothing half written (the turn's write is one
transaction), and the next process's runner integrates it all.

**Once a minute** it reads the lag, and writes that it runs (`log.alive`): `mendari log reopen`
refuses while an engine's integrator said so recently.

**Its alerts**, each sent once an episode (`alert(kind, why)`, which the app makes critical,
recorded and sent again): `log.order`, `log.untrusted` and `log.clock` as a turn says them, until a
turn that ran says none; and `log.lagging`, read at most every `LAG_READ_S`, where the oldest event
no signed head covers was chained more than `MENDARI_LOG_LAG_ALERT_S` ago, until it is covered.
Without a key no head is signed by design: the lag is shown, never alerted. What an alert says is
counts and seconds, never an event's content."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any, Protocol

from mendari.core import clock
from mendari.core.audit import AuditStore
from mendari.core.log.integrator import ChainStore, Integrator, Turn
from mendari.core.log.receipts import Signal
from mendari.settings import LogSettings

THREAD = "mendari-log"  # the runner's thread, by name
HEARTBEAT_S = 3_600.0  # a head at least this often, where there is a key
LAG_READ_S = 60.0  # how often the lag is read for its alert, at most
STOP_WAIT_S = 5.0  # how long a stop waits for the turn under way
LOG_RUN_S = 240.0  # a scheduled run's turns start within this (the function's limit is 300 s)
LAGGING = "log.lagging"
FAILED = "log.failed"  # a scheduled integration that raised (`server/scheduled_routes.py`)
# The kinds a turn says, whose episode ends with a turn that ran and said none.
_TURN_KINDS = frozenset({"log.order", "log.untrusted", "log.clock"})

logger = logging.getLogger("mendari.log")

Alert = Callable[[str, str], None]


class Turns(Protocol):
    """What a runner turns: the integrator, or a test's stand-in."""

    def turn(self, *, heartbeat: bool = ..., introduce: bool = ...) -> Turn: ...


class RunningStore(ChainStore, Protocol):
    """The chain served by this runner and its unsigned backlog."""

    def log_lag(self) -> dict[str, int]: ...


class LogRunner:
    """The integrator's batches on a thread of its own (`start`, `stop`), or one at a time on the
    caller's (`step`). `stopping` says the server is stopping (its drain began): the thread ends
    at its next batch, and wakes the requests that wait for a head (`Signal.wake`)."""

    def __init__(
        self,
        store: RunningStore,
        log: LogSettings,
        *,
        signal: Signal,
        alert: Alert,
        integrator: Turns | None = None,
        stopping: Callable[[], bool] = lambda: False,
        exported: Callable[[], str | None] = lambda: None,
        heartbeat_on_start: bool = False,
    ):
        self._store = store
        self._log = log
        self._signal = signal
        self._alert = alert
        self._integrator: Turns = integrator or Integrator(
            store, log.key, log.next_key, origin=log.origin, exported=exported
        )
        self._stopping = stopping
        # Registry pull freshness must survive a restart of an otherwise idle server.
        self._signed_at = clock.monotonic() - (HEARTBEAT_S if heartbeat_on_start else 0)
        self._lag_read_at: float | None = None
        self._alerting: set[str] = set()  # the kinds whose episode is under way
        self._told = 0  # the size of the newest head the signal was told of
        self._ended = threading.Event()
        self._thread: threading.Thread | None = None
        self._over = False  # the thread's loop has ended: it signs nothing more

    # -- one batch --------------------------------------------------------------------------

    def step(self) -> list[Turn]:
        """One batch: its turns, in order (none where one raised). The lag is read after it
        either way."""
        heartbeat = self._log.key is not None and (
            clock.monotonic() - self._signed_at >= HEARTBEAT_S
        )
        turns: list[Turn] = []
        raised = False
        try:
            while True:
                turn = self._integrator.turn(heartbeat=heartbeat)
                turns.append(turn)
                self._judged(turn)
                if turn.signed:
                    heartbeat = False
                if not turn.more or self._stopping() or self._ended.is_set():
                    break
        except Exception as error:  # the next batch turns again: a runner never ends on one
            logger.warning("a turn of the log's integrator failed: %s", type(error).__name__)
            raised = True
        self._told_of(turns)
        self._lagging()
        return [] if raised else turns

    def _told_of(self, turns: list[Turn]) -> None:
        """The signal told once of a batch whose turns signed a head or saw one newer than it was
        last told of (another engine may have signed it: this one then signed nothing)."""
        signed = any(turn.signed for turn in turns)
        if signed:
            self._signed_at = clock.monotonic()
        seen = max((turn.seen for turn in turns), default=0)
        if signed or seen > self._told:
            self._told = max(self._told, seen)
            self._signal.notify()

    def _judged(self, turn: Turn) -> None:
        """The alert a turn says, once an episode; a turn that ran and said none ends each."""
        if not turn.ran:
            return  # another integrator was at it: this one says nothing of the log
        said = {turn.alert} if turn.alert in _TURN_KINDS else set()
        self._alerting -= _TURN_KINDS - said
        for kind in said - self._alerting:
            self._alerting.add(kind)
            self._send(kind, turn.why or kind)

    def _lagging(self) -> None:
        """`log.lagging`, once an episode, read at most every `LAG_READ_S`, with `log.alive`
        written; nothing without a key."""
        if self._log.key is None:
            return
        now = clock.monotonic()
        if self._lag_read_at is not None and now - self._lag_read_at < LAG_READ_S:
            return
        self._lag_read_at = now
        if isinstance(self._store, AuditStore):
            try:
                self._store.log_alive()  # that this engine's integrator runs (`mendari log reopen`)
            except Exception as error:  # written again in a minute: the runner goes on
                logger.warning("the log's liveness was not written: %s", type(error).__name__)
        try:
            lag = self._store.log_lag()
        except Exception as error:  # read again in a minute: the runner goes on
            logger.warning("the log's lag could not be read: %s", type(error).__name__)
            return
        if lag["behind_s"] <= self._log.lag_alert_s:
            self._alerting.discard(LAGGING)
            return
        if LAGGING not in self._alerting:
            self._alerting.add(LAGGING)
            self._send(
                LAGGING,
                f"the log is {lag['behind']} events behind the audit trail, the oldest chained "
                f"{lag['behind_s']} s ago (MENDARI_LOG_LAG_ALERT_S is {self._log.lag_alert_s} s): "
                "no signed head covers them; check the server's log for the integrator's errors",
            )

    def _send(self, kind: str, why: str) -> None:
        try:
            self._alert(kind, why)
        except Exception as error:  # an alert that could not leave stops no batch
            logger.warning("the log's alert %s was not sent: %s", kind, type(error).__name__)

    def lag(self) -> dict[str, int]:
        """How far the log is behind now (`AuditStore.log_lag`), read anew."""
        return self._store.log_lag()

    # -- the thread -------------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._over

    def start(self) -> None:
        """The thread, started once."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name=THREAD, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """The thread told to end, and waited for `STOP_WAIT_S` at most: a turn under way
        commits or rolls back on its own."""
        self._ended.set()
        if self._thread is not None:
            self._thread.join(STOP_WAIT_S)

    def _run(self) -> None:
        try:
            while not self._ended.is_set() and not self._stopping():
                try:
                    self.step()
                except Exception as error:  # nothing but the stop ends it (ADR-0039, point 4)
                    logger.warning(
                        "a batch of the log's integrator failed: %s", type(error).__name__
                    )
                self._ended.wait(self._log.batch_ms / 1000)
        finally:
            # No head comes from here any more: the waits under way (`Prefer: wait`) answer now.
            self._over = True
            self._signal.wake()


def run_scheduled(
    store: ChainStore,
    log: LogSettings,
    *,
    integrator: Turns | None = None,
    budget_s: float | None = None,
    heartbeat_on_turn: bool = False,
) -> tuple[dict[str, Any], str | None]:
    """The hosted service's scheduled integration (`GET /api/internal/log`): turns until none says
    `more`, starting none past `LOG_RUN_S`; then, where no turn signed and none says `more`, a
    heartbeat, so that a head is never older than the schedule's interval. What it did: the leaves
    it made, whether a head was signed, whether more is left for the next run, and the alert a
    turn said (None: none); and why, in the specification's words."""
    integrator = integrator or Integrator(store, log.key, log.next_key, origin=log.origin)
    if budget_s is None:
        budget_s = LOG_RUN_S
    until = clock.monotonic() + budget_s
    leaves, signed, more = 0, False, True
    head_sha256 = None
    alert: str | None = None
    why: str | None = None
    while more and clock.monotonic() < until:
        # A hosted registry may have time for only one turn per cold start. Request a
        # heartbeat in that same turn. A partial walk or unsigned batch still defers it.
        turn = integrator.turn(heartbeat=True) if heartbeat_on_turn else integrator.turn()
        leaves, signed, more = leaves + turn.leaves, signed or turn.signed, turn.more
        if heartbeat_on_turn and turn.signed:
            head_sha256 = turn.head_sha256
        if turn.alert is not None:
            alert, why = turn.alert, turn.why
            break
        if not turn.ran:
            # Another signer may hold the lock, but no result has confirmed
            # that the pending work or this heartbeat is complete.
            more = True
            break
    if not signed and not more and alert is None and not heartbeat_on_turn:
        if clock.monotonic() >= until:
            more = True
        else:
            beat = integrator.turn(heartbeat=True)
            leaves += beat.leaves
            signed, more, alert, why = beat.signed, beat.more or not beat.ran, beat.alert, beat.why
    report: dict[str, Any] = {"leaves": leaves, "signed": signed, "more": more, "alert": alert}
    if head_sha256 is not None:
        report["head_sha256"] = head_sha256
    return report, why
