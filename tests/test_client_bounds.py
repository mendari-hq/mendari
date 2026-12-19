# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 1, on the client's side: the waits the database's own bounds cannot end.

A database server that stops answering with its connections open sends none of the errors its
bounds would: a host frozen or paused, a pooler stuck. Its kernel still acknowledges what is
sent, so the connection looks alive to TCP, and a wait on it lasted until the server resumed. A
peer gone without a word (a host down, a network cut) acknowledges nothing, and TCP gave up on
it only after its own retries, about fifteen minutes on Linux.

- **Every connection Mendari makes to Postgres** (the pools', a store's open, a read of a
  store's mark, the command line's probe) is made with a bound on making it (`connect_timeout`:
  the connection's bound, `MENDARI_DB_CONNECT_WAIT_S`) and with TCP keepalives and a user
  timeout (Linux), so that the kernel gives up a peer that is gone in about a minute, idle in a
  pool or in the middle of a statement. A URL that sets its own keeps them.
- **The command line's probe** (`mendari automation hold` and the other break-glass commands
  read it first) is a read of its own with the deployment's bounds, and asks whether a table
  holds a row (`EXISTS`), never how many it holds.
- **A wait the server cannot end ends on the client** (`core/db.py` `_WATCHDOG`): a statement,
  `BEGIN`, `COMMIT` and the pool's check of a connection, past its bound and the client's
  margin, its connection's socket shut down.
- **A decision's record, in two round trips** (ADR-0033, point 3): the one that takes the
  chain's lock carries the opening read, and is waited for the lock's bound, the read's and
  the margin; the one that carries the write and its `COMMIT` is waited for two statements'
  bounds and the margin, and once cut its write is looked up: answered as recorded where the
  server committed it, busy (nothing kept) where it did not.

Each runs on Postgres, straight to the server and through PgBouncer where the suite has one
(`MENDARI_TEST_POOLER_URL`), behind a relay that can freeze (`tests/test_readiness.py`):
nothing gets through it, and no connection is closed, as a frozen server or a stuck pooler is
seen from the client, whose kernel acknowledges as the relay's does. A peer gone without a word
cannot be made here (its kernel must acknowledge nothing, which takes a firewall rule and root),
so what ends a wait on one is shown in its two parts: the kernel's options on every connection,
and the client's own bound, which ends a blocked read whatever keeps it blocked."""

from __future__ import annotations

import os
import re
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from mendari import Agent, cli
from mendari.core import db as db_module
from mendari.core.audit import ENGINE_SCHEMA, AuditStore
from mendari.core.db import Bounds, PostgresBackend, PostgresSession, client_options, found_version
from mendari.core.decision import Decision
from mendari.errors import StoreBusy
from tests.conftest import _WORKER_DB_LOCK, POSTGRES_URL, message
from tests.support.released import postgres
from tests.support.timing import time_bound
from tests.test_readiness import Relay, hang_up

# What a wait may take beyond its bound here: a thread to wake, a socket to close. Seconds on a
# loaded machine: at a load of 150 on ten cores (re-check 3's sweep) a statement's wait of 1.5 s
# on a frozen server had not ended 3 s in. So each test allows what still tells its wait from the
# one it would be if its bound did not hold: `MARGIN_S` where that is psycopg's own connect
# (130 s), the long read's bound (10 minutes) or a frozen server's (until it answers again);
# `NEAR_MARGIN_S` where it is a few seconds away, the lock's default bound or the client's own
# margin (5 s each).
MARGIN_S = 10.0
NEAR_MARGIN_S = 3.0
POOLER_URL = os.environ.get("MENDARI_TEST_POOLER_URL", "").strip()
TCP = ("keepalives", "keepalives_idle", "keepalives_interval", "keepalives_count")


def bounded(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    """Set the database's bounds for the stores a test opens next (`MENDARI_DB_<NAME>`)."""
    for name, value in values.items():
        monkeypatch.setenv(f"MENDARI_DB_{name.upper()}", value)


def admin() -> Any:
    """A connection of the fixtures' own. It waits a minute at most for a lock, so that a session
    a test left in a transaction fails that test as its schema is dropped, never hangs the run."""
    import psycopg

    connection = psycopg.connect(POSTGRES_URL, autocommit=True)
    connection.execute("SET lock_timeout = '60s'")
    return connection


@pytest.fixture(params=["server", "pooler"])
def served(request: pytest.FixtureRequest) -> Iterator[str]:
    """An empty database: a schema of its own straight on the server, or, through PgBouncer in
    transaction mode, a database of its own (a pooler keeps no startup option)."""
    if not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL to run the Postgres backend tests")
    if request.param == "server":
        schema = f"client_{uuid.uuid4().hex[:12]}"
        with admin() as connection:
            connection.execute(f'CREATE SCHEMA "{schema}"')
        separator = "&" if "?" in POSTGRES_URL else "?"
        try:
            yield f"{POSTGRES_URL}{separator}options=-csearch_path%3D{schema}"
        finally:
            with admin() as connection:
                connection.execute(f'DROP SCHEMA "{schema}" CASCADE')
        return
    if not POOLER_URL:
        pytest.skip("set MENDARI_TEST_POOLER_URL to run through a pooler (PgBouncer)")
    name = f"client_{uuid.uuid4().hex[:12]}"
    with admin() as connection:
        connection.execute("SELECT pg_advisory_lock(%s)", (_WORKER_DB_LOCK,))
        try:
            connection.execute(f'CREATE DATABASE "{name}"')
        finally:
            connection.execute("SELECT pg_advisory_unlock(%s)", (_WORKER_DB_LOCK,))
    try:
        yield re.sub(r"/[^/?]+(\?|$)", f"/{name}\\1", POOLER_URL, count=1)
    finally:
        with admin() as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def relay(served: str) -> Iterator[tuple[Relay, str]]:
    """A relay in front of the database (`served`), and the database's URL through it."""
    parts = urlsplit(served)
    between = Relay(parts.hostname or "localhost", parts.port or 5432)
    try:
        yield between, between.url(served)
    finally:
        between.restore()
        hang_up(between.listener)


def ends_within(
    work: Callable[[], Any], seconds: float, release: Callable[[], None]
) -> tuple[float, Any]:
    """Run `work` on a thread; it must end within `seconds` (its time and its result or its
    error). If it does not, what holds it is released (`release`: the relay restored, a lock let
    go) so that the thread can end, and the test fails."""
    outcome: list[Any] = []

    def run() -> None:
        try:
            outcome.append(work())
        except BaseException as error:  # the test reads it
            outcome.append(error)

    started = time.monotonic()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    took = time.monotonic() - started
    if thread.is_alive():
        release()
        thread.join(60)
        pytest.fail(f"still waiting {took:.1f} s in, its bound {seconds:g} s")
    return took, outcome[0]


# -- every connection is made with the client's bounds --------------------------------------


def test_the_client_s_options_and_a_url_that_sets_its_own() -> None:
    url = "postgresql://u:p@db.example:5432/d"
    assert client_options(url, Bounds(connect_s=2.5)) == {
        "connect_timeout": 3,
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 3,
        "tcp_user_timeout": 30_000,
    }
    assert "connect_timeout" not in client_options(url, Bounds(connect_s=0))  # off: no bound
    own = client_options(f"{url}?keepalives_idle=5&connect_timeout=9", Bounds())
    assert "keepalives_idle" not in own and "connect_timeout" not in own  # the URL's hold


def test_every_connection_is_made_with_the_client_s_bounds(
    served: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pools', a store's open, a read of its mark and the command line's probe: each
    connection carries a bound on making it and TCP keepalives, and the kernel holds them."""
    import psycopg

    bounded(monkeypatch, connect_wait_s="4")
    made: list[dict[str, str]] = []  # each connection's parameters, as it was made
    connect = vars(psycopg.Connection)["connect"].__func__

    def keep(cls: Any, *args: Any, **kwargs: Any) -> Any:
        connection = connect(cls, *args, **kwargs)
        made.append(connection.info.get_parameters())
        return connection

    monkeypatch.setattr(psycopg.Connection, "connect", classmethod(keep))
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: keep(psycopg.Connection, *a, **k))
    store = AuditStore(served)
    try:
        store.holds("default")
        assert isinstance(store._db, PostgresBackend)
        with store._db._readers.connection() as pooled:
            raw = socket.socket(fileno=os.dup(pooled.pgconn.socket))
            try:
                assert raw.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
                idle = getattr(socket, "TCP_KEEPIDLE", getattr(socket, "TCP_KEEPALIVE", None))
                assert idle is not None
                assert raw.getsockopt(socket.IPPROTO_TCP, idle) == 30
                assert raw.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == 10
                assert raw.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == 3
                if hasattr(socket, "TCP_USER_TIMEOUT"):  # Linux
                    assert raw.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT) == 30_000
            finally:
                raw.close()
        assert found_version(served, ENGINE_SCHEMA) == ENGINE_SCHEMA.version
        assert cli._probe(served) == (True, False)
    finally:
        store.close()
    assert len(made) >= 4  # the open, a pool's, the mark's read, the probe
    for given in made:
        assert given.get("connect_timeout") == "4", given.keys()
        assert {name: given.get(name) for name in TCP} == {
            "keepalives": "1",
            "keepalives_idle": "30",
            "keepalives_interval": "10",
            "keepalives_count": "3",
        }
        assert given.get("tcp_user_timeout") == "30000"


def test_making_a_connection_to_a_frozen_server_ends_at_its_bound(
    relay: tuple[Relay, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cold start (a store's open) against a server, or a pooler, that takes the connection and
    never answers its first message: the connection's bound ends it (2 s at least, psycopg's
    floor), where psycopg's own default waited 130 s."""
    between, url = relay
    AuditStore(url).close()  # made, through the relay
    bounded(monkeypatch, connect_wait_s="1")
    between.freeze()
    took, outcome = ends_within(lambda: AuditStore(url), 2 + MARGIN_S + 1, between.restore)
    assert isinstance(outcome, Exception) and not isinstance(outcome, AuditStore), outcome
    assert took < time_bound(2 + MARGIN_S), took


# -- the command line's probe ----------------------------------------------------------------


def test_the_probe_of_a_frozen_server_ends_at_its_bound(
    relay: tuple[Relay, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    between, url = relay
    AuditStore(url).close()
    bounded(monkeypatch, connect_wait_s="1")
    between.freeze()
    took, outcome = ends_within(lambda: cli._probe(url), 2 + MARGIN_S + 1, between.restore)
    assert isinstance(outcome, Exception), outcome
    assert took < time_bound(2 + MARGIN_S), took


def test_the_probe_waits_for_a_table_the_lock_s_bound(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A migration that holds a table whole (`ALTER TABLE`) while the break-glass reads what the
    database holds: the probe waits the deployment's bound for the table, no more."""
    if not postgres(db_target):
        pytest.skip("Postgres's table locks")
    import psycopg

    AuditStore(db_target).close()
    bounded(monkeypatch, lock_wait_s="0.3")
    with psycopg.connect(db_target) as migration:
        migration.execute("LOCK TABLE decisions IN ACCESS EXCLUSIVE MODE")
        took, outcome = ends_within(
            lambda: cli._probe(db_target), 0.3 + NEAR_MARGIN_S + 1, migration.rollback
        )
        migration.rollback()
    assert isinstance(outcome, StoreBusy) and outcome.wait == "lock", outcome
    assert took < time_bound(0.3 + NEAR_MARGIN_S), took
    assert cli._probe(db_target) == (True, False)  # let go: it reads


def test_the_probe_asks_whether_a_table_holds_a_row_never_how_many(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relation of 100,000 rows each of which takes 10 ms to read, under a statement bound of
    5 s: the probe, which asks whether one is there, reads one and answers within it, and one
    that counted them would take 1,000 s. The gap is the relation's, not the machine's: a bound
    of milliseconds over a large table told the two apart only on a quiet machine, and under
    load (re-check 3's sweep, at a load of 200 on ten cores) the probe's first statement, a read
    of the catalog, ran past it."""
    if not postgres(db_target):
        pytest.skip("Postgres's statement bound")
    import psycopg

    AuditStore(db_target).close()
    with psycopg.connect(db_target, autocommit=True) as connection:
        connection.execute(
            "CREATE FUNCTION slowly(n int) RETURNS boolean LANGUAGE plpgsql VOLATILE AS "
            "$$ BEGIN PERFORM pg_sleep(0.01); RETURN true; END $$"
        )
        connection.execute(
            "CREATE VIEW big AS SELECT n FROM generate_series(1, 100000) AS n WHERE slowly(n)"
        )
    bounded(monkeypatch, statement_s="5")
    assert cli._probe(db_target, also=("big",)) == (True, True)
    assert cli._probe(db_target, also=("absent",)) == (True, False)


def test_the_probe_reads_a_sqlite_file_as_before(tmp_path: Any) -> None:
    target = str(tmp_path / "a.db")
    with AuditStore(target) as store:
        assert cli._probe(target) == (True, False)
        assert cli._probe(target, tables=("decisions", "nothing")) == (False, False)
        store.hold_automation(org=None, agent_id=None, agent_digest=None, reason="x", set_by="t")
    assert cli._probe(target) == (True, True)


# -- a wait the server cannot end ends on the client --------------------------------------------


def test_a_statement_whose_server_stops_answering_ends_on_the_client(
    relay: tuple[Relay, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server, or the pooler, stops answering while a statement runs: neither its bound on
    the server (whose error would never arrive) nor TCP (whose peer still acknowledges) ends
    the wait, so the client shuts the connection's socket once the statement's bound and the
    client's margin have passed: the work is refused as busy, nothing of it kept, and the pool
    discards the connection, so the store serves again once the database answers."""
    between, url = relay
    monkeypatch.setattr(db_module, "CLIENT_MARGIN_S", 0.5)
    bounded(monkeypatch, statement_s="1")
    store = AuditStore(url)
    try:
        assert store.holds("default") == []

        def read() -> Any:
            with store._db.session(exclusive=False) as db:
                return db.all("SELECT pg_sleep(0.3) AS slept")

        # The server stops answering as the statement itself passes: once it is under way, by
        # construction. A timer stood here (0.1 s after the read began), and on a loaded machine
        # it fired before the read had its connection: what was then waited was the connection's
        # bound (30 s), not the statement's, and the test failed for a wait it does not test
        # (re-check 5, R5-6: one run in ten at a load of 43 to 64).
        between.freeze_at(b"pg_sleep(0.3)")
        took, outcome = ends_within(read, 1 + 0.5 + MARGIN_S, between.restore)
        assert between.froze_at_marker == 1, "the statement never passed: nothing was frozen"
        assert isinstance(outcome, StoreBusy) and outcome.wait == "statement", outcome
        assert took < time_bound(1 + 0.5 + MARGIN_S), took
        between.restore()
        assert store.holds("default") == []  # served again, on a connection of its own
    finally:
        between.restore()
        store.close()


def test_a_cold_start_whose_server_stops_answering_as_it_reads_the_schema_ends_soon(
    relay: tuple[Relay, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cold start (a store's open, writable) whose server, or pooler, stops answering as the
    open takes the schema's lock and reads the store's mark and catalog, in one round trip (its
    opening: an open of a current schema runs no statement under the lock, the plan's batch 7):
    that round trip has the schema lock's wait and the ordinary statement's bound, so the client
    ends it past both and its margin, and the open is refused (the platform starts it again).
    The whole open had the long read's bound (10 minutes), so it waited 10 minutes and 5 s
    (re-check 2, A)."""
    between, url = relay
    AuditStore(url).close()  # made, through the relay: the reopen finds its schema current
    monkeypatch.setattr(db_module, "CLIENT_MARGIN_S", 0.5)
    monkeypatch.setattr(db_module, "SCHEMA_LOCK_WAIT_S", 0.5)
    bounded(monkeypatch, statement_s="1", lock_wait_s="0.5")
    between.freeze_at(b"pg_catalog.pg_attribute")  # the opening's read of the catalog
    took, outcome = ends_within(lambda: AuditStore(url), 0.5 + 1 + 0.5 + MARGIN_S, between.restore)
    assert between.froze_at_marker == 1, "the opening never passed: nothing was frozen"
    assert isinstance(outcome, StoreBusy) and outcome.wait == "statement", outcome
    assert took < time_bound(0.5 + 1 + 0.5 + MARGIN_S), took


@pytest.mark.parametrize(
    ("off", "marker", "bound_s"),
    [
        # The statement's bound off: the schema's lock is still waited for 0.5 s at most on the
        # client too (its margin past), its reads are not.
        ("statement_s", b"pg_advisory_xact_lock", 0.5 + 0.5),
        # The lock's bound off: the reads are still ended past theirs (1 s) and the margin.
        ("lock_wait_s", b"pg_catalog.pg_attribute", 1 + 0.5),
    ],
)
def test_a_cold_start_with_one_bound_off_keeps_the_other_on_the_client(
    relay: tuple[Relay, str],
    monkeypatch: pytest.MonkeyPatch,
    off: str,
    marker: bytes,
    bound_s: float,
) -> None:
    """The opening takes the schema's lock and reads the mark and the catalog in one round trip,
    which the client ends past both bounds and its margin. With one of them off that round trip
    has no bound on the client, so the lock and the reads are sent apart, each ended past its
    own: a server that stops answering as the open waits for the lock (the statement's bound
    off), or as it reads (the lock's off), still has the open refused soon, as before batch 7."""
    between, url = relay
    AuditStore(url).close()  # made, through the relay: the reopen finds its schema current
    monkeypatch.setattr(db_module, "CLIENT_MARGIN_S", 0.5)
    monkeypatch.setattr(db_module, "SCHEMA_LOCK_WAIT_S", 0.5)
    bounded(monkeypatch, **{"statement_s": "1", "lock_wait_s": "0.5", off: "0"})
    between.freeze_at(marker)
    took, outcome = ends_within(lambda: AuditStore(url), bound_s + MARGIN_S, between.restore)
    assert between.froze_at_marker == 1, "the opening never passed: nothing was frozen"
    assert isinstance(outcome, StoreBusy) and outcome.wait == "statement", outcome
    assert took < time_bound(bound_s + MARGIN_S), took


def test_an_opening_whose_mark_read_waits_for_its_table_is_refused_as_that_wait(
    served: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The opening's schema lock is granted, and its read of the mark then waits for the mark's
    table, which another transaction holds: the read ends at the lock's bound (0.5 s here) and
    the open is refused busy for a table's lock, never for the schema's lock, which it held
    (`_schema_opening`: a failure past the lock's statement is the schema's stage)."""
    import psycopg

    AuditStore(served).close()  # made: the reopen finds its schema current
    bounded(monkeypatch, lock_wait_s="0.5")
    with psycopg.connect(served) as holder:
        holder.execute("LOCK TABLE settings IN ACCESS EXCLUSIVE MODE")
        took, outcome = ends_within(lambda: AuditStore(served), 0.5 + MARGIN_S, holder.rollback)
    assert isinstance(outcome, StoreBusy) and outcome.wait == "lock", outcome
    assert "schema's lock" not in str(outcome), outcome
    assert took < time_bound(0.5 + MARGIN_S), took
    AuditStore(served).close()  # the table free again, the store opens


@pytest.mark.parametrize("bounds_on", [True, False])
def test_an_opening_that_fails_outside_the_driver_leaves_nothing_armed(
    served: str, monkeypatch: pytest.MonkeyPatch, bounds_on: bool
) -> None:
    """Whatever ends the opening's round trip other than the driver's error (here an error the
    pipeline raises) is raised as it is, and the round trip's bound on the client, where it has
    one, is disarmed: nothing is left to shut the connection's socket down later."""
    import psycopg

    AuditStore(served).close()
    if not bounds_on:
        bounded(monkeypatch, statement_s="0", lock_wait_s="0")

    def broken(self: Any) -> Any:
        raise RuntimeError("the pipeline broke")

    armed_before = set(db_module._WATCHDOG._armed)
    monkeypatch.setattr(psycopg.Connection, "pipeline", broken)
    with pytest.raises(RuntimeError, match="the pipeline broke"):
        AuditStore(served)
    assert set(db_module._WATCHDOG._armed) <= armed_before


def test_an_opening_answered_as_its_bound_ran_out_is_refused_as_busy(
    served: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The opening's round trip returns, but the client's bound on it had already fired (the
    socket shut down as the answer came): the connection, and its transaction, are gone, so the
    open is refused busy for the statement's bound rather than read on."""
    AuditStore(served).close()
    real = db_module._WATCHDOG.disarm

    def fired(armed: Any) -> bool:
        real(armed)
        return True

    monkeypatch.setattr(db_module._WATCHDOG, "disarm", fired)
    with pytest.raises(StoreBusy) as refused:
        AuditStore(served)
    assert refused.value.wait == "statement", refused.value


def test_a_migration_keeps_the_long_read_s_bound(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What an open changes keeps the long bound: a migration whose statement runs longer than
    the ordinary statement bound (its `ALTER TABLE` waits 3 s for the chain's table, which a
    reader holds, against 1 s here; a lock's bound is 5 s) migrates, where the open's reads of
    the mark and the catalog, before it, are held to the ordinary bound (above). Nothing is
    added to the open's own statements: the raise of its bounds rides with its next one."""
    if not postgres(db_target):
        pytest.skip("Postgres's statement bound")
    import psycopg

    from tests.support.released import make_released, mark_of

    make_released(db_target, "engine")  # 0.2.0's store, `/1`
    bounded(monkeypatch, statement_s="1")
    held = threading.Event()

    def a_reader_of_the_chain() -> None:
        with psycopg.connect(db_target, autocommit=True) as holder:
            holder.execute("BEGIN")
            holder.execute("LOCK TABLE audit_events IN ACCESS SHARE MODE")
            held.set()
            time.sleep(3.0)  # the open may begin 2 s late, and still waits past the bound
            holder.execute("ROLLBACK")

    reader = threading.Thread(target=a_reader_of_the_chain)
    reader.start()
    assert held.wait(10)
    started = time.monotonic()
    with AuditStore(db_target, migrate=True) as store:
        assert store.migrated == (1, ENGINE_SCHEMA.version)
    took = time.monotonic() - started
    reader.join(10)
    assert took > 1.0, took  # it waited for the table past the ordinary statement bound
    assert mark_of(db_target, "engine") == f"mendari-engine/{ENGINE_SCHEMA.version}"


def test_the_pool_s_check_of_a_connection_whose_server_stopped_ends_on_the_client(
    relay: tuple[Relay, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connection idle in the pool when the server, or the pooler, stops answering: the
    pool's check of it (one round trip) ends on the client when the wait for the connection
    does, so taking a connection waits the connection's bound at most, and says so
    (`StoreBusy`, `connection`), where the check waited until the server answered again."""
    between, url = relay
    monkeypatch.setattr(db_module, "CLIENT_MARGIN_S", 20.0)  # 5 s: a wait of it would show
    bounded(monkeypatch, connect_wait_s="1")
    store = AuditStore(url)
    try:
        assert store.holds("default") == []  # one connection, idle in the pool
        between.freeze()
        took, outcome = ends_within(
            lambda: store.holds("default"), 1 + NEAR_MARGIN_S, between.restore
        )
        assert isinstance(outcome, StoreBusy) and outcome.wait == "connection", outcome
        # Not the client's own margin (20 s) past it.
        assert took < time_bound(1 + NEAR_MARGIN_S), took
        between.restore()
        assert store.holds("default") == []
    finally:
        between.restore()
        store.close()


def test_a_write_whose_server_stops_answering_keeps_nothing(
    relay: tuple[Relay, str], served: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chain's lock taken, then the server stops answering mid-write: the client ends the
    wait, the write is refused as busy, and once the server answers again nothing of it is
    there and the chain verifies (the server ended the transaction when its client went)."""
    between, url = relay
    monkeypatch.setattr(db_module, "CLIENT_MARGIN_S", 0.5)
    bounded(monkeypatch, statement_s="1")
    store = AuditStore(url)
    try:
        real = store._append_many

        def stalled(*args: Any, **kwargs: Any) -> Any:
            between.freeze()
            return real(*args, **kwargs)

        monkeypatch.setattr(store, "_append_many", stalled)

        def held() -> None:
            # A session that writes a statement at a time (no site of the audit store does
            # since E3's batch 4: a converted write's cut is looked up, tests/test_write_kinds.py
            # and tests/test_record_write.py), as a hold was written before it.
            hold = {"id": "h1", "org": None, "reason": "x", "set_by": "t", "set_at": "t0"}
            with store._db.session(exclusive=True) as db:
                db.all(
                    "INSERT INTO automation_holds (id, org, reason, set_by, set_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    tuple(hold.values()),
                )
                store._append(db, "hold:h1", "automation.held", hold)

        took, outcome = ends_within(held, 1 + 0.5 + MARGIN_S, between.restore)
        assert isinstance(outcome, StoreBusy) and outcome.wait == "statement", outcome
        assert took < time_bound(1 + 0.5 + MARGIN_S), took
        between.restore()
        monkeypatch.undo()
    finally:
        between.restore()
        store.close()
    with AuditStore(served) as again:
        assert again.holds("default") == []
        assert again.verify()["ok"]


# -- a decision's record, in two round trips (ADR-0033) ------------------------------------------


def test_the_round_trip_that_takes_the_chain_s_lock_and_reads_is_given_both_bounds(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The round trip that takes the chain's lock carries the session's opening read, so the
    client waits for it the lock's bound, the read's statement bound and its margin: a lock
    held 3 s and a read of 3 s, each within its own bound (4 s), take 6 s in all, past the
    statement's bound and the margin (4.3 s), and are waited for, never cut."""
    if not postgres(db_target):
        pytest.skip("Postgres's round trip")
    import psycopg

    monkeypatch.setattr(db_module, "CLIENT_MARGIN_S", 0.3)
    bounded(monkeypatch, lock_wait_s="4", statement_s="4")
    store = AuditStore(db_target)
    try:
        key = store._db.lock_key  # type: ignore[attr-defined]
        held = threading.Event()

        def another_writer() -> None:
            with psycopg.connect(POSTGRES_URL, autocommit=True) as other:
                other.execute("BEGIN")
                other.execute("SELECT pg_advisory_xact_lock(%s)", (key,))
                held.set()
                time.sleep(3.0)  # the wait may begin 1.5 s late, and still pass 4.3 s in all
                other.execute("COMMIT")

        writer = threading.Thread(target=another_writer)
        writer.start()
        assert held.wait(10)

        def opened() -> Any:
            with store._db.session(exclusive=True, reads="SELECT pg_sleep(3) AS slept") as db:
                return db.opened

        took, outcome = ends_within(opened, 4 + 4 + 0.3 + MARGIN_S, lambda: None)
        writer.join(10)
        assert isinstance(outcome, dict) and "slept" in outcome, outcome
        assert took > 4.3, took  # past what the statement's bound and the margin allow
    finally:
        store.close()


@pytest.mark.parametrize("found", ["committed", "refused at its commit"])
def test_a_decision_s_write_whose_server_stops_answering_ends_on_the_client_and_is_looked_up(
    relay: tuple[Relay, str],
    served: str,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    found: str,
) -> None:
    """A decision's write and its `COMMIT` reach the server, or the pooler, which then stops
    answering: the client ends the wait at two statements' bounds and its margin (the write's
    statement, then `COMMIT`'s: 2.5 s here), never at one statement's, nor never, and looks the
    write up by its transaction's id once the server is heard again. Committed, the decision is
    answered as recorded; refused at its commit (a deferred check), it is busy with nothing
    kept, and the next try records it."""
    import psycopg

    between, url = relay
    monkeypatch.setattr(db_module, "CLIENT_MARGIN_S", 0.5)
    bounded(monkeypatch, statement_s="1")
    result = Decision(triage_agent)(message("Synthetic: a refill of my inhaler, please."))
    store = AuditStore(url)
    try:
        if found != "committed":
            with psycopg.connect(served, autocommit=True) as connection:
                connection.execute(
                    "CREATE FUNCTION refused_at_commit() RETURNS trigger LANGUAGE plpgsql AS "
                    "$$ BEGIN RAISE EXCEPTION 'refused at its commit'; END $$"
                )
                connection.execute(
                    "CREATE CONSTRAINT TRIGGER refused_at_commit AFTER INSERT ON decisions "
                    "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION "
                    "refused_at_commit()"
                )
        commit_with = PostgresSession.commit_with
        looked_up = PostgresBackend.outcome

        def unanswered_once_sent(self: PostgresSession, inserts: Any, returning: str) -> Any:
            between.freeze_at(b"COMMIT")  # the write and its COMMIT pass, and nothing after
            return commit_with(self, inserts, returning)

        def heard_again(self: PostgresBackend, xid: str, pid: int) -> Any:
            between.restore()
            return looked_up(self, xid, pid)

        with monkeypatch.context() as patched:
            patched.setattr(PostgresSession, "commit_with", unanswered_once_sent)
            patched.setattr(PostgresBackend, "outcome", heard_again)
            took, outcome = ends_within(
                lambda: store.record(result, message("Synthetic: a refill of my inhaler.")),
                2 + 0.5 + MARGIN_S,
                between.restore,
            )
        assert between.froze_at_marker == 1, "the write never passed: nothing was frozen"
        assert 2.5 <= took < time_bound(2 + 0.5 + MARGIN_S), took
        if found == "committed":
            # Answered as recorded: with the hash of its committed `decision.created` (ADR-0039,
            # the event its pending receipt names), looked up with the write.
            assert store.get(result.id) is not None
            trail = store.decision_events([result.id])[result.id]
            assert outcome == next(e["hash"] for e in trail if e["event"] == "decision.created")
        else:
            assert isinstance(outcome, StoreBusy) and outcome.wait == "statement", outcome
            assert store.get(result.id) is None
            with psycopg.connect(served, autocommit=True) as connection:
                connection.execute("DROP TRIGGER refused_at_commit ON decisions")
            store.record(result, message("Synthetic: a refill of my inhaler."))
            assert store.get(result.id) is not None
        assert store.verify()["ok"]
    finally:
        between.restore()
        store.close()


# -- a try begun close to its instant costs the pool nothing (re-check, R5) ------------------


def test_a_try_begun_close_to_its_instant_cuts_no_healthy_connection(served: str) -> None:
    """The database 5 ms away, its pool warm with connections that answer: reads begun 3 ms
    before their instant (`within`: a record's last try, a hold's) gave the pool's check those
    3 ms, and its one round trip was cut, the socket of a healthy connection shut and the pool
    made to replace it: every second read lost one. The check is given `CHECK_FLOOR_S` at
    least now, and no connection that answers is lost (measured beside the record: none from
    1 to 300 ms away)."""
    from tests.support.delay_proxy import proxy

    parts = urlsplit(served)
    with proxy((parts.hostname or "localhost", parts.port or 5432), 0.005) as far:
        where = f"127.0.0.1:{far.port}"
        through = served.replace(parts.netloc.split("@")[-1], where, 1)
        through += ("&" if "?" in through else "?") + "sslmode=disable"
        store = AuditStore(through)
        backend = store._db
        assert isinstance(backend, PostgresBackend)
        try:
            for _ in range(3):
                store.holds("default")  # a warm pool, its connections healthy
            before = backend._readers.get_stats()
            for _ in range(10):
                with suppress(StoreBusy), db_module.within(time.monotonic() + 0.003):
                    store.holds("default")
            stats = backend._readers.get_stats()
        finally:
            store.close()
    lost = stats.get("connections_lost", 0) - before.get("connections_lost", 0)
    assert lost == 0, (before, stats)


def test_a_late_try_still_gives_up_a_server_that_stopped_answering(
    relay: tuple[Relay, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The floor does not keep a frozen server's connection: a read begun 10 ms before its
    instant, the server frozen, is refused as busy within the floor and the margin."""
    between, url = relay
    store = AuditStore(url)
    try:
        assert store.holds("default") == []  # one connection, idle in the pool
        between.freeze()

        def late() -> Any:
            with db_module.within(time.monotonic() + 0.01):
                return store.holds("default")

        bound = db_module.CHECK_FLOOR_S + MARGIN_S
        took, outcome = ends_within(late, bound, between.restore)
        assert isinstance(outcome, StoreBusy) and outcome.wait == "connection", outcome
        assert took < bound, took
        between.restore()
        assert store.holds("default") == []
    finally:
        between.restore()
        store.close()


GUIDE = Path(__file__).resolve().parents[1] / "docs" / "deploying-with-phi.md"


def test_the_guide_gives_a_decision_s_record_its_two_bounds_as_the_code_sets_them() -> None:
    """The deployment guide's §4 says when the client ends a decision's two round trips with the
    defaults (ADR-0033, point 3): the opening one past the lock's wait and a statement's, the
    write past two statements', each with the client's margin; and how long a cut write is
    looked up. Its figures are the code's, so that an operator sizing the bounds from it reads
    what the code does (ADR-0033's re-check, RC-20)."""
    bounds = Bounds()
    opening = db_module._opening_s(bounds, long=False, left=None)
    write = db_module._client_s(2 * bounds.statement_s)
    assert (opening, write) == (40.0, 65.0)
    text = " ".join(GUIDE.read_text(encoding="utf-8").split())
    paragraph = text[text.index("**On the client too.**") :]
    paragraph = paragraph[: paragraph.index("**A decision that was paid for")]
    assert f"a statement's ({opening:g} s with the defaults)" in paragraph
    assert f"past two statements' ({write:g} s)" in paragraph
    assert f"({db_module.READ_BACK_S:g} s at most;" in paragraph
    assert f"waited for {db_module.TERMINATE_WAIT_MS / 1000:g} s)" in paragraph
