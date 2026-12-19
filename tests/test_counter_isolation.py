# SPDX-License-Identifier: Apache-2.0
"""ADR-0036: unchained writes do not borrow readers.

- **A counter has a pool of its own** (Postgres): a daily budget, a quota, a principal's cap,
  the usage ledger outside a record, a rate bucket, a registry token's day of use
  (`session(counter=True)`, and `atomic`) take a connection of the counters' pool
  (`MENDARI_DB_COUNTERS`, 2), with no lock of the chain's. With every one of them waiting for a
  row another transaction holds, a read, readiness and a hold (the chain) answer at once, before
  the row is let go: straight on the server and through a pooler (PgBouncer, transaction mode).
- **Signing in is not a counter**: sign-in's and a token's rate buckets (one per address) take
  a reader's session, so a lead with no session yet signs in, and holds, while every counter
  waits; every other class's bucket, the caps, the usage ledger and a registry token's use take
  the counters' pool, each caller seen on it.
- **Its wait for a connection is the lock's bound at most** (`Bounds.counter_connect_s`): a
  counter that would wait no longer for its row waits no longer for a connection, and one that
  runs out is `StoreBusy("connection")`, as every other.
- **Nothing else changes:** each cap holds under callers at once, and the counts of one call
  against two limits commit together or not at all, on SQLite and Postgres; a store opened to
  read, or under a refusal, has no counters' pool and writes no counter; the pool closes with
  the store.

The test synchronises on the contention itself: the server's own list of the backends that wait
for the holder (`pg_blocking_pids`), never a sleep.
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from typing import Any

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from mendari.core import clock
from mendari.core.audit import ENGINE_SCHEMA, AuditStore
from mendari.core.audit._usage import Counted
from mendari.core.db import Bounds, PostgresBackend, within
from mendari.errors import MendariError, NotMigrated, ProviderError, StoreBusy, WriterFenced
from mendari.hub.registry import REGISTRY_SCHEMA, RegistryStore
from mendari.providers.base import Metered
from mendari.server import auth as auth_module
from mendari.server.app import create_app
from mendari.server.limits import Limiter, limit_settings
from mendari.standards.fhir_client import GuardedHttp
from tests.conftest import (
    _WORKER_DB_LOCK,
    DASHBOARD,
    POSTGRES_URL,
    TRIAGE_DIR,
    encrypt_mode,
    encrypted_store,
    signed_in,
)
from tests.support.released import contents, downgrade, raise_rule
from tests.support.timing import time_bound
from tests.test_auth import CLIENT, IDP, FakeIdp, sign_in
from tests.test_bounds import ENDED_S, waits_asked
from tests.test_writer_fence import chain_something, opened

POOLER_URL = os.environ.get("MENDARI_TEST_POOLER_URL", "").strip()
# The lock's bound while counters wait for a held row: long enough that every read and the hold
# below end well inside it, on a loaded machine too, so that they are seen to end before it. A
# setting, so a number always (`time_bound` is no bound, inf, under coverage's tracer).
WAITING_S = 15.0
# How long the reads, readiness and the hold may take while the counters wait (an upper bound of
# time, asserted: none under the tracer): under half of that wait, and seconds, since a hold and
# a sign-in commit to disk.
PROMPT_S = time_bound(7.0)
# Readiness's own bound on its read.
READY_S = 3.0
# How long a thread, an event or a barrier is waited for: a number, never `inf`, which their
# waits refuse; generous, since what is asserted is what they did, not how soon.
PATIENCE_S = 30.0
HOST = "https://mendari.test"


def bounded(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    """Set the database's bounds for the stores a test opens next (`MENDARI_DB_<NAME>`)."""
    for name, value in values.items():
        monkeypatch.setenv(f"MENDARI_DB_{name.upper()}", value)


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


@contextmanager
def admin() -> Iterator[psycopg.Connection[Any]]:
    """A connection of the test's own to the server itself, never through a pooler."""
    with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
        yield connection


@pytest.fixture(params=["direct", "pooler"])
def pg(request: pytest.FixtureRequest) -> Iterator[str]:
    """An empty Postgres database to open: a schema straight on the server, or, through the
    pooler, a database of its own (no pooler keeps the startup option a schema needs)."""
    if not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL to run the Postgres backend tests")
    if request.param == "direct":
        schema = f"test_{uuid.uuid4().hex[:12]}"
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
    name = f"counters_{uuid.uuid4().hex[:12]}"
    with admin() as connection:
        # One at a time: two CREATE DATABASE at once can each find the template in use.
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


@contextmanager
def budget_row_held(target: str, provider: str = "llm") -> Iterator[int]:
    """Another writer holds today's row of `provider`'s budget, its transaction open (a
    serverless instance frozen mid-write): the server's id of its backend, for
    `waiting_behind`. The row exists already."""
    with psycopg.connect(target, autocommit=True) as holder:
        holder.execute("BEGIN")
        holder.execute("UPDATE provider_usage SET calls = calls WHERE provider = %s", (provider,))
        row = holder.execute("SELECT pg_backend_pid()").fetchone()
        assert row is not None
        try:
            yield int(row[0])
        finally:
            holder.execute("ROLLBACK")


def waiting_behind(pid: int) -> int:
    """How many backends the server says wait for the one `pid` (a lock it holds)."""
    with admin() as connection:
        row = connection.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))", (pid,)
        ).fetchone()
    assert row is not None
    return int(row[0])


def until_waiting(pid: int, count: int) -> None:
    """Wait until `count` backends wait for `pid`, as the server says (bounded)."""
    ends = time.monotonic() + time_bound(10.0)
    while waiting_behind(pid) < count:
        assert time.monotonic() < ends, f"{waiting_behind(pid)} of {count} counters wait"
        time.sleep(0.02)


# -- every counter's connection waits for a held row: reads, readiness and the chain do not -------


def test_counters_waiting_on_a_held_row_leave_reads_readiness_and_a_hold_free(
    pg: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both counters' connections wait for a budget's row another writer holds (`consume`, as
    a decision's remote call counts itself). Before that row is let go, a read of the same
    counter, readiness and a hold of automation (the chain's lock) all answer, promptly; the
    counters still wait, and once the row is let go each is counted. ADR-0029's design review
    reproduced the opposite: the waiters held every reader."""
    bounded(monkeypatch, lock_wait_s=f"{WAITING_S:g}", pool="2", writers="2", counters="2")
    store = AuditStore(pg)
    try:
        store.consume("llm", daily_limit=None)  # the row exists
        with budget_row_held(pg) as holder:
            waiting = [in_thread(lambda: store.consume("llm", daily_limit=None)) for _ in "ab"]
            until_waiting(holder, 2)
            started = time.monotonic()
            assert store.usage("llm") == 1  # an ordinary read of the same counter
            store.ping(READY_S)  # readiness's read of the mark
            hold = store.hold_automation(
                org="default", agent_id=None, agent_digest=None, reason="held", set_by="t"
            )
            took = time.monotonic() - started
            assert took < PROMPT_S, took
            # Before the row was let go: both counters wait for it still.
            assert waiting_behind(holder) == 2
            assert all(not outcome for _, outcome in waiting)
        for thread, outcome in waiting:
            thread.join(PATIENCE_S)
            assert outcome == [None], outcome
        assert store.usage("llm") == 3
        assert [found["id"] for found in store.holds("default")] == [hold["id"]]
    finally:
        store.close()


def test_a_signed_in_hold_answers_while_every_counter_waits(
    pg: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route a governance lead holds automation with, signed in (the session read, the
    notice, the guard), answers `201` while both of the server's counters' connections wait for
    a held budget row, and so do readiness and the list of holds; the row is let go after."""
    bounded(monkeypatch, lock_wait_s=f"{WAITING_S:g}", pool="2", writers="2", counters="2")
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari")
    encrypt_mode(monkeypatch)
    opened: list[AuditStore] = []
    original = AuditStore.__init__

    def kept(self: AuditStore, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        opened.append(self)

    monkeypatch.setattr(AuditStore, "__init__", kept)
    app = create_app(db_path=pg, agents_paths=[TRIAGE_DIR])
    served = list(opened)  # the server's own stores, before any of the test's
    with TestClient(app, base_url=HOST) as client:
        with encrypted_store(pg) as store:
            governance = signed_in(store, role="governance")
            store.consume("llm", daily_limit=None)  # the row exists
        assert served
        with budget_row_held(pg) as holder:
            counts = [partial(each.consume, "llm", daily_limit=None) for each in served]
            waiting = [in_thread(count) for count in counts * 2]  # both counters of each
            until_waiting(holder, len(waiting))
            started = time.monotonic()
            held = client.post("/api/holds", json={"reason": "a recall"}, headers=governance)
            assert held.status_code == 201, held.text
            assert client.get("/api/health/ready").status_code == 200
            listed = client.get("/api/holds", headers=governance)
            assert [hold["reason"] for hold in listed.json()] == ["a recall"]
            took = time.monotonic() - started
            assert took < PROMPT_S, took
            assert waiting_behind(holder) == len(waiting)
            assert all(not outcome for _, outcome in waiting)
        for thread, outcome in waiting:
            thread.join(PATIENCE_S)
            assert outcome == [None], outcome


def test_a_lead_with_no_session_signs_in_and_holds_while_every_counter_waits(
    pg: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A governance lead with no session yet, rate limits on: `GET /auth/login` (counted against
    the `signin` bucket of the address, a reader's session), the provider's callback, and the
    hold all answer while both of the server's counters' connections wait for a held budget
    row. Were sign-in's bucket a counter's, the login would wait for a counter's connection the
    lock's bound (15 s here), then answer `503`."""
    bounded(monkeypatch, lock_wait_s=f"{WAITING_S:g}", pool="2", writers="2", counters="2")
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", IDP)
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", CLIENT)
    monkeypatch.setenv("MENDARI_OIDC_ROLE_MAP", "leads=governance")
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "on")
    encrypt_mode(monkeypatch)
    idp = FakeIdp()
    transport = httpx.MockTransport(idp)
    monkeypatch.setattr(
        auth_module, "GuardedHttp", lambda **kw: GuardedHttp(transport=transport, **kw)
    )
    opened: list[AuditStore] = []
    original = AuditStore.__init__

    def kept(self: AuditStore, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        opened.append(self)

    monkeypatch.setattr(AuditStore, "__init__", kept)
    app = create_app(db_path=pg, agents_paths=[TRIAGE_DIR])
    served = list(opened)
    with TestClient(app, base_url=HOST, headers=DASHBOARD) as client:
        assert served
        served[0].consume("llm", daily_limit=None)  # the row exists
        with budget_row_held(pg) as holder:
            counts = [partial(each.consume, "llm", daily_limit=None) for each in served]
            waiting = [in_thread(count) for count in counts * 2]  # both counters of each
            until_waiting(holder, len(waiting))
            started = time.monotonic()
            signed = sign_in(client, idp, roles=["leads"], email="lead@example.org")
            assert signed.status_code == 302, signed.text
            held = client.post("/api/holds", json={"reason": "a recall"})
            assert held.status_code == 201, held.text
            took = time.monotonic() - started
            assert took < PROMPT_S, took
            assert waiting_behind(holder) == len(waiting)
            assert all(not outcome for _, outcome in waiting)
        for thread, outcome in waiting:
            thread.join(PATIENCE_S)
            assert outcome == [None], outcome


# -- the counters' own wait for a connection ----------------------------------------------------


def test_a_counter_waits_for_a_connection_the_lock_s_bound_at_most(
    pg: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the one counters' connection taken, the next counter waits the lock's bound (0.5 s
    here), not the connection's (30 s), and is `StoreBusy("connection")`; a read is not held
    back, and the counter is taken again once the connection is free."""
    bounded(monkeypatch, lock_wait_s="0.5", connect_wait_s="30", counters="1")
    store = AuditStore(pg)
    try:
        release, taken = threading.Event(), threading.Event()

        def sits() -> None:
            with store._db.session(exclusive=False, counter=True):
                taken.set()
                release.wait(PATIENCE_S)

        thread, _ = in_thread(sits)
        assert taken.wait(PATIENCE_S)
        started = time.monotonic()
        with waits_asked() as asked, pytest.raises(StoreBusy) as busy:
            store.consume("llm", daily_limit=None)
        took = time.monotonic() - started
        assert busy.value.wait == "connection"
        assert asked.connections == [500]  # one wait, told the lock's bound
        assert 0.4 <= took < ENDED_S, took
        assert store.usage("llm") == 0  # a read: its own pool
        release.set()
        thread.join(PATIENCE_S)
        store.consume("llm", daily_limit=None)
        assert store.usage("llm") == 1
    finally:
        store.close()


def test_the_counters_connection_bound_is_the_lock_s_at_most() -> None:
    """`counter_connect_s`: the lock's bound where it is on and shorter, or the connection's is
    off; else the connection's; off (0) only where both are."""
    assert Bounds().counter_connect_s == 5.0
    assert Bounds(lock_s=40, connect_s=30).counter_connect_s == 30
    assert Bounds(lock_s=5, connect_s=0).counter_connect_s == 5
    assert Bounds(lock_s=0, connect_s=30).counter_connect_s == 30
    assert Bounds(lock_s=0, connect_s=0).counter_connect_s == 0


def test_a_counter_s_wait_for_a_connection_ends_by_its_work_s_instant(
    pg: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`within`: a counter's wait for a connection ends by its work's instant too, sooner than
    its own bound (here: 0.3 s of a 5 s bound), as every wait does."""
    bounded(monkeypatch, lock_wait_s="5", counters="1")
    store = AuditStore(pg)
    try:
        release, taken = threading.Event(), threading.Event()

        def sits() -> None:
            with store._db.session(exclusive=False, counter=True):
                taken.set()
                release.wait(PATIENCE_S)

        thread, _ = in_thread(sits)
        assert taken.wait(PATIENCE_S)
        with (
            waits_asked() as asked,
            within(time.monotonic() + 0.3),
            pytest.raises(StoreBusy) as busy,
        ):
            store.consume("llm", daily_limit=None)
        assert busy.value.wait == "connection"
        (told_ms,) = asked.connections  # one wait, told what is left of the instant
        assert 0 < told_ms <= 300
        release.set()
        thread.join(PATIENCE_S)
    finally:
        store.close()


def test_a_counter_s_session_has_its_bounds_and_no_lock_of_the_chain_s(
    pg: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its transaction begins with the deployment's bounds, as a reader's does, and holds no
    advisory lock: the chain's is free while it is open."""
    bounded(monkeypatch, lock_wait_s="0.7", statement_s="9", idle_s="4")
    store = AuditStore(pg)
    try:
        with store._db.session(exclusive=False, counter=True) as db:
            shown = {
                name: str(next(iter(db.one(f"SHOW {name}").values())))
                for name in (
                    "lock_timeout",
                    "statement_timeout",
                    "idle_in_transaction_session_timeout",
                )
            }
            locks = db.one(
                "SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' "
                "AND pid = pg_backend_pid()"
            )
            # The chain is free meanwhile: a hold is taken and kept.
            hold = store.hold_automation(
                org="default", agent_id=None, agent_digest=None, reason="free", set_by="t"
            )
        assert shown == {
            "lock_timeout": "700ms",
            "statement_timeout": "9s",
            "idle_in_transaction_session_timeout": "4s",
        }
        assert locks == {"n": 0}
        assert hold["reason"] == "free"
    finally:
        store.close()


# -- caps, and counts kept together --------------------------------------------------------------


def test_each_cap_holds_under_callers_at_once(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twelve callers at once against a quota of five, a principal's cap of five and a budget of
    five: five of each are counted, the rest refused, and the counts stop at five."""
    bounded(monkeypatch, lock_wait_s="20")
    store = AuditStore(db_target)
    try:
        gate = threading.Barrier(12)

        def at_once(work: Callable[[], Any]) -> list[Any]:
            def run() -> Any:
                gate.wait(PATIENCE_S)
                return work()

            threads = [in_thread(run) for _ in range(12)]
            for thread, _ in threads:
                thread.join(PATIENCE_S)
            return [outcome[0] for _, outcome in threads]

        org = at_once(lambda: store.consume_org("default", "decisions", daily_limit=5))
        assert sorted(found for found in org if found is not None) == [1, 2, 3, 4, 5]
        principal = at_once(lambda: store.consume_principal("p", daily_limit=5))
        assert sorted(found for found in principal if found is not None) == [1, 2, 3, 4, 5]
        budget = at_once(lambda: store.consume("llm", daily_limit=5))
        assert budget.count(None) == 5
        assert all(
            isinstance(found, ProviderError) and found.code == "budget_exhausted"
            for found in budget
            if found is not None
        )
        assert store.org_usage("default") == {"decisions": 5}
        assert store.principal_usage("p") == 5
        assert store.usage("llm") == 5
    finally:
        store.close()


def test_one_call_s_two_counts_commit_together_or_not_at_all(db_target: str) -> None:
    """`consume_call` counts a call against its organization's quota and the deployment's
    budget in one transaction (`atomic`, a counter's): where the budget refuses it, the quota's
    count is undone with it; given back, both go back together."""
    store = AuditStore(db_target)
    try:
        assert store.consume_call("llm", budget=True, daily_limit=1, quota=("o", "llm", 5)) == 1
        with pytest.raises(ProviderError) as refused:
            store.consume_call("llm", budget=True, daily_limit=1, quota=("o", "llm", 5))
        assert refused.value.code == "budget_exhausted"
        assert store.org_usage("o") == {"llm": 1}  # the second count was undone
        assert store.usage("llm") == 1
        store.give_back_call(Counted(clock.today().isoformat(), "llm", ("o", "llm")))
        assert (store.org_usage("o"), store.usage("llm")) == ({"llm": 0}, 0)
    finally:
        store.close()


def test_a_sqlite_counter_s_session_keeps_its_semantics(tmp_path: Any) -> None:
    """SQLite: a counter's plain session still commits each write as it runs (what ran before
    a failure is kept), and `atomic` is still one transaction (nothing of it is kept)."""
    store = AuditStore(str(tmp_path / "audit.db"))
    try:
        with pytest.raises(RuntimeError), store._db.session(exclusive=False, counter=True) as db:
            db.all("INSERT INTO settings (name, value) VALUES ('plain', 'x')")
            raise RuntimeError("after the write")
        with pytest.raises(RuntimeError), store._db.atomic() as db:
            db.all("INSERT INTO settings (name, value) VALUES ('atomic', 'x')")
            raise RuntimeError("after the write")
        with store._db.session(exclusive=False) as db:
            names = {row["name"] for row in db.all("SELECT name FROM settings")}
        assert "plain" in names and "atomic" not in names
        with (
            pytest.raises(ValueError, match="never an exclusive one"),
            store._db.session(exclusive=True, counter=True),
        ):
            pass
    finally:
        store.close()


# -- a store that writes nothing; the pool closes with the store --------------------------------


def test_a_store_opened_to_read_has_no_counters_and_writes_none(pg: str) -> None:
    """Opened read-only: no counters' pool (nor writers'), and a counter's write is refused by
    the server (its session is a reader's, READ ONLY), leaving nothing."""
    AuditStore(pg).close()  # the schema
    store = AuditStore(pg, read_only=True)
    try:
        assert isinstance(store._db, PostgresBackend)
        assert store._db._counters is None and store._db._writers is None
        assert store._db._unchained is None
        with pytest.raises(MendariError, match="read-only"), store._db.unchained():
            pass
        before = contents(pg)
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            store.consume("llm", daily_limit=None)
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            store.rate_take("bucket", 1000, 1000, 1)
        assert contents(pg) == before
    finally:
        store.close()


def test_a_store_not_migrated_has_no_counters_and_writes_none(pg: str) -> None:
    """An older store opened without being told to migrate (`NotMigrated`): no counters' pool,
    and every counter is refused with that refusal, leaving nothing."""
    AuditStore(pg).close()
    downgrade(pg, "engine", to=2)
    store = AuditStore(pg)
    try:
        assert isinstance(store._db, PostgresBackend)
        assert isinstance(store._db.refusal, NotMigrated)
        assert store._db._counters is None and store._db._unchained is None
        with pytest.raises(NotMigrated), store._db.unchained():
            pass
        before = contents(pg)
        for counted in (
            lambda: store.consume("llm", daily_limit=None),
            lambda: store.consume_org("default", "decisions", daily_limit=5),
            lambda: store.rate_take("bucket", 1000, 1000, 1),
        ):
            with pytest.raises(NotMigrated):
                counted()
        assert contents(pg) == before
    finally:
        store.close()


@pytest.mark.parametrize("kind", ["engine", "registry"])
def test_a_store_fenced_under_it_counts_nothing_more(kind: str, db_target: str) -> None:
    """Fenced while it runs (a newer release's migration): every counter is refused with
    `WriterFenced` on its pool, and nothing is written."""
    store = opened(kind, db_target)
    try:
        chain_something(kind, store)
        baseline = ENGINE_SCHEMA if kind == "engine" else REGISTRY_SCHEMA
        raise_rule(db_target, kind, baseline.version + 1)
        with pytest.raises(WriterFenced):
            chain_something(kind, store)
        before = contents(db_target)
        with pytest.raises(WriterFenced):
            store.rate_take("bucket", 1000, 1000, 1)
        if isinstance(store, AuditStore):
            with pytest.raises(WriterFenced):
                store.consume("llm", daily_limit=None)
            with pytest.raises(WriterFenced):
                store.consume_principal("p", daily_limit=5)
        else:
            assert isinstance(store, RegistryStore)
        assert contents(db_target) == before
    finally:
        store.close()


def test_the_counters_pool_closes_with_the_store(pg: str) -> None:
    """Each pool, the counters' and the unchained one's with the others, is closed when its
    store is."""
    store = AuditStore(pg)
    store.consume("llm", daily_limit=None)
    assert isinstance(store._db, PostgresBackend)
    with store._db.unchained() as db:
        db.all("SELECT 1 AS one")
    pools = (store._db._readers, store._db._writers, store._db._counters, store._db._unchained)
    assert all(pool is not None and not pool.closed for pool in pools)
    store.close()
    assert all(pool is not None and pool.closed for pool in pools)


def test_a_counter_s_session_takes_a_counters_connection(
    pg: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Which pool each kind of session takes: a counter's (and `atomic`) the counters', a plain
    one a reader's, an exclusive one a writer's; and each caller the ADR moved, by its own
    call: the caps, the usage ledger, the rate buckets and the registry's token use take the
    counters'; sign-in's and a token's buckets a reader's."""
    bounded(monkeypatch, pool="2", writers="2", counters="2")
    store = AuditStore(pg)
    registry = RegistryStore(pg)
    try:
        for backend in (store._db, registry._db):
            assert isinstance(backend, PostgresBackend)
            assert backend._counters is not None and backend._counters.max_size == 2
            assert backend._counters.name.endswith("-counters")

        def taken(backend: Any, opened: Callable[[], Any]) -> str:
            pools = {"readers": backend._readers, "writers": backend._writers}
            pools["counters"] = backend._counters
            pools["unchained"] = backend._unchained
            before = {name: pool.get_stats().get("requests_num", 0) for name, pool in pools.items()}
            with opened():
                pass
            after = {name: pool.get_stats().get("requests_num", 0) for name, pool in pools.items()}
            (moved,) = [name for name in pools if after[name] != before[name]]
            return moved

        db = store._db
        assert taken(db, lambda: db.session(exclusive=False, counter=True)) == "counters"
        assert taken(db, db.atomic) == "counters"
        assert taken(db, lambda: db.session(exclusive=False)) == "readers"
        assert taken(db, lambda: db.session(exclusive=True)) == "writers"
        assert taken(db, db.snapshot) == "readers"
        # ADR-0038: its own pool, which holds no connection until one is used.
        assert isinstance(db, PostgresBackend)
        assert db._unchained is not None and db._unchained.min_size == 0
        assert db._unchained.name.endswith("-unchained")
        assert taken(db, db.unchained) == "unchained"

        @contextmanager
        def calling(work: Callable[[], Any]) -> Iterator[None]:
            work()
            yield

        def by(backend: Any, work: Callable[[], Any]) -> str:
            return taken(backend, lambda: calling(work))

        counters = {
            "consume_call": lambda: store.consume_call(
                "llm", budget=True, daily_limit=None, quota=("o", "llm", 5)
            ),
            "give_back_call": lambda: store.give_back_call(
                Counted(clock.today().isoformat(), "llm", ("o", "llm"))
            ),
            "consume_org": lambda: store.consume_org("o", "decisions", daily_limit=5),
            "consume_principal": lambda: store.consume_principal("p", daily_limit=5),
            "add_usage": lambda: store.add_usage("decision", {"llm": Metered(calls=1)}),
            "rate_take": lambda: store.rate_take("decide|key:k", 100, 1000, 1),
            "rate_purge": lambda: store.rate_purge(1, 100),
        }
        for name, work in counters.items():
            assert by(db, work) == "counters", name
        assert by(db, lambda: store.rate_take("signin|ip:a", 100, 1000, 1, counter=False)) == (
            "readers"
        )
        assert by(db, lambda: store.rate_purge(1, 100, counter=False)) == "readers"
        limiter = Limiter(store, limit_settings(sign_in=True))
        for kind in ("decide", "evaluate", "export", "label", "store"):
            assert by(db, partial(limiter.hit, kind, "p")) == "counters", kind
        for kind in ("signin", "token", "token_failures"):
            assert by(db, partial(limiter.hit, kind, "ip:a")) == "readers", kind
        hub = registry._db
        assert by(hub, lambda: registry.rate_take("decide|key:k", 100, 1000, 1)) == "counters"
        assert by(hub, lambda: registry.token_used("t1")) == "counters"
    finally:
        registry.close()
        store.close()
