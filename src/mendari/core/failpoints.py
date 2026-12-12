# SPDX-License-Identifier: Apache-2.0
"""Fail points: named places in the engine where a test makes it fail, stop or hand over
(ADR-0031).

A fault that matters happens between two steps: a process that dies before its commit, or after
it and before its answer; a hold set between a decision's read of the holds and its record; a
service that stops answering. A test that waits for one to happen by chance does not have one.
So each such place has a name (`POINTS`), and the engine says when it is there:

    if failpoints.ENABLED:
        failpoints.hit("db.commit.before")

**Disabled, a point is that one check.** `ENABLED` is false unless a test installed an action,
and the site is the check and nothing else: no call, no allocation, no lock (about 3 ns on the
machine it was measured on). Every site in the package has that shape, names a listed point,
and the package itself installs nothing: `tests/test_failpoints.py` walks the source for all
three. So no branch of the product exists for a test, and what a fault does is written in the
test that plants it.

**Installed** (`install`, a block): an action runs where its point is reached, in the context
that installed it and in any copy of that context (a thread a test runs in one), never in
another thread's, so one test's faults reach no work but its own. An action is any callable
given the point's name and what the site says of it (below). Two are here: `fail`, which raises
an error there, and `crash`, which raises `Crash`, no `Exception`: nothing the engine does with
an error catches it, as nothing runs after a process that died. One action may also be given
for every point (`every`): a simulation's scheduler, which hands the run to another worker
there.

**The points**, and what each site says (its keyword arguments):

- `db.session.open`: a session of a store is about to take its connection and, if it takes one,
  its lock. `backend`, and `lock`: whether it takes a lock every other such session waits for
  (an exclusive session, a store's open, and on SQLite `atomic`, which takes the same write
  lock).
- `db.statement.before`, `db.statement.after`: around one statement of a session's caller
  (`sql`, as the caller wrote it); never the session's own `BEGIN` or `COMMIT`.
- `db.commit.before`, `db.commit.after`: around a transaction's commit. An error at the first
  is a commit that failed: nothing is kept. One at the second is a commit whose answer was
  lost: the write is kept and the caller is not told.
- `db.commit.sent`: a write and its `COMMIT` were sent, in full, in one round trip
  (`PostgresSession.commit_with`, ADR-0033) and its answer is not yet read: `session`. A driver's
  operational error there with no answer read (a connection lost, a backend ended) is a cut of
  that round trip, which the database may still complete (the decision's record looks it up);
  a socket shut there, as the watchdog shuts one, is the cut itself.
- `decision.hold.after_read`: a decision has read whether automation is held, and has not yet
  applied its policy. `decision.authorize.after_hold_read`: the same for an action asked for
  after a decision. `decision.record.before`, `decision.record.after`: around a decision's
  record, its tries included.
- `upstream.provider.before`, `upstream.provider.after`: around one attempt of a call to a
  provider (`providers/http.py`); `upstream.fhir.*` around one request to a FHIR server or an
  identity provider (`standards/fhir_client.py`); `upstream.alert.*` around one post of an
  alert (`alerts.py`); `upstream.registry.*` around one request to a registry (an attempt of
  `hub/client.py`'s client, and a read of its recalls or its key, `server/recalls.py`). Each
  is inside what places a failure of the call, so an `httpx` error raised there is what the
  same error from the network is. No site says the address: it can hold a token.
- `log.integrate.read`: the integrator (`core/log/integrator.py`, ADR-0039) has read the log and the
  events past it, and checked nothing yet. `log.sign`: it signed a head, which is in memory alone
  (`note`). `log.integrate.write`: what it built is about to be written, with its `COMMIT`
  (`nonces`: its leaves').
- `log.export.read`: the export (`core/log/export.py`) has read the newest head in its snapshot,
  and nothing of its keys or tiles yet.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Lock
from typing import Any

# Whether any action is installed, in any context: the one check a site makes.
ENABLED = False

POINTS = frozenset(
    {
        "db.session.open",
        "db.statement.before",
        "db.statement.after",
        "db.commit.before",
        "db.commit.after",
        "db.commit.sent",
        "decision.hold.after_read",
        "decision.authorize.after_hold_read",
        "decision.record.before",
        "decision.record.after",
        "upstream.provider.before",
        "upstream.provider.after",
        "upstream.fhir.before",
        "upstream.fhir.after",
        "upstream.alert.before",
        "upstream.alert.after",
        "upstream.registry.before",
        "upstream.registry.after",
        "log.integrate.read",
        "log.sign",
        "log.integrate.write",
        "log.export.read",
    }
)

# What runs where a point is reached: given the point's name and what its site says of it.
Action = Callable[[str, Mapping[str, Any]], None]


class Crash(BaseException):
    """The process died at a point (`crash`): nothing after it runs. No `Exception`, so no
    handler of errors takes it for one; what unwinds on its way (a transaction rolled back, a
    connection closed) is what the database does itself when its client is gone."""

    def __init__(self, point: str):
        super().__init__(f"crashed at {point}")
        self.point = point


@dataclass(frozen=True)
class _Installed:
    actions: Mapping[str, Action]
    every: Action | None


_INSTALLED: ContextVar[_Installed | None] = ContextVar("mendari_failpoints", default=None)
_COUNT_LOCK = Lock()
_count = 0  # the installs in force, over every context


def hit(name: str, **context: Any) -> None:
    """A site's word that the engine is at the point `name`: runs what this context installed
    there (`every` first, then the point's own), with what the site says of the point. Nothing
    where this context installed nothing. A name that is no listed point is a `ValueError`,
    wherever something is installed."""
    installed = _INSTALLED.get()
    if installed is None:
        return
    if name not in POINTS:
        raise ValueError(f"{name!r} is no fail point (core/failpoints.py lists them)")
    if installed.every is not None:
        installed.every(name, context)
    action = installed.actions.get(name)
    if action is not None:
        action(name, context)


@contextmanager
def install(
    actions: Mapping[str, Action] | None = None, *, every: Action | None = None
) -> Iterator[None]:
    """For the block, in this context and its copies: run `actions[name]` where the point
    `name` is reached, and `every`, if given, at each point reached, before the point's own.
    Inside another install, a point keeps the outer one's action unless this one names it, and
    `every` the outer one's unless this one gives one. A name that is no listed point is a
    `ValueError`, and nothing is installed."""
    global ENABLED, _count
    given = dict(actions or {})
    unknown = sorted(set(given) - POINTS)
    if unknown:
        raise ValueError(f"{', '.join(unknown)}: no fail point (core/failpoints.py lists them)")
    outer = _INSTALLED.get()
    if outer is not None:
        given = {**outer.actions, **given}
        every = every if every is not None else outer.every
    token = _INSTALLED.set(_Installed(given, every))
    with _COUNT_LOCK:
        _count += 1
        ENABLED = True
    try:
        yield
    finally:
        with _COUNT_LOCK:
            _count -= 1
            ENABLED = _count > 0
        _INSTALLED.reset(token)


def fail(error: BaseException | Callable[[], BaseException]) -> Action:
    """An action that raises `error` where its point is reached (an error, or what makes one:
    a point reached more than once is better given a new one each time)."""

    def raises(name: str, context: Mapping[str, Any]) -> None:
        raise error if isinstance(error, BaseException) else error()

    return raises


def crash() -> Action:
    """An action that ends the work at its point as a process's death does (`Crash`)."""

    def crashes(name: str, context: Mapping[str, Any]) -> None:
        raise Crash(name)

    return crashes
