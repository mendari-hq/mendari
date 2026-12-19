# SPDX-License-Identifier: Apache-2.0
"""Readiness (`GET /api/health/ready`, LP-21 requirement 1, `server/readiness.py`): one bounded
database read per instance every few seconds, the agents as start-up found them, an in-memory
limit per address, fixed codes only; liveness (`/api/health`) stays three fields and no
database work."""

from __future__ import annotations

import logging
import shutil
import socket
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pytest
from fastapi.testclient import TestClient

from mendari.core import db as db_module
from mendari.core.registry import SearchPath
from mendari.server import readiness
from mendari.server.app import create_app
from mendari.server.readiness import Readiness, agents_state
from tests.conftest import CLINICAL_DIR, TRIAGE_DIR
from tests.support.timing import time_bound
from tests.test_auth import FakeIdp, signing_in_with

READY = "/api/health/ready"
# A driver's message can carry the host, the user and the database: none of it may leave.
SECRET_TEXT = 'connection to server at "db.internal.example" (10.9.8.7) failed: user "mendari"'


@pytest.fixture
def pings(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Every database ping from here on, as its timeout."""
    seen: list[float] = []
    for backend in (db_module.SqliteBackend, db_module.PostgresBackend):

        def spy(self: Any, sql: str, timeout_s: float, _original: Any = backend.ping) -> Any:
            seen.append(timeout_s)
            return _original(self, sql, timeout_s)

        monkeypatch.setattr(backend, "ping", spy)
    return seen


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Every database session opened from here on (the limiter's, a credential's lookup)."""
    opened: list[bool] = []
    for backend in (db_module.SqliteBackend, db_module.PostgresBackend):

        def spy(self: Any, *, exclusive: bool, _original: Any = backend.session) -> Any:
            opened.append(exclusive)
            return _original(self, exclusive=exclusive)

        monkeypatch.setattr(backend, "session", spy)
    return opened


# How the database goes away under a running server. `empty` and `foreign` open as databases
# (SQLite answers `SELECT 1` on them): only a read of Mendari's own table tells.
WAYS = ["garbage", "deleted", "empty", "foreign"]


def break_sqlite(path: Path, how: str) -> None:
    """Its file overwritten with garbage, deleted, emptied, or replaced by another database."""
    for sidecar in (Path(f"{path}-wal"), Path(f"{path}-shm")):
        sidecar.unlink(missing_ok=True)
    if how == "garbage":
        path.write_bytes(b"not a database " * 512)
    elif how == "empty":
        path.write_bytes(b"")
    elif how == "foreign":
        path.unlink()
        with closing(sqlite3.connect(path)) as other:
            other.execute("CREATE TABLE other (x)")
            other.commit()
    else:
        path.unlink()


def drop_schema_tables(target: str) -> None:
    """The test's own Postgres schema loses Mendari's tables: another database, as it reads."""
    import psycopg

    with psycopg.connect(target, autocommit=True) as connection:
        connection.execute("DROP TABLE audit_events CASCADE")


def hang_up(end: socket.socket) -> None:
    """Close a socket another thread may be reading. `close` alone does not end that read on
    Linux, and while it lasts the peer is told nothing: a Postgres session whose client had gone
    kept its transaction, and its locks, for as long as the test process lived."""
    with suppress(OSError):  # not connected, or closed already
        end.shutdown(socket.SHUT_RDWR)
    end.close()


class Relay:
    """A TCP relay to the test Postgres that can be cut, as a network outage would: the server
    starts through it; cut, every connection, open or new, is dropped; restored, it reconnects
    (so its pool is left as healthy as any other test's)."""

    def __init__(self, host: str, port: int):
        self.upstream = (host, port)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.sockets: list[socket.socket] = []
        self.down = False
        self.flowing = threading.Event()  # cleared: frozen, bytes held and sockets kept open
        self.flowing.set()
        self.lock = threading.Lock()
        self.marker: bytes | None = None  # frozen as these bytes pass towards the server
        self.froze_at_marker = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return  # closed
            if self.down:
                client.close()
                continue
            server = socket.create_connection(self.upstream)
            with self.lock:
                self.sockets += [client, server]
            for source, sink, asked in ((client, server, True), (server, client, False)):
                pump = threading.Thread(target=self._pump, args=(source, sink, asked), daemon=True)
                pump.start()

    def _pump(self, source: socket.socket, sink: socket.socket, asked: bool) -> None:
        """Carry what `source` sends to `sink`; `asked`: towards the server."""
        try:
            while data := source.recv(65536):
                marker = self.marker if asked else None
                if marker is not None and marker in data:
                    # Frozen before these bytes go on, so that no answer to them gets back, and
                    # they do go on: the server has the statement, and is not heard again.
                    self.marker = None
                    self.froze_at_marker += 1
                    self.flowing.clear()
                else:
                    self.flowing.wait()
                sink.sendall(data)
        except OSError:
            pass
        finally:
            for end in (source, sink):
                hang_up(end)

    def url(self, target: str) -> str:
        parts = urlsplit(target)
        user = parts.netloc.rpartition("@")[0]
        netloc = f"{user}@127.0.0.1:{self.port}" if user else f"127.0.0.1:{self.port}"
        return urlunsplit(parts._replace(netloc=netloc))

    def cut(self) -> None:
        with self.lock:
            self.down = True
            for end in self.sockets:
                hang_up(end)
            self.sockets.clear()

    def freeze(self) -> None:
        """A network black hole: nothing gets through, and no connection is closed."""
        self.flowing.clear()

    def freeze_at(self, marker: bytes) -> None:
        """Freeze as `marker` passes towards the server (a statement's own text, sent in the
        clear): those bytes get through and nothing after them, either way. For a server that
        stops answering once a statement is under way: when the statement passes, never a time
        after it was asked for, which a loaded machine runs out before the statement is sent
        (the freeze then falls before the session has its connection, and another wait is the
        one that is met: `tasks/lessons.md`). `froze_at_marker` counts it."""
        self.marker = marker

    def restore(self) -> None:
        self.down = False
        self.marker = None
        self.flowing.set()


def test_the_relay_tells_the_server_when_its_client_goes() -> None:
    """Both ways of the connection wait for bytes when the client goes, as they do once a freeze
    is lifted: the server must see it go, or the schema a test made is never dropped."""
    with socket.create_server(("127.0.0.1", 0)) as upstream:
        between = Relay(*upstream.getsockname())
        try:
            client = socket.create_connection(("127.0.0.1", between.port))
            server, _ = upstream.accept()
            with server:
                server.settimeout(30)
                client.sendall(b"asked")
                assert server.recv(16) == b"asked"
                server.sendall(b"answered")
                assert client.recv(16) == b"answered"
                client.close()
                assert server.recv(16) == b""
        finally:
            hang_up(between.listener)


@contextmanager
def server_on(db_target: str, tmp_path: Path) -> Iterator[tuple[TestClient, Any]]:
    """A server on `db_target`, and how to take its database away (`break_db(how)`)."""
    if db_target.startswith("postgresql"):
        parts = urlsplit(db_target)
        relay = Relay(parts.hostname or "localhost", parts.port or 5432)

        def break_postgres(how: str) -> None:
            if how in ("empty", "foreign"):
                drop_schema_tables(db_target)
            else:
                relay.cut()

        try:
            yield TestClient(create_app(db_path=relay.url(db_target))), break_postgres
        finally:
            relay.restore()
        return
    path = Path(db_target)
    yield TestClient(create_app(db_path=path)), lambda how: break_sqlite(path, how)


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    """What each check from here on gives its read before it answers without it, as it asks
    (`Thread.join`): the bound itself, whatever the machine takes around it."""
    asked: list[float | None] = []

    class Read(threading.Thread):
        def join(self, timeout: float | None = None) -> None:
            asked.append(timeout)
            super().join(timeout)

    monkeypatch.setattr(
        readiness, "threading", SimpleNamespace(**{**vars(threading), "Thread": Read})
    )
    return asked


# -- the acceptance test -----------------------------------------------------------------------


@pytest.mark.parametrize("how", WAYS)
def test_with_the_database_unreachable_the_readiness_route_fails(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.setattr(readiness, "READY_SECONDS", 0.0)  # every request checks again
    monkeypatch.setattr(readiness, "READY_TIMEOUT_S", 1.0)
    with server_on(db_target, tmp_path) as (client, break_db):
        answer = client.get(READY)
        assert answer.status_code == 200
        assert answer.json()["status"] == "ready"
        assert answer.json()["checks"] == {"database": "ok", "agents": "ok"}
        break_db(how)
        refused = client.get(READY)
        assert refused.status_code == 503
        assert refused.json()["status"] == "unready"
        assert refused.json()["checks"] == {"database": "unreachable", "agents": "ok"}
        assert refused.headers["cache-control"] == "no-store"
        assert client.head(READY).status_code == 503
    if how == "deleted" and not db_target.startswith("postgresql"):
        assert not Path(db_target).exists()  # the check never creates an empty database


def test_liveness_stays_up_through_the_outage_that_readiness_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With sign-in on, anonymous `/api/health` does no database work, so a database outage
    leaves it green: that is why status checks call readiness."""
    monkeypatch.setattr(readiness, "READY_SECONDS", 0.0)
    with signing_in_with(FakeIdp(), tmp_path, monkeypatch) as client:
        break_sqlite(tmp_path / "a.db", "garbage")
        assert client.get("/api/health").status_code == 200
        assert client.get(READY).status_code == 503


# -- one read per window -----------------------------------------------------------------------


def test_readiness_reads_the_database_once_per_window_whoever_asks(
    tmp_path: Path, pings: list[float], sessions: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    client = TestClient(create_app(db_path=tmp_path / "a.db"))
    sessions.clear()
    for _ in range(10):
        assert client.get(READY).status_code == 200
    assert pings == [readiness.READY_TIMEOUT_S]  # one bounded read, kept for the window
    assert sessions == []  # and nothing else: no limiter row, no credential lookup
    monkeypatch.setattr(readiness, "READY_SECONDS", 0.0)
    client.get(READY)
    client.head(READY)
    assert len(pings) == 3  # a window that has passed is read again


def test_a_read_that_never_returns_is_waited_for_once_and_never_twice(
    monkeypatch: pytest.MonkeyPatch, waits: list[float | None]
) -> None:
    """A database that stops answering without closing the connection (a black hole): the
    check answers unreachable within its bound, and no second read starts while the first one
    is still out."""
    monkeypatch.setattr(readiness, "READY_SECONDS", 0.0)
    monkeypatch.setattr(readiness, "READY_TIMEOUT_S", 0.2)
    calls: list[float] = []
    released = threading.Event()

    def black_hole(timeout_s: float) -> None:
        calls.append(timeout_s)
        released.wait(60)

    check = Readiness(black_hole, "ok")
    started = time.monotonic()
    assert check.answer().status_code == 503
    assert time.monotonic() - started < time_bound(20)  # not the read's minute
    assert waits == [0.2 + readiness._MARGIN_S]  # what it was given, and no more
    assert check.answer().body["checks"]["database"] == "unreachable"
    assert calls == [0.2]  # the stuck read is not joined by another
    released.set()
    for _ in range(50):  # the stuck read returns, then the next check reads again
        if check.answer().status_code == 200:
            break
        time.sleep(0.05)
    assert check.answer().status_code == 200 and len(calls) >= 2


def test_callers_during_a_check_get_the_last_answer_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Twenty callers while a check runs: a caller that waited for it would wait 30 s, its bound
    here, and they are all answered well before."""
    calls: list[float] = []
    release = threading.Event()
    monkeypatch.setattr(readiness, "READY_TIMEOUT_S", 30.0)

    def slow(timeout_s: float) -> None:
        calls.append(timeout_s)
        if len(calls) > 1:
            release.wait(60)

    check = Readiness(slow, "ok")
    assert check.answer().status_code == 200  # the first check, quick
    monkeypatch.setattr(readiness, "READY_SECONDS", 0.0)
    checking = threading.Thread(target=check.answer)
    checking.start()
    while len(calls) < 2:
        time.sleep(0.01)
    started = time.monotonic()
    answers = [check.answer().status_code for _ in range(20)]
    assert answers == [200] * 20 and time.monotonic() - started < time_bound(10)  # none waited
    release.set()
    checking.join(5)
    assert len(calls) == 2  # one read for all of them


def test_callers_of_an_instances_first_check_share_it() -> None:
    calls: list[float] = []

    def slow(timeout_s: float) -> None:
        calls.append(timeout_s)
        time.sleep(0.2)

    check = Readiness(slow, "ok")
    answers: list[int] = []
    threads = [
        threading.Thread(target=lambda: answers.append(check.answer().status_code))
        for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert answers == [200] * 8 and len(calls) == 1


def test_a_failure_is_kept_for_the_window() -> None:
    calls: list[float] = []

    def down(timeout_s: float) -> None:
        calls.append(timeout_s)
        raise OSError("down")

    check = Readiness(down, "ok")
    assert [check.answer().status_code for _ in range(5)] == [503] * 5
    assert len(calls) == 1


def test_a_flood_of_readiness_during_a_black_hole_never_starves_liveness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sixty callers at once, more than the server's forty request threads, while the database
    swallows the read: each answers within the bound, and liveness keeps answering."""
    monkeypatch.setattr(readiness, "READY_SECONDS", 0.0)
    monkeypatch.setattr(readiness, "READY_TIMEOUT_S", 0.3)
    released = threading.Event()

    def black_hole(self: Any, sql: str, timeout_s: float) -> None:
        released.wait(60)

    try:
        with signing_in_with(FakeIdp(), tmp_path, monkeypatch) as client:
            assert client.get(READY).status_code == 200  # the instance's first check
            monkeypatch.setattr(db_module.SqliteBackend, "ping", black_hole)
            answers: list[int] = []
            flood = [
                threading.Thread(target=lambda: answers.append(client.get(READY).status_code))
                for _ in range(60)
            ]
            for thread in flood:
                thread.start()
            started = time.monotonic()
            assert client.get("/api/health").status_code == 200
            assert time.monotonic() - started < time_bound(20)  # not the read's minute
            for thread in flood:
                thread.join(30)
            assert len(answers) == 60 and set(answers) <= {200, 503}
            assert client.get(READY).status_code == 503
    finally:
        released.set()


@pytest.mark.parametrize("db_target", ["postgres"], indirect=True)
def test_a_frozen_postgres_is_unreachable_within_the_bound(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    waits: list[float | None],
) -> None:
    """Postgres stops answering with its connections open (a black hole): readiness bounds its
    wait itself, whatever the client's bound on the read (its time and the client's margin, a
    minute here, `core/db.py` `_WATCHDOG`, which ends the read later and frees its thread)."""
    monkeypatch.setattr(db_module, "CLIENT_MARGIN_S", 60.0)
    monkeypatch.setattr(readiness, "READY_SECONDS", 0.0)
    monkeypatch.setattr(readiness, "READY_TIMEOUT_S", 1.0)
    parts = urlsplit(db_target)
    relay = Relay(parts.hostname or "localhost", parts.port or 5432)
    try:
        client = TestClient(create_app(db_path=relay.url(db_target)))
        assert client.get(READY).status_code == 200
        relay.freeze()
        waits.clear()
        started = time.monotonic()
        frozen = client.get(READY)
        assert frozen.status_code == 503
        assert frozen.json()["checks"]["database"] == "unreachable"
        assert time.monotonic() - started < time_bound(20)  # not the client's margin
        assert waits == [1.0 + readiness._MARGIN_S]
        assert client.get(READY).status_code == 503  # still out: no second read joins it
    finally:
        relay.restore()


# -- what it says, and what it never says -----------------------------------------------------


def test_readiness_tells_no_error_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = TestClient(create_app(db_path=tmp_path / "a.db"))

    def down(self: Any, sql: str, timeout_s: float) -> None:
        raise ConnectionRefusedError(SECRET_TEXT)

    monkeypatch.setattr(db_module.SqliteBackend, "ping", down)
    with caplog.at_level(logging.WARNING, logger="mendari.ready"):
        answer = client.get(READY)
    assert answer.status_code == 503
    assert answer.json() == {
        "status": "unready",
        "version": answer.json()["version"],
        "checks": {"database": "unreachable", "agents": "ok"},
    }
    for text in (answer.text, caplog.text):
        assert "db.internal" not in text and "10.9.8.7" not in text and 'user "' not in text
    assert "ConnectionRefusedError" in caplog.text  # the operator learns the kind of failure


def test_agents_that_did_not_load_make_readiness_degraded_and_no_agent_unready(
    tmp_path: Path,
) -> None:
    broken = tmp_path / "broken"
    shutil.copytree(TRIAGE_DIR, broken)
    (broken / "fhir" / "mapping.yaml").write_text("fhir_version: R5\n")  # no terminology
    served = [SearchPath(broken, "maintained"), SearchPath(CLINICAL_DIR, "maintained")]
    degraded = TestClient(create_app(db_path=tmp_path / "a.db", agents_paths=served))
    answer = degraded.get(READY)
    assert answer.status_code == 200
    assert answer.json()["status"] == "degraded"
    assert answer.json()["checks"] == {"database": "ok", "agents": "degraded"}
    assert "triage" not in answer.text  # signed-in health names it, not this

    (tmp_path / "empty").mkdir()
    nothing = create_app(db_path=tmp_path / "b.db", agents_paths=[tmp_path / "empty"])
    answer = TestClient(nothing).get(READY)
    assert answer.status_code == 503
    assert answer.json()["checks"] == {"database": "ok", "agents": "none"}


def test_agents_state() -> None:
    assert agents_state(built=3, problems=0) == "ok"
    assert agents_state(built=3, problems=1) == "degraded"
    assert agents_state(built=0, problems=0) == "none"
    assert agents_state(built=0, problems=2) == "none"


def test_head_answers_as_get_does(tmp_path: Path) -> None:
    client = TestClient(create_app(db_path=tmp_path / "a.db"))
    head = client.head(READY)
    assert head.status_code == client.get(READY).status_code == 200
    assert head.content == b""


def test_readiness_is_public_with_sign_in_and_looks_up_no_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sessions: list[bool]
) -> None:
    with signing_in_with(FakeIdp(), tmp_path, monkeypatch) as client:
        sessions.clear()
        assert client.get(READY).status_code == 200
        junk = client.get(READY, headers={"authorization": "Bearer ohk_unknown"})
        assert junk.status_code == 200  # a public route reads no credential
        assert client.head(READY).status_code == 200
        assert sessions == []
