# SPDX-License-Identifier: Apache-2.0
"""Retention costs each batch what the batch holds, not what the store or the sweep has already
been through (notes/plans/e7-qualifying-run.md). Held by counts, the pages Postgres reads and the
steps SQLite takes, at two sizes: never by time.

The rows are written straight to their tables: these tests read costs and what is left, and no
chain. They have the shape the engine gives them, since the purge chains events about them that the
session holds to the stored contracts (tests/contracts/stored)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import Any, NamedTuple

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
ONE = "d0000000-0000-4000-8000-000000000001"  # the first decision (`_id`)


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


def _digits(target: str, width: int) -> str:
    """A number as digits of one width, in the numbers' order."""
    if target.startswith("postgres"):
        return f"lpad(i::text, {width}, '0')"
    return f"printf('%0{width}d', i)"


def _id(target: str, kind: str) -> str:
    """An identifier made of a number, in the numbers' order: a UUID4 that says its kind, one
    hexadecimal digit."""
    return f"'{kind}0000000-0000-4000-8000-' || {_digits(target, 12)}"


def _hash(target: str, kind: str) -> str:
    """The same as a SHA-256."""
    return f"'{kind}' || {_digits(target, 63)}"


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


class _Costs(NamedTuple):
    """What the reads of each session cost: those a locked one opens with (under the chain's
    lock), those an unchained one opens with, and each read of a plain one."""

    locked: list[int]
    unchained: list[int]
    plain: list[int]

    @property
    def outside(self) -> list[int]:
        return self.unchained + self.plain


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
) -> Iterator[_Costs]:
    """The costs of what a sweep reads, by kind of session. `between`: called with how many locked
    sessions have begun, before each begins."""
    session, unchained = store._db.session, store._db.unchained
    costs = _Costs([], [], [])

    def opening(reads: Sequence[Read]) -> int:
        with session(exclusive=False) as db:
            return sum(_cost(db, read.sql, read.params) for read in reads)

    @contextmanager
    def seen(*, exclusive: bool, **kw: Any) -> Iterator[Any]:
        if exclusive:
            if between is not None:
                between(len(costs.locked))
            costs.locked.append(opening(kw.get("reads") or ()))
        with session(exclusive=exclusive, **kw) as db:
            yield db if exclusive else _Costed(db, costs.plain)

    @contextmanager
    def swept(reads: Sequence[Read] = (), **kw: Any) -> Iterator[Session]:
        costs.unchained.append(opening(reads))
        with unchained(reads, **kw) as db:
            yield db

    with monkeypatch.context() as patched:
        patched.setattr(store._db, "session", seen)
        patched.setattr(store._db, "unchained", swept)
        yield costs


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


def _decisions(target: str, count: int) -> None:
    _plant(
        target,
        (
            f"{_numbers(target)}INSERT INTO decisions(id, created_at, agent_id, agent_version, "
            "outcome, priority, latency_ms, record, review_status, org) "
            f"SELECT {_id(target, 'd')}, ?, 'org/agent', '1.0.0', 'AUTO', 'ROUTINE', 1, '{{}}', "
            "'none', 'org' FROM numbers",
            (count, OLD),
        ),
    )


def _events(target: str, count: int, event: str, kind: str, decision: str) -> None:
    _plant(
        target,
        (
            f"{_numbers(target)}INSERT INTO audit_events"
            "(decision_id, event, payload, created_at, prev_hash, hash, writer) "
            f"SELECT {decision}, ?, '{{}}', ?, {_hash(target, kind)}, "
            f"{_hash(target, chr(ord(kind) + 1))}, {ENGINE_SCHEMA.version} FROM numbers",
            (count, event, OLD),
        ),
    )


def _purged_decisions(target: str, count: int) -> None:
    """The events of `count` purged inputs: what a sweep leaves behind it on the chain."""
    _events(target, count, "input.purged", "a", _id(target, "d"))


def _notes(target: str, count: int, decision: str | None = None) -> None:
    """Kept notes, each about its own decision or all about `decision`."""
    _plant(
        target,
        (
            f"{_numbers(target)}INSERT INTO notes(id, decision_id, event, created_at, sealed) "
            f"SELECT {_id(target, '1')}, {decision or _id(target, 'd')}, 'feedback.recorded', ?, "
            "'s' FROM numbers",
            (count, OLD),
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


def _round(target: str) -> str:
    """The round of a written item: ten items each."""
    return _id(target, "3").replace("i::text", "(i / 10)::text").replace("', i)", "', i / 10)")


def _written(target: str, count: int) -> None:
    """Texts kept to grade."""
    _plant(
        target,
        (
            f"{_numbers(target)}INSERT INTO written_items"
            "(id, round_id, org, item, body, sealed, created_at) "
            f"SELECT {_id(target, '2')}, {_round(target)}, "
            f"'org', {_digits(target, 12)}, 'x', 0, ? FROM numbers",
            (count, OLD),
        ),
    )


PURGED = {
    "inputs": (_inputs, "decision_inputs", "ciphertext"),
    "notes": (_notes, "notes", "sealed"),
    "written": (_written, "written_items", "body"),
}


def _purge(store: AuditStore, what: str) -> int:
    purges = {
        "inputs": store.purge_inputs,
        "notes": store.purge_notes,
        "written": store.purge_written,
    }
    return purges[what](30)


def _left(store: AuditStore, table: str, where: str = "") -> int:
    with store._db.snapshot() as db:
        return int(db.all(f"SELECT COUNT(*) AS n FROM {table} {where}")[0]["n"])


@pytest.fixture
def small(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_retention, "PURGE_BATCH", BATCH)
    monkeypatch.setattr(agent_store, "STALE_BATCH", BATCH)


@pytest.fixture
def few(monkeypatch: pytest.MonkeyPatch) -> int:
    """A batch of two, where the purge runs on the store as it is: the lock's baselines
    (tests/baselines/lock_*.json) hold what each site sends in it, by the largest batch seen."""
    monkeypatch.setattr(_retention, "PURGE_BATCH", 2)
    return 2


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
            _decisions(target, 3 * BATCH)
            _purged_decisions(target, purged)
            _notes(target, 3 * BATCH)
            with _costed(store, monkeypatch) as cost:
                assert store.erase_later_notes(30) == 3 * BATCH
            assert _left(store, "notes", "WHERE sealed IS NOT NULL") == 0
            assert len(cost.locked) == 3
            costs.append((max(cost.locked), max(cost.plain)))
    (locked_small, plain_small), (locked_large, plain_large) = costs
    assert locked_large <= 1.5 * locked_small, costs
    assert plain_large <= 1.5 * plain_small, costs


def test_later_notes_on_one_decision_read_its_events_once_a_page(
    targets: tuple[str, str], small: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Notes on one decision with 200 events before its erasure, and with 2,000: under the chain's
    lock a batch reads none of them, and outside it a page of twenty notes reads them once, not
    twenty times."""
    costs = []
    for target, events in zip(targets, (200, 2000), strict=True):
        with AuditStore(target) as store:
            one = f"'{ONE}'"
            _decisions(target, 1)
            _events(target, events, "feedback.recorded", "a", one)
            _events(target, 1, "input.purged", "c", one)
            _notes(target, 3 * BATCH, one)
            _figures(target, "audit_events", "notes", "decisions")
            with store._db.session(exclusive=False) as db:
                whole = "SELECT event || '' FROM audit_events WHERE decision_id = ? ORDER BY seq"
                once = _cost(db, whole, (ONE,))
            with _costed(store, monkeypatch) as cost:
                assert store.erase_later_notes(30) == 3 * BATCH
            assert len(cost.locked) == 3
            costs.append((max(cost.locked), max(cost.plain), once))
    (locked_small, _, _), (locked_large, plain_large, once) = costs
    assert locked_large <= 1.5 * locked_small, costs
    assert plain_large <= 4 * once, costs


@pytest.mark.parametrize("what", list(PURGED))
def test_a_purge_batch_does_not_pass_over_what_the_sweep_already_took(
    db_target: str, small: None, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """Under the chain's lock the sixtieth batch reads what the second does, while an export
    elsewhere keeps Postgres from forgetting the rows deleted meanwhile, and so does the last
    look, which finds nothing. What is read outside the lock goes on from the last batch too, but
    for the look from the start again."""
    batches = 60
    plant, table, _ = PURGED[what]
    with AuditStore(db_target) as store:
        _decisions(db_target, batches * BATCH)
        plant(db_target, batches * BATCH)
        _figures(db_target, table, "decisions")
        with _old_snapshot(db_target), _costed(store, monkeypatch) as cost:
            assert _purge(store, what) == batches * BATCH
        assert _left(store, table, f"WHERE {PURGED[what][2]} IS NOT NULL") == 0
        assert len(cost.locked) <= batches + 1
        assert max(cost.locked) <= 2 * cost.locked[1], cost.locked
        *batched, _ = cost.outside
        assert not batched or max(batched) <= 2 * batched[1], batched


def test_a_purge_of_written_texts_with_none_due_takes_no_lock(
    db_target: str, few: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Erased items keep their rows, so each later purge passes over them all to find nothing:
    never under the chain's lock."""
    with AuditStore(db_target) as store:
        _written(db_target, 3 * few)
        assert store.purge_written(30) == 3 * few
        with _costed(store, monkeypatch) as cost:
            assert store.purge_written(30) == 0
        assert cost.locked == []
        assert len(cost.outside) == 1


@pytest.mark.parametrize("what", list(PURGED))
def test_a_purge_still_takes_an_older_row_that_came_behind_it(
    db_target: str, small: None, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """A row past its age that commits while the sweep runs, and sorts before what the sweep
    already took, goes in the same run."""
    early = "00000000-0000-4000-8000-000000000000"
    late = {
        "inputs": "INSERT INTO decision_inputs(decision_id, created_at, ciphertext) "
        f"VALUES ('{ONE}', '1999-01-01T00:00:00.000+00:00', 'x')",
        "notes": "INSERT INTO notes(id, decision_id, event, created_at, sealed) VALUES "
        f"('{early}', '{ONE}', 'feedback.recorded', '1999-01-01T00:00:00.000+00:00', 's')",
        "written": "INSERT INTO written_items(id, round_id, org, item, body, sealed, created_at) "
        f"VALUES ('{early}', '{early}', 'org', 'late', 'x', 0, '{OLD}')",
    }[what]
    plant, table, column = PURGED[what]

    def between(begun: int) -> None:
        if begun == 1:  # the first batch is gone, and with it the row that had this name
            _plant(db_target, (late, ()))

    with AuditStore(db_target) as store:
        _decisions(db_target, 2 * BATCH)
        plant(db_target, 2 * BATCH)
        with _costed(store, monkeypatch, between):
            assert _purge(store, what) == 2 * BATCH + 1
        assert _left(store, table, f"WHERE {column} IS NOT NULL") == 0


@pytest.mark.parametrize("what", list(PURGED))
@pytest.mark.parametrize("held", ["readers", "readers and unchained"])
def test_a_purge_needs_no_connection_that_others_can_hold(
    few: int, monkeypatch: pytest.MonkeyPatch, what: str, held: str
) -> None:
    """A purge finishes while exports hold every reader, without a wait for one, and while uploads
    hold the unchained connections too: it then looks under the chain's lock, as it must."""
    plant, table, column = PURGED[what]
    monkeypatch.setenv("MENDARI_DB_CONNECT_WAIT_S", "0.5")
    with postgres_target() as target, AuditStore(target) as store:
        _decisions(target, 3 * few)
        plant(target, 3 * few)
        backend: Any = store._db
        pools = [(backend._readers, backend.bounds.readers)]
        if held != "readers":
            pools.append((backend._unchained, backend.bounds.unchained))
        looked: list[bool] = []
        outside = store._outside

        def seen(read: Read) -> list[dict[str, Any]] | None:
            looked.append((rows := outside(read)) is not None)
            return rows

        monkeypatch.setattr(store, "_outside", seen)
        with ExitStack() as holding:
            for pool, size in pools:
                for _ in range(size):
                    holding.enter_context(pool.connection())
            assert _purge(store, what) == 3 * few
        assert set(looked) == {held == "readers"}  # True: the look was made at once
        assert _left(store, table, f"WHERE {column} IS NOT NULL") == 0


@pytest.mark.parametrize("due", ["both", "uploads", "jobs"])
def test_an_upload_sweep_does_not_pass_over_the_live_ones_in_every_batch(
    targets: tuple[str, str], small: None, monkeypatch: pytest.MonkeyPatch, due: str
) -> None:
    """Four times the uploads and jobs cost about four times as much, not sixteen: where both
    have something to clear, and where one has nothing while the other fills batch after batch."""
    totals = []
    for target, count in zip(targets, (400, 1600), strict=True):
        stale = 0 if due == "jobs" else count // 2
        with AuditStore(target) as store:
            _uploads(target, count, stale)
            _jobs(target, count, 0 if due == "uploads" else count // 2)
            _figures(target, "store_uploads", "store_jobs")
            with _costed(store, monkeypatch) as cost:
                assert AgentStore(store).purge_uploads() == stale
            assert _left(store, "store_uploads") == count - stale
            assert _left(store, "store_jobs", "WHERE state = 'failed' AND lines <> '[]'") == 0
            totals.append(sum(cost.unchained))
    assert totals[1] <= 6 * totals[0], totals


def _uploads(target: str, count: int, stale: int) -> None:
    """Uploads, `stale` of them past their time: every other one, from the first."""
    live = clock.utc_now().isoformat(timespec="milliseconds")
    _plant(
        target,
        (
            f"{_numbers(target)}INSERT INTO store_uploads"
            "(id, org, created_by, size, sha256, created_at) "
            f"SELECT {_id(target, '4')}, 'org', 'a', 1, 'x', "
            "CASE WHEN i % 2 = 1 AND i < ? THEN ? ELSE ? END FROM numbers",
            (count, 2 * stale, OLD, live),
        ),
    )


def _jobs(target: str, count: int, failed: int) -> None:
    """Evaluation jobs that hold lines, `failed` of them failed: every other one, from the first."""
    _plant(
        target,
        (
            f"{_numbers(target)}INSERT INTO store_jobs(id, org, target, dataset, dataset_sha256, "
            "dataset_cases, config, state, done, total, lines, created_by, created_at) "
            f"SELECT {_id(target, '5')}, 'org', 't', 'd', 'x', 1, '{{}}', "
            "CASE WHEN i % 2 = 1 AND i < ? THEN 'failed' ELSE 'running' END, 0, 1, '[1]', "
            "'a', ? FROM numbers",
            (count, 2 * failed, OLD),
        ),
    )
