# SPDX-License-Identifier: Apache-2.0
"""What a request costs the database, held to a baseline (`tests/baselines/round_trips.json`).

Each scenario is one request through the HTTP route on the bundled demo agent, on Postgres, as
a deployment runs it: the settings the suite turns off for its own speed (rate limits, the
notice's acknowledgement) are the deployment's defaults here. Open mode runs PHI mode `off` and
`encrypt`; a signed-in server runs `encrypt` only, since sign-in refuses `off` at startup
(`core/phi.py`, `require_protection`). Signed in, a decision and an action are a service key's,
a review a reviewer's and a hold a governance lead's, each a person with a session.

For each scenario the baseline holds four figures, and the test holds the request to each one
exactly:

- `round_trips`: every round trip of the request, a `BEGIN`, a `COMMIT` and the pool's check of
  a connection included (`tests/support/round_trips.py` says how one is counted);
- `sessions`: the sessions it opened, each a connection taken from the pool;
- `exclusive_sessions`: those that took the chain's lock;
- `statements_under_lock`: the statements those ran between taking the lock and the commit.
  The lock is held one round trip longer than that, for the commit, but where a statement goes
  with `COMMIT` in one pipeline (a decision's record, ADR-0033): one round trip for both.

Two scenarios decide through a metered provider (`tests/support/metered.py`: the live agent
service reporting each call's tokens and price), so that the usage ledger's writers are in the
figures: `METERED`, whose record writes its priced usage row in its one statement, and
`UNRECORDED`, whose record the store refuses as busy (`AuditStore.record` raises `StoreBusy`, and
is tried once), so that what it used is written in a session of its own
(`AuditStore.add_usage`, ADR-0029) and the route answers `503`. Each also checks that the ledger
holds every one of its calls, priced. The refused record itself sends nothing in that scenario:
its figures are the decision's other sessions and the usage's.

`log.integrate` is no request: one turn of the log's integrator (ADR-0039) over a decision's
events, as every turn with something to do is.
`log.receipt` is a reader's request for a decision's full receipt, once a turn signed a head
over it. `decide.prefer_wait` is a decision asked with `Prefer: wait=5` where this process signs:
the decision's round trips and its wait's reads of the receipt, one before the head and one after.
The head is signed by a turn the test steps while the request waits (the runner's thread is held
idle, so no batch races the count), and that turn's sessions are counted apart: they are
`log.integrate`'s.

A figure that rose fails with its name: a round trip was added. A figure that fell fails too,
and says what to write in the baseline, so that a gain is kept. A later change that means to
lower a figure edits the baseline and nothing here. The counts are a warm server's: the least
of a few requests in a row, so that the look-ups a server repeats every few seconds (automation
holds, an agent's connection) are not in them.

The same baseline holds through a pooler: with `MENDARI_TEST_POOLER_URL` (PgBouncer in
transaction mode, in front of the server `MENDARI_TEST_DATABASE_URL` names) every scenario runs
there too. The suite gives each test a schema through a startup option (`tests/conftest.py`),
which no pooler can be trusted with: one refuses it, and PgBouncer 1.26 takes it and, on
Postgres 16, then runs a client's statements with whatever `search_path` another client left
on the connection (24 clients at once: 19 statements in 20, with `search_path` in its
`track_extra_parameters` or not). Postgres 18 reports `search_path` to its clients, and there
PgBouncer 1.26 keeps each client's (none of 4,800). So through the pooler each test has a
database of its own.

Skipped without `MENDARI_TEST_DATABASE_URL`, but for the checks of the baseline file itself. To
write the baseline from a run, in one process (with the database's URL set as well):

    MENDARI_ROUND_TRIPS=update uv run pytest tests/test_round_trips.py -n0
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from mendari.core import decision as decision_module
from mendari.core.audit import AuditStore
from mendari.core.db import Insert
from mendari.core.log.integrator import Integrator, Turn
from mendari.core.log.runner import LogRunner
from mendari.errors import StoreBusy
from mendari.providers.agent import AgentProvider
from mendari.server.app import create_app
from tests.conftest import (
    _WORKER_DB_LOCK,
    DEMO_AGENT_DIR,
    POSTGRES_URL,
    ROOT,
    encrypt_mode,
    encrypted_store,
    signed_in,
)
from tests.support import round_trips
from tests.support.delay_proxy import proxy
from tests.support.metered import ledger_counts, metered
from tests.support.round_trips import (
    EXCLUSIVE,
    OPEN,
    SHARED,
    SNAPSHOT,
    Measured,
    RoundTrips,
    SessionTrips,
)

BASELINE = ROOT / "tests" / "baselines" / "round_trips.json"
FORMAT = "mendari-round-trips/1"
FIGURES = ("round_trips", "sessions", "exclusive_sessions", "statements_under_lock")
# A pooler in front of the test server (PgBouncer, transaction mode), any database name passed on.
POOLER_URL = os.environ.get("MENDARI_TEST_POOLER_URL", "").strip()
UPDATE = os.environ.get("MENDARI_ROUND_TRIPS", "").strip() == "update"

AGENT = "mendari/portal-message-agent"
DECIDE = f"/api/agents/{AGENT}/decide"
HOST = "https://mendari.test"
# Requests made before any is counted (the pool's connections, what a server reads once), and
# the requests counted, of which the least is the warm server's.
WARM, TAKEN = 2, 3
# The demo agent's own synthetic examples (`data/examples.jsonl`): a routine refill, which its
# canned agent automates in open mode, and a question for the front desk, which waits for a
# person with a text and two actions held.
ROUTINE, FOR_A_PERSON = "ex-01", "ex-07"
# What a live agent service answers for the routine refill, as the agent's canned fixture
# does: on a signed-in server canned answers never automate, a live service's do.
LIVE_URL = "https://agent.test/v1/decide"
LIVE_ANSWER: dict[str, Any] = {
    "model": "live-portal-agent",
    "service_version": "0.1.0",
    "answers": {
        "request": {"value": "refill", "confidence": 0.96},
        "urgent_symptoms": {"value": "no", "confidence": 0.98},
    },
    "actions": [{"name": "assign_queue", "arguments": {"queue": "refill"}}],
    "outputs": {"acknowledgement": "Thank you for your message. We have received it."},
}


def example(example_id: str) -> dict[str, Any]:
    lines = (DEMO_AGENT_DIR / "data" / "examples.jsonl").read_text(encoding="utf-8").splitlines()
    found = next(case for case in map(json.loads, lines) if case["id"] == example_id)
    return dict(found["input"])


# -- the database, straight or through a pooler ------------------------------------------------


@contextmanager
def admin() -> Iterator[psycopg.Connection[Any]]:
    """A connection of the test's own to the server itself, never through a pooler."""
    with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
        yield connection


@pytest.fixture
def schema_url() -> Iterator[str]:
    """An empty schema straight on the server, as `db_target` gives its Postgres tests."""
    if not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL: round trips are counted on Postgres")
    schema = f"test_{uuid.uuid4().hex[:12]}"
    with admin() as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
    separator = "&" if "?" in POSTGRES_URL else "?"
    try:
        yield f"{POSTGRES_URL}{separator}options=-csearch_path%3D{schema}"
    finally:
        with admin() as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture(params=["direct", "pooler"])
def target(request: pytest.FixtureRequest) -> Iterator[str]:
    """An empty database to serve from: a schema straight on the server, or, through the
    pooler, a database of its own (no pooler keeps the startup option a schema needs: above)."""
    if request.param == "direct":
        yield request.getfixturevalue("schema_url")
        return
    if not (POSTGRES_URL and POOLER_URL):
        pytest.skip("set MENDARI_TEST_POOLER_URL to run through a pooler (PgBouncer)")
    name = f"round_trips_{uuid.uuid4().hex[:12]}"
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


@pytest.fixture
def trips() -> Iterator[RoundTrips]:
    counter = round_trips.install()
    try:
        yield counter
    finally:
        round_trips.uninstall()


# -- the counter itself ---------------------------------------------------------------------


def test_a_session_is_counted_in_its_three_parts(schema_url: str, trips: RoundTrips) -> None:
    """The pool's check and the one statement that begins the transaction with its bounds (and
    takes the lock, or sets the snapshot: ADR-0029) before the statements, `COMMIT` after them,
    and each named by the function that opened it."""
    here = f"{__name__}:test_a_session_is_counted_in_its_three_parts"
    with trips.measure() as opened, AuditStore(schema_url):
        pass
    made = opened.sessions[0]
    # A store's open: one round trip that begins, takes the lock, sets its bounds and reads the
    # mark and the catalog (a pipeline: its statements are each its opening's, all but one sent
    # with another; the mark's read finds no table in a new database and fails nothing), then
    # its schema under the lock, then COMMIT.
    opening_trips = made.opening - (made.shared - made.held_shared)
    assert (made.kind, made.exclusive, opening_trips, made.closing) == (OPEN, True, 1, 1)
    assert made.statements > 0 and made.site.startswith("mendari.")
    # The counter is shared with the lock ratchet when it runs (tests/lock_ratchet.py), so a
    # site's figure is the most any test of this worker ran there: a migrating open runs more
    # than this fresh one, and may have come first.
    # A new database's open makes its schema: its key says so (`[open: schema]`).
    assert made.key == made.site + " [open: schema]" and trips.sites[made.key] >= made.statements
    assert opened.outside == 0 and opened.connections >= 1
    assert opened.round_trips == sum(session.round_trips for session in opened.sessions)
    with AuditStore(schema_url) as store:
        backend = store._db
        with trips.measure() as measured:
            with backend.session(exclusive=True) as db:
                db.all("SELECT 1")
                db.all("SELECT 2")
            with backend.session(exclusive=False) as db:
                db.all("SELECT 3")
            with backend.snapshot() as db:
                db.all("SELECT 4")
                db.all("SELECT 5")
                db.all("SELECT 6")
            with pytest.raises(ZeroDivisionError), backend.session(exclusive=True) as db:
                db.all("SELECT 7")
                raise ZeroDivisionError
    taken = [(s.kind, s.opening, s.statements, s.closing) for s in measured.sessions]
    assert taken == [
        (EXCLUSIVE, 2, 2, 1),  # the check, BEGIN with the lock; two statements; COMMIT
        (SHARED, 2, 1, 1),  # the check, BEGIN; one statement; COMMIT
        (SNAPSHOT, 2, 3, 1),  # the check, BEGIN at its level; three; COMMIT
        (EXCLUSIVE, 2, 1, 1),  # and a session that failed: its statement, then ROLLBACK
    ]
    assert {session.site for session in measured.sessions} == {here}
    assert measured.under_lock == [2, 1] and measured.round_trips == 5 + 4 + 6 + 4
    assert trips.sites[here] == 2  # the most one exclusive session of this function ran
    assert all(s.held_s > 0 and s.lock_wait_s > 0 for s in measured.exclusive)


def test_the_open_connections_are_told_by_their_process_numbers(
    schema_url: str, trips: RoundTrips
) -> None:
    """`backends` names each connection open now by the number the handshake gave it, asking the
    server nothing: straight to Postgres, the process that serves it."""
    before = set(trips.backends())
    with psycopg.connect(schema_url) as connection:
        row = connection.execute("SELECT pg_backend_pid()").fetchone()
        sent = trips.round_trips
        assert row is not None and set(trips.backends()) - before == {row[0]}
        assert trips.round_trips == sent
    assert row[0] not in trips.backends()


def test_a_session_inside_another_is_counted_apart(schema_url: str, trips: RoundTrips) -> None:
    """A statement belongs to the session whose connection carried it, also while another
    session of the same thread is open."""
    with AuditStore(schema_url) as store:
        backend = store._db
        with trips.measure() as measured, backend.session(exclusive=True) as outer:
            outer.all("SELECT 1")
            with backend.session(exclusive=False) as inner:
                inner.all("SELECT 2")
                outer.all("SELECT 3")
            outer.all("SELECT 4")
    inside, outside = measured.sessions  # in the order they ended
    assert (inside.kind, inside.opening, inside.statements, inside.closing) == (SHARED, 2, 1, 1)
    assert (outside.kind, outside.statements) == (EXCLUSIVE, 3)
    assert measured.round_trips == inside.round_trips + outside.round_trips


def test_a_pipeline_is_one_round_trip(schema_url: str, trips: RoundTrips) -> None:
    """A write sent with its `COMMIT` in one pipeline (`Session.commit_with`, ADR-0033) is one
    round trip: its statement and `COMMIT` ride in it together, so the lock is held for that
    one, and the read that goes with the lock adds none."""
    with AuditStore(schema_url) as store:
        backend = store._db
        with (
            trips.measure() as measured,
            backend.session(exclusive=True, reads="SELECT 1 AS one") as db,
        ):
            assert db.opened is not None and db.opened["one"] == 1
            written = Insert("settings", ("name", "value"), (("pipelined", "1"),))
            db.commit_with([written], "")
    (session,) = measured.sessions
    # The check and BEGIN with the lock and the read; the write; COMMIT, in the write's trip.
    assert (session.opening, session.statements, session.closing) == (2, 1, 1)
    assert (session.shared, session.round_trips, session.held_trips) == (1, 3, 1)
    assert measured.round_trips == 3 and measured.under_lock == [1]
    assert session.held_s > 0 and session.released >= session.lock_answered > 0


def test_layout_connection_is_specific_and_released_after_an_error(
    schema_url: str, trips: RoundTrips
) -> None:
    """One fixture connection, an unrelated opening read and a failed fixture on one thread."""
    with (
        psycopg.connect(schema_url, autocommit=True) as fixture,
        psycopg.connect(schema_url, autocommit=True) as other,
        trips.measure() as measured,
    ):
        waiting = trips._ask(EXCLUSIVE, exclusive=True)
        try:
            with (
                pytest.raises(RuntimeError, match="requires its own connection"),
                round_trips.layout_connection(fixture),
            ):
                assert fixture.execute("SELECT 1").fetchone() == (1,)
                with fixture.pipeline():
                    queued = fixture.execute("SELECT 2")
                assert queued.fetchone() == (2,)
                assert other.execute("SELECT 3").fetchone() == (3,)
                assert waiting.opening_rows == 1
                with round_trips.layout_connection(fixture):
                    pytest.fail("a second owner cannot claim the same fixture connection")
            assert fixture.execute("SELECT 4").fetchone() == (4,)
        finally:
            trips._done(waiting)
    assert (waiting.opening, waiting.opening_rows) == (2, 2)
    assert (measured.round_trips, measured.outside) == (4, 2)


def test_a_connection_handed_on_is_counted_for_the_thread_that_took_it() -> None:
    """The pool hands a connection back out the moment it is returned, before the session that
    returned it has ended: another thread's check of it belongs to that thread's session.
    Played here step by step on one connection, with no database."""
    counter, connection = RoundTrips(), object()
    returned, checked = threading.Event(), threading.Event()
    sessions: dict[str, SessionTrips] = {}

    def first() -> None:
        session = sessions["first"] = counter._ask(EXCLUSIVE, exclusive=True)
        for _ in range(3):  # the pool's check, BEGIN, the lock
            counter._trip(connection, 0.0, 0.0)
        counter._enter(session, connection)
        counter._trip(connection, 0.0, 0.0)  # its one statement
        counter._leave(session)
        counter._trip(connection, 0.0, 0.0)  # COMMIT: the connection goes back to the pool
        returned.set()
        assert checked.wait(5)
        counter._done(session)  # only now does its session end

    def second() -> None:
        assert returned.wait(5)
        session = sessions["second"] = counter._ask(SHARED, exclusive=False)
        counter._trip(connection, 0.0, 0.0)  # the pool's check of the same connection
        checked.set()
        counter._trip(connection, 0.0, 0.0)  # BEGIN
        counter._enter(session, connection)
        counter._trip(connection, 0.0, 0.0)
        counter._leave(session)
        counter._trip(connection, 0.0, 0.0)
        counter._done(session)

    threads = [threading.Thread(target=run) for run in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    shapes = {name: (s.opening, s.statements, s.closing) for name, s in sessions.items()}
    assert shapes == {"first": (3, 1, 1), "second": (2, 1, 1)}
    assert (counter.round_trips, counter.outside) == (9, 0)


def test_the_count_is_what_the_wire_carries(
    schema_url: str, trips: RoundTrips, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A proxy between psycopg and Postgres sees as many client turns that ask for something
    as the counter counts round trips, request by request and over a server's whole life; and
    as many connections."""
    parts = urlsplit(POSTGRES_URL)
    with proxy((parts.hostname or "127.0.0.1", parts.port or 5432)) as wire:
        through = schema_url.replace(
            f"@{parts.netloc.rpartition('@')[2]}", f"@127.0.0.1:{wire.port}"
        )
        through += "&sslmode=disable"  # the proxy reads the first byte of each turn
        scenario = Scenario("decide", sign_in=True, phi="encrypt", outcome="HUMAN_REVIEW")
        with trips.measure() as life, served(through, monkeypatch, scenario) as server:
            for _ in range(WARM):
                server.decide(example(FOR_A_PERSON))
            for case in (ROUTINE, FOR_A_PERSON, ROUTINE):
                before = wire.counts()
                with trips.measure() as measured:
                    server.decide(example(case))
                after = wire.counts()
                assert measured.round_trips == after.round_trips - before.round_trips
                # Three two-turn lookups, a counter and a recording session.
                # Additional turns on cache refresh must still match the proxy.
                assert len(measured.sessions) >= 5 and measured.round_trips >= 13
                assert measured.outside == 0
        seen = wire.counts()
    assert life.round_trips == seen.round_trips
    assert life.connections == seen.connections > 0
    # Every turn is a request, a part of a connection's handshake or its goodbye.
    assert seen.turns == seen.round_trips + seen.handshake + seen.terminates
    assert seen.handshake >= seen.connections


# -- a deployment, and one request of each kind ---------------------------------------------


@dataclass(frozen=True)
class Scenario:
    work: str  # decide, decide-after, decide-keyed, decide-replay, review, action, start,
    # receipt, hold(-keyed), or health
    sign_in: bool
    phi: str  # off or encrypt
    outcome: str = ""  # a decision's: AUTO, HUMAN_REVIEW, BLOCK or CAPPED

    @property
    def name(self) -> str:
        parts = [self.work, "signed-in" if self.sign_in else "open", self.phi, self.outcome]
        return "/".join(part for part in parts if part)


SCENARIOS = [
    Scenario("decide", sign_in=False, phi="off", outcome="AUTO"),
    Scenario("decide", sign_in=False, phi="off", outcome="HUMAN_REVIEW"),
    Scenario("decide", sign_in=False, phi="encrypt", outcome="AUTO"),
    Scenario("decide", sign_in=False, phi="encrypt", outcome="HUMAN_REVIEW"),
    Scenario("decide", sign_in=True, phi="encrypt", outcome="AUTO"),
    Scenario("decide", sign_in=True, phi="encrypt", outcome="HUMAN_REVIEW"),
    Scenario("decide", sign_in=True, phi="encrypt", outcome="BLOCK"),
    Scenario("decide", sign_in=True, phi="encrypt", outcome="METERED"),
    Scenario("decide", sign_in=True, phi="encrypt", outcome="UNRECORDED"),
    Scenario("decide-after", sign_in=False, phi="off", outcome="AUTO"),
    Scenario("decide-after", sign_in=False, phi="off", outcome="HUMAN_REVIEW"),
    Scenario("decide-after", sign_in=True, phi="encrypt", outcome="HUMAN_REVIEW"),
    Scenario("decide-after", sign_in=False, phi="off", outcome="CAPPED"),
    Scenario("review", sign_in=False, phi="off"),
    Scenario("review", sign_in=True, phi="encrypt"),
    Scenario("action", sign_in=False, phi="off"),
    Scenario("action", sign_in=True, phi="encrypt"),
    Scenario("hold", sign_in=False, phi="off"),
    Scenario("hold", sign_in=True, phi="encrypt"),
    # Idempotency keys (ADR-0037): a keyed decision (its reservation on the counters' pool, its
    # key committed by the record's guard), its replay, and a keyed hold (its key reserved in
    # its one chained write).
    Scenario("decide-keyed", sign_in=False, phi="off", outcome="AUTO"),
    Scenario("decide-keyed", sign_in=True, phi="encrypt", outcome="AUTO"),
    Scenario("decide-replay", sign_in=False, phi="off", outcome="AUTO"),
    Scenario("hold-keyed", sign_in=False, phi="off"),
    # An online action's start and its receipt (ADR-0037, section 5): each one chained write,
    # its key drawn inside it.
    Scenario("start", sign_in=False, phi="off"),
    Scenario("start", sign_in=True, phi="encrypt"),
    Scenario("receipt", sign_in=False, phi="off"),
    Scenario("receipt", sign_in=True, phi="encrypt"),
    Scenario("health", sign_in=False, phi="off"),
    Scenario("health", sign_in=True, phi="encrypt"),
]

INTEGRATE = "log.integrate"
LOG_RECEIPT = "log.receipt"
PREFER_WAIT = "decide.prefer_wait"
NAMES = [*(scenario.name for scenario in SCENARIOS), INTEGRATE, LOG_RECEIPT, PREFER_WAIT]

# Linked decisions compared with the unlinked decision of the same shape (ADR-0030).
COMPARED = {
    "decide-after/open/off/AUTO": "decide/open/off/AUTO",
    "decide-after/open/off/HUMAN_REVIEW": "decide/open/off/HUMAN_REVIEW",
    "decide-after/signed-in/encrypt/HUMAN_REVIEW": "decide/signed-in/encrypt/HUMAN_REVIEW",
}


@dataclass
class Served:
    """A server and who asks it: a service key, a reviewer and a governance lead when sign-in
    is on, nobody in open mode."""

    client: TestClient
    key: dict[str, str]
    reviewer: dict[str, str]
    governance: dict[str, str]

    def decide(self, case: dict[str, Any]) -> dict[str, Any]:
        answer = self.client.post(DECIDE, json=case, headers=self.key)
        assert answer.status_code == 200, answer.text
        return dict(answer.json())


def live_agent(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any] = LIVE_ANSWER) -> None:
    """A live agent service at `MENDARI_AGENT_URL`, answered here in place of the network."""
    monkeypatch.setenv("MENDARI_AGENT_URL", LIVE_URL)
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=answer))
    )
    original = AgentProvider.__init__

    def init(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = client
        original(self, *args, **kwargs)

    monkeypatch.setattr(AgentProvider, "__init__", init)


# The scenarios that decide through the metered provider.
PAID = ("METERED", "UNRECORDED")


def unrecorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every decision's record refused as busy, and tried once: what it used is then written in a
    session of its own (`AuditStore.add_usage`) and the route answers `503`."""

    def refused(self: AuditStore, *args: Any, **kwargs: Any) -> Any:
        raise StoreBusy("lock")

    monkeypatch.setattr(AuditStore, "record", refused)
    monkeypatch.setattr(decision_module, "retried", lambda work, **_: work())


@contextmanager
def served(target: str, monkeypatch: pytest.MonkeyPatch, scenario: Scenario) -> Iterator[Served]:
    """The demo agent served from `target` with a deployment's own defaults: the suite's
    shortcuts (no rate limits, no acknowledgement of the notice) are taken away."""
    monkeypatch.delenv("MENDARI_RATE_LIMITS", raising=False)
    monkeypatch.delenv("MENDARI_NOTICE_ACKNOWLEDGEMENT", raising=False)
    if scenario.phi == "encrypt":
        encrypt_mode(monkeypatch)
    if scenario.sign_in:
        monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
        monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari")
        if scenario.outcome in PAID:
            live_agent(monkeypatch, metered(LIVE_ANSWER))
        elif scenario.outcome == "AUTO" or scenario.work == "action":
            live_agent(monkeypatch)
    if scenario.outcome == "UNRECORDED":
        unrecorded(monkeypatch)
    app = create_app(db_path=target, agents_paths=[ROOT / "agents"])
    with TestClient(app, base_url=HOST) as client:
        key: dict[str, str] = {}
        reviewer: dict[str, str] = {}
        governance: dict[str, str] = {}
        if scenario.sign_in:
            with encrypted_store(target) as store:
                made = store.create_api_key(
                    name="ehr", role="service", org="default", created_by="tests"
                )
                key = {"authorization": f"Bearer {made['key']}"}
                reviewer = signed_in(store, role="reviewer")
                governance = signed_in(store, role="governance")
            # Once, before a person decides or reviews (a governance lead does neither).
            assert client.post("/api/notice/acknowledge", headers=reviewer).status_code == 200
        yield Served(client, key, reviewer, governance)


Call = Callable[[], Any]  # the route's answer, as the test client gives it


def requests_of(scenario: Scenario, server: Served, count: int) -> list[Call]:
    """`count` requests of the scenario's kind, each new work of the same shape."""
    client = server.client
    if scenario.work == "decide":
        if scenario.outcome == "BLOCK":
            case = {"note": "synthetic: not what the agent's input schema asks for"}
        else:
            routine = scenario.outcome in ("AUTO", *PAID)
            case = example(ROUTINE if routine else FOR_A_PERSON)
        return [lambda: client.post(DECIDE, json=case, headers=server.key)] * count
    if scenario.work in ("decide-keyed", "decide-replay"):
        refill = example(ROUTINE)

        def keyed(key: str) -> Call:
            headers = {**server.key, "Idempotency-Key": key}
            return lambda: client.post(DECIDE, json=refill, headers=headers)

        if scenario.work == "decide-keyed":  # each a new key
            return [keyed(f"round-trips-{uuid.uuid4().hex}") for _ in range(count)]
        replayed = f"round-trips-{uuid.uuid4().hex}"
        first = keyed(replayed)()
        assert first.status_code == 200 and first.json()["outcome"] == "AUTO", first.text
        return [keyed(replayed)] * count
    if scenario.work == "hold-keyed":

        def keyed_hold(number: int) -> Call:
            body = {"agent_id": AGENT, "reason": f"synthetic keyed hold {number}"}
            headers = {**server.governance, "Idempotency-Key": f"round-trips-hold-{number}"}
            return lambda: client.post("/api/holds", json=body, headers=headers)

        return [keyed_hold(number) for number in range(count)]
    if scenario.work == "decide-after":
        if scenario.outcome == "AUTO":
            prior_case, prior_outcome, measured_case = ROUTINE, "AUTO", example(ROUTINE)
        elif scenario.outcome == "CAPPED":
            prior_case, prior_outcome, measured_case = (
                FOR_A_PERSON,
                "HUMAN_REVIEW",
                example(ROUTINE),
            )
        elif scenario.sign_in:
            prior_case, prior_outcome, measured_case = (
                FOR_A_PERSON,
                "HUMAN_REVIEW",
                example(FOR_A_PERSON),
            )
        else:
            prior_case, prior_outcome, measured_case = ROUTINE, "AUTO", example(FOR_A_PERSON)
        prior = [server.decide(example(prior_case)) for _ in range(count)]
        assert {decided["outcome"] for decided in prior} == {prior_outcome}

        def follow(earlier: dict[str, Any]) -> Call:
            return lambda: client.post(
                DECIDE,
                params={"after": earlier["id"]},
                json=measured_case,
                headers=server.key,
            )

        return [follow(earlier) for earlier in prior]
    if scenario.work == "review":
        waiting = [server.decide(example(FOR_A_PERSON)) for _ in range(count)]
        assert {decided["outcome"] for decided in waiting} == {"HUMAN_REVIEW"}
        queue = {
            entry["id"]: entry
            for entry in client.get("/api/review", headers=server.reviewer).json()
        }

        def resolve(decided: dict[str, Any]) -> Call:
            body = {
                "final_label": decided["recommendation"],
                "reviewer": "sandbox-nurse",
                "texts": {text["name"]: "release" for text in queue[decided["id"]]["outputs"]},
            }
            return lambda: client.post(
                f"/api/review/{decided['id']}", json=body, headers=server.reviewer
            )

        return [resolve(decided) for decided in waiting]
    if scenario.work == "action":
        automated = [server.decide(example(ROUTINE)) for _ in range(count)]
        assert {decided["outcome"] for decided in automated} == {"AUTO"}

        def authorize(decided: dict[str, Any]) -> Call:
            # Another queue than the one the agent proposed: a new action, recorded.
            body = {
                "decision_id": decided["id"],
                "name": "assign_queue",
                "arguments": {"queue": "front_desk"},
            }
            return lambda: client.post(
                f"/api/agents/{AGENT}/actions", json=body, headers=server.key
            )

        return [authorize(decided) for decided in automated]
    if scenario.work in ("start", "receipt"):
        return effects_of(scenario, server, count)
    if scenario.work == "health":
        # Health as a reviewer reads it, its settings and the store's figures with them: the
        # figures in one snapshot (`AuditStore.health_figures`).
        return [lambda: client.get("/api/health", headers=server.reviewer)] * count
    assert scenario.work == "hold"

    def hold(number: int) -> Call:
        body = {"agent_id": AGENT, "reason": f"synthetic hold {number}"}
        return lambda: client.post("/api/holds", json=body, headers=server.governance)

    return [hold(number) for number in range(count)]


def released_contacts(server: Served, count: int) -> list[tuple[str, str]]:
    """`count` contacts a person released, as (decision, action): each decision waits for a
    person, is reviewed, and its acknowledgement is then asked for, released and online."""
    client = server.client
    waiting = [server.decide(example(FOR_A_PERSON)) for _ in range(count)]
    queue = {
        entry["id"]: entry for entry in client.get("/api/review", headers=server.reviewer).json()
    }
    released = []
    for decided in waiting:
        body = {
            "final_label": decided["recommendation"],
            "reviewer": "sandbox-nurse",
            "texts": {text["name"]: "release" for text in queue[decided["id"]]["outputs"]},
        }
        reviewed = client.post(f"/api/review/{decided['id']}", json=body, headers=server.reviewer)
        assert reviewed.status_code == 200, reviewed.text
        contact = {
            "decision_id": decided["id"],
            "name": "send_acknowledgement",
            "arguments": {"template": "received"},
        }
        asked = client.post(f"/api/agents/{AGENT}/actions", json=contact, headers=server.key)
        answer = asked.json()
        assert (answer["disposition"], answer["check"]) == ("released", "online"), asked.text
        released.append((decided["id"], answer["id"]))
    return released


def effects_of(scenario: Scenario, server: Served, count: int) -> list[Call]:
    """A start of each released contact, or, each started already, its runner's receipt."""
    client = server.client

    def start(decision_id: str, action_id: str) -> Call:
        body = {"decision_id": decision_id}
        url = f"/api/actions/{action_id}/start"
        return lambda: client.post(url, json=body, headers=server.key)

    contacts = released_contacts(server, count)
    if scenario.work == "start":
        return [start(decision_id, action_id) for decision_id, action_id in contacts]

    def receipt(decision_id: str, action_id: str) -> Call:
        begun = start(decision_id, action_id)()
        assert begun.status_code == 200, begun.text
        body = {"decision_id": decision_id, "start_id": begun.json()["start_id"], "outcome": "done"}
        url = f"/api/actions/{action_id}/receipt"
        return lambda: client.post(url, json=body, headers=server.key)

    return [receipt(decision_id, action_id) for decision_id, action_id in contacts]


def check_answer(scenario: Scenario, answer: Any) -> None:
    body = answer.json()
    if scenario.work == "decide" and scenario.outcome == "UNRECORDED":
        assert answer.status_code == 503, answer.text
    elif scenario.work in ("decide-keyed", "decide-replay"):
        assert answer.status_code == 200 and body["outcome"] == "AUTO", answer.text
        replayed = answer.headers.get("Idempotent-Replayed") == "true"
        assert replayed is (scenario.work == "decide-replay"), answer.headers
    elif scenario.work == "decide":
        expected = "AUTO" if scenario.outcome == "METERED" else scenario.outcome
        assert answer.status_code == 200 and body["outcome"] == expected, answer.text
    elif scenario.work == "decide-after":
        expected = "HUMAN_REVIEW" if scenario.outcome == "CAPPED" else scenario.outcome
        assert answer.status_code == 200 and body["outcome"] == expected, answer.text
        assert "workflow_run" in body and body["workflow_run"]["after"], answer.text
        if scenario.outcome == "CAPPED":
            assert any("waits for a person" in reason for reason in body["reasons"]), answer.text
            assert body.get("outputs"), answer.text
    elif scenario.work == "review":
        assert answer.status_code == 200 and body["outputs"] and body["actions"], answer.text
    elif scenario.work == "action":
        assert answer.status_code == 200, answer.text
        assert body["disposition"] == "released" and body["repeated"] is False, answer.text
    elif scenario.work == "start":
        assert answer.status_code == 200 and body["start_id"], answer.text
    elif scenario.work == "receipt":
        assert answer.status_code == 200 and body["outcome"] == "done", answer.text
        assert not body.get("repeated"), answer.text
    elif scenario.work == "health":
        assert answer.status_code == 200 and "holds" in body and "llm" in body, answer.text
    else:
        assert answer.status_code == 201, answer.text


def figures(measured: Measured) -> dict[str, int]:
    return {
        "round_trips": measured.round_trips,
        "sessions": len(measured.sessions),
        "exclusive_sessions": len(measured.exclusive),
        "statements_under_lock": sum(measured.under_lock),
    }


def baseline() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(BASELINE.read_text(encoding="utf-8"))
    assert loaded["format"] == FORMAT
    return loaded


def write_baseline(held: dict[str, Any]) -> None:
    """The file as it is kept: a scenario a line, in the order they run here."""
    names = sorted(held["scenarios"], key=lambda name: NAMES.index(name) if name in NAMES else -1)
    lines = [f"    {json.dumps(name)}: {json.dumps(held['scenarios'][name])}" for name in names]
    head = {key: value for key, value in held.items() if key != "scenarios"}
    text = (
        json.dumps(head, indent=2)[:-2] + ',\n  "scenarios": {\n' + ",\n".join(lines) + "\n  }\n}\n"
    )
    BASELINE.write_text(text, encoding="utf-8")


def moved(name: str, was: dict[str, int] | None, now: dict[str, int]) -> list[str]:
    """What to say of a scenario's figures against the baseline's: nothing when they are the
    same."""
    where = f"{BASELINE.relative_to(ROOT)}, scenarios, {name!r}"
    if was is None:
        return [f"{name} has no baseline: add {json.dumps(now)} to {where}"]
    said = []
    for figure in FIGURES:
        if now[figure] > was[figure]:
            said.append(
                f"{name}: {figure} rose from {was[figure]} to {now[figure]}. The request costs "
                f"the database more than it did: take the addition out, or, if it is meant, "
                f"raise {figure} in {where} and say why."
            )
        elif now[figure] < was[figure]:
            said.append(
                f"{name}: {figure} fell from {was[figure]} to {now[figure]}. Lower {figure} to "
                f"{now[figure]} in {where}, so that the gain is kept."
            )
    return said


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda scenario: scenario.name)
def test_a_request_costs_what_the_baseline_says(
    scenario: Scenario,
    target: str,
    trips: RoundTrips,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    with served(target, monkeypatch, scenario) as server:
        calls = requests_of(scenario, server, WARM + TAKEN)
        for call in calls[:WARM]:
            check_answer(scenario, call())
        taken = []
        for call in calls[WARM:]:
            with trips.measure() as measured:
                answer = call()
            check_answer(scenario, answer)
            taken.append(measured)
        if scenario.outcome in PAID:  # every call the stub answered is in the ledger, priced
            with encrypted_store(target) as store:
                assert ledger_counts(store.usage_ledger()) == (len(calls), len(calls))
    hold_to_the_baseline(scenario.name, taken, request)


def test_a_turn_of_the_integrator_costs_what_the_baseline_says(
    target: str,
    trips: RoundTrips,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Three round trips: the pool's check of its connection, the opening with everything the turn
    reads (the streams' last leaves are in the integrator's memory, walked once from leaf 0), and
    the write with its `COMMIT`. A turn after one with nothing to do is one read, on a reader."""
    taken = []
    with served(target, monkeypatch, SCENARIOS[0]) as server, AuditStore(target) as store:
        integrator = Integrator(store, bytes(range(32)))
        for n in range(WARM + TAKEN):
            server.decide(example(ROUTINE))
            with trips.measure() as measured:
                said = integrator.turn()
            assert said.signed and said.leaves
            if n >= WARM:
                taken.append(measured)
        with trips.measure() as idle:
            assert integrator.turn() == Turn()
    assert idle.round_trips <= min(measured.round_trips for measured in taken)
    hold_to_the_baseline(INTEGRATE, taken, request)


def test_a_readers_receipt_costs_what_the_baseline_says(
    target: str,
    trips: RoundTrips,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """A decision's full receipt as a reader fetches it (`GET /api/log/receipts/{decision_id}`,
    ADR-0039): one read session: the decision's event with its leaf, the
    newest head and the tiles on the proof's way; nothing under the chain's lock."""
    taken = []
    with served(target, monkeypatch, SCENARIOS[0]) as server, AuditStore(target) as store:
        decided = [server.decide(example(ROUTINE))["id"] for _ in range(WARM + TAKEN)]
        integrator = Integrator(store, bytes(range(32)))
        while integrator.turn().more:
            pass
        for n, decision_id in enumerate(decided):
            with trips.measure() as measured:
                answer = server.client.get(f"/api/log/receipts/{decision_id}")
            assert answer.status_code == 200 and "status" not in answer.json(), answer.text
            if n >= WARM:
                taken.append(measured)
    hold_to_the_baseline(LOG_RECEIPT, taken, request)


LOG_KEY = bytes(range(32))
LOG_ORIGIN = "round-trips.example.org/mendari/log"


def held_idle(runner: Any) -> None:
    """The runner's thread, running and signing nothing: it waits for its stop (`LogRunner`)."""
    runner._ended.wait()
    runner._over = True
    runner._signal.wake()


def apart(measured: Measured, prefix: str) -> Measured:
    """What was measured, less the sessions whose site starts with `prefix`."""
    kept = [session for session in measured.sessions if not session.site.startswith(prefix)]
    dropped = sum(s.round_trips for s in measured.sessions if s.site.startswith(prefix))
    return Measured(
        sessions=kept,
        round_trips=measured.round_trips - dropped,
        outside=measured.outside,
        connections=measured.connections,
    )


def test_a_decision_that_waits_for_its_receipt_costs_what_the_baseline_says(
    target: str,
    trips: RoundTrips,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """The decision's own round trips, as `decide/open/off/AUTO`'s, and its wait's two reads of the
    receipt in one session each: pending before the head, full after it. Nothing more under the
    chain's lock: the wait is after the record, its slot given back."""
    monkeypatch.setenv("MENDARI_LOG_KEY", base64.b64encode(LOG_KEY).decode())
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", LOG_ORIGIN)
    monkeypatch.setattr(LogRunner, "_run", held_idle)
    taken = []
    with served(target, monkeypatch, SCENARIOS[0]) as server, AuditStore(target) as store:
        app: Any = server.client.app
        signal, integrator = app.state.log_signal, Integrator(store, LOG_KEY)
        assert app.state.log_runner.running
        for n in range(WARM + TAKEN):
            answered: list[Any] = []

            def ask(answered: list[Any] = answered) -> None:
                waits = {"prefer": "wait=5"}
                answered.append(server.client.post(DECIDE, json=example(ROUTINE), headers=waits))

            with trips.measure() as measured:
                asking = threading.Thread(target=ask)
                asking.start()
                ends = time.monotonic() + 60
                while not signal._waiting and asking.is_alive() and time.monotonic() < ends:
                    time.sleep(0.005)  # until the request's first read found it pending
                assert integrator.turn().signed
                signal.notify()
                asking.join(30)
            (answer,) = answered
            assert answer.status_code == 200, answer.text
            receipt = answer.json()["receipt"]
            assert "status" not in receipt and receipt["answer"]["salt"], receipt
            if n >= WARM:
                taken.append(apart(measured, "mendari.core.log.integrator:"))
    hold_to_the_baseline(PREFER_WAIT, taken, request)


def hold_to_the_baseline(name: str, taken: list[Measured], request: pytest.FixtureRequest) -> None:
    """The least of what was measured is what the baseline says, or is written to it (`UPDATE`)."""
    warm = min(taken, key=lambda measured: measured.round_trips)
    assert warm.outside == 0, "a round trip outside any session of the backend"
    now = figures(warm)
    if UPDATE:
        assert not os.environ.get("PYTEST_XDIST_WORKER"), "write the baseline with -n0"
        if "direct" in request.node.callspec.id:
            held = baseline()
            held["scenarios"][name] = now
            write_baseline(held)
        return
    said = moved(name, baseline()["scenarios"].get(name), now)
    sessions = "\n".join(f"    {line}" for line in warm.lines())
    each = [measured.round_trips for measured in taken]
    assert not said, "\n".join(
        [*said, f"its sessions (opening + statements + closing):\n{sessions}", f"each: {each}"]
    )


def test_the_baseline_names_the_scenarios_run_here_and_no_other() -> None:
    held = baseline()["scenarios"]
    assert sorted(held) == sorted(NAMES)
    for name, kept in held.items():
        assert sorted(kept) == sorted(FIGURES), name
        assert all(type(value) is int and value >= 0 for value in kept.values()), name
        assert kept["exclusive_sessions"] <= kept["sessions"] < kept["round_trips"], name


def test_a_linked_decision_costs_one_read_session_more_and_nothing_under_the_lock() -> None:
    held = baseline()["scenarios"]
    for linked, plain in COMPARED.items():
        assert held[linked]["sessions"] == held[plain]["sessions"] + 1
        assert held[linked]["round_trips"] == held[plain]["round_trips"] + 5
        assert held[linked]["exclusive_sessions"] == held[plain]["exclusive_sessions"]
        assert held[linked]["statements_under_lock"] == held[plain]["statements_under_lock"]


def test_a_figure_that_moved_is_named_with_what_to_do() -> None:
    was = {"round_trips": 24, "sessions": 4, "exclusive_sessions": 1, "statements_under_lock": 8}
    assert moved("decide/open/off/AUTO", was, dict(was)) == []
    [rose] = moved("decide/open/off/AUTO", was, {**was, "round_trips": 25})
    assert "round_trips rose from 24 to 25" in rose and "raise round_trips" in rose
    [fell] = moved("decide/open/off/AUTO", was, {**was, "statements_under_lock": 6})
    assert "statements_under_lock fell from 8 to 6" in fell
    assert "Lower statements_under_lock to 6 in tests/baselines/round_trips.json" in fell
    [new] = moved("decide/open/off/AUTO", None, was)
    assert "has no baseline" in new and '"round_trips": 24' in new
