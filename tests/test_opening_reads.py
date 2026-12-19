# SPDX-License-Identifier: Apache-2.0
"""A converted session's opening (ADR-0038, point 1; E3 batch 2, notes/plans/e3-completion.md):
`Backend.session(exclusive=True, reads=[Read(...), ...])`.

- **One round trip.** On Postgres the opening is one pipeline with one Sync: `BEGIN` and its
  bounds, `arrived`, the chain's lock, `granted` (`xid`, `pid`), the chain's head, each read
  with its parameters, then `read`. For 1 to 6 reads the session costs the same round trips on
  the wire as for none (the pool's check of the connection, the opening, `COMMIT`), counted by
  a proxy (`tests/support/delay_proxy.py`), straight and through a pooler (PgBouncer in
  transaction mode, `MENDARI_TEST_POOLER_URL`).
- **The lock before the reads**: a watcher reads `pg_locks` while a read runs, and finds the
  chain's lock granted to the reading backend.
- **A refusal leaves the connection clean**: a lock whose wait runs out (`StoreBusy("lock")`) or
  a locked read's row another transaction holds (`FOR UPDATE NOWAIT`: `StoreBusy("row")`, at
  once, not at the lock's bound) is rolled back; each connection of the pool, taken again, is
  idle, and the next session writes.
- **The lock's wait, measured on the server**: with the lock held 400 ms by a watcher,
  `_lock_timed` reads the wait from `granted` less `arrived`, for a converted opening as for
  stage 1's single message; a pipeline stamped after the lock would read about 0, which the
  test plants and catches.
- **What the opening gives**, on both databases: each read's rows (`found`), the chain's head
  (`head_rows`, the head `chain_head` then reads without a statement), and on Postgres the
  stamps (`opened`), in their order. A text read (stage 1) is unchanged.

Every value is synthetic."""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psycopg
import pytest

from mendari import AuditStore
from mendari.core import db as db_module
from mendari.core.db import Bounds, PostgresBackend, Read, chain_head, timing_the_lock
from mendari.errors import StoreBusy
from tests.conftest import _WORKER_DB_LOCK, POSTGRES_URL, postgres_target
from tests.support.delay_proxy import proxy
from tests.support.timing import time_bound

POOLER_URL = os.environ.get("MENDARI_TEST_POOLER_URL", "").strip()
PROBE = "CREATE TABLE probe_rows (k TEXT PRIMARY KEY, n INTEGER)"


def reads_of(n: int) -> list[Read]:
    """`n` reads, each with its own parameters, some locking their rows."""
    return [
        Read("SELECT k, n FROM probe_rows WHERE n >= ? ORDER BY k", (i,), lock=i % 2 == 1)
        for i in range(n)
    ]


def seeded(store: AuditStore) -> None:
    with store._db.session(exclusive=False) as db:
        db.all(PROBE)
        for i in range(4):
            db.all("INSERT INTO probe_rows (k, n) VALUES (?, ?)", (f"r{i}", i))


@pytest.fixture
def pg_store() -> Iterator[AuditStore]:
    with postgres_target() as url, AuditStore(url) as store:
        seeded(store)
        yield store


@pytest.fixture(params=["sqlite", "postgres"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[AuditStore]:
    if request.param == "sqlite":
        with AuditStore(str(tmp_path / "audit.db")) as opened:
            seeded(opened)
            yield opened
        return
    with postgres_target() as url, AuditStore(url) as opened:
        seeded(opened)
        yield opened


# -- what the opening gives -------------------------------------------------------------------


@pytest.mark.parametrize("n", [0, 1, 3])
def test_the_opening_gives_each_read_s_rows_the_head_and_its_stamps(
    store: AuditStore, n: int
) -> None:
    with store._db.session(exclusive=False) as db:
        want = [db.all(read.sql, read.params) for read in reads_of(n)]
    with store._db.session(exclusive=True, reads=reads_of(n)) as db:
        assert db.converted
        assert db.found == want
        assert set(db.head_rows) == {"audit_events"}
        head = chain_head(db, "audit_events")
        if store._db.kind == "postgres":
            stamps = db.opened
            assert stamps is not None and {"xid", "pid"} <= set(stamps)
            assert stamps["arrived"] <= stamps["granted"] <= stamps["read"]
        else:
            assert db.opened is None
    assert head[0] is None  # an empty chain: the genesis follows


def test_a_text_read_is_stage_one_s_and_unconverted(store: AuditStore) -> None:
    with store._db.session(exclusive=True, reads="SELECT count(*) AS n FROM probe_rows") as db:
        assert not db.converted and db.found == [] and db.head_rows == {}
        assert db.opened is not None and db.opened["n"] == 4


def test_an_opening_read_is_an_exclusive_session_s(store: AuditStore) -> None:
    with (
        pytest.raises(ValueError, match="exclusive"),
        store._db.session(exclusive=False, reads=[Read("SELECT 1 AS one")]),
    ):
        pass


# -- one round trip -------------------------------------------------------------------------


@contextmanager
def through_a_proxy(url: str) -> Iterator[tuple[Any, str]]:
    """`url` served through the counting proxy (no delay), TLS off so that it can read."""
    parts = urlsplit(url)
    with proxy((parts.hostname or "localhost", parts.port or 5432)) as counting:
        through = url.replace(parts.netloc.split("@")[-1], f"127.0.0.1:{counting.port}", 1)
        through += ("&" if "?" in through else "?") + "sslmode=disable"
        yield counting, through


@pytest.fixture
def pooled_url() -> Iterator[str]:
    """An empty database of its own, served through the pooler (`tests/test_round_trips.py`
    says why a schema will not do there)."""
    if not (POSTGRES_URL and POOLER_URL):
        pytest.skip("set MENDARI_TEST_POOLER_URL to run through a pooler (PgBouncer)")
    name = f"opening_reads_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
        connection.execute("SELECT pg_advisory_lock(%s)", (_WORKER_DB_LOCK,))
        try:
            connection.execute(f'CREATE DATABASE "{name}"')
        finally:
            connection.execute("SELECT pg_advisory_unlock(%s)", (_WORKER_DB_LOCK,))
    try:
        yield re.sub(r"/[^/?]+(\?|$)", f"/{name}\\1", POOLER_URL, count=1)
    finally:
        with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.mark.parametrize("route", ["straight", "pooled"])
def test_one_to_six_reads_take_one_round_trip(route: str, request: pytest.FixtureRequest) -> None:
    """For none and for 1 to 6 reads, a converted session takes three round trips on the wire:
    the pool's check of its connection, the opening, and `COMMIT`."""
    if not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL to run the Postgres backend tests")
    if route == "pooled":
        target = request.getfixturevalue("pooled_url")
    else:
        target = request.getfixturevalue("pg_target")
    with through_a_proxy(target) as (counting, through), AuditStore(through) as store:
        seeded(store)
        trips = {}
        for n in range(7):
            with store._db.session(exclusive=True, reads=reads_of(n)):
                pass  # warm: the writers' connections made
            counting.reset()
            with store._db.session(exclusive=True, reads=reads_of(n)) as db:
                assert len(db.found) == n
            trips[n] = counting.counts().round_trips
    assert trips == dict.fromkeys(range(7), 3), trips


@pytest.fixture
def pg_target() -> Iterator[str]:
    with postgres_target() as url:
        yield url


# -- the lock before the reads ----------------------------------------------------------------


def test_the_lock_is_held_while_the_reads_run(pg_store: AuditStore) -> None:
    """A watcher finds the backend running the opening's read (a read that waits for a lock the
    watcher holds until it has looked) and, while it runs, the chain's advisory lock granted to
    that backend in `pg_locks`."""
    backend = pg_store._db
    assert isinstance(backend, PostgresBackend)
    backend.bounds = Bounds(lock_s=20.0)
    seen: dict[str, Any] = {}
    held, done = threading.Event(), threading.Event()
    key = backend.lock_key + 1  # the watcher's, not the chain's
    reading = f"SELECT 1 AS one FROM pg_advisory_xact_lock({key})"

    def watch() -> None:
        with psycopg.connect(POSTGRES_URL, autocommit=True) as watcher:
            watcher.execute("SELECT pg_advisory_lock(%s)", (key,))
            held.set()
            ends = time.monotonic() + 10
            while not done.is_set() and time.monotonic() < ends:
                row = watcher.execute(
                    "SELECT a.pid, EXISTS (SELECT 1 FROM pg_locks l WHERE l.pid = a.pid "
                    "AND l.locktype = 'advisory' AND l.granted) AS locked "
                    "FROM pg_stat_activity a WHERE a.pid <> pg_backend_pid() "
                    "AND a.state = 'active' AND a.wait_event_type = 'Lock' AND a.query LIKE %s",
                    (f"%{reading}%",),
                ).fetchone()
                if row is not None:
                    seen["pid"], seen["locked"] = row
                    return
                time.sleep(0.01)

    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        assert held.wait(30)
        with backend.session(exclusive=True, reads=[Read(reading)]) as db:
            pid = db.opened["pid"] if db.opened else None
    finally:
        done.set()
        watcher.join()
    assert seen == {"pid": pid, "locked": True}


# -- a refusal leaves the connection clean ------------------------------------------------------


def writers_idle(store: AuditStore) -> None:
    backend = store._db
    assert isinstance(backend, PostgresBackend) and backend._writers is not None
    stats = backend._writers.get_stats()
    assert stats.get("connections_lost", 0) == 0, stats
    for _ in range(backend.bounds.writers):
        with backend._writers.connection() as connection:
            assert connection.info.transaction_status == psycopg.pq.TransactionStatus.IDLE


@contextmanager
def the_chain_s_lock_held(store: AuditStore) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(POSTGRES_URL, autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (store._db.lock_key,))  # type: ignore[attr-defined]
        try:
            yield holder
        finally:
            holder.execute("SELECT pg_advisory_unlock_all()")


def test_a_refused_lock_leaves_the_connection_clean_and_the_pool_whole(
    pg_store: AuditStore,
) -> None:
    backend = pg_store._db
    backend.bounds = Bounds(lock_s=0.2)
    with the_chain_s_lock_held(pg_store):
        for _ in range(3):
            with (
                pytest.raises(StoreBusy) as refused,
                backend.session(exclusive=True, reads=reads_of(2)),
            ):
                pass
            assert refused.value.wait == "lock"
    writers_idle(pg_store)
    with backend.session(exclusive=True, reads=reads_of(2)) as db:
        db.all("INSERT INTO probe_rows (k, n) VALUES ('after', 9)")
    with backend.session(exclusive=False) as db:
        assert db.one("SELECT n FROM probe_rows WHERE k = 'after'") == {"n": 9}


def test_a_row_another_holds_is_refused_at_once_as_busy(pg_store: AuditStore) -> None:
    """A locked read (`FOR UPDATE NOWAIT`) meets a row another transaction holds: refused at
    once, `StoreBusy("row")`, well within the lock's bound (20 s), the transaction rolled back;
    the next session, the row released, reads it locked."""
    backend = pg_store._db
    backend.bounds = Bounds(lock_s=20.0)
    locked = [Read("SELECT k FROM probe_rows WHERE k = ?", ("r1",), lock=True)]
    with psycopg.connect(POSTGRES_URL, autocommit=False) as holder:
        with backend.session(exclusive=False) as db:
            schema = db.one("SELECT current_schema() AS s")
        assert schema is not None
        holder.execute(f'SET search_path TO "{schema["s"]}"')
        holder.execute("SELECT k FROM probe_rows WHERE k = 'r1' FOR UPDATE")
        for _ in range(3):
            asked = time.monotonic()
            with pytest.raises(StoreBusy) as refused, backend.session(exclusive=True, reads=locked):
                pass
            assert refused.value.wait == "row"
            assert time.monotonic() - asked < time_bound(10.0)  # half the lock's bound
        # The chain's lock was granted before the row was refused: timed as held, from the
        # refusal's answer to its rollback, its wait the server's (the lock's grant).
        with (
            timing_the_lock() as times,
            pytest.raises(StoreBusy),
            backend.session(exclusive=True, reads=locked),
        ):
            pass
        assert times.sessions == 1 and times.held_ms > 0
        holder.rollback()
    writers_idle(pg_store)
    with backend.session(exclusive=True, reads=locked) as db:
        assert db.found == [[{"k": "r1"}]]


def test_a_table_lock_waited_for_by_an_unlocked_read_is_the_lock_s_wait(
    pg_store: AuditStore,
) -> None:
    """A read that locks no row (`lock` false) meets a table a migration holds (ACCESS
    EXCLUSIVE): it waits the lock's bound and is `StoreBusy("lock")`, never `row` (which is
    refused at once); the connection and the pool are whole after."""
    backend = pg_store._db
    backend.bounds = Bounds(lock_s=0.3)
    unlocked = [Read("SELECT k FROM probe_rows WHERE k = ?", ("r1",))]
    with psycopg.connect(POSTGRES_URL, autocommit=False) as holder:
        with backend.session(exclusive=False) as db:
            schema = db.one("SELECT current_schema() AS s")
        assert schema is not None
        holder.execute(f'SET search_path TO "{schema["s"]}"')
        holder.execute("LOCK TABLE probe_rows IN ACCESS EXCLUSIVE MODE")
        asked = time.monotonic()
        with pytest.raises(StoreBusy) as refused, backend.session(exclusive=True, reads=unlocked):
            pass
        assert refused.value.wait == "lock"
        assert time.monotonic() - asked >= 0.3
        holder.rollback()
    writers_idle(pg_store)
    with backend.session(exclusive=True, reads=unlocked) as db:
        assert db.found == [[{"k": "r1"}]]


# -- the lock's wait, measured on the server ----------------------------------------------------


# How long the lock is held once a session waits for it.
HELD_S = 1.0


def waiting_behind(watcher: psycopg.Connection[Any], holder: psycopg.Connection[Any]) -> bool:
    """Whether a session waits for what `holder`'s holds, as the server says."""
    row = watcher.execute(
        "SELECT count(*) FROM pg_locks l WHERE NOT l.granted AND %s = ANY(pg_blocking_pids(l.pid))",
        (holder.info.backend_pid,),
    ).fetchone()
    return row is not None and row[0] > 0


def waited_ms(store: AuditStore, reads: Any) -> float:
    """What `_lock_timed` reads of the lock's wait, the lock held for `HELD_S` from when the
    server says the session waits for it, however long the session took to begin."""
    with psycopg.connect(POSTGRES_URL, autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (store._db.lock_key,))  # type: ignore[attr-defined]

        def let_go() -> None:
            with psycopg.connect(POSTGRES_URL, autocommit=True) as watcher:
                until = time.monotonic() + 30
                while not waiting_behind(watcher, holder) and time.monotonic() < until:
                    time.sleep(0.01)
            time.sleep(HELD_S)
            holder.execute("SELECT pg_advisory_unlock_all()")

        store._db.bounds = Bounds(lock_s=20.0)
        release = threading.Thread(target=let_go)
        release.start()
        try:
            with timing_the_lock() as times, store._db.session(exclusive=True, reads=reads):
                pass
        finally:
            release.join()
    assert times.sessions == 1
    return times.wait_ms


@pytest.mark.parametrize("opening", ["converted", "stage one"])
def test_the_lock_s_wait_is_read_from_the_server_s_stamps(
    pg_store: AuditStore, opening: str
) -> None:
    reads: Any = reads_of(2) if opening == "converted" else "SELECT 1 AS one"
    assert waited_ms(pg_store, reads) >= HELD_S * 1000 * 0.95


def test_a_pipeline_stamped_after_the_lock_is_caught(
    pg_store: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Planted: `arrived` sent after the lock, so the stamps hold no wait: the figure reads
    about 0 where the lock was waited `HELD_S`, which the test above refuses."""
    statements = db_module._opening_statements

    def stamped_after(*args: Any) -> Any:
        listed = statements(*args)
        arrived = next(s for s in listed if s[0] == "arrived")
        listed.remove(arrived)
        at = next(n for n, s in enumerate(listed) if s[0] == "granted")
        listed.insert(at, arrived)
        return listed

    monkeypatch.setattr(db_module, "_opening_statements", stamped_after)
    assert waited_ms(pg_store, reads_of(2)) < time_bound(HELD_S / 2) * 1000
