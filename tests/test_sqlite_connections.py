# SPDX-License-Identifier: Apache-2.0
"""A SQLite file store keeps its connections open between its sessions (`core/db.py`
`_SqlitePool`), and a read-only open reads a database another process may write only under
SQLite's own locks (`_read_file`).

- **A session takes a kept connection.** Opening one per session cost a connect, a
  `PRAGMA journal_mode=WAL` and a close that, as the last connection to the file, folded the
  log into it and deleted the -wal and -shm: about 80% of a decision's time, measured. Kept
  open, the store's -wal and -shm stay beside it until it is closed, and closing it leaves the
  folder as it found it.
- **Each session's waits are its own.** A kept connection's busy timeout is set for each
  session: a wait inside `within` ends by its instant, whatever the session before allowed.
- **A connection that failed is not lent again**, and a closed store keeps nothing.
- **A read beside a writer never reads a change in part.** A read-only open read a database
  with no -wal or -shm beside it as a file (`immutable`); an idle server always left none, so
  `audit verify` beside a live server read pages a checkpoint was rewriting and reported an
  intact chain as broken, or the database as malformed, in most runs. It reads through
  the server's files now, and a read made as a file is not given when another process opened
  the database meanwhile.

SQLite only: Postgres has pools of its own (`tests/test_pooling.py`).
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest

from mendari.core import clock, failpoints
from mendari.core import db as db_module
from mendari.core.audit import AuditStore
from mendari.errors import MendariError, NotMigrated, OutOfTime, StoreBusy
from tests.support.timing import time_bound


def sidecars(path: Path) -> list[str]:
    return sorted(p.name for p in path.parent.iterdir() if p.name != path.name)


def idle(store: AuditStore) -> list[tuple[sqlite3.Connection, Any]]:
    """The connections the store keeps idle."""
    backend = store._db
    assert isinstance(backend, db_module.SqliteBackend) and backend._pool is not None
    return backend._pool._idle


def chain(store: AuditStore, count: int, tag: str) -> None:
    """`count` events chained on the store in one exclusive session, each with some bulk, so
    that a few hundred of them fill pages a checkpoint copies into the file."""
    with store._db.session(exclusive=True) as db:
        store._append_many(
            db,
            "deployment.recorded",
            [(f"deployment:{tag}{i}", {"id": i, "release": "x" * 400}) for i in range(count)],
        )


@contextmanager
def connects() -> Iterator[list[str]]:
    """Every SQLite connection made in the block, by what it opened."""
    made: list[str] = []
    real = sqlite3.connect

    def spy(target: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        made.append(str(target))
        return real(target, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", spy)
        yield made


# -- a session takes a kept connection ---------------------------------------------------------


def test_sessions_take_the_connection_the_store_keeps(tmp_path: Path) -> None:
    path = tmp_path / "a.db"
    store = AuditStore(path)
    try:
        with connects() as made:
            for i in range(20):
                chain(store, 1, f"s{i}-")
                with store._db.session(exclusive=False) as db:
                    db.all("SELECT count(*) AS n FROM audit_events")
                with store._db.snapshot() as db:
                    db.all("SELECT count(*) AS n FROM audit_events")
        assert made == []  # the one the open made, kept
        assert sidecars(path) == ["a.db-shm", "a.db-wal"]  # a live store, as a reader sees
        assert store.verify()["ok"]
    finally:
        store.close()
    assert sidecars(path) == []  # the last connection closed: the log folded into the file
    with AuditStore(path, read_only=True, marks=False) as reader:
        assert reader.verify()["ok"]


def test_sessions_on_threads_at_once_keep_a_few_connections_and_one_chain(
    tmp_path: Path,
) -> None:
    path = tmp_path / "a.db"
    with AuditStore(path) as store:
        start = threading.Barrier(12)

        def work(n: int) -> None:
            start.wait()
            for i in range(10):
                chain(store, 2, f"t{n}-{i}-")
                with store._db.session(exclusive=False) as db:
                    db.all("SELECT max(seq) AS seq FROM audit_events")

        threads = [threading.Thread(target=work, args=(n,)) for n in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert 1 <= len(idle(store)) <= db_module.SQLITE_IDLE_KEPT
        checked = store.verify()
        assert checked["ok"] and checked["events"] >= 12 * 10 * 2


def test_at_most_so_many_idle_connections_are_kept(tmp_path: Path) -> None:
    """More sessions open together than the store keeps: those given back past
    `SQLITE_IDLE_KEPT` are closed."""
    together = db_module.SQLITE_IDLE_KEPT + 3
    with AuditStore(tmp_path / "a.db") as store:
        inside = threading.Barrier(together)

        def read() -> None:
            with store._db.session(exclusive=False) as db:
                db.all("SELECT count(*) AS n FROM audit_events")
                inside.wait()  # every session open at once

        threads = [threading.Thread(target=read) for _ in range(together)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(idle(store)) == db_module.SQLITE_IDLE_KEPT


def test_a_closed_store_keeps_no_connection(tmp_path: Path) -> None:
    """Closed, a store still opens its sessions, as before it kept any: each on a connection of
    its own, closed after it, so nothing is left open and no -wal or -shm stays."""
    path = tmp_path / "a.db"
    store = AuditStore(path)
    store.close()
    store.close()  # twice: nothing more to close
    with connects() as made:
        chain(store, 1, "after-close-")
        assert sidecars(path) == []
        chain(store, 1, "again-")
    assert len(made) == 2 and sidecars(path) == []


def test_a_connection_whose_session_failed_in_sqlite_is_not_lent_again(tmp_path: Path) -> None:
    with AuditStore(tmp_path / "a.db") as store:
        with store._db.session(exclusive=False) as db:
            first = db.connection
        with pytest.raises(sqlite3.OperationalError), store._db.session(exclusive=False) as db:
            assert db.connection is first
            db.all("SELECT * FROM no_such_table")
        with store._db.session(exclusive=False) as db:
            assert db.connection is not first
        with pytest.raises(MendariError), store._db.session(exclusive=False) as db:
            kept = db.connection
            raise MendariError("the caller's own error: the connection is sound")
        with store._db.session(exclusive=False) as db:
            assert db.connection is kept
            db.all("BEGIN")  # a transaction the session does not end: closing ends it
        with store._db.session(exclusive=False) as db:
            assert db.connection is not kept and not db.connection.in_transaction


@pytest.mark.parametrize("how", ["deleted", "overwritten"])
def test_a_database_gone_under_the_store_is_never_read_through_a_kept_connection(
    tmp_path: Path, how: str
) -> None:
    """The file deleted under a live store, or its -wal and -shm deleted and the file overwritten
    in place: the next session does not read the old file through a kept connection, it opens
    what is at the path now, as a session did before any connection was kept (and fails here:
    an empty database, or no database at all). What the store kept is not closed while it
    serves, so nothing of the old database is written into what is there now."""
    path = tmp_path / "a.db"
    with AuditStore(path) as store:
        chain(store, 50, "a")
        kept = idle(store)[0][0]
        for sidecar in ("-wal", "-shm"):
            Path(f"{path}{sidecar}").unlink()
        if how == "deleted":
            path.unlink()
        else:
            path.write_bytes(b"not a database " * 512)
        with pytest.raises(sqlite3.DatabaseError), store._db.session(exclusive=False) as db:
            assert db.connection is not kept
            db.all("SELECT count(*) AS n FROM audit_events")
        assert all(connection is not kept for connection, _ in idle(store))
        if how == "overwritten":
            assert path.read_bytes() == b"not a database " * 512


def test_a_fenced_store_s_kept_connections_refuse_writes(tmp_path: Path) -> None:
    """A store under a refusal writes nothing (ADR-0028), on a connection it kept from before
    the refusal as on a new one."""
    with AuditStore(tmp_path / "a.db") as store:
        chain(store, 1, "before-")
        store._db.refusal = NotMigrated("mendari-engine", 2, 3)
        with store._db.session(exclusive=False) as db:
            assert db.all("PRAGMA query_only") == [{"query_only": 1}]


# -- each session's waits are its own ----------------------------------------------------------


@pytest.mark.parametrize("own", [False, True])
def test_a_kept_connection_waits_as_its_session_says(tmp_path: Path, own: bool) -> None:
    """The open's connection waits for the schema's lock a minute (`SCHEMA_LOCK_WAIT_S`) and is
    kept; a session taking it inside `within` waits for the write lock until the instant, not
    the open's minute nor the lock's bound: a busy store (`StoreBusy`), or, where the instant
    is the work's own time, `OutOfTime`."""
    path = tmp_path / "a.db"
    with AuditStore(path) as store:
        holder = sqlite3.connect(path, isolation_level=None)
        try:
            holder.execute("BEGIN IMMEDIATE")
            expected = OutOfTime if own else StoreBusy
            started = time.perf_counter()
            with (
                pytest.raises(expected) as refused,
                db_module.within(clock.monotonic() + 0.2, own=own),
            ):
                chain(store, 1, "waits-")
            assert time.perf_counter() - started < time_bound(3.0)
            assert type(refused.value) is expected and refused.value.wait == "lock"
            holder.execute("ROLLBACK")
        finally:
            holder.close()
        chain(store, 1, "after-")  # and the connection is lent again, with the lock free
        assert store.verify()["ok"]


# -- a read beside a writer never reads a change in part ---------------------------------------


@contextmanager
def writing(store: AuditStore, tag: str) -> Iterator[None]:
    """A thread that chains events on the store, 200 at a time, for as long as the block runs."""
    stop = threading.Event()

    def write() -> None:
        batch = 0
        while not stop.is_set():
            chain(store, 200, f"{tag}-{batch}-")
            batch += 1

    writer = threading.Thread(target=write)
    writer.start()
    try:
        yield
    finally:
        stop.set()
        writer.join()


def test_a_read_beside_a_server_that_writes_never_sees_a_break(tmp_path: Path) -> None:
    """`audit verify` beside a live server that was idle when the read began and writes while
    it runs, again and again: always intact (where an idle server had left no -wal or -shm,
    the read was made as a file and met the server's checkpoints: an intact chain reported
    broken, or a "malformed" database, in most runs)."""
    path = tmp_path / "a.db"
    results = []
    with AuditStore(path) as server:
        chain(server, 20_000, "a")
        for trial in range(6):
            # Opened while the server is idle, then read while it writes.
            with (
                AuditStore(path, read_only=True, marks=False) as reader,
                writing(server, f"w{trial}"),
            ):
                checked = reader.verify()
            results.append({k: checked.get(k) for k in ("ok", "broken_at")})
        assert server.verify()["ok"]
    assert results == [{"ok": True, "broken_at": None}] * 6


@pytest.mark.parametrize("left", ["open", "closed"])
def test_a_read_as_a_file_is_not_given_once_another_process_opened_it(
    tmp_path: Path, left: str
) -> None:
    """With no -wal or -shm beside it, nothing has the database open, and a read-only open reads
    it as a file. If a writer opens it in the middle of the read (and writes, checkpoints and
    closes, or is still there when the read ends), the read is not given: an error that says
    to read it again, never a chain reported broken."""
    path = tmp_path / "a.db"
    with AuditStore(path) as server:
        chain(server, 1000, "a")
    assert sidecars(path) == []
    reader = AuditStore(path, read_only=True, marks=False)
    writers: list[AuditStore] = []
    reached: list[str] = []

    def open_a_writer(name: str, _context: Any) -> None:
        if reached:  # once, at the read's first statement (and none of the writer's own)
            return
        reached.append(name)
        writer = AuditStore(path)
        writers.append(writer)
        chain(writer, 1000, "b")
        if left == "closed":
            writer.close()

    try:
        with (
            failpoints.install({"db.statement.after": open_a_writer}),
            pytest.raises(MendariError) as refused,
        ):
            reader.verify()
        assert str(refused.value) == db_module.CHANGED_WHILE_READ
        assert writers
    finally:
        reader.close()
        for writer in writers:
            writer.close()
    with AuditStore(path, read_only=True, marks=False) as again:
        assert again.verify()["ok"]


def test_a_file_gone_during_a_read_as_a_file_is_not_given(tmp_path: Path) -> None:
    """The file deleted in the middle of a read made as a file: the read is not given; and a
    read-only store whose file is gone opens no session (nothing is made in its place)."""
    path = tmp_path / "a.db"
    with AuditStore(path) as server:
        chain(server, 10, "a")
    reader = AuditStore(path, read_only=True, marks=False)
    try:
        with pytest.raises(MendariError) as refused, reader._db.snapshot() as db:
            db.all("SELECT count(*) AS n FROM audit_events")
            path.unlink()
        assert str(refused.value) == db_module.CHANGED_WHILE_READ
        with pytest.raises(sqlite3.OperationalError), reader._db.snapshot() as db:
            db.all("SELECT count(*) AS n FROM audit_events")
        assert sidecars(path) == [] and not path.exists()
    finally:
        reader.close()


def test_a_read_through_a_live_server_s_files_makes_no_file(tmp_path: Path) -> None:
    """A read-only open beside a live store reads through its -wal and -shm (`mode=ro`), and one
    with neither beside it reads the file as it is (`immutable`): it makes neither."""
    path = tmp_path / "a.db"
    with AuditStore(path) as server:
        chain(server, 5, "a")
        with connects() as made, AuditStore(path, read_only=True, marks=False) as reader:
            assert reader.verify()["ok"]
        assert made and all(uri.endswith("?mode=ro") for uri in made)
    assert sidecars(path) == []
    with connects() as made, AuditStore(path, read_only=True, marks=False) as reader:
        assert reader.verify()["ok"]
    assert made and all(uri.endswith("?immutable=1") for uri in made)
    assert sidecars(path) == []


def test_a_raw_reader_beside_a_kept_connection_sees_every_commit(tmp_path: Path) -> None:
    """A connection the store keeps commits as a fresh one did: another process's reader sees
    each write as soon as it is committed."""
    path = tmp_path / "a.db"
    with AuditStore(path) as store, closing(sqlite3.connect(path)) as other:
        for i in range(3):
            chain(store, 1, f"c{i}-")
            (count,) = other.execute("SELECT count(*) FROM audit_events").fetchone()
            assert count >= i + 1
