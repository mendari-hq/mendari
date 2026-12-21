# SPDX-License-Identifier: Apache-2.0
"""Retention costs each batch what the batch holds, not what the store or the sweep has already
been through (notes/plans/e7-qualifying-run.md). Held by counts, the pages Postgres reads and the
steps SQLite takes, at two sizes: never by time.

The rows are written straight to their tables: these tests read costs and what is left, and no
chain."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest

from mendari import AuditStore
from mendari.core import agent_store, clock
from mendari.core.agent_store import AgentStore
from mendari.core.audit import _retention
from mendari.core.audit._schema import ENGINE_SCHEMA
from mendari.core.db import Read, Session, SqliteSession
from tests.conftest import postgres_target

OLD = "2000-01-01T00:00:00.000+00:00"
BATCH = 20


def _plant(target: str, *statements: tuple[str, Sequence[Any]]) -> None:
    """Rows written beside the store, on a connection of their own."""
    if target.startswith("postgres"):
        with psycopg.connect(target, autocommit=True) as own:
            for sql, params in statements:
                own.execute(sql.replace("%", "%%").replace("?", "%s"), params)
    else:
        with closing(sqlite3.connect(target)) as other, other:
            for sql, params in statements:
                other.execute(sql, params)


def _numbers(target: str) -> str:
    """The numbers from 1 to a bound given as the first parameter."""
    if target.startswith("postgres"):
        return "WITH numbers(i) AS (SELECT * FROM generate_series(1, ?::int)) "
    return "WITH RECURSIVE numbers(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM numbers WHERE i<?) "


def _id(target: str, prefix: str) -> str:
    """An identifier made of a number, in the numbers' order."""
    if target.startswith("postgres"):
        return f"'{prefix}' || lpad(i::text, 8, '0')"
    return f"printf('{prefix}%08d', i)"


def _cost(db: Session, sql: str, params: Sequence[Any]) -> int:
    """What one read costs: the pages Postgres goes through, or SQLite's steps."""
    if isinstance(db, SqliteSession):
        steps = 0

        def progress() -> int:
            nonlocal steps
            steps += 1
            return 0

        db.connection.set_progress_handler(progress, 1)
        try:
            db.connection.execute(sql, tuple(params)).fetchall()
        finally:
            db.connection.set_progress_handler(None, 0)
        return steps
    (row,) = db.all(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}", params)
    plan = row["QUERY PLAN"][0]["Plan"]
    return int(plan["Shared Hit Blocks"] + plan["Shared Read Blocks"])


class _Costed:
    """A session whose reads are costed before they run."""

    def __init__(self, db: Session, costs: list[int]) -> None:
        self._session, self._costs = db, costs

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)

    def all(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        self._costs.append(_cost(self._session, sql, params))
        return self._session.all(sql, params)

    def one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        return next(iter(self.all(sql, params)), None)


@contextmanager
def _costed(
    store: AuditStore, monkeypatch: pytest.MonkeyPatch, between: Callable[[int], None] | None = None
) -> Iterator[tuple[list[int], list[int]]]:
    """The costs of the reads each locked session opens with, and of those of a plain one.
    `between`: called with how many locked sessions have begun, before each begins."""
    session, unchained = store._db.session, store._db.unchained
    locked: list[int] = []
    plain: list[int] = []

    def opening(reads: Sequence[Read]) -> None:
        if between is not None:
            between(len(locked))
        with session(exclusive=False) as db:
            locked.append(sum(_cost(db, read.sql, read.params) for read in reads))

    @contextmanager
    def seen(*, exclusive: bool, **kw: Any) -> Iterator[Any]:
        if exclusive:
            opening(kw.get("reads") or ())
        with session(exclusive=exclusive, **kw) as db:
            yield db if exclusive else _Costed(db, plain)

    @contextmanager
    def swept(reads: Sequence[Read] = (), **kw: Any) -> Iterator[Session]:
        opening(reads)
        with unchained(reads, **kw) as db:
            yield db

    with monkeypatch.context() as patched:
        patched.setattr(store._db, "session", seen)
        patched.setattr(store._db, "unchained", swept)
        yield locked, plain


@contextmanager
def _old_snapshot(target: str) -> Iterator[None]:
    """A long export or a dump elsewhere: Postgres then keeps every row deleted since, and each
    read passes over them."""
    if not target.startswith("postgres"):
        yield
        return
    with psycopg.connect(target) as other:
        other.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        other.execute("SELECT COUNT(*) FROM decision_inputs")
        yield


def _figures(target: str, *tables: str) -> None:
    """Postgres's figures for these tables are of what they hold now, whatever comes after."""
    if target.startswith("postgres"):
        _plant(
            target,
            *((f"ALTER TABLE {table} SET (autovacuum_enabled = off)", ()) for table in tables),
            *((f"ANALYZE {table}", ()) for table in tables),
        )


def _purged_decisions(target: str, count: int) -> None:
    """The events of `count` purged inputs: what a sweep leaves behind it on the chain."""
    _plant(
        target,
        (
            f"{_numbers(target)}INSERT INTO audit_events"
            "(decision_id, event, payload, created_at, prev_hash, hash, writer) "
            f"SELECT {_id(target, 'd')}, 'input.purged', '{{}}', ?, {_id(target, 'p')}, "
            f"{_id(target, 'h')}, {ENGINE_SCHEMA.version} FROM numbers",
            (count, OLD),
        ),
    )


def _notes(target: str, count: int, created_at: str = OLD) -> None:
    _plant(
        target,
        (
            f"{_numbers(target)}INSERT INTO notes(id, decision_id, event, created_at, sealed) "
            f"SELECT {_id(target, 'n')}, {_id(target, 'd')}, 'feedback.recorded', ?, 's' "
            "FROM numbers",
            (count, created_at),
        ),
    )


def _inputs(target: str, count: int) -> None:
    _plant(
        target,
        (
            f"{_numbers(target)}INSERT INTO decision_inputs(decision_id, created_at, ciphertext) "
            f"SELECT {_id(target, 'd')}, ?, 'x' FROM numbers",
            (count, OLD),
        ),
    )


def _left(store: AuditStore, table: str, where: str = "") -> int:
    with store._db.snapshot() as db:
        return int(db.all(f"SELECT COUNT(*) AS n FROM {table} {where}")[0]["n"])


@pytest.fixture
def small(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_retention, "PURGE_BATCH", BATCH)
    monkeypatch.setattr(agent_store, "STALE_BATCH", BATCH)


@pytest.fixture
def targets(db_target: str, tmp_path: Path) -> Iterator[tuple[str, str]]:
    """Two empty stores of one kind, for the same work at two sizes."""
    if db_target.startswith("postgres"):
        with postgres_target() as other:
            yield db_target, other
    else:
        yield db_target, str(tmp_path / "larger.db")


def test_a_later_notes_batch_does_not_read_every_erasure_on_the_chain(
    targets: tuple[str, str], small: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same three batches of notes after 500 purged inputs and after 4,000, with Postgres's
    figures behind, as they are when the job that purged them goes on to this step."""
    costs = []
    for target, purged in zip(targets, (500, 4000), strict=True):
        with AuditStore(target) as store:
            _figures(target, "audit_events", "notes", "decisions")
            _purged_decisions(target, purged)
            _notes(target, 3 * BATCH)
            with _costed(store, monkeypatch) as (locked, plain):
                assert store.erase_later_notes(30) == 3 * BATCH
            assert _left(store, "notes", "WHERE sealed IS NOT NULL") == 0
            assert len(locked) == 3
            costs.append((max(locked), max(plain)))
    (locked_small, plain_small), (locked_large, plain_large) = costs
    assert locked_large <= 1.5 * locked_small, costs
    assert plain_large <= 1.5 * plain_small, costs


@pytest.mark.parametrize("what", ["inputs", "notes"])
def test_a_purge_batch_does_not_pass_over_what_the_sweep_already_took(
    db_target: str, small: None, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """Under the chain's lock the sixtieth batch reads what the second does, while an export
    elsewhere keeps Postgres from forgetting the rows deleted meanwhile, and so does the last
    look, which finds nothing."""
    batches = 60
    with AuditStore(db_target) as store:
        {"inputs": _inputs, "notes": _notes}[what](db_target, batches * BATCH)
        _figures(db_target, "decision_inputs", "notes", "decisions")
        purge = {"inputs": store.purge_inputs, "notes": store.purge_notes}[what]
        with _old_snapshot(db_target), _costed(store, monkeypatch) as (locked, plain):
            assert purge(30) == batches * BATCH
        assert len(locked) == batches + 1
        assert max(locked) <= 2 * locked[1], locked
        assert len(plain) == 1  # the look from the start again, outside the lock


@pytest.mark.parametrize("what", ["inputs", "notes"])
def test_a_purge_still_takes_an_older_row_that_came_behind_it(
    db_target: str, small: None, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """A row past its age that commits while the sweep runs, and sorts before what the sweep
    already took, goes in the same run."""
    table, column = {"inputs": ("decision_inputs", "ciphertext"), "notes": ("notes", "sealed")}[
        what
    ]
    late = {
        "inputs": "INSERT INTO decision_inputs(decision_id, created_at, ciphertext) "
        "VALUES ('late', '1999-01-01T00:00:00.000+00:00', 'x')",
        "notes": "INSERT INTO notes(id, decision_id, event, created_at, sealed) "
        "VALUES ('late', 'd1', 'feedback.recorded', '1999-01-01T00:00:00.000+00:00', 's')",
    }[what]

    def between(begun: int) -> None:
        if begun == 2:
            _plant(db_target, (late, ()))

    with AuditStore(db_target) as store:
        {"inputs": _inputs, "notes": _notes}[what](db_target, 2 * BATCH)
        purge = {"inputs": store.purge_inputs, "notes": store.purge_notes}[what]
        with _costed(store, monkeypatch, between):
            assert purge(30) == 2 * BATCH + 1
        assert _left(store, table, f"WHERE {column} IS NOT NULL") == 0


def test_an_upload_sweep_does_not_pass_over_the_live_ones_in_every_batch(
    targets: tuple[str, str], small: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four times the uploads, half of them live, and four times the failed jobs cost about four
    times as much, not sixteen."""
    totals = []
    for target, count in zip(targets, (400, 1600), strict=True):
        with AuditStore(target) as store:
            _uploads(target, count)
            with _costed(store, monkeypatch) as (swept, _):
                assert AgentStore(store).purge_uploads() == count // 2
            assert _left(store, "store_uploads") == count // 2
            assert _left(store, "store_jobs", "WHERE lines <> '[]'") == 0
            totals.append(sum(swept))
    assert totals[1] <= 6 * totals[0], totals


def _uploads(target: str, count: int) -> None:
    live = clock.utc_now().isoformat(timespec="milliseconds")
    _plant(
        target,
        (
            f"{_numbers(target)}INSERT INTO store_uploads"
            "(id, org, created_by, size, sha256, created_at) "
            f"SELECT {_id(target, 'u')}, 'org', 'a', 1, 'x', "
            "CASE WHEN i % 2 = 0 THEN ? ELSE ? END FROM numbers",
            (count, live, OLD),
        ),
        (
            f"{_numbers(target)}INSERT INTO store_jobs(id, org, target, dataset, dataset_sha256, "
            "dataset_cases, config, state, done, total, lines, created_by, created_at) "
            f"SELECT {_id(target, 'j')}, 'org', 't', 'd', 'x', 1, '{{}}', 'failed', 0, 1, '[1]', "
            "'a', ? FROM numbers",
            (count // 2, OLD),
        ),
    )
