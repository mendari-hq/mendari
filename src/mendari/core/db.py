# SPDX-License-Identifier: Apache-2.0
"""Database backends shared by the audit store and the registry: SQLite (local) or Postgres
(hosted), running the same SQL written with `?` placeholders.

A store passes its schema (a DDL template with `{real}`, `{serial}` and `{blob}`), its migration
hook, its Postgres advisory-lock key and its baseline (below). Exclusive sessions are
transactions serialised with each other: an IMMEDIATE transaction on SQLite, the advisory lock
on Postgres. The schema is made under that same lock, in one transaction. Any other session
reads what is committed as each of its statements runs, except a snapshot (`Backend.snapshot`),
whose every read sees the database as its first one did, whatever commits meanwhile: one read
transaction on SQLite (WAL holds it on the snapshot its first read took, and writers commit
beside it), a REPEATABLE READ, READ ONLY transaction on Postgres.

**The baseline** (`Baseline`). The first release's schema is each store's baseline: the
transaction that makes a store's schema also marks it, a row `schema` naming `<store>/<version>`
(`mendari-engine/6`, `mendari-registry/4` now). Every open, read-only included, reads the mark
before anything else: a write open in the schema lock, a read-only one in one snapshot (it never
waits for a writer), which holds a schema and its mark together since they commit together. A
store whose anchor table is there without its mark was made by a pre-release Mendari: it is
refused (`PRE_RELEASE`), never read or migrated. A mark naming a newer version is refused too. A
store that shares its database with another (the engine and the registry, deployed) checks only
its own mark and layout. Each layout includes the shared rate table. A missing layout row
means revision zero only if the entire catalog matches that writer's installed manifest.

**Only a named step migrates** (ADR-0028). An empty database is made at the current mark by
whoever opens it first. An older store is migrated only by an open told to (`migrate`: `mendari
migrate` and the site's `migrate`, never a server's start, whatever `MENDARI_MIGRATE` says): in the
schema lock, in one transaction, the store's migration (`Migration`, told the version it found),
then its schema's new tables and indexes, the fence, any first rows and work under that fence
(`AfterDDL`), then the mark at the current version. A `layout` row names a revision of the mark it
was written under, so it goes with that mark. An open that was not told to runs no DDL
at all and writes nothing: the backend refuses every write
(`refusal`, `NotMigrated`) and reads what the older schema holds.

**The fence** (ADR-0028). The anchor is each store's chain table, and every row a writer of
this release chains names the version it writes (`writer`). The database refuses a row that
names another, or none (NULL), as an older release's insert does: a trigger before insert on
both databases, which reads only the new row and refuses it with a message of its own that
holds nothing of the row (a check constraint's refusal would carry the whole row, payload
included, into the writer's error and the server's log). On SQLite it rolls the transaction
back; on Postgres it raises `check_violation` naming the table. A migration that raises the
mark replaces the rule in its transaction, so a release that is running when a newer one
migrates is refused at its next chained write: that refusal is `WriterFenced`, and from then
on the backend writes nothing (`refusal`). `writer` is no part of an event's hash.

`read_only` opens an existing database to read it and nothing else (LP-15: `audit verify`,
`audit export`, `feedback export`, `monitor`): no file or folder is created, no schema written,
nothing migrated, no journal mode changed, and the connection itself refuses writes (SQLite
`mode=ro`, or `immutable` for a file no process has open, read while no other process can open
it: `_read_file`; Postgres `READ ONLY` transactions). A target that does not exist is an error,
and so is one without the store's schema (`Baseline.missing`).

A SQLite file store keeps the connections its sessions used open for the next ones
(`_SqlitePool`, Python 3.12 or later), each session setting its own busy timeout, until it is
closed: so a session neither connects nor, as the last connection to the file, folds the log
into it on closing. While it keeps one, its -wal and -shm stay beside the file, and the -wal
holds commits not yet folded into it: as for any SQLite database in WAL mode, neither is
deleted, nor the file replaced, while a server runs (a kept connection is never lent again on a
file changed so, and what it holds is never written into one).

`ping` runs one statement to tell whether the database answers now (the readiness route,
LP-21), waiting a bounded time and creating nothing: a SQLite file deleted under a running
server stays missing.

**Every wait is bounded** (ADR-0029, `Bounds`). On Postgres every transaction begins with one
statement, sent on an autocommit connection: `BEGIN` at its isolation level and, for that
transaction only (`SET LOCAL`), how long it may wait for a lock, how long one statement may run
and how long it may sit idle between statements; an exclusive session takes the chain's lock in
that same statement, and a snapshot is `REPEATABLE READ, READ ONLY` in it. So a plain session
makes the round trips it made before (the pool's check of its connection, `BEGIN`, its
statements, `COMMIT`), and an exclusive one and a snapshot one fewer. The settings end with the
transaction, so a pooler in transaction mode (PgBouncer) keeps none of them for another client.
A named long read (a verification, an export: `long=True`) takes the longer bound
(`LONG_READ_S`). An idle transaction past its bound is ended by the server, which frees what it
held: a holder that stalls (a frozen process, a connection half open) holds the chain's lock
for the idle bound at most, and its own next statement fails. SQLite has no statement or idle
bound: its busy timeout is the lock's.

A store has **four pools** on Postgres: exclusive sessions take one of `writers`, so a writer
waiting for the chain's lock never holds a connection a read needs; a counter's session
(`session(counter=True)`, and `atomic`: an unchained write to a row that many requests count
on, a daily budget, a quota, a rate bucket, ADR-0036) takes one of `counters`, so a counter
waiting for a row another transaction holds never holds a connection a read or the chain needs;
writes that chain nothing and must commit together (`unchained`: an upload's parts, a job's
slice, ADR-0038) take one of `unchained`, opened only while in use; everything else takes one
of `readers`, 4+2+2+2 = 10 connections a store by default (`Bounds.connections`), 20 with the
registry's. Taking a connection waits `connect_s` at most, a counter's the lock's bound at most
(`Bounds.counter_connect_s`): it would wait no longer for its row. A store this process writes
nothing to has no `writers`, `counters` or `unchained`, and a counter's session there is a
reader's, READ ONLY, as every write is refused. A wait that runs out,
anywhere, is one error, `StoreBusy`, naming the wait; nothing of the transaction is kept.

**On the client too.** Every connection is made with a bound on making it and TCP keepalives
(`client_options`), which give up a peer gone without a word. A server, or a pooler, that stops
answering with its connection open still has its kernel acknowledge, and sends none of the
errors its bounds would: each blocking call on a connection is ended on the client past its
bound and `CLIENT_MARGIN_S` (`_WATCHDOG`), as `StoreBusy`, but a `COMMIT`, whose outcome is then
unknown. A decision's record writes in one round trip under the lock (ADR-0033): the message
that takes the lock carries its read (`session`'s `reads`), and its write travels with `COMMIT`
in one pipeline (`PostgresSession.commit_with`); a cut of that round trip is looked up by the
transaction's id (`PostgresBackend.outcome`), never answered as busy before it is known. Each
exclusive session's wait for the lock and its hold are summed for the request
(`timing_the_lock`) and measured (`mendari.db.lock_held_ms`).

Work that must end by an instant (`within`: a decision's record, its deadline; a
hold, its minute) has every wait of its sessions end by then as well, and once the process is
told to stop, every wait that begins ends with its drain: all but the pool's check of a
connection it hands out, which is given half a second at least (`CHECK_FLOOR_S`), so that a
wait begun just before its instant may end that much past it. An open whose schema is current
verifies the catalog and runs no DDL. Missing objects are a layout error, never implicitly repaired.

**What a request kept** (`keeping`, `kept`). Each backend records, for the request whose work
runs in the context, that a transaction which wrote has committed: SQLite by the rows the
session changed, Postgres by its statements' command tags (`_changes`), the server's own
answers, so no round trip is added. A busy store's `503` with a `Retry-After` tells its caller
to send the request again, so the server answers so only a request that kept nothing
(`server/errors.py` `answered`). A write the request makes again, harmlessly, when it is sent
again is no part of it (`repeatable`), and a read that answers once the work is kept is tried
again for a while (`read_back`).
"""

from __future__ import annotations

import errno
import hashlib
import logging
import math
import os
import re
import socket
import sqlite3
import sys
import threading
import time
import weakref
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache, wraps
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any, Literal, ParamSpec, TypeVar
from xml.etree import ElementTree

from mendari.core import clock, failpoints, ids, layout, turns
from mendari.core.layout_catalog import POSTGRES_CATALOG, SQLITE_CATALOG, census
from mendari.core.telemetry import count_bytes_over, count_wal_truncation, db_session, lock_held
from mendari.errors import (
    ChainHeadUnreadable,
    ChainWriteDiverged,
    ChainWriteRefused,
    MendariError,
    NotMigrated,
    OutOfTime,
    StoreBusy,
    WriterFenced,
    WritesRefused,
)


@cache
def _deadline() -> ModuleType:
    """`providers/deadline.py`, where the stop is kept, imported on first use and then held:
    importing it loads `mendari.providers`, every provider type and the HTTP client with them,
    which a module that only opens a database need not load to be imported."""
    from mendari.providers import deadline

    return deadline


def stops_at() -> float | None:
    """When this process stops (`providers/deadline.py` `stops_at`): read on every wait for the
    database, so the module is looked up once (`_deadline`), not imported again on each call."""
    return _deadline().stops_at()


@dataclass(frozen=True)
class AfterDDL:
    """A migration that needs the new tables and writer fence in place. Run `finish` once,
    before marking the store, in the same locked transaction. Column additions can travel
    ahead of the schema in its DDL script (one round trip on Postgres)."""

    finish: Callable[[Session], None]
    add_columns: tuple[str, ...] = ()


# A store's migration: brings the schema of the version it found (the argument) up to the
# current one's, in the schema lock, before the schema's new tables are made (`connect`).
Migration = Callable[["Session", int], AfterDDL | None]
# The rows a store's schema begins with: statements (each ended by its `;`) for the version an open
# found (None: an empty database), run once its tables are there, with the fence, in the transaction
# that makes or raises the mark (`connect`). One script on Postgres: no round trip of their own.
Initial = tuple[str | None, ...]
FirstRows = Callable[["Session", int | None, Initial | None], Sequence[str]]

# What an open says of a store a pre-release Mendari made: its anchor table without a mark.
PRE_RELEASE = (
    "This database was made by a pre-release version of Mendari and cannot be read or "
    "migrated. Give the server an empty database (docs/operations/incident-runbook.md, "
    "'Starting over')."
)
# The row that names a store's schema, in its baseline's table.
SCHEMA_ROW = "schema"
_VERSION = re.compile(r"[1-9][0-9]{0,8}")
# How long an open waits for the schema's lock, at most (with the lock's bound on): cold starts
# take it in turn, each making or checking the schema in one transaction, and a migration holds
# it while it runs. Then the open's own waits are the lock's bound: a migration's wait for a
# table another transaction holds among them. On Postgres its change of the chain's table takes
# the table whole (`ALTER TABLE`: an ACCESS EXCLUSIVE lock), so it waits for every transaction
# that holds it, as a verification or an export reading the chain in one snapshot does until it
# ends; and while it waits, every other reader of the table (readiness's read of the mark among
# them) queues behind it, and every chained write of every engine waits for the schema's lock it
# holds. Past the bound it gives up and changes nothing (`migration_waited`): the step is run
# again. SQLite's readers never hold a writer back (WAL).
SCHEMA_LOCK_WAIT_S = 60.0
# The statement and idle bounds of a named long read (`long=True`: a verification, an export)
# and of an open (making or migrating a schema), unless the deployment's own are longer or off.
LONG_READ_S = 600.0
# SQLite's longest busy timeout (its milliseconds are a signed 32-bit number): the lock's bound
# turned off.
SQLITE_LONGEST_WAIT_S = 2_147_483.0
# The idle connections a SQLite file store keeps open between its sessions, at most
# (`_SqlitePool`): one serves a process that opens its sessions one at a time, and a few more
# the threads of a server that open them together. Past it, a connection a session gives back
# is closed.
SQLITE_IDLE_KEPT = 8
# The size a SQLite store's -wal is cut back to when the log starts over (`journal_size_limit`):
# above what a log reaches between two checkpoints (about 4 MB: 1,000 pages of 4 KiB), so that
# a large transaction's log (a migration, a bulk import) does not keep its size on disk for as
# long as the store keeps a connection.
SQLITE_WAL_KEPT_BYTES = 8 * 1024 * 1024


def _ms(seconds: float) -> int:
    """A bound in milliseconds, as Postgres takes it: at least 1 (0 would turn it off)."""
    return max(1, round(seconds * 1000))


def _at_most(seconds: float, left: float | None) -> float:
    """A bound (0: off) held to `left` seconds, if given: at most that, even where it is off."""
    if left is None:
        return seconds
    return min(seconds, left) if seconds else left


def _wait_left(left: float | None, waits: int) -> float | None:
    """What each of `waits` locks a transaction waits for one after another is given of `left`
    seconds (None: no instant): an equal share, so that every wait ends by the instant, as
    `retried` and `within` promise, however many of them run their whole bound (an unchained
    session's advisory lock and its locked reads, `Backend.unchained`)."""
    return None if left is None else left / max(1, waits)


# The name every Postgres connection of Mendari's gives itself (`application_name`), and the
# name of those of the stores opened in a block of `connections_named`: a command that counts
# the other connections named `APPLICATION_NAME` names its own apart, so as not to count them.
APPLICATION_NAME = "mendari"
_CONNECTION_NAME: ContextVar[str] = ContextVar(
    "mendari_db_connection_name", default=APPLICATION_NAME
)


@contextmanager
def connections_named(name: str) -> Iterator[None]:
    """Every Postgres connection of the stores opened in the block, those their pools open
    later included, is named `name` (`application_name`) instead of `APPLICATION_NAME`."""
    token = _CONNECTION_NAME.set(name)
    try:
        yield
    finally:
        _CONNECTION_NAME.reset(token)


# The instant (`time.monotonic`) by which the sessions opened in a block must end their waits
# (`within`), read as each wait begins: a function, so that an instant that moves (a stop's
# drain, `providers/deadline.py` `within_stop`) is read as it is then.
_UNTIL: ContextVar[Callable[[], float] | None] = ContextVar("mendari_db_until", default=None)
# The least a wait is given once its instant has passed: Postgres's least bound, 1 ms.
_LEAST_S = 0.001
# Whether the instant of `within` is the time of the work its block is part of, not a patience
# that work has with its store (`within(..., own=True)`: a job's slice).
_OWN: ContextVar[bool] = ContextVar("mendari_db_own_time", default=False)


@contextmanager
def within(until: float | Callable[[], float] | None, *, own: bool = False) -> Iterator[None]:
    """Every wait of the sessions opened in the block ends by `until` (an instant of
    `time.monotonic`, or a function that says it when asked; None: no instant), as well as by
    its own bound: a pooled connection, a lock (the chain's included), a statement, on Postgres
    and on SQLite. The one exception is the pool's check of a connection it hands out, given
    `CHECK_FLOOR_S` (half a second) at least, so that a connection that answers is never cut: a
    wait begun just before `until` may end up to that much past it. What is left is read as each
    wait begins, so an instant that moves meanwhile holds from the next wait on; a wait already
    under way keeps the bound it began with. Outside any such block, a process told to stop
    gives every wait that begins after the stop what is left of its drain (`_left`).

    `own`: the instant is the time of the work the block is part of (a job's slice, which its
    claim covers: `evals/store_jobs.py`), not a patience that work has with its store. A wait
    whose bound was that instant, because it left the wait less than the store's own bound for
    it, and which ran out, is that time running out: `OutOfTime`, never a busy store's
    `StoreBusy`, which a wait that ran out at its own bound is (re-check 8, R8-1)."""
    instant = until if until is None or callable(until) else (lambda: until)
    token = _UNTIL.set(instant)
    kind = _OWN.set(own and instant is not None)
    try:
        yield
    finally:
        _OWN.reset(kind)
        _UNTIL.reset(token)


def _instant_bounds(left: float | None, own_s: float) -> bool:
    """Whether a wait given `left` seconds (what `within`'s instant left it as it began, `_left`)
    is bounded by that instant, where the instant is its work's own time (`within(...,
    own=True)`), rather than by the wait's own bound, `own_s` (0: none): so that, run out, it is
    that time's (`OutOfTime`)."""
    return left is not None and _OWN.get() and (not own_s or left < own_s)


def _ran_out(refused: MendariError, timed: frozenset[str]) -> MendariError:
    """`refused`, the refusal of a wait that ran out, as `OutOfTime` where it is a busy store's
    and its wait was one of `timed`, the waits of the session its work's own time bounded
    (`_instant_bounds`); as it is otherwise."""
    if type(refused) is StoreBusy and refused.wait in timed:
        return OutOfTime(refused.wait)
    return refused


def time_left() -> float | None:
    """What this context's waits have left (`_left`): the seconds before the instant they must end
    by (`within`), else before a stop's drain ends; None while the process serves outside any
    such block. For a wait of Mendari's own that is not the database's, held to the same instant
    (`server/app.py` `quota_alert`: the post of a quota's alert from a job's slice)."""
    return _left()


def _left() -> float | None:
    """The seconds left before the instant this context's waits must end by (`within`), a
    millisecond at least. Outside one, once the process was told to stop with a drain
    (`providers/deadline.py` `stop_by`), the seconds left of the drain: every wait that begins
    after the stop ends with it (ADR-0029), the pool's check of a connection excepted
    (`CHECK_FLOOR_S`). None otherwise."""
    instant = _UNTIL.get()
    if instant is not None:
        return max(instant() - clock.monotonic(), _LEAST_S)
    stops = stops_at()
    return None if stops is None else max(stops - clock.monotonic(), _LEAST_S)


@dataclass(frozen=True)
class Bounds:
    """How long work may wait on the database (ADR-0029), each in seconds, 0 for no bound of
    Mendari's (the database's own setting then holds). The deployment's are
    `settings.database_bounds`, read by every open that is given none.

    - `lock_s`: a wait for a lock another transaction holds (Postgres's `lock_timeout`, the
      chain's advisory lock included; SQLite's busy timeout);
    - `statement_s`: one statement (`statement_timeout`; a named long read's is longer:
      `LONG_READ_S`);
    - `idle_s`: a transaction idle between two statements
      (`idle_in_transaction_session_timeout`): past it the server ends the session and frees
      what it held;
    - `connect_s`: taking a connection from one of the store's pools (a counter's: at most the
      lock's bound, `counter_connect_s`);
    - `readers`, `writers`, `counters` and `unchained`: the size of the four pools (Postgres):
      exclusive sessions take a writer, a counter's session (ADR-0036) a counter, an unchained
      one (`Backend.unchained`, ADR-0038) an unchained connection, opened only while in use,
      everything else a reader. A process opens up to their sum for each store that it writes
      to (`connections`): 4+2+2+2 = 10 by default, 20 with the registry's."""

    lock_s: float = 5.0
    statement_s: float = 30.0
    idle_s: float = 15.0
    connect_s: float = 30.0
    readers: int = 4
    writers: int = 2
    counters: int = 2
    unchained: int = 2

    @property
    def connections(self) -> int:
        """The most connections a process opens to a store it writes to: its four pools'."""
        return self.readers + self.writers + self.counters + self.unchained

    def statement(self, *, long: bool = False, left: float | None = None) -> float:
        """The bound of one statement (0: off): a named long read's is the longer one; with
        `left`, the seconds before the work must end (`within`), at most that, even off."""
        seconds = self.statement_s
        if long and seconds:
            seconds = max(seconds, LONG_READ_S)
        return _at_most(seconds, left)

    def limits(self, *, long: bool = False, left: float | None = None, waits: int = 1) -> list[str]:
        """Each bound that is on, for the transaction it is sent in only (`SET LOCAL`). With
        `left` (`within`), the lock's and a statement's are at most that, even off: the idle
        bound is the client's own pace, and is left as it is. `waits`: how many locks the
        transaction may wait for, one after another (an unchained one's, `Backend.unchained`):
        each is given its share of `left` (`_wait_left`), so that all of them end by then."""
        idle_s = self.idle_s
        if long and idle_s:
            idle_s = max(idle_s, LONG_READ_S)
        named = (
            ("lock_timeout", _at_most(self.lock_s, _wait_left(left, waits))),
            ("statement_timeout", self.statement(long=long, left=left)),
            ("idle_in_transaction_session_timeout", idle_s),
        )
        return [f"SET LOCAL {name} = {_ms(seconds)}" for name, seconds in named if seconds > 0]

    def begin(
        self,
        level: str,
        *,
        long: bool = False,
        lock_key: int | None = None,
        left: float | None = None,
        waits: int = 1,
    ) -> str:
        """The one statement that begins a transaction at `level` with its bounds (each at most
        `left`, the lock's its share of it for each of `waits`, as `limits`), and, given a
        `lock_key`, takes that advisory lock (waited for the lock's bound at most)."""
        parts = [
            f"BEGIN ISOLATION LEVEL {level}",
            *self.limits(long=long, left=left, waits=waits),
        ]
        if lock_key is not None:
            parts.append(f"SELECT pg_advisory_xact_lock({int(lock_key)})")
        return "; ".join(parts)

    def schema_lock(self, *, left: float | None = None) -> float:
        """How long an open waits for the schema's lock (0: as long as it takes):
        `SCHEMA_LOCK_WAIT_S`, or the lock's bound when that is longer, and with `left`
        (`within`: the break-glass's tries), at most that, even off."""
        return _at_most(max(SCHEMA_LOCK_WAIT_S, self.lock_s) if self.lock_s else 0.0, left)

    def opening(self, lock_key: int, *, left: float | None = None) -> str:
        """An open's first statement: `BEGIN`, the schema's lock (waited for `schema_lock` at
        most), then the ordinary bounds, for its reads of the mark and the catalog: a cold start
        whose database stops answering there is refused within the statement's bound, not the
        long read's. What the open changes takes the long bound from there (`changing`). Its
        waits for a table are the lock's bound. With `left`, every wait is at most that
        (`limits`)."""
        parts = ["BEGIN ISOLATION LEVEL READ COMMITTED"]
        waits = self.schema_lock(left=left)
        if waits:
            parts.append(f"SET LOCAL lock_timeout = {_ms(waits)}")
        parts.append(f"SELECT pg_advisory_xact_lock({int(lock_key)})")
        parts += self.limits(left=left)
        return "; ".join(parts)

    def changing(self, *, left: float | None = None) -> str | None:
        """What gives the rest of an open's transaction the long read's bounds, for a statement
        and for idle time (`limits(long=True)`), from where it changes the schema: a migration,
        or the tables and indexes it makes (an index on a large table takes its time). None
        when no bound is on."""
        return "; ".join(self.limits(long=True, left=left)) or None

    @property
    def sqlite_busy_s(self) -> float:
        """SQLite's busy timeout: the lock's bound, or SQLite's longest when it is off."""
        return self.lock_s or SQLITE_LONGEST_WAIT_S

    @property
    def counter_connect_s(self) -> float:
        """The bound of a counter's wait for a connection of its pool (0: off, ADR-0036): the
        lock's bound where that is on and shorter than the connection's (or the connection's is
        off), else the connection's. Each connection of the pool is held by a counter for its
        statement, or for the lock's bound at most where another transaction holds its row: a
        counter that would wait for its row that long at most waits no longer for a connection,
        and one that ran out is `StoreBusy("connection")`, which its caller answers as it
        answers one for the row (`lock`)."""
        if self.lock_s and (not self.connect_s or self.lock_s < self.connect_s):
            return self.lock_s
        return self.connect_s


def _connection_wait(bound_s: float) -> float:
    """The wait for a pooled connection whose bound is `bound_s` (a pool's `connect_s`, or a
    counter's `counter_connect_s`): that bound, or, where it is off (0), the longest a thread
    can wait."""
    return bound_s or threading.TIMEOUT_MAX


def _bounds() -> Bounds:
    """The deployment's bounds (`MENDARI_DB_...`), read when an open is given none."""
    from mendari.settings import database_bounds

    return database_bounds()


# How the kernel finds a peer gone without a word (a host down, a network cut), which
# acknowledges nothing: TCP keepalives on a connection idle for 30 s, every 10 s, given up after
# 3 unanswered; and data sent that goes unacknowledged for 30 s gives the connection up too
# (`tcp_user_timeout`, Linux; libpq ignores it elsewhere). A peer gone is found in about a
# minute, idle in a pool or in the middle of a statement, where TCP's own retries took about
# fifteen. A server that stops answering with its connection open (frozen, paused, a stuck
# pooler) still has its kernel acknowledge everything: those end on the client (`_Watchdog`).
TCP_OPTIONS: dict[str, int] = {
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
    "tcp_user_timeout": 30_000,
}


def client_options(url: str, bounds: Bounds, *, left: float | None = None) -> dict[str, Any]:
    """What every connection Mendari makes to the Postgres database at `url` is made with,
    beyond the URL's own (ADR-0029): the connection's bound on making it (`connect_timeout`, the
    connection's bound rounded up, and with `left` (`within`), at most that; psycopg's floor is
    2 s; off: psycopg's own default, 130 s) and `TCP_OPTIONS`. What the URL, or libpq's
    environment for the connection's bound (`PGCONNECT_TIMEOUT`), sets itself is left as it
    is."""
    from psycopg.conninfo import conninfo_to_dict

    given = conninfo_to_dict(url)
    options: dict[str, Any] = {
        name: value for name, value in TCP_OPTIONS.items() if name not in given
    }
    own = "connect_timeout" in given or "PGCONNECT_TIMEOUT" in os.environ
    connect_s = _at_most(bounds.connect_s, left)
    if connect_s and not own:
        options["connect_timeout"] = math.ceil(connect_s)
    return options


def _busy(error: BaseException) -> StoreBusy | None:
    """The `StoreBusy` a driver's error stands for: a wait of Mendari's bounds (or of the
    database's own settings, where one is off) that ran out. None for any other error."""
    if isinstance(error, sqlite3.Error):
        busy = getattr(error, "sqlite_errorname", "").startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))
        return StoreBusy("lock") if busy else None
    import psycopg
    from psycopg_pool import PoolTimeout

    if isinstance(error, PoolTimeout):
        return StoreBusy("connection")
    if isinstance(error, psycopg.errors.LockNotAvailable):
        return StoreBusy("lock")
    if isinstance(error, psycopg.errors.QueryCanceled):
        return StoreBusy("statement")
    if isinstance(error, psycopg.errors.IdleInTransactionSessionTimeout):
        return StoreBusy("idle")
    return None


class Kept:
    """What one request's work has committed so far (ADR-0029): whether a transaction that wrote
    committed (`wrote`). The server keeps one for each request's route (`keeping`) and its
    answer to a busy store consults it (`kept`): a request that kept part of its work is never
    answered "nothing was kept, try again", which its callers would send again. A write the
    request makes again, harmlessly, when it is sent again (`repeatable`) is no part of it."""

    __slots__ = ("wrote",)

    def __init__(self) -> None:
        self.wrote = False


# The record of the request whose work runs in this context (`keeping`), None outside one.
_KEPT: ContextVar[Kept | None] = ContextVar("mendari_db_kept", default=None)
# Whether the writes of this context's sessions are ones a request sent again makes again,
# harmlessly (`repeatable`).
_REPEATABLE: ContextVar[bool] = ContextVar("mendari_db_repeatable", default=False)


@contextmanager
def keeping() -> Iterator[Kept]:
    """A record of what the work run in the block commits (`Kept`), seen by every thread it
    runs on (a context is copied into each): the server's, around each request's route."""
    record = Kept()
    token = _KEPT.set(record)
    try:
        yield record
    finally:
        _KEPT.reset(token)


def kept() -> bool:
    """Whether the work of this context's request committed a write (`keeping`): its answer to
    a busy store then says that part of it was done."""
    record = _KEPT.get()
    return record is not None and record.wrote


@contextmanager
def repeatable() -> Iterator[None]:
    """The writes of the sessions opened in the block are ones the request makes again,
    harmlessly, when it is sent again, so they are no part of what it kept (`kept`): what it
    spends, counted again (a rate's bucket, a daily budget or quota, the usage ledger, a token's
    day of use); what it found to do once, found done (this process's record of an agent it
    serves, a database's marks); a read of what it may read, recorded again as the read it is
    (`input.read`); where a resumed piece of work stopped, taken up again (an evaluation job's
    step: its claim, a slice's cases and their usage, its report and its state; a scheduled
    job's run)."""
    token = _REPEATABLE.set(True)
    try:
        yield
    finally:
        _REPEATABLE.reset(token)


def _wrote() -> None:
    """A transaction of this context that wrote has committed: the request's record says so,
    unless its writes are ones a request sent again makes again harmlessly (`repeatable`)."""
    record = _KEPT.get()
    if record is not None and not _REPEATABLE.get():
        record.wrote = True


def wrote() -> None:
    """A write of this context's request is found committed after the fact, by a read (a try
    that met the decision an earlier try recorded, ADR-0033): the request's record says so, as
    its commit's would have (`_wrote`)."""
    _wrote()


def unique_violation(error: BaseException, table: str) -> bool:
    """Whether a driver's error is a unique index's refusal of a row of `table`: Postgres's
    23505, whose report names the table; SQLite's unique or primary key constraint, whose
    message names it (`UNIQUE constraint failed: decisions.id`)."""
    if isinstance(error, sqlite3.IntegrityError):
        named = getattr(error, "sqlite_errorname", "")
        failed = str(error).rpartition("failed: ")[2]
        return named in ("SQLITE_CONSTRAINT_UNIQUE", "SQLITE_CONSTRAINT_PRIMARYKEY") and (
            failed.startswith(f"{table}.")
        )
    if getattr(error, "sqlstate", None) != "23505":
        return False
    diag = getattr(error, "diag", None)
    return diag is not None and diag.table_name == table


# What a Postgres command tag says of a statement that changes the database: its command (with
# the rows it changed, where the tag counts them), or one that makes or changes a table.
_COUNTED = frozenset({"INSERT", "UPDATE", "DELETE", "MERGE", "COPY"})
_SCHEMA = frozenset({"CREATE", "ALTER", "DROP", "TRUNCATE", "GRANT", "REVOKE", "COMMENT", "DO"})


def _changes(tag: str | None) -> bool:
    """Whether a statement whose command tag (`cursor.statusmessage`) is `tag` changed the
    database: a row written, or a table made or changed. A tag is the server's own answer, so
    this costs no round trip."""
    if not tag:
        return False
    command, _, rest = tag.partition(" ")
    if command in _COUNTED:
        count = rest.rpartition(" ")[2]
        return not count.isdigit() or int(count) > 0
    return command in _SCHEMA


class LockTimes:
    """The chain's lock as one request's work waited for it and held it (ADR-0033): summed over
    the exclusive sessions of the chain's store the work ran, in milliseconds, and how many
    there were (`Backend.times_lock`: another store's lock is not the chain's). From the
    server's own times where a session's write gives them (its lock's grant less its message's
    arrival; the write's end less the grant), and elsewhere from the client's: the round trip
    that took the lock, and from its answer to `COMMIT`'s. A session the lock refused (its wait
    run out, or the round trip that took it cut) counts, with what it waited and no hold; so
    does a write whose answer was cut, whose hold the client cannot measure (the look-up's time
    is no part of it). On SQLite the registry's sessions take the same database-wide write lock
    on the engine's file and are not timed, so the figures there are the chain store's share of
    that lock. Numbers only: the access line says them (`server/security_log.py`)."""

    __slots__ = ("_guard", "held_ms", "sessions", "wait_ms")

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self.wait_ms = 0.0
        self.held_ms = 0.0
        self.sessions = 0

    def add(self, wait_ms: float, held_ms: float) -> None:
        with self._guard:  # a request's work may run on several threads
            self.wait_ms += wait_ms
            self.held_ms += held_ms
            self.sessions += 1


# The lock's times of the request whose work runs in this context (`timing_the_lock`).
_LOCK_TIMES: ContextVar[LockTimes | None] = ContextVar("mendari_db_lock_times", default=None)


@contextmanager
def timing_the_lock() -> Iterator[LockTimes]:
    """What the work run in the block waits for and holds of the chain's lock (`LockTimes`),
    seen by every thread it runs on: the server's, around each request."""
    record = LockTimes()
    token = _LOCK_TIMES.set(record)
    try:
        yield record
    finally:
        _LOCK_TIMES.reset(token)


def _lock_timed(kind: str, wait_s: float, held_s: float | None) -> None:
    """An exclusive session waited `wait_s` for the chain's lock and held it `held_s` (None: a
    hold not known, or none, `LockTimes`): the request's record (`timing_the_lock`) says both,
    and the histogram (`mendari.db.lock_held_ms`) a hold that is known."""
    wait_ms = max(0.0, wait_s * 1000)
    held_ms = None if held_s is None else max(0.0, held_s * 1000)
    record = _LOCK_TIMES.get()
    if record is not None:
        record.add(wait_ms, 0.0 if held_ms is None else held_ms)
    if held_ms is not None:
        lock_held(kind, held_ms)


# A piece of work tried again after the store refused it as busy (`retried`) waits up to twice
# RETRY_FIRST_S after its first refusal (0.1 s), then up to twice as long after each refusal
# after that, RETRY_LONGEST_S at most.
RETRY_FIRST_S = 0.05
RETRY_LONGEST_S = 1.0
_T = TypeVar("_T")


def _no_sooner(instant: Callable[[], float] | None, seconds: float) -> Callable[[], float] | None:
    """`instant`, but `seconds` from now at the soonest (None stays None: no instant)."""
    if instant is None:
        return None
    least = clock.monotonic() + seconds
    return lambda: max(instant(), least)


def retried(
    work: Callable[[], _T],
    *,
    until: float | Callable[[], float] | None,
    first_s: float = 0.0,
) -> _T:
    """`work`, tried again while the store refuses it as busy (`StoreBusy`) and there is time
    before `until` (an instant of `time.monotonic`, or a function that says it, read again before
    each try: a stop that comes meanwhile moves it; None: once). Every wait of a try ends by the
    instant too (`within`: the pool's check of a connection, half a second at least, excepted),
    each its own bound at most, so the last try ends with it; the first
    is given `first_s` at least, so that work that reaches its first try at or past the instant
    is still tried once. Each wait between two tries is drawn at random up to a ceiling that
    doubles after each refusal (from twice `RETRY_FIRST_S` to `RETRY_LONGEST_S`), so that work
    refused together does not come back together. Each try is a transaction of its own, rolled back
    when refused, so a try after a refusal starts again from nothing. The last refusal is
    raised as it came."""
    instant = until if until is None or callable(until) else (lambda: until)
    # The ceiling of the next wait, doubled at each refusal up to RETRY_LONGEST_S: doubled, not
    # worked out from a count of refusals, as `2.0 ** count` overflows past 1,023 of them.
    ceiling = RETRY_FIRST_S
    tried = False
    while True:
        ends = instant if tried or not first_s else _no_sooner(instant, first_s)
        try:
            with within(ends):
                return work()
        except StoreBusy:
            tried = True
            ceiling = min(RETRY_LONGEST_S, ceiling * 2)
            wait = ids.jitter(ceiling)
            if instant is None or clock.monotonic() + wait >= instant():
                raise
            clock.sleep(wait)


# How long a read a request makes to answer, once its work was kept, is tried again while the
# store is busy (`read_back`): the lock's bound twice, by default.
READ_BACK_S = 10.0
# What the first try of the last steps of kept work is given at the least, however little is left
# of its instant (ADR-0029): a decision's record and the write of what an unrecorded one used
# (`core/decision.py` `RECORD_FIRST_S`), an evaluation's report, and the read that answers kept
# work (`read_back`). A stop's drain that ended moments before leaves a wait a millisecond, so
# work cut at the drain's end still reaches these steps in the six seconds `mendari serve` waits
# past the drain (`cli.DRAIN_MARGIN_S`): two such steps, each 2 s and the pool's check of a
# connection half a second more at worst (`CHECK_FLOOR_S`), 5 s, and a second to answer.
FIRST_TRY_S = 2.0


@contextmanager
def last_step(seconds: float = FIRST_TRY_S) -> Iterator[None]:
    """The waits of the sessions opened in the block, for a last step of work a stop cut (a
    claim given back, so that another instance takes the work at once): what is left of the
    drain, `seconds` at the least, so that a step that begins as the drain ends still runs in the
    six seconds `mendari serve` waits past it, where it would be given a millisecond. While the
    process serves, each wait keeps its own bound, as outside the block."""
    stops = stops_at()
    if stops is None:
        yield
        return
    with within(max(stops, clock.monotonic() + seconds)):
        yield


def read_back(read: Callable[[], _T]) -> _T:
    """A read a request makes to answer once its work was kept (ADR-0029): tried again while the
    store is busy, `READ_BACK_S` at most (a process's stop, when that comes first), each of its
    waits ending by then too (`retried`), so that a store busy for a moment after the commit
    does not leave kept work unanswered. Its first try is given `FIRST_TRY_S` at least, as the
    record it answers was: past a stop's drain, a decision recorded in the last seconds is still
    answered (FHIR `$decide` reads its Provenance back). Still busy, it raises, and the
    request's answer says that part of its work was done (`server/errors.py` `answered`)."""
    until = clock.monotonic() + READ_BACK_S

    def instant() -> float:
        stops = stops_at()
        return until if stops is None else min(until, stops)

    return retried(read, until=instant, first_s=FIRST_TRY_S)


def _roll_back(connection: Any) -> None:
    """Roll a Postgres connection's transaction back, if it is still there, waiting the client's
    margin at most (`_WATCHDOG`): a connection the server ended (an idle transaction past its
    bound), or one that stopped answering, is discarded by its pool."""
    import psycopg

    if connection.closed:
        return
    with suppress(psycopg.Error), _watched(connection, CLIENT_MARGIN_S):
        connection.rollback()  # gone meanwhile: the pool sees it is broken and replaces it


# What a wait on the database is given on the client beyond its bound on the server: whenever the
# server answers, its own bound ends the wait first (its error comes back in a round trip), so
# this is reached only when it does not answer at all. It is also how long a rollback may wait,
# and the pool's check of a connection at most (which ends with the wait for the connection).
CLIENT_MARGIN_S = 5.0


class _Armed:
    """One blocking call on a connection, and the instant past which it is ended."""

    __slots__ = ("connection", "fired", "until")

    def __init__(self, connection: Any, until: float):
        self.connection = connection
        self.until = until
        self.fired = False


class _Watchdog:
    """Ends a wait on the database that the database's own bounds cannot end (ADR-0029): a
    server, or a pooler, that stops answering with its connection open (frozen, paused, stuck)
    sends none of the errors its bounds would, and its kernel still acknowledges what is sent,
    so neither TCP's keepalives nor its user timeout end the wait (`TCP_OPTIONS`: those end one
    on a peer that is gone). Each blocking call on a connection (a statement, `BEGIN`, `COMMIT`,
    a rollback) is armed with its bound and the client's margin (`CLIENT_MARGIN_S`), and the
    pool's check of a connection until the wait for it ends (`_checked`); one that outlives
    them has its connection's socket shut down, so the
    read or write blocked on it fails at once, the work is refused as busy (`StoreBusy`, where
    nothing could have committed), and the pool discards the connection. A `COMMIT` cut so is
    raised as the driver raised it, whether it committed being unknown, but a decision's
    record's: its write and `COMMIT`, one round trip, are looked up by the transaction's id
    (`PostgresSession.commit_with`, ADR-0033), and answered as recorded, refused as busy, or,
    not to be told, raised as the driver raised it. One thread for the process, asleep until
    the soonest instant armed; arming costs no round trip."""

    def __init__(self) -> None:
        self._reset()

    def _reset(self) -> None:
        self._lock = threading.Condition(threading.Lock())
        self._armed: dict[int, _Armed] = {}
        self._wakes = math.inf  # when the thread wakes next
        self._thread: threading.Thread | None = None

    def arm(self, connection: Any, seconds: float) -> _Armed:
        armed = _Armed(connection, time.monotonic() + seconds)
        with self._lock:
            self._armed[id(armed)] = armed
            if armed.until < self._wakes:
                self._wakes = armed.until
                if self._thread is None:
                    self._thread = threading.Thread(
                        target=self._run, name="mendari-db-watchdog", daemon=True
                    )
                    self._thread.start()
                else:
                    self._lock.notify()
        return armed

    def disarm(self, armed: _Armed) -> bool:
        """Whether the call was ended (its connection's socket shut down) before it returned."""
        with self._lock:
            self._armed.pop(id(armed), None)
        return armed.fired

    def _run(self) -> None:
        with self._lock:
            while True:
                now = time.monotonic()
                wakes = math.inf
                for key, armed in list(self._armed.items()):
                    if armed.until > now:
                        wakes = min(wakes, armed.until)
                        continue
                    del self._armed[key]
                    armed.fired = True
                    _shut(armed.connection)
                self._wakes = wakes
                self._lock.wait(None if wakes == math.inf else wakes - now)


def _shut(connection: Any) -> None:
    """Shut a connection's socket down from another thread: what is blocked reading or writing
    on it ends at once, with the driver's error. Never raises: a connection closed meanwhile
    has nothing left to end."""
    try:
        held = socket.socket(fileno=os.dup(connection.pgconn.socket))
    except Exception:  # closed or broken meanwhile, or no descriptor left to duplicate
        return
    try:
        held.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # already shut, or reset by the peer
    finally:
        held.close()  # the duplicate only: the driver closes its own


_WATCHDOG = _Watchdog()
if hasattr(os, "register_at_fork"):  # POSIX: a child has no thread of its parent's
    os.register_at_fork(after_in_child=_WATCHDOG._reset)


@contextmanager
def _watched(connection: Any, seconds: float | None) -> Iterator[None]:
    """The blocking calls made on `connection` in the block, ended once `seconds` have passed
    (None or 0: no bound), raising the driver's own error then."""
    if not seconds:
        yield
        return
    armed = _WATCHDOG.arm(connection, seconds)
    try:
        yield
    finally:
        _WATCHDOG.disarm(armed)


# When the wait for a pooled connection ends (`_handed_within`): the pool's check of the
# connection it hands out ends by then too (`_checked`).
_HANDED_BY: ContextVar[float | None] = ContextVar("mendari_db_handed_by", default=None)


@contextmanager
def _handed_within(seconds: float) -> Iterator[None]:
    """The connection taken from a pool in the block is handed out within `seconds`, its
    check included (`_checked`)."""
    token = _HANDED_BY.set(clock.monotonic() + seconds)
    try:
        yield
    finally:
        _HANDED_BY.reset(token)


# The least time the pool's check of a connection is given when the wait for the connection ends
# sooner (a try begun close to its instant, `within`): one round trip to a database that
# answers, with room to spare. A check cut sooner shuts the socket of a connection whose server
# is fine but farther away than what was left, and the pool replaces it, at the moments the
# store is already busy (measured: a database 5 ms away, reads begun 3 ms before their instant,
# lost a connection every second read). A server that stopped answering is still given up
# within it.
CHECK_FLOOR_S = 0.5
# The room a first try of a wait takes at worst: `FIRST_TRY_S`, and the pool's check of a
# connection half a second more (`CHECK_FLOOR_S`). What work bounded by a time of its own keeps for
# each wait it must still make (a job's slice: its last steps, and the first waits of a case it
# begins, `evals/store_jobs.py`; a quota's alert posted from it, `server/app.py`).
WAIT_ROOM_S = FIRST_TRY_S + CHECK_FLOOR_S


def _checked(connection: Any) -> None:
    """The pool's check of a connection it hands out: one round trip (an empty statement, as
    `ConnectionPool.check_connection`), ended on the client past the client's margin, or when
    the wait for the connection ends, if sooner (`_handed_within`), but never in less than
    `CHECK_FLOOR_S`: a connection whose server stopped answering is given up, the pool discards
    it and takes another, or a new one, within its own wait, which so ends at its bound (and the
    floor, for a try begun close to its instant), while one that answers is never cut."""
    import psycopg

    ends = _HANDED_BY.get()
    seconds = (
        CLIENT_MARGIN_S
        if ends is None
        else min(CLIENT_MARGIN_S, max(ends - clock.monotonic(), CHECK_FLOOR_S))
    )
    armed = _WATCHDOG.arm(connection, seconds)
    try:
        connection.execute("")
    except BaseException:
        _WATCHDOG.disarm(armed)
        raise
    if _WATCHDOG.disarm(armed):  # answered as its bound ran out: the connection is gone
        raise psycopg.OperationalError("the connection's server stopped answering")


def _client_s(server_s: float) -> float | None:
    """The client's bound on a wait whose bound on the server is `server_s` (0: off, and so is
    the client's)."""
    return server_s + CLIENT_MARGIN_S if server_s else None


def _opening_s(bounds: Bounds, *, long: bool, left: float | None) -> float | None:
    """The client's bound on the round trip that opens an exclusive session and carries its read
    (ADR-0033, point 3): the lock's wait and the read's statement, each the server's bound and
    each at most `left`, and the client's margin, so that the watchdog never cuts a round trip
    the server is still entitled to finish."""
    return _client_s(_at_most(bounds.lock_s, left) + bounds.statement(long=long, left=left))


# What an exclusive session's opening read returns beside its own columns on Postgres
# (ADR-0033): its transaction's id and backend, by which a cut commit is looked up
# (`PostgresBackend.outcome`), and the server's clock as the lock was granted and as the message
# that took it arrived (`statement_timestamp`, which Postgres stamps once for a message of
# several statements), in seconds: the lock's wait, measured there (`_lock_timed`).
_STAMPS = (
    "pg_current_xact_id()::text AS xid, pg_backend_pid() AS pid, "
    "extract(epoch FROM clock_timestamp())::float8 AS granted, "
    "extract(epoch FROM statement_timestamp())::float8 AS arrived"
)
# A converted session's opening (ADR-0038, point 1), statement by statement, in one pipeline
# (`_opening_statements`): the server's clock as the lock is asked for (`arrived`: its own
# statement, before the lock's, since each statement of a pipeline has its own
# `statement_timestamp`), then, once granted, the transaction's id and backend and the clock
# again (`granted`), and, after the reads, once more (`read`): the reads' time under the hold.
_ARRIVED = "SELECT extract(epoch FROM clock_timestamp())::float8 AS arrived"
_GRANTED = (
    "SELECT pg_current_xact_id()::text AS xid, pg_backend_pid() AS pid, "
    "extract(epoch FROM clock_timestamp())::float8 AS granted"
)
_READ = "SELECT extract(epoch FROM clock_timestamp())::float8 AS read"


def _alone_keys(lock_key: int, name: str) -> tuple[int, int]:
    """The two keys of the advisory lock an unchained session takes to be alone with `name`
    (`Backend.unchained`'s `alone`): 32-bit integers from the SHA-256 of the store's lock key
    and the name, so that two stores sharing a database never share one. Postgres keeps the
    two-key locks apart from the one-key lock of the chain (`pg_advisory_xact_lock(bigint)`),
    whatever their values."""
    digest = hashlib.sha256(f"{int(lock_key)}:{name}".encode()).digest()
    return (
        int.from_bytes(digest[:4], "big", signed=True),
        int.from_bytes(digest[4:8], "big", signed=True),
    )


# The two logs have separate locks. Only the choice of permanent identity,
# first signature and key introductions need exclusion across both stores.
LOG_IDENTITY_LOCK = _alone_keys(0, "mendari.log.identities")
# Postgres advisory locks are database-wide. Use the active schema's OID
# to keep each engine and registry pair together without coupling separate
# deployments. Both setup and signing use the very same transaction lock.
TRY_LOG_IDENTITY = (
    "pg_try_advisory_xact_lock(?::int, "
    "(?::int # quote_ident(current_schema())::regnamespace::oid::int))"
)


def _opening_statements(
    begin: str, head: str, reads: Sequence[Read]
) -> list[tuple[str, str, tuple[Any, ...]]]:
    """What a converted session's opening sends on Postgres, in order, each `(role, sql,
    parameters)`: `begin`'s statements one by one (`Bounds.begin` with the lock: `BEGIN` and its
    bounds, as a pipeline takes one statement a message), `arrived`, the lock (`begin`'s last),
    `granted`, the chain's `head` (`head_read`; none for an unchained session, which takes no
    lock of the chain's), each read (`read`, or `locked` for one that locks its rows: `NOWAIT`
    where the chain's `head` is read under its lock, else waited for the lock's bound), then
    `read`'s stamp (`read_at`). An unchained session's `lock` is the advisory lock of a name
    it is alone with (`Backend.unchained`'s `alone`), never the chain's."""
    parts = begin.split("; ")
    locks = [part for part in parts if part.startswith("SELECT pg_advisory_xact_lock(")]
    statements = [("begin", part, ()) for part in parts if part not in locks]
    statements += [
        ("arrived", _ARRIVED, ()),
        *(("lock", part, ()) for part in locks),
        ("granted", _GRANTED, ()),
        *((("head", head, ()),) if head else ()),
    ]
    statements += [
        (
            "locked" if read.lock else "read",
            read.statement("postgres", nowait=bool(head)),
            read.params,
        )
        for read in reads
    ]
    statements.append(("read_at", _READ, ()))
    return statements


def _pipelined(
    connection: Any,
    statements: Sequence[tuple[str, str, tuple[Any, ...]]],
    client_s: float | None,
    stamps: dict[str, Any] | None = None,
) -> list[list[dict[str, Any]]]:
    """Send `statements` (`_opening_statements`) in one pipeline with one Sync, one round trip,
    ended on the client past `client_s` (`StoreBusy("statement")`), and return each one's rows.
    A refusal aborts the rest of the pipeline and leaves the transaction aborted until the
    session's block rolls it back; a lock refused by a read that locks its rows (`locked`, the
    statement that failed: the first one not answered) is a row another transaction holds
    (`NOWAIT`): `StoreBusy("row")`, the chain's lock granted before it, whose stamps (`arrived`,
    `granted`) are put in `stamps`. Any other lock refused (a table a migration holds, waited
    for the lock's bound) is the driver's error, which the session's block raises as
    `StoreBusy("lock")`."""
    import psycopg

    cursors: list[Any] = []
    armed = None if client_s is None else _WATCHDOG.arm(connection, client_s)
    try:
        with connection.pipeline():
            utility: Any = None
            for role, sql, params in statements:
                if role in ("begin", "read_commit"):
                    # Utility statements take no parameters and return no rows;
                    # reuse one cursor to avoid per-statement Cursor churn.
                    if utility is None:
                        utility = connection.cursor()
                    utility.execute(sql)
                    cursors.append(None)
                else:
                    cursor = connection.cursor()
                    cursor.execute(_pg_sql(sql, bool(params)), params or None)
                    cursors.append(cursor)
        rows = [list(cursor.fetchall()) if cursor is not None else [] for cursor in cursors]
        if armed is not None and statements and statements[-1][0] == "read_commit":
            # Sync can finish while the client deadline fires. This read
            # is safe to repeat, but its late result cannot be returned.
            fired = _WATCHDOG.disarm(armed)
            armed = None
            if fired:
                raise StoreBusy("statement")
        return rows
    except psycopg.Error as error:
        if armed is not None and _WATCHDOG.disarm(armed):
            raise StoreBusy("statement") from None  # the server stopped answering
        armed = None
        failed = next(
            (
                n
                for n, cursor in enumerate(cursors)
                if cursor is not None and cursor.pgresult is None
            ),
            len(cursors),
        )
        if (
            isinstance(error, psycopg.errors.LockNotAvailable)
            and failed < len(statements)
            and statements[failed][0] == "locked"
        ):
            if stamps is not None:
                for (role, _, _), cursor in zip(statements[:failed], cursors, strict=False):
                    if role in ("arrived", "granted") and cursor.description:
                        stamps.update(cursor.fetchall()[0])
            raise StoreBusy("row") from None
        raise
    finally:
        if armed is not None:
            _WATCHDOG.disarm(armed)


# A pipeline cannot select from a table which may not yet exist. Only read ordinary
# metadata tables with the two text columns in the current schema. Return bounded hex
# so even a value that XML cannot represent is refused like a direct read. When the
# requested store does not exist, also read its peer before allowing first creation.
_SCHEMA_MARK = """
SELECT c.relname, CASE WHEN c.relkind = 'r' AND NOT c.relrowsecurity AND
    (SELECT count(*) FROM pg_catalog.pg_attribute a
     WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
       AND a.atttypid = 'text'::regtype AND a.attgenerated = ''
       AND a.attname IN ('value', CASE WHEN c.relname = 'settings' THEN 'name' ELSE 'key' END)
    ) = 2 THEN query_to_xml(
        format('SELECT %1$I AS k, CASE WHEN octet_length(value) <= 64 THEN '
               'encode(convert_to(value, ''UTF8''), ''hex'') ELSE '''' END AS v '
               'FROM ONLY %2$I.%3$I WHERE %1$I IN (''schema'', ''layout'') LIMIT 3',
               CASE WHEN c.relname = 'settings' THEN 'name' ELSE 'key' END,
               current_schema(), c.relname), false, false, '')::text END AS marked
FROM pg_catalog.pg_class c CROSS JOIN (SELECT ?::text[] AS tables) AS requested
WHERE c.relnamespace = quote_ident(current_schema())::regnamespace
    AND c.relname IN ('settings', 'hub_meta')
    AND (c.relname = ANY(requested.tables) OR NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_class s WHERE s.relnamespace = c.relnamespace
        AND s.relname = ANY(requested.tables) AND s.relkind = 'r'))
"""


def _public_value(found: str | None) -> str | None:
    """Read one peer identity value. Missing tables or empty results yield None."""
    if found is None:
        return None
    try:
        value = ElementTree.fromstring(found).find("row/value")
    except ElementTree.ParseError:
        raise MendariError("the peer log metadata is malformed") from None
    return None if value is None else value.text or ""


def _postgres_schema(
    objects: list[dict[str, Any]], rows: list[dict[str, Any]], initial: Initial | None = None
) -> SchemaRead:
    metadata = {}
    for row in rows:
        if row["marked"] is not None:
            metadata[row["relname"]] = {
                item.findtext("k", ""): bytes.fromhex(item.findtext("v", "")).decode()
                for item in ElementTree.fromstring(row["marked"]).findall("row")
            }
    return SchemaRead(census("postgres", objects), metadata, initial)


def _schema_opening(
    connection: Any,
    opening: str,
    baseline: Baseline,
    waits: float,
    reads_s: float,
    stage: list[str],
    *,
    migrate: bool,
) -> SchemaRead:
    """An open's opening on Postgres: `opening`'s statements one by one (`Bounds.opening`:
    `BEGIN`, the schema's lock and the bounds), then the full catalog
    (`POSTGRES_CATALOG`) and metadata (`_SCHEMA_MARK`), in one pipeline
    with one Sync, one round trip. So the open of a current schema runs no statement under the
    lock: it reads, judges in Python (`check_baseline`) and commits (notes/plans/e3-completion.md,
    batch 7). No read can fail for a table that is not there, so an empty database's open, and
    every one of a cold start's racing opens, is one round trip too, and the lock is held from
    the reads to the commit.

    The round trip is ended on the client past the lock's wait (`waits`), the reads' bound
    (`reads_s`) and the margin (`StoreBusy("statement")`). Where either bound is off (0), so is
    the client's on that round trip, so the opening and the reads are sent apart, each ended on
    the client past its own (`_client_s`). `stage` is the outer open's: "schema" once the lock
    is granted, so that a wait for the lock that runs out is the schema lock's and any other the
    open's."""
    import psycopg

    Statements = list[tuple[str, tuple[Any, ...] | None]]
    parts: Statements = [(part, None) for part in opening.split("; ")]
    locked = max(n for n, (part, _) in enumerate(parts) if part.startswith("SELECT pg_advisory"))
    mark_sql = _pg_sql(_SCHEMA_MARK, True)
    mark_params: tuple[Any, ...] = ([baseline.table],)
    if baseline.initial_reads:
        # The peer's identity may be committed independently. Acquire the
        # common lock before taking the mark statement's READ COMMITTED
        # snapshot. A current or unmigrated store can open without the lock.
        parts[locked] = (
            parts[locked][0]
            + ", set_config('mendari.identity_lock', CASE WHEN "
            + _pg_sql(TRY_LOG_IDENTITY, True)
            + " THEN 'on' ELSE 'off' END, true)",
            LOG_IDENTITY_LOCK,
        )
        # Read the peer only on creation or a requested migration. A store
        # that does not exist has no row in prior. Keep both marks for the
        # catalog check, even when initial evidence is absent. The queries
        # and relation names come from the application's fixed baseline.
        mark_sql = (
            "WITH prior AS MATERIALIZED (" + mark_sql + "), own AS ("
            "SELECT (SELECT (xpath('/table/row[k=\"schema\"]/v/text()', marked::xml))[1]::text "
            "FROM prior WHERE relname = %s) AS writer), evidence AS MATERIALIZED ("
            "SELECT current_setting('mendari.identity_lock') AS identity_held, "
            "ARRAY(SELECT CASE WHEN to_regclass(relation) IS NOT NULL "
            "THEN query_to_xml(statement, false, false, '')::text END "
            "FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY AS extra(relation, statement, n) "
            "WHERE writer IS NULL OR (%s::boolean AND writer <> %s) ORDER BY n) AS initial "
            "FROM own) SELECT prior.relname, prior.marked, evidence.* "
            "FROM evidence LEFT JOIN prior ON true"
        )
        tables, queries = zip(*baseline.initial_reads, strict=True)
        mark_params += (
            baseline.table,
            list(tables),
            list(queries),
            migrate,
            baseline.mark.encode().hex(),
        )
    reads: Statements = [(POSTGRES_CATALOG, None), (mark_sql, mark_params)]
    trips: list[tuple[Statements, float | None]] = (
        [(parts + reads, _client_s(waits + reads_s))]
        if waits and reads_s
        else [(parts, _client_s(waits)), (reads, _client_s(reads_s))]
    )
    cursors: list[Any] = []
    for statements, client_s in trips:
        armed = None if client_s is None else _WATCHDOG.arm(connection, client_s)
        try:
            with connection.pipeline():
                for sql, params in statements:
                    cursor = connection.cursor()
                    cursor.execute(sql, params)
                    cursors.append(cursor)
        except psycopg.Error:
            if armed is not None and _WATCHDOG.disarm(armed):
                raise StoreBusy("statement") from None  # the server stopped answering
            failed = next(
                (n for n, cursor in enumerate(cursors) if cursor.pgresult is None), len(cursors)
            )
            if failed > locked:
                stage[0] = "schema"
            raise
        except BaseException:
            if armed is not None:
                _WATCHDOG.disarm(armed)
            raise
        if armed is not None and _WATCHDOG.disarm(armed):
            # Answered as its bound ran out: the connection is gone, and its transaction with it.
            raise StoreBusy("statement")
        stage[0] = "schema"
    metadata = cursors[-1].fetchall()
    initial = None
    if metadata and metadata[0].get("initial"):
        if metadata[0]["identity_held"] != "on":
            raise StoreBusy("lock", "another process is establishing a log identity")
        initial = tuple(_public_value(value) for value in metadata[0]["initial"])
    return _postgres_schema(cursors[-2].fetchall(), metadata, initial)


# What a write sent with `COMMIT` returns beside its own columns (`PostgresSession.commit_with`):
# the server's time at its end, in seconds: the lock's hold, measured there.
_ENDED = "extract(epoch FROM clock_timestamp())::float8 AS ended"


def _written_with(writes: Writes, returning: str) -> tuple[str, list[Any]]:
    """One data-modifying `WITH` of `writes` (`PostgresSession.commit_with`), each a query of
    it that returns one column (the last write `returning`, where given), a write conditioned on
    the guard `WHERE` the guard wrote its count, one on a refusal `WHERE` its predicate holds;
    and its parameters, in the order its marks take them. Its main query reads how many rows
    each wrote (`w<n>_count`), the last write's first, then the others in their order, which
    Postgres so runs in that order (the order it ran them in when the last insert was the main
    statement and nothing read the others: what `tests/test_record_write.py` measured, and its
    planted fault PF-8 relies on), in a query of its own (`OFFSET 0`: never folded into the one
    around it); then holds them (`checked`, `_checked_sql`), and only then reads the server's
    time (`ended`): the write's end once every write has run, so that the lock's hold leaves
    none of them out. With `returning`, the last write's rows, each beside the counts (`done.*`:
    a column of a query in `FROM` that nothing reads is never computed, and with it unread, the
    writes it counts would run after `ended`), joined to them so that a last write of no row
    still has its counts read and held."""
    items = writes.writes
    last = len(items) - 1
    guard = writes.guard
    named: list[str] = []
    params: list[Any] = []
    for n, write in enumerate(items):
        condition = ""
        if write.when == GUARD and guard is not None:
            condition = f"(SELECT count(*) FROM w{guard}) = {items[guard].count}"
        elif isinstance(write.when, Refusal):
            condition = write.when.sql
        returned = returning if n == last and returning else "1"
        query = f"w{n} AS ({write.statement('postgres', condition)} RETURNING {returned})"
        if n == guard and any(items[m].when == GUARD for m in range(n)):
            # Named before the writes it conditions, which read its count (a query names only
            # what is named before it): a guard that is the list's last write, whose rows it
            # returns (a reservation taken over, ADR-0037). Its place in the text orders nothing.
            named.insert(0, query)
            params = writes.params_of(n) + params
            continue
        named.append(query)
        params += writes.params_of(n)
    counts = ", ".join(f"(SELECT count(*) FROM w{n}) AS w{n}_count" for n in (last, *range(last)))
    done = (
        f"SELECT c.*, {_checked_sql(writes)} AS checked, {_ENDED} "
        f"FROM (SELECT {counts} OFFSET 0) AS c"
    )
    if returning:
        return (
            f"WITH {', '.join(named)} SELECT w{last}.*, done.* FROM ({done}) AS done "
            f"LEFT JOIN w{last} ON TRUE",
            params,
        )
    return f"WITH {', '.join(named)} {done}", params


# How long a cut write's look-up waits for the backend it ends (`pg_terminate_backend`), in
# milliseconds: past it, what became of the write is not to be told (ADR-0033, point 3).
TERMINATE_WAIT_MS = 2000
# The kinds of a driver's error that say no answer of the server was read: a connection lost or
# refused (class 08), or its server or backend ended by an operator (57P01 to 57P03). With none
# (`sqlstate` None) the client itself lost the connection, or found it closed (psycopg's "the
# connection is closed", an `OperationalError` too).
_UNANSWERED = ("08", "57P01", "57P02", "57P03")


def _unanswered(error: BaseException) -> bool:
    """Whether a driver's error leaves a round trip's outcome unknown: no answer of the server's
    was read, as when the watchdog shut its socket. Only an operational error can say so: never
    an error of the client's own before it sent anything (a value it cannot adapt), nor a
    pipeline aborted by an earlier statement's refusal, which the server answered (psycopg gives
    it no SQLSTATE). A connection found closed is one with no SQLSTATE: `commit_with` asks
    whether its connection is closed before it sends anything, so that a write that never left
    is refused as busy, with nothing to look up."""
    import psycopg

    if not isinstance(error, psycopg.OperationalError):
        return False
    if isinstance(error, psycopg.errors.PipelineAborted):
        return False
    state = getattr(error, "sqlstate", None)
    return state is None or str(state).startswith(_UNANSWERED)


@dataclass(frozen=True)
class Baseline:
    """How a store's schema is marked and recognised (`connect`): the row `SCHEMA_ROW` of
    `table` (its key column `key`, its `value` column) holds `<name>/<version>`, written in the
    transaction that makes the schema. `anchor` is the table every schema of the store has, its
    chain, which the fence is on: there without the mark, the store was made by a pre-release
    Mendari. `missing` is the refusal of a read-only open of a database that does not hold the
    store at all."""

    name: str
    version: int
    anchor: str
    table: str
    key: str
    missing: str
    # Optional bounded, single-value reads needed only on the first open or an
    # upgrade. Each names its table and a fixed query supplied by that store.
    # Postgres includes them in the opening round trip alongside the mark.
    initial_reads: tuple[tuple[str, str], ...] = ()

    @property
    def mark(self) -> str:
        return f"{self.name}/{self.version}"


@dataclass(frozen=True)
class SchemaRead:
    """The actual catalog and the marks read with it, before any DDL."""

    objects: Mapping[str, str]
    metadata: Mapping[str, Mapping[str, str]]
    initial: Initial | None = None

    @property
    def relations(self) -> frozenset[str]:
        return frozenset(
            key.rsplit(".", 1)[-1].removeprefix("table ")
            for key in self.objects
            if key.startswith(("table ", "index "))
        )


def _read_schema(db: Session, baselines: Sequence[Baseline]) -> SchemaRead:
    tables = [baseline.table for baseline in baselines]
    if db.kind == "postgres":
        return _postgres_schema(db.all(POSTGRES_CATALOG), db.all(_SCHEMA_MARK, (tables,)))
    objects = census(db.kind, db.all(SQLITE_CATALOG))
    metadata: dict[str, dict[str, str]] = {}
    for table, key in (("settings", "name"), ("hub_meta", "key")):
        if table not in tables and any(f"table {own}" in objects for own in tables):
            continue
        if f"table {table}" not in objects or not {key, "value"} <= db.columns(table):
            continue
        with db.text_as_found():
            rows = db.all(
                f"SELECT {key} AS k, CASE WHEN length(CAST(value AS BLOB)) <= 64 "
                f"THEN value ELSE '' END AS v FROM main.{table} "
                f"WHERE {key} IN ('schema', 'layout') LIMIT 3"
            )
        metadata[table] = {row["k"]: str(row["v"]) for row in rows}
    return SchemaRead(objects, metadata)


def _checked_layout(
    backend: str, baseline: Baseline, read: SchemaRead, *, paired_inventory: bool = False
) -> layout.Manifest | None:
    """Verify the writer mark first, then only the corresponding physical layout."""
    metadata = read.metadata.get(baseline.table, {})
    marked = metadata.get(SCHEMA_ROW)
    if marked is None:
        if f"table {baseline.table}" in read.objects and baseline.table not in read.metadata:
            raise layout.LayoutError(
                f"{baseline.name} layout has a changed {baseline.table} table."
            )
        if f"table {baseline.anchor}" in read.objects:
            raise MendariError(PRE_RELEASE)
        table, store = (
            ("hub_meta", "mendari-registry")
            if baseline.table == "settings"
            else ("settings", "mendari-engine")
        )
        peer = read.metadata.get(table, {})
        stamp = peer.get(SCHEMA_ROW)
        layout.check_absent(backend, baseline.mark, read.objects, peer_marked=stamp is not None)
        if stamp is not None and not paired_inventory:
            # No objects of the requested store are present. All remaining
            # objects must therefore belong to this exact installed peer.
            if stamp.partition("/")[0] != store or (backend, stamp, 0) not in layout.manifests():
                raise layout.LayoutError(f"{store} layout has an unrecognized peer mark.")
            layout.recognize(backend, stamp, peer.get("layout"), read.objects)
        return None
    name, _, version = marked.partition("/")
    if name != baseline.name or not _VERSION.fullmatch(version):
        raise MendariError(
            f"This database's {baseline.name} schema is marked with something no Mendari "
            "writes: give the server its own database (docs/operations/incident-runbook.md, "
            "'Starting over')."
        )
    if int(version) > baseline.version:
        raise MendariError(
            f"This database was made by a newer Mendari (schema {marked}; this release reads "
            f"{baseline.mark}): run that release or a later one on it."
        )
    return layout.recognize(backend, marked, metadata.get("layout"), read.objects)


def _verified_baseline(
    db: Session, baseline: Baseline, read: SchemaRead | None = None
) -> layout.Manifest | None:
    """Retain the exact catalog established in the opening snapshot or schema lock."""
    return _checked_layout(db.kind, baseline, read or _read_schema(db, [baseline]))


def check_baseline(db: Session, baseline: Baseline, read: SchemaRead | None = None) -> int | None:
    """The verified writer version, or None if this database holds no such store."""
    manifest = _verified_baseline(db, baseline, read)
    return manifest.version if manifest is not None else None


def _mark(db: Session, baseline: Baseline, found: int | None) -> None:
    """Mark a schema made (`found` None) or migrated in this session as the baseline's
    (`check_baseline` reads it)."""
    if found is None:
        db.all(
            f"INSERT INTO {baseline.table} ({baseline.key}, value) VALUES (?, ?)",
            (SCHEMA_ROW, baseline.mark),
        )
    else:
        db.all(
            f"UPDATE {baseline.table} SET value = ? WHERE {baseline.key} = ?",
            (baseline.mark, SCHEMA_ROW),
        )


def fence_name(baseline: Baseline) -> str:
    """The name of the rule that refuses another release's writer on the store's chain."""
    return f"{baseline.anchor}_writer"


def fenced_message(baseline: Baseline) -> str:
    """What the rule says when it refuses a row: the operator reads it in the refused engine's
    error. No `%`, `'` or `?` (it is written into the trigger's own text)."""
    return (
        f"this database was migrated to {baseline.mark}: stop this engine and run the release "
        "that writes that mark"
    )


def _fence_statements(kind: str, baseline: Baseline) -> list[str]:
    """The DDL statements for the rule on the store's chain at the baseline's version, in place
    of any before it: a new row names that writer, or the database refuses it, with
    `fenced_message` and nothing of the row, and nothing of its transaction is kept. A trigger
    before insert on both databases: it reads the new row only, never one already there."""
    table, name, version = baseline.anchor, fence_name(baseline), baseline.version
    said = fenced_message(baseline)
    if kind == "sqlite":
        return [
            f"DROP TRIGGER IF EXISTS {name};",
            f"CREATE TRIGGER {name} BEFORE INSERT ON {table} FOR EACH ROW "
            f"WHEN NEW.writer IS NOT {version} BEGIN SELECT RAISE(ROLLBACK, '{said}'); END;",
        ]
    return [
        f"CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $fence$ "
        f"BEGIN IF NEW.writer IS DISTINCT FROM {version} THEN RAISE EXCEPTION '{said}' "
        f"USING ERRCODE = 'check_violation', TABLE = '{table}', CONSTRAINT = '{name}'; "
        f"END IF; RETURN NEW; END $fence$;",
        f" DROP TRIGGER IF EXISTS {name} ON {table};",
        f" CREATE TRIGGER {name} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {name}();",
    ]


def _fence(db: Session, kind: str, baseline: Baseline) -> None:
    """Install the fence on `db` statement by statement (for tests simulating a newer release;
    `_open_schema` runs `_fence_statements` through `run_ddl`, one round trip on Postgres)."""
    for statement in _fence_statements(kind, baseline):
        db.all(statement)


# The table a migration DDL statement locks (`migration_waited`): ALTER TABLE, trigger change,
# or index creation.
_LOCKED_TABLE = re.compile(
    r"\b(?:ALTER\s+TABLE|"
    r"(?:DROP\s+TRIGGER\s+(?:IF\s+EXISTS\s+)?\w+|"
    r"CREATE\s+TRIGGER\s+\w+\s+BEFORE\s+INSERT|"
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?\w+)\s+ON)\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)\b",
    re.IGNORECASE,
)


def _locked_table(sql: str) -> str | None:
    """The table a migration DDL statement was waiting to lock, if recognisable from `sql`."""
    found = _LOCKED_TABLE.search(sql)
    return None if found is None else found.group(1)


def migration_waited(baseline: Baseline, waited_s: float, table: str | None = None) -> str:
    """What a migration that gave up waiting `waited_s` for a table says (the lock's bound)."""
    held = table or baseline.anchor
    what = (
        f"{held}, the chain's (a verification or an export reading the chain holds it until "
        "it ends)"
        if held == baseline.anchor
        else f"{held} (a verification, an export or another long read holds it until it ends)"
    )
    return (
        f"The migration of {baseline.name} waited {waited_s:g} s for a table and "
        f"gave up, so nothing of {baseline.name} was changed: another transaction holds "
        f"{what}. Once it has ended, run the migration again "
        "(docs/operations/upgrades.md)."
    )


# What a statement of a store's schema makes: a table or an index, by name (`_missing`).
_MADE = re.compile(
    r"\s*CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX)\s+IF\s+NOT\s+EXISTS\s+(\w+)", re.IGNORECASE
)


def _missing(statements: Sequence[str], read: SchemaRead) -> list[str]:
    """Only for a named migration from a verified earlier catalog. The opening read
    still identifies the existing tables and indexes after the store's migration hook:
    that hook may only add columns (tests/test_migrate.py)."""
    made = [_MADE.match(statement) for statement in statements]
    held = read.relations
    return [
        statement
        for statement, found in zip(statements, made, strict=True)
        if found is None or found.group(1) not in held
    ]


def refuse_dropped(kind: str, baseline: Baseline, manifest: layout.Manifest) -> None:
    """Refuse to migrate a store that holds what this release's mark does not: no migration
    drops an object, so marked, the store would match no catalog and no release could open it
    again. The migration (`_open_schema`), `mendari migrate --check` and the preflight say it
    alike, before any change."""
    target = layout.declared(kind, baseline.mark, None)
    kept = manifest.objects.keys() - target.objects.keys() if target is not None else ()
    if kept:
        raise layout.LayoutError(
            f"{manifest.writer} layout {manifest.revision} holds what {baseline.mark} does "
            f"not: {', '.join(sorted(kept)[:4])} ({len(kept)}). Nothing was migrated."
        )


def _open_schema(
    db: Session,
    kind: str,
    baseline: Baseline,
    statements: Sequence[str],
    run_ddl: Callable[[Sequence[str]], None],
    migration: Migration,
    *,
    migrate: bool,
    first_rows: FirstRows = lambda db, found, initial: (),
    bound_waits: Callable[[], None] = lambda: None,
    read: SchemaRead | None = None,
) -> tuple[int | None, WritesRefused | None, layout.Manifest | None]:
    """What a writable open does in the schema lock: read the mark, then make the schema (an
    empty database), migrate it (an older one, told to), or leave it as it is (an older one,
    not told to: the refusal every write will get). Returns the version found, the refusal
    and the catalog the store has after opening: the one verified, or the one just made.
    `bound_waits` runs before a migration's first statement: from there on, a wait for a table
    another transaction holds that runs out is the migration's (`migration_waited`). `read`:
    the mark and the catalog as the open's opening read them (Postgres, `_schema_opening`), so
    that a current schema, or an older one not told to migrate, runs no statement here.

    A verified current schema never runs DDL. Only a named migration from an exact
    historical catalog uses `_missing` to select the additions in the released upgrade."""
    read = read or _read_schema(db, [baseline])
    manifest = _verified_baseline(db, baseline, read)
    found = manifest.version if manifest is not None else None
    if manifest is not None and found == baseline.version:
        return found, None, manifest
    # What the store will have: None only for a mark no installed manifest names (a test's).
    target = layout.declared(kind, baseline.mark, None)
    initial = read.initial
    after = None
    if manifest is not None and found is not None:
        if not migrate:
            return found, NotMigrated(baseline.name, found, baseline.version), manifest
        refuse_dropped(kind, baseline, manifest)
        bound_waits()
        after = migration(db, found)
        statements = _missing(statements, read)
        if "layout" in read.metadata.get(baseline.table, {}):
            # It named a revision of the mark found. In the schema's script, so no statement more.
            statements.append(f" DELETE FROM {baseline.table} WHERE {baseline.key} = 'layout';")
    if after is not None:
        run_ddl(
            [
                *(sql + ";" for sql in after.add_columns),
                *statements,
                *_fence_statements(kind, baseline),
                *first_rows(db, found, initial),
            ]
        )
        after.finish(db)
    elif statements:
        run_ddl(statements)
    if after is None:
        run_ddl([*_fence_statements(kind, baseline), *first_rows(db, found, initial)])
    _mark(db, baseline, found)
    return found, None, target


def _statements(script: str) -> list[str]:
    """A DDL script as its statements, one by one (`sqlite3.complete_statement` decides where
    each ends, so a `;` in a literal or a trigger stays in it): SQLite's `executescript` would
    commit the schema lock's transaction before running it."""
    statements, pending = [], ""
    for piece in script.split(";"):
        pending += piece + ";"
        if sqlite3.complete_statement(pending):
            if pending.strip(" \t\r\n;"):
                statements.append(pending)
            pending = ""
    return statements


# What a write of a list may be conditioned on (`Insert.when`, `Update.when`, `Delete.when`,
# ADR-0038 point 2): the list's guard write (`GUARD`), or a refusal's predicate (`Refusal`).
GUARD: Literal["guard"] = "guard"
# The most parameters one list of writes sends (`Writes`): SQLite's limit of variables in one
# statement, the lower of the two databases' (Postgres takes 65,535), so that a list written on
# either is refused alike when it is built, never by one database alone.
MAX_WRITE_PARAMETERS = 32_766
# The chains: each list writes a chain's rows in one insert, its last (ADR-0033, point 2).
CHAIN_TABLES = frozenset({"audit_events", "hub_events"})
# A table's or a column's name, the code's own (a write's names are never a request's).
_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]*")
# A refusal's fact, as `ChainWriteRefused` and the statement's error name it.
_FACT = re.compile(r"[a-z][a-z_]{0,31}")
# A table a predicate reads: a name after FROM or JOIN that is not a function's.
_READ_TABLE = re.compile(r"\b(?:FROM|JOIN)\s+([A-Za-z_][A-Za-z0-9_]*)\b(?!\s*\()", re.IGNORECASE)
# A FROM that lists a second table after a comma (with or without an alias first), whose name
# `_READ_TABLE` would not see: a predicate joins its tables with JOIN, which it sees.
_COMMA_JOIN = re.compile(
    r"\bFROM\s+[A-Za-z_][A-Za-z0-9_]*(?:\s+(?:AS\s+)?[A-Za-z_][A-Za-z0-9_]*)?\s*,", re.IGNORECASE
)
# What follows an insert's values for a conflict that writes nothing.
_DOES_NOTHING = re.compile(r"\bDO\s+NOTHING\b", re.IGNORECASE)
# Or a conflict that takes the row over only where a predicate holds, else writes nothing (a
# key's row past its day, ADR-0037): `DO UPDATE ... WHERE`.
_TAKES_OVER_IF = re.compile(r"\bDO\s+UPDATE\b.*\bWHERE\b", re.IGNORECASE | re.DOTALL)


@dataclass(frozen=True)
class Refusal:
    """A predicate the writes conditioned on it need true (ADR-0038, point 2): `sql`, a boolean
    expression with a `?` for each of `params`, read in the write's own statement (on SQLite, once,
    before the list's first write). False, every write conditioned on it writes nothing, and the
    list is refused before `COMMIT` as `ChainWriteRefused(fact)`, nothing of it kept. `fact`
    names it (`stop`, `phi`, `epoch`, `head_time`), a lower-case word."""

    fact: str
    sql: str
    params: tuple[Any, ...] = ()

    def __post_init__(self) -> None:
        if not _FACT.fullmatch(self.fact):
            raise ValueError("a refusal's fact is a lower-case word")
        if not self.sql.strip() or ";" in self.sql:
            raise ValueError("a refusal reads one predicate")


When = Refusal | Literal["guard"] | None


def _named(*names: str) -> None:
    for name in names:
        if not _IDENTIFIER.fullmatch(name):
            raise ValueError(f"{name!r} is not a table's or a column's name of the code's own")


def _tables_read(sql: str) -> set[str]:
    """The tables a predicate (or an insert's `ON CONFLICT` clause) reads, by name, lower-case:
    each after FROM or JOIN. A comma join is refused (`ValueError`): its second table would go
    unseen by `_no_read_of_another`."""
    if _COMMA_JOIN.search(sql):
        raise ValueError("a write's predicate joins its tables with JOIN, not a comma")
    return {name.lower() for name in _READ_TABLE.findall(sql)}


def _counted(write: Insert | Update | Delete) -> None:
    """What every write of a list holds of its count and its condition."""
    if write.expected is not None and write.expected < 0:
        raise ValueError(f"a write to {write.table} expects a count of rows, 0 or more")
    if write.when is not None and write.when != GUARD and not isinstance(write.when, Refusal):
        raise ValueError(f"a write to {write.table} is conditioned on the guard or a refusal")
    if write.guard and write.when is not None:
        raise ValueError("the guard is conditioned on nothing")


def _values(table: str, columns: Sequence[str], rows: Sequence[Sequence[Any]], kind: str) -> str:
    """A VALUES list of `rows`, a `?` a value. On Postgres a column whose every value is text or
    NULL has its first row's mark typed as the table's column, `COALESCE(?, (NULL::t).c)`:
    psycopg sends text untyped, which a values list read as a query (not an insert's own list)
    takes for `text` (and NULL alone for `text` too), so a list of them into an integer column
    would be refused; typed so, the list's column takes the table's type, as a plain `INSERT ...
    VALUES` gives it, and every row after is read as that type."""
    first = [
        f"COALESCE(?, (NULL::{table}).{column})"
        if kind == "postgres" and all(row[at] is None or isinstance(row[at], str) for row in rows)
        else "?"
        for at, column in enumerate(columns)
    ]
    marks = "(" + ", ".join("?" for _ in columns) + ")"
    return ", ".join(["(" + ", ".join(first) + ")", *(marks for _ in rows[1:])])


def _clauses(*parts: str) -> str:
    """The predicates given (an empty one left out), each in its parentheses, all of them."""
    return " AND ".join(f"({part})" for part in parts if part)


@dataclass(frozen=True)
class Insert:
    """The rows one write inserts into one table (`Session.commit_with`): the table, its
    columns, each row's values in their order, and what follows the VALUES list, if anything
    (an `ON CONFLICT` clause). Its names are the code's own, never a request's.

    `expected`: the rows it writes (ADR-0038, point 2): one a row unless said, and said where a
    conflict may write nothing (`DO NOTHING`, or `DO UPDATE ... WHERE`, a row taken over only
    where its predicate holds), from what the session's opening read. `guard`: the list's guard
    (an insert that may write nothing on a conflict, a reservation), whose count is returned
    rather than held. `when`: what it is conditioned on (`GUARD`, a `Refusal`)."""

    table: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    then: str = ""
    expected: int | None = field(default=None, kw_only=True)
    guard: bool = field(default=False, kw_only=True)
    when: When = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if not self.rows or any(len(row) != len(self.columns) for row in self.rows):
            raise ValueError(f"an insert into {self.table} gives each column a value, in a row")
        _named(self.table, *self.columns)
        _counted(self)
        nothing = bool(_DOES_NOTHING.search(self.then) or _TAKES_OVER_IF.search(self.then))
        if self.guard and not nothing:
            raise ValueError(
                "a guard insert may write nothing on a conflict (ON CONFLICT DO NOTHING, or "
                "DO UPDATE ... WHERE)"
            )
        if nothing and self.expected is None and not self.guard:
            raise ValueError(
                f"an insert into {self.table} that may do nothing on a conflict says how many "
                "rows it expects to write"
            )

    @property
    def count(self) -> int:
        """The rows it is expected to write."""
        return len(self.rows) if self.expected is None else self.expected

    def sql(self) -> str:
        """The statement, with a `?` for each value."""
        marks = "(" + ", ".join("?" for _ in self.columns) + ")"
        then = f" {self.then}" if self.then else ""
        values = ", ".join(marks for _ in self.rows)
        return f"INSERT INTO {self.table} ({', '.join(self.columns)}) VALUES {values}{then}"

    def statement(self, kind: str, condition: str = "") -> str:
        """The statement on `kind`'s database, conditioned on `condition` (a predicate, a `?`
        for each of its parameters, which follow the insert's own): its rows selected from
        their values list `WHERE` it holds. Unconditioned, `sql()`, as a plain insert."""
        if not condition:
            return self.sql()
        then = f" {self.then}" if self.then else ""
        values = _values(self.table, self.columns, self.rows, kind)
        return (
            f"INSERT INTO {self.table} ({', '.join(self.columns)}) SELECT * FROM (VALUES "
            f"{values}) AS v WHERE {_clauses(condition)}{then}"
        )

    def params(self) -> list[Any]:
        return [value for row in self.rows for value in row]

    def reads(self) -> set[str]:
        return _tables_read(self.then)

    def named(self) -> tuple[tuple[str, ...], set[tuple[Any, ...]]] | None:
        return None

    def pinned(self) -> list[tuple[str, str, dict[str, Any]]]:
        """Its rows as the writer pin reads them (`tests/support/writer_pin.py`)."""
        return [
            ("insert", self.table, dict(zip(self.columns, row, strict=True))) for row in self.rows
        ]


@dataclass(frozen=True)
class Update:
    """The rows one write updates in one table, each named by its key (ADR-0038, point 2): each
    row of `rows` is its key's values (`key`), then the values its `columns` are set to, then
    the values its `compared` columns must still hold (a compare-and-set, NULL as NULL). Sent as
    `UPDATE t SET c = v.column2 ... FROM (VALUES ...) AS v WHERE t.k = v.column1 ...` on both
    databases (the values list's columns are `column1`, `column2` ...: SQLite refuses an alias
    that names them). `where`: a further predicate on the table's row, with `where_params`.
    `expected`, `guard` and `when` as for an `Insert` (one a row, unless said)."""

    table: str
    key: tuple[str, ...]
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    compared: tuple[str, ...] = ()
    where: str = ""
    where_params: tuple[Any, ...] = ()
    expected: int | None = field(default=None, kw_only=True)
    guard: bool = field(default=False, kw_only=True)
    when: When = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        width = len(self.key) + len(self.columns) + len(self.compared)
        if not self.key or not self.columns:
            raise ValueError(f"an update of {self.table} names its rows' key and its columns")
        if not self.rows or any(len(row) != width for row in self.rows):
            raise ValueError(
                f"an update of {self.table} gives each row its key, its values and its compared "
                "values"
            )
        _named(self.table, *self.key, *self.columns, *self.compared)
        if set(self.key) & set(self.columns):
            raise ValueError(f"an update of {self.table} names a row by a key it does not change")
        if len({row[: len(self.key)] for row in self.rows}) != len(self.rows):
            raise ValueError(f"an update of {self.table} changes a row twice")
        if ";" in self.where:
            raise ValueError("an update's predicate is one")
        _counted(self)

    @property
    def count(self) -> int:
        return len(self.rows) if self.expected is None else self.expected

    def statement(self, kind: str, condition: str = "") -> str:
        width = len(self.key)
        sets = ", ".join(f"{c} = v.column{width + n + 1}" for n, c in enumerate(self.columns))
        same = "IS NOT DISTINCT FROM" if kind == "postgres" else "IS"
        listed = (*self.key, *self.columns, *self.compared)
        after = width + len(self.columns)
        match = [f"{self.table}.{k} = v.column{n + 1}" for n, k in enumerate(self.key)]
        compare = [
            f"{self.table}.{c} {same} v.column{after + n + 1}" for n, c in enumerate(self.compared)
        ]
        where = _clauses(*match, *compare, self.where, condition)
        values = _values(self.table, listed, self.rows, kind)
        return f"UPDATE {self.table} SET {sets} FROM (VALUES {values}) AS v WHERE {where}"

    def sql(self) -> str:
        return self.statement("sqlite")

    def params(self) -> list[Any]:
        return [value for row in self.rows for value in row] + list(self.where_params)

    def reads(self) -> set[str]:
        return _tables_read(self.where)

    def named(self) -> tuple[tuple[str, ...], set[tuple[Any, ...]]] | None:
        return self.key, {row[: len(self.key)] for row in self.rows}

    def pinned(self) -> list[tuple[str, str, dict[str, Any]]]:
        width = len(self.key)
        return [
            (
                "update",
                self.table,
                dict(zip(self.columns, row[width : width + len(self.columns)], strict=True)),
            )
            for row in self.rows
        ]


@dataclass(frozen=True)
class Delete:
    """The rows one write deletes from one table (ADR-0038, point 2): by key, each of `keys` a
    row's values of `key`, `DELETE FROM t WHERE k IN (VALUES ...)`, with a further predicate
    (`where`, `where_params`: a compare-and-set) if any; or, with no `keys`, by `where` alone (a
    housekeeping delete), whose `expected` count is then said, and which a list admits only as
    the one write of its table. `expected`, `guard` and `when` as for an `Insert`; a guard
    delete names its rows by key (a compare-and-set's: its count, returned, says whether the
    rows were still as read)."""

    table: str
    key: tuple[str, ...] = ()
    keys: tuple[tuple[Any, ...], ...] = ()
    where: str = ""
    where_params: tuple[Any, ...] = ()
    expected: int | None = field(default=None, kw_only=True)
    guard: bool = field(default=False, kw_only=True)
    when: When = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        _named(self.table, *self.key)
        if self.guard and not self.keys:
            raise ValueError("a guard delete names its rows by key")
        if self.keys:
            if not self.key or any(len(each) != len(self.key) for each in self.keys):
                raise ValueError(f"a delete from {self.table} gives each row its key")
            if len(set(self.keys)) != len(self.keys):
                raise ValueError(f"a delete from {self.table} names a row twice")
        elif not self.where.strip() or self.expected is None:
            raise ValueError(
                f"a delete from {self.table} names its rows by key, or by a predicate and the "
                "count it expects"
            )
        if ";" in self.where:
            raise ValueError("a delete's predicate is one")
        _counted(self)

    @property
    def count(self) -> int:
        return len(self.keys) if self.expected is None else self.expected

    def statement(self, kind: str, condition: str = "") -> str:
        keyed = ""
        if self.keys:
            target = self.key[0] if len(self.key) == 1 else f"({', '.join(self.key)})"
            keyed = f"{target} IN (VALUES {_values(self.table, self.key, self.keys, kind)})"
        return f"DELETE FROM {self.table} WHERE {_clauses(keyed, self.where, condition)}"

    def sql(self) -> str:
        return self.statement("sqlite")

    def params(self) -> list[Any]:
        return [value for each in self.keys for value in each] + list(self.where_params)

    def reads(self) -> set[str]:
        return _tables_read(self.where)

    def named(self) -> tuple[tuple[str, ...], set[tuple[Any, ...]]] | None:
        return (self.key, set(self.keys)) if self.keys else None

    def pinned(self) -> list[tuple[str, str, dict[str, Any]]]:
        return []


Write = Insert | Update | Delete


def _chain_last(writes: Sequence[Write]) -> None:
    """A chain's rows are written by one insert, the list's last (ADR-0033, point 2): Postgres
    runs a `WITH`'s siblings in no order it promises, and a chained row in a sibling would take a
    `seq` out of its hash order (planted fault PF-8)."""
    chained = [n for n, write in enumerate(writes) if write.table in CHAIN_TABLES]
    if chained and (chained != [len(writes) - 1] or not isinstance(writes[-1], Insert)):
        raise ValueError("a chain's rows are written by one insert, the list's last")


def _same_table(writes: Sequence[Write]) -> None:
    """Two writes of one table are admitted only where every update or delete among them names
    its rows by key, no row is named twice, at most one of them inserts, an insert that says what
    a conflict does is its table's one write, and no insert of the list makes a row another names
    (ADR-0038, point 2, from T3): Postgres keeps one change of a row a statement changes twice,
    silently, or refuses it (`ON CONFLICT DO UPDATE` twice), and two inserts of one key race on
    one snapshot, where SQLite, one write after another, keeps both or the first."""
    tables: dict[str, list[Write]] = {}
    for write in writes:
        tables.setdefault(write.table, []).append(write)
    for table, group in tables.items():
        if len(group) < 2:
            continue
        inserts = [write for write in group if isinstance(write, Insert)]
        if len(inserts) > 1:
            raise ValueError(f"one insert of a list writes {table}")
        if any(write.then for write in inserts):
            raise ValueError(
                f"an insert into {table} that meets a conflict is its table's one write"
            )
        named: dict[tuple[str, ...], set[tuple[Any, ...]]] = {}
        for write in group:
            if isinstance(write, Delete) and not write.keys:
                raise ValueError(f"a delete from {table} by a predicate is its table's one write")
            rows = write.named()
            if rows is None:
                continue
            key, found = rows
            if named.get(key, set()) & found:
                raise ValueError(f"two writes of one list change a row of {table}")
            named.setdefault(key, set()).update(found)
        for write in group:
            if not isinstance(write, Insert):
                continue
            for key, found in named.items():
                if set(key) <= set(write.columns):
                    at = [write.columns.index(name) for name in key]
                    if {tuple(row[n] for n in at) for row in write.rows} & found:
                        raise ValueError(f"an insert into {table} makes a row another write names")


def _no_read_of_another(writes: Sequence[Write]) -> None:
    """No write reads a table another write of its list writes: Postgres runs them on one
    snapshot, SQLite one after another, so such a read would differ. One allowance: the guard's
    predicate may read the table of a write it conditions (ADR-0038, point 2), which the guard
    reads as it was before either changed it on both (Postgres: one snapshot; SQLite: the guard
    first)."""
    written: dict[str, list[int]] = {}
    for n, write in enumerate(writes):
        written.setdefault(write.table.lower(), []).append(n)
    for n, write in enumerate(writes):
        read = write.reads()
        if isinstance(write.when, Refusal):
            read |= _tables_read(write.when.sql)
        for table in read:
            others = [m for m in written.get(table, []) if m != n]
            if not others:
                continue
            if write.guard and all(writes[m].when == GUARD for m in others):
                continue
            raise ValueError(f"a write to {write.table} reads {table}, which its list writes")


@dataclass(frozen=True)
class Writes:
    """The writes of one session's last step (`Session.commit_with`, ADR-0038, point 2), in
    their order, each `Insert`, `Update` or `Delete` with the rows it is expected to write.
    Refused when built (`ValueError`), on both databases alike: a table written twice but as
    `_same_table` admits; a chain written but by one insert, the last (`_chain_last`); a write
    that reads another's table (`_no_read_of_another`); more than one guard, or a write
    conditioned on a guard the list does not have; a refusal none of whose writes expects a row;
    and more than `MAX_WRITE_PARAMETERS` parameters in all.

    Each count is held, on both databases, before `COMMIT` (`_judged`; Postgres: the
    statement's own query, `_written_with`): a write conditioned on nothing at its count; the
    writes conditioned on the guard at theirs with the guard at its, or all at 0 with the guard
    short (the fenced answer: what the guard does not condition is kept, and the session's
    `fenced` says so, whenever the guard is short, a list with nothing conditioned on it
    included); a guard over its count is never admitted; the writes of one refusal at their
    counts, or all at 0 (`ChainWriteRefused`); any other count `ChainWriteDiverged`, nothing
    kept."""

    writes: tuple[Write, ...]

    def __post_init__(self) -> None:
        writes = self.writes
        guards = [n for n, write in enumerate(writes) if write.guard]
        if len(guards) > 1:
            raise ValueError("a list of writes has one guard at most")
        if not guards and any(write.when == GUARD for write in writes):
            raise ValueError("a write conditioned on the guard is in a list that has one")
        for fact, group in self.refusals.items():
            if len({writes[n].when for n in group}) != 1:
                raise ValueError(f"the writes conditioned on {fact!r} read one predicate")
            if not any(writes[n].count for n in group):
                raise ValueError(f"a write conditioned on {fact!r} expects a row")
        _chain_last(writes)
        _same_table(writes)
        _no_read_of_another(writes)
        if self.parameters > MAX_WRITE_PARAMETERS:
            raise ValueError(
                f"a list of writes sends {MAX_WRITE_PARAMETERS:,} parameters at most: split it"
            )

    @property
    def guard(self) -> int | None:
        """Where the list's guard is, if it has one."""
        return next((n for n, write in enumerate(self.writes) if write.guard), None)

    @property
    def refusals(self) -> dict[str, list[int]]:
        """The writes conditioned on each refusal, by its fact."""
        found: dict[str, list[int]] = {}
        for n, write in enumerate(self.writes):
            if isinstance(write.when, Refusal):
                found.setdefault(write.when.fact, []).append(n)
        return found

    @property
    def parameters(self) -> int:
        return sum(len(self.params_of(n)) for n in range(len(self.writes)))

    @property
    def bytes(self) -> int:
        """Its parameters' bytes (`param_bytes`): what it sends of the data."""
        return sum(
            param_bytes(value) for n in range(len(self.writes)) for value in self.params_of(n)
        )

    def params_of(self, n: int) -> list[Any]:
        """The parameters of write `n` as its statement takes them: its own, then its
        refusal's."""
        write = self.writes[n]
        extra = list(write.when.params) if isinstance(write.when, Refusal) else []
        return write.params() + extra

    def said(self, counts: Sequence[int]) -> str:
        """Each write's table and counts, as `ChainWriteDiverged` names them: never a value."""
        return ", ".join(
            f"w{n} {write.table} expected {write.count} wrote {counts[n]}"
            for n, write in enumerate(self.writes)
        )


def _judged(writes: Writes, counts: Sequence[int]) -> bool:
    """The counts each write of `writes` wrote, held as `Writes` says: whether the list was
    fenced (its guard short, whether or not any write is conditioned on it; every write it
    conditions then at 0). Raises `ChainWriteDiverged` (a guard over its count included), or
    `ChainWriteRefused` for a refusal whose writes all wrote nothing. What the Postgres
    statement's own query checks (`_checked_sql`), in process."""
    items = writes.writes
    diverged = any(
        counts[n] != write.count
        for n, write in enumerate(items)
        if write.when is None and not write.guard
    )
    guard = writes.guard
    guarded = [n for n, write in enumerate(items) if write.when == GUARD]
    fenced = guard is not None and counts[guard] < items[guard].count
    if guard is not None:
        diverged = diverged or counts[guard] > items[guard].count
    if guard is not None and guarded:
        full = counts[guard] == items[guard].count and all(
            counts[n] == items[n].count for n in guarded
        )
        diverged = diverged or not (full or (fenced and all(counts[n] == 0 for n in guarded)))
    refused: list[str] = []
    for fact, group in writes.refusals.items():
        whole = all(counts[n] == items[n].count for n in group)
        none = all(counts[n] == 0 for n in group)
        diverged = diverged or not (whole or none)
        if none and not whole:
            refused.append(fact)
    if diverged:
        raise ChainWriteDiverged(writes.said(counts))
    if refused:
        raise ChainWriteRefused(refused[0])
    return fenced


def _checked_sql(writes: Writes) -> str:
    """`_judged` as SQL, over the counts `c.w<n>_count`: an error of its own, raised before
    `COMMIT` where a count is not one `Writes` admits, by casting to an integer a text built
    from the counts (ADR-0038, T2): `mendari.diverged: ...`, or `mendari.refused:<fact> ...`,
    each naming the writes' tables and counts, never a value. A cast of a text that does not
    depend on the counts would be folded when the statement is planned, and raise on every
    write: the counts are in each text."""
    items = writes.writes
    count = [f"c.w{n}_count" for n in range(len(items))]
    said = " || ', ' || ".join(
        f"'w{n} {write.table} expected {write.count} wrote ' || {count[n]}"
        for n, write in enumerate(items)
    )
    bad = [
        f"{count[n]} <> {write.count}"
        for n, write in enumerate(items)
        if write.when is None and not write.guard
    ]
    guard = writes.guard
    guarded = [n for n, write in enumerate(items) if write.when == GUARD]
    if guard is not None:
        bad.append(f"{count[guard]} > {items[guard].count}")
    if guard is not None and guarded:
        full = " AND ".join(
            [
                f"{count[guard]} = {items[guard].count}",
                *(f"{count[n]} = {items[n].count}" for n in guarded),
            ]
        )
        fenced = " AND ".join(
            [f"{count[guard]} < {items[guard].count}", *(f"{count[n]} = 0" for n in guarded)]
        )
        bad.append(f"NOT (({full}) OR ({fenced}))")
    refused = []
    for fact, group in writes.refusals.items():
        whole = " AND ".join(f"{count[n]} = {items[n].count}" for n in group)
        none = " AND ".join(f"{count[n]} = 0" for n in group)
        bad.append(f"NOT (({whole}) OR ({none}))")
        refused.append(f"WHEN {none} THEN ('mendari.refused:{fact} ' || {said})::int")
    if not bad:
        return "NULL::int"
    diverged = f"WHEN {' OR '.join(bad)} THEN ('mendari.diverged: ' || {said})::int"
    return f"CASE {diverged} {' '.join(refused)} END"


# What the counts' check raised (`_checked_sql`), as the database's error message quotes it.
_REFUSED_WRITE = re.compile(r'"mendari\.(diverged|refused):([^"]*)"')


def _write_refused(error: BaseException) -> ChainWriteDiverged | ChainWriteRefused | None:
    """The error a Postgres write's own check raised (`_checked_sql`), or None for any other."""
    import psycopg

    if not isinstance(error, psycopg.errors.InvalidTextRepresentation):
        return None
    found = _REFUSED_WRITE.search(error.diag.message_primary or "")
    if found is None:
        return None
    if found.group(1) == "refused":
        return ChainWriteRefused(found.group(2).split(" ", 1)[0])
    return ChainWriteDiverged(found.group(2).strip())


@dataclass(frozen=True)
class Read:
    """One read of an exclusive session's opening (ADR-0038, point 1): `sql`, one statement with
    a `?` for each of `params`, keyed and bounded (an index's equality on the request's own keys,
    with a `LIMIT` or a key list the request bounds), whose rows the session finds in `found`.
    `lock`: the rows it reads are locked. On Postgres, under the chain's lock `FOR UPDATE
    NOWAIT`: one another transaction holds is `StoreBusy("row")` at once, never waited for under
    the chain's lock; in a session that takes no lock of the chain's (`Backend.unchained`)
    `FOR UPDATE`, waited for the lock's bound at most (`lock_timeout`), past which it is
    `StoreBusy("row")` too (ADR-0038, point 5, release N+1). SQLite holds the whole database
    already."""

    sql: str
    params: tuple[Any, ...] = ()
    lock: bool = False
    # `skip`: a locked read that passes over rows another transaction holds (`SKIP LOCKED`),
    # for a sweep of rows any caller may take (the uploads left a day): never a wait, and
    # never a refusal for a row someone else is working on.
    skip: bool = False
    # `share`: a locked read that takes its rows in share mode (`FOR SHARE`): readers that each
    # take them never wait for one another, and a write of one waits for all of them (the
    # store's mark, which a migration raises: `core/log/integrator.py`).
    share: bool = False

    def __post_init__(self) -> None:
        text = " ".join(self.sql.split()).upper()
        if not text.startswith(("SELECT ", "WITH ")) or ";" in self.sql:
            raise ValueError("an opening read is one SELECT")
        if " FOR UPDATE" in text or " FOR SHARE" in text or " FOR NO KEY" in text:
            raise ValueError("an opening read locks its rows with `lock`, not in its text")
        if (self.skip or self.share) and not self.lock:
            raise ValueError("a read that skips or shares its rows locks them")
        if self.skip and self.share:
            raise ValueError("a read shares its rows or passes over held ones, not both")

    def statement(self, kind: str, *, nowait: bool = True) -> str:
        """Its text on a database of `kind`: a read that locks its rows on Postgres takes them
        `FOR UPDATE NOWAIT` (`nowait`: under the chain's lock) or `FOR UPDATE` (waited for the
        transaction's `lock_timeout`, outside it)."""
        if not (self.lock and kind == "postgres"):
            return self.sql
        if self.share:
            return f"{self.sql} FOR SHARE NOWAIT" if nowait else f"{self.sql} FOR SHARE"
        if self.skip:
            return f"{self.sql} FOR UPDATE SKIP LOCKED"
        return f"{self.sql} FOR UPDATE NOWAIT" if nowait else f"{self.sql} FOR UPDATE"


def _single_read(query: Read | Callable[[], Read]) -> Read:
    """Bind time-sensitive parameters only after a checked-out connection is ready."""
    read = query() if callable(query) else query
    if read.lock:
        raise ValueError("a read-only transaction cannot lock rows")
    if read.sql.split(maxsplit=1)[0].upper() != "SELECT":
        raise ValueError("a single lookup requires a plain SELECT")
    return read


@dataclass(frozen=True)
class LockExemption:
    """A site let hold the chain's lock for more than one statement, or for more bytes than one
    write may send (`LOCK_EXEMPTIONS`): its bound in statements (1 for a site exempted in bytes
    alone), its bound in parameter bytes (None: none of its own, `LOCK_WRITE_BYTES`; a
    callable: computed from a setting each time it is read, never from the suite's inputs), and
    why it cannot be less."""

    statements: int
    bytes: int | Callable[[], int] | None
    reason: str

    def bound(self) -> int | None:
        """Its bound in bytes as the settings make it now (None: none of its own)."""
        return self.bytes() if callable(self.bytes) else self.bytes


# What one list of writes under the chain's lock may send, in parameter bytes (`param_bytes`),
# unless its site is listed in `LOCK_EXEMPTIONS` with a bound of its own
# (notes/plans/e3-completion.md, section 2.2): a list past it is logged and counted as an
# invariant broken (`mendari.lock.bytes_over`, `BYTES_OVER`), which the suite fails on. 1 MiB:
# about 84 ms on the wire at 100 Mbit/s.
LOCK_WRITE_BYTES = 1024 * 1024
# The worst expansion of a request's body into the record that keeps it, in bytes written per
# byte of the body: `encrypt`'s, the worst PHI mode's (canonical JSON keeps a character past
# ASCII as a `\uXXXX` escape, three times its UTF-8 bytes at worst, and sealing adds a third).
# Measured: `tests/test_record_bytes.py`.
SEALED_EXPANSION = 4
# What a decision's record keeps beside its input, at most: its notes, each written text held
# once (`output.held`: `spec.MAX_OUTPUTS`, 8, texts of `spec.MAX_OUTPUT_CHARS`, 8,000,
# characters, twelve bytes of canonical JSON each at worst, sealed: a third more; measured at
# 1,029,308 bytes for the eight with their events), and the rest of its rows (its actions, as a
# request declares them; its reasons and stamps) in 512 KiB. Held by
# `tests/test_lock_exemption_bounds.py`, which sends the largest body the limit admits.
RECORD_BESIDE_INPUT_BYTES = 8 * 8_000 * 12 * 4 // 3 + 512 * 1024
# A decision's replay member, at most, as its record keeps it (mendari-engine/6, record /2):
# `replay_wire.MAX_BYTES` (1 MiB, the most capture writes), and its key and delimiters in 1 KiB.
# Only the record's own write carries it: a key rotation re-seals the input, never the record.
REPLAY_MEMBER_BYTES = 1024 * 1024 + 1024
# A written round's making, at most: what `core/written.py` keeps of its items, ledger and
# header (`MAX_ROUND_BYTES`, 16 MiB, refused past it before the lock), and its items' ids, its
# events and its usage in 1 MiB (`tests/test_lock_exemption_bounds.py` makes the largest).
ROUND_BYTES = 16 * 1024 * 1024 + 1024 * 1024


def _body_bytes() -> int:
    """The largest request body the server takes (`MENDARI_MAX_BODY_BYTES`)."""
    from mendari import settings

    return settings.max_body_bytes()


def _record_bytes() -> int:
    """A decision's record's bound in bytes: the request's body, sealed, and what the record
    keeps beside it (section 2.8), with its replay member."""
    return _body_bytes() * SEALED_EXPANSION + RECORD_BESIDE_INPUT_BYTES + REPLAY_MEMBER_BYTES


def _dataset_bytes() -> int:
    """A dataset's bound in bytes, as `add_dataset` keeps it: its upload, a request's body,
    sealed."""
    return _body_bytes() * SEALED_EXPANSION


# What a key rotation's part sends beside its re-sealed values: its chained event (`phi.rotated`)
# and the marks of the keys it moved values off (`core/audit/_rotation.py` `_PART_SPARE_BYTES`).
RESEAL_SPARE_BYTES = 64 * 1024


def _reseal_bytes() -> int:
    """A key rotation's part's bound in bytes: one value re-sealed alone, the largest the store
    keeps (a kept input with its details, as its record was held to: `_record_bytes`, more than
    a dataset's `_dataset_bytes`), with its part's event and marks. Not a replay member: a
    rotation never writes a record."""
    return _body_bytes() * SEALED_EXPANSION + RECORD_BESIDE_INPUT_BYTES + RESEAL_SPARE_BYTES


# The sites, as the lock's ratchet names them (`module:qualified name`, a store's open that
# makes or changes its schema with `[open: schema]`), let hold the chain's lock past one
# statement or one write's bytes, each with its bounds and its reason
# (notes/plans/e3-completion.md, section 2.8). The ratchet (`tests/lock_ratchet.py`) holds every
# other site to one statement, whatever its baseline says, a listed site to its bounds as well
# as to its baselines, and each list of writes under the lock is held to its site's bound in
# bytes as it is sent (`_bytes_held`).
LOCK_EXEMPTIONS: Mapping[str, LockExemption] = MappingProxyType(
    {
        "mendari.core.audit._decisions:_Decisions.record": LockExemption(
            1,
            _record_bytes,
            "the record itself: its sealed input and notes are what is chained, bounded by the "
            "request's body (MENDARI_MAX_BODY_BYTES), sealed, and the texts it may hold. One "
            "statement, its write sent with its COMMIT (ADR-0033's stage 1)",
        ),
        # A store's open that makes or migrates its schema (`_open_schema`). An open of a current
        # schema, or of an older one not told to migrate, is not listed: it reads its mark and
        # its catalog in its opening (`_schema_opening`) and runs no statement under the lock.
        "mendari.core.audit._base:_Base.__init__ [open: schema]": LockExemption(
            6,
            None,
            "DDL, run only by a named step (ADR-0028) or a cold start of an empty database: the "
            "migration's own statements (from /1 on Postgres, its two ALTER TABLEs, and from /4 "
            "or before its read of the chain for what the log could not hold), then the "
            "schema's script, the fence's and the mark, one round trip each",
        ),
        "mendari.hub.registry:RegistryStore.__init__ [open: schema]": LockExemption(
            4,
            None,
            "DDL, run only by a named step (ADR-0028) or a cold start of an empty database: the "
            "schema and fence (including /1's ALTER TABLE), one read of the old chain and "
            "its publication records, one insert of their public statements, and the mark",
        ),
        "mendari.core.audit._log:_Log.reopen_log": LockExemption(
            11,
            None,
            "a new log on a restored database (`mendari log reopen`, ADR-0039 point 12), run by "
            "an operator with the engines stopped: on Postgres the log's own lock, tried, never "
            "waited for (invariant W); the log's name, size and liveness read; its four tables "
            "and two settings deleted, its new name and bridge written; then `log.reopened` "
            "chained (the head read, the insert). A "
            "delete of a whole table is its table's only write in a list of writes, so each is a "
            "statement of its own; nothing it writes is a request's",
        ),
        "mendari.core.agent_store:AgentStore.add_dataset": LockExemption(
            1,
            _dataset_bytes,
            "a dataset as kept, keyed by its id and not content-addressed: moved before the "
            "lock it would leave rows no event names. Bounded by its upload, a request's body, "
            "sealed",
        ),
        "mendari.core.written:WrittenStore.create_round": LockExemption(
            1,
            ROUND_BYTES,
            "a round's items are named by its chained event, so they are written with it: its "
            "texts, contexts and ledger are refused past MAX_ROUND_BYTES (16 MiB) before the "
            "lock, a context past MAX_CONTEXT_BYTES too",
        ),
        "mendari.core.audit._rotation:_Rotation._apply_inputs": LockExemption(
            1,
            _reseal_bytes,
            "a key rotation's part is at most LOCK_WRITE_BYTES of new values, but a kept input "
            "past it is re-sealed alone, a part of its own, rather than stalling the rotation: "
            "bounded by what its record was held to (MENDARI_MAX_BODY_BYTES, sealed)",
        ),
        "mendari.core.audit._rotation:_Rotation._rotate_datasets": LockExemption(
            1,
            _reseal_bytes,
            "a key rotation's part is at most LOCK_WRITE_BYTES of new values, but a dataset past "
            "it is re-sealed alone, a part of its own: bounded by its upload, a request's body, "
            "sealed. A note, a connection's token and a written item are each far under "
            "LOCK_WRITE_BYTES, so their rotation sites need no exemption",
        ),
    }
)
# How many lists of writes each site sent under the chain's lock past its bound (`_bytes_held`),
# in this process: what the suite fails on (`tests/conftest.py`).
BYTES_OVER: dict[str, int] = {}
_logger = logging.getLogger("mendari.db")
# The modules between a site and its write (`_lock_site`), and the session's own steps, which
# a wrapper of them (an instrument's, a check's) runs under in another module.
_MACHINERY = frozenset({__name__, "contextlib"})
_STEPS = frozenset({"commit_with", "all", "one"})


def param_bytes(value: Any) -> int:
    """A parameter's own size, as the lock's ratchet counts it (`tests/support/round_trips.py`
    `value_bytes`): bytes as they are, text in UTF-8, a number as it is written, nothing for
    NULL."""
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
    return len(str(value).encode())


def _lock_site() -> tuple[str, LockExemption | None]:
    """The site of a write under the chain's lock, as the ratchet names it, with its exemption:
    the nearest frame on the stack that `LOCK_EXEMPTIONS` lists, else the nearest that is not
    the machinery's (its exemption None)."""
    frame: Any = sys._getframe(1)
    first: str | None = None
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if module not in _MACHINERY and frame.f_code.co_name not in _STEPS:
            name = f"{module}:{frame.f_code.co_qualname}"
            first = first or name
            exempt = LOCK_EXEMPTIONS.get(name)
            if exempt is not None:
                return name, exempt
        frame = frame.f_back
    return first or "?", None


def _bytes_held(writes: Writes, kind: str) -> None:
    """Hold a list of writes sent under the chain's lock to its bound in bytes (section 2.2):
    `LOCK_WRITE_BYTES`, or its site's own (`LOCK_EXEMPTIONS`). Past it, the site is logged (its
    name, the bytes and the bound: never a value) and counted (`BYTES_OVER`,
    `mendari.lock.bytes_over`): an invariant broken, never a refusal of the write, which keeps
    work already done. The stack is read only past `LOCK_WRITE_BYTES`."""
    sent = writes.bytes
    if sent <= LOCK_WRITE_BYTES:
        return
    site, exempt = _lock_site()
    bound = None if exempt is None else exempt.bound()
    if bound is None:
        bound = LOCK_WRITE_BYTES
    if sent <= bound:
        return
    BYTES_OVER[site] = BYTES_OVER.get(site, 0) + 1
    _logger.warning(
        "mendari.lock.bytes_over: %s sent %d bytes under the chain's lock, past its bound of %d",
        site,
        sent,
        bound,
    )
    count_bytes_over(kind)


@dataclass
class WriteAttempt:
    """Evidence for one attempted write. Inspect it after leaving the transaction.

    The caller can still own work when it failed to reach the writer or
    stopped before submission. Never infer rollback from a missing reply.
    """

    writer: Session | None = field(default=None, repr=False)

    def unsubmitted(self, error: BaseException) -> bool:
        db = self.writer
        if db is None:
            return True
        if db.committed or db.commit_started:
            return False
        return not isinstance(error, Exception) or db.failed_before_commit(error)


class Session(ABC):
    # The database dialect this session speaks (`"sqlite"` or `"postgres"`).
    kind: str = ""
    # Whether this session is an exclusive one (`Backend.session`): the hash chain is appended
    # to in such a session only (`AuditStore._append_many` refuses any other).
    exclusive: bool = False
    # The backend whose refusals this session's statements raise (`Backend.refuse`); None for
    # a session of the open itself, which reads the mark and makes or migrates the schema.
    backend: Backend | None = None
    # The row the session's opening read returned (`Backend.session`'s `reads`), None without
    # one: on Postgres it travels in the message that takes the chain's lock (ADR-0033). A
    # converted session's (below) is its opening's stamps on Postgres (`xid`, `pid`, `arrived`,
    # `granted`, `read`), None on SQLite.
    opened: dict[str, Any] | None = None
    # Whether its opening was a list of reads (`Read`, ADR-0038): its chain's head is read
    # there too (`head_rows`), and what it appends to its chain is laid out (`stage`) and
    # written by its `commit_with`, in one insert, the last, in the order laid out.
    converted: bool = False
    # Whether the session committed of itself (`commit_with`): no statement runs on it after,
    # and the end of its block commits nothing more.
    committed: bool = False
    # The point from which a failed commit_with may have sent COMMIT. On Postgres the write
    # and COMMIT leave together. SQLite first executes the writes in its open transaction.
    commit_started: bool = False
    # What its `commit_with` wrote (ADR-0038, point 2): each write's count, in the list's order
    # (None before), and whether the list was fenced (its guard short, the writes the guard
    # conditions at 0, a converted session's laid out chain among them, the others kept:
    # ADR-0037's fenced claimant).
    counts: list[int] | None = None
    fenced: bool = False
    # The head each chain this session appended to now has, by table (`keep_head`): read once a
    # transaction, then kept (ADR-0033). Set by each session's own `__init__` (`_fresh`), with:
    heads: dict[str, tuple[str, str]]
    # the reads of its opening (`Read`), in their order, and the rows each found, in theirs;
    reads: tuple[Read, ...]
    found: list[list[dict[str, Any]]]
    # the head row of its chain its opening read (`head_read`), by table, for `chain_head`;
    head_rows: dict[str, dict[str, Any]]
    # and the chained rows its appends laid out, by table: the columns, the rows, and the
    # events as each append returned them, whose `seq` its write fills.
    staged: dict[str, tuple[tuple[str, ...], list[tuple[Any, ...]], list[dict[str, Any]]]]

    def _fresh(self) -> None:
        self.heads, self.found, self.head_rows, self.staged = {}, [], {}, {}
        self.reads = ()

    def failed_before_commit(self, error: Exception) -> bool:
        """An application error before submission. A driver's refusal of SQLite's statements
        stays a failure of the whole write, as on Postgres. Never split off part of it."""
        return not self.commit_started and not isinstance(error, sqlite3.Error)

    def stage(
        self,
        table: Chain,
        columns: tuple[str, ...],
        rows: Sequence[tuple[Any, ...]],
        laid: Sequence[dict[str, Any]],
    ) -> None:
        """Lay out chained `rows` of `table` (each with its `writer`) for this converted
        session's write (`commit_with`), after those laid out before; `laid` are the events as
        the append returns them, each given its `seq` once written."""
        if not self.converted:
            raise RuntimeError("only a converted session lays out what it chains")
        if self.committed:
            raise RuntimeError("this session has committed: nothing more runs on it")
        held = self.staged.setdefault(table, (columns, [], []))
        if held[0] != columns:
            raise ValueError(f"the rows laid out for {table} name one list of columns")
        held[1].extend(rows)
        held[2].extend(laid)

    def planned_bytes(self, writes: Sequence[Write]) -> int:
        """The parameter bytes of this exact write, including every staged event."""
        return self._planned(writes, "")[0].bytes

    def _planned(self, writes: Sequence[Write] | Writes, returning: str) -> tuple[Writes, str]:
        """The list a `commit_with` writes: `writes`, and, last, one insert of what the session
        laid out (`stage`), whose `seq`s it returns to fill the events laid out. In a guarded
        list that insert is conditioned on the guard (ADR-0037 section 2, point 5): a fenced
        claimant chains nothing, and its `COMMIT` commits nothing chained."""
        items = tuple(writes.writes if isinstance(writes, Writes) else writes)
        if self.staged:
            if returning:
                raise ValueError("a write of what its session laid out returns the chain's seq")
            when: When = GUARD if any(write.guard for write in items) else None
            for table, (columns, rows, _) in self.staged.items():
                items += (Insert(table, columns, tuple(rows), when=when),)
            returning = "seq"
        return Writes(items), returning

    def _sent(self, inserts: Sequence[Write] | Writes, returning: str) -> tuple[Writes, str]:
        """`_planned`, as `commit_with` sends it: under the chain's lock, held to its bound in
        bytes (`_bytes_held`), once a list."""
        writes, returning = self._planned(inserts, returning)
        if self.exclusive:
            _bytes_held(writes, self.kind)
        return writes, returning

    def _filled(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """`commit_with`'s rows, the laid out events given their `seq` first (and then no row
        returned: they were the chain's). A write cut and found committed returned none: its
        events keep no `seq`."""
        if not self.staged:
            return rows
        if self.fenced:  # nothing was chained: the head is the one before its appends
            for table in self.staged:
                self.heads.pop(table, None)
        laid = [event for _, _, events in self.staged.values() for event in events]
        if rows:
            seqs = sorted(int(row["seq"]) for row in rows)
            for event, seq in zip(laid, seqs, strict=True):
                event["seq"] = seq
        self.staged = {}
        return []

    def _flushed(self) -> None:
        """At the end of a converted session's block: what it laid out and did not write is
        written now (`commit_with`, with nothing else)."""
        if self.staged and not self.committed:
            self.commit_with((), "")

    @abstractmethod
    def all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        """Run a statement and return its rows as dicts (empty for statements without rows).
        A write the database refuses because this process may not write (a newer release's
        fence, or a connection that refuses writes) raises the backend's refusal instead."""

    def one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        rows = self.all(sql, params)
        return rows[0] if rows else None

    @abstractmethod
    def commit_with(
        self, inserts: Sequence[Write] | Writes, returning: str
    ) -> list[dict[str, Any]]:
        """Write `inserts` (`Insert`s, `Update`s and `Delete`s: a `Writes`, ADR-0038 point 2)
        as the session's last step, and commit (ADR-0033): one statement of its caller's
        (`db.statement.before`, with the last write's SQL; never `db.statement.after`, whose
        answer is the commit's), whose rows are the last write's, `returning` each; then
        `db.commit.before` and `db.commit.after`, as a commit's. Each write's count is held as
        `Writes` says before `COMMIT` (`ChainWriteDiverged`, `ChainWriteRefused`, nothing kept);
        the counts are the session's `counts`, a fenced list its `fenced`. A converted session's
        laid out chain (`stage`) is written last. Nothing runs on the session after it: a
        statement raises `RuntimeError`, and what the block raises after it takes nothing back,
        on either database. On Postgres one data-modifying `WITH` of every write, which Postgres
        runs on one snapshot in no order it promises (so rows whose order matters go in one
        insert), sent with `COMMIT` in one round trip (`PostgresSession.commit_with`); on SQLite
        one statement a write, in process, the guard's first, then in order, and `COMMIT`."""

    @abstractmethod
    def columns(self, table: str) -> set[str]:
        """The column names a table has now."""

    def indexes(self, table: str) -> set[str]:
        """The names of the indexes a table has now."""
        raise NotImplementedError

    @contextmanager
    def text_as_found(self) -> Iterator[None]:
        """Within it, a text value that is not UTF-8 reads as its bytes instead of raising: a
        check of whatever the database holds (`verify`) reads every row, one altered past the
        store included, and fails on it rather than raise. Postgres keeps only UTF-8 text, so
        there it changes nothing."""
        yield

    def relations(self, names: Sequence[str]) -> set[str]:
        """Which of `names` (tables and indexes) the database holds now, from its catalog in one
        statement: no table is locked."""
        raise NotImplementedError


Chain = Literal["audit_events", "hub_events"]


def db_now(kind: str) -> str:
    """The database's time now, as an expression a statement selects: an ISO-8601 time in UTC
    with its offset, as the chain's events are stamped (`clock.chain_timestamp`)."""
    return (
        """to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.MS"+00:00"')"""
        if kind == "postgres"
        else "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')"
    )


def head_read(kind: str, table: Chain) -> tuple[str, str]:
    """What reads a chain's head and the database's time together, including for an empty
    chain, as a select list (`seq`, `hash`, `created_at`, `db_now`) and what it selects from:
    `chain_head`'s statement, and the head an exclusive session's opening read carries
    (ADR-0033)."""
    now = db_now(kind)
    return (
        f"h.seq, h.hash, h.created_at, {now} AS db_now",
        f"FROM (SELECT 1) AS seed LEFT JOIN (SELECT seq, hash, created_at FROM {table} "
        "ORDER BY seq DESC LIMIT 1) AS h ON TRUE",
    )


def head_of(row: Mapping[str, Any], table: Chain) -> tuple[str | None, str]:
    """A row `head_read` read: the head's hash, and the time the next event is stamped with
    (`clock.chain_timestamp`). A head whose own time cannot be compared with the database's
    raises `ChainHeadUnreadable`, which says which row."""
    try:
        return row["hash"], clock.chain_timestamp(row["created_at"], row["db_now"])
    except clock.UncomparableTime as error:
        # Nothing can be chained after a head whose time is not one: say which row, by name.
        raise ChainHeadUnreadable(table, row["seq"], str(error)) from None


def chain_head(db: Session, table: Chain) -> tuple[str | None, str]:
    """The head of a chain and the time the next event is stamped with (`head_of`). Read once a
    transaction: a session that appended to `table` already has the head it wrote (`keep_head`),
    and its later events are stamped with the time its first read gave (ADR-0033); a converted
    session's opening read it already (`head_rows`, ADR-0038), so neither reads it again. No
    savepoint is used, so a session's kept head is always its transaction's."""
    kept = db.heads.get(table)
    if kept is not None:
        return kept
    row = db.head_rows.get(table)
    if row is None:
        columns, source = head_read(db.kind, table)
        row = db.one(f"SELECT {columns} {source}")
    assert row is not None
    return head_of(row, table)


def keep_head(db: Session, table: Chain, head: str, created_at: str) -> None:
    """`db` appended to `table`: `head` is now its head, chained at `created_at`."""
    db.heads[table] = (head, created_at)


_Opened = ParamSpec("_Opened")
_Yielded = TypeVar("_Yielded")


def _observed(
    opened: Callable[_Opened, AbstractContextManager[_Yielded]],
) -> Callable[_Opened, AbstractContextManager[_Yielded]]:
    """A backend's `session`, `atomic` or `snapshot`, observed where a deployment listens
    (`core/telemetry.py` `db_session`): counted by how it ended, an exclusive one inside a span
    that starts before its wait for the chain's lock and ends after its commit. With nobody
    listening the session is the backend's own, with nothing around it."""

    @wraps(opened)
    def observed(*args: _Opened.args, **kwargs: _Opened.kwargs) -> AbstractContextManager[_Yielded]:
        backend: Any = args[0]
        seen = db_session(backend.kind, bool(kwargs.get("exclusive")))
        if seen is None:
            return opened(*args, **kwargs)
        return _inside(seen, opened(*args, **kwargs))

    return observed


@contextmanager
def _inside(
    seen: AbstractContextManager[object], opened: AbstractContextManager[_Yielded]
) -> Iterator[_Yielded]:
    with seen, opened as db:
        yield db


class Backend(ABC):
    kind: str
    read_only: bool = False
    # The catalog verified at open (an older store's own, where this process may not write), or the
    # one the open made. None until then.
    manifest: layout.Manifest | None = None
    # Why this process writes nothing to the store (ADR-0028), None while it may: set at open
    # for an older store not told to migrate (`NotMigrated`), and when the database first
    # refuses a chained write of this release (`WriterFenced`). From then on an exclusive
    # session raises it at once and every other connection refuses writes.
    refusal: WritesRefused | None = None
    # The versions an open told to migrate found and left (`(1, 2)`); None when it migrated
    # nothing (a new store, a current one, or another process migrated it first).
    migrated: tuple[int, int] | None = None
    baseline: Baseline
    # How long its work may wait (ADR-0029): the deployment's, or the open's own.
    bounds: Bounds
    # Called once with the refusal when the database first fences this process.
    on_fenced: Callable[[WriterFenced], None] | None = None
    # Whether its exclusive sessions' waits for their lock and holds of it are timed
    # (`timing_the_lock`, the histogram `mendari.db.lock_held_ms`): the audit chain's store's
    # alone (`connect`'s `times_lock`), whose lock those figures are (ADR-0033). The registry's
    # own lock, on the same database, is another.
    times_lock: bool = False

    @property
    def layout_revision(self) -> int:
        """Derived from the verified catalog, never just a settings value."""
        return 0 if self.manifest is None else self.manifest.revision

    def holds(self, *objects: str) -> bool:
        """Whether the store's catalog has each of these objects, named as a manifest does
        (`index decisions.decisions_created`)."""
        return self.manifest is not None and self.manifest.objects.keys() >= set(objects)

    def refuse(self, error: BaseException) -> WritesRefused | None:
        """The refusal a driver's error stands for, or None for any other error: the fence on
        a chained row (this process is fenced from now on), or a write a connection refused
        because this process writes nothing."""
        if self._fenced_by(error):
            if not isinstance(self.refusal, WriterFenced):
                fenced = WriterFenced(self.baseline.name)
                self.refusal = fenced
                if self.on_fenced is not None:
                    self.on_fenced(fenced)
            return self.refusal
        if self.refusal is not None and self._read_only_refusal(error):
            return self.refusal
        return None

    def _fenced_by(self, error: BaseException) -> bool:
        return False

    def _read_only_refusal(self, error: BaseException) -> bool:
        return False

    def check_mark(self, timeout_s: float) -> None:
        """Read the store's mark, waiting at most `timeout_s` (`ping`'s bounds), and raise the
        refusal this process is under: one it was already under, or the mark of another
        version than this release's (a newer release migrated it: fenced; an older one put
        back under it, as a restore would: not migrated). Raises whatever the database raised
        when it does not answer. Readiness calls it when asked (at most every few seconds), and
        each scheduled job first (`server/scheduled_routes.py` `require_cron`)."""
        # The mark, in a statement that also names the chain's table: one round trip that fails
        # when either is gone (another database, or one emptied under the server).
        rows = self.ping(
            f"SELECT value FROM {self.baseline.table} WHERE {self.baseline.key} = '{SCHEMA_ROW}' "
            f"AND NOT EXISTS (SELECT 1 FROM {self.baseline.anchor} WHERE 1 = 0)",
            timeout_s,
        )
        self.judge_mark(str(rows[0]["value"]) if rows else "")

    def judge_mark(self, marked: str) -> None:
        """Raise the refusal this process is under, given the store's mark as a read found it
        (`check_mark`; the log's integrator, which writes outside the chain, reads it with what it
        writes over, `core/log/integrator.py`): one it was already under, or that of a mark of
        another version than this release's."""
        if self.refusal is not None:
            raise self.refusal
        if marked == self.baseline.mark:
            return
        name, _, version = marked.partition("/")
        if name == self.baseline.name and _VERSION.fullmatch(version):
            if int(version) < self.baseline.version:
                self.refusal = NotMigrated(self.baseline.name, int(version), self.baseline.version)
            else:
                self.refusal = WriterFenced(self.baseline.name)
                if self.on_fenced is not None:
                    self.on_fenced(self.refusal)
            raise self.refusal
        raise MendariError(f"the {self.baseline.name} schema mark is not one this release reads")

    def select(self, query: Read | Callable[[], Read]) -> list[dict[str, Any]]:
        """A single bounded lookup. No dependent statement and no writes in this transaction."""
        with self.session(exclusive=False) as db:
            read = _single_read(query)
            rows: list[dict[str, Any]] = db.all(read.sql, read.params)
            return rows

    @abstractmethod
    def session(
        self,
        *,
        exclusive: bool,
        long: bool = False,
        reads: str | Sequence[Read] | None = None,
        counter: bool = False,
    ) -> Any:
        """Context manager yielding a Session. Exclusive sessions are transactions serialised
        with every other exclusive session (required for hash-chain appends). `counter` names
        an unchained write to a row many requests count on (a daily budget, a quota, a rate
        bucket: ADR-0036), never an exclusive session: on Postgres it takes a connection of the
        counters' pool, with no lock of the chain's, so a counter waiting for its row holds no
        connection a read or the chain needs; on SQLite nothing changes (each of its writes
        commits as it runs, as a plain session's). `long` names a
        long read (a verification, an export): it takes the longer bound (`LONG_READ_S`).

        `reads`, for an exclusive session only. A text (stage 1's form, ADR-0033): one read with
        no parameters, run as the lock is taken, its row the session's `opened`: on Postgres in
        the message that takes the lock, so it adds no round trip, with the transaction's `xid`
        and `pid` and the server's `granted` and `arrived` beside its own columns (`_STAMPS`);
        on SQLite right after `BEGIN IMMEDIATE`. A list of `Read`s, maybe empty (ADR-0038,
        point 1): a **converted** session, whose opening is one round trip on Postgres, a
        pipeline with one Sync (`_opening_statements`): `BEGIN` and its bounds, `arrived`, the
        lock, `granted` with `xid` and `pid`, its chain's head (`head_rows`), each read with its
        parameters, then `read`; the stamps are its `opened`, each read's rows its `found`. On
        SQLite, the head and each read right after `BEGIN IMMEDIATE`. A read's locked row that
        another transaction holds is `StoreBusy("row")`, at once. Neither form is a statement
        of the caller's (`db.statement.*` is not reached).

        A counter's session takes a list of `Read`s too, maybe empty (ADR-0038, D3): its
        opening reads its transaction's id and backend with its `BEGIN`, and its reads (the
        database's time, a row it compares and sets), in one round trip on Postgres (`opened`,
        `found`), so that a write it sends with its `COMMIT` (`commit_with`, one round trip) is
        looked up where that trip is cut, never counted twice; on SQLite it is one `BEGIN
        IMMEDIATE` transaction, as `atomic`'s, its reads run first. No lock of the chain's is
        taken, nor its head read."""

    @abstractmethod
    def unchained(
        self, reads: Sequence[Read] = (), *, alone: str | None = None, after: int = 0
    ) -> Any:
        """Context manager yielding a Session for writes that chain nothing and must commit
        together, outside the chain's lock (ADR-0038, point 5): an upload's parts, a job's slice
        and its usage, a checkpoint's row, each alone with its own rows by a row lock, a unique
        key or a conditional update. On SQLite one `BEGIN IMMEDIATE` transaction, as `atomic`'s;
        on Postgres one READ COMMITTED transaction with the deployment's bounds and no advisory
        lock, on a connection of the `unchained` pool (`Bounds.unchained`, none held while
        none is in use), waited for the connection's bound: none of its users is on a
        decision's path, and a blob or a job's lines there never starve a counter's or a
        read's connection. A store this process writes nothing to refuses it, as an exclusive
        session. `reads`: as a counter's session's, read in its opening (`found`); a read that
        locks its rows waits for them (`FOR UPDATE`, the lock's bound at most: it holds no
        chain's lock to make others wait behind it), and a row still held then is
        `StoreBusy("row")`. `alone`: a name the transaction is alone with among the unchained
        ones that give it (an organization's uploads under way, whose count is over rows no
        row lock holds): on Postgres an advisory lock of two keys, the store's and the name's,
        taken before its reads and waited for the lock's bound (no exclusive session takes it,
        so no chained write ever waits behind it; 0.4.1, the release before the one that moved
        `begin_upload` and `record_checkpoint` here, only tries it under the chain's lock:
        notes/plans/e3-completion.md, batch 3c); on SQLite the database's write lock already
        serialises it. `after`: the locks its statements after the opening may wait
        for, one after another (an insert waiting on another's uncommitted row, a read that
        locks a row the opening could not). On Postgres every lock it may wait for (the name's,
        each read that locks and waits, not one that passes over held rows (`Read.skip`), and
        those) shares what its work has left (`within`) equally, so
        that all of them together end by then (`_wait_left`); each is the lock's bound at
        most."""

    @abstractmethod
    def atomic(self) -> Any:
        """Context manager yielding a Session whose writes are kept together or not at all,
        outside the chain's lock: counters in two tables, one call counted against two
        limits. A counter's session (`session(counter=True)`): on Postgres, which is one
        transaction already, a connection of the counters' pool; SQLite's writes each commit
        alone, so this one takes the database's write lock up front (as each of them does in
        turn), waited for the busy timeout at most."""

    @abstractmethod
    def snapshot(self, *, long: bool = False) -> Any:
        """Context manager yielding a Session to read in: all of it in one snapshot, so what
        other sessions commit while it is open is not seen (a check reading several tables
        reads them as they were together). It only reads: Postgres refuses a write in it, and
        SQLite rolls one back. `long` as for `session`."""

    @abstractmethod
    def ping(self, sql: str, timeout_s: float) -> list[dict[str, Any]]:
        """Run `sql` once and return its rows, or raise whatever the database raised; nothing
        is created or written. `timeout_s` bounds what the driver can: SQLite's wait for a
        lock, Postgres's wait for a pooled connection and the statement's time on the server,
        and on the client that time and its margin (`_WATCHDOG`: a connection that stops
        answering without closing). The caller bounds its own wait as well
        (`server/readiness.py`)."""

    def truncate_wal(self, *, wait: bool) -> bool | None:
        """Fold a SQLite file's write-ahead log into the file and cut it to nothing (`PRAGMA
        wal_checkpoint(TRUNCATE)`), so that the frames that brought in what an erasure removed
        are gone from the disk: True when it did, False when a reader's snapshot or a writer
        kept it from completing, None where there is no such log of the engine's (Postgres,
        which keeps and recycles its own as the installation sets it; the in-memory database;
        a store opened read-only or under a refusal). `wait`: False after an erasure, which
        never waits for another connection (a busy timeout of 0 for that attempt) and never
        fails (an error is logged by its type and counted as incomplete); True for a purge,
        which waits for them as long as the lock's bound and raises what it meets. A waiting
        checkpoint holds SQLite's write lock while it waits, so every other writer waits with
        it, up to that bound. Counted (`mendari.store.wal_truncations`), never with what was
        erased. One that did not complete is held for `retry_wal`."""
        return None

    def retry_wal(self) -> bool | None:
        """The truncation an attempt of this store's left incomplete (`truncate_wal`), tried
        again as an erasure tries it: without waiting for another connection (a busy timeout
        of 0) and without failing (an error is logged by its type and counted as incomplete).
        True when it completed, False when a reader's snapshot or a writer still kept it, and
        None, with nothing tried or counted, where no attempt is held: none was incomplete
        since the last that completed, or the store has no such log (as `truncate_wal`). A store
        that opens on a log with frames in it (another connection kept it past the last close
        of a store, whose note of what it held ended with it) holds it from the start. What
        runs it is the server's (`server/wal_retry.py`). Counted as a `retry`."""
        return None

    def compact(self) -> bool:
        """Rebuild a SQLite file (`VACUUM`), so that no free page keeps what a writer that did
        not clear it (one from before `secure_delete` was required) left in it, then truncate
        the log (`truncate_wal`, waiting): whether that completed. Postgres frees its own pages
        (its own `VACUUM`, the database operator's): refused there."""
        raise MendariError("compacting is for a SQLite file: Postgres frees its own pages")

    @abstractmethod
    def close(self) -> None:
        """Release what the backend holds open: the in-memory database, the Postgres pools."""


def _sqlite(
    connection: sqlite3.Connection, sql: str, timed: frozenset[str] = frozenset()
) -> sqlite3.Cursor:
    """Run one statement of a session's own (`BEGIN`, `COMMIT`): a wait past the busy timeout
    is `StoreBusy`, or `OutOfTime` where the work's own time was that timeout (`timed`,
    `_ran_out`)."""
    try:
        return connection.execute(sql)
    except sqlite3.Error as error:
        busy = _busy(error)
        if busy is None:
            raise
        raise _ran_out(busy, timed) from None


def _read_into(connection: sqlite3.Connection, db: Session, reads: Sequence[Read]) -> None:
    """Each of an opening's `reads`, in its order, on SQLite: the session's `reads`, and their
    rows its `found`."""
    db.reads = tuple(reads)
    for read in reads:
        cursor = connection.execute(read.statement("sqlite"), read.params)
        db.found.append([dict(row) for row in cursor.fetchall()])


@contextmanager
def _immediate(
    connection: sqlite3.Connection, timed: frozenset[str] = frozenset()
) -> Iterator[None]:
    """A SQLite transaction that takes the database's write lock up front (`BEGIN IMMEDIATE`,
    waited for the busy timeout at most): committed when the block ends, unless its session
    committed already (`SqliteSession.commit_with`), and rolled back when it raises, unless
    it committed."""
    _sqlite(connection, "BEGIN IMMEDIATE", timed)
    try:
        yield
        if connection.in_transaction:
            _commit(connection, timed)
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def _commit(
    connection: sqlite3.Connection, timed: frozenset[str], session: Session | None = None
) -> None:
    """Commit a SQLite transaction, between the fail points of a commit."""
    if failpoints.ENABLED:
        failpoints.hit("db.commit.before")
    if session is not None:
        session.commit_started = True
    _sqlite(connection, "COMMIT", timed)
    if session is not None:
        session.committed = True
    if failpoints.ENABLED:
        failpoints.hit("db.commit.after")


def _text_or_bytes(raw: bytes) -> str | bytes:
    """A text value SQLite holds, as text where it is UTF-8 (as the driver reads it), else as
    its bytes (`Session.text_as_found`)."""
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return raw


class SqliteSession(Session):
    kind = "sqlite"

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        exclusive: bool = False,
        backend: Backend | None = None,
        timed: frozenset[str] = frozenset(),
    ):
        self.connection = connection
        self.exclusive = exclusive
        self.backend = backend
        # The waits of it that its work's own time bounds (`_instant_bounds`): run out, each is
        # that time's (`OutOfTime`), not a busy store's.
        self.timed = timed
        self._fresh()
        # When its `commit_with` committed, on the process's clock (`clock.perf_counter`): the
        # end of its hold of the database's write lock (`_lock_timed`). None until then.
        self.released: float | None = None

    def all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        if self.committed:
            raise RuntimeError("this session has committed: nothing more runs on it")
        if failpoints.ENABLED:
            failpoints.hit("db.statement.before", sql=sql)
        try:
            rows = [dict(row) for row in self.connection.execute(sql, tuple(params)).fetchall()]
        except sqlite3.DatabaseError as error:
            refused = (None if self.backend is None else self.backend.refuse(error)) or _busy(error)
            if refused is None:
                raise
            raise _ran_out(refused, self.timed) from None
        if failpoints.ENABLED:
            failpoints.hit("db.statement.after", sql=sql)
        return rows

    def commit_with(
        self, inserts: Sequence[Write] | Writes, returning: str
    ) -> list[dict[str, Any]]:
        """Each write in its turn, in process, then `COMMIT` (`Session.commit_with`): each
        refusal's predicate read first, once; the guard's write next, its count read (ADR-0037
        section 2, point 5); then the others in their order, a write conditioned on the guard or
        a refusal skipped (0) where it does not hold, as Postgres's statement writes nothing of
        it; the counts held (`_judged`) before `COMMIT`, a list refused rolled back by the
        session's block. The session's transaction ends here, as Postgres's does, so that
        nothing its caller does after it is in it, nor takes it back."""
        if self.committed:
            raise RuntimeError("this session has committed: nothing more runs on it")
        if not self.connection.in_transaction:
            raise RuntimeError("a write sent as a session's last step is one transaction's")
        writes, returning = self._sent(inserts, returning)
        items = writes.writes
        if not items:
            _commit(self.connection, self.timed, self)
            self.released = clock.perf_counter()
            self.counts = []
            return []
        last = len(items) - 1
        main = items[last].sql() + (f" RETURNING {returning}" if returning else "")
        if failpoints.ENABLED:
            failpoints.hit("db.statement.before", sql=main)
        counts = [0] * len(items)
        rows: list[dict[str, Any]] = []
        guard = writes.guard
        try:
            holds: dict[str, bool] = {}
            for fact, group in writes.refusals.items():
                refusal = items[group[0]].when
                assert isinstance(refusal, Refusal)  # a write `refusals` lists has one
                read = self.connection.execute(
                    f"SELECT CASE WHEN ({refusal.sql}) THEN 1 ELSE 0 END", refusal.params
                )
                holds[fact] = bool(read.fetchone()[0])
            order = [] if guard is None else [guard]
            order += [n for n in range(len(items)) if n != guard]
            for n in order:
                write = items[n]
                if (
                    write.when == GUARD
                    and guard is not None
                    and counts[guard] != items[guard].count
                ):
                    continue  # the guard is short: what it conditions writes nothing
                if isinstance(write.when, Refusal) and not holds[write.when.fact]:
                    continue
                if n == last and returning:
                    rows = [
                        dict(row)
                        for row in self.connection.execute(main, write.params()).fetchall()
                    ]
                    counts[n] = len(rows)
                else:
                    counts[n] = self.connection.execute(write.sql(), write.params()).rowcount
        except sqlite3.DatabaseError as error:
            refused = (None if self.backend is None else self.backend.refuse(error)) or _busy(error)
            if refused is None:
                raise
            raise _ran_out(refused, self.timed) from None
        self.counts = counts
        self.fenced = _judged(writes, counts)  # raised: the session's block rolls it back
        _commit(self.connection, self.timed, self)
        self.released = clock.perf_counter()
        return self._filled(rows)

    def columns(self, table: str) -> set[str]:
        return {row["name"] for row in self.all(f"PRAGMA table_info({table})")}

    @contextmanager
    def text_as_found(self) -> Iterator[None]:
        # SQLite keeps whatever bytes a text column is given, and its driver raises on reading
        # bytes that are not UTF-8 (`OperationalError`): here they read as the bytes they are.
        before = self.connection.text_factory
        self.connection.text_factory = _text_or_bytes
        try:
            yield
        finally:
            self.connection.text_factory = before

    def indexes(self, table: str) -> set[str]:
        return {row["name"] for row in self.all(f"PRAGMA index_list({table})")}

    def relations(self, names: Sequence[str]) -> set[str]:
        if not names:
            return set()
        marks = ", ".join("?" for _ in names)
        rows = self.all(
            "SELECT name FROM sqlite_master "
            f"WHERE type IN ('table', 'index') AND name IN ({marks})",
            list(names),
        )
        return {row["name"] for row in rows}


# A kept connection, and the file it opened (`_file_of`; None when that is not known).
_Kept = tuple[sqlite3.Connection, tuple[int, int] | None]

# SQLite's setting that keeps a connection from folding its log into the file when it closes
# (`SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE`), and a connection's way to set it (Python 3.12 or later).
# Without it a store keeps no connection between its sessions (`_SqlitePool`).
_NO_FOLD_ON_CLOSE: int | None = getattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", None)
KEEPS_SQLITE_CONNECTIONS = _NO_FOLD_ON_CLOSE is not None and hasattr(
    sqlite3.Connection, "setconfig"
)


def _file_of(path: str) -> tuple[int, int] | None:
    """Which file is at `path` (its device and inode), None when none is."""
    try:
        found = os.stat(path)
    except OSError:
        return None
    return (found.st_dev, found.st_ino)


def _live_file(path: str) -> tuple[int, int] | None:
    """The file at `path` with a -shm beside it (`_file_of`), None when either is missing: the
    file a kept connection may still be lent on, and fold its log into."""
    return _file_of(path) if os.path.exists(f"{path}-shm") else None


def _release(kept: _Kept, here: tuple[int, int] | None) -> None:
    """Close a kept connection: as SQLite closes one (the last to close folds the log into the
    file and deletes the -wal and -shm) while the file it opened is the one at the path with its
    -shm beside it (`here`), and otherwise without folding anything into the file. A file
    replaced under the store in place, its -wal and -shm deleted, is the same file to SQLite,
    which would write the old log into the new content: the log stays where it was."""
    connection, opened = kept
    if KEEPS_SQLITE_CONNECTIONS and (opened is None or opened != here):
        with suppress(sqlite3.Error):
            connection.setconfig(_NO_FOLD_ON_CLOSE, True)  # type: ignore[attr-defined]
    connection.close()


def _close_kept(path: str, connections: list[_Kept]) -> None:
    """Close the connections of the list (`_release`), and keep none."""
    here = _live_file(path)
    while connections:
        _release(connections.pop(), here)


class _SqlitePool:
    """The connections a SQLite file store keeps open between its sessions, so that a session
    pays neither for opening one (and setting its journal mode) nor for closing it: closing the
    last connection to a WAL database folds the log into the file and deletes the -wal and -shm
    beside it, which the next session's connection makes again. A connection is lent to one
    session at a time (any thread, so it is made with `check_same_thread=False`) and given back
    when the session ends: kept, `SQLITE_IDLE_KEPT` at most, unless the session raised SQLite's
    own error (a connection that failed is not lent again), its database is not in WAL mode, or
    the pool was closed. `close`, or the collection of the pool, closes every idle connection
    (Python 3.13 warns of one left open). Where SQLite cannot be told to close a connection
    without folding its log (`KEEPS_SQLITE_CONNECTIONS`: Python 3.11), nothing is kept, and each
    session has a connection of its own, as before any was kept.

    A kept connection holds the file it opened, and SQLite's state of that file (the -shm it
    mapped, the -wal it opened) is one for every connection of the process to the same file. So
    a connection is lent again, or folds its log on closing, only while the file at the path is
    the one it opened and a -shm is beside it (there is one while any connection has the file
    open): a database moved, replaced or deleted under the store, or its -wal and -shm deleted,
    and the connections kept on it are closed at once without folding anything into what is at
    the path (`_release`), each one lent at the time as it is given back; the session is given
    one made now, to whatever is at the path, as each session was before any was kept. The
    commits only the deleted -wal held are lost, as they would be with any SQLite database."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._idle: list[_Kept] = []
        self._guard = threading.Lock()
        self._closed = not KEEPS_SQLITE_CONNECTIONS
        self._finalizer = weakref.finalize(self, _close_kept, path, self._idle)

    def take(self, waited: float) -> tuple[_Kept, bool]:
        """A connection, with the file it opened, and whether it was made now (waiting `waited`
        seconds at most for a lock: its busy timeout) rather than kept (the session sets its
        own)."""
        here = _live_file(self.path)
        with self._guard:
            changed = [kept for kept in self._idle if kept[1] != here]
            self._idle[:] = [kept for kept in self._idle if kept[1] == here]
            kept = self._idle.pop() if self._idle else None
        for gone in changed:
            _release(gone, here)
        if kept is not None:
            return kept, False
        # Which file it opened: the one at the path before and after it was opened, or not known
        # (the file replaced meanwhile), and then the connection is not kept.
        before = _file_of(self.path)
        made = sqlite3.connect(
            self.path, timeout=waited, isolation_level=None, check_same_thread=False
        )
        made.row_factory = sqlite3.Row
        after = _file_of(self.path)
        return (made, before if before == after else None), True

    def give(self, kept: _Kept, keep: bool) -> None:
        """Take back a connection a session is done with: kept for the next session if `keep`,
        it is out of any transaction (each session ends its own; closing ends one left open),
        on the file at the path and there is room; closed otherwise (`_release`)."""
        here = _live_file(self.path)
        if keep and kept[1] is not None and kept[1] == here and not kept[0].in_transaction:
            with self._guard:
                if not self._closed and len(self._idle) < SQLITE_IDLE_KEPT:
                    self._idle.append(kept)
                    return
        _release(kept, here)

    def close(self) -> None:
        """Close every idle connection; from now on each connection given back is closed."""
        with self._guard:
            self._closed = True
            idle = self._idle[:]
            self._idle.clear()
        self._finalizer.detach()
        _close_kept(self.path, idle)


def _wal_found(path: str) -> bool:
    """Whether a write-ahead log with frames in it is beside the SQLite file at `path`."""
    try:
        return os.stat(f"{path}-wal").st_size > 0
    except FileNotFoundError:
        return False


class SqliteBackend(Backend):
    kind = "sqlite"

    def __init__(
        self,
        path: str,
        *,
        schema: str,
        migration: Migration,
        baseline: Baseline,
        read_only: bool = False,
        migrate: bool = False,
        first_rows: FirstRows = lambda db, found, initial: (),
        bounds: Bounds | None = None,
    ):
        self.path = path
        self.read_only = read_only
        self.baseline = baseline
        self.bounds = bounds or _bounds()
        self._lock = threading.RLock()  # serialises access to the shared in-memory connection
        # Whether an attempt to truncate the log left it incomplete since the last that
        # completed (`retry_wal`), and how many have: a completed attempt clears it only when
        # none was found incomplete after it began.
        self._wal_lock = threading.Lock()
        self._wal_held = False
        self._wal_incomplete = 0
        # A file store's kept connections (`_SqlitePool`); a read-only open keeps none.
        self._pool: _SqlitePool | None = None
        if read_only:
            self._memory = None
            manifest = _found_layout(path, baseline, self.bounds)
            if manifest is None:
                raise MendariError(baseline.missing)
            self.manifest = manifest
            return
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._memory = (
            sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
            if path == ":memory:"
            else None
        )
        if self._memory is None:
            self._pool = _SqlitePool(path)
            # A log beside the file before this store wrote to it outlived the last close of a
            # store whose note died with it (another connection, a reader of another process,
            # kept it): it may hold what that store erased, so it is held for `retry_wal`.
            self._wal_held = _wal_found(path)
        try:
            self._open(schema, migration, baseline, migrate, first_rows)
        except BaseException:
            self.close()
            raise

    def _open(
        self,
        schema: str,
        migration: Migration,
        baseline: Baseline,
        migrate: bool,
        first_rows: FirstRows,
    ) -> None:
        """Make, mark or migrate the store's schema, or find it current (`_open_schema`)."""
        ddl = schema.format(
            real="REAL",
            serial="INTEGER PRIMARY KEY AUTOINCREMENT",
            blob="BLOB",
            pending_agent="agent_id",
        )
        # IMMEDIATE, the schema lock: one process makes, marks or migrates the schema at a time,
        # and a schema is made and marked (or migrated and marked again) in one transaction or
        # not at all, waited for SCHEMA_LOCK_WAIT_S at most (with the lock's bound on). An older
        # store not told to migrate is left as it was: nothing is run.
        lock_s = self.bounds.lock_s
        if failpoints.ENABLED:
            failpoints.hit("db.session.open", backend=self, lock=True)
        opening = self._connect(max(SCHEMA_LOCK_WAIT_S, lock_s) if lock_s else None, opening=True)
        with opening as (connection, timed):
            _sqlite(connection, "BEGIN IMMEDIATE", timed)
            try:
                db = SqliteSession(connection, exclusive=True)

                def run_ddl(statements: Sequence[str]) -> None:
                    for statement in statements:
                        db.all(statement)

                found, self.refusal, self.manifest = _open_schema(
                    db,
                    self.kind,
                    baseline,
                    _statements(ddl),
                    run_ddl,
                    migration,
                    migrate=migrate,
                    first_rows=first_rows,
                )
                if failpoints.ENABLED:
                    failpoints.hit("db.commit.before")
                connection.execute("COMMIT")
                if failpoints.ENABLED:
                    failpoints.hit("db.commit.after")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        if self.refusal is None and found is not None and found < baseline.version:
            self.migrated = (found, baseline.version)

    @contextmanager
    def _connect(
        self, busy_s: float | None = None, *, opening: bool = False
    ) -> Iterator[tuple[sqlite3.Connection, frozenset[str]]]:
        """A connection whose waits for a lock are bounded: `busy_s`, else the lock's bound, or
        `within`'s instant where that comes first; and the waits of it that its work's own time
        bounds (`_instant_bounds`: its lock's, or none), which run out as `OutOfTime`. The
        in-memory database is one connection, which a session holds whole: another waits for
        it as long, at most. A file store's connection is one it keeps (`_SqlitePool`), its
        busy timeout set for this session; once the store is closed (or where it keeps none), one
        made for the session and closed after it. A read-only store's is made for the session
        (`_read_file`)."""
        own_s, left = busy_s or self.bounds.sqlite_busy_s, _left()
        waited = _at_most(own_s, left)  # `within`'s instant
        timed = frozenset({"lock"}) if _instant_bounds(left, own_s) else frozenset()
        if self._memory is not None:
            if not self._lock.acquire(timeout=waited):
                raise _ran_out(StoreBusy("lock"), timed)
            try:
                self._memory.row_factory = sqlite3.Row
                yield self._memory, timed
            finally:
                self._lock.release()
            return
        if self.read_only:
            with _read_file(self.path, waited) as connection:
                connection.execute("PRAGMA query_only=1")  # and `mode=ro` or `immutable`
                yield connection, timed
            return
        pool = self._pool or _SqlitePool(self.path)
        if pool is not self._pool:
            pool.close()  # the store is closed: the connection is closed after the session
        kept, made = pool.take(waited)
        connection = kept[0]
        reusable = False
        try:
            if not made:
                # As `sqlite3.connect(timeout=...)` sets it: the seconds in whole milliseconds.
                # A setting of the connection alone, which reads nothing of the file.
                connection.execute(f"PRAGMA busy_timeout = {int(waited * 1000)}")
            wal = True
            if self.refusal is not None:
                # A store this process writes nothing to: the connection refuses writes, and
                # the journal mode is left as it is (every Mendari database is WAL already).
                connection.execute("PRAGMA query_only=1")
            elif made:
                # This is a connection setting. Some builds leave the old bytes in freed
                # page space by default, even after the WAL has been checkpointed. Require
                # full overwriting on each file writer, including a replacement in the pool.
                # A prior frame in the WAL or a backup can still hold the earlier page.
                cleared = _sqlite(connection, "PRAGMA secure_delete=ON", timed).fetchone()
                if cleared is None or cleared[0] != 1:
                    raise MendariError("SQLite did not enable secure_delete for this file")
                # WAL is persistent. Check a non-WAL file (for example a restored backup)
                # before changing even its journal mode. The locked open checks again.
                if (
                    opening
                    and kept[1] is not None
                    and _sqlite(connection, "PRAGMA journal_mode", timed).fetchone()[0] != "wal"
                ):
                    _sqlite(connection, "BEGIN", timed)
                    try:
                        check_baseline(SqliteSession(connection, timed=timed), self.baseline)
                    finally:
                        connection.execute("ROLLBACK")
                wal = _sqlite(connection, "PRAGMA journal_mode=WAL", timed).fetchone()[0] == "wal"
                connection.execute(f"PRAGMA journal_size_limit = {SQLITE_WAL_KEPT_BYTES}")
            try:
                yield connection, timed
            except sqlite3.Error:
                raise  # SQLite's own error: the connection is not lent again
            except BaseException:
                reusable = wal
                raise
            reusable = wal  # a database not in WAL mode keeps no -shm to tell it is still there
        finally:
            pool.give(kept, reusable)

    @_observed
    @contextmanager
    def session(
        self,
        *,
        exclusive: bool,
        long: bool = False,
        reads: str | Sequence[Read] | None = None,
        counter: bool = False,
    ) -> Iterator[Session]:
        # `long` changes nothing here: SQLite has no statement or idle bound. Nor does `counter`:
        # its connections are not pooled by kind, and a plain session's writes commit as each
        # runs, a counter's as any other's.
        if reads is not None and not isinstance(reads, str):
            reads = tuple(reads)
        stamped = counter and not exclusive and isinstance(reads, tuple)  # sent with COMMIT
        if reads is not None and not exclusive and not stamped:
            raise ValueError("an opening read is an exclusive session's")
        if counter and exclusive:
            raise ValueError("a counter's session is never an exclusive one")
        if exclusive and self.read_only:
            raise MendariError("this database was opened read-only: nothing is written to it")
        if exclusive and self.refusal is not None:
            raise self.refusal
        if failpoints.ENABLED:
            failpoints.hit("db.session.open", backend=self, lock=exclusive)
        with self._connect() as (connection, timed):
            if self.refusal is not None and self._memory is not None:
                connection.execute("PRAGMA query_only=1")  # fenced since it was opened
            before = connection.total_changes
            if stamped:  # its writes kept together and sent with `COMMIT` (`commit_with`)
                with _immediate(connection, timed):
                    counted = SqliteSession(connection, backend=self, timed=timed)
                    assert isinstance(reads, tuple)  # `stamped` says so
                    _read_into(connection, counted, reads)
                    yield counted
                if connection.total_changes > before:  # committed, and it wrote
                    _wrote()
                return
            if not exclusive:
                try:
                    yield SqliteSession(connection, backend=self, timed=timed)
                finally:
                    # Each write of a plain session commits as it runs: one that ran is kept,
                    # whatever the session does after it (`kept`).
                    if connection.total_changes > before:
                        _wrote()
                return
            # IMMEDIATE takes the write lock up front so hash-chain appends are serialised.
            asked = clock.perf_counter()
            granted: float | None = None
            db: SqliteSession | None = None
            try:
                with _immediate(connection, timed):
                    granted = clock.perf_counter()
                    db = SqliteSession(connection, exclusive=True, backend=self, timed=timed)
                    if isinstance(reads, str):  # in process: no round trip to save
                        found = connection.execute(reads).fetchone()
                        db.opened = None if found is None else dict(found)
                    elif reads is not None:  # a converted session: its head, then its reads
                        db.converted = True
                        anchor = self.baseline.anchor
                        columns, source = head_read(self.kind, anchor)  # type: ignore[arg-type]
                        head = connection.execute(f"SELECT {columns} {source}").fetchone()
                        if head is not None:
                            db.head_rows[anchor] = dict(head)
                        _read_into(connection, db, reads)
                    yield db
                    db._flushed()
            finally:
                if self.times_lock:
                    self._lock_timed(asked, granted, db)
            if connection.total_changes > before:  # committed, and it wrote
                _wrote()

    def _lock_timed(self, asked: float, granted: float | None, db: SqliteSession | None) -> None:
        """What an exclusive session waited for the database's write lock and held it
        (`_lock_timed`), on the process's clock: from asking to its grant, then to its commit
        (`commit_with`'s, `released`) or the session's end. One the lock refused (its busy
        timeout run out) waited until then, and held nothing."""
        now = clock.perf_counter()
        if granted is None:
            _lock_timed(self.kind, now - asked, None)
            return
        released = db.released if db is not None and db.released is not None else now
        _lock_timed(self.kind, granted - asked, released - granted)

    @_observed
    @contextmanager
    def atomic(self) -> Iterator[SqliteSession]:
        if self.read_only:
            raise MendariError("this database was opened read-only: nothing is written to it")
        if self.refusal is not None:
            raise self.refusal
        if failpoints.ENABLED:
            failpoints.hit("db.session.open", backend=self, lock=True)
        with self._connect() as (connection, timed):
            before = connection.total_changes
            with _immediate(connection, timed):
                yield SqliteSession(connection, backend=self, timed=timed)
            if connection.total_changes > before:  # committed, and it wrote
                _wrote()

    @contextmanager
    def unchained(
        self, reads: Sequence[Read] = (), *, alone: str | None = None, after: int = 0
    ) -> Iterator[Session]:
        # One `BEGIN IMMEDIATE` transaction, as `atomic`'s: SQLite has one writer at a time, so
        # it is alone with every name already.
        with self.atomic() as db:
            _read_into(db.connection, db, tuple(reads))
            yield db

    def _fenced_by(self, error: BaseException) -> bool:
        # The only trigger of a store is its fence, which refuses with RAISE(ROLLBACK).
        return (
            isinstance(error, sqlite3.IntegrityError)
            and getattr(error, "sqlite_errorname", "") == "SQLITE_CONSTRAINT_TRIGGER"
        )

    def _read_only_refusal(self, error: BaseException) -> bool:
        return getattr(error, "sqlite_errorname", "").startswith("SQLITE_READONLY")

    @_observed
    @contextmanager
    def snapshot(self, *, long: bool = False) -> Iterator[Session]:
        if failpoints.ENABLED:
            failpoints.hit("db.session.open", backend=self, lock=False)
        with self._connect() as (connection, timed):
            # Deferred: the first read starts the read transaction, and every read after it is
            # of that snapshot (WAL), while writers commit beside it. The in-memory database's
            # one connection is held for the whole session (`_connect`).
            connection.execute("BEGIN")
            try:
                yield SqliteSession(connection, backend=self, timed=timed)
            finally:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")

    def ping(self, sql: str, timeout_s: float) -> list[dict[str, Any]]:
        if self._memory is not None:
            if not self._lock.acquire(timeout=timeout_s):
                raise TimeoutError("the in-memory database stayed busy")
            try:
                self._memory.row_factory = sqlite3.Row
                return [dict(row) for row in self._memory.execute(sql).fetchall()]
            finally:
                self._lock.release()
        # `mode=rw` (or `ro`) opens the file only if it is there: a plain connect would create an
        # empty database in its place.
        mode = "ro" if self.read_only else "rw"
        uri = f"{Path(self.path).resolve().as_uri()}?mode={mode}"
        connection = sqlite3.connect(uri, uri=True, timeout=timeout_s, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in connection.execute(sql).fetchall()]
        finally:
            connection.close()

    def truncate_wal(self, *, wait: bool) -> bool | None:
        if self._memory is not None or self.read_only or self.refusal is not None:
            return None
        began = self._wal_incomplete
        if wait:
            try:
                truncated = self._checkpoint(wait=True)
            except Exception:
                self._wal_settled(began, truncated=False)
                raise
            attempt = "purge"
        else:
            truncated = self._unwaited("after an erasure")
            attempt = "erasure"
        self._wal_settled(began, truncated=truncated)
        count_wal_truncation(truncated, attempt)
        return truncated

    def retry_wal(self) -> bool | None:
        if self._memory is not None or self.read_only or self.refusal is not None:
            return None
        with self._wal_lock:
            if not self._wal_held:
                return None
            began = self._wal_incomplete
        truncated = self._unwaited("on its retry")
        self._wal_settled(began, truncated=truncated)
        count_wal_truncation(truncated, "retry")
        return truncated

    def _unwaited(self, when: str) -> bool:
        """One truncating checkpoint that waits for no other connection: whether it completed.
        It runs after the erasure it follows committed: an error here (a disk that fails) must
        not turn that answer into a 500, so it is incomplete, logged by its type."""
        try:
            return self._checkpoint(wait=False)
        except Exception as error:
            _logger.warning(
                "mendari.store.wal_truncations: the write-ahead log was not truncated %s (%s); "
                "the server's retry, the next purge or the store's last close folds it in",
                when,
                type(error).__name__,
            )
            return False

    def _wal_settled(self, began: int, *, truncated: bool) -> None:
        """What an attempt that began when `began` attempts had been incomplete leaves held: an
        incomplete one holds the log for `retry_wal`; a completed one releases it unless another
        was found incomplete meanwhile (whose frames this one may have come before)."""
        with self._wal_lock:
            if not truncated:
                self._wal_incomplete += 1
                self._wal_held = True
            elif self._wal_incomplete == began:
                self._wal_held = False

    def _checkpoint(self, *, wait: bool) -> bool:
        """One `PRAGMA wal_checkpoint(TRUNCATE)`: whether it completed."""
        with self._connect() as (connection, timed):
            if not wait:
                # This attempt alone: the next session to take the connection sets its own.
                _sqlite(connection, "PRAGMA busy_timeout = 0", timed)
            # A checkpoint kept from completing (a reader's snapshot, another writer, a busy
            # wait that ran out) is SQLite's row `(1, ...)`, never its error.
            row = _sqlite(connection, "PRAGMA wal_checkpoint(TRUNCATE)", timed).fetchone()
        return bool(row[0] == 0)

    def compact(self) -> bool:
        if self._memory is not None or self.read_only or self.refusal is not None:
            raise MendariError("only a SQLite file this process writes to is compacted")
        with self._connect() as (connection, timed):
            _sqlite(connection, "VACUUM", timed)
        return self.truncate_wal(wait=True) is True

    def close(self) -> None:
        if self._memory is not None:
            self._memory.close()
        if self._pool is not None:
            # The last connection to close folds the log into the file and deletes the -wal and
            # -shm, if they are still the file's (`_release`).
            self._pool.close()
            self._pool = None


# What `_pg_sql` reads of a statement: a quoted string, a comment (`--` to the line's end, `/*` to
# `*/`), each to the statement's end where nothing closes it, a `?` and a `%`. Nothing else of it
# is looked at, so a statement is read by the expression's engine and never a character at a time
# in Python: every statement passes here, the chain's write under its lock among them.
_PG_MARKS = re.compile(r"'[^']*(?:''[^']*)*'?|--[^\n]*\n?|/\*.*?(?:\*/|\Z)|\?|%", re.DOTALL)


def _pg_sql(sql: str, has_params: bool) -> str:
    """Translate SQLite `?` bind placeholders to psycopg `%s`, ignoring `?` inside single-quoted
    string literals and SQL comments, and escaping literal `%` when parameters are supplied."""

    def translated(found: re.Match[str]) -> str:
        text = found[0]
        if text == "?":
            return "%s"
        return text.replace("%", "%%") if has_params else text

    return _PG_MARKS.sub(translated, sql)


class PostgresSession(Session):
    kind = "postgres"

    def __init__(
        self,
        connection: Any,
        *,
        exclusive: bool = False,
        backend: Backend | None = None,
        client_s: float | None = None,
        timed: frozenset[str] = frozenset(),
    ):
        self.connection = connection
        self.exclusive = exclusive
        self.backend = backend
        # How long one statement is waited for on the client (`_WATCHDOG`; None: as long as
        # it takes): its bound on the server and the client's margin.
        self.client_s = client_s
        # The waits of its transaction that its work's own time bounds (`_instant_bounds`: its
        # lock's, its statements'): run out on the server, each is that time's (`OutOfTime`).
        # A server that stops answering is the store's, whatever its bound (`_WATCHDOG`).
        self.timed = timed
        # Whether a statement of it changed the database (its command tag, `_changes`): its
        # transaction, once committed, is part of what the request kept (`kept`).
        self.changed = False
        # Statements sent with the next one, in its round trip: an open's raise of its bounds
        # where it starts to change the schema (`Bounds.changing`), which so adds no round trip
        # under the chain's lock. A statement with parameters cannot carry them (Postgres takes
        # one statement with parameters at a time): they are sent on their own before it then.
        self.carry: str | None = None
        # The last statement sent on this session, so a migration that times out waiting for a
        # table lock can name the table it waited for (`migration_waited`).
        self.last_sql: str = ""
        self._fresh()
        # The server's bound on one statement (0: off), which a write sent with `COMMIT` is
        # armed for twice on the client (`commit_with`).
        self.statement_s = 0.0
        # The server's time at the end of a write sent with `COMMIT`, in seconds, where the
        # write gave it (`commit_with`, its `ended` column): the lock's hold, measured there.
        self.ended: float | None = None
        # Whether that write's round trip was cut before its answer was read (`commit_with`):
        # then how long the server held the lock is not known (`_lock_timed`).
        self.cut = False

    def all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        if self.committed:
            # Its transaction, and the chain's lock with it, ended at `commit_with`: a statement
            # now would run on the connection alone, outside both.
            raise RuntimeError("this session has committed: nothing more runs on it")
        if failpoints.ENABLED:
            failpoints.hit("db.statement.before", sql=sql)
        bound = tuple(params)
        rows = self._execute(_pg_sql(sql, bool(bound)), bound)
        if failpoints.ENABLED:
            failpoints.hit("db.statement.after", sql=sql)
        return rows

    def _execute(
        self, sql: str, params: tuple[Any, ...] | None = None, *, last: bool = False
    ) -> list[dict[str, Any]]:
        """Run a statement as Postgres takes it (`%s` placeholders: `all` translates its `?`;
        None: none to look for), ended on the client past `client_s`: a session's own `BEGIN`
        comes here as it is. `last`: `sql` is several statements, and the rows are the last
        one's (an opening read, sent with `BEGIN`)."""
        import psycopg

        self.last_sql = sql

        carried, self.carry = self.carry, None
        if carried is not None and params:
            self._execute(carried)
            carried = None
        if carried is not None:
            sql, params = f"{carried}; {sql}", None
        armed = None if self.client_s is None else _WATCHDOG.arm(self.connection, self.client_s)
        try:
            cursor = self.connection.execute(sql, params)
            while (carried is not None or last) and cursor.nextset():
                pass  # the statement's own result, the last: psycopg begins at the first
        except psycopg.Error as error:
            if armed is not None and _WATCHDOG.disarm(armed):
                raise StoreBusy("statement") from None  # the server stopped answering
            refused = (None if self.backend is None else self.backend.refuse(error)) or _busy(error)
            if refused is None:
                raise
            raise _ran_out(refused, self.timed) from None
        if armed is not None and _WATCHDOG.disarm(armed):
            # Answered as its bound ran out: the connection is gone, and its transaction with it.
            raise StoreBusy("statement")
        if not self.changed and _changes(cursor.statusmessage):
            self.changed = True
        return list(cursor.fetchall()) if cursor.description else []

    def commit_with(
        self, inserts: Sequence[Write] | Writes, returning: str
    ) -> list[dict[str, Any]]:
        """The writes in one data-modifying `WITH` and `COMMIT`, in one pipeline with one Sync
        at its end, so that no answer comes back until `COMMIT` has answered and the chain's
        lock is held for that round trip alone (ADR-0033). The statement's main query reads
        how many rows each write wrote, the last write's first and then the others in their
        order (the order Postgres ran a `WITH`'s inserts in when its main statement was the
        last insert and none read the others), holds them (`_checked_sql`: a count not one
        `Writes` admits raises before `COMMIT`, which the pipeline then skips, the transaction
        left aborted until the session's block rolls it back: `ChainWriteDiverged` or
        `ChainWriteRefused`, nothing kept), and then reads the server's time (`ended`): the
        lock's hold, measured there once every write has run (`_lock_timed`). A list of no
        writes is `COMMIT` alone.

        A connection already closed sends nothing: `StoreBusy("statement")`, nothing kept. The
        round trip is armed on the client for what the server may take for it, the bounds of
        the statement and of `COMMIT`, and the client's margin. A refusal the server answered
        is raised as `all` raises it. A round trip cut before its answer was read (the watchdog
        shut its socket, the connection was lost) is looked up by the transaction's id and
        backend, which the session's opening read gave (`opened`: `xid`, `pid`;
        `PostgresBackend.outcome`): committed, the session has committed; aborted,
        `StoreBusy("statement")`, nothing kept; not to be told, the driver's error, as a cut
        `COMMIT` is. A write found committed so has no counts to read (`counts` None). The fail
        points `db.commit.before`, `db.commit.sent` (sent in full, its answer not yet read;
        `session`) and `db.commit.after` are reached as a commit's are."""
        import psycopg
        from psycopg import generators

        if self.committed:
            raise RuntimeError("this session has committed: nothing more runs on it")
        writes, returning = self._sent(inserts, returning)
        if not writes.writes:
            if failpoints.ENABLED:
                failpoints.hit("db.commit.before")
            self.commit_started = True
            with _watched(self.connection, self.client_s):
                self.connection.commit()
            self.committed, self.counts = True, []
            if failpoints.ENABLED:
                failpoints.hit("db.commit.after")
            return []
        main = writes.writes[-1].sql()
        if failpoints.ENABLED:
            failpoints.hit(
                "db.statement.before", sql=f"{main} RETURNING {returning}" if returning else main
            )
        sql, params = _written_with(writes, returning)
        bound = tuple(params)
        if failpoints.ENABLED:
            failpoints.hit("db.commit.before")
        if self.connection.closed:  # lost since its last answer: nothing of the write leaves
            raise StoreBusy("statement")
        self.last_sql = sql
        both = _client_s(2 * self.statement_s) if self.statement_s else None
        armed = None if both is None else _WATCHDOG.arm(self.connection, both)
        rows: list[dict[str, Any]] = []
        try:
            self.commit_started = True
            with self.connection.pipeline():
                cursor = self.connection.execute(_pg_sql(sql, bool(bound)), bound)
                self.connection.execute("COMMIT")
                # Sent in full now (nothing more when the socket took it all, as it takes a small
                # write's): psycopg sends a pipeline's commands only as far as the socket takes
                # them at once, and a large write's rest would leave with the Sync.
                self.connection.wait(generators.send(self.connection.pgconn))
                if failpoints.ENABLED:
                    failpoints.hit("db.commit.sent", session=self)
            rows = list(cursor.fetchall()) if cursor.description else []
        except (psycopg.Error, StoreBusy) as error:
            cut = armed is not None and _WATCHDOG.disarm(armed)
            armed = None
            # A wait that interrupts the pipeline itself is not the server's refusal.
            # COMMIT can already have left, so it needs the same lookup as a lost socket.
            interrupted = isinstance(error, StoreBusy)
            if not (interrupted or cut or _unanswered(error)):
                # The counts' own check (`_checked_sql`): raised before COMMIT, which the
                # pipeline skipped; the session's block rolls the transaction back.
                checked = _write_refused(error)
                if checked is not None:
                    raise checked from None
                refused = (None if self.backend is None else self.backend.refuse(error)) or _busy(
                    error
                )
                if refused is None:
                    raise
                raise _ran_out(refused, self.timed) from None
            self.cut = True  # its hold is not known: the look-up's time is no part of it
            outcome = self._outcome()
            if outcome == "aborted":
                raise StoreBusy("statement") from None  # nothing was kept: tried again
            if interrupted and (outcome is None or writes.guard is not None):
                # StoreBusy promises rollback. Without a reply the lookup cannot say
                # whether a committed guard wrote the effect or only its unfenced usage.
                raise RuntimeError("the outcome of the interrupted write is unknown") from error
            if outcome != "committed":
                raise  # not to be told: whether it committed is unknown, as for a cut COMMIT
        finally:
            if armed is not None:
                _WATCHDOG.disarm(armed)  # answered: what it says stands, whenever it came
        self.committed = self.changed = True
        items = writes.writes
        last = len(items) - 1
        if rows:
            self.ended = max(float(row["ended"]) for row in rows)
            self.counts = [int(rows[0][f"w{n}_count"]) for n in range(len(items))]
            self.fenced = _judged(writes, self.counts)  # as the statement held them
            if self.counts[last] == 0:
                rows = []  # the last write wrote nothing: its columns were NULL beside the counts
        if failpoints.ENABLED:
            failpoints.hit("db.commit.after")
        done = {f"w{n}_count" for n in range(len(items))} | {"checked", "ended"}
        rows = [{k: v for k, v in row.items() if k not in done} for row in rows]
        if not returning:
            return []
        return self._filled(rows)

    def _outcome(self) -> Literal["committed", "aborted"] | None:
        """What became of this session's transaction, whose `COMMIT` was sent and cut: by the id
        and backend its opening read gave; None without them."""
        opened = self.opened or {}
        xid, pid = opened.get("xid"), opened.get("pid")
        if xid is None or pid is None or not isinstance(self.backend, PostgresBackend):
            return None
        return self.backend.outcome(str(xid), int(pid))

    def columns(self, table: str) -> set[str]:
        rows = self.all(
            "SELECT a.attname AS column_name "
            "FROM pg_catalog.pg_attribute a "
            "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relname = ? "
            "AND a.attnum > 0 AND NOT a.attisdropped",
            (table,),
        )
        return {row["column_name"] for row in rows}

    def indexes(self, table: str) -> set[str]:
        rows = self.all(
            "SELECT indexname FROM pg_catalog.pg_indexes "
            "WHERE schemaname = current_schema() AND tablename = ?",
            (table,),
        )
        return {row["indexname"] for row in rows}

    def relations(self, names: Sequence[str]) -> set[str]:
        rows = self.all(
            "SELECT c.relname FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p', 'i', 'I') "
            "AND c.relname = ANY(?)",
            (list(names),),
        )
        return {row["relname"] for row in rows}


def _serving_layout(target: str, baseline: Baseline, bounds: Bounds) -> layout.Manifest | None:
    """One unlocked snapshot on a distinct serving URL, before connecting to the DDL URL.

    The server executes both reads in one repeatable transaction. A failed Sync
    cannot supply a catalog. This connection is disposable and never joins a pool.
    """
    import psycopg
    from psycopg.rows import dict_row

    connection = psycopg.connect(
        target,
        prepare_threshold=None,
        row_factory=dict_row,
        autocommit=True,
        **client_options(target, bounds, left=_left()),
    )
    try:
        left = _left()
        begin = bounds.begin("REPEATABLE READ, READ ONLY", left=left)
        statements: list[tuple[str, str, tuple[Any, ...]]] = [
            ("begin", part, ()) for part in begin.split("; ")
        ]
        statements.extend(
            (
                ("read", POSTGRES_CATALOG, ()),
                ("read", _SCHEMA_MARK, ([baseline.table],)),
                ("read_commit", "COMMIT", ()),
            )
        )
        rows = _pipelined(connection, statements, _client_s(bounds.statement(left=left)))
        return _checked_layout("postgres", baseline, _postgres_schema(rows[-3], rows[-2]))
    finally:
        connection.close()


class PostgresBackend(Backend):
    kind = "postgres"

    def __init__(
        self,
        url: str,
        migrate_url: str | None = None,
        *,
        schema: str,
        migration: Migration,
        lock_key: int,
        baseline: Baseline,
        read_only: bool = False,
        migrate: bool = False,
        first_rows: FirstRows = lambda db, found, initial: (),
        bounds: Bounds | None = None,
    ):
        self.lock_key = lock_key
        self.read_only = read_only
        self.baseline = baseline
        self.bounds = bounds = bounds or _bounds()
        import psycopg
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        if read_only:
            # Reached first, directly: a wrong URL or a missing database fails now, not after
            # the pool's timeout. The mark is read there, in one snapshot (REPEATABLE READ): a
            # schema and its mark commit together, so the snapshot holds both or neither. No
            # lock is taken: a reader never waits for a writer, even one in its own process.
            manifest = _found_layout(url, baseline, bounds)
            if manifest is None:
                raise MendariError(baseline.missing)
            self.manifest = manifest
        else:
            # Schema setup goes over the direct (unpooled) connection when one is given, as Neon
            # recommends for DDL; the advisory lock serialises concurrent cold starts, and the
            # schema is made and marked in one transaction or not at all.
            ddl = schema.format(
                real="DOUBLE PRECISION",
                serial="BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY",
                blob="BYTEA",
                pending_agent="left(agent_id, 256)",
            )
            # The open's first statement takes the schema's lock, waited for SCHEMA_LOCK_WAIT_S
            # at most, and from then on the open's waits for a table are the lock's bound: an
            # older store not told to migrate is left as it was (nothing is run but the read of
            # its mark), and a migration that waits longer for a table another transaction holds
            # is rolled back and the open refused (`migration_waited`).
            stage = ["schema lock"]
            opened_db: list[PostgresSession | None] = [None]
            # An open made `within` an instant (the break-glass's tries) waits for nothing
            # past it: the schema's lock, the connection, what the open runs.
            if failpoints.ENABLED:
                failpoints.hit("db.session.open", backend=self, lock=True)
            try:
                direct = migrate_url or url
                # Read the serving layout outside the lock and compare it with
                # the locked direct snapshot before any DDL. A concurrent
                # layout change can require a fresh open.
                serving = _serving_layout(url, baseline, bounds) if direct != url else None
                left = _left()
                with psycopg.connect(
                    direct,
                    prepare_threshold=None,
                    row_factory=dict_row,
                    autocommit=True,
                    **client_options(direct, bounds, left=left),
                ) as connection:
                    # The schema's lock and the open's reads of the mark and the catalog, in
                    # one round trip (`_schema_opening`): the reads have the ordinary statement's
                    # bound. Ended on the client too (`_WATCHDOG`): past the lock's wait and the
                    # reads' bound with the margin (the long read's bound from where the open
                    # changes the schema); with either bound off, the lock and the reads are two
                    # round trips, each ended past its own.
                    waits = bounds.schema_lock(left=left)
                    reads_s = bounds.statement(left=left)
                    statements = _statements(ddl)
                    read = _schema_opening(
                        connection,
                        bounds.opening(lock_key, left=left),
                        baseline,
                        waits,
                        reads_s,
                        stage,
                        migrate=migrate,
                    )
                    client_s = _client_s(reads_s)
                    try:
                        db = PostgresSession(connection, exclusive=True, client_s=client_s)
                        opened_db[0] = db
                        if direct != url and _checked_layout(self.kind, baseline, read) != serving:
                            raise layout.LayoutError("The direct and serving layouts must agree.")
                        changing = [False]

                        def change() -> None:
                            """From here the open changes the schema: the long read's bounds,
                            sent with its next statement (`carry`), in the same round trip."""
                            if changing[0]:
                                return
                            changing[0] = True
                            db.carry = bounds.changing(left=left)
                            db.client_s = _client_s(bounds.statement(long=True, left=left))

                        def run_ddl(statements: Sequence[str]) -> None:
                            change()
                            carried, db.carry = db.carry, None
                            script = "".join(statements)  # one script, one trip
                            db.last_sql = script
                            with _watched(connection, db.client_s):
                                connection.execute(f"{carried}; {script}" if carried else script)

                        def bound_waits() -> None:
                            stage[0] = "migration"
                            change()

                        found, self.refusal, self.manifest = _open_schema(
                            db,
                            self.kind,
                            baseline,
                            statements,
                            run_ddl,
                            migration,
                            migrate=migrate,
                            first_rows=first_rows,
                            bound_waits=bound_waits,
                            read=read,
                        )
                        if failpoints.ENABLED:
                            failpoints.hit("db.commit.before")
                        with _watched(connection, db.client_s):
                            connection.commit()
                        if failpoints.ENABLED:
                            failpoints.hit("db.commit.after")
                    except BaseException:
                        _roll_back(connection)
                        raise
            except (psycopg.Error, StoreBusy) as error:
                busy = error if isinstance(error, StoreBusy) else _busy(error)
                if busy is None:
                    raise
                if busy.wait == "lock" and stage[0] == "migration":
                    last_sql = "" if opened_db[0] is None else opened_db[0].last_sql
                    raise MendariError(
                        migration_waited(baseline, bounds.lock_s, table=_locked_table(last_sql))
                    ) from None
                if busy.wait == "lock" and stage[0] == "schema lock":
                    raise StoreBusy(
                        "lock",
                        f"the database is busy: another process held the schema's lock of "
                        f"{baseline.name} too long (a cold start, a migration)",
                    ) from None
                raise busy from None
            if self.refusal is None and found is not None and found < baseline.version:
                self.migrated = (found, baseline.version)

        # Its connections' name, as the store is opened (`connections_named`).
        named = _CONNECTION_NAME.get()

        def pool(size: int, name: str, connect_s: float | None = None, *, least: int = 1) -> Any:
            # Autocommit: each transaction begins with its own statement (`Bounds.begin`).
            # prepare_threshold=None: prepared statements break behind transaction-mode poolers
            # (Neon's pooled endpoint, PgBouncer).
            # `_checked`: Neon suspends idle compute and the server closes pooled connections,
            # so every connection is verified (one round trip) before use and replaced if dead,
            # and one whose server stopped answering is given up on the client.
            return ConnectionPool(
                url,
                min_size=least,
                max_size=size,
                max_idle=60,
                timeout=_connection_wait(bounds.connect_s if connect_s is None else connect_s),
                check=_checked,
                kwargs={
                    "row_factory": dict_row,
                    "prepare_threshold": None,
                    "application_name": named,
                    "autocommit": True,
                    **client_options(url, bounds),
                },
                name=name,
                open=True,
            )

        # Readers, writers and counters apart: a writer waiting for the chain's lock holds a
        # connection of the writers' pool, and a counter waiting for its row one of the
        # counters' (ADR-0036), never one a read needs, nor a counter one the chain does. A store
        # this process writes nothing to has neither writers nor counters.
        self._readers = pool(bounds.readers, f"{baseline.name}-readers")
        writes = not read_only and self.refusal is None
        self._writers = pool(bounds.writers, f"{baseline.name}-writers") if writes else None
        self._counters = (
            pool(bounds.counters, f"{baseline.name}-counters", bounds.counter_connect_s)
            if writes
            else None
        )
        # Writes that chain nothing (ADR-0038, point 5): none held while none is in use.
        self._unchained = (
            pool(bounds.unchained, f"{baseline.name}-unchained", least=0) if writes else None
        )

    def _level(self, snapshot: bool = False) -> str:
        """The isolation level a transaction begins at: READ COMMITTED whatever the server's or
        the role's default (`default_transaction_isolation`), since an exclusive session's
        first statement waits for the advisory lock, and under REPEATABLE READ or SERIALIZABLE
        its snapshot would be taken as that statement starts, before the lock is held, so it
        would read the chain's head as it was before the writer it waited for committed, and
        chain a second event after the same one (a fork that `verify` breaks at); under READ
        COMMITTED each statement after the lock sees that commit. A snapshot is REPEATABLE
        READ. Read-only, or an older store not told to migrate, or fenced since: READ ONLY
        too, so the server itself refuses a write."""
        if snapshot:
            return "REPEATABLE READ, READ ONLY"
        if self.read_only or self.refusal is not None:
            return "READ COMMITTED, READ ONLY"
        return "READ COMMITTED"

    @contextmanager
    def _transaction(
        self,
        pool: Any,
        level: str,
        *,
        long: bool = False,
        lock_key: int | None = None,
        exclusive: bool = False,
        reads: str | tuple[Read, ...] | None = None,
        connect_s: float | None = None,
        alone: tuple[int, int] | None = None,
        waits: int = 1,
        query: Read | Callable[[], Read] | None = None,
    ) -> Iterator[PostgresSession]:
        """A session on a connection of `pool` (waited for the connection's bound at most, or
        `connect_s` where given: 0 is off, a counter's is shorter, ADR-0036), in a
        transaction at `level` begun with its bounds (`Bounds.begin`), each wait also ending by
        the instant this work must end by, if any (`within`, read as each wait begins), and
        each statement, `BEGIN` and `COMMIT` included, ended on the client past its bound and
        the client's margin (`_WATCHDOG`): committed when the block ends, rolled back when it
        raises. A wait that runs out anywhere in it raises `StoreBusy`, but a `COMMIT` cut on
        the client, which is raised as the driver raised it, whether it committed being
        unknown; a write sent with its `COMMIT` (`PostgresSession.commit_with`, a decision's
        record) is looked up instead. With `reads` a text, the round trip that takes the lock
        carries the read, the server's stamps first (`_STAMPS`), and is bounded for both
        (`_opening_s`); with a list of `Read`s, the session is a converted one, whose opening
        is one pipeline (`_opening_statements`, `_pipelined`), bounded for the lock and each of
        its statements, and whose laid out chain is written as its block ends (`_flushed`). An
        exclusive session of the chain's store says what it waited and held (`_lock_timed`),
        refused or not."""
        import psycopg

        turns.step()  # before any connection is asked for: a wait there holds none
        if failpoints.ENABLED:
            failpoints.hit("db.session.open", backend=self, lock=lock_key is not None)
        # The waits its work's own time bounds (`_instant_bounds`), as each begins: the wait for
        # a connection, then its transaction's lock and statements. Run out, each is that time's.
        timed: frozenset[str] = frozenset()
        try:
            left = _left()
            own_s = self.bounds.connect_s if connect_s is None else connect_s
            waited = _at_most(_connection_wait(own_s), left)
            if _instant_bounds(left, own_s):
                timed = frozenset({"connection"})
            with (
                turns.holding(),
                _handed_within(waited),
                pool.connection(timeout=waited) as connection,
            ):
                selection = _single_read(query) if query is not None else None
                left = _left()
                timed |= {
                    wait
                    for wait, own_s, given in (
                        ("lock", self.bounds.lock_s, _wait_left(left, waits)),
                        ("statement", self.bounds.statement(long=long), left),
                    )
                    if _instant_bounds(given, own_s)
                }
                statement_s = self.bounds.statement(long=long, left=left)
                client_s = _client_s(statement_s)
                begin = self.bounds.begin(
                    level, long=long, lock_key=lock_key, left=left, waits=waits
                )
                if alone is not None:  # an unchained session's name (`unchained`), waited for
                    begin = f"{begin}; SELECT pg_advisory_xact_lock({alone[0]}, {alone[1]})"
                opening_s = client_s
                if isinstance(reads, str):  # the read goes with the lock, in the same round trip
                    # The stamps first, so that the lock's grant is read before the read runs.
                    begin = (
                        f"{begin}; SELECT stamps.*, r.* FROM (SELECT {_STAMPS}) AS stamps "
                        f"LEFT JOIN ({reads}) AS r ON TRUE"
                    )
                    opening_s = _opening_s(self.bounds, long=long, left=left)
                statements: list[tuple[str, str, tuple[Any, ...]]] = []
                if isinstance(reads, tuple):
                    # The chain's head where its lock is taken; an unchained session's opening
                    # has only the stamps, for the look-up of a cut write (`commit_with`).
                    columns, source = head_read(self.kind, self.baseline.anchor)  # type: ignore[arg-type]
                    head = f"SELECT {columns} {source}" if lock_key is not None else ""
                    statements = _opening_statements(begin, head, reads)
                    opening_s = _opening_s(self.bounds, long=long, left=left)
                    if opening_s is not None:  # and each read's statement, after the lock's
                        opening_s += (len(reads) + 1) * statement_s
                session = PostgresSession(
                    connection, exclusive=exclusive, backend=self, client_s=client_s, timed=timed
                )
                session.statement_s = statement_s
                asked = clock.perf_counter()
                answered: float | None = None  # when the round trip that took the lock ended
                took = False
                try:
                    try:
                        refused_at: dict[str, Any] = {}  # a row refused: the lock's stamps
                        try:
                            if selection is not None:
                                self._select(session, begin, selection)
                            elif statements:
                                found = _pipelined(connection, statements, opening_s, refused_at)
                            else:
                                opened = PostgresSession(
                                    connection, client_s=opening_s, timed=timed
                                )._execute(begin, last=reads is not None)
                        except StoreBusy as refused:
                            if refused.wait == "row":  # refused after the chain's lock was granted:
                                took = True  # held from then until the rollback
                                session.opened = refused_at
                            raise
                        finally:
                            answered = clock.perf_counter()
                        took = True
                        if statements:
                            session.converted = lock_key is not None
                            session.reads = reads if isinstance(reads, tuple) else ()
                            stamps: dict[str, Any] = {}
                            for (role, _, _), rows in zip(statements, found, strict=True):
                                if role in ("arrived", "granted", "read_at") and rows:
                                    stamps.update(rows[0])
                                elif role == "head" and rows:
                                    session.head_rows[self.baseline.anchor] = rows[0]
                                elif role in ("read", "locked"):
                                    session.found.append(rows)
                            session.opened = stamps
                        elif reads is not None:
                            session.opened = opened[0] if opened else None
                        yield session
                        session._flushed()
                    except BaseException:
                        _roll_back(connection)
                        raise
                    if not session.committed:
                        if failpoints.ENABLED:
                            failpoints.hit("db.commit.before")
                        with _watched(connection, client_s):
                            connection.commit()
                        if failpoints.ENABLED:
                            failpoints.hit("db.commit.after")
                finally:
                    if lock_key is not None and answered is not None and self.times_lock:
                        self._lock_timed(session, asked, answered, took=took)
                if session.changed:  # committed, and it wrote
                    _wrote()
        except psycopg.Error as error:
            busy = _busy(error)
            if busy is None:
                raise
            raise _ran_out(busy, timed) from None

    @staticmethod
    def _select(session: PostgresSession, begin: str, read: Read) -> None:
        """ADR-0038 D5. The validation turn stays separate. This entire transaction
        uses one Sync. No rows escape if a command or the pipeline itself fails."""
        statements: list[tuple[str, str, tuple[Any, ...]]] = [
            ("begin", sql, ()) for sql in begin.split("; ")
        ]
        statements.append(("read", read.sql, read.params))
        statements.append(("read_commit", "COMMIT", ()))
        if failpoints.ENABLED:
            failpoints.hit("db.statement.before", sql=read.sql)
        if failpoints.ENABLED:
            failpoints.hit("db.commit.before")
        # Only the server can classify a statement timeout against the
        # caller's budget. A client watchdog failure is always StoreBusy.
        rows = _pipelined(session.connection, statements, session.client_s)
        session.committed = True
        session.found = [rows[-2]]
        if failpoints.ENABLED:
            failpoints.hit("db.statement.after", sql=read.sql)
        if failpoints.ENABLED:
            failpoints.hit("db.commit.after")

    def _lock_timed(
        self, session: PostgresSession, asked: float, answered: float, *, took: bool
    ) -> None:
        """What an exclusive session waited for the chain's lock and held it (`_lock_timed`):
        the server's own times where its opening read and its write gave them (the lock's grant
        less the message's arrival; the write's end less the grant), else the client's, from the
        round trip that took the lock (`asked` to `answered`) and from its answer to now, its
        commit's or rollback's. A session the lock refused (`took` false: its wait run out, or
        that round trip cut) waited that round trip, and held nothing; a write whose answer was
        cut (`PostgresSession.cut`) held it for a time the client cannot know."""
        if not took:
            _lock_timed(self.kind, answered - asked, None)
            return
        opened = session.opened or {}
        arrived, given = opened.get("arrived"), opened.get("granted")
        held: float | None = None if session.cut else clock.perf_counter() - answered
        if arrived is None or given is None:
            _lock_timed(self.kind, answered - asked, held)
            return
        if session.ended is not None:
            held = session.ended - float(given)
        _lock_timed(self.kind, float(given) - float(arrived), held)

    def outcome(self, xid: str, pid: int) -> Literal["committed", "aborted"] | None:
        """What became of a transaction whose `COMMIT` was sent and whose answer was cut
        (ADR-0033, point 3), by its id (`pg_current_xact_id`) and its backend
        (`pg_backend_pid`): `committed` or `aborted`. One still in progress has its backend
        ended first (`pg_terminate_backend`, waited for `TERMINATE_WAIT_MS`), only while that
        backend still holds the transaction, and is read again. Read on a reader as `read_back`
        reads (`READ_BACK_S` at most, `FIRST_TRY_S` at least, tried again while the store is
        busy). None when it cannot be told: no reader within that time, a refusal, a backend not
        ended within its wait, or a transaction the database no longer knows."""
        import psycopg

        def status(db: Session) -> str | None:
            found = db.one("SELECT pg_xact_status(?::xid8) AS status", (xid,))
            return None if found is None else found["status"]

        def look() -> Literal["committed", "aborted"] | None:
            with self.session(exclusive=False) as db:
                now = status(db)
                if now == "in progress":
                    ended = db.all(
                        "SELECT pg_terminate_backend(pid, ?) AS ended FROM pg_stat_activity "
                        "WHERE pid = ? AND backend_xid = ?::xid8::xid",
                        (TERMINATE_WAIT_MS, pid, xid),
                    )
                    if ended and not ended[0]["ended"]:
                        return None  # still running past its wait: not to be told
                    now = status(db)
                if now == "committed":
                    return "committed"
                return "aborted" if now == "aborted" else None

        try:
            return read_back(look)
        except (MendariError, psycopg.Error):
            # Busy past its time, refused, gone: not told. Never `Unavailable` (nothing kept),
            # which the write may have been (`tests/test_unavailable.py`, `BOUNDARIES`).
            return None

    def select(self, query: Read | Callable[[], Read]) -> list[dict[str, Any]]:
        """Retain the ordinary read session's telemetry, pool check and rollback handling."""
        with self.session(exclusive=False, query=query) as db:
            return db.found[0]

    @_observed
    @contextmanager
    def session(
        self,
        *,
        exclusive: bool,
        long: bool = False,
        reads: str | Sequence[Read] | None = None,
        counter: bool = False,
        query: Read | Callable[[], Read] | None = None,
    ) -> Iterator[Session]:
        if query is not None and (exclusive or counter or reads is not None):
            raise ValueError("a complete read must use a reader session on its own")
        if reads is not None and not isinstance(reads, str):
            reads = tuple(reads)
        stamped = counter and not exclusive and isinstance(reads, tuple)  # sent with COMMIT
        if reads is not None and not exclusive and not stamped:
            raise ValueError("an opening read is an exclusive session's")
        if counter and exclusive:
            raise ValueError("a counter's session is never an exclusive one")
        if exclusive and self.read_only:
            raise MendariError("this database was opened read-only: nothing is written to it")
        if exclusive and self.refusal is not None:
            raise self.refusal
        connect_s = self.bounds.connect_s
        if exclusive:
            assert self._writers is not None  # a store that writes has them
            pool, lock_key = self._writers, self.lock_key
        elif counter and self._counters is not None:
            # Its own pool and its own, shorter, wait for a connection (ADR-0036); no lock but
            # its row's. A store this process writes nothing to has none: a counter's session is
            # then a reader's, READ ONLY (`_level`), whose write the server refuses, as before.
            pool, lock_key = self._counters, None
            connect_s = self.bounds.counter_connect_s
        else:
            pool, lock_key = self._readers, None
            reads = None if stamped and not reads else reads
        level = self._level() if query is None else "READ COMMITTED, READ ONLY"
        with self._transaction(
            pool,
            level,
            long=long,
            lock_key=lock_key,
            exclusive=exclusive,
            reads=reads,
            connect_s=connect_s,
            query=query,
        ) as db:
            yield db

    @contextmanager
    def atomic(self) -> Iterator[Session]:
        # A plain session is one transaction already: its writes commit together or not at all.
        # Counters in two tables, so a counter's (ADR-0036).
        with self.session(exclusive=False, counter=True) as db:
            yield db

    @_observed
    @contextmanager
    def unchained(
        self, reads: Sequence[Read] = (), *, alone: str | None = None, after: int = 0
    ) -> Iterator[Session]:
        if self.read_only:
            raise MendariError("this database was opened read-only: nothing is written to it")
        if self.refusal is not None:
            raise self.refusal
        assert self._unchained is not None  # a store that writes has it
        # Its opening one pipeline of stamps, the lock of the name it is alone with, if any, and
        # its reads (no lock of the chain's): a cut write is looked up. Each lock it may wait for
        # is given its share of the time left: a read that passes over held rows (`skip`) never
        # waits, and takes no share.
        reads = tuple(reads)
        with self._transaction(
            self._unchained,
            self._level(),
            reads=reads,
            alone=None if alone is None else _alone_keys(self.lock_key, alone),
            waits=(alone is not None) + sum(read.lock and not read.skip for read in reads) + after,
        ) as db:
            yield db

    def _fenced_by(self, error: BaseException) -> bool:
        import psycopg

        # The fence's trigger refuses with `check_violation` naming the store's chain table,
        # whatever a later release names its rule; nothing else on that table raises it.
        return isinstance(error, psycopg.errors.CheckViolation) and (
            error.diag.table_name == self.baseline.anchor
        )

    def _read_only_refusal(self, error: BaseException) -> bool:
        import psycopg

        return isinstance(error, psycopg.errors.ReadOnlySqlTransaction)

    @_observed
    @contextmanager
    def snapshot(self, *, long: bool = False) -> Iterator[Session]:
        # This transaction alone: its first read takes the snapshot every later one reads.
        with self._transaction(self._readers, self._level(snapshot=True), long=long) as db:
            yield db

    def ping(self, sql: str, timeout_s: float) -> list[dict[str, Any]]:
        # The pool verifies the connection it hands out (`_checked`); the statement then has the
        # same bound on the server, so a database that answers but stalls still fails, and the
        # client ends the whole past it and its margin, so one that stopped answering fails too.
        # A wait that runs out is raised as the driver raised it (readiness says `unreachable`).
        begin = Bounds(lock_s=0, statement_s=timeout_s, idle_s=0).begin(self._level())
        with (
            _handed_within(timeout_s),
            self._readers.connection(timeout=timeout_s) as connection,
            _watched(connection, _client_s(timeout_s)),
        ):
            try:
                connection.execute(begin)
                cursor = connection.execute(_pg_sql(sql, False))
                rows = list(cursor.fetchall()) if cursor.description else []
            except BaseException:
                _roll_back(connection)
                raise
            connection.commit()
        return rows

    def close(self) -> None:
        self._readers.close()
        if self._writers is not None:
            self._writers.close()
        if self._counters is not None:
            self._counters.close()
        if self._unchained is not None:
            self._unchained.close()


def connect(
    target: str,
    *,
    schema: str,
    migration: Migration,
    lock_key: int,
    baseline: Baseline,
    migrate_url: str | None = None,
    read_only: bool = False,
    migrate: bool = False,
    first_rows: FirstRows = lambda db, found, initial: (),
    bounds: Bounds | None = None,
    times_lock: bool = False,
) -> Backend:
    """A SQLite path (or ":memory:") or a postgres:// / postgresql:// URL, with `schema` created
    (a DDL template with `{real}`, `{serial}` and `{blob}`) in an empty database. `lock_key` is
    the Postgres advisory lock that serialises schema setup and exclusive sessions. `baseline`
    is how the store's schema is marked and checked at every open (above). `read_only` opens an
    existing database without writing anything (above). `migrate` brings an older store up to
    this release's version (`migration`, then the schema's new tables and indexes, the fence and
    the mark, in one transaction); without it an older store is opened to read only (`refusal`).
    `first_rows`: the rows that transaction writes beside the mark (`FirstRows`).
    `bounds` are how long its work may wait (default: the deployment's, `MENDARI_DB_...`).
    `times_lock`: its exclusive sessions' waits for their lock and holds of it are timed
    (`Backend.times_lock`), the audit chain's store's alone. A URL of another scheme is
    refused, never taken for a file name (or printed: it can hold a password)."""
    bounds = bounds or _bounds()
    backend: Backend
    if target.startswith(("postgres://", "postgresql://")):
        backend = PostgresBackend(
            target,
            migrate_url,
            schema=schema,
            migration=migration,
            lock_key=lock_key,
            baseline=baseline,
            read_only=read_only,
            migrate=migrate,
            first_rows=first_rows,
            bounds=bounds,
        )
    elif "://" in target:
        raise MendariError(
            "the database is neither a SQLite path nor a postgres:// or postgresql:// URL "
            "(a driver suffix such as +psycopg is not one)"
        )
    else:
        backend = SqliteBackend(
            target,
            schema=schema,
            migration=migration,
            baseline=baseline,
            read_only=read_only,
            migrate=migrate,
            first_rows=first_rows,
            bounds=bounds,
        )
    backend.times_lock = times_lock
    return backend


@contextmanager
def reading(target: str, bounds: Bounds | None = None) -> Iterator[Session]:
    """One read of its own of the Postgres database at `target` (a postgres:// URL): a connection
    that is not pooled, made as every connection is (`client_options`), in one snapshot, READ
    ONLY, begun with `bounds` (default: the deployment's) and rolled back when the block ends;
    each wait ending by `within`'s instant too. Nothing is created or written. A wait that runs
    out is `StoreBusy`."""
    import psycopg
    from psycopg.rows import dict_row

    bounds = bounds or _bounds()
    left = _left()  # `within`'s instant, if any: every wait of the read ends by it
    try:
        with psycopg.connect(
            target,
            prepare_threshold=None,
            row_factory=dict_row,
            autocommit=True,
            **client_options(target, bounds, left=left),
        ) as connection:
            client_s = _client_s(bounds.statement(left=left))
            PostgresSession(connection, client_s=client_s)._execute(
                bounds.begin("REPEATABLE READ, READ ONLY", left=left)
            )
            try:
                yield PostgresSession(connection, client_s=client_s)
            finally:
                _roll_back(connection)
    except psycopg.Error as error:
        busy = _busy(error)
        if busy is None:
            raise
        raise busy from None


def found_version(target: str, baseline: Baseline, bounds: Bounds | None = None) -> int | None:
    """Read and verify one store's writer and catalog in one read-only snapshot."""
    manifest = _found_layout(target, baseline, bounds)
    return manifest.version if manifest is not None else None


def _found_layout(target: str, baseline: Baseline, bounds: Bounds | None) -> layout.Manifest | None:
    with schema_snapshot(target, bounds) as db:
        try:
            return _verified_baseline(db, baseline)
        except layout.UnownedCatalog:
            # There is no writer to report. Preserve the read-only command's
            # missing-store diagnostic. Creation still requires an empty or
            # independently recognized catalog in the locked opening.
            return None


def found_layouts(db: Session, baselines: Sequence[Baseline]) -> list[layout.Manifest | None]:
    """Preflight all stores against the same snapshot. Report damage before migrating any."""
    read = _read_schema(db, baselines)
    result, problems = [], []
    for baseline in baselines:
        try:
            result.append(_checked_layout(db.kind, baseline, read))
        except layout.LayoutError as error:
            problems.append(str(error))
    if problems:
        raise layout.LayoutError(" ".join(problems))
    return result


@contextmanager
def schema_snapshot(target: str, bounds: Bounds | None = None) -> Iterator[Session]:
    """Read store marks and permanent identities together, without creating files or tables."""
    bounds = bounds or _bounds()
    if target.startswith(("postgres://", "postgresql://")):
        with reading(target, bounds) as db:
            yield db
        return
    if "://" in target:
        raise MendariError(
            "the database is neither a SQLite path nor a postgres:// or postgresql:// URL "
            "(a driver suffix such as +psycopg is not one)"
        )
    if target in ("", ":memory:") or not Path(target).is_file():
        raise MendariError(
            f"no database at {target or '(empty)'}: give the server's --db (a SQLite file or a "
            "postgresql:// URL)"
        )
    with _read_file(target, bounds.sqlite_busy_s) as local:
        local.execute("BEGIN")  # one snapshot: the mark and the anchor together
        try:
            yield SqliteSession(local)
        finally:
            local.execute("ROLLBACK")


# What a reader can tell of a file without reading it: which file it is, its size and the times
# its content and its inode last changed. The same before and after a read: nothing wrote it.
_FileState = tuple[int, int, int, int, int]

# The files beside a WAL database while any connection has it open (the last to close deletes
# them).
_LIVE_SUFFIXES = ("-wal", "-shm")

# SQLite's locks on a database file (its file format; `os_unix.c`): a connection takes its
# shared lock by locking the PENDING byte to read and then the SHARED range to read, and holds
# the shared lock for as long as it has a WAL database open. A process holding the PENDING byte
# to write lets no connection take one; one that can lock the SHARED range to write knows that
# no connection of another process holds one.
_PENDING_BYTE = 0x40000000
_SHARED_FIRST = _PENDING_BYTE + 2
_SHARED_SIZE = 510
# How often a reader tries the PENDING byte again while another holds it.
_LOCK_RETRY_S = 0.01


def _file_state(path: Path) -> _FileState | None:
    """The file's state (`_FileState`), None when it cannot be read (it is not there)."""
    try:
        found = path.stat()
    except OSError:
        return None
    return (found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns)


def _opened(path: Path) -> bool:
    """Whether some connection has the WAL database at `path` open: its -wal or -shm is there."""
    return any(Path(f"{path}{suffix}").exists() for suffix in _LIVE_SUFFIXES)


# Why a read of a SQLite file as it was (`immutable`) is not given: a process opened it since.
CHANGED_WHILE_READ = (
    "the database was opened by another process while it was read as a file: nothing read is "
    "given; read it again"
)

# What a reader learns by locking a database file (`_kept_out`).
_Alone = Literal["alone", "open", "unchecked"]


def _lock_out(handle: int, waited: float) -> _Alone:
    """Lock the database file open as `handle` as SQLite's exclusive lock does (`_PENDING_BYTE`,
    `_SHARED_FIRST`), trying the PENDING byte again for `waited` seconds at most while another
    reader holds it: `alone` once both are held, `open` when a connection of another process
    holds its shared lock (or the PENDING byte past the wait), `unchecked` when the file system
    takes no lock."""
    if sys.platform == "win32":  # pragma: no cover - SQLite's locks there are not POSIX's
        return "unchecked"
    import fcntl  # POSIX's

    until = clock.monotonic() + waited
    while True:
        try:
            fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, _PENDING_BYTE)
            break
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN):
                return "unchecked"
            left = until - clock.monotonic()
            if left <= 0:
                return "open"
            clock.sleep(min(_LOCK_RETRY_S, left))
    try:
        fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB, _SHARED_SIZE, _SHARED_FIRST)
    except OSError as error:
        return "open" if error.errno in (errno.EACCES, errno.EAGAIN) else "unchecked"
    return "alone"


@contextmanager
def _kept_out(path: Path, waited: float) -> Iterator[_Alone]:
    """Whether the database at `path` is `alone` (no connection of another process has it open,
    and none can take SQLite's shared lock, so none reads, writes or folds its log into it, until
    the block ends: a writer that opens it meanwhile waits, as long as its busy timeout allows),
    `open` (one has), or `unchecked` (this process cannot lock it: it may not write the file, or
    the file system takes no lock). The locks are this process's, which SQLite's own connections
    in the same process share: a connection of this process that opens the file is not kept
    out, and closing one, as closing the immutable connection does, lets every lock go."""
    try:
        handle = os.open(path, os.O_RDWR)
    except OSError:
        yield "unchecked"
        return
    try:
        yield _lock_out(handle, waited)
    finally:
        os.close(handle)


@contextmanager
def _read_file(target: str, waited: float) -> Iterator[sqlite3.Connection]:
    """A read-only connection to the SQLite database at `target`, waiting `waited` seconds at
    most for a lock, closed when the block ends; nothing is created or written.

    While any connection has the database open, its -shm is beside it (each connection to a WAL
    database holds it until it closes; the last one deletes it and the -wal), or its shared lock
    is held: the database is read through them (`mode=ro`), under SQLite's own locks, so a read
    never sees a writer's change in part, whatever the writer does meanwhile. With neither, no
    connection has it open, and it is read as a file (`immutable`): so that the reader makes no
    -wal or -shm, which `mode=ro` would make and, unable to delete them, leave behind (a folder
    the reader cannot write, a server unable to write a file the reader made). `immutable` tells
    SQLite that nothing changes the file while it is open, which the reader makes hold: it holds
    the file's locks as SQLite's exclusive lock does until the read ends (`_kept_out`), so no
    other process opens it meanwhile. A reader that cannot lock it (one that may not write the
    file) reads it all the same, and like every read made as a file, its read is given only if,
    once its connection is closed, still neither file is beside it and the file's state
    (`_FileState`) is as it was when it began: a connection that opened it since (another process's,
    where none was kept out, or one of this process's own) holds the -shm until it closes, and
    writes the file only by folding its log, which changes the file's size or its times (the
    times to the file system's precision: a reader that kept no one out could miss a fold within
    the same tick of a clock that coarse, the window that locking the file closes). Otherwise
    the block raises `CHANGED_WHILE_READ` in place of what it returned or of an error of the
    read (chained to it), and nothing of a read that may have met the file half changed is
    given; a wait that ran out (`StoreBusy`) or an interruption is raised as it is."""
    path = Path(target).resolve()
    with ExitStack() as held:
        as_file = not _opened(path) and held.enter_context(_kept_out(path, waited)) != "open"
        before = _file_state(path)  # once the file is locked: what happened before is no change
        as_file = as_file and before is not None and not _opened(path)
        uri = path.as_uri() + ("?immutable=1" if as_file else "?mode=ro")
        connection = sqlite3.connect(uri, uri=True, timeout=waited, isolation_level=None)
        connection.row_factory = sqlite3.Row

        def changed() -> bool:
            """Whether a read made as a file may have met it changed (closes the connection).
            Looked at before the connection is closed: closing any handle to the file lets go
            of every lock this process holds on it (POSIX locks are the process's), the ones
            `_kept_out` holds included, and a writer kept out until then opens the file at
            once, making its -shm, which is no change to what was read."""
            met = as_file and (_opened(path) or _file_state(path) != before)
            connection.close()
            return met

        try:
            yield connection
        except Exception as error:
            if changed() and not isinstance(error, StoreBusy):
                raise MendariError(CHANGED_WHILE_READ) from error
            raise
        except BaseException:
            connection.close()
            raise
        if changed():
            raise MendariError(CHANGED_WHILE_READ)
