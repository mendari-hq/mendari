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
(`mendari-engine/2`, `mendari-registry/2` now). Every open, read-only included, reads the mark
before anything else: a write open in the schema lock, a read-only one in one snapshot (it never
waits for a writer), which holds a schema and its mark together since they commit together. A
store whose anchor table is there without its mark was made by a pre-release Mendari: it is
refused (`PRE_RELEASE`), never read or migrated. A mark naming a newer version is refused too. A
store that shares its database with another (the engine and the registry, deployed) checks only
its own anchor and mark.

**Only a named step migrates** (ADR-0028). An empty database is made at the current mark by
whoever opens it first. An older store is migrated only by an open told to (`migrate`: `mendari
migrate`, the site's `migrate`, a server started with `MENDARI_MIGRATE=on`): in the schema lock,
in one transaction, the store's migration (`Migration`, told the version it found), then its
schema's new tables and indexes, then the fence and the mark at the current version. An open
that was not told to runs no DDL at all and writes nothing: the backend refuses every write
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
`mode=ro`; Postgres `READ ONLY` transactions). A target that does not exist is an error, and so
is one without the store's schema (`Baseline.missing`).

`ping` runs one statement to tell whether the database answers now (the readiness route,
LP-21), waiting a bounded time and creating nothing: a SQLite file deleted under a running
server stays missing.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mendari.errors import MendariError, NotMigrated, WriterFenced, WritesRefused

# A store's migration: brings the schema of the version it found (the argument) up to the
# current one's, in the schema lock, before the schema's new tables are made (`connect`).
Migration = Callable[["Session", int], None]

# What an open says of a store a pre-release Mendari made: its anchor table without a mark.
PRE_RELEASE = (
    "This database was made by a pre-release version of Mendari and cannot be read or "
    "migrated. Give the server an empty database (docs/operations/incident-runbook.md, "
    "'Starting over')."
)
# The row that names a store's schema, in its baseline's table.
SCHEMA_ROW = "schema"
_VERSION = re.compile(r"[1-9][0-9]{0,8}")
# How long a migration waits for a table another transaction holds, at most. On Postgres its
# change of the chain's table takes the table whole (`ALTER TABLE`: an ACCESS EXCLUSIVE lock),
# so it waits for every transaction that holds it, as a verification or an export reading the
# chain in one snapshot does until it ends; and while it waits, every other reader of the table
# (readiness's read of the mark among them) queues behind it, and every chained write of every
# engine waits for the schema's lock it holds. Past this it gives up and changes nothing
# (`migration_waited`): the step is run again. SQLite's readers never hold a writer back (WAL).
MIGRATION_LOCK_WAIT_S = 5.0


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

    @property
    def mark(self) -> str:
        return f"{self.name}/{self.version}"


def check_baseline(db: Session, baseline: Baseline) -> int | None:
    """The version of the store's schema this database holds, None when it holds none yet.
    Run before anything else is read, in the schema lock or one snapshot: a store a pre-release
    Mendari made (its anchor, no mark) is refused (`PRE_RELEASE`), and so are a mark this
    release does not write and one naming a newer schema. Reads the catalog and the mark only."""
    marked = None
    if db.columns(baseline.table):
        row = db.one(f"SELECT value FROM {baseline.table} WHERE {baseline.key} = ?", (SCHEMA_ROW,))
        marked = None if row is None else str(row["value"])
    if marked is None:
        if db.columns(baseline.anchor):
            raise MendariError(PRE_RELEASE)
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
    return int(version)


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


def _fence(db: Session, kind: str, baseline: Baseline) -> None:
    """The rule on the store's chain at the baseline's version, in place of any before it: a
    new row names that writer, or the database refuses it, with `fenced_message` and nothing of
    the row, and nothing of its transaction is kept. A trigger before insert on both databases:
    it reads the new row only, never one already there."""
    table, name, version = baseline.anchor, fence_name(baseline), baseline.version
    said = fenced_message(baseline)
    if kind == "sqlite":
        db.all(f"DROP TRIGGER IF EXISTS {name}")
        db.all(
            f"CREATE TRIGGER {name} BEFORE INSERT ON {table} FOR EACH ROW "
            f"WHEN NEW.writer IS NOT {version} BEGIN SELECT RAISE(ROLLBACK, '{said}'); END"
        )
        return
    db.all(
        f"CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $fence$ "
        f"BEGIN IF NEW.writer IS DISTINCT FROM {version} THEN RAISE EXCEPTION '{said}' "
        f"USING ERRCODE = 'check_violation', TABLE = '{table}', CONSTRAINT = '{name}'; "
        "END IF; RETURN NEW; END $fence$"
    )
    db.all(f"DROP TRIGGER IF EXISTS {name} ON {table}")
    db.all(f"CREATE TRIGGER {name} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()")


def migration_waited(baseline: Baseline) -> str:
    """What a migration that gave up waiting for a table says (`MIGRATION_LOCK_WAIT_S`)."""
    return (
        f"The migration of {baseline.name} waited {MIGRATION_LOCK_WAIT_S:g} s for a table and "
        f"gave up, so nothing of {baseline.name} was changed: another transaction holds "
        f"{baseline.anchor}, the chain's (a verification or an export reading the chain holds "
        "it until it ends). Once it has ended, run the migration again "
        "(docs/operations/upgrades.md)."
    )


def _open_schema(
    db: Session,
    kind: str,
    baseline: Baseline,
    run_ddl: Callable[[], None],
    migration: Migration,
    *,
    migrate: bool,
    bound_waits: Callable[[], None] = lambda: None,
) -> tuple[int | None, WritesRefused | None]:
    """What a writable open does in the schema lock: read the mark, then make the schema (an
    empty database), migrate it (an older one, told to), or leave it as it is (an older one,
    not told to: the refusal every write will get). Returns the version found and the refusal.
    `bound_waits` runs before a migration's first statement: the backend's bound on its wait
    for a table another transaction holds (`MIGRATION_LOCK_WAIT_S`)."""
    found = check_baseline(db, baseline)
    if found is not None and found < baseline.version:
        if not migrate:
            return found, NotMigrated(baseline.name, found, baseline.version)
        bound_waits()
        migration(db, found)
    run_ddl()
    if found is None or found < baseline.version:
        _fence(db, kind, baseline)
        _mark(db, baseline, found)
    return found, None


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


class Session(ABC):
    # Whether this session is an exclusive one (`Backend.session`): the hash chain is appended
    # to in such a session only (`AuditStore._append_many` refuses any other).
    exclusive: bool = False
    # The backend whose refusals this session's statements raise (`Backend.refuse`); None for
    # a session of the open itself, which reads the mark and makes or migrates the schema.
    backend: Backend | None = None

    @abstractmethod
    def all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        """Run a statement and return its rows as dicts (empty for statements without rows).
        A write the database refuses because this process may not write (a newer release's
        fence, or a connection that refuses writes) raises the backend's refusal instead."""

    def one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        rows = self.all(sql, params)
        return rows[0] if rows else None

    @abstractmethod
    def columns(self, table: str) -> set[str]:
        """The column names a table has now."""

    def indexes(self, table: str) -> set[str]:
        """The names of the indexes a table has now."""
        raise NotImplementedError


class Backend(ABC):
    kind: str
    read_only: bool = False
    # Why this process writes nothing to the store (ADR-0028), None while it may: set at open
    # for an older store not told to migrate (`NotMigrated`), and when the database first
    # refuses a chained write of this release (`WriterFenced`). From then on an exclusive
    # session raises it at once and every other connection refuses writes.
    refusal: WritesRefused | None = None
    # The versions an open told to migrate found and left (`(1, 2)`); None when it migrated
    # nothing (a new store, a current one, or another process migrated it first).
    migrated: tuple[int, int] | None = None
    baseline: Baseline
    # Called once with the refusal when the database first fences this process.
    on_fenced: Callable[[WriterFenced], None] | None = None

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
        if self.refusal is not None:
            raise self.refusal
        marked = str(rows[0]["value"]) if rows else ""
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

    @abstractmethod
    def session(self, *, exclusive: bool) -> Any:
        """Context manager yielding a Session. Exclusive sessions are transactions serialised
        with every other exclusive session (required for hash-chain appends)."""

    @abstractmethod
    def snapshot(self) -> Any:
        """Context manager yielding a Session to read in: all of it in one snapshot, so what
        other sessions commit while it is open is not seen (a check reading several tables
        reads them as they were together). It only reads: Postgres refuses a write in it, and
        SQLite rolls one back."""

    @abstractmethod
    def ping(self, sql: str, timeout_s: float) -> list[dict[str, Any]]:
        """Run `sql` once and return its rows, or raise whatever the database raised; nothing
        is created or written. `timeout_s` bounds what the driver can: SQLite's wait for a
        lock, Postgres's wait for a pooled connection and the statement's time on the server. A
        connection that stops answering without closing (a network black hole) is not bounded
        here: the caller bounds its own wait (`server/readiness.py`)."""

    @abstractmethod
    def close(self) -> None:
        """Release what the backend holds open: the in-memory database, the Postgres pool."""


class SqliteSession(Session):
    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        exclusive: bool = False,
        backend: Backend | None = None,
    ):
        self.connection = connection
        self.exclusive = exclusive
        self.backend = backend

    def all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        try:
            return [dict(row) for row in self.connection.execute(sql, tuple(params)).fetchall()]
        except sqlite3.DatabaseError as error:
            refusal = None if self.backend is None else self.backend.refuse(error)
            if refusal is None:
                raise
            raise refusal from None

    def columns(self, table: str) -> set[str]:
        return {row["name"] for row in self.all(f"PRAGMA table_info({table})")}

    def indexes(self, table: str) -> set[str]:
        return {row["name"] for row in self.all(f"PRAGMA index_list({table})")}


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
    ):
        self.path = path
        self.read_only = read_only
        self.baseline = baseline
        self._lock = threading.RLock()  # serialises access to the shared in-memory connection
        if read_only:
            self._memory = None
            if found_version(path, baseline) is None:
                raise MendariError(baseline.missing)
            return
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._memory = (
            sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
            if path == ":memory:"
            else None
        )
        ddl = schema.format(real="REAL", serial="INTEGER PRIMARY KEY AUTOINCREMENT", blob="BLOB")
        # IMMEDIATE, the schema lock: one process makes, marks or migrates the schema at a time,
        # and a schema is made and marked (or migrated and marked again) in one transaction or
        # not at all. An older store not told to migrate is left as it was: nothing is run.
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                db = SqliteSession(connection, exclusive=True)

                def run_ddl() -> None:
                    for statement in _statements(ddl):
                        db.all(statement)

                found, self.refusal = _open_schema(
                    db, self.kind, baseline, run_ddl, migration, migrate=migrate
                )
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        if self.refusal is None and found is not None and found < baseline.version:
            self.migrated = (found, baseline.version)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._memory is not None:
            with self._lock:
                self._memory.row_factory = sqlite3.Row
                yield self._memory
            return
        if self.read_only:
            # With no -wal or -shm beside it, no server has the database open and its WAL is
            # checkpointed: read it as a file (`immutable`), so no lock or sidecar file is
            # created. Otherwise a live server owns those files: read through them (`mode=ro`).
            path = Path(self.path).resolve()
            live = any(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm"))
            uri = path.as_uri() + ("?mode=ro" if live else "?immutable=1")
            connection = sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)
        else:
            connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            if self.read_only or self.refusal is not None:
                # A store this process writes nothing to: the connection refuses writes, and
                # the journal mode is left as it is (every Mendari database is WAL already).
                connection.execute("PRAGMA query_only=1")
            else:
                connection.execute("PRAGMA journal_mode=WAL")
            yield connection
        finally:
            connection.close()

    @contextmanager
    def session(self, *, exclusive: bool) -> Iterator[Session]:
        if exclusive and self.read_only:
            raise MendariError("this database was opened read-only: nothing is written to it")
        if exclusive and self.refusal is not None:
            raise self.refusal
        with self._connect() as connection:
            if self.refusal is not None and self._memory is not None:
                connection.execute("PRAGMA query_only=1")  # fenced since it was opened
            if not exclusive:
                yield SqliteSession(connection, backend=self)
                return
            # IMMEDIATE takes the write lock up front so hash-chain appends are serialised.
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield SqliteSession(connection, exclusive=True, backend=self)
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def _fenced_by(self, error: BaseException) -> bool:
        # The only trigger of a store is its fence, which refuses with RAISE(ROLLBACK).
        return (
            isinstance(error, sqlite3.IntegrityError)
            and getattr(error, "sqlite_errorname", "") == "SQLITE_CONSTRAINT_TRIGGER"
        )

    def _read_only_refusal(self, error: BaseException) -> bool:
        return getattr(error, "sqlite_errorname", "").startswith("SQLITE_READONLY")

    @contextmanager
    def snapshot(self) -> Iterator[Session]:
        with self._connect() as connection:
            # Deferred: the first read starts the read transaction, and every read after it is
            # of that snapshot (WAL), while writers commit beside it. The in-memory database's
            # one connection is held for the whole session (`_connect`).
            connection.execute("BEGIN")
            try:
                yield SqliteSession(connection, backend=self)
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

    def close(self) -> None:
        if self._memory is not None:
            self._memory.close()


def _pg_sql(sql: str, has_params: bool) -> str:
    """Translate SQLite `?` bind placeholders to psycopg `%s`, ignoring `?` inside single-quoted
    string literals and SQL comments, and escaping literal `%` when parameters are supplied."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            segment = sql[i:j]
            out.append(segment.replace("%", "%%") if has_params else segment)
            i = j
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i + 2)
            j = n if j == -1 else j + 1
            segment = sql[i:j]
            out.append(segment.replace("%", "%%") if has_params else segment)
            i = j
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            j = sql.find("*/", i + 2)
            j = n if j == -1 else j + 2
            segment = sql[i:j]
            out.append(segment.replace("%", "%%") if has_params else segment)
            i = j
        elif ch == "?":
            out.append("%s")
            i += 1
        elif ch == "%" and has_params:
            out.append("%%")
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


class PostgresSession(Session):
    def __init__(self, connection: Any, *, exclusive: bool = False, backend: Backend | None = None):
        self.connection = connection
        self.exclusive = exclusive
        self.backend = backend

    def all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        import psycopg

        bound = tuple(params)
        try:
            cursor = self.connection.execute(_pg_sql(sql, bool(bound)), bound)
        except psycopg.Error as error:
            refusal = None if self.backend is None else self.backend.refuse(error)
            if refusal is None:
                raise
            raise refusal from None
        return list(cursor.fetchall()) if cursor.description else []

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
    ):
        self.lock_key = lock_key
        self.read_only = read_only
        self.baseline = baseline
        import psycopg
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        if read_only:
            # Reached first, directly: a wrong URL or a missing database fails now, not after
            # the pool's timeout. The mark is read there, in one snapshot (REPEATABLE READ): a
            # schema and its mark commit together, so the snapshot holds both or neither. No
            # lock is taken: a reader never waits for a writer, even one in its own process.
            if found_version(url, baseline) is None:
                raise MendariError(baseline.missing)
        else:
            # Schema setup goes over the direct (unpooled) connection when one is given, as Neon
            # recommends for DDL; the advisory lock serialises concurrent cold starts, and the
            # schema is made and marked in one transaction or not at all.
            ddl = schema.format(
                real="DOUBLE PRECISION",
                serial="BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY",
                blob="BYTEA",
            )
            # An older store not told to migrate is left as it was: nothing is run but the read
            # of its mark. A migration waits for a table another transaction holds for
            # MIGRATION_LOCK_WAIT_S at most (`lock_timeout`, set once the schema's lock is held
            # and the mark read), then the transaction is rolled back and the open refused. A
            # lock timeout of the server's own (a role's or a database's default) is not this
            # bound, and is raised as it is.
            bounded: list[bool] = []
            try:
                with psycopg.connect(
                    migrate_url or url, prepare_threshold=None, row_factory=dict_row
                ) as connection:
                    _read_committed(connection)
                    with connection.transaction():
                        connection.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
                        db = PostgresSession(connection, exclusive=True)

                        def run_ddl() -> None:
                            if ddl.strip():
                                connection.execute(ddl)

                        def bound_waits() -> None:
                            waited = max(1, round(MIGRATION_LOCK_WAIT_S * 1000))
                            connection.execute(f"SET LOCAL lock_timeout = {waited}")
                            bounded.append(True)

                        found, self.refusal = _open_schema(
                            db,
                            self.kind,
                            baseline,
                            run_ddl,
                            migration,
                            migrate=migrate,
                            bound_waits=bound_waits,
                        )
            except psycopg.errors.LockNotAvailable:
                if not bounded:
                    raise
                raise MendariError(migration_waited(baseline)) from None
            if self.refusal is None and found is not None and found < baseline.version:
                self.migrated = (found, baseline.version)

        # prepare_threshold=None: prepared statements break behind transaction-mode poolers
        # (Neon's pooled endpoint, PgBouncer).
        # check_connection: Neon suspends idle compute and the server closes pooled connections,
        # so every connection is verified (one round trip) before use and replaced if dead.
        self._pool = ConnectionPool(
            url,
            min_size=1,
            max_size=4,
            max_idle=60,
            check=ConnectionPool.check_connection,
            kwargs={
                "row_factory": dict_row,
                "prepare_threshold": None,
                "application_name": "mendari",
            },
            # READ COMMITTED whatever the server's default (`_read_committed`); read-only, or an
            # older store not told to migrate: every transaction is READ ONLY too, so the server
            # itself refuses a write.
            configure=(
                _read_only_connection if read_only or self.refusal is not None else _read_committed
            ),
            open=True,
        )

    @contextmanager
    def session(self, *, exclusive: bool) -> Iterator[Session]:
        if exclusive and self.read_only:
            raise MendariError("this database was opened read-only: nothing is written to it")
        if exclusive and self.refusal is not None:
            raise self.refusal
        refused = self.refusal is not None
        with self._pool.connection() as connection, connection.transaction():
            if refused and not connection.read_only:
                connection.execute("SET TRANSACTION READ ONLY")  # fenced since it was opened
            if exclusive:
                connection.execute("SELECT pg_advisory_xact_lock(%s)", (self.lock_key,))
            yield PostgresSession(connection, exclusive=exclusive, backend=self)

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

    @contextmanager
    def snapshot(self) -> Iterator[Session]:
        # This transaction alone, not the pooled connection (READ COMMITTED, `_read_committed`):
        # its first read takes the snapshot every later one reads.
        with self._pool.connection() as connection, connection.transaction():
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield PostgresSession(connection, backend=self)

    def ping(self, sql: str, timeout_s: float) -> list[dict[str, Any]]:
        # The pool verifies the connection it hands out (`check_connection`); the statement then
        # has the same bound on the server, so a database that answers but stalls still fails.
        milliseconds = max(1, round(timeout_s * 1000))
        with self._pool.connection(timeout=timeout_s) as connection, connection.transaction():
            connection.execute(f"SET LOCAL statement_timeout = {milliseconds}")
            cursor = connection.execute(_pg_sql(sql, False))
            return list(cursor.fetchall()) if cursor.description else []

    def close(self) -> None:
        self._pool.close()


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
) -> Backend:
    """A SQLite path (or ":memory:") or a postgres:// / postgresql:// URL, with `schema` created
    (a DDL template with `{real}`, `{serial}` and `{blob}`) in an empty database. `lock_key` is
    the Postgres advisory lock that serialises schema setup and exclusive sessions. `baseline`
    is how the store's schema is marked and checked at every open (above). `read_only` opens an
    existing database without writing anything (above). `migrate` brings an older store up to
    this release's version (`migration`, then the schema's new tables and indexes, the fence and
    the mark, in one transaction); without it an older store is opened to read only (`refusal`).
    A URL of another scheme is refused, never taken for a file name (or printed: it can hold a
    password)."""
    if target.startswith(("postgres://", "postgresql://")):
        return PostgresBackend(
            target,
            migrate_url,
            schema=schema,
            migration=migration,
            lock_key=lock_key,
            baseline=baseline,
            read_only=read_only,
            migrate=migrate,
        )
    if "://" in target:
        raise MendariError(
            "the database is neither a SQLite path nor a postgres:// or postgresql:// URL "
            "(a driver suffix such as +psycopg is not one)"
        )
    return SqliteBackend(
        target,
        schema=schema,
        migration=migration,
        baseline=baseline,
        read_only=read_only,
        migrate=migrate,
    )


def found_version(target: str, baseline: Baseline) -> int | None:
    """The version of the store's schema the database at `target` holds, None when it holds no
    such store: read as a read-only open reads it, in one snapshot that holds a schema and its
    mark together or neither (they commit together), with nothing created, written or waited
    for, and refused as it refuses (a pre-release store, a mark no Mendari writes, a newer
    schema). A SQLite file that is not there is an error, never made: with no -wal or -shm
    beside it, it is read as a file (`immutable`), so no lock or sidecar file is created;
    otherwise a live server owns those files and it is read through them (`mode=ro`)."""
    if target.startswith(("postgres://", "postgresql://")):
        import psycopg
        from psycopg.rows import dict_row

        with psycopg.connect(
            target, prepare_threshold=None, connect_timeout=15, row_factory=dict_row
        ) as connection:
            connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            connection.read_only = True
            with connection.transaction():
                return check_baseline(PostgresSession(connection), baseline)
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
    path = Path(target).resolve()
    live = any(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm"))
    uri = path.as_uri() + ("?mode=ro" if live else "?immutable=1")
    local = sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)
    local.row_factory = sqlite3.Row
    try:
        local.execute("BEGIN")  # one snapshot: the mark and the anchor together
        try:
            return check_baseline(SqliteSession(local), baseline)
        finally:
            local.execute("ROLLBACK")
    finally:
        local.close()


def _read_committed(connection: Any) -> None:
    """Every transaction READ COMMITTED, whatever the server's or the role's default
    (`default_transaction_isolation`). An exclusive session's first statement waits for the
    advisory lock; under REPEATABLE READ or SERIALIZABLE its snapshot is taken as that statement
    starts, before the lock is held, so it would read the chain's head as it was before the
    writer it waited for committed, and chain a second event after the same one (a fork that
    `verify` breaks at). Under READ COMMITTED each statement after the lock sees that commit."""
    from psycopg import IsolationLevel

    connection.isolation_level = IsolationLevel.READ_COMMITTED


def _read_only_connection(connection: Any) -> None:
    _read_committed(connection)
    connection.read_only = True
