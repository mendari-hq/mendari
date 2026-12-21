# SPDX-License-Identifier: Apache-2.0
"""Readiness (`GET /api/health/ready`, LP-21): whether this instance can serve decisions now.

With sign-in on, anonymous `/api/health` answers `ok` without touching the database, so a
liveness probe never restarts a server over an outage it cannot fix; it stays green through
one. Readiness is the deep check that status pages, uptime monitors and a Kubernetes
readinessProbe call:

- **the database**: one read of the schema's mark (`AuditStore.ping`), `ok`, or `unreachable`
  whatever failed (a refused connection, a file that is not the database, no answer within
  READY_TIMEOUT_S); or why this instance writes nothing to it (ADR-0028): `not_migrated` (an
  older schema nobody told it to migrate: run `mendari migrate`) or `fenced` (a newer release
  migrated it under this instance). A store under such a refusal is said at once, whatever the
  last answer was: it never lifts while the instance runs. Or why it serves nothing (ADR-0042,
  `server/erasures.py`): `erasures_pending` (a restore brought back what was erased since its
  backup: run `mendari recovery erasures --apply`) or `erasures_unknown` (its recovery journal
  cannot say). These lift while it runs, once the erasures are made again;
- **the agents**: what start-up found, never rebuilt: `ok`; `degraded` when an agent did not load,
  build or get its terminology (signed-in `/api/health` lists it under `invalid`); `none` when
  no agent is served;
- **the recovery journal**, where the database is in one or the settings name one (ADR-0042): `ok`,
  or `unavailable` while no erasure can be recorded there, and so none is made. It changes no
  answer: the instance goes on serving what it serves.

`503` with `status: "unready"` when the database is not `ok` or no agent is served; otherwise
`200`, `ready` or `degraded`. The answer holds fixed codes and the version only: no error text (a
driver's message can name a host or a user), no agent ids, no counts.

**A stop** (ADR-0029, `Stop`) is not readiness's to say: told to stop, the server takes no new
connection at once (uvicorn closes its listener), so nothing could ask. A balancer is to stop
sending to an instance before it is told to stop (Kubernetes takes a pod out of its Service as
it signals it; the example's wait before the signal covers the time that takes). The work in
flight drains (`MENDARI_DRAIN_S`), each decision's deadline falling when the drain ends
(`providers/deadline.py` `stop_by`).

**Bounded, whoever asks.** An instance checks at most once every READY_SECONDS and keeps the
answer, a failure too. The read runs in a thread of its own, waited for at most
READY_TIMEOUT_S plus a margin: a database that stops answering without closing the connection
(a network black hole) holds that one thread, and no second read starts until it returns, which
the client's own bound on the read ends (`core/db.py` `_WATCHDOG`: its time and the client's
margin).
Callers that arrive while a check runs get the last answer at once (only the very first check
of an instance is waited for), so readiness never holds more than one request thread, and a
flood of it, during an outage or not, can never starve liveness. That is its rate limit: a
per-address `429` would fail a probe that shares its address with other callers (a kubelet
behind SNAT, a load balancer's health checker), so there is none; floods are the edge's, as for
`/api/health`.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from mendari import __version__
from mendari.core import clock
from mendari.core.turns import Turns
from mendari.errors import WritesRefused
from mendari.providers import deadline

# How long an instance reuses an answer, and how long its database read is waited for.
READY_SECONDS = 5.0
READY_TIMEOUT_S = 3.0
_MARGIN_S = 0.5  # beyond the read's own timeout, for the thread to report it

Agents = Literal["ok", "degraded", "none"]
ready_logger = logging.getLogger("mendari.ready")


def agents_state(*, built: int, problems: int) -> Agents:
    """What readiness says of the agents, from start-up: `built` agents serve, `problems` are
    what signed-in health lists under `invalid` (an agent that did not load, build or get its
    terminology)."""
    if built == 0:
        return "none"
    return "degraded" if problems else "ok"


class Erasures(Protocol):
    """Whether the store may hold erased text again (`server/erasures.py` `ErasureGuard`)."""

    @property
    def code(self) -> str | None: ...

    @property
    def journal(self) -> str: ...

    def refusal(self) -> str | None: ...


@dataclass(frozen=True)
class Answer:
    status_code: int
    body: dict[str, Any]


class Stop:
    """A server told to stop (ADR-0029, point 8): from `begin` (the stop signal) on, with a
    drain (`drain_s`, `MENDARI_DRAIN_S`; 0: as long as the work takes), every decision's
    deadline, those in flight included, falls when the drain ends, so that a decision ends
    recorded, with a provider that failed, not as a cut connection."""

    def __init__(self, drain_s: float, turns: Turns | None = None):
        self.drain_s = drain_s
        self._turns = turns  # which limit nothing from the stop on (`core/turns.py`)
        self._at: float | None = None

    @property
    def stopping(self) -> bool:
        return self._at is not None

    def begin(self) -> None:
        """The stop signal: called once from the server's handler of it (more is nothing)."""
        if self._at is not None:
            return
        self._at = clock.monotonic()
        if self._turns is not None:
            self._turns.open()
        if self.drain_s:
            deadline.stop_by(self._at + self.drain_s)


class Readiness:
    """The cached, bounded check; `ping(timeout_s)` raises when the database does not answer,
    or the refusal this instance writes nothing under (`WritesRefused`); `refused()` says that
    refusal without a read, once it is known."""

    def __init__(
        self,
        ping: Callable[[float], None],
        agents: Agents,
        refused: Callable[[], WritesRefused | None] = lambda: None,
    ):
        self._ping = ping
        self._agents = agents
        self._refused = refused
        self._lock = threading.Lock()  # held by the one caller running a check
        self._last: tuple[float, Answer] | None = None
        self._reading: threading.Thread | None = None  # a read that outlived its wait
        self._failing = False
        self._registry: Callable[[float], None] | None = None
        self._registry_refused: Callable[[], WritesRefused | None] = lambda: None
        self._erasures: Erasures | None = None

    def watch_erasures(self, erasures: Erasures) -> None:
        """Attach the recovery journal's guard, where there is one, before serving."""
        self._erasures = erasures

    def mount_registry(
        self, ping: Callable[[float], None], refused: Callable[[], WritesRefused | None]
    ) -> None:
        """Attach the peer before serving. Both probes share one worker, budget and cache."""
        if self._registry is not None or self._last is not None:
            raise RuntimeError("the registry must be attached once before the first probe")
        self._registry, self._registry_refused = ping, refused

    def _known_refusal(self) -> Answer | None:
        refusal, peer = self._refused(), self._registry_refused()
        if refusal is not None or peer is not None:
            # Known refusals survive for this process's lifetime and supersede
            # even a recent positive probe. Never infer that an untested peer is ready.
            return self._answer(
                refusal.code if refusal is not None else "unchecked",
                peer.code if peer is not None else "unchecked",
            )
        return None

    def answer(self) -> Answer:
        if refusal := self._known_refusal():
            return refusal
        last = self._last
        if last is not None and self._fresh(last):
            return last[1]
        if last is not None:
            if not self._lock.acquire(blocking=False):
                return last[1]  # a check is running: its answer is due within the bound
        elif not self._lock.acquire(timeout=READY_TIMEOUT_S + 2 * _MARGIN_S):
            return self._answer("unreachable", "unchecked")  # first check outlived its bound
        try:
            last = self._last
            if last is not None and self._fresh(last):
                return self._known_refusal() or last[1]  # checked while this caller waited
            checks = self._database()
            # A peer probe may have overlapped discovery of a writer fence.
            answer = self._known_refusal() or self._answer(*checks)
            self._last = (clock.monotonic(), answer)
            return answer
        finally:
            self._lock.release()

    def _fresh(self, last: tuple[float, Answer]) -> bool:
        """Recent, and no refusal of the erasures' guard began or ended since."""
        if clock.monotonic() - last[0] >= READY_SECONDS:
            return False
        said = str(last[1].body["checks"]["database"])
        waiting = None if self._erasures is None else self._erasures.code
        return said == waiting or (waiting is None and not said.startswith("erasures_"))

    def _database(self) -> tuple[str, str]:
        """Check both marks within READY_TIMEOUT_S plus the single existing margin."""
        if self._reading is not None and self._reading.is_alive():
            return self._failed("TimeoutError"), "unchecked"
        failure: list[BaseException] = []
        engine_ready = threading.Event()
        peer_started = threading.Event()
        erasures_asked = threading.Event()
        waiting: list[str] = []

        def read() -> None:
            try:
                end = clock.monotonic() + READY_TIMEOUT_S
                self._ping(READY_TIMEOUT_S)
                engine_ready.set()
                if self._registry is not None:
                    left = end - clock.monotonic()
                    if left <= 0:
                        raise TimeoutError
                    peer_started.set()
                    self._registry(left)
                if self._erasures is not None:
                    erasures_asked.set()
                    code = self._erasures.refusal()
                    if code is not None:
                        waiting.append(code)
            except BaseException as error:  # a lost worker cannot affirm readiness
                failure.append(error)

        thread = threading.Thread(target=read, name="mendari-ready", daemon=True)
        thread.start()
        thread.join(READY_TIMEOUT_S + _MARGIN_S)
        if thread.is_alive():
            self._reading = thread
            if erasures_asked.is_set():  # both databases answered: the journal has not yet
                code = None if self._erasures is None else self._erasures.code
                return code or "erasures_unknown", "ok"
            problem = self._failed("TimeoutError")
        elif failure:
            error = failure[0]
            problem = (
                error.code
                if isinstance(error, WritesRefused)
                else self._failed(type(error).__name__)
            )
        else:
            if self._failing:
                ready_logger.warning("readiness: the database answers again")
            self._failing = False
            return waiting[0] if waiting else "ok", "ok"
        if self._registry is not None and engine_ready.is_set():
            return "ok", problem if peer_started.is_set() else "unchecked"
        return problem, "unchecked"

    def _failed(self, kind: str) -> str:
        # The type only: a driver's message can name the host, the user or the database.
        ready_logger.warning("readiness: the database did not answer (%s)", kind)
        self._failing = True
        return "unreachable"

    def _answer(self, database: str, registry: str) -> Answer:
        unready = (
            database != "ok"
            or self._agents == "none"
            or (self._registry is not None and registry != "ok")
        )
        status = "unready" if unready else "degraded" if self._agents == "degraded" else "ready"
        checks = {"database": database, "agents": self._agents}
        if self._registry is not None:
            checks["registry"] = registry
        if self._erasures is not None:
            checks["journal"] = self._erasures.journal
        body = {"status": status, "version": __version__, "checks": checks}
        return Answer(503 if unready else 200, body)
