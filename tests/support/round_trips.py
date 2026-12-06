# SPDX-License-Identifier: Apache-2.0
"""Count what Mendari sends to Postgres: the round trips of a piece of work, the sessions it
opened, and what each exclusive session ran between taking the chain's lock and its commit.

**A round trip** is one request sent and its answer waited for. psycopg does that in one place:
it flushes what it queued and reads until the server is ready again (`psycopg.generators`:
`execute`, and `send` for a stream). Everything it sends outside pipeline and COPY mode (Mendari
uses no COPY) goes through there, so a `BEGIN`, a `COMMIT`, the pool's check of the connection
it hands out and a statement count one each, as they do on the wire, and a script of several
statements sent at once counts one. **A pipeline** (`Connection.pipeline`: a decision's record
sends its write and `COMMIT` in one, ADR-0033) is one round trip too, however many statements it
carries, since one Sync ends it and nothing is answered before it: it is counted as its block
ends, and what psycopg sends inside it is not counted again. Opening a connection is no round
trip but a handshake of several exchanges: connections opened are counted apart
(`connections`). `tests/test_round_trips.py` holds the count to the wire: a proxy between
psycopg and Postgres (`tests/support/delay_proxy.py`) sees as many client turns for the same
work.

**A session** is one use of `mendari.core.db.PostgresBackend`: `session` (exclusive or not),
`snapshot`, `ping`, and the open itself (`open`), which makes or checks the store's schema
under the chain's lock, or in one snapshot when read-only. Each is counted in three parts:

- `opening`: the pool's check of the connection, and the one statement that begins the
  transaction with its bounds and takes the chain's lock, or sets the snapshot (ADR-0029);
- `statements`: what the caller ran. In an exclusive session these are the statements between
  taking the lock and the commit, the figure the baselines hold down;
- `closing`: `COMMIT` or `ROLLBACK`. The lock is held until it is answered, so an exclusive
  session holds the lock for `statements + 1` round trips, or fewer where a pipeline carried
  several of them, `COMMIT` among them, in one (`shared`: the statements that rode in a round
  trip another of them counted; `held_trips`).

An open has no context manager of the backend's to mark its parts, so they are read from its
shape: its statements start with `check_baseline`, the first thing an open runs once it has its
transaction (and, writing, the lock), and its last round trip is its `COMMIT` (or `ROLLBACK`):
nothing runs on its connection after the transaction, and the pool it then starts connects on
threads of its own. That holds whatever else the open runs, or is told, in between.

Each session names its **site**: the function that opened it, as `module:qualified name`, never
a line. Nothing here reads the audit store (`core/audit/`) or depends on where a function lives
in it: the database layer is wrapped (`core/db.py`: the backend's four entry points and
`check_baseline`), and the site is whatever function called it.

A round trip belongs to the session of the thread that made it: the one whose connection
carried it, or, before the session has its connection, the one that thread is opening. A
connection is known by the thread that holds it, since the pool can hand it to another thread
the moment it is back, before the session that returned it has ended.

Times are `time.perf_counter()` readings taken in this process: `queued_s` is the wait for a
connection of the pool, `lock_wait_s` the round trip that took the lock, `held_s` from that
answer to the commit's.

`install()` puts the counter in place for the process and `uninstall()` takes it away; the
ratchet (`tests/lock_ratchet.py`), a test's own window (`RoundTrips.measure`) and the
benchmark's server (`scripts/bench_chain.py`) share the one installed.
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import FrameType
from typing import Any

import psycopg
from psycopg import generators

from mendari.core import db as db_module
from mendari.core.db import PostgresBackend

EXCLUSIVE, SHARED, SNAPSHOT, PING, OPEN = "exclusive", "shared", "snapshot", "ping", "open"
# What a site's key ends with when the session is a store's open: the same function may also
# open sessions of its own.
OPEN_SUFFIX = " [open]"
_OPENING, _STATEMENTS, _CLOSING = 0, 1, 2
# Frames that are the machinery between the function that opened a session and the backend:
# this module, `contextlib`, the database layer, and the suite's own wrapper of the backend's
# constructor (`tests/conftest.py`, which closes every pool a test opens).
_NOT_A_SITE = {__name__, "contextlib", "mendari.core.db", "tests.conftest"}


@dataclass
class SessionTrips:
    """One session of the backend, as it went to the database."""

    kind: str  # EXCLUSIVE, SHARED, SNAPSHOT, PING or OPEN
    site: str  # the function that opened it: "module:qualified name"
    exclusive: bool  # serialised with every other exclusive session: it took the chain's lock
    opening: int = 0
    statements: int = 0
    closing: int = 0
    # Of those, the ones a pipeline sent in a round trip that another of its statements counts.
    shared: int = 0
    # Its statements could run: it had its connection, its transaction and, exclusive, the lock.
    entered: bool = False
    asked: float = 0.0  # perf_counter() readings from here on
    first_sent: float = 0.0  # its first round trip sent: the pool handed a connection out
    lock_sent: float = 0.0  # the last opening round trip sent: the one that takes the lock
    lock_answered: float = 0.0  # and answered: the lock is held from here
    released: float = 0.0  # the commit (or rollback) answered: the lock is free
    done: float = 0.0
    _last_answered: float = field(default=0.0, repr=False)
    _phase: int = field(default=_OPENING, repr=False)
    _outer: SessionTrips | None = field(default=None, repr=False)
    _connection: tuple[int, int] | None = field(default=None, repr=False)

    @property
    def round_trips(self) -> int:
        return self.opening + self.statements + self.closing - self.shared

    @property
    def held_trips(self) -> int:
        """The round trips an exclusive session holds the chain's lock for: its statements and
        its commit, less what a pipeline sent together."""
        return self.statements + self.closing - self.shared

    @property
    def key(self) -> str:
        """What the ratchet's baseline names it by."""
        return self.site + (OPEN_SUFFIX if self.kind == OPEN else "")

    @property
    def queued_s(self) -> float:
        """The wait for a connection of the pool, before anything was sent."""
        return max(0.0, self.first_sent - self.asked) if self.opening else 0.0

    @property
    def lock_wait_s(self) -> float:
        """The round trip that took the chain's lock: the wait for it and the trip itself."""
        return self.lock_answered - self.lock_sent if self.exclusive and self.entered else 0.0

    @property
    def held_s(self) -> float:
        """How long the chain's lock was held: from its answer to the commit's."""
        if not (self.exclusive and self.entered and self.released):
            return 0.0
        return self.released - self.lock_answered


@dataclass
class Measured:
    """What went to the database while a window was open (`RoundTrips.measure`), on every
    thread: the sessions that ended in it, and the round trips made in it."""

    sessions: list[SessionTrips] = field(default_factory=list)
    round_trips: int = 0  # every round trip, in a session or not
    outside: int = 0  # of those, the ones outside any session (a test's own connection)
    connections: int = 0  # connections opened: handshakes, never counted as round trips

    @property
    def exclusive(self) -> list[SessionTrips]:
        """The sessions that held the chain's lock, in the order they ended."""
        return [session for session in self.sessions if session.exclusive and session.entered]

    @property
    def under_lock(self) -> list[int]:
        """For each exclusive session, the statements between taking the lock and the commit."""
        return [session.statements for session in self.exclusive]

    def lines(self) -> list[str]:
        """One line a session, for a failure's message."""
        return [
            f"{session.kind:9} {session.opening}+{session.statements}+{session.closing}  "
            f"{session.key}"
            for session in self.sessions
        ]


class RoundTrips:
    """The counter. One is installed for the process (`install`)."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._local = threading.local()
        # The session each thread's connection carries: (thread, connection) -> session.
        self._by_connection: dict[tuple[int, int], SessionTrips] = {}
        self._windows: list[Measured] = []
        self._listeners: list[Callable[[SessionTrips], None]] = []
        self.round_trips = 0  # every round trip since it was installed
        self.outside = 0  # of those, the ones outside any session of a backend
        self.connections = 0  # connections opened since it was installed
        # For each site that opened an exclusive session, the most statements one of them ran
        # between taking the lock and the commit (`SessionTrips.key` -> statements).
        self.sites: dict[str, int] = {}
        # The statements queued in each pipeline under way: (thread, connection) -> statements.
        self._pipelines: dict[tuple[int, int], list[str]] = {}

    @contextmanager
    def measure(self) -> Iterator[Measured]:
        """What goes to the database while the block runs, on every thread. Use it around work
        that has ended when the block does: a session still open then is not in it."""
        measured = Measured()
        with self._guard:
            start = (self.round_trips, self.outside, self.connections)
            self._windows.append(measured)
        try:
            yield measured
        finally:
            with self._guard:
                self._windows.remove(measured)
                measured.round_trips = self.round_trips - start[0]
                measured.outside = self.outside - start[1]
                measured.connections = self.connections - start[2]

    def listen(self, listener: Callable[[SessionTrips], None]) -> None:
        """Call `listener` with every session as it ends, on the thread that ran it."""
        with self._guard:
            self._listeners.append(listener)

    # -- what the wrappers call ------------------------------------------------------------

    def _ask(self, kind: str, *, exclusive: bool) -> SessionTrips:
        session = SessionTrips(kind, _site(), exclusive)
        session._outer = getattr(self._local, "opening", None)
        self._local.opening = session
        session.asked = time.perf_counter()
        return session

    def _enter(self, session: SessionTrips, connection: Any = None) -> None:
        """Its statements start: what it sends from here is the caller's. A pooled session's
        connection is known now, and names it from here on; an open's is never known, and stays
        this thread's."""
        session.entered = True
        session._phase = _STATEMENTS
        if connection is not None:
            session._connection = (threading.get_ident(), id(connection))
            self._by_connection[session._connection] = session
            self._local.opening = session._outer

    def _leave(self, session: SessionTrips) -> None:
        session._phase = _CLOSING

    def _done(self, session: SessionTrips) -> None:
        session.done = time.perf_counter()
        if session.kind == OPEN and session._phase == _STATEMENTS and session.statements:
            # An open's last round trip is its COMMIT or ROLLBACK (the module's docstring).
            session.statements -= 1
            session.closing += 1
            session.released = session._last_answered
            session._phase = _CLOSING
        if session._connection is not None:
            self._by_connection.pop(session._connection, None)
        if getattr(self._local, "opening", None) is session:
            self._local.opening = session._outer
        session._outer = None
        with self._guard:
            if session.exclusive and session.entered:
                self.sites[session.key] = max(self.sites.get(session.key, 0), session.statements)
            for window in self._windows:
                window.sessions.append(session)
            listeners = list(self._listeners)
        for listener in listeners:
            listener(session)

    def _trip(self, connection: Any, sent: float, answered: float) -> None:
        session = self._by_connection.get((threading.get_ident(), id(connection)))
        if session is None:
            session = getattr(self._local, "opening", None)
        with self._guard:
            self.round_trips += 1
            if session is None:
                self.outside += 1
        if session is None:
            return
        session._last_answered = answered
        if session._phase == _OPENING:
            session.opening += 1
            if session.opening == 1:
                session.first_sent = sent
            session.lock_sent, session.lock_answered = sent, answered
        elif session._phase == _STATEMENTS:
            session.statements += 1
        else:
            session.closing += 1
            session.released = answered

    def _pipelined(self, connection: Any, statement: str) -> None:
        """A statement queued in the pipeline under way on `connection`, on this thread."""
        with self._guard:
            self._pipelines.setdefault((threading.get_ident(), id(connection)), []).append(
                statement
            )

    def _pipeline_trip(self, connection: Any, answered: float) -> None:
        """The pipeline on `connection` ended: one round trip, which carried each statement
        queued in it (none: its Sync alone, counted as one statement). A `COMMIT` or `ROLLBACK`
        among them is the session's closing, answered with the pipeline; the others are its
        statements."""
        key = (threading.get_ident(), id(connection))
        with self._guard:
            queued = self._pipelines.pop(key, [])
            self.round_trips += 1
        session = self._by_connection.get(key)
        if session is None:
            session = getattr(self._local, "opening", None)
        if session is None:
            with self._guard:
                self.outside += 1
            return
        session._last_answered = answered
        ends = sum(1 for statement in queued if _ends(statement))
        ran = len(queued) - ends if queued else 1
        if session._phase == _OPENING:
            session.opening += ran + ends
        else:
            session.statements += ran
            session.closing += ends
        session.shared += ran + ends - 1
        if ends:
            session.released = answered
            session._phase = _CLOSING

    def _connected(self) -> None:
        with self._guard:
            self.connections += 1


def _ends(statement: str) -> bool:
    """Whether a statement ends its transaction: `COMMIT` or `ROLLBACK`."""
    return statement.strip().rstrip(";").strip().upper() in ("COMMIT", "ROLLBACK")


def _site() -> str:
    """The function that opened the session being asked for: the nearest frame that is not the
    machinery between it and the backend."""
    frame: FrameType | None = sys._getframe(2)
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if module not in _NOT_A_SITE:
            return f"{module}:{frame.f_code.co_qualname}"
        frame = frame.f_back
    return "?"


# -- putting it in place -------------------------------------------------------------------

_installed: RoundTrips | None = None
_depth = 0
_undo: list[Callable[[], None]] = []


def installed() -> RoundTrips | None:
    """The counter in place, if one is."""
    return _installed


def install() -> RoundTrips:
    """Put the counter in place for this process and return it; one already there is shared
    (each `install` is paired with an `uninstall`)."""
    global _installed, _depth
    _depth += 1
    if _installed is None:
        _installed = RoundTrips()
        _wrap_wire(_installed)
        _wrap_backend(_installed)
    return _installed


def uninstall() -> None:
    global _installed, _depth
    _depth -= 1
    if _depth > 0:
        return
    _depth = 0
    while _undo:
        _undo.pop()()
    _installed = None


def _replace(owner: Any, name: str, value: Any) -> None:
    """Set `owner.name` and remember how to put back what it held (a class's own entry, so a
    classmethod goes back as one)."""
    held = vars(owner)[name] if isinstance(owner, type) else getattr(owner, name)
    setattr(owner, name, value)
    _undo.append(lambda: setattr(owner, name, held))


def _wrap_wire(counter: RoundTrips) -> None:
    """psycopg's own turn-arounds, wherever one of its modules holds them by name, but inside a
    pipeline, which is one round trip, counted as its block ends; and the statements queued in a
    pipeline, by the connection it is on."""
    for name in ("execute", "send"):
        original = getattr(generators, name)

        def counted(connection: Any, original: Any = original) -> Any:
            if connection.pipeline_status:  # the pipeline's own round trip (`_pipeline_trip`)
                return (yield from original(connection))
            sent = time.perf_counter()
            try:
                return (yield from original(connection))
            finally:
                counter._trip(connection, sent, time.perf_counter())

        for module in list(sys.modules.values()):
            if getattr(module, "__name__", "").split(".")[0] != "psycopg":
                continue
            if vars(module).get(name) is original:
                _replace(module, name, counted)

    def connected(connect: Callable[..., Any]) -> Callable[..., Any]:
        def counting(*args: Any, **kwargs: Any) -> Any:
            made = connect(*args, **kwargs)
            counter._connected()
            return made

        return counting

    # `psycopg.connect` is the class's method as it was when psycopg was imported: each is
    # wrapped, and neither calls the other.
    _replace(psycopg, "connect", connected(psycopg.connect))
    method = vars(psycopg.Connection)["connect"].__func__
    _replace(psycopg.Connection, "connect", classmethod(connected(method)))

    pipeline = vars(psycopg.Connection)["pipeline"]

    @contextmanager
    def counted_pipeline(self: Any, *args: Any, **kwargs: Any) -> Iterator[Any]:
        connection = self.pgconn
        try:
            with pipeline(self, *args, **kwargs) as made:
                yield made
        finally:
            counter._pipeline_trip(connection, time.perf_counter())

    execute = vars(psycopg.Cursor)["execute"]

    def counted_execute(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
        if self._conn._pipeline is not None:
            text = query.decode() if isinstance(query, bytes) else str(query)
            counter._pipelined(self._conn.pgconn, text)
        return execute(self, query, *args, **kwargs)

    _replace(psycopg.Connection, "pipeline", counted_pipeline)
    _replace(psycopg.Cursor, "execute", counted_execute)


def _wrap_backend(counter: RoundTrips) -> None:
    session = PostgresBackend.session
    snapshot = PostgresBackend.snapshot
    ping = PostgresBackend.ping
    open_backend = PostgresBackend.__init__
    check_baseline = db_module.check_baseline

    def in_session(kind: str, exclusive: bool, opened: Any) -> Iterator[Any]:
        """Run a pooled session's context manager, in its three parts."""
        counted = counter._ask(kind, exclusive=exclusive)
        try:
            with opened() as db:
                counter._enter(counted, db.connection.pgconn)
                try:
                    yield db
                finally:
                    counter._leave(counted)
        finally:
            counter._done(counted)

    @contextmanager
    def counted_session(self: PostgresBackend, *, exclusive: bool, **kwargs: Any) -> Iterator[Any]:
        kind = EXCLUSIVE if exclusive else SHARED
        opened = lambda: session(self, exclusive=exclusive, **kwargs)  # noqa: E731
        yield from in_session(kind, exclusive, opened)

    @contextmanager
    def counted_snapshot(self: PostgresBackend, **kwargs: Any) -> Iterator[Any]:
        yield from in_session(SNAPSHOT, False, lambda: snapshot(self, **kwargs))

    def counted_ping(self: PostgresBackend, *args: Any, **kwargs: Any) -> Any:
        counted = counter._ask(PING, exclusive=False)
        try:
            return ping(self, *args, **kwargs)
        finally:
            counter._done(counted)

    def counted_open(self: PostgresBackend, *args: Any, **kwargs: Any) -> None:
        """A store's open: its schema is made or checked under the chain's lock (read-only: in
        one snapshot), its parts read from its shape (the module's docstring). What it is given
        is passed on untouched."""
        counted = counter._ask(OPEN, exclusive=not kwargs.get("read_only", False))
        try:
            open_backend(self, *args, **kwargs)
        finally:
            counter._done(counted)

    def counted_check(db: Any, baseline: Any) -> Any:
        """The open's statements start here."""
        opening = getattr(counter._local, "opening", None)
        if opening is not None and opening.kind == OPEN and opening._phase == _OPENING:
            counter._enter(opening)
        return check_baseline(db, baseline)  # and anyone else's call, SQLite's open's too

    _replace(PostgresBackend, "session", counted_session)
    _replace(PostgresBackend, "snapshot", counted_snapshot)
    _replace(PostgresBackend, "ping", counted_ping)
    _replace(PostgresBackend, "__init__", counted_open)
    _replace(db_module, "check_baseline", counted_check)
