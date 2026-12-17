# SPDX-License-Identifier: Apache-2.0
"""`mendari-engine/6` (notes/plans/e6-engine-6.md, sections 1 and 4, batch 4; ADR-0040).

Every store an earlier release made, `/1` to `/5`, and `/5` at both of its layouts (revision 0,
and revision 1 with the pending queue's two indexes), migrates by the named step to one exact
catalog: a new `/6` store's. The `layout` row goes. Every row, event, hash and leaf it held is
unchanged, and the chain verifies. Old records stay untagged and read `legacy`; a decision made
after the step keeps its member. `/6` holds nothing but `/5` revision 1 does, object for object,
and its fence: the record's change and only catalog objects 0.5.2 already recognises."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore, Decision, load_agent
from mendari.core import db as db_module
from mendari.core import layout
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.migration import migrate_database
from mendari.errors import NotMigrated
from tests.conftest import message, postgres_target
from tests.support import round_trips, stored_contracts
from tests.support.queue_layout import AGENT, OWNER, prepare
from tests.support.released import catalog, downgrade, mark_of, postgres
from tests.test_held_texts import writing
from tests.test_stops_moved import LETTER, REFILL, RUDE

FENCE = {
    "sqlite": ("trigger audit_events.audit_events_writer",),
    "postgres": ("function audit_events_writer",),
}
# The `settings` rows a migration to `/6` changes: the mark, set again, and a layout revision of
# `/5`, deleted. Every other row a store held stays as it was.
SETTINGS_CHANGED = ("schema", "layout")


def test_the_mark_is_six() -> None:
    assert ENGINE_SCHEMA.mark == "mendari-engine/6"


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_six_less_its_fence_is_five_at_its_second_layout(backend: str) -> None:
    """Section 1's rule: the record change, plus only catalog objects 0.5.2 already recognises.
    `/6` has one layout, revision 0; its fence names writer 6."""
    known = layout.manifests()
    six = known[backend, "mendari-engine/6", 0]
    five = known[backend, "mendari-engine/5", 1]
    assert (backend, "mendari-engine/6", 1) not in known
    assert six.objects.keys() == five.objects.keys()
    changed = {name for name in six.objects if six.objects[name] != five.objects[name]}
    assert changed == set(FENCE[backend])
    assert {f"index decisions.{OWNER}", f"index decisions.{AGENT}"} <= six.objects.keys()
    zero = known[backend, "mendari-engine/5", 0]
    assert six.objects.keys() - zero.objects.keys() == {
        f"index decisions.{OWNER}",
        f"index decisions.{AGENT}",
    }


@contextmanager
def _target(backend: str, tmp_path: Path, name: str) -> Iterator[str]:
    if backend == "sqlite":
        yield str(tmp_path / f"{name}.db")
        return
    with postgres_target() as url:
        yield url


def _columns(target: str, table: str) -> list[str]:
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as connection:
            return [
                str(row[0])
                for row in connection.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema = "
                    "current_schema() AND table_name = %s ORDER BY ordinal_position",
                    (table,),
                )
            ]
    with closing(sqlite3.connect(target)) as connection:
        return [str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')]


def _tables(target: str) -> list[str]:
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as connection:
            return sorted(
                str(row[0])
                for row in connection.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()"
                )
            )
    with closing(sqlite3.connect(target)) as connection:
        return sorted(
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        )


def _rows(target: str, table: str, columns: list[str]) -> list[str]:
    """Every row of `table`, as `columns` (those the table had before) hold it, as text."""
    listed = ", ".join(f'"{column}"' for column in columns)
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as connection:
            found = connection.execute(f'SELECT {listed} FROM "{table}"').fetchall()
    else:
        with closing(sqlite3.connect(target)) as connection:
            found = connection.execute(f'SELECT {listed} FROM "{table}"').fetchall()
    return sorted(repr(tuple(row)) for row in found)


def _held(target: str) -> dict[str, tuple[list[str], list[str]]]:
    """Each table's columns and rows, as the store holds them."""
    held = {}
    for table in _tables(target):
        columns = _columns(target, table)
        held[table] = (columns, _rows(target, table, columns))
    return held


@contextmanager
def _untagged() -> Iterator[None]:
    with stored_contracts.earlier_records():
        yield


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize(("found", "revision"), [(1, 0), (2, 0), (3, 0), (4, 0), (5, 0), (5, 1)])
def test_every_earlier_store_reaches_one_catalog_with_its_rows_unchanged(
    backend: str, found: int, revision: int, tmp_path: Path
) -> None:
    agent = load_agent(writing(tmp_path))
    with _target(backend, tmp_path, "old") as target, _target(backend, tmp_path, "new") as fresh:
        # Records as a release before `/6` kept them: no member, no tag (`_with_member` is where
        # the writer adds both).
        with AuditStore(target) as store, _untagged():
            engine = Decision(agent, store=store)
            first = engine.decide(message(LETTER))
            # A workflow run's columns came with /3: no store before it holds one.
            engine.decide(message(REFILL), after=[first.id] if found >= 3 else ())
            engine.decide(message(RUDE))
        downgrade(target, "engine", to=found)
        if revision:
            prepare(target)
        assert mark_of(target, "engine") == f"mendari-engine/{found}"
        before = _held(target)
        records = _records_raw(target)
        assert not any("record_format" in record for record in records.values())
        migrate_database(target)
        assert mark_of(target, "engine") == ENGINE_SCHEMA.mark
        AuditStore(fresh).close()
        assert catalog(target) == catalog(fresh)
        after = _held(target)
        for table, (columns, rows) in before.items():
            if table == "settings":
                continue
            assert _rows(target, table, columns) == rows, table
        settings_after = after["settings"][1]
        kept = [row for row in before["settings"][1] if not _names(row, SETTINGS_CHANGED)]
        assert set(kept) <= set(settings_after)
        assert not any("'layout'" in row for row in settings_after)
        with AuditStore(target) as store:
            assert store.verify()["ok"]
            with store._db.snapshot() as db:
                now = {
                    str(r["id"]): str(r["record"])
                    for r in db.all("SELECT id, record FROM decisions")
                }
            assert now == records
            later = Decision(agent, store=store).decide(message(REFILL))
            with store._db.snapshot() as db:
                row = db.one(
                    "SELECT d.record, e.writer FROM decisions d JOIN audit_events e "
                    "ON e.decision_id = d.id AND e.event = 'decision.created' WHERE d.id = ?",
                    (later.id,),
                )
            assert row is not None and row["writer"] == 6
            assert json.loads(row["record"])["record_format"] == "mendari.decision-record/2"
            summary = store.replay_scan(org=None, all_orgs=True)
            assert summary["counts"] == {"legacy": 3, "same": 1}
            assert summary["first_tagged"] is not None
            assert store.verify()["ok"]


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("revision", [0, 1])
def test_a_failure_at_any_statement_of_the_step_to_six_leaves_the_store_at_five(
    backend: str, revision: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real step from `/5`, at each of its layouts, to `/6` is whole or nothing (ADR-0040):
    a failure before each statement of its script in turn (the indexes a store lacks, the
    `layout` row, the fence), then one after the mark is set and before the commit. Each time
    the store's catalog and every row stay as they were, and it opens as not migrated; then
    the named step succeeds."""
    agent = load_agent(writing(tmp_path))
    with _target(backend, tmp_path, "five") as target:
        with AuditStore(target) as store, _untagged():
            Decision(agent, store=store).decide(message(LETTER))
        downgrade(target, "engine", to=5)
        if revision:
            prepare(target)
        before = (catalog(target), _held(target))
        ran: list[str] = []  # the statements this attempt reached, whole
        at = reached = 0
        opened, marked = db_module._open_schema, db_module._mark

        def failing(
            db: Any, kind: str, baseline: Any, statements: Any, run_ddl: Any, *a: Any, **k: Any
        ) -> Any:
            def run(script: Sequence[str]) -> None:
                place = at - len(ran)
                if 0 <= place <= len(script):
                    run_ddl([*script[:place], " SELECT n FROM no_such_table;", *script[place:]])
                run_ddl(script)
                ran.extend(script)

            return opened(db, kind, baseline, statements, run, *a, **k)

        def ends_after(*a: Any) -> None:
            nonlocal reached
            marked(*a)
            reached += 1
            raise RuntimeError("no_such_table: the process ended before the commit")

        monkeypatch.setattr(db_module, "_open_schema", failing)
        monkeypatch.setattr(db_module, "_mark", ends_after)
        while not reached:
            ran.clear()
            # The statement a test injects under the lock is not this release's work: the lock's
            # ratchet leaves these failed opens out, as it does a made-up release's (the named
            # step below is held as every migration is).
            with pytest.raises(Exception, match="no_such_table"), round_trips.another_release():
                AuditStore(target, migrate=True)
            assert (catalog(target), _held(target)) == before, at
            assert mark_of(target, "engine") == "mendari-engine/5"
            at += 1
        script = " ".join(ran)
        assert "audit_events_writer" in script
        # Revision 1 named itself in a `layout` row, which goes; revision 0 lacked the indexes.
        laid = any(_names(row, ("layout",)) for row in before[1]["settings"][1])
        assert laid == bool(revision) == ("'layout'" in script)
        assert (OWNER in script and AGENT in script) == (revision == 0)
        monkeypatch.undo()
        with AuditStore(target) as store:
            assert isinstance(store.writes_refused, NotMigrated) and store.verify()["ok"]
        with AuditStore(target, migrate=True) as store:
            assert store.migrated == (5, 6) and store.verify()["ok"]
        assert mark_of(target, "engine") == ENGINE_SCHEMA.mark


def _names(row: str, prefixes: tuple[str, ...]) -> bool:
    """Whether a `settings` row, as `_rows` writes it, is one whose name starts so."""
    name = row.split(",", 1)[0].lstrip("(").strip("'\"")
    return name.startswith(prefixes)


def _records_raw(target: str) -> dict[str, str]:
    """The records as the database keeps them, read without opening a store."""
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as connection:
            return {
                str(row[0]): str(row[1])
                for row in connection.execute("SELECT id, record FROM decisions")
            }
    with closing(sqlite3.connect(target)) as connection:
        return {
            str(row[0]): str(row[1])
            for row in connection.execute("SELECT id, record FROM decisions")
        }
