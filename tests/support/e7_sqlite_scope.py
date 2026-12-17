# SPDX-License-Identifier: Apache-2.0
"""ADR-0041 trial A on SQLite: one connection confined to one owner, on disposable files only.

A pool lends a connection bound to one owner. What confines it is all the connection's own: a
function that says the bound owner and raises when there is none, TEMP views that filter by it
and take the base tables' names, TEMP triggers that check every written row's owner and parent,
and an authorizer that denies whatever is not listed here. `Variant` takes one part away at a
time, so that a test can show what each part does. No product store uses any of this."""

from __future__ import annotations

import os
import sqlite3
import sys
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from typing import Any, NoReturn

# Every private name begins with this, and a scope's own SQL that holds it is refused: the
# authorizer is told the *name* of the view or trigger a read comes from, and a common table
# expression of the same name is told the same way.
PRIVATE = "mendari_scope"
MEMORY = ":memory:"

SCHEMA = """
CREATE TABLE decisions (
    id TEXT PRIMARY KEY NOT NULL, org TEXT NOT NULL, label TEXT, UNIQUE (org, id));
CREATE TABLE decision_inputs (
    decision_id TEXT PRIMARY KEY NOT NULL REFERENCES decisions (id), ciphertext TEXT NOT NULL);
CREATE TABLE notes (
    id TEXT PRIMARY KEY NOT NULL, decision_id TEXT NOT NULL, org TEXT, sealed TEXT,
    FOREIGN KEY (org, decision_id) REFERENCES decisions (org, id));
CREATE INDEX notes_decision ON notes (decision_id);
"""
_PARENT = (
    "EXISTS (SELECT 1 FROM main.decisions AS parent WHERE parent.id = {row}.decision_id "
    f"AND parent.org = {PRIVATE}())"
)
# Whether a row is the bound owner's. Never NULL: a row without an owner is nobody's.
OWNED = {
    "decisions": f"{{row}}.org IS {PRIVATE}()",
    "decision_inputs": _PARENT,
    "notes": f"{{row}}.org IS {PRIVATE}() AND {_PARENT}",
}
# What a scope sees. A note's parent is checked as it is written, and not again here.
SEEN = {**OWNED, "notes": f"{{row}}.org IS {PRIVATE}()"}
# What a write of a table may read outside the views: its own rows, and the other side of its
# foreign keys, which SQLite asks the authorizer for (a parent's children too, as the triggers
# make every statement one that may write more than a row).
KEYS = {
    "decisions": frozenset(OWNED),
    "decision_inputs": frozenset({"decision_inputs", "decisions"}),
    "notes": frozenset({"notes", "decisions"}),
}
# Functions that raise for no value of a row. The list is a second wall only: the authorizer is
# never asked about an operator, and `||` raises for a value too long. What keeps an expression
# of the scope's off the rows it may not see is the fence (`Physical._install`).
FUNCTIONS = frozenset({PRIVATE, "count", "coalesce", "max", "min"})


class Refused(Exception):
    """The pool refused before SQLite was asked."""


@dataclass(frozen=True)
class Variant:
    """The contract, or the contract with one part missing or changed."""

    authorize: bool = True
    guards: bool = True  # the TEMP triggers
    private: bool = True  # filter in views of a reserved name, refused in a scope's SQL
    renew: bool = True  # install the authorizer again when what it allows changes
    recursive_triggers: bool = True
    fenced: bool = True  # views SQLite cannot merge with the query around them
    functions: frozenset[str] = frozenset()


CONTRACT = Variant()


@dataclass(frozen=True)
class Template:
    """One reviewed write: its statement and the one table it writes."""

    sql: str
    table: str


TEMPLATES = {
    "decide": Template(
        f"INSERT INTO main.decisions (id, org, label) VALUES (?, {PRIVATE}(), ?) RETURNING id",
        "decisions",
    ),
    "relabel": Template(
        f"UPDATE main.decisions SET label = ? WHERE id = ? AND org = {PRIVATE}() "
        "RETURNING id, label",
        "decisions",
    ),
    "keep_input": Template(
        "INSERT INTO main.decision_inputs (decision_id, ciphertext) VALUES (?, ?)",
        "decision_inputs",
    ),
    "note": Template(
        f"INSERT INTO main.notes (id, decision_id, org, sealed) VALUES (?, ?, {PRIVATE}(), ?)",
        "notes",
    ),
    "drop_note": Template(
        f"DELETE FROM main.notes WHERE id = ? AND org = {PRIVATE}() RETURNING id", "notes"
    ),
}


class Physical:
    """One SQLite connection with the contract installed. A request never holds it."""

    def __init__(self, path: str, variant: Variant, content: bytes | None = None) -> None:
        self.variant = variant
        self.denials = 0
        self.scope: str | None = None
        self._table: str | None = None  # the running template's
        self._reads: frozenset[str] = frozenset()
        self._transaction = False
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.create_function(PRIVATE, 0, self._bound)
        if path == MEMORY:
            assert content is not None, "an in-memory database is given what it holds"
            self.conn.deserialize(content)
        else:
            assert self.conn.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute(f"PRAGMA recursive_triggers = {int(variant.recursive_triggers)}")
        self._sources: dict[str, frozenset[str]] = {}
        self._install()
        self._objects = self._installed()
        self.renew()

    def _bound(self) -> str:
        if self.scope is None:
            raise Refused("no owner is bound")
        return self.scope

    def _install(self) -> None:
        # SQLite moves no condition from outside into a query that has a LIMIT, so the owner's
        # filter has run before anything of the scope's is evaluated. A negative one limits nothing.
        fence = " LIMIT -1" if self.variant.fenced else ""
        for table, owned in OWNED.items():
            seen = SEEN[table].format(row="item")
            filtered = f"SELECT * FROM main.{table} AS item WHERE {seen}{fence}"
            reads = frozenset({table, "decisions"})
            if self.variant.private:
                view = f"{PRIVATE}_{table}"
                self.conn.execute(f"CREATE TEMP VIEW {view} AS {filtered}")
                self.conn.execute(f"CREATE TEMP VIEW {table} AS SELECT * FROM temp.{view}")
            else:
                view = table
                self.conn.execute(f"CREATE TEMP VIEW {table} AS {filtered}")
            self._sources[view] = reads
            if not self.variant.guards:
                continue
            for event, rows in (("INSERT", "NEW"), ("UPDATE", "OLD NEW"), ("DELETE", "OLD")):
                name = f"{PRIVATE}_{table}_{event.lower()}"
                foreign = " OR ".join(f"NOT ({owned.format(row=row)})" for row in rows.split())
                self.conn.execute(
                    f"CREATE TEMP TRIGGER {name} BEFORE {event} ON main.{table} FOR EACH ROW "
                    f"WHEN {foreign} BEGIN SELECT RAISE(ABORT, 'outside the scope'); END"
                )
                self._sources[name] = reads

    def _installed(self) -> list[Any]:
        return self.conn.execute(
            "SELECT type, name, sql FROM sqlite_temp_master ORDER BY name"
        ).fetchall()

    def _authorize(
        self, action: int, one: str | None, two: str | None, db: str | None, source: str | None
    ) -> int:
        """Deny by default. `source` is the innermost view or trigger, by its name alone."""
        allowed = False
        if action == sqlite3.SQLITE_SELECT:
            allowed = True
        elif action == sqlite3.SQLITE_FUNCTION:
            allowed = two in FUNCTIONS | self.variant.functions
        elif action == sqlite3.SQLITE_READ:
            allowed = (
                # A view of this connection's. No database is named where no column is read.
                (db in ("temp", None) and (one or "").removeprefix(f"{PRIVATE}_") in OWNED)
                or (db == "main" and source is not None and one in self._sources.get(source, ()))
                or (db == "main" and source is None and one in self._reads)
            )
        elif action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
            allowed = db == "main" and source is None and one is not None and one == self._table
        elif action == sqlite3.SQLITE_TRANSACTION:
            allowed = self._transaction
        if not allowed:
            self.denials += 1
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def renew(self) -> None:
        """Install the authorizer again. It is asked when a statement is prepared, and the driver
        keeps prepared statements: installing it is what makes SQLite prepare each again."""
        if self.variant.authorize:
            self.conn.set_authorizer(self._authorize)

    @contextmanager
    def allowing(self, template: Template | None = None) -> Iterator[None]:
        """A reviewed write, or with no template the pool's own BEGIN, COMMIT or ROLLBACK."""
        if template is None:
            self._transaction = True
        else:
            self._table, self._reads = template.table, KEYS[template.table]
        if self.variant.renew:
            self.renew()
        try:
            yield
        finally:
            self._table, self._reads, self._transaction = None, frozenset(), False
            if self.variant.renew:
                self.renew()

    def verify(self) -> None:
        """On checkout, while nothing is bound: the settings and objects the contract needs."""
        self.conn.set_authorizer(None)
        try:
            settings = [
                self.conn.execute(f"PRAGMA {name}").fetchone()[0]
                for name in ("foreign_keys", "recursive_triggers")
            ]
            if settings != [1, int(self.variant.recursive_triggers)]:
                raise Refused("a setting the contract needs was changed")
            if self._installed() != self._objects:
                raise Refused("a view or trigger of the contract was changed")
        finally:
            self.renew()


class Lease:
    """What a request holds: an owner's connection until it is given back."""

    def __init__(self, physical: Physical) -> None:
        self._physical: Physical | None = physical

    def _held(self) -> Physical:
        if self._physical is None:
            raise Refused("this connection was given back")
        return self._physical

    def read(self, sql: str, params: Sequence[Any] = ()) -> list[Any]:
        """SQL of the scope's own. Every row is read before it returns: a cursor left open would
        go on under the next owner."""
        physical = self._held()
        if physical.variant.private and PRIVATE in sql.lower():
            raise Refused("a reserved name")
        return physical.conn.execute(sql, params).fetchall()

    def write(self, template: str, params: Sequence[Any] = ()) -> list[Any]:
        """A reviewed write, by its name. Its own text is trusted for what it reads."""
        self._held()
        if template not in TEMPLATES:
            raise Refused("no such template")
        return unreviewed(self, TEMPLATES[template], params)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        physical = self._held()
        with physical.allowing():
            physical.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            with physical.allowing():
                physical.conn.execute("ROLLBACK")
            raise
        with physical.allowing():
            physical.conn.execute("COMMIT")

    def end(self) -> None:
        self._physical = None


def unreviewed(lease: Lease, template: Template, params: Sequence[Any] = ()) -> list[Any]:
    """The tests' own way to run a template no review would pass, as a lease runs a reviewed one."""
    physical = lease._held()
    with physical.allowing(template):
        return physical.conn.execute(template.sql, params).fetchall()


class Pool:
    """Lends each connection to one owner at a time, and keeps it between them. An in-memory
    database is one connection, made at once and holding `content`."""

    def __init__(
        self, path: str, variant: Variant = CONTRACT, content: bytes | None = None
    ) -> None:
        self.path, self.variant = path, variant
        self.made: list[Physical] = []
        self.idle: list[Physical] = []
        if path == MEMORY:
            self.idle.append(self._make(content))

    def _make(self, content: bytes | None = None) -> Physical:
        self.made.append(Physical(self.path, self.variant, content))
        return self.made[-1]

    @contextmanager
    def lend(self, owner: str) -> Iterator[Lease]:
        if self.idle:
            physical = self.idle.pop()
        elif self.path == MEMORY:
            raise Refused("an in-memory database is one connection, and it is lent")
        else:
            physical = self._make()
        try:
            physical.verify()
        except Refused:
            self.made.remove(physical)
            physical.conn.close()
            raise
        physical.scope = owner
        lease = Lease(physical)
        try:
            yield lease
        finally:
            lease.end()
            physical.scope = None
            if physical.conn.in_transaction:
                with physical.allowing():
                    physical.conn.execute("ROLLBACK")
            physical.renew()
            self.idle.append(physical)

    def close(self) -> None:
        self.idle.clear()
        while self.made:
            self.made.pop().conn.close()


def inspector(pool: Pool) -> sqlite3.Connection:
    """A privileged reader, apart from every lent connection: read-only on the file, or on a copy
    of an in-memory database, which no second connection can open."""
    if pool.path != MEMORY:
        return sqlite3.connect(f"file:{pool.path}?mode=ro", uri=True, isolation_level=None)
    copy = sqlite3.connect(MEMORY, isolation_level=None)
    copy.deserialize(pool.made[0].conn.serialize())
    return copy


def seed(conn: sqlite3.Connection) -> None:
    """Two owners with the same shapes, one note nobody owns, and a foreign id that is no JSON."""
    conn.executescript(SCHEMA)
    for owner, first, second in (("a", "1", "3"), ("b", "b-x", "4")):
        for ident in (first, second):
            conn.execute("INSERT INTO decisions VALUES (?, ?, 'synthetic')", (ident, owner))
            conn.execute("INSERT INTO decision_inputs VALUES (?, ?)", (ident, f"sealed-{owner}"))
            conn.execute("INSERT INTO notes VALUES (?, ?, ?, 'x')", (f"n{ident}", ident, owner))
    conn.execute("INSERT INTO notes VALUES ('n-none', '1', NULL, 'x')")


def stop_mid_write(path: str) -> NoReturn:
    """A process that ends with one write committed and one under way, closing nothing."""
    pool = Pool(path)
    with pool.lend("a") as lease:
        lease.write("decide", ("committed", "kept"))
        with lease.transaction():
            lease.write("decide", ("unfinished", "lost"))
            os._exit(9)
    raise AssertionError("unreachable")


def create(path: str) -> None:
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        seed(conn)


if __name__ == "__main__":
    stop_mid_write(sys.argv[1])
