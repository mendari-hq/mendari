# SPDX-License-Identifier: Apache-2.0
"""One bounded, independent Postgres reader transaction per known decision lookup."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from mendari import AuditStore
from mendari.core import clock, db, failpoints
from mendari.core.db import Read, keeping, kept
from mendari.errors import OutOfTime, StoreBusy
from tests.conftest import encrypted_store, postgres_target
from tests.test_idempotency import SCOPE, hashed, pooled_database
from tests.test_opening_reads import through_a_proxy


@pytest.fixture(params=["direct", "pooled"])
def target(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("MENDARI_DB_POOL", "1")
    with pooled_database() if request.param == "pooled" else postgres_target() as url:
        yield url


def test_four_decision_reads_each_use_one_check_and_one_complete_transaction(target: str) -> None:
    with through_a_proxy(target) as (network, url), encrypted_store(url) as store:
        key = store.create_api_key(name="test", role="viewer", org="test", created_by="fixture")
        reads = {
            "credential": lambda: store.api_key(key["key"]),
            "lookup": lambda: store.idempotency.look_up(SCOPE, hashed("new")),
            "approval": lambda: store.active_approval("test/reader", "none"),
            "retirement": store.ready_to_keep,
        }
        trips = {}
        for name, read in reads.items():
            expected = read()
            network.reset()
            with keeping():
                assert read() == expected
                assert not kept()
            trips[name] = network.counts().round_trips
        assert trips == dict.fromkeys(reads, 2)


def test_one_read_rejects_row_locks_and_leaves_writes_in_their_own_sessions(
    db_target: str,
) -> None:
    with AuditStore(db_target) as store:
        read = store._db.select
        with pytest.raises(ValueError, match="lock"):
            read(Read("SELECT name FROM settings", lock=True))
        with pytest.raises(ValueError, match="SELECT"):
            read(Read("WITH src AS (SELECT 1) DELETE FROM settings WHERE 0 = 1"))
        assert read(Read("SELECT ? AS n", (17,))) == [{"n": 17}]
        assert read(Read("SELECT name FROM settings WHERE name = ?", ("absent",))) == []


def test_read_only_statement_error_and_timeout_release_the_reader(target: str) -> None:
    with AuditStore(target) as store:
        read = store._db.select
        assert read(Read("SELECT current_setting('transaction_read_only') AS mode")) == [
            {"mode": "on"}
        ]
        with pytest.raises(psycopg.errors.DivisionByZero):
            read(Read("SELECT 1 / ? AS n", (0,)))
        with db.within(clock.monotonic() + 0.1, own=True), pytest.raises(OutOfTime):
            read(Read("SELECT pg_sleep(2)"))
        assert read(Read("SELECT 42 AS n")) == [{"n": 42}]
        assert not store.writes_refused


def test_failed_pipeline_cannot_return_an_answer_or_start_a_writer(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AuditStore(target) as store:
        read = store._db.select
        before = db._pipelined
        seen: list[str] = []

        def lost(conn: Any, statements: Any, *args: Any, **kwargs: Any) -> Any:
            seen.extend(sql for _, sql, _ in statements)
            db._shut(conn)
            return before(conn, statements, *args, **kwargs)

        with keeping(), monkeypatch.context() as patch:
            patch.setattr(db, "_pipelined", lost)
            with pytest.raises((psycopg.OperationalError, StoreBusy)):
                read(Read("SELECT ? AS n", (123,)))
            assert not kept()
        assert seen[0] == "BEGIN ISOLATION LEVEL READ COMMITTED, READ ONLY"
        assert all(sql.startswith("SET LOCAL ") for sql in seen[1:-2])
        assert seen[-2:] == ["SELECT ? AS n", "COMMIT"]
        assert read(Read("SELECT 2 AS n")) == [{"n": 2}]


@pytest.mark.parametrize("disconnect", [False, True])
def test_watchdog_race_drops_an_answer_even_after_success(
    target: str, monkeypatch: pytest.MonkeyPatch, disconnect: bool
) -> None:
    with AuditStore(target) as store:
        read = store._db.select
        disarm = db._WATCHDOG.disarm
        sent = False
        original = db._pipelined

        def send(*args: Any, **kwargs: Any) -> Any:
            nonlocal sent
            sent = True
            if disconnect:
                db._shut(args[0])
            return original(*args, **kwargs)

        def fired(armed: Any) -> bool:
            return disarm(armed) or sent

        with monkeypatch.context() as patch:
            patch.setattr(db, "_pipelined", send)
            patch.setattr(db._WATCHDOG, "disarm", fired)
            with db.within(clock.monotonic() + 5.0, own=True), pytest.raises(StoreBusy) as busy:
                read(Read("SELECT 1 AS n"))
            assert type(busy.value) is StoreBusy and busy.value.wait == "statement"
        assert sent and read(Read("SELECT 2 AS n")) == [{"n": 2}]


@pytest.mark.parametrize("advance", ["checkout", "return"])
@pytest.mark.parametrize("subject", ["key", "approval"])
def test_expiry_is_checked_across_the_reader_turn(
    target: str, monkeypatch: pytest.MonkeyPatch, advance: str, subject: str
) -> None:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    later = now + timedelta(days=1)
    with clock.override(utc=lambda: now, monotonic=lambda: 0.0), AuditStore(target) as store:
        key = store.create_api_key(
            name="test", role="viewer", org="test", created_by="fixture", days=1
        )
        store.approve_automation(
            agent_id="test/reader",
            agent_digest="sha256:" + "1" * 64,
            risk_level=2,
            approver="fixture",
            reference="example",
            expires_at=key["expires_at"],
        )
        assert store.active_approval("test/reader", "sha256:" + "1" * 64)
        original = db._pipelined

        def returned(*args: Any, **kwargs: Any) -> Any:
            nonlocal now
            if subject == "key":
                (_, _, bound) = args[1][-2]
                assert bound[-1] == clock.utc_iso()
            rows = original(*args, **kwargs)
            if advance == "return":
                now = later
            return rows

        assert isinstance(store._db, db.PostgresBackend)
        checkout = store._db._readers.getconn

        def checked(*args: Any, **kwargs: Any) -> Any:
            nonlocal now
            connection = checkout(*args, **kwargs)
            if advance == "checkout":
                now = later
            return connection

        monkeypatch.setattr(db, "_pipelined", returned)
        monkeypatch.setattr(store._db._readers, "getconn", checked)
        if subject == "key":
            assert store.api_key(key["key"]) is None
        else:
            assert store.active_approval("test/reader", "sha256:" + "1" * 64) is None
        assert now == later


@pytest.mark.parametrize(
    "expires",
    [
        "2026-12-01T12:30:00Z",
        "2026-12-01T13:30:00+01:00",
        "2026-12-01T07:30:00-05:00",
        "2026-12-01T12:30:00",
    ],
)
def test_approval_expiry_follows_the_record_writers_instant(db_target: str, expires: str) -> None:
    expiry = datetime(2026, 12, 1, 12, 30, tzinfo=UTC)
    now = expiry - timedelta(milliseconds=1)
    with clock.override(utc=lambda: now, monotonic=lambda: 0.0), AuditStore(db_target) as store:
        store.approve_automation(
            agent_id="test/reader",
            agent_digest="sha256:" + "1" * 64,
            risk_level=2,
            approver="test",
            reference="test",
            expires_at=expires,
        )
        assert store.active_approval("test/reader", "sha256:" + "1" * 64)
        now = expiry
        assert store.active_approval("test/reader", "sha256:" + "1" * 64) is None


def test_failpoints_surround_one_whole_reader_pipeline(target: str) -> None:
    reached: list[str] = []

    def seen(name: str, context: Any) -> None:
        reached.append(name)

    with AuditStore(target) as store, failpoints.install({}, every=seen):
        assert store._db.select(Read("SELECT 1 AS n")) == [{"n": 1}]
    assert reached == [
        "db.session.open",
        "db.statement.before",
        "db.commit.before",
        "db.statement.after",
        "db.commit.after",
    ]


def test_pipelined_reuses_one_cursor_for_begin_and_read_commit(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Utility statements (`begin`, `read_commit`) share one cursor per pipeline while each
    read keeps its own cursor so row fetching and lock-failure attribution stay intact."""
    with AuditStore(target) as store:
        assert isinstance(store._db, db.PostgresBackend)
        created = 0
        original = db._pipelined

        def counted(connection: Any, statements: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal created
            real_cursor = connection.cursor

            def make_cursor(*cargs: Any, **ckwargs: Any) -> Any:
                nonlocal created
                created += 1
                return real_cursor(*cargs, **ckwargs)

            with monkeypatch.context() as patch:
                patch.setattr(connection, "cursor", make_cursor)
                return original(connection, statements, *args, **kwargs)

        monkeypatch.setattr(db, "_pipelined", counted)
        assert store._db.select(Read("SELECT ? AS n", (9,))) == [{"n": 9}]
        # One shared utility cursor for BEGIN/SET LOCAL/COMMIT + one cursor for SELECT.
        assert created == 2
