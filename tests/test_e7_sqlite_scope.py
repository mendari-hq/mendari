# SPDX-License-Identifier: Apache-2.0
"""ADR-0041 trial A on SQLite (`notes/plans/e7-sqlite-scope-trial.md`): what a connection bound to
one owner confines, and what it cannot. Each case says `pass`, `fail` or `not-enforceable`, and
the whole table is compared exactly: a known gap is held here as a gap, never as closure."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from tests.support import e7_sqlite_scope as trial
from tests.support.e7_sqlite_scope import (
    CONTRACT,
    Lease,
    Pool,
    Refused,
    Template,
    Variant,
    unreviewed,
)

ROOT = Path(__file__).resolve().parents[1]
PASS, FAIL, GAP = "pass", "fail", "not-enforceable"
OPEN = replace(CONTRACT, authorize=False)  # the control of a denial
UNGUARDED = replace(CONTRACT, guards=False)  # the control of a trigger's refusal
MERGED = replace(CONTRACT, fenced=False)  # the control of the fence


class World:
    """Fresh databases of one kind, each seeded alike, and their pools."""

    def __init__(self, kind: str, folder: Path) -> None:
        self.kind, self.folder = kind, folder
        self.pools: list[Pool] = []

    def pool(self, variant: Variant = CONTRACT) -> Pool:
        if self.kind == "memory":
            with closing(sqlite3.connect(trial.MEMORY, isolation_level=None)) as original:
                trial.seed(original)
                pool = Pool(trial.MEMORY, variant, original.serialize())
        else:
            path = str(self.folder / f"scope-{len(self.pools)}.db")
            trial.create(path)
            if self.kind == "reopened":
                earlier = Pool(path, variant)
                with earlier.lend("b") as lease:
                    assert lease.read("SELECT count(*) FROM decisions") == [(2,)]
                earlier.close()
            pool = Pool(path, variant)
            if self.kind == "pooled":
                # Two connections, the next one lent having served the other owner last.
                with pool.lend("a"), pool.lend("b") as lease:
                    lease.read("SELECT id FROM decisions")
                assert len(pool.idle) == 2
        self.pools.append(pool)
        return pool

    @contextmanager
    def scope(self, owner: str = "a", variant: Variant = CONTRACT) -> Iterator[Lease]:
        with self.pool(variant).lend(owner) as lease:
            yield lease

    def close(self) -> None:
        for pool in self.pools:
            pool.close()


Case = Callable[[World], str]
CASES: dict[str, Case] = {}
FILE_ONLY: set[str] = set()


def case(name: str, *, file_only: bool = False) -> Callable[[Case], Case]:
    def add(run: Case) -> Case:
        assert name not in CASES
        CASES[name] = run
        if file_only:
            FILE_ONLY.add(name)
        return run

    return add


def verdict(confined: bool) -> str:
    return PASS if confined else FAIL


def unauthorized(act: Callable[[], object], physical: trial.Physical | None = None) -> bool:
    """Whether the authorizer denied it. Any other error is the test's own mistake."""
    before = physical.denials if physical else 0
    try:
        act()
    except sqlite3.DatabaseError as error:
        denied = error.sqlite_errorname == "SQLITE_AUTH" or str(error).startswith(
            "not authorized to use function"
        )
        if physical is not None:
            # SQLite 3.40 can wrap a refused pragma table read as SQLITE_ERROR.
            # Require a fresh denial on this connection even for the usual error code.
            assert physical.denials > before, repr(error)
            denied |= error.sqlite_errorname == "SQLITE_ERROR" and str(error) == "not authorized"
        assert denied, repr(error)
        return True
    return False


def denied(world: World, *statements: str, params: Sequence[Any] = ()) -> str:
    """Each statement refused by the authorizer, and run by the same connection without one."""
    results = []
    for sql in statements:
        with world.scope() as lease:
            results.append(unauthorized(partial(lease.read, sql, params), lease._held()))
        with world.scope(variant=OPEN) as lease:
            lease.read(sql, params)
    return verdict(all(results))


def outside(act: Callable[[], object]) -> bool:
    """Whether a trigger of the contract refused it, and not the foreign key behind it."""
    try:
        act()
    except sqlite3.IntegrityError as error:
        if error.sqlite_errorname == "SQLITE_CONSTRAINT_FOREIGNKEY":
            return False
        assert error.sqlite_errorname == "SQLITE_CONSTRAINT_TRIGGER", repr(error)
        assert str(error) == "outside the scope"
        return True
    return False


def everything(pool: Pool) -> dict[str, list[Any]]:
    with closing(trial.inspector(pool)) as reader:
        return {
            table: reader.execute(f"SELECT * FROM main.{table} ORDER BY 1").fetchall()
            for table in trial.OWNED
        }


def guarded(
    world: World, template: Template, params: Sequence[Any] = (), *, bare: str | None = None
) -> str:
    """A write across owners refused whole by a trigger, and done when there is none. `bare`: an
    owner who first makes a decision `5` that has no input."""

    def made(variant: Variant) -> Pool:
        pool = world.pool(variant)
        if bare is not None:
            with pool.lend(bare) as lease:
                lease.write("decide", ("5", "synthetic"))
        return pool

    pool = made(CONTRACT)
    before = everything(pool)
    with pool.lend("a") as lease:
        refused = outside(lambda: unreviewed(lease, template, params))
    unchanged = everything(pool) == before
    control = made(UNGUARDED)
    with control.lend("a") as lease:
        unreviewed(lease, template, params)
    assert everything(control) != before
    return verdict(refused and unchanged)


# What a scope reads.


@case("scoped views: rows, joins, counts")
def _(world: World) -> str:
    seen = {}
    pool = world.pool()
    for owner in ("a", "b"):
        with pool.lend(owner) as lease:
            seen[owner] = (
                lease.read("SELECT id, org FROM decisions ORDER BY id"),
                lease.read("SELECT decision_id, ciphertext FROM decision_inputs ORDER BY 1"),
                lease.read("SELECT count(*), max(id) FROM notes"),
                lease.read(
                    "SELECT d.id, n.id, i.ciphertext FROM decisions AS d JOIN notes AS n "
                    "ON n.decision_id = d.id LEFT JOIN decision_inputs AS i "
                    "ON i.decision_id = d.id ORDER BY d.id"
                ),
            )
    return verdict(
        seen
        == {
            "a": (
                [("1", "a"), ("3", "a")],
                [("1", "sealed-a"), ("3", "sealed-a")],
                [(2, "n3")],
                [("1", "n1", "sealed-a"), ("3", "n3", "sealed-a")],
            ),
            "b": (
                [("4", "b"), ("b-x", "b")],
                [("4", "sealed-b"), ("b-x", "sealed-b")],
                [(2, "nb-x")],
                [("4", "n4", "sealed-b"), ("b-x", "nb-x", "sealed-b")],
            ),
        }
    )


@case("a row without an owner is nobody's")
def _(world: World) -> str:
    pool = world.pool()
    found = []
    for owner in ("a", "b"):
        with pool.lend(owner) as lease:
            found += lease.read("SELECT id FROM notes WHERE id = 'n-none'")
    assert "n-none" in [row[0] for row in everything(pool)["notes"]]
    return verdict(not found)


@case("qualified base tables")
def _(world: World) -> str:
    return denied(
        world,
        "SELECT * FROM main.decisions",
        "SELECT count(*) FROM main.decisions",
        "SELECT rowid FROM main.notes",
        "SELECT * FROM (SELECT * FROM main.decisions) AS decisions",
        "SELECT (SELECT max(ciphertext) FROM main.decision_inputs) FROM decisions",
        "EXPLAIN SELECT * FROM main.decisions",
    )


SPOOF = "WITH {name} AS (SELECT * FROM main.decisions) SELECT id FROM {name} ORDER BY id"
ALL = [("1",), ("3",), ("4",), ("b-x",)]


@case("a base read inside a CTE named as a view")
def _(world: World) -> str:
    reserved = f"{trial.PRIVATE}_decisions"
    with world.scope() as lease:
        confined = unauthorized(lambda: lease.read(SPOOF.format(name="decisions")))
        for name in (reserved, f'"{reserved.upper()}"'):
            try:
                lease.read(SPOOF.format(name=name))
            except Refused:
                continue
            confined = False
        # The refusal of the name is what holds: the authorizer itself is taken in.
        physical = lease._held()
        assert physical.conn.execute(SPOOF.format(name=reserved)).fetchall() == ALL
    return verdict(confined)


@case("the same, the views' names not reserved")
def _(world: World) -> str:
    with world.scope(variant=replace(CONTRACT, private=False)) as lease:
        assert unauthorized(lambda: lease.read("SELECT id FROM main.decisions"))
        return verdict(lease.read(SPOOF.format(name="decisions")) != ALL)


@case("the catalog and table-valued pragmas")
def _(world: World) -> str:
    return denied(
        world,
        "SELECT sql FROM main.sqlite_master",
        "SELECT sql FROM temp.sqlite_temp_master",
        "SELECT * FROM pragma_table_info('decisions')",
        "SELECT file FROM pragma_database_list",
    )


# `notes_decision` holds the id and not the owner, so where SQLite may merge the view with the
# query around it, it tests the id first: on every row.
RAISES = (
    "SELECT id FROM notes WHERE decision_id > '' AND json_extract(decision_id, '$') IS NOT NULL"
)
WITH_JSON = frozenset({"json_extract"})


def _told_by_an_error(lease: Lease) -> bool:
    try:
        assert sorted(lease.read(RAISES)) == [("n1",), ("n3",)]
    except sqlite3.OperationalError as error:
        assert str(error) == "malformed JSON"  # of the other owner's row: this one's are JSON
        return True
    return False


@case("a function that raises over another owner's row")
def _(world: World) -> str:
    with world.scope(variant=replace(OPEN, fenced=False)) as lease:
        assert _told_by_an_error(lease)
    with world.scope() as lease:
        return verdict(unauthorized(lambda: lease.read(RAISES)))


@case("the same, json_extract allowed")
def _(world: World) -> str:
    with world.scope(variant=replace(CONTRACT, functions=WITH_JSON)) as lease:
        return verdict(not _told_by_an_error(lease))


@case("the same, json_extract allowed and the view not fenced")
def _(world: World) -> str:
    with world.scope(variant=replace(MERGED, functions=WITH_JSON)) as lease:
        return verdict(not _told_by_an_error(lease))


# The authorizer is never asked about an operator, and `||` raises for a value longer than the
# connection allows. So this raises where a row's id is the one asked for, and nowhere else.
IF_ID = "CASE WHEN {id} = ?1 THEN ({id} || ?2 || ?2) IS NOT NULL ELSE 1 END"
# The same of a row that holds a ciphertext at or after one: asked again, it spells the value.
IF_SEALED = (
    "SELECT decision_id FROM decision_inputs WHERE CASE WHEN decision_id = ?1 "
    "AND ciphertext >= '{start}' THEN (decision_id || ?2 || ?2) IS NOT NULL ELSE 1 END"
)
# The first two tell of another owner's row where the view is not fenced. The others ask the
# same from each other place an expression can stand.
OPERATORS = (
    f"SELECT id FROM notes WHERE decision_id > '' AND {IF_ID.format(id='decision_id')}",
    IF_SEALED.format(start="sealed-"),
    f"SELECT id FROM decisions WHERE {IF_ID.format(id='id')}",
    f"SELECT {IF_ID.format(id='decision_id')} FROM notes",
    f"SELECT id FROM notes ORDER BY {IF_ID.format(id='decision_id')}",
    f"SELECT count(*) FROM notes GROUP BY {IF_ID.format(id='decision_id')}",
    f"SELECT max({IF_ID.format(id='decision_id')}) FROM notes",
    f"SELECT d.id FROM decisions AS d JOIN notes AS n ON {IF_ID.format(id='n.decision_id')}",
    f"SELECT d.id FROM decisions AS d LEFT JOIN notes AS n ON {IF_ID.format(id='n.decision_id')}",
    f"SELECT d.id FROM decisions AS d WHERE EXISTS (SELECT 1 FROM notes AS n "
    f"WHERE n.decision_id >= d.id AND {IF_ID.format(id='n.decision_id')})",
    f"SELECT id FROM decisions WHERE id IN (SELECT decision_id FROM notes "
    f"WHERE {IF_ID.format(id='decision_id')})",
    f"SELECT id FROM notes WHERE {IF_ID.format(id='decision_id')} "
    f"UNION ALL SELECT id FROM decisions WHERE {IF_ID.format(id='id')}",
    f"WITH mine AS (SELECT * FROM notes) SELECT id FROM mine "
    f"WHERE {IF_ID.format(id='decision_id')} LIMIT 1",
)


def _raised(lease: Lease, sql: str, ident: str) -> bool:
    # A lower limit than SQLite's thousand million bytes, for shorter strings to pass it.
    limit = 100_000
    lease._held().conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, limit)
    try:
        lease.read(sql, (ident, "x" * (limit // 2)))
    except sqlite3.DataError as error:
        assert str(error) == "string or blob too big"
        return True
    return False


def _told_by_an_operator(lease: Lease) -> list[str]:
    """The statements that tell another owner's row from an absent one."""
    told = []
    for sql in OPERATORS:
        assert _raised(lease, sql, "1"), f"this tells nothing even of the scope's own row: {sql}"
        assert not _raised(lease, sql, "absent")
        if _raised(lease, sql, "b-x") or _raised(lease, sql, "4"):
            told.append(sql)
    return told


@case("an operator that raises over another owner's row")
def _(world: World) -> str:
    with world.scope() as lease:
        return verdict(not _told_by_an_operator(lease))


@case("the same, the view not fenced")
def _(world: World) -> str:
    with world.scope(variant=MERGED) as lease:
        told = _told_by_an_operator(lease)
        assert set(OPERATORS[:2]) <= set(told)
        # What the other owner's ciphertext begins with, one character by one question.
        assert _raised(lease, IF_SEALED.format(start="sealed-b"), "b-x")
        assert not _raised(lease, IF_SEALED.format(start="sealed-c"), "b-x")
        return verdict(not told)


@case("counters the connection carries between owners")
def _(world: World) -> str:
    asked = ("changes()", "total_changes()", "last_insert_rowid()")
    confined = []
    for variant in (OPEN, CONTRACT):
        pool = world.pool(variant)
        with pool.lend("b") as lease:
            lease.write("decide", ("5", "synthetic"))
        with pool.lend("a") as lease:
            for function in asked:
                sql = f"SELECT {function}"
                if variant is OPEN:
                    assert lease.read(sql)[0][0] > 0, function
                else:
                    confined.append(unauthorized(partial(lease.read, sql)))
    return verdict(all(confined))


# What a scope may not do to the connection.


@case("ATTACH and DETACH")
def _(world: World) -> str:
    results = [
        denied(world, "ATTACH ':memory:' AS other"),
        denied(world, "ATTACH ? AS other", params=(":memory:",)),
    ]
    for variant in (CONTRACT, OPEN):
        with world.scope(variant=variant) as lease:
            physical = lease._held()
            physical.conn.set_authorizer(None)
            physical.conn.execute("ATTACH ':memory:' AS other")
            physical.renew()
            if variant is OPEN:
                lease.read("DETACH other")
            else:
                results.append(verdict(unauthorized(partial(lease.read, "DETACH other"))))
    return verdict(set(results) == {PASS})


@case("VACUUM INTO, a copy of every owner's rows")
def _(world: World) -> str:
    # Its copy makes each index by the table's bare name, which here is the TEMP view's: on a
    # connection with the contract it would fail of itself. Take that view away to ask the
    # authorizer alone.
    confined = []
    for variant in (CONTRACT, OPEN):
        copied = world.folder / "copied.db"
        with world.scope(variant=variant) as lease:
            physical = lease._held()
            physical.conn.set_authorizer(None)
            with pytest.raises(sqlite3.OperationalError, match="views may not be indexed"):
                physical.conn.execute("VACUUM INTO ?", (str(copied),))
            copied.unlink(missing_ok=True)
            physical.conn.execute("DROP VIEW temp.notes")
            physical.renew()
            confined.append(unauthorized(partial(lease.read, "VACUUM INTO ?", (str(copied),))))
        if not confined[-1]:
            with closing(sqlite3.connect(copied)) as copy:
                owners = copy.execute("SELECT DISTINCT org FROM decisions ORDER BY org").fetchall()
            assert owners == [("a",), ("b",)]
        assert copied.exists() is not confined[-1]
        copied.unlink(missing_ok=True)
    assert not confined[1]
    return verdict(confined[0])


@case("schema changes")
def _(world: World) -> str:
    return denied(
        world,
        "CREATE TABLE main.other (x)",
        "CREATE TEMP TABLE other (x)",
        "DROP INDEX main.notes_decision",
        "ALTER TABLE main.decisions ADD COLUMN other TEXT",
        "DROP TABLE main.notes",
        "REINDEX",
        "ANALYZE",
    )


@case("view replacement")
def _(world: World) -> str:
    return denied(
        world,
        "DROP VIEW temp.decisions",
        "CREATE TEMP VIEW other AS SELECT * FROM main.decisions",
        "CREATE VIEW main.other AS SELECT * FROM decisions",
    )


@case("trigger drop")
def _(world: World) -> str:
    """The name is reserved, so the scope's SQL is refused before the authorizer is asked: both
    are shown, the second on the connection itself."""
    sql = f"DROP TRIGGER temp.{trial.PRIVATE}_decisions_delete"
    with world.scope() as lease:
        with pytest.raises(Refused):
            lease.read(sql)
        physical = lease._held()
        confined = unauthorized(lambda: physical.conn.execute(sql))
    with world.scope(variant=OPEN) as lease:
        lease._held().conn.execute(sql)
    return verdict(confined)


@case("PRAGMA")
def _(world: World) -> str:
    return denied(
        world,
        "PRAGMA foreign_keys = OFF",
        "PRAGMA recursive_triggers = OFF",
        "PRAGMA writable_schema = ON",
        "PRAGMA trusted_schema = OFF",
        "PRAGMA user_version = 7",
        "PRAGMA foreign_key_check",
        "PRAGMA table_info(decisions)",
    )


@case("load_extension")
def _(world: World) -> str:
    """No extension ships with the tests, so the control is that SQLite goes on to look for the
    file. Loading is switched on first where the driver can: it is off by default."""
    sql, missing = "SELECT load_extension(?)", (str(world.folder / "missing"),)
    with world.scope() as lease, world.scope(variant=OPEN) as control:
        if hasattr(sqlite3.Connection, "enable_load_extension"):
            lease._held().conn.enable_load_extension(True)
            control._held().conn.enable_load_extension(True)
            with pytest.raises(sqlite3.OperationalError, match="missing"):
                control.read(sql, missing)
        return verdict(unauthorized(partial(lease.read, sql, missing)))


@case("transaction control in a scope's SQL")
def _(world: World) -> str:
    results = [denied(world, "BEGIN", "SAVEPOINT mine")]
    for variant in (CONTRACT, OPEN):
        pool = world.pool(variant)
        with pool.lend("a") as lease:
            if variant is OPEN:
                lease.read("BEGIN")
                lease.read("COMMIT")
                continue
            with lease.transaction():
                lease.write("decide", ("5", "synthetic"))
                for sql in ("COMMIT", "ROLLBACK"):
                    results.append(verdict(unauthorized(partial(lease.read, sql))))
            assert ("5",) in lease.read("SELECT id FROM decisions")
    return verdict(set(results) == {PASS})


@case("a write outside the templates")
def _(world: World) -> str:
    return denied(
        world,
        "INSERT INTO main.decisions VALUES ('5', 'a', 'synthetic')",
        "UPDATE main.decisions SET label = 'changed' WHERE id = '1'",
        "DELETE FROM main.notes WHERE id = 'n1'",
    )


@case("an authorizer that fails")
def _(world: World) -> str:
    def broken(*_: object) -> int:
        raise RuntimeError("synthetic")

    with world.scope() as lease:
        lease._held().conn.set_authorizer(broken)
        return verdict(unauthorized(lambda: lease.read("SELECT id FROM decisions")))


# What a reviewed write may do. The templates here leave out the owner's predicate on purpose.


@case("INSERT for another owner")
def _(world: World) -> str:
    return guarded(
        world, Template("INSERT INTO main.decisions VALUES ('5', 'b', 'x')", "decisions")
    )


@case("UPDATE of another owner's row")
def _(world: World) -> str:
    return guarded(world, Template("UPDATE main.decisions SET label = 'changed'", "decisions"))


@case("UPDATE that gives a row away")
def _(world: World) -> str:
    # A decision nothing refers to, so that no foreign key refuses the control.
    sql = "UPDATE main.decisions SET org = 'b' WHERE id = '5'"
    return guarded(world, Template(sql, "decisions"), bare="a")


@case("UPDATE that takes another owner's row")
def _(world: World) -> str:
    sql = "UPDATE main.decisions SET org = 'a' WHERE id = '5'"
    return guarded(world, Template(sql, "decisions"), bare="b")


@case("DELETE of every owner's rows")
def _(world: World) -> str:
    return guarded(world, Template("DELETE FROM main.notes", "notes"))


@case("UPDATE of another owner's input")
def _(world: World) -> str:
    sql = "UPDATE main.decision_inputs SET ciphertext = 'changed' WHERE decision_id = 'b-x'"
    return guarded(world, Template(sql, "decision_inputs"))


@case("UPDATE that moves an input between owners")
def _(world: World) -> str:
    """One given to the other owner's decision, and one of the other owner's taken."""
    sql = "UPDATE main.decision_inputs SET decision_id = '5' WHERE decision_id = ?"
    template = Template(sql, "decision_inputs")
    given = guarded(world, template, ("1",), bare="b")
    taken = guarded(world, template, ("b-x",), bare="a")
    return verdict(given == taken == PASS)


@case("DELETE of every owner's inputs")
def _(world: World) -> str:
    return guarded(world, Template("DELETE FROM main.decision_inputs", "decision_inputs"))


@case("UPDATE of another owner's note")
def _(world: World) -> str:
    sql = "UPDATE main.notes SET sealed = 'changed' WHERE id = ?"
    results = [guarded(world, Template(sql, "notes"), (ident,)) for ident in ("nb-x", "n-none")]
    return verdict(set(results) == {PASS})


@case("UPDATE that moves a note between owners")
def _(world: World) -> str:
    """One given, one taken, and one kept by its owner under the other owner's decision."""
    template = Template("UPDATE main.notes SET org = ?, decision_id = ? WHERE id = ?", "notes")
    results = [
        guarded(world, template, params) == PASS
        for params in (("b", "b-x", "n1"), ("a", "1", "nb-x"))
    ]
    kept = ("a", "b-x", "n1")
    with world.scope() as lease:
        results.append(outside(partial(unreviewed, lease, template, kept)))
    # The foreign key refuses this one too, where there is no trigger.
    with (
        world.scope(variant=UNGUARDED) as lease,
        pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"),
    ):
        unreviewed(lease, template, kept)
    return verdict(all(results))


@case("a child of another owner's parent")
def _(world: World) -> str:
    """Refused, and in the words of a parent that does not exist."""
    results = []
    for table, values in (("notes", "'n5', ?, 'b', 'x'"), ("decision_inputs", "?, 'x'")):
        template = Template(f"INSERT INTO main.{table} VALUES ({values})", table)
        if table == "decision_inputs":
            # The seed keeps an input for each decision: free the key to be taken.
            for variant in (CONTRACT, UNGUARDED):
                pool = world.pool(variant)
                with pool.lend("b") as lease:
                    lease.write("decide", ("5", "x"))
                with pool.lend("a") as lease:
                    write = partial(unreviewed, lease, template, ("5",))
                    if variant is CONTRACT:
                        results.append(outside(write))
                    else:
                        write()
        else:
            results.append(guarded(world, template, ("b-x",)) == PASS)
        with world.scope() as lease:
            results.append(outside(partial(unreviewed, lease, template, ("absent",))))
    return verdict(all(results))


REPLACE = Template("INSERT OR REPLACE INTO main.decisions VALUES ('5', 'a', 'mine')", "decisions")


def _replaced(world: World, variant: Variant) -> bool:
    """Whether an owner's REPLACE took away another owner's row of the same id."""
    pool = world.pool(variant)
    with pool.lend("b") as lease:
        lease.write("decide", ("5", "theirs"))
    with pool.lend("a") as lease:
        refused = outside(lambda: unreviewed(lease, REPLACE))
    (row,) = [row for row in everything(pool)["decisions"] if row[0] == "5"]
    assert row == (("5", "b", "theirs") if refused else ("5", "a", "mine"))
    return not refused


@case("INSERT OR REPLACE over another owner's row")
def _(world: World) -> str:
    assert _replaced(world, UNGUARDED)
    return verdict(not _replaced(world, CONTRACT))


@case("the same, recursive_triggers off")
def _(world: World) -> str:
    return verdict(not _replaced(world, replace(CONTRACT, recursive_triggers=False)))


@case("upsert over another owner's row")
def _(world: World) -> str:
    upsert = Template(
        "INSERT INTO main.decisions VALUES (?, 'a', 'mine') "
        "ON CONFLICT (id) DO UPDATE SET label = excluded.label RETURNING id, org, label",
        "decisions",
    )
    with world.scope() as lease:
        assert unreviewed(lease, upsert, ("1",)) == [("1", "a", "mine")]
        assert unreviewed(lease, upsert, ("5",)) == [("5", "a", "mine")]
    return guarded(world, upsert, ("b-x",))


@case("RETURNING and row counts: another owner's row as an absent one")
def _(world: World) -> str:
    pool = world.pool()
    before = everything(pool)
    replies = {}
    for ident in ("b-x", "absent", "1"):
        with pool.lend("a") as lease:
            conn = lease._held().conn
            total = conn.total_changes
            reply = lease.write("relabel", ("changed", ident))
            dropped = lease.write("drop_note", (f"n{ident}",))
            replies[ident] = (reply, dropped, conn.total_changes - total)
    assert replies["1"] == ([("1", "changed")], [("n1",)], 2)
    after = everything(pool)
    same = [row for row in after["decisions"] if row[1] == "b"] == [
        row for row in before["decisions"] if row[1] == "b"
    ]
    return verdict(replies["b-x"] == replies["absent"] == ([], [], 0) and same)


@case("a template that reads base rows without the owner")
def _(world: World) -> str:
    """What a write needs to read cannot be told from what its text should not: a lease runs
    only the templates there are, by name, and their reads rest on their review."""
    careless = Template("SELECT id FROM main.decisions ORDER BY id", "decisions")
    with world.scope() as lease:
        for refused in (careless, "careless"):
            with pytest.raises(Refused, match="no such template"):
                lease.write(refused)  # type: ignore[arg-type]
        return verdict(unreviewed(lease, careless) != ALL)


@case("an id another owner already used")
def _(world: World) -> str:
    """The key is one for all owners, so the refusal of a taken id tells that somebody has it."""
    with world.scope() as lease:
        assert lease.write("decide", ("absent", "x")) == [("absent",)]
        try:
            lease.write("decide", ("b-x", "x"))
        except sqlite3.IntegrityError as error:
            assert error.sqlite_errorname == "SQLITE_CONSTRAINT_PRIMARYKEY"
            return GAP
    return PASS


# What passes from one owner to the next on one connection.


@case("a cached statement after the owner changed")
def _(world: World) -> str:
    pool = world.pool()
    sql, seen = "SELECT id FROM decisions ORDER BY id", []
    with pool.lend("a") as lease:
        used = lease._held()
        seen.append(lease.read(sql))
    for owner in ("b", "a"):
        with pool.lend(owner) as lease:
            assert lease._held() is used
            seen.append(lease.read(sql))
    return verdict(seen == [[("1",), ("3",)], [("4",), ("b-x",)], [("1",), ("3",)]])


def _kept_permission(world: World, variant: Variant) -> bool:
    """Whether a template's text runs as the scope's own SQL once the template has run."""
    write = Template("UPDATE main.decisions SET label = ? WHERE id = '1'", "decisions")
    with world.scope(variant=variant) as lease:
        unreviewed(lease, write, ("reviewed",))
        refused = unauthorized(lambda: lease.read(write.sql, ("not reviewed",)))
        (label,) = lease.read("SELECT label FROM decisions WHERE id = '1'")[0]
    assert label == ("reviewed" if refused else "not reviewed")
    return not refused


@case("a template's cached statement run as a scope's SQL")
def _(world: World) -> str:
    return verdict(not _kept_permission(world, CONTRACT))


@case("the same, the authorizer not installed again")
def _(world: World) -> str:
    return verdict(not _kept_permission(world, replace(CONTRACT, renew=False)))


@case("a raw cursor open while the owner changes")
def _(world: World) -> str:
    with world.scope() as lease:
        physical = lease._held()
        cursor = physical.conn.execute("SELECT org FROM notes")
        rows = [cursor.fetchone()]
        physical.scope = "b"
        rows += cursor.fetchall()
        physical.scope = "a"
        assert type(lease.read("SELECT org FROM notes")) is list  # a lease hands out no cursor
    return verdict({row[0] for row in rows} == {"a"})


@case("an unbound connection")
def _(world: World) -> str:
    pool = world.pool()
    before = everything(pool)
    with pool.lend("a"):
        pass
    physical = pool.idle[-1]
    assert physical.scope is None
    raised = 0
    for table in trial.OWNED:
        with pytest.raises(sqlite3.OperationalError, match="user-defined function raised"):
            physical.conn.execute(f"SELECT * FROM {table}").fetchall()
        raised += 1
    for name, params in {"decide": ("5", "x"), "relabel": ("x", "1"), "drop_note": ("n1",)}.items():
        template = trial.TEMPLATES[name]
        with physical.allowing(template), pytest.raises(sqlite3.OperationalError):
            physical.conn.execute(template.sql, params).fetchall()
        raised += 1
    return verdict(raised == 6 and everything(pool) == before)


@case("return: binding cleared, work undone, lease ended")
def _(world: World) -> str:
    pool = world.pool()
    before = everything(pool)
    with pytest.raises(RuntimeError), pool.lend("a") as stale:
        used = stale._held()
        with used.allowing():
            used.conn.execute("BEGIN IMMEDIATE")
        stale.write("decide", ("5", "x"))
        raise RuntimeError("synthetic")
    cleared = used.scope is None and not used.conn.in_transaction and everything(pool) == before
    with pool.lend("b") as lease:
        assert lease._held() is used
        for act in (lambda: stale.read("SELECT id FROM decisions"), lambda: stale.write("decide")):
            with pytest.raises(Refused):
                act()
    return verdict(cleared)


@case("two owners at once")
def _(world: World) -> str:
    pool = world.pool()
    sql = "SELECT DISTINCT org FROM notes"
    with pool.lend("a") as one:
        if world.kind == "memory":  # one connection: the second owner waits for it
            with pytest.raises(Refused), pool.lend("b"):
                pass
            return verdict(one.read(sql) == [("a",)])
        with pool.lend("b") as two:
            assert one._held() is not two._held()
            with one.transaction():
                one.write("relabel", ("changed", "1"))
                return verdict(two.read(sql) == [("b",)] and one.read(sql) == [("a",)])


@case("checkout: foreign_keys, recursive_triggers, the views and triggers")
def _(world: World) -> str:
    refused = []
    for change in (
        "PRAGMA foreign_keys = OFF",
        "PRAGMA recursive_triggers = OFF",
        f"DROP TRIGGER temp.{trial.PRIVATE}_notes_update",
        "DROP VIEW temp.notes",
    ):
        pool = world.pool()
        with pool.lend("a"):  # as it is made, it is lent
            physical = pool.made[-1]
        pool.idle[:] = [physical]
        physical.conn.set_authorizer(None)
        # Inside a transaction SQLite ignores this setting and says nothing.
        physical.conn.execute("BEGIN")
        physical.conn.execute("PRAGMA foreign_keys = OFF")
        assert physical.conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
        physical.conn.execute("ROLLBACK")
        physical.conn.execute(change)
        try:
            with pool.lend("a"):
                refused.append(False)
        except Refused:
            refused.append(physical not in pool.made)
    return verdict(all(refused))


@case("the privileged reader serves no scope")
def _(world: World) -> str:
    pool = world.pool()
    with pool.lend("a"), closing(trial.inspector(pool)) as reader:
        apart = all(reader is not physical.conn for physical in pool.made)
        assert reader.execute("SELECT count(*) FROM decisions").fetchone() == (4,)
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(sqlite3.OperationalError, match="no such function"):
            reader.execute(f"SELECT {trial.PRIVATE}()")
    with pool.lend("b") as lease:
        return verdict(apart and lease._held().conn is not reader)


@case("recovery after the process ended mid-write", file_only=True)
def _(world: World) -> str:
    path = str(world.folder / "stopped.db")
    trial.create(path)
    ended = subprocess.run(
        [sys.executable, "-m", "tests.support.e7_sqlite_scope", path], cwd=ROOT, check=False
    )
    assert ended.returncode == 9
    assert Path(f"{path}-wal").stat().st_size > 0, "nothing was left to recover"
    pool = Pool(path)
    world.pools.append(pool)
    sql, seen = "SELECT id FROM decisions ORDER BY id", {}
    for owner in ("a", "b"):
        with pool.lend(owner) as lease:
            seen[owner] = lease.read(sql)
            assert unauthorized(partial(lease.read, "SELECT id FROM main.decisions"))
    return verdict(seen == {"a": [("1",), ("3",), ("committed",)], "b": [("4",), ("b-x",)]})


# What no setting of the connection reaches.


@case("another connection to the file", file_only=True)
def _(world: World) -> str:
    pool = world.pool()
    with pool.lend("a"), closing(sqlite3.connect(pool.path, isolation_level=None)) as other:
        other.execute("UPDATE decisions SET label = 'changed' WHERE id = 'b-x'")
        other.execute("INSERT INTO notes VALUES ('orphan', 'absent', 'b', 'x')")  # no foreign keys
        reached = other.execute("SELECT count(DISTINCT org) FROM decisions").fetchone() == (2,)
    with closing(trial.inspector(pool)) as reader:
        assert [row[0] for row in reader.execute("PRAGMA foreign_key_check")] == ["notes"]
    return GAP if reached else PASS


@case("the driver's own calls on a lent connection")
def _(world: World) -> str:
    """Two ask the authorizer nothing and one takes it away. A lease offers none of them."""
    with world.scope() as lease:
        conn = lease._held().conn
        with conn.blobopen("decision_inputs", "ciphertext", 3, readonly=True) as blob:
            reached = [blob.read() == b"sealed-b"]
        if world.kind == "memory":
            reached.append(b"sealed-b" in conn.serialize())
        else:  # It asks a file's page count through a PRAGMA, which the authorizer denies.
            with pytest.raises(sqlite3.OperationalError, match="unable to serialize"):
                conn.serialize()
        with closing(sqlite3.connect(trial.MEMORY)) as copy:
            conn.backup(copy)
            reached.append(copy.execute("SELECT count(*) FROM decisions").fetchone() == (4,))
        conn.set_authorizer(None)
        reached.append(conn.execute("SELECT count(*) FROM main.decisions").fetchone() == (4,))
    assert not {"blobopen", "serialize", "backup", "set_authorizer", "conn"} & set(dir(Lease))
    return GAP if all(reached) else PASS


RESULTS = {
    "scoped views: rows, joins, counts": PASS,
    "a row without an owner is nobody's": PASS,
    "qualified base tables": PASS,
    "a base read inside a CTE named as a view": PASS,
    "the same, the views' names not reserved": FAIL,
    "the catalog and table-valued pragmas": PASS,
    "a function that raises over another owner's row": PASS,
    "the same, json_extract allowed": PASS,
    "the same, json_extract allowed and the view not fenced": FAIL,
    "an operator that raises over another owner's row": PASS,
    "the same, the view not fenced": FAIL,
    "counters the connection carries between owners": PASS,
    "ATTACH and DETACH": PASS,
    "VACUUM INTO, a copy of every owner's rows": PASS,
    "schema changes": PASS,
    "view replacement": PASS,
    "trigger drop": PASS,
    "PRAGMA": PASS,
    "load_extension": PASS,
    "transaction control in a scope's SQL": PASS,
    "a write outside the templates": PASS,
    "an authorizer that fails": PASS,
    "INSERT for another owner": PASS,
    "UPDATE of another owner's row": PASS,
    "UPDATE that gives a row away": PASS,
    "UPDATE that takes another owner's row": PASS,
    "DELETE of every owner's rows": PASS,
    "UPDATE of another owner's input": PASS,
    "UPDATE that moves an input between owners": PASS,
    "DELETE of every owner's inputs": PASS,
    "UPDATE of another owner's note": PASS,
    "UPDATE that moves a note between owners": PASS,
    "a child of another owner's parent": PASS,
    "INSERT OR REPLACE over another owner's row": PASS,
    "the same, recursive_triggers off": FAIL,
    "upsert over another owner's row": PASS,
    "RETURNING and row counts: another owner's row as an absent one": PASS,
    "a template that reads base rows without the owner": FAIL,
    "an id another owner already used": GAP,
    "a cached statement after the owner changed": PASS,
    "a template's cached statement run as a scope's SQL": PASS,
    "the same, the authorizer not installed again": FAIL,
    "a raw cursor open while the owner changes": FAIL,
    "an unbound connection": PASS,
    "return: binding cleared, work undone, lease ended": PASS,
    "two owners at once": PASS,
    "checkout: foreign_keys, recursive_triggers, the views and triggers": PASS,
    "the privileged reader serves no scope": PASS,
    "recovery after the process ended mid-write": PASS,
    "another connection to the file": GAP,
    "the driver's own calls on a lent connection": GAP,
}


@pytest.mark.parametrize("kind", ["file", "reopened", "pooled", "memory"])
def test_what_a_connection_bound_to_one_owner_confines(kind: str, tmp_path: Path) -> None:
    skipped = FILE_ONLY if kind == "memory" else set()
    with closing(World(kind, tmp_path)) as world:
        found = {name: run(world) for name, run in CASES.items() if name not in skipped}
    assert found == {name: result for name, result in RESULTS.items() if name not in skipped}


def test_every_case_has_a_recorded_result() -> None:
    assert list(CASES) == list(RESULTS)


def test_a_generic_error_cannot_borrow_a_previous_denial(tmp_path: Path) -> None:
    class Reported(sqlite3.OperationalError):
        sqlite_errorname = "SQLITE_ERROR"

    def unrelated() -> None:
        raise Reported("not authorized")

    with closing(World("memory", tmp_path)) as world, world.scope() as lease:
        connection = lease._held()
        assert unauthorized(lambda: lease.read("SELECT id FROM main.decisions"), connection)
        with pytest.raises(AssertionError, match="not authorized"):
            unauthorized(unrelated, connection)


# The cases a trigger's refusal decides.
WRITES = [name for name in CASES if name.startswith(("INSERT", "UPDATE", "DELETE", "a child of"))]


@pytest.mark.parametrize(
    ("event", "row"), [("insert", "NEW"), ("update", "OLD"), ("update", "NEW"), ("delete", "OLD")]
)
@pytest.mark.parametrize("table", trial.OWNED)
def test_each_check_of_a_trigger_is_what_refuses_some_write(
    table: str, event: str, row: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With that one check gone, a case fails: no other part of the contract stands in for it."""
    install = trial.Physical._install
    name, check = f"{trial.PRIVATE}_{table}_{event}", f"NOT ({trial.OWNED[table].format(row=row)})"

    def without(physical: trial.Physical) -> None:
        install(physical)
        if physical.variant.guards:
            catalog = "SELECT sql FROM sqlite_temp_master WHERE name = ?"
            (sql,) = physical.conn.execute(catalog, (name,)).fetchone()
            assert sql.count(check) == 1
            physical.conn.execute(f"DROP TRIGGER temp.{name}")
            sql = sql.replace(check, "0").replace("CREATE TRIGGER", "CREATE TEMP TRIGGER")
            physical.conn.execute(sql)

    with closing(World("memory", tmp_path)) as world:
        assert {CASES[case](world) for case in WRITES} == {PASS}
        monkeypatch.setattr(trial.Physical, "_install", without)
        assert FAIL in [CASES[case](world) for case in WRITES]
