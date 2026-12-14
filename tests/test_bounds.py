# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, points 1 to 3: every wait on the database is bounded.

- **Every transaction begins with its bounds** (Postgres): one statement on an autocommit
  connection, `BEGIN` at its isolation level and, for that transaction only, how long it may
  wait for a lock (`MENDARI_DB_LOCK_WAIT_S`, 5 s), how long one statement may run
  (`MENDARI_DB_STATEMENT_S`, 30 s) and how long it may sit idle (`MENDARI_DB_IDLE_S`, 15 s).
  An exclusive session takes the chain's lock in that statement, a snapshot is `REPEATABLE
  READ, READ ONLY` in it, and a named long read (a verification, an export) takes the longer
  bound. Each has an off value, 0. SQLite keeps its busy timeout, read from the lock's setting.
- **Readers never wait behind writers:** a store has four pools, `MENDARI_DB_POOL` (4)
  connections for reads, `MENDARI_DB_WRITERS` (2) for exclusive sessions,
  `MENDARI_DB_COUNTERS` (2) for counters' unchained writes (ADR-0036,
  `tests/test_counter_isolation.py`) and `MENDARI_DB_UNCHAINED` (2) for unchained writes kept
  together (ADR-0038, `tests/test_counter_isolation.py`), and taking one waits
  `MENDARI_DB_CONNECT_WAIT_S` (30 s) at most, a counter's the lock's bound at most. A counter
  stalled on a held row holds a counter's connection, never a reader's.
- **A wait that runs out is one error, `StoreBusy`,** naming the wait: `lock`, `statement`,
  `idle`, `connection` or `row` (a row another transaction held, refused at once). Nothing of
  the work was committed.

The bounds here are the test's (a fraction of a second), set as a deployment sets them, in the
environment, before the store opens. The figures timed are wall-clock: another engineer's run
on the same machine can slow them, so each allows a margin.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from mendari import settings
from mendari.core import db as db_module
from mendari.core.audit import _CHAIN_LOCK, AuditStore
from mendari.core.db import Bounds
from mendari.errors import MendariError, StoreBusy
from tests.conftest import ROOT
from tests.support import round_trips
from tests.support.released import catalog, postgres
from tests.support.timing import time_bound

# What a wait may take beyond its bound here: a thread to wake, a statement to come back.
MARGIN_S = time_bound(1.5)


def bounded(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    """Set the database's bounds for the stores a test opens next (`MENDARI_DB_<NAME>`)."""
    for name, value in values.items():
        monkeypatch.setenv(f"MENDARI_DB_{name.upper()}", value)


def shown(db: Any, name: str) -> str:
    """A setting as the transaction sees it, on either database (Postgres's `SHOW`)."""
    row = db.one(f"SHOW {name}")
    return str(next(iter(row.values())))


@contextmanager
def timed() -> Iterator[Callable[[], float]]:
    started = time.monotonic()
    finished: list[float] = []
    try:
        yield lambda: (finished[0] if finished else time.monotonic()) - started
    finally:
        finished.append(time.monotonic())


def in_thread(work: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
    """Run `work` on a thread of its own; its result or its error lands in the list."""
    outcome: list[Any] = []

    def run() -> None:
        try:
            outcome.append(work())
        except BaseException as error:  # the test reads it
            outcome.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


# -- the settings ------------------------------------------------------------------------------


def test_each_bound_has_its_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "LOCK_WAIT_S",
        "STATEMENT_S",
        "IDLE_S",
        "CONNECT_WAIT_S",
        "POOL",
        "WRITERS",
        "COUNTERS",
        "UNCHAINED",
    ):
        monkeypatch.delenv(f"MENDARI_DB_{name}", raising=False)
    assert settings.database_bounds() == Bounds(
        lock_s=5.0,
        statement_s=30.0,
        idle_s=15.0,
        connect_s=30.0,
        readers=4,
        writers=2,
        counters=2,
        unchained=2,
    )
    assert Bounds().connections == 10  # 4+2+2+2 a store: 20 with the registry's


def test_each_wait_has_an_off_value_and_takes_a_fraction(monkeypatch: pytest.MonkeyPatch) -> None:
    bounded(monkeypatch, lock_wait_s="0", statement_s="0", idle_s="0", connect_wait_s="0")
    off = settings.database_bounds()
    assert (off.lock_s, off.statement_s, off.idle_s, off.connect_s) == (0, 0, 0, 0)
    bounded(
        monkeypatch,
        lock_wait_s="0.25",
        statement_s="12",
        pool="8",
        writers="3",
        counters="5",
        unchained="7",
    )
    taken = settings.database_bounds()
    assert (
        taken.lock_s,
        taken.statement_s,
        taken.readers,
        taken.writers,
        taken.counters,
        taken.unchained,
    ) == (0.25, 12, 8, 3, 5, 7)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LOCK_WAIT_S", "-1"),
        ("STATEMENT_S", "5s"),
        ("IDLE_S", "1e3"),
        ("CONNECT_WAIT_S", "3601"),
        ("POOL", "0"),
        ("WRITERS", "two"),
        ("POOL", "101"),
        ("COUNTERS", "0"),
        ("COUNTERS", "101"),
        ("UNCHAINED", "0"),
        ("UNCHAINED", "101"),
    ],
)
def test_a_bound_that_is_not_one_stops_startup_naming_itself(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(f"MENDARI_DB_{name}", value)
    with pytest.raises(MendariError) as refused:
        settings.database_bounds()
    assert str(refused.value) == (
        f"MENDARI_DB_{name} is a whole number, 1 to 100"
        if name in ("POOL", "WRITERS", "COUNTERS", "UNCHAINED")
        else f"MENDARI_DB_{name} is a number of seconds, 0 (no bound) to 3600"
    )


# -- each transaction begins with its bounds ---------------------------------------------------


def test_a_transaction_holds_its_bounds_and_they_end_with_it(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Postgres: each bound is the transaction's own (`SET LOCAL`), in the statement that begins
    it, and gone with it: the next transaction on the same connection (one reader here) has
    the server's. An exclusive session holds the chain's lock from that statement on, and a
    snapshot reads one snapshot and writes nothing."""
    if not postgres(db_target):
        pytest.skip("Postgres's settings")
    bounded(monkeypatch, lock_wait_s="5", statement_s="30", idle_s="15", pool="1", writers="1")
    store = AuditStore(db_target)
    backend = store._db
    try:
        for opened in (
            lambda: backend.session(exclusive=False),
            lambda: backend.session(exclusive=True),
            backend.snapshot,
        ):
            with opened() as db:
                assert shown(db, "lock_timeout") == "5s"
                assert shown(db, "statement_timeout") == "30s"
                assert shown(db, "idle_in_transaction_session_timeout") == "15s"
        with backend.session(exclusive=True) as db:
            held = db.one(
                "SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' "
                "AND pid = pg_backend_pid() AND objid = ? AND granted",
                (_CHAIN_LOCK,),
            )
            assert held is not None and held["n"] == 1
            assert shown(db, "transaction_isolation") == "read committed"
        with backend.session(exclusive=False) as db:
            assert shown(db, "transaction_isolation") == "read committed"
            assert shown(db, "transaction_read_only") == "off"
        with backend.snapshot() as db:
            assert shown(db, "transaction_isolation") == "repeatable read"
            assert shown(db, "transaction_read_only") == "on"
        # The one reader's connection, outside any of them: the server's own settings.
        rows = backend.ping(
            "SELECT current_setting('lock_timeout') AS lock_wait, "
            "current_setting('idle_in_transaction_session_timeout') AS idle",
            2.0,
        )
        assert rows == [{"lock_wait": "0", "idle": "0"}]
    finally:
        store.close()


def test_a_named_long_read_takes_the_longer_bound(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not postgres(db_target):
        pytest.skip("Postgres's settings")
    bounded(monkeypatch, statement_s="30", idle_s="15")
    store = AuditStore(db_target)
    try:
        for opened in (
            lambda: store._db.session(exclusive=False, long=True),
            lambda: store._db.snapshot(long=True),
        ):
            with opened() as db:
                assert shown(db, "statement_timeout") == "10min"
                assert shown(db, "idle_in_transaction_session_timeout") == "10min"
                assert shown(db, "lock_timeout") == "5s"
    finally:
        store.close()


def test_the_off_value_takes_each_bound_off(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off is no bound of Mendari's: the transaction keeps the server's own setting (none, on
    the test's server). On SQLite, the busy timeout is SQLite's longest."""
    bounded(monkeypatch, lock_wait_s="0", statement_s="0", idle_s="0")
    store = AuditStore(db_target)
    try:
        with store._db.session(exclusive=True) as db:
            if postgres(db_target):
                assert shown(db, "lock_timeout") == "0"
                assert shown(db, "statement_timeout") == "0"
                assert shown(db, "idle_in_transaction_session_timeout") == "0"
            else:
                assert db.one("PRAGMA busy_timeout") == {"timeout": 2_147_483_000}
    finally:
        store.close()


def test_off_sends_no_bound_and_waits_for_a_connection_without_end() -> None:
    """Each bound at 0 is left out of the statement that begins a transaction (the database's
    own setting holds), and a connection is waited for as long as a thread can wait."""
    off = Bounds(lock_s=0, statement_s=0, idle_s=0, connect_s=0)
    assert off.begin("READ COMMITTED") == "BEGIN ISOLATION LEVEL READ COMMITTED"
    assert off.begin("READ COMMITTED", long=True) == "BEGIN ISOLATION LEVEL READ COMMITTED"
    assert db_module._connection_wait(off.connect_s) == threading.TIMEOUT_MAX
    assert db_module._connection_wait(off.counter_connect_s) == threading.TIMEOUT_MAX
    assert db_module._connection_wait(2.5) == 2.5
    assert off.sqlite_busy_s == db_module.SQLITE_LONGEST_WAIT_S
    on = Bounds()
    assert on.begin("READ COMMITTED", lock_key=7) == (
        "BEGIN ISOLATION LEVEL READ COMMITTED; SET LOCAL lock_timeout = 5000; "
        "SET LOCAL statement_timeout = 30000; "
        "SET LOCAL idle_in_transaction_session_timeout = 15000; SELECT pg_advisory_xact_lock(7)"
    )
    # An open reads the mark and the catalog with the ordinary bounds, and takes the long read's
    # from where it changes the schema (re-check 2's round, A: the whole open had the long one).
    assert on.opening(7) == (
        "BEGIN ISOLATION LEVEL READ COMMITTED; SET LOCAL lock_timeout = 60000; "
        "SELECT pg_advisory_xact_lock(7); SET LOCAL lock_timeout = 5000; "
        "SET LOCAL statement_timeout = 30000; "
        "SET LOCAL idle_in_transaction_session_timeout = 15000"
    )
    assert on.changing() == (
        "SET LOCAL lock_timeout = 5000; SET LOCAL statement_timeout = 600000; "
        "SET LOCAL idle_in_transaction_session_timeout = 600000"
    )
    assert off.changing() is None


def test_sqlite_s_busy_timeout_is_the_lock_s_bound(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    bounded(monkeypatch, lock_wait_s="2.5")
    store = AuditStore(str(tmp_path / "audit.db"))
    try:
        for exclusive in (False, True):
            with store._db.session(exclusive=exclusive) as db:
                assert db.one("PRAGMA busy_timeout") == {"timeout": 2500}
    finally:
        store.close()


def test_a_session_begins_in_one_round_trip(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pool's check of its connection, then one statement that begins the transaction with
    its bounds (and takes the lock, or sets the snapshot): a plain session makes the round
    trips it made before, an exclusive one and a snapshot one fewer."""
    if not postgres(db_target):
        pytest.skip("round trips are counted on Postgres")
    store = AuditStore(db_target)
    counter = round_trips.install()
    try:
        for kind, opened in (
            ("shared", lambda: store._db.session(exclusive=False)),
            ("exclusive", lambda: store._db.session(exclusive=True)),
            ("snapshot", store._db.snapshot),
        ):
            with counter.measure() as measured, opened() as db:
                db.one("SELECT 1 AS one")
            (session,) = measured.sessions
            assert (session.kind, session.opening, session.statements, session.closing) == (
                kind,
                2,
                1,
                1,
            )
    finally:
        round_trips.uninstall()
        store.close()


# -- a wait that runs out is `StoreBusy` -------------------------------------------------------


@contextmanager
def budget_row_held(
    store: AuditStore, db_target: str, provider: str = "llm"
) -> Iterator[int | None]:
    """Another writer holds today's row of a provider type's budget (`llm`) and stalls, its
    transaction open: a serverless instance frozen mid-write, a connection half open; on
    Postgres, the server's id of its backend (`waiting_behind`). (On SQLite it holds the
    database's write lock.)"""
    store.consume(provider, daily_limit=None)  # the row exists
    if postgres(db_target):
        import psycopg

        with psycopg.connect(db_target, autocommit=True) as holder:
            holder.execute("BEGIN")
            holder.execute(
                "UPDATE provider_usage SET calls = calls WHERE provider = %s", (provider,)
            )
            pid = holder.execute("SELECT pg_backend_pid()").fetchone()
            try:
                yield None if pid is None else int(pid[0])
            finally:
                holder.execute("ROLLBACK")
        return
    import sqlite3

    local = sqlite3.connect(db_target, isolation_level=None)
    try:
        local.execute("BEGIN IMMEDIATE")
        local.execute("UPDATE provider_usage SET calls = calls WHERE provider = ?", (provider,))
        yield None
        local.execute("ROLLBACK")
    finally:
        local.close()


def test_a_wait_behind_a_held_row_ends_at_the_lock_bound(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A counter a decision writes (a daily budget) behind a stalled writer waits the lock's
    bound, no more, and raises `StoreBusy`; its connection serves the next session (one
    reader here)."""
    bounded(monkeypatch, lock_wait_s="0.5", pool="1")
    store = AuditStore(db_target)
    try:
        with budget_row_held(store, db_target), timed() as took, pytest.raises(StoreBusy) as busy:
            store.consume("llm", daily_limit=None)
        assert busy.value.wait == "lock"
        assert 0.4 <= took() < 0.5 + MARGIN_S, took()
        store.consume("llm", daily_limit=None)  # the holder has gone: counted
        assert store.usage("llm") == 2
    finally:
        store.close()


def test_a_statement_past_its_bound_ends_and_its_connection_serves_again(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not postgres(db_target):
        pytest.skip("SQLite has no statement bound")
    bounded(monkeypatch, statement_s="0.3", pool="1")
    store = AuditStore(db_target)
    try:
        with (
            timed() as took,
            pytest.raises(StoreBusy) as busy,
            store._db.session(exclusive=False) as db,
        ):
            db.all("SELECT pg_sleep(3)")
        assert busy.value.wait == "statement"
        assert took() < 0.3 + MARGIN_S, took()
        with store._db.session(exclusive=False) as db:
            assert db.one("SELECT 1 AS one") == {"one": 1}
    finally:
        store.close()


def test_an_idle_transaction_is_ended_by_the_server_and_frees_the_chain_s_lock(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A holder that stops between two statements (here: it sleeps) is ended by the server once
    it has been idle for the bound: the chain's lock is free for the next writer then, not when
    the holder wakes. The holder's next statement raises `StoreBusy`, nothing of its
    transaction is kept, and the pool replaces its connection."""
    if not postgres(db_target):
        pytest.skip("SQLite has no idle bound")
    bounded(monkeypatch, idle_s="0.5", lock_wait_s="10", writers="2")
    store = AuditStore(db_target)
    try:
        holding = threading.Event()

        def stalled_writer() -> None:
            with store._db.session(exclusive=True) as db:
                db.all("INSERT INTO settings (name, value) VALUES ('stalled', 'x')")
                holding.set()
                time.sleep(2.5)  # past the idle bound
                db.all("INSERT INTO settings (name, value) VALUES ('woke', 'x')")

        thread, outcome = in_thread(stalled_writer)
        assert holding.wait(5)
        with timed() as took, store._db.session(exclusive=True) as db:
            db.all("INSERT INTO settings (name, value) VALUES ('next', 'x')")
        assert took() < 0.5 + MARGIN_S, took()  # not the 2.5 s the holder slept
        thread.join(10)
        (error,) = outcome
        assert isinstance(error, StoreBusy) and error.wait == "idle"
        with store._db.session(exclusive=False) as db:
            names = {row["name"] for row in db.all("SELECT name FROM settings")}
        assert "next" in names and "stalled" not in names and "woke" not in names
    finally:
        store.close()


HOLDER = textwrap.dedent(
    """
    import sys, time
    sys.path.insert(0, {root!r})
    from mendari.core.audit import AuditStore
    store = AuditStore({target!r})
    with store._db.session(exclusive=True) as db:
        db.all("INSERT INTO settings (name, value) VALUES ('frozen', 'x')")
        print("held", flush=True)
        time.sleep(600)
    """
)


@pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="SIGSTOP freezes a process")
def test_a_frozen_lock_holder_delays_a_writer_no_longer_than_the_lock_bound(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process takes the chain's lock and is frozen (`SIGSTOP`), its transaction open.
    A writer here waits the lock's bound and is refused with `StoreBusy`; a reader is never
    held back. On Postgres, once the frozen holder has been idle for the idle bound the server
    ends its session, and the next writer takes the lock."""
    bounded(monkeypatch, lock_wait_s="1", idle_s="3")
    store = AuditStore(db_target)  # open, before the holder takes the lock
    env = {**os.environ, "MENDARI_DB_LOCK_WAIT_S": "1", "MENDARI_DB_IDLE_S": "3"}
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER.format(root=str(ROOT / "src"), target=db_target)],
        stdout=subprocess.PIPE,
        env=env,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        os.kill(holder.pid, signal.SIGSTOP)
        frozen_at = time.monotonic()
        with timed() as took, pytest.raises(StoreBusy) as busy:
            store.hold_automation(
                org="default", agent_id=None, agent_digest=None, reason="frozen", set_by="t"
            )
        assert busy.value.wait == "lock"
        assert 0.9 <= took() < 1.0 + MARGIN_S, took()
        with timed() as read:
            assert store.holds("default") == []
        assert read() < 1.0, read()
        if postgres(db_target):
            time.sleep(max(0.0, frozen_at + 3.0 + 0.5 - time.monotonic()))
            with timed() as took:
                store.hold_automation(
                    org="default", agent_id=None, agent_digest=None, reason="after", set_by="t"
                )
            assert took() < MARGIN_S, took()
            assert [hold["reason"] for hold in store.holds("default")] == ["after"]
    finally:
        os.kill(holder.pid, signal.SIGCONT)
        holder.kill()
        holder.wait(10)
        if holder.stdout is not None:
            holder.stdout.close()
        store.close()


def test_a_writer_stalled_on_a_budget_row_holds_no_reader_and_each_counter_the_lock_bound(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The design review's reproduction (ADR-0029): with one writer stalled on a budget's row,
    four `consume` calls waited with no end and held all four connections; a read then waited
    until the stalled writer was ended, and readiness failed. ADR-0029 bounded each wait at the
    lock's bound, but the four still held every reader meanwhile, and under a steady load in
    turn until the database ended the holder. Now (ADR-0036) a counter takes a connection of
    the counters' pool: with all four of them waiting for the row (the server says so), a read
    and readiness answer at once, and each counter still ends at the lock's bound."""
    if not postgres(db_target):
        pytest.skip("Postgres's pool")
    bounded(monkeypatch, lock_wait_s="2", pool="4", counters="4")
    store = AuditStore(db_target)
    try:
        with budget_row_held(store, db_target) as holder:
            assert holder is not None
            waiting = [in_thread(lambda: store.consume("llm", daily_limit=None)) for _ in range(4)]
            until_four_wait = time.monotonic() + time_bound(10.0)
            while waiting_behind(db_target, holder) < 4:
                assert time.monotonic() < until_four_wait, waiting_behind(db_target, holder)
                time.sleep(0.02)
            with timed() as took:
                assert store.usage("llm") == 1
                store.ping(2.0)
            assert took() < time_bound(1.0), took()  # not the lock's bound the four wait
            assert waiting_behind(db_target, holder) == 4
            for thread, outcome in waiting:
                thread.join(10.0)  # a number: a thread's join refuses inf
                assert len(outcome) == 1 and isinstance(outcome[0], StoreBusy)
                assert outcome[0].wait == "lock"
    finally:
        store.close()


def waiting_behind(target: str, pid: int) -> int:
    """How many backends wait for the one `pid` (a lock it holds), as the server itself says
    (`pg_blocking_pids`)."""
    import psycopg

    with psycopg.connect(target, autocommit=True) as connection:
        row = connection.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))", (pid,)
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_readers_never_wait_behind_writers(db_target: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exclusive sessions take the writers' pool (two connections), everything else the
    readers': with both writers taken (one holds the chain's lock, one waits for it), a third
    writer waits the connection's bound and is refused, and reads answer at once."""
    if not postgres(db_target):
        pytest.skip("Postgres's pools")
    bounded(monkeypatch, lock_wait_s="10", connect_wait_s="0.5", pool="4", writers="2")
    store = AuditStore(db_target)
    try:
        release = threading.Event()
        holding = threading.Event()

        def holder() -> None:
            with store._db.session(exclusive=True):
                holding.set()
                release.wait(10)

        first, _ = in_thread(holder)
        assert holding.wait(5)
        second, second_outcome = in_thread(
            lambda: store.hold_automation(
                org="default", agent_id=None, agent_digest=None, reason="waits", set_by="t"
            )
        )
        time.sleep(0.3)  # it holds the second writer's connection, waiting for the lock
        with timed() as took, pytest.raises(StoreBusy) as busy, store._db.session(exclusive=True):
            pass
        assert busy.value.wait == "connection"
        assert 0.4 <= took() < 0.5 + MARGIN_S, took()
        with timed() as read:
            assert store.holds("default") == []
            store.ping(1.0)
        assert read() < 0.5, read()
        release.set()
        first.join(5)
        second.join(5)
        assert second_outcome and second_outcome[0]["reason"] == "waits"
    finally:
        store.close()


def test_the_schema_s_lock_at_start_is_waited_for_a_bounded_time(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cold starts take the schema's lock in turn, each 60 s at most (the test's: 0.5 s): an
    open that waits longer is refused, and changes nothing."""
    if not postgres(db_target):
        pytest.skip("Postgres's advisory lock")
    import psycopg

    AuditStore(db_target).close()
    monkeypatch.setattr(db_module, "SCHEMA_LOCK_WAIT_S", 0.5)
    bounded(monkeypatch, lock_wait_s="0.2")  # the schema's is the longer of the two
    with psycopg.connect(db_target, autocommit=True) as other:
        other.execute("SELECT pg_advisory_lock(%s)", (_CHAIN_LOCK,))
        with timed() as took, pytest.raises(StoreBusy) as busy:
            AuditStore(db_target)
        other.execute("SELECT pg_advisory_unlock(%s)", (_CHAIN_LOCK,))
    assert busy.value.wait == "lock"
    assert "the schema's lock" in str(busy.value)
    assert 0.4 <= took() < 0.5 + MARGIN_S, took()
    AuditStore(db_target).close()  # free again: it opens


def test_an_open_whose_schema_is_current_waits_for_no_table(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer of rows holds every table of the store (a rate bucket's, a session's, a job's:
    what any instance holds while it writes, and a frozen one until the idle bound) while a
    cold start or the break-glass opens it. The schema is current, so the open runs no DDL:
    on Postgres, `CREATE INDEX IF NOT EXISTS` takes a SHARE lock on its table before it finds
    the index there, which waited the lock's bound and failed, and queued every write to the
    table behind it meanwhile."""
    if not postgres(db_target):
        pytest.skip("Postgres's table locks")
    import psycopg

    AuditStore(db_target).close()  # made: its schema is current
    bounded(monkeypatch, lock_wait_s="0.5")
    with psycopg.connect(db_target) as writer:
        tables = [
            row[0]
            for row in writer.execute(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = current_schema()"
            ).fetchall()
        ]
        assert len(tables) > 40
        for table in tables:  # as a write of a row does, each in one transaction left open
            writer.execute(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE")
        with timed() as took:
            AuditStore(db_target).close()
        writer.rollback()
    assert took() < time_bound(0.5), took()


def test_an_open_refuses_to_repair_a_current_catalog(db_target: str) -> None:
    """An equal writer mark no longer authorizes an index rebuild (ADR-0040)."""
    AuditStore(db_target).close()
    with AuditStore(db_target) as store, store._db.session(exclusive=True) as db:
        db.all("DROP INDEX rate_limits_expiry")
        assert "rate_limits_expiry" not in db.indexes("rate_limits")
    before = catalog(db_target)
    for migrating in (False, True):
        with pytest.raises(MendariError, match=r"layout.*missing.*rate_limits_expiry"):
            AuditStore(db_target, migrate=migrating).close()
        assert catalog(db_target) == before


def test_the_in_memory_database_is_waited_for_a_bounded_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The in-memory database (the demo's, a test's) is one connection: a session waits for
    another thread's the lock's bound at most."""
    bounded(monkeypatch, lock_wait_s="0.3")
    store = AuditStore(":memory:")
    try:
        release = threading.Event()
        holding = threading.Event()

        def holder() -> None:
            with store._db.session(exclusive=True):
                holding.set()
                release.wait(10)

        thread, _ = in_thread(holder)
        assert holding.wait(5)
        with timed() as took, pytest.raises(StoreBusy) as busy:
            store.holds("default")
        assert busy.value.wait == "lock"
        assert took() < 0.3 + MARGIN_S
        release.set()
        thread.join(5)
        assert store.holds("default") == []
    finally:
        store.close()


def test_store_busy_says_which_wait_ran_out_and_nothing_else() -> None:
    for wait in ("lock", "statement", "idle", "connection"):
        error = StoreBusy(wait)
        assert error.wait == wait
        assert isinstance(error, MendariError)
        assert "try again" in str(error)


# -- the work's own time is not a busy store (re-check 8, R8-1) -----------------------------------


@pytest.mark.parametrize(
    "instant_s, own, wait_is",
    [
        (0.3, True, "OutOfTime"),  # the work's own time, shorter than the lock's bound
        (0.3, False, "StoreBusy"),  # the same instant, a patience the work has with its store
        (3.0, True, "StoreBusy"),  # its own time longer: the lock's own bound ran out first
    ],
    ids=["its-own-time-first", "a-patience-first", "the-store-s-bound-first"],
)
def test_a_wait_its_own_time_ended_is_that_time_s_and_not_a_busy_store(
    db_target: str, monkeypatch: pytest.MonkeyPatch, instant_s: float, own: bool, wait_is: str
) -> None:
    """A wait whose bound was the instant of the work it is part of (`within(..., own=True)`: a
    job's slice), because that left it less than the store's own bound, and which ran out, is
    that time's (`OutOfTime`), never a busy store's: here a count behind a row held, the lock's
    own bound 1 s. Where the instant is a patience (`own` off), or where the store's own bound
    comes first, it is a busy store's (`StoreBusy`), as it was. Either way it ends by the
    sooner of the two."""
    from mendari.errors import OutOfTime

    bounded(monkeypatch, lock_wait_s="1", pool="1")
    store = AuditStore(db_target)
    try:
        with (
            budget_row_held(store, db_target),
            timed() as took,
            pytest.raises(StoreBusy) as busy,
            db_module.within(time.monotonic() + instant_s, own=own),
        ):
            store.consume("llm", daily_limit=None)
        # Postgres ends a statement waiting for a lock at whichever of its two bounds comes
        # first, and the instant is each's where it is the sooner: the lock's, or the statement's.
        assert type(busy.value).__name__ == wait_is and busy.value.wait in ("lock", "statement")
        assert isinstance(busy.value, OutOfTime) == (wait_is == "OutOfTime")
        assert min(instant_s, 1.0) - 0.1 <= took() < min(instant_s, 1.0) + MARGIN_S, took()
    finally:
        store.close()


def test_a_statement_and_a_connection_its_own_time_ended_are_that_time_s(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same for a statement past what the work's own time left it, and for a connection of
    the pool waited for past it (Postgres): `OutOfTime`; past the store's own bound, as before,
    `StoreBusy`. A server that stops answering is the store's whatever the bound (`_WATCHDOG`)."""
    from mendari.errors import OutOfTime

    if not postgres(db_target):
        pytest.skip("SQLite has no statement bound, and no pool")
    bounded(monkeypatch, statement_s="30", pool="1", connect_wait_s="30")
    store = AuditStore(db_target)
    try:
        with (
            pytest.raises(StoreBusy) as busy,
            db_module.within(time.monotonic() + 0.3, own=True),
            store._db.session(exclusive=False) as db,
        ):
            db.all("SELECT pg_sleep(3)")
        assert type(busy.value) is OutOfTime and busy.value.wait == "statement"
        with (
            pytest.raises(StoreBusy) as busy,
            db_module.within(time.monotonic() + 0.3),
            store._db.session(exclusive=False) as db,
        ):
            db.all("SELECT pg_sleep(3)")
        assert type(busy.value) is StoreBusy and busy.value.wait == "statement"
        release, holding = threading.Event(), threading.Event()

        def holder() -> None:  # the one reader's connection, held
            with store._db.session(exclusive=False):
                holding.set()
                release.wait(10)

        thread, _ = in_thread(holder)
        assert holding.wait(5)
        try:
            with (
                pytest.raises(StoreBusy) as busy,
                db_module.within(time.monotonic() + 0.3, own=True),
                store._db.session(exclusive=False),
            ):
                pass
            assert type(busy.value) is OutOfTime and busy.value.wait == "connection"
        finally:
            release.set()
            thread.join(5)
    finally:
        store.close()


@pytest.mark.parametrize("held_by", ["a-held-row-no-own-bound", "the-chain-s-lock"])
def test_a_wait_with_no_bound_of_its_own_or_for_the_chain_s_lock_is_its_time_s_too(
    db_target: str, monkeypatch: pytest.MonkeyPatch, held_by: str
) -> None:
    """Two waits more the work's own time may end: one whose own bound is off (its setting 0:
    then the instant is the only bound, and always the one that ends it), and an exclusive
    session's wait for the chain's lock behind another writer (its `BEGIN` on Postgres takes the
    lock; SQLite's `BEGIN IMMEDIATE`). Each is `OutOfTime`, by the same instant. With no bound of
    its own, the lock and the statement both off: on Postgres each is then the instant's alone,
    and either may be the one the server says ended the wait."""
    from mendari.errors import OutOfTime

    if held_by.startswith("a-held-row"):
        bounded(monkeypatch, lock_wait_s="0", statement_s="0", pool="2")
    else:
        bounded(monkeypatch, lock_wait_s="5", pool="2")
    store = AuditStore(db_target)
    try:
        if held_by.startswith("a-held-row"):
            with (
                budget_row_held(store, db_target),
                pytest.raises(StoreBusy) as busy,
                db_module.within(time.monotonic() + 0.3, own=True),
            ):
                store.consume("llm", daily_limit=None)
        else:
            release, holding = threading.Event(), threading.Event()

            def writer() -> None:
                with store._db.session(exclusive=True):
                    holding.set()
                    release.wait(10)

            thread, _ = in_thread(writer)
            assert holding.wait(5)
            try:
                with (
                    pytest.raises(StoreBusy) as busy,
                    db_module.within(time.monotonic() + 0.3, own=True),
                    store._db.session(exclusive=True),
                ):
                    pass
            finally:
                release.set()
                thread.join(5)
        assert type(busy.value) is OutOfTime and busy.value.wait in ("lock", "statement")
    finally:
        store.close()


def test_the_in_memory_database_waited_for_past_its_work_s_own_time_is_that_time_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The in-memory database is one connection a session holds whole: another session waits
    for it the lock's bound at most, or what the work's own time leaves, if less, and that one
    is the work's time running out (`OutOfTime`)."""
    from mendari.errors import OutOfTime

    bounded(monkeypatch, lock_wait_s="5")
    store = AuditStore(":memory:")
    try:
        release, holding = threading.Event(), threading.Event()

        def holder() -> None:
            with store._db.session(exclusive=True):
                holding.set()
                release.wait(10)

        thread, _ = in_thread(holder)
        assert holding.wait(5)
        try:
            with (
                timed() as took,
                pytest.raises(StoreBusy) as busy,
                db_module.within(time.monotonic() + 0.3, own=True),
            ):
                store.holds("default")
            assert type(busy.value) is OutOfTime and took() < 0.3 + MARGIN_S
        finally:
            release.set()
            thread.join(5)
    finally:
        store.close()


def test_the_work_s_own_time_leaves_no_trace_once_its_block_ends(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once a block of the work's own time ends, nothing of it stays: a wait the process's stop
    later ends by its drain (no `within` around it) is a busy store's as it was, never the
    finished work's time."""
    from mendari.errors import OutOfTime
    from mendari.providers import deadline

    bounded(monkeypatch, lock_wait_s="5", pool="1")
    store = AuditStore(db_target)
    try:
        with db_module.within(time.monotonic() + 60, own=True):
            store.usage("llm")  # a session in the block: the work's own time held it
        monkeypatch.setattr(deadline, "_STOP", time.monotonic() + 0.3)  # told to stop
        with budget_row_held(store, db_target), pytest.raises(StoreBusy) as busy:
            store.consume("llm", daily_limit=None)
        assert not isinstance(busy.value, OutOfTime)
    finally:
        monkeypatch.setattr(deadline, "_STOP", None)
        store.close()


def test_a_write_of_a_plain_session_its_work_s_own_time_ended_is_that_time_s(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write made in a plain session (each statement its own transaction on SQLite, which takes
    the database's write lock as it runs) behind another writer, inside the work's own time
    and past it, is that time's (`OutOfTime`) too, as a session's `BEGIN` is."""
    from mendari.errors import OutOfTime

    bounded(monkeypatch, lock_wait_s="5", pool="1")
    store = AuditStore(db_target)
    try:
        with (
            budget_row_held(store, db_target),
            pytest.raises(StoreBusy) as busy,
            db_module.within(time.monotonic() + 0.3, own=True),
            store._db.session(exclusive=False) as db,
        ):
            db.all("UPDATE provider_usage SET calls = calls WHERE provider = ?", ("llm",))
        assert type(busy.value) is OutOfTime and busy.value.wait in ("lock", "statement")
    finally:
        store.close()
