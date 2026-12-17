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
shape: its statements start with `_verified_baseline`, the first thing an open runs once it has its
transaction (and, writing, the lock: on Postgres its opening, which also read the mark and the
catalog, so an open of a current schema runs none), and its last round trip is its `COMMIT` (or
`ROLLBACK`):
nothing runs on its connection after the transaction, and the pool it then starts connects on
threads of its own. That holds whatever else the open runs, or is told, in between.

Each session names its **site**: the function that opened it, as `module:qualified name`, never
a line. Nothing here reads the audit store (`core/audit/`) or depends on where a function lives
in it: the database layer is wrapped (`core/db.py`: the backend's four entry points and
`_verified_baseline`), and the site is whatever function called it.

A round trip belongs to the session of the thread that made it: the one whose connection
carried it, or, before the session has its connection, the one that thread is opening. A
connection is known by the thread that holds it, since the pool can hand it to another thread
the moment it is back, before the session that returned it has ended.

**What runs under the lock** is recorded statement by statement (`Statement`), from the text
and the parameters psycopg is given (`Cursor.execute`, inside a pipeline or not) and the rows it
hands back (`fetchall`, `fetchone`, `fetchmany`): each statement's **shape**, its verb and its
tables (`shape`: `SELECT store_files`, `UPSERT usage_ledger`, `WRITE decisions,audit_events`
for a data-modifying `WITH`, `SCHEMA` for a script that makes or changes the schema), how many
parameters it carried and their bytes (`value_bytes`: a value's own size, not its encoding on
the wire), and how many rows it returned. An exclusive session sums them (`parameters`,
`param_bytes`, `rows`), keeps the most parameters one statement carried (`most_parameters`),
and counts its shapes (`shapes`). The rows its opening returned are kept apart
(`opening_rows`): they too come back after the lock is granted. These are rows returned, not
data read: the opening returns its stamps row even when its read finds nothing, and a
`commit_with` returns its count. A store's open that made or changed its schema is told apart
from one that only read it (`schema`): its key ends with `[open: schema]`, not `[open]`. A
statement a store's migration sends makes it one too, even a read before a refusal.

Times are `time.perf_counter()` readings taken in this process: `queued_s` is the wait for a
connection of the pool, `lock_wait_s` the round trip that took the lock, `held_s` from that
answer to the commit's. `opening_read_s` is the time the opening's read took once the lock was
granted: as the server stamped it, where the opening stamps `read`; otherwise the opening's
round trip less the server's wait for the lock (`granted - arrived`), which bounds it from
above (the read and the trip's network).

`install()` puts the counter in place for the process and `uninstall()` takes it away; the
ratchet (`tests/lock_ratchet.py`), a test's own window (`RoundTrips.measure`) and the
benchmark's server (`scripts/bench_chain.py`) share the one installed.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import time
import weakref
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from types import FrameType
from typing import Any

import psycopg
from psycopg import generators

from mendari.core import db as db_module
from mendari.core.db import PostgresBackend

EXCLUSIVE, SHARED, SNAPSHOT, PING, OPEN = "exclusive", "shared", "snapshot", "ping", "open"
UNCHAINED = "unchained"  # `Backend.unchained` (ADR-0038): no lock of the chain's
# What a site's key ends with when the session is a store's open: the same function may also
# open sessions of its own. An open that made or changed the schema (a new database, a
# migration) has a key of its own: a cold start of a current schema is held apart from it.
OPEN_SUFFIX = " [open]"
OPEN_SCHEMA_SUFFIX = " [open: schema]"
# A statement's shape when it makes or changes the schema (`shape`).
SCHEMA = "SCHEMA"
_OPENING, _STATEMENTS, _CLOSING = 0, 1, 2
# Frames that are the machinery between the function that opened a session and the backend:
# this module, `contextlib`, the database layer, and the suite's wrappers of the backend's
# constructor. Attribute the open to the store even when a template is prepared first.
_NOT_A_SITE = {
    __name__,
    "contextlib",
    "mendari.core.db",
    "tests.conftest",
    "tests.support.layout_hook",
}


_SCHEMA_VERBS = frozenset(
    {"CREATE", "ALTER", "DROP", "TRUNCATE", "GRANT", "REVOKE", "COMMENT", "DO"}
)
# What a statement carries before its own text: a transaction's start, and the bounds sent with
# a statement in its round trip (`PostgresSession.carry`, `Bounds.changing`).
_CARRIED = ("SET ", "BEGIN", "START TRANSACTION")
_NAME = r"([A-Za-z_][A-Za-z0-9_$.]*)\b"
# A table read: a name after FROM or JOIN that is not a function's (`clock_timestamp()`).
_READ = re.compile(rf"\b(?:FROM|JOIN)\s+{_NAME}(?!\s*\()", re.IGNORECASE)
# A table written: `INSERT INTO t`, `UPDATE [ONLY] t [[AS] alias] SET`, `DELETE FROM [ONLY] t`.
_ALIAS = r"(?:\s+(?:AS\s+)?(?!SET\b)[A-Za-z_][A-Za-z0-9_]*)?"
_WRITTEN = re.compile(
    rf"\b(?:INSERT\s+INTO\s+{_NAME}|UPDATE\s+(?:ONLY\s+)?{_NAME}{_ALIAS}\s+SET\b"
    rf"|DELETE\s+FROM\s+(?:ONLY\s+)?{_NAME})",
    re.IGNORECASE,
)


def _unique(names: list[str]) -> list[str]:
    seen: list[str] = []
    for name in names:
        if name.lower() not in seen:
            seen.append(name.lower())
    return seen


def shape(sql: str) -> str:
    """A statement's verb and tables, as the ratchet keeps them: `SELECT t1,t2`, `SELECT FOR
    UPDATE t` (a read that locks its rows), `INSERT t`, `UPSERT t` (an insert with `ON
    CONFLICT`), `UPDATE t`, `DELETE t`, `WRITE t1,t2` (a data-modifying `WITH`: the tables it
    writes, in order), `SCHEMA` (a script that makes or changes the schema), or else its first
    word. The bounds a statement carries before its own text (`SET`, `BEGIN`) are not its
    shape."""
    text = " ".join(sql.split())
    parts = [part.strip() for part in text.split(";") if part.strip()]
    own = [part for part in parts if not part.upper().startswith(_CARRIED)] or parts or [""]
    first = own[0]
    verb = first.split(" ", 1)[0].upper()
    if verb in _SCHEMA_VERBS:
        return SCHEMA
    upper = f" {first.upper()} "
    written = _unique([next(name for name in found if name) for found in _WRITTEN.findall(first)])
    if verb == "WITH" and written:
        return f"WRITE {','.join(written)}"
    if verb in ("INSERT", "UPDATE", "DELETE"):
        kind = "UPSERT" if verb == "INSERT" and " ON CONFLICT " in upper else verb
        return f"{kind} {','.join(written[:1])}".strip()
    if verb in ("SELECT", "WITH", "VALUES", "TABLE"):
        locks = any(f" FOR {how} " in upper for how in ("UPDATE", "NO KEY UPDATE", "SHARE"))
        locks = locks or any(upper.rstrip().endswith(f" FOR {how}") for how in ("UPDATE", "SHARE"))
        tables = ",".join(_unique(_READ.findall(first)))
        return f"SELECT{' FOR UPDATE' if locks else ''} {tables}".strip()
    return verb


def written(sql: str) -> tuple[str, ...]:
    """Each write of a data-modifying `WITH` (one `commit_with` on Postgres), in order, as `VERB
    table` (`INSERT`, `UPSERT`, `UPDATE`, `DELETE`): its shape names only the tables (`WRITE
    t1,t2`), so a table it both inserts and updates would go unseen by the same-table report.
    None for any other statement, whose shape says its one verb."""
    text = " ".join(sql.split())
    parts = [part.strip() for part in text.split(";") if part.strip()]
    own = [part for part in parts if not part.upper().startswith(_CARRIED)] or parts or [""]
    first = own[0]
    if first.split(" ", 1)[0].upper() != "WITH":
        return ()
    found = list(_WRITTEN.finditer(first))
    writes: list[str] = []
    for n, match in enumerate(found):
        verb = match.group(0).split(" ", 1)[0].upper()
        end = found[n + 1].start() if n + 1 < len(found) else len(first)
        if verb == "INSERT" and " ON CONFLICT " in f" {first[match.end() : end].upper()} ":
            verb = "UPSERT"
        table = next(name for name in match.groups() if name).lower()
        if f"{verb} {table}" not in writes:
            writes.append(f"{verb} {table}")
    return tuple(writes)


def value_bytes(value: Any) -> int:
    """A parameter's own size: bytes as they are, text in UTF-8, a number as it is written, an
    array its elements', JSON as it is written (psycopg's `Json` and `Jsonb`), nothing for NULL:
    what a statement carries of the data, not its encoding on the wire."""
    if value is None:
        return 0
    if isinstance(value, bytes | bytearray):
        return len(value)
    if isinstance(value, memoryview):
        return value.nbytes
    if isinstance(value, str):
        return len(value.encode("utf-8", "surrogatepass"))
    if isinstance(value, bool):
        return 1
    if isinstance(value, int | float | Decimal):
        return len(str(value))
    if isinstance(value, list | tuple):
        return sum(value_bytes(item) for item in value)
    wrapped = getattr(value, "obj", None)  # psycopg's Json and Jsonb
    if wrapped is not None:
        return len(json.dumps(wrapped, default=str).encode())
    return len(str(value).encode())


def parameters_of(params: Any) -> tuple[int, int]:
    """How many parameters a statement carried, and their bytes (`value_bytes`)."""
    if params is None:
        return 0, 0
    values = list(params.values()) if isinstance(params, Mapping) else list(params)
    return len(values), sum(value_bytes(value) for value in values)


@dataclass
class Statement:
    """One statement a session sent, as the counter saw it: its shape, its parameters and their
    bytes, whether it ran between the opening and the commit, and the rows the caller fetched
    of it."""

    shape: str
    parameters: int
    param_bytes: int
    under_lock: bool
    rows: int = 0
    # Each write a data-modifying `WITH` carries (`written`): what its shape folds into its
    # tables, for the same-table report.
    writes: tuple[str, ...] = ()


@dataclass
class SessionTrips:
    """One session of the backend, as it went to the database."""

    kind: str  # EXCLUSIVE, SHARED, SNAPSHOT, UNCHAINED, PING or OPEN
    site: str  # the function that opened it: "module:qualified name"
    exclusive: bool  # serialised with every other exclusive session: it took the chain's lock
    opening: int = 0
    statements: int = 0
    closing: int = 0
    # Of those, the ones a pipeline sent in a round trip that another of its statements counts,
    # and of these, the ones after its opening (its statements' and its closing's).
    shared: int = 0
    held_shared: int = 0
    # Its statements could run: it had its connection, its transaction and, exclusive, the lock.
    entered: bool = False
    asked: float = 0.0  # perf_counter() readings from here on
    first_sent: float = 0.0  # its first round trip sent: the pool handed a connection out
    lock_sent: float = 0.0  # the last opening round trip sent: the one that takes the lock
    lock_answered: float = 0.0  # and answered: the lock is held from here
    released: float = 0.0  # the commit (or rollback) answered: the lock is free
    done: float = 0.0
    # What ran between the opening and the commit (`Statement`), summed.
    shapes: Counter[str] = field(default_factory=Counter)
    writes: set[str] = field(default_factory=set)  # `written`'s, of every statement
    parameters: int = 0
    most_parameters: int = 0  # the most one statement carried
    param_bytes: int = 0
    rows: int = 0
    opening_rows: int = 0  # the rows the opening returned (its stamps row too), after the grant
    # Whether a store's open made or changed the schema (a statement of shape `SCHEMA`).
    schema: bool = False
    # The server's stamps of the opening (`granted`, `arrived`, and `read` where it gives one).
    stamps: dict[str, float] = field(default_factory=dict)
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
        its commit, less what a pipeline sent together (an opening's pipeline is none of it)."""
        return self.statements + self.closing - self.held_shared

    @property
    def key(self) -> str:
        """What the ratchet's baselines name it by: a store's open apart, and an open that made
        or changed the schema apart from one that only read it."""
        if self.kind != OPEN:
            return self.site
        return self.site + (OPEN_SCHEMA_SUFFIX if self.schema else OPEN_SUFFIX)

    @property
    def rows_under_lock(self) -> int:
        """The rows its statements returned while it held the lock, its opening's and its
        statements': rows returned, not data read (the opening returns its stamps row even when
        its read finds nothing, and a `commit_with` its count)."""
        return self.opening_rows + self.rows

    @property
    def opening_read_s(self) -> float | None:
        """How long the opening's read took once the lock was granted: the server's `read -
        granted` where the opening stamps `read`; else, for an opening that read, its round trip
        less the server's wait for the lock (`granted - arrived`), which bounds it from above;
        None for a session with no opening read."""
        granted, arrived = self.stamps.get("granted"), self.stamps.get("arrived")
        if granted is None or not (self.exclusive and self.entered):
            return None
        read = self.stamps.get("read")
        if read is not None:
            return max(0.0, read - granted)
        if arrived is None:
            return None
        return max(0.0, (self.lock_answered - self.lock_sent) - (granted - arrived))

    def ran(self, statement: Statement) -> None:
        """A statement it sent between its opening and its commit."""
        self.shapes[statement.shape] += 1
        self.writes.update(statement.writes)
        self.parameters += statement.parameters
        self.most_parameters = max(self.most_parameters, statement.parameters)
        self.param_bytes += statement.param_bytes
        if statement.shape == SCHEMA:
            self.schema = True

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

    def __init__(self, *, lightweight: bool = False) -> None:
        self.lightweight = lightweight
        self.time_pipelines = lightweight
        self._guard = threading.Lock()
        self._local = threading.local()
        # The session each thread's connection carries: (thread, connection) -> session.
        # A named layout fixture connection belongs to no product session, even while
        # this thread is opening one. Its round trips still count as outside traffic.
        self._by_connection: dict[tuple[int, int], SessionTrips | None] = {}
        self._windows: list[Measured] = []
        self._listeners: list[Callable[[SessionTrips], None]] = []
        self._wire: Callable[[str, float, float], None] | None = None
        self.round_trips = 0  # every round trip since it was installed
        self.outside = 0  # of those, the ones outside any session of a backend
        self.connections = 0  # connections opened since it was installed
        self._opened: weakref.WeakSet[Any] = weakref.WeakSet()  # of those, the ones not yet gone
        # For each site that opened an exclusive session, the most statements one of them ran
        # between taking the lock and the commit (`SessionTrips.key` -> statements).
        self.sites: dict[str, int] = {}
        # The statements queued in each pipeline under way: (thread, connection) -> statements.
        self._pipelines: dict[tuple[int, int], list[str]] = {}
        # The statement each cursor last ran, and its session: the rows it returns are its.
        self._cursors: weakref.WeakKeyDictionary[Any, tuple[SessionTrips, Statement | None]] = (
            weakref.WeakKeyDictionary()
        )
        # Only the two pure classifications. Never retain SQL text, parameters, a cursor
        # or the per-execution counters here.
        self._forms: dict[bytes, tuple[str, tuple[str, ...]]] = {}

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

    def listen_wire(self, listener: Callable[[str, float, float], None]) -> None:
        """Optional elapsed-time hook for the disposable load server, installed before use.
        One event per physical turn, on the executing thread. No statements or parameters."""
        self._wire = listener
        self.time_pipelines = True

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
        session = self._session_of(connection)
        with self._guard:
            self.round_trips += 1
            if session is None:
                self.outside += 1
        if session is None:
            return
        if self._wire is not None:
            phase = ("entry", "statement", "finish")[session._phase]
            if getattr(self._local, "rolling_back", None) is connection:
                phase = "finish"
            self._wire(phase, sent, answered)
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

    def _pipeline_trip(
        self, connection: Any, answered: float, *, sent: float | None = None
    ) -> None:
        """The pipeline on `connection` ended: one round trip, which carried each statement
        queued in it (none: its Sync alone, counted as one statement). A `COMMIT` or `ROLLBACK`
        among them is the session's closing, answered with the pipeline; the others are its
        statements."""
        key = (threading.get_ident(), id(connection))
        with self._guard:
            queued = self._pipelines.pop(key, [])
            self.round_trips += 1
        session = self._session_of(connection)
        if session is None:
            with self._guard:
                self.outside += 1
            return
        session._last_answered = answered
        ends = sum(1 for statement in queued if _ends(statement))
        ran = len(queued) - ends if queued else 1
        if self._wire is not None and sent is not None:
            phase = ("entry", "statement", "finish")[session._phase]
            if ends:
                phase = "write_commit" if ran else "finish"
                if session._phase == _OPENING and not session.exclusive and _read_only(queued):
                    phase = "read_transaction"
            self._wire(phase, sent, answered)
        if session._phase == _OPENING:
            # With pipeline timing enabled, the lock's opening ends at Sync, not at
            # the preceding checkout check. Leave uninstrumented consumers alone.
            if sent is not None:
                if not session.opening:
                    session.first_sent = sent
                session.lock_sent, session.lock_answered = sent, answered
            session.opening += ran + ends
        else:
            session.statements += ran
            session.closing += ends
            session.held_shared += ran + ends - 1
        session.shared += ran + ends - 1
        if ends:
            session.released = answered
            session._phase = _CLOSING

    def _connected(self, connection: Any) -> None:
        with self._guard:
            self.connections += 1
            self._opened.add(connection)

    def backends(self) -> list[int]:
        """The process number each connection open now was given in its handshake. Straight to
        Postgres it is the process that serves it; a pooler makes up its own."""
        with self._guard:
            opened = list(self._opened)
        return sorted(made.info.backend_pid for made in opened if not made.closed)

    def _session_of(self, connection: Any) -> SessionTrips | None:
        """The session the statement this thread sends on `connection` belongs to (`_trip`)."""
        key = (threading.get_ident(), id(connection))
        return self._by_connection.get(key, getattr(self._local, "opening", None))

    def _form(self, sql: str) -> tuple[str, tuple[str, ...]]:
        """Avoid repeatedly parsing a fixed statement while timing the transaction.

        Bound both the number of entries and the size of each input. Parse misses
        outside the guard so a large statement cannot stop every server thread.
        """
        if len(sql) > 16_384:
            return shape(sql), written(sql)
        key = hashlib.sha256(sql.encode("utf-8", "surrogatepass")).digest()
        with self._guard:
            found = self._forms.get(key)
        if found is None:
            found = shape(sql), written(sql)
            with self._guard:
                if len(self._forms) >= 256 and key not in self._forms:
                    del self._forms[next(iter(self._forms))]
                self._forms[key] = found
        return found

    def _executed(self, connection: Any, cursor: Any, sql: str, params: Any) -> None:
        """A statement given to psycopg on `connection` through `cursor`: what it is, recorded
        for its session if it ran between the opening and the commit, and kept by its cursor so
        that the rows it returns are counted where they belong (the opening's read, or the
        statements). A `COMMIT` or `ROLLBACK` is neither."""
        session = self._session_of(connection)
        if session is None or _ends(sql) or session._phase == _CLOSING:
            return
        under_lock = session._phase == _STATEMENTS
        if not under_lock:
            # Opening statements only contribute fetched rows (`opening_rows`); skip
            # statement analysis and skip single-statement BEGIN/SET that return no rows.
            if ";" not in sql and sql.lstrip()[:4].upper() in ("BEGI", "SET "):
                return
            with self._guard:
                self._cursors[cursor] = (session, None)
            return
        count, size = parameters_of(params)
        form, writes = self._form(sql)
        statement = Statement(form, count, size, under_lock, writes=writes)
        session.ran(statement)
        if _migrating():  # a migration's read changes nothing, and is still the migration's
            session.schema = True
        with self._guard:
            self._cursors[cursor] = (session, statement)

    def _fetched(self, cursor: Any, rows: int) -> None:
        with self._guard:
            found = self._cursors.get(cursor)
        if found is None or not rows:
            return
        session, statement = found
        if statement is None:
            session.opening_rows += rows
            return
        statement.rows += rows
        session.rows += rows


def _ends(statement: str) -> bool:
    """Whether a statement ends its transaction: `COMMIT` or `ROLLBACK`."""
    return statement.strip().rstrip(";").strip().upper() in ("COMMIT", "ROLLBACK")


def _read_only(queued: list[str]) -> bool:
    """D5 sends its entire bounded read, including COMMIT, before the session yields."""
    begin = queued[0].strip().rstrip(";").upper()
    return (
        len(queued) >= 3
        and begin.startswith("BEGIN ")
        and begin.endswith("READ ONLY")
        and queued[-2].lstrip()[:6].upper() == "SELECT"
        and queued[-1].strip().rstrip(";").upper() == "COMMIT"
    )


# The stores' migrations (`_open_schema`'s `migration`): a statement one sends belongs to an open
# that migrates its schema, `[open: schema]`, whatever its shape, even where it refuses before any
# DDL (the engine's read, from `/4`, of what the log could not hold).
_MIGRATIONS = {("mendari.core.audit._schema", "_migrate"), ("mendari.hub.registry", "_migrate")}


def _migrating() -> bool:
    """Whether the statement being sent comes from a store's migration."""
    frame: FrameType | None = sys._getframe(2)
    while frame is not None:
        if (frame.f_globals.get("__name__", ""), frame.f_code.co_name) in _MIGRATIONS:
            return True
        frame = frame.f_back
    return False


# Whether this process is, for now, a release that does not exist (`tests/support/later_mark.py`,
# `released`): its sessions are named under `LATER`, outside the product's sites, since what a
# made-up catalog and a test's injected statement do under the lock is not this release's.
LATER = "later-release:"
_later = 0


@contextmanager
def another_release() -> Iterator[None]:
    """Name every session opened meanwhile, in any thread, as a later release's."""
    global _later
    _later += 1
    try:
        yield
    finally:
        _later -= 1


def _site() -> str:
    """The function that opened the session being asked for: the nearest frame that is not the
    machinery between it and the backend."""
    if _later:
        return LATER + _named_site()
    return _named_site()


def _named_site() -> str:
    frame: FrameType | None = sys._getframe(3)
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


@contextmanager
def layout_connection(connection: psycopg.Connection[Any]) -> Iterator[None]:
    """The layout hook's private setup connection is outside even a nested store open.

    Mark only this connection on this thread. A missing entry still attributes an
    opening read to the waiting session until it acquires its pooled connection.
    """
    counter = installed()
    if counter is None:
        yield
        return
    key = threading.get_ident(), id(connection.pgconn)
    if key in counter._by_connection:
        raise RuntimeError("layout preparation requires its own connection")
    counter._by_connection[key] = None
    try:
        yield
    finally:
        del counter._by_connection[key]


def install(*, lightweight: bool = False) -> RoundTrips:
    """Put the counter in place for this process and return it; one already there is shared
    (each `install` is paired with an `uninstall`). Only disposable load servers may
    opt out of statement shapes, parameters and fetch counts. Never downgrade a
    shared counter, or pass a timing-only one to a full measurement."""
    global _installed, _depth
    if _installed is not None and _installed.lightweight != lightweight:
        raise RuntimeError("cannot mix full and lightweight round-trip counters")
    _depth += 1
    if _installed is None:
        _installed = RoundTrips(lightweight=lightweight)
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
            counter._connected(made)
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
        sent = time.perf_counter() if counter.time_pipelines else None
        try:
            with pipeline(self, *args, **kwargs) as made:
                yield made
        finally:
            counter._pipeline_trip(connection, time.perf_counter(), sent=sent)

    execute = vars(psycopg.Cursor)["execute"]

    def counted_execute(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
        pipelined = self._conn._pipeline is not None
        if counter.lightweight and not pipelined:
            return execute(self, query, *args, **kwargs)
        text = query.decode() if isinstance(query, bytes) else str(query)
        if pipelined:
            counter._pipelined(self._conn.pgconn, text)
        if not counter.lightweight:
            params = args[0] if args else kwargs.get("params")
            counter._executed(self._conn.pgconn, self, text, params)
        return execute(self, query, *args, **kwargs)

    def fetched(name: str, rows_of: Callable[[Any], int]) -> None:
        """The rows a cursor hands back, added to the statement it ran (`_fetched`)."""
        fetch = vars(psycopg.Cursor)[name]

        def counted_fetch(self: Any, *args: Any, **kwargs: Any) -> Any:
            got = fetch(self, *args, **kwargs)
            counter._fetched(self, rows_of(got))
            return got

        _replace(psycopg.Cursor, name, counted_fetch)

    _replace(psycopg.Connection, "pipeline", counted_pipeline)
    _replace(psycopg.Cursor, "execute", counted_execute)
    if not counter.lightweight:
        fetched("fetchall", len)
        fetched("fetchmany", len)
        fetched("fetchone", lambda row: 0 if row is None else 1)


def _wrap_backend(counter: RoundTrips) -> None:
    session = PostgresBackend.session
    snapshot = PostgresBackend.snapshot
    unchained = PostgresBackend.unchained
    ping = PostgresBackend.ping
    open_backend = PostgresBackend.__init__
    _verified_baseline = db_module._verified_baseline
    serving_layout = db_module._serving_layout
    roll_back = db_module._roll_back

    def counted_rollback(connection: Any) -> None:
        # A failed opening can roll back without ever reaching _enter or
        # _leave. Change the wire label only, preserving the trip inventory.
        if counter._wire is None or connection.closed:
            return roll_back(connection)
        previous = getattr(counter._local, "rolling_back", None)
        counter._local.rolling_back = connection.pgconn
        try:
            roll_back(connection)
        finally:
            counter._local.rolling_back = previous

    def in_session(kind: str, exclusive: bool, opened: Any) -> Iterator[Any]:
        """Run a pooled session's context manager, in its three parts."""
        counted = counter._ask(kind, exclusive=exclusive)
        try:
            with opened() as db:
                stamps = getattr(db, "opened", None) or {}
                counted.stamps = {
                    name: float(stamps[name])
                    for name in ("granted", "arrived", "read")
                    if stamps.get(name) is not None
                }
                counter._enter(counted, db.connection.pgconn)
                try:
                    yield db
                    # What a converted session laid out and did not write is written as its
                    # block ends (`Session._flushed`): a statement under the lock, counted as
                    # the caller's, not as the session's closing.
                    flushed = getattr(db, "_flushed", None)
                    if flushed is not None:
                        flushed()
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

    @contextmanager
    def counted_unchained(self: PostgresBackend, *args: Any, **kwargs: Any) -> Iterator[Any]:
        yield from in_session(UNCHAINED, False, lambda: unchained(self, *args, **kwargs))

    def counted_ping(self: PostgresBackend, *args: Any, **kwargs: Any) -> Any:
        counted = counter._ask(PING, exclusive=False)
        try:
            return ping(self, *args, **kwargs)
        finally:
            counter._done(counted)

    def counted_serving(*args: Any, **kwargs: Any) -> Any:
        """The serving probe finishes before the direct connection can take a lock."""
        counted = counter._ask(SNAPSHOT, exclusive=False)
        try:
            return serving_layout(*args, **kwargs)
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

    def counted_check(db: Any, baseline: Any, read: Any = None) -> Any:
        """The open's statements start here: on Postgres its opening has read the mark and the
        catalog (`read`), so an open of a current schema runs none."""
        opening = getattr(counter._local, "opening", None)
        if opening is not None and opening.kind == OPEN and opening._phase == _OPENING:
            counter._enter(opening)
        return _verified_baseline(db, baseline, read)  # and anyone else's call, SQLite's open's too

    _replace(PostgresBackend, "session", counted_session)
    _replace(db_module, "_roll_back", counted_rollback)
    _replace(PostgresBackend, "snapshot", counted_snapshot)
    _replace(PostgresBackend, "unchained", counted_unchained)
    _replace(PostgresBackend, "ping", counted_ping)
    _replace(PostgresBackend, "__init__", counted_open)
    _replace(db_module, "_serving_layout", counted_serving)
    _replace(db_module, "_verified_baseline", counted_check)
