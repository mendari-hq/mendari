# SPDX-License-Identifier: Apache-2.0
"""A SQLite file store keeps its connections open between its sessions (`core/db.py`
`_SqlitePool`), and a read-only open reads a database another process may write only under
SQLite's own locks, or while it keeps every other process out (`_read_file`).

- **A session takes a kept connection** (Python 3.12 or later: SQLite must be told to close
  one without folding its log). Opening one per session cost a connect, a
  `PRAGMA journal_mode=WAL` and a close that, as the last connection to the file, folded the
  log into it and deleted the -wal and -shm: about 80% of a decision's time, measured. Kept
  open, the store's -wal and -shm stay beside it until it is closed, and closing it leaves the
  folder as it found it; a large transaction's -wal is cut back once the log starts over.
- **Each session's waits are its own.** A kept connection's busy timeout is set for each
  session: a wait inside `within` ends by its instant, whatever the session before allowed.
- **A connection that failed is not lent again**, and a closed store keeps nothing.
- **A database changed under the store is read as it is now, and never written by what the
  store kept**: replaced in place, moved, deleted, its -wal and -shm deleted; the connections
  kept on it are closed at once without folding their log into what is at the path.
- **A read beside a writer never reads a change in part.** A read-only open read a database
  with no -wal or -shm beside it as a file (`immutable`); an idle server always left none, so
  `audit verify` beside a live server read pages a checkpoint was rewriting and reported an
  intact chain as broken, or the database as malformed, in most runs. Beside a server that
  keeps its connections it reads through the server's files; a read made as a file holds the
  file's locks, so another process that opens the database meanwhile waits for the read to
  end; and a read made as a file is not given when a connection of the reader's own process,
  which those locks do not keep out, opened the database meanwhile.

SQLite only: Postgres has pools of its own (`tests/test_pooling.py`).
"""

from __future__ import annotations

import errno
import os
import sqlite3
import subprocess
import sys
import textwrap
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

ROOT = Path(__file__).resolve().parents[1]

# The tests of what a store keeps between its sessions: nothing is kept where SQLite cannot be
# told to close a connection without folding its log (Python 3.11).
keeps = pytest.mark.skipif(
    not db_module.KEEPS_SQLITE_CONNECTIONS,
    reason="a store keeps connections only where SQLite can close one without folding its log",
)


def sidecars(path: Path) -> list[str]:
    return sorted(p.name for p in path.parent.iterdir() if p.name != path.name)


def test_each_file_writer_clears_freed_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Give the pool two different connections, each starting with secure deletion off."""
    opening = sqlite3.connect

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        made = opening(*args, **kwargs)
        made.execute("PRAGMA secure_delete=OFF").fetchall()
        return made

    monkeypatch.setattr(sqlite3, "connect", connect)
    path = tmp_path / "writers.db"
    with AuditStore(path) as store:
        with store._db.snapshot() as reader, store._db.session(exclusive=True) as writer:
            for db in (reader, writer):
                assert db.one("PRAGMA secure_delete") == {"secure_delete": 1}
        with store._db.session(exclusive=True) as again:
            assert again.one("PRAGMA secure_delete") == {"secure_delete": 1}


def test_a_file_writer_refuses_an_ignored_erase_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "ignored.db"
    with AuditStore(path) as store:
        chain(store, 1, "kept")
    before = path.read_bytes()
    opening = sqlite3.connect

    def ignore_setting(code: int, name: str | None, *_: Any) -> int:
        if code == sqlite3.SQLITE_PRAGMA and name == "secure_delete":
            return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        made = opening(*args, **kwargs)
        made.set_authorizer(ignore_setting)
        return made

    monkeypatch.setattr(sqlite3, "connect", connect)
    with pytest.raises(MendariError, match="secure_delete"), AuditStore(path):
        pytest.fail("a writer opened without confirming its erasure setting")
    with AuditStore(path, read_only=True) as reader:
        assert reader.verify()["ok"]
    assert path.read_bytes() == before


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


# What another process runs on the database: `chain` as above, on a store it opens (one that
# keeps no connection between its sessions, as on Python 3.11, unless `keeps`). It says
# `opening` before it opens the store, `open` once it has, and `done N` with the events it
# chained once it has closed it.
OTHER_PROCESS = textwrap.dedent(
    """
    import sys
    import time
    from pathlib import Path
    sys.path.insert(0, {root!r})
    from mendari.core import db
    from mendari.core.audit import AuditStore
    target, count, tag, until = {target!r}, {count!r}, {tag!r}, {until!r}
    db.KEEPS_SQLITE_CONNECTIONS = db.KEEPS_SQLITE_CONNECTIONS and {keeps!r}

    def chain(store, count, tag):
        with store._db.session(exclusive=True) as db:
            store._append_many(
                db,
                "deployment.recorded",
                [(f"deployment:{{tag}}{{i}}", {{"id": i, "release": "x" * 400}})
                 for i in range(count)],
            )

    print("opening", flush=True)
    store = AuditStore(target)
    print("open", flush=True)
    chained = batch = 0
    while True:
        chain(store, count, f"{{tag}}-{{batch}}-")
        chained, batch = chained + count, batch + 1
        if until is None or Path(until).exists():
            break
        time.sleep(0.02)  # idle between two sessions, as a server is
    store.close()
    print(f"done {{chained}}", flush=True)
    """
)


@contextmanager
def other_process(
    path: Path, count: int, tag: str, until: Path | None = None, *, keeps: bool = True
) -> Iterator[subprocess.Popen[str]]:
    """Another process that opens a store on the database and chains `count` events, again
    and again until the file `until` is there (once, without it), then closes it
    (`OTHER_PROCESS`). The lock's bound is long, so that a read that keeps it out does not
    outlast its waits."""
    process = start_other_process(path, count, tag, until, keeps=keeps)
    try:
        yield process
    finally:
        stop_other_process(process)


def start_other_process(
    path: Path, count: int, tag: str, until: Path | None = None, *, keeps: bool = True
) -> subprocess.Popen[str]:
    code = OTHER_PROCESS.format(
        root=str(ROOT / "src"),
        target=str(path),
        count=count,
        tag=tag,
        until=None if until is None else str(until),
        keeps=keeps,
    )
    env = {**os.environ, "MENDARI_DB_LOCK_WAIT_S": "300"}
    command = [sys.executable, "-c", code]
    return subprocess.Popen(command, stdout=subprocess.PIPE, env=env, text=True)


def stop_other_process(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        process.kill()
    process.wait(60)
    assert process.stdout is not None
    process.stdout.close()


def said(process: subprocess.Popen[str]) -> str:
    """The next line the other process says."""
    assert process.stdout is not None
    return process.stdout.readline().strip()


# -- a session takes a kept connection ---------------------------------------------------------


@keeps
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


@keeps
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


@keeps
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


@keeps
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


@keeps
@pytest.mark.parametrize("how", ["deleted", "overwritten"])
def test_a_database_gone_under_the_store_is_never_read_through_a_kept_connection(
    tmp_path: Path, how: str
) -> None:
    """The file deleted under a live store, or its -wal and -shm deleted and the file overwritten
    in place: the next session does not read the old file through a kept connection, it opens
    what is at the path now, as a session did before any connection was kept (and fails here:
    an empty database, or no database at all). What the store kept is closed without folding
    its log into what is there now, then or when the store is closed."""
    path = tmp_path / "a.db"
    garbage = b"not a database " * 512
    with AuditStore(path) as store:
        chain(store, 50, "a")
        kept = idle(store)[0][0]
        for sidecar in ("-wal", "-shm"):
            Path(f"{path}{sidecar}").unlink()
        if how == "deleted":
            path.unlink()
        else:
            path.write_bytes(garbage)
        with pytest.raises(sqlite3.DatabaseError), store._db.session(exclusive=False) as db:
            assert db.connection is not kept
            db.all("SELECT count(*) AS n FROM audit_events")
        assert all(connection is not kept for connection, _ in idle(store))
        with pytest.raises(sqlite3.ProgrammingError):
            kept.execute("SELECT 1")  # closed at once
    if how == "overwritten":
        assert path.read_bytes() == garbage


def restore_in_place(backup: Path, path: Path) -> None:
    """Write the backup's bytes over the database, the same file (inode), from another process:
    as `cp backup a.db` does."""
    copy = (
        f"written = open({str(path)!r}, 'r+b'); "
        f"written.write(open({str(backup)!r}, 'rb').read()); written.truncate(); written.close()"
    )
    subprocess.run([sys.executable, "-c", copy], check=True, timeout=60)


def count_events(path: Path) -> int:
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as raw:
        (count,) = raw.execute("SELECT count(*) FROM audit_events").fetchone()
    return int(count)


def test_a_database_restored_in_place_under_the_store_is_read_and_left_as_restored(
    tmp_path: Path,
) -> None:
    """A store chains 300 events; its -wal and -shm are deleted and a backup of 10 events is
    written over the file in place (the same inode, which SQLite's state of the file in the
    process outlives). Every session after reads the 10 (where the kept connections' state of
    the old file made each fail with a disk I/O error), and closing the store leaves the file as
    restored (where the old connections folded the old log into it, undoing the restore)."""
    backup = tmp_path / "backup" / "a.db"
    backup.parent.mkdir()
    with AuditStore(backup) as other:
        chain(other, 10, "b")
    restored = backup.read_bytes()
    path = tmp_path / "a.db"
    inode = None
    with AuditStore(path) as store:
        chain(store, 300, "a")
        inode = path.stat().st_ino
        for sidecar in ("-wal", "-shm"):
            Path(f"{path}{sidecar}").unlink()
        restore_in_place(backup, path)
        assert path.stat().st_ino == inode
        for _ in range(3):
            with store._db.session(exclusive=False) as db:
                assert db.one("SELECT count(*) AS n FROM audit_events") == {"n": 10}
    assert sidecars(path) == ["backup"]
    assert path.read_bytes() == restored and count_events(path) == 10


def test_a_store_that_finds_its_shm_gone_keeps_no_connection_open(tmp_path: Path) -> None:
    """With no -shm beside the file at each session (deleted by a cleaning job, or a file
    system where WAL never took), the store lends no connection it kept: each session's own is
    closed after it, so none is left open, however many sessions run; and what each wrote is
    there for the next (closed without folding, its log stays for the next to read)."""
    path = tmp_path / "a.db"
    made: list[sqlite3.Connection] = []
    real = sqlite3.connect

    def spy(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = real(*args, **kwargs)
        made.append(connection)
        return connection

    with AuditStore(path) as store, pytest.MonkeyPatch.context() as patch:
        patch.setattr(db_module, "_live_file", lambda _path: None)
        patch.setattr(sqlite3, "connect", spy)
        for i in range(50):
            chain(store, 1, f"s{i}-")
        assert idle(store) == [] and len(made) == 50
        for connection in made:
            with pytest.raises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")
        assert store.verify()["events"] == 50


class Failing:
    """A kept connection that fails at its first statement, and says whether it was closed."""

    in_transaction = False

    def __init__(self) -> None:
        self.closed = False

    def execute(self, *_args: Any) -> Any:
        raise sqlite3.OperationalError("disk I/O error")

    def setconfig(self, *_args: Any) -> None:
        pass

    def close(self) -> None:
        self.closed = True


@keeps
def test_a_kept_connection_that_fails_as_its_session_begins_is_closed(tmp_path: Path) -> None:
    """A kept connection whose first statement (the session's busy timeout) fails is closed,
    not left to the collector (Python 3.13 warns of a connection left open)."""
    with AuditStore(tmp_path / "a.db") as store:
        pool = store._db._pool  # type: ignore[attr-defined]
        failing = Failing()
        pool._idle.append((failing, idle(store)[0][1]))
        with pytest.raises(sqlite3.OperationalError), store._db.session(exclusive=False):
            pass
        assert failing.closed and all(kept is not failing for kept, _ in idle(store))
        chain(store, 1, "after-")


@keeps
@pytest.mark.parametrize("swapped", [False, True])
def test_a_connection_made_while_the_file_was_swapped_is_not_kept(
    tmp_path: Path, swapped: bool
) -> None:
    """The file at the path is taken before and after a connection is made: a file renamed over
    it in between leaves which one the connection opened unknown, and the connection is not
    lent again (and its log is not folded into the file), where it was kept as on the new
    file."""
    path, other = tmp_path / "a.db", tmp_path / "b.db"
    for target in (path, other):
        with AuditStore(target) as made:
            chain(made, 1, "a")
    real = sqlite3.connect

    def renaming(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = real(*args, **kwargs)
        if swapped:
            os.replace(other, path)
        return connection

    pool = db_module._SqlitePool(str(path))
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sqlite3, "connect", renaming)
            kept, made_now = pool.take(1.0)
        assert made_now
        kept[0].execute("SELECT count(*) FROM audit_events").fetchone()
        assert kept[1] == (None if swapped else db_module._file_of(str(path)))
        pool.give(kept, True)
        assert pool._idle == ([] if swapped else [kept])
    finally:
        pool.close()


def test_a_python_without_the_setting_keeps_no_connection(tmp_path: Path) -> None:
    """Where SQLite cannot be told to close a connection without folding its log, a store keeps
    none: each session's connection is closed after it, as before any was kept."""
    path = tmp_path / "a.db"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(db_module, "KEEPS_SQLITE_CONNECTIONS", False)
        with AuditStore(path) as store:
            for i in range(3):
                chain(store, 1, f"s{i}-")
                assert idle(store) == [] and sidecars(path) == []
            assert store.verify()["ok"]


def test_a_large_transaction_s_log_is_cut_back_once_it_starts_over(tmp_path: Path) -> None:
    """A transaction far larger than the log between two checkpoints (a migration, a bulk
    import): the -wal it grew is cut back to `SQLITE_WAL_KEPT_BYTES` once the log starts over,
    where a store that keeps its connections kept it at its largest until it was closed."""
    path = tmp_path / "a.db"
    wal = Path(f"{path}-wal")
    with AuditStore(path) as store:
        chain(store, 25_000, "big")
        grown = wal.stat().st_size if wal.exists() else 0
        assert grown == 0 or grown > db_module.SQLITE_WAL_KEPT_BYTES
        for i in range(3):
            chain(store, 1, f"small{i}-")
        assert (wal.stat().st_size if wal.exists() else 0) <= db_module.SQLITE_WAL_KEPT_BYTES
        assert store.verify()["ok"]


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
def test_a_kept_connection_waits_as_its_session_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: bool
) -> None:
    """The open's connection waits for the schema's lock a minute (`SCHEMA_LOCK_WAIT_S`) and is
    kept; a session taking it inside `within` waits for the write lock until the instant, not
    the open's minute nor the lock's bound (a minute here too): a busy store (`StoreBusy`),
    or, where the instant is the work's own time, `OutOfTime`."""
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "60")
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
            assert time.perf_counter() - started < time_bound(20.0)  # not a minute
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


@keeps
def test_a_read_beside_a_server_thread_that_writes_never_sees_a_break(tmp_path: Path) -> None:
    """`audit verify` beside a live server of its own process that was idle when the read began
    and writes while it runs, again and again: always intact (where an idle server had left no
    -wal or -shm, the read was made as a file and met the server's checkpoints: an intact chain
    reported broken, or a "malformed" database, in most runs). A store that keeps its
    connections keeps its -wal and -shm, and the read is made through them."""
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


@pytest.mark.parametrize("keeps", [True, False])
def test_a_read_beside_a_server_process_that_writes_never_sees_a_break(
    tmp_path: Path, keeps: bool
) -> None:
    """`audit verify` beside a server in another process that writes while it runs, again and
    again: always intact. Beside a server that keeps its connections the read is made through
    its -wal and -shm; beside one that keeps none (Python 3.11), through them when it begins in
    one of the server's sessions, and as a file when it begins between two, the server's next
    session waiting for it to end (which the next test makes sure of: here a read may well
    always begin in a session)."""
    path = tmp_path / "a.db"
    with AuditStore(path) as made:
        chain(made, 20_000, "a")
    stop = tmp_path / "stop"
    results = []
    with other_process(path, 200, "w", until=stop, keeps=keeps) as server:
        assert said(server) == "opening" and said(server) == "open"
        for _ in range(4):
            with AuditStore(path, read_only=True, marks=False) as reader:
                checked = reader.verify()
            results.append({k: checked.get(k) for k in ("ok", "broken_at")})
        stop.touch()
        done = said(server)
        assert server.wait(60) == 0 and done.startswith("done ")
    assert results == [{"ok": True, "broken_at": None}] * 4
    with AuditStore(path, read_only=True, marks=False) as reader:
        checked = reader.verify()
    assert checked["ok"] and checked["events"] == 20_000 + int(done.split()[1])


def test_a_read_as_a_file_keeps_another_process_out_until_it_ends(tmp_path: Path) -> None:
    """With no -wal or -shm beside it, no process has the database open, and a read-only open
    reads it as a file, holding its locks as SQLite's exclusive lock does: a writer in another
    process that opens it in the middle of the read waits for the read to end, and the read is
    given, whole (where the writer folded its log into the file under the read)."""
    path = tmp_path / "a.db"
    with AuditStore(path) as server:
        chain(server, 1000, "a")
    assert sidecars(path) == []
    writers: list[subprocess.Popen[str]] = []

    def start_a_writer(name: str, _context: Any) -> None:
        if writers:  # once, at the read's first statement
            return
        writer = start_other_process(path, 1000, "b")
        writers.append(writer)
        assert said(writer) == "opening"
        time.sleep(1.0)
        assert writer.poll() is None  # waiting to open the store: kept out

    try:
        with (
            AuditStore(path, read_only=True, marks=False) as reader,
            failpoints.install({"db.statement.after": start_a_writer}),
        ):
            checked = reader.verify()
        assert checked["ok"] and checked["events"] == 1000  # the file as it was, whole
        (writer,) = writers
        assert said(writer) == "open" and said(writer) == "done 1000"
        assert writer.wait(60) == 0
    finally:
        for writer in writers:
            stop_other_process(writer)
    with AuditStore(path, read_only=True, marks=False) as again:
        checked = again.verify()
    assert checked["ok"] and checked["events"] == 2000


def test_a_writer_let_in_as_the_read_closes_does_not_undo_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing the connection of a read made as a file lets go of the locks that kept another
    process out (they are the process's, and any handle closed drops them all). A writer
    waiting on them opens the file then, making its -shm: the read, whole before it, is given.
    The close is held until the writer is in, so the writer always lands in that moment."""
    path = tmp_path / "a.db"
    with AuditStore(path) as server:
        chain(server, 200, "a")
    assert sidecars(path) == []
    writers: list[subprocess.Popen[str]] = []

    class HeldClose(sqlite3.Connection):
        def close(self) -> None:
            super().close()
            if writers and not getattr(self, "_waited", False):
                self._waited = True
                assert said(writers[0]) == "open"  # in, its -shm made, before the check

    connect = sqlite3.connect

    def connecting(target: str, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        if "immutable=1" in target:
            kwargs["factory"] = HeldClose
        return connect(target, *args, **kwargs)

    def start_a_writer(name: str, _context: Any) -> None:
        if writers:
            return
        writer = start_other_process(path, 10, "b")
        writers.append(writer)
        assert said(writer) == "opening"

    monkeypatch.setattr(db_module.sqlite3, "connect", connecting)
    try:
        with (
            AuditStore(path, read_only=True, marks=False) as reader,
            failpoints.install({"db.statement.after": start_a_writer}),
        ):
            checked = reader.verify()
        assert checked["ok"] and checked["events"] == 200
        (writer,) = writers
        assert said(writer) == "done 10"
        assert writer.wait(60) == 0
    finally:
        for writer in writers:
            stop_other_process(writer)


@pytest.mark.parametrize("left", ["open", "closed"])
def test_a_read_as_a_file_is_not_given_once_its_own_process_opened_it(
    tmp_path: Path, left: str
) -> None:
    """The locks a read made as a file holds are its process's, which SQLite's connections of the
    same process share: a writer of the reader's own process that opens the database in the
    middle of the read (and writes, checkpoints and closes, or is still there when the read
    ends) is not kept out, and the read is not given: an error that says to read it again,
    never a chain reported broken."""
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


def test_a_read_by_a_process_that_cannot_lock_the_file_is_made_as_a_file(
    tmp_path: Path,
) -> None:
    """A reader that may not write the file cannot take its locks: it reads it as a file all the
    same, making nothing, checked after the read as every read made as a file is."""
    path = tmp_path / "a.db"
    with AuditStore(path) as server:
        chain(server, 5, "a")
    before = path.read_bytes()
    path.chmod(0o444)
    try:
        with connects() as made, AuditStore(path, read_only=True, marks=False) as reader:
            assert reader.verify()["ok"]
        assert made and all(uri.endswith("?immutable=1") for uri in made)
    finally:
        path.chmod(0o644)
    assert sidecars(path) == [] and path.read_bytes() == before


# A process that holds a lock on the database: SQLite's shared lock (a connection that read it,
# open), or the PENDING byte as another reader that keeps others out does, released after
# `hold` seconds. It says `held` once it holds it.
HOLDER = textwrap.dedent(
    """
    import fcntl, os, sqlite3, time
    target, how, hold = {target!r}, {how!r}, {hold!r}
    if how == "shared":
        held = sqlite3.connect(target)
        held.execute("SELECT count(*) FROM sqlite_master").fetchone()
    else:
        held = os.open(target, os.O_RDWR)
        fcntl.lockf(held, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, {pending!r})
    print("held", flush=True)
    time.sleep(hold)
    """
)


@pytest.mark.skipif(sys.platform == "win32", reason="the locks are POSIX's")
@pytest.mark.parametrize(
    ("how", "hold", "waited", "found"),
    [
        ("shared", 30.0, 5.0, "open"),  # a connection has it open
        ("pending", 30.0, 0.2, "open"),  # another reader past the wait: through SQLite's locks
        ("pending", 0.5, 30.0, "alone"),  # another reader that ends within it
    ],
)
def test_a_reader_tells_whether_another_process_has_the_file_open(
    tmp_path: Path, how: str, hold: float, waited: float, found: str
) -> None:
    """Another process holds SQLite's shared lock (it has the database open), or the PENDING
    byte (another reader keeping others out): the reader finds the file `open`, at once or once
    its wait for the PENDING byte runs out, or `alone` once the other reader is done."""
    path = tmp_path / "a.db"
    with AuditStore(path) as server:
        chain(server, 1, "a")
    code = HOLDER.format(target=str(path), how=how, hold=hold, pending=db_module._PENDING_BYTE)
    holder = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert said(holder) == "held"
        with db_module._kept_out(path, waited) as alone:
            assert alone == found
    finally:
        stop_other_process(holder)


@pytest.mark.skipif(sys.platform == "win32", reason="the locks are POSIX's")
@pytest.mark.parametrize("fails", ["pending", "shared"])
def test_a_reader_on_a_file_system_without_locks_reads_it_as_a_file_unchecked(
    tmp_path: Path, fails: str
) -> None:
    """A file system that takes no lock (`ENOLCK`), at either lock: the read is made as a file
    all the same, checked after it."""
    path = tmp_path / "a.db"
    with AuditStore(path) as server:
        chain(server, 1, "a")
    import fcntl

    real = fcntl.lockf
    tried: list[int] = []

    def lockf(handle: int, command: int, length: int = 0, start: int = 0) -> None:
        tried.append(start)
        if (fails == "pending") == (start == db_module._PENDING_BYTE):
            raise OSError(errno.ENOLCK, "no locks available")
        real(handle, command, length, start)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fcntl, "lockf", lockf)
        with db_module._kept_out(path, 1.0) as alone:
            assert alone == "unchecked"
        with connects() as made, AuditStore(path, read_only=True, marks=False) as reader:
            assert reader.verify()["ok"]
    assert tried and made and all(uri.endswith("?immutable=1") for uri in made)
    assert sidecars(path) == []


@pytest.mark.parametrize(
    "raised", [KeyboardInterrupt(), StoreBusy("lock"), OutOfTime("lock"), ValueError("torn")]
)
def test_a_read_as_a_file_changed_meanwhile_raises_a_wait_or_an_interruption_as_it_is(
    tmp_path: Path, raised: BaseException
) -> None:
    """A read made as a file that ends with an interruption, or a wait that ran out (which a
    caller answers with a 503 or tries again), raises it as it is, though the file changed
    meanwhile; any other error of a read that may have met the file half changed is
    `CHANGED_WHILE_READ`, chained to it."""
    path = tmp_path / "a.db"
    with AuditStore(path) as server:
        chain(server, 5, "a")
    with (
        pytest.raises(BaseException) as ended,
        db_module._read_file(str(path), 1.0) as connection,
    ):
        connection.execute("SELECT count(*) FROM audit_events").fetchone()
        os.utime(path, ns=(1, 1))  # the file changed under the read
        raise raised
    if isinstance(raised, ValueError):
        assert type(ended.value) is MendariError
        assert str(ended.value) == db_module.CHANGED_WHILE_READ
        assert ended.value.__cause__ is raised
    else:
        assert ended.value is raised


def test_a_raw_reader_beside_a_kept_connection_sees_every_commit(tmp_path: Path) -> None:
    """A connection the store keeps commits as a fresh one did: another process's reader sees
    each write as soon as it is committed."""
    path = tmp_path / "a.db"
    with AuditStore(path) as store, closing(sqlite3.connect(path)) as other:
        for i in range(3):
            chain(store, 1, f"c{i}-")
            (count,) = other.execute("SELECT count(*) FROM audit_events").fetchone()
            assert count >= i + 1
