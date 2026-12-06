# SPDX-License-Identifier: Apache-2.0
"""The chain's lock as a request's work waited for it and held it (ADR-0033, point 5): what
`timing_the_lock` records, which the access line says (`lock_wait_ms`, `lock_held_ms`,
`tests/test_security_log.py`), and the histogram `mendari.db.lock_held_ms`.

- **A session the lock refused** (its wait run out) counts, with its wait and no hold, on
  either database: the tries a request was refused are in what it waited.
- **A write whose answer was cut** counts its wait, and its hold is not known: the look-up,
  however long, is no part of it, nor of the histogram.
- **Another store's lock** (the registry's, on the same database) is not the chain's: its
  sessions count nowhere.
- **On Postgres, the server's own times**: the wait is the lock's grant less the message's
  arrival, stamped before the opening read runs; the hold is the write's end less the grant,
  stamped once every insert of the write has run. A slow read under the lock is in the hold
  and never the wait, and the client's own pace after its commit in neither.

SQLite and Postgres. Every message and text is synthetic."""

from __future__ import annotations

import sqlite3
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import psycopg
import pytest

from mendari import Agent, AuditStore, Decision
from mendari.core import db as db_module
from mendari.core import failpoints
from mendari.core.db import Bounds, Insert, PostgresBackend, timing_the_lock
from mendari.core.decision import DecisionResult
from mendari.errors import StoreBusy
from mendari.hub.registry import RegistryStore
from tests.conftest import POSTGRES_URL, message, postgres_target
from tests.test_record_write import TEXT, Shape, cut, cut_while_committing, shaped


@pytest.fixture(scope="module")
def base(triage_agent: Agent) -> DecisionResult:
    return Decision(triage_agent)(message(TEXT))


@pytest.fixture
def pg_url() -> Iterator[str]:
    """An empty Postgres schema (skipped without one)."""
    with postgres_target() as url:
        yield url


@pytest.fixture
def heard(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Each hold the histogram `mendari.db.lock_held_ms` is given, in milliseconds."""
    holds: list[float] = []
    monkeypatch.setattr(db_module, "lock_held", lambda kind, held_ms: holds.append(held_ms))
    return holds


@contextmanager
def the_lock_held(store: AuditStore, target: str) -> Iterator[None]:
    """The lock the store's exclusive sessions take, held by another connection: SQLite's
    write lock, or the chain's advisory lock on Postgres."""
    if store.backend == "sqlite":
        other = sqlite3.connect(target, isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            other.execute("ROLLBACK")
            other.close()
        return
    key = store._db.lock_key  # type: ignore[attr-defined]
    with psycopg.connect(POSTGRES_URL, autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (key,))
        try:
            yield
        finally:
            holder.execute("SELECT pg_advisory_unlock(%s)", (key,))


def test_a_session_the_lock_refused_counts_what_it_waited_and_holds_nothing(
    db_target: str, heard: list[float]
) -> None:
    """Refused at the lock's bound: the session counts, with the bound it waited and no hold,
    so a request whose tries the lock refused says what it waited, and one refused every time
    still says it (point 5's trigger reads the wait beside the hold); the histogram is given no
    hold."""
    with AuditStore(db_target) as store:
        store._db.bounds = Bounds(lock_s=0.3)
        heard.clear()  # what the store's open held
        with (
            the_lock_held(store, db_target),
            timing_the_lock() as times,
            pytest.raises(StoreBusy) as refused,
            store._db.session(exclusive=True) as db,
        ):
            db.all("SELECT 1 AS one")
    assert refused.value.wait == "lock"
    assert times.sessions == 1 and times.held_ms == 0.0
    assert times.wait_ms >= 250, times.wait_ms  # the bound, 300 ms, waited
    assert heard == []


@pytest.mark.parametrize("found", ["committed", "aborted"])
def test_a_write_whose_answer_was_cut_counts_its_wait_and_no_hold(
    pg_url: str,
    base: DecisionResult,
    heard: list[float],
    monkeypatch: pytest.MonkeyPatch,
    found: str,
) -> None:
    """The write's round trip cut, and looked up a second later (a busy reader): how long the
    server held the lock is not known to the client, and the second of the look-up was not a
    hold, so the session counts its wait and no hold, and the histogram is given none. The
    look-up answers either way (recorded, or busy and nothing kept)."""
    looked_up = PostgresBackend.outcome

    def a_second_later(self: PostgresBackend, xid: str, pid: int) -> Any:
        time.sleep(1.0)
        return looked_up(self, xid, pid)

    monkeypatch.setattr(PostgresBackend, "outcome", a_second_later)
    result = shaped(base, Shape(seed=31 if found == "committed" else 32), 0)
    with AuditStore(pg_url) as store:
        heard.clear()
        with timing_the_lock() as times:
            if found == "committed":
                with failpoints.install({"db.commit.sent": cut(completed=True, url=pg_url)}):
                    store.record(result, message(TEXT))
            else:
                raised, kept = cut_while_committing(pg_url, store, result)
                assert isinstance(raised, StoreBusy) and not kept
        holds = list(heard)
        assert (store.get(result.id) is not None) is (found == "committed")
    assert times.sessions == 1 and times.held_ms == 0.0
    assert times.wait_ms < 1000, times.wait_ms  # the lock's round trip, not the look-up
    assert holds == []


def test_the_registry_s_own_lock_is_not_the_chain_s(db_target: str, heard: list[float]) -> None:
    """The registry's store takes a lock of its own (`hub/registry.py`), on the engine's
    database: its exclusive sessions are no part of the chain's figures, while the chain's
    store's are."""
    registry = RegistryStore(db_target, migrate=True)
    try:
        with timing_the_lock() as times:
            registry.create_namespace(f"ns-{uuid.uuid4().hex[:8]}", "organization", "Synthetic")
    finally:
        registry.close()
    assert times.sessions == 0 and heard == []
    with AuditStore(db_target) as store:
        heard.clear()
        with timing_the_lock() as chained, store._db.session(exclusive=True) as db:
            db.all("SELECT 1 AS one")
    assert chained.sessions == 1 and len(heard) == 1


def test_on_postgres_the_lock_s_wait_and_hold_are_the_server_s_own(
    pg_url: str, heard: list[float]
) -> None:
    """The opening read takes 300 ms under the lock, and the client sleeps a second once its
    write has committed: the wait is the server's (the grant, stamped before the read, less the
    message's arrival), so the read is no part of it; the hold is the server's (the write's end
    less the grant), so the read is in it and the second after the commit is not. The client's
    clock would put the read in the wait, and the second in the hold."""
    after_commit: list[bool] = []

    def slow_client(name: str, context: Mapping[str, Any]) -> None:
        if not after_commit:
            after_commit.append(True)
            time.sleep(1.0)

    with AuditStore(pg_url) as store:
        heard.clear()
        with (
            timing_the_lock() as times,
            failpoints.install({"db.commit.after": slow_client}),
            store._db.session(exclusive=True, reads="SELECT pg_sleep(0.3) AS slept") as db,
        ):
            db.commit_with([Insert("settings", ("name", "value"), (("stamped", "1"),))], "")
    assert after_commit and times.sessions == 1
    assert times.wait_ms < 150, times.wait_ms
    assert 290 <= times.held_ms < 900, times.held_ms
    assert heard == [times.held_ms]


def test_on_postgres_a_session_that_waited_for_the_lock_counts_the_wait_not_the_hold(
    pg_url: str, heard: list[float]
) -> None:
    """Another connection holds the chain's lock for 300 ms after the session asks for it: the
    wait is the grant less the arrival, about 300 ms, and the hold runs from the grant, so it
    is short. Swapping the two stamps would read a wait of 0, and a hold counted from the
    arrival would carry the wait (the re-check of F10)."""
    import threading

    with AuditStore(pg_url) as store:
        key = store._db.lock_key  # type: ignore[attr-defined]
        locked, done = threading.Event(), threading.Event()

        def hold() -> None:
            with psycopg.connect(POSTGRES_URL, autocommit=True) as holder:
                holder.execute("SELECT pg_advisory_lock(%s)", (key,))
                locked.set()
                time.sleep(0.3)
                holder.execute("SELECT pg_advisory_unlock(%s)", (key,))
            done.set()

        holder = threading.Thread(target=hold)
        holder.start()
        assert locked.wait(10)
        heard.clear()
        try:
            with (
                timing_the_lock() as times,
                store._db.session(exclusive=True, reads="SELECT 1 AS one") as db,
            ):
                db.commit_with([Insert("settings", ("name", "value"), (("waited", "1"),))], "")
        finally:
            holder.join(10)
    assert db.opened is not None and db.opened.get("granted") is not None  # the server's stamps
    assert done.is_set() and times.sessions == 1
    assert times.wait_ms >= 250, times.wait_ms
    assert 0 < times.held_ms < 250, times.held_ms
    assert heard == [times.held_ms]


@pytest.mark.parametrize("returning", ["", "name"], ids=["no rows", "returning"])
def test_the_write_s_end_is_stamped_once_every_insert_has_run(pg_url: str, returning: str) -> None:
    """A write's inserts other than its last run in the same statement (`_written_with`), and
    the server's time at the write's end is read only once they have: an insert that takes
    300 ms (a trigger that sleeps) is in the hold, with or without rows returned."""
    with AuditStore(pg_url) as store:
        with psycopg.connect(pg_url, autocommit=True) as connection:
            connection.execute("CREATE TABLE slow_sibling (n integer)")
            connection.execute(
                "CREATE FUNCTION slow_sibling() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN PERFORM pg_sleep(0.3); RETURN NEW; END $$"
            )
            connection.execute(
                "CREATE TRIGGER slow_sibling BEFORE INSERT ON slow_sibling "
                "FOR EACH ROW EXECUTE FUNCTION slow_sibling()"
            )
        with (
            timing_the_lock() as times,
            store._db.session(exclusive=True, reads="SELECT 1 AS one") as db,
        ):
            rows = db.commit_with(
                [
                    Insert("slow_sibling", ("n",), ((1,),)),
                    Insert("settings", ("name", "value"), (("ended_after", "1"),)),
                ],
                returning,
            )
    assert times.held_ms >= 290, times.held_ms
    assert rows == ([{"name": "ended_after"}] if returning else [])
