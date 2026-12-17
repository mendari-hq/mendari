# SPDX-License-Identifier: Apache-2.0
"""ADR-0041 trial B. Observe the disposable heads from outside both writers."""

from __future__ import annotations

import hashlib
import json
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psycopg
import pytest

from mendari.hub import publications
from mendari.log_format import event_hash
from tests.conftest import POSTGRES_URL, postgres_target
from tests.support import e7_head_trial as trial
from tests.support import round_trips
from tests.support.released import BASELINES, postgres
from tests.test_idempotency import POOLER_URL, pooled_database
from tests.test_readiness import Relay, hang_up

# This release's marks, never those that the trial's writers read from the stores.
MARK = {kind: baseline.version for kind, baseline in BASELINES.items()}


def _publication(name: str, version: str) -> trial.Event:
    subject = f"a/{name}@{version}"
    sample = subject.encode()
    return (
        subject,
        "agent.published",
        {
            "agent": f"a/{name}",
            "version": version,
            "digest": "sha256:" + hashlib.sha256(b"agent:" + sample).hexdigest(),
            "archive_sha256": hashlib.sha256(b"archive:" + sample).hexdigest(),
            "source_sha256": hashlib.sha256(b"row:" + sample).hexdigest(),
        },
    )


BATCH: dict[str, list[trial.Event]] = {
    "engine": [
        ("keys", "input_hash.epoch", {"key_id": "synthetic"}),
        ("d-a", "decision.created", {"org": "a", "label": "é\x1f"}),
    ],
    "registry": [
        ("namespace:a", "namespace.approved", {"org": "a", "namespace": "a"}),
        _publication("first", "1.0.0"),
        _publication("second", "2.0.0"),
    ],
}
OTHER: dict[str, list[trial.Event]] = {
    "engine": [("d-b", "decision.created", {"org": "b"})],
    "registry": [("namespace:b", "namespace.claimed", {"org": "b"})],
}
History = list[tuple[str, list[trial.Event]]]
Clients = tuple[trial.Writer, trial.Writer, trial.Writer]


def test_head_trial_uses_valid_public_statement_shapes() -> None:
    approval, *statements = BATCH["registry"]
    assert approval[1] == "namespace.approved" and len(statements) == 2
    for subject, kind, body in statements:
        assert kind == "agent.published"
        publications.check_event(kind, subject, body, None)
        assert subject.startswith(f"{approval[2]['namespace']}/")


@pytest.fixture(params=["sqlite", "postgres", "pooled"])
def db_target(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[str]:
    """An empty database: a SQLite file, a schema on direct Postgres, or a database served
    through a pooler in transaction mode (which keeps no `options` of a connection's own)."""
    if request.param == "sqlite":
        yield str(tmp_path / "audit.db")
        return
    if request.param == "pooled" and not (POSTGRES_URL and POOLER_URL):
        pytest.skip("pooled path not configured")
    with pooled_database() if request.param == "pooled" else postgres_target() as url:
        yield url


@pytest.fixture
def clients(db_target: str) -> Iterator[Clients]:
    trial.create(db_target)
    with (
        closing(trial.Writer(db_target)) as a,
        closing(trial.Writer(db_target)) as b,
        closing(trial.Writer(db_target)) as observer,
    ):
        yield a, b, observer


def check(db: trial.Writer, store: str, history: History) -> list[int]:
    """Rebuild every link from the intended inputs, using only assigned ids and times."""
    events = db.execute(
        "SELECT seq, subject, kind, body, stamp, prev_hash, digest, writer, ticket "
        f"FROM e7_{store} ORDER BY seq"
    ).fetchall()
    assert len(events) == sum(len(batch) for _, batch in history)
    seqs: list[int] = []
    prev, last = "0" * 64, None
    for key, batch in history:
        stamp = events[len(seqs)][4]
        if last is not None:
            assert datetime.fromisoformat(stamp) >= datetime.fromisoformat(last)
        for i, (subject, kind, payload) in enumerate(batch):
            row = events[len(seqs)]
            seq = row[0]
            assert seq > (seqs[-1] if seqs else 0)
            body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
            fields = (prev, subject, kind, body, stamp)
            digest = hashlib.sha256(b"\x1f".join(field.encode() for field in fields)).hexdigest()
            assert digest == event_hash(*fields)
            assert row == (
                seq,
                subject,
                kind,
                body,
                stamp,
                prev,
                digest,
                MARK[store],
                key if i == 0 else None,
            )
            seqs.append(seq)
            prev, last = digest, stamp
    head = db.execute(
        "SELECT seq, digest, stamp, n FROM e7_heads WHERE store = ?", (store,)
    ).fetchone()
    assert head is not None, "missing head"
    assert head[:3] == (seqs[-1] if seqs else 0, prev, last), "stale head"
    assert head[3] == len(events), "wrong count"
    return seqs


def test_interleaved_stores_and_writers_preserve_each_prefix(clients: Clients) -> None:
    a, b, observer = clients
    histories: dict[str, History] = {"engine": [], "registry": []}
    for store in histories:
        assert a.request(store, "empty", []) == "skipped"
        assert check(observer, store, []) == []
    counter = round_trips.install()
    try:
        for db, key, batches, allowed in [
            (a, "first", BATCH, True),
            (b, "guarded", OTHER, False),
            (b, "guarded", OTHER, True),
            (a, "again", BATCH, True),
        ]:
            for store, batch in batches.items():
                db.sent.clear()
                if isinstance(db.conn, sqlite3.Connection):
                    before = db.conn.total_changes
                with counter.measure() as measured:
                    reply = db.request(store, key, batch, allow=allowed)
                assert reply == ("accepted" if allowed else "skipped")
                assert measured.round_trips == (2 if db.pg else 0)
                assert db.sent == (["BEGIN", "SELECT"] if db.pg else ["BEGIN"]) + [
                    "SELECT",
                    "INSERT",
                    "COMMIT",
                ]
                if isinstance(db.conn, sqlite3.Connection):
                    assert db.conn.total_changes - before == (2 * len(batch) if allowed else 0)
                if allowed:
                    histories[store].append((key, batch))
                for chain, history in histories.items():
                    ids = check(observer, chain, history)
                    if store == chain:
                        assert db.ids == (ids[-len(batch) :] if allowed else [])
    finally:
        round_trips.uninstall()


@pytest.mark.parametrize("store", MARK)
def test_rollback_gap_lost_ack_and_reopen(clients: Clients, db_target: str, store: str) -> None:
    a, b, observer = clients
    one, many = OTHER[store], BATCH[store]
    assert b.request(store, "one", one) == "accepted"
    before = check(observer, store, [("one", one)])
    prev, _ = a.begin(store, "two")
    rows = trial.linked(store, many, prev, a.stamp)
    updated = a.head_updates() if a.pg else 0
    staged = a.insert(store, "two", rows).fetchall()
    assert len(staged) == len(many)
    if a.pg:
        # Separate from the two measured pipelines. One head update for the entire batch.
        assert a.head_updates() == updated + 1
    check(a, store, [("one", one), ("two", many)])
    check(observer, store, [("one", one)])
    a.execute("ROLLBACK")
    assert check(observer, store, [("one", one)]) == before

    # PostgreSQL burned the rolled-back identities. SQLite reuses them unless we reserve a gap.
    if not a.pg:
        a.execute("UPDATE sqlite_sequence SET seq = seq + 2 WHERE name = ?", (f"e7_{store}",))
    with pytest.raises(trial.LostAck):
        a.request(store, "two", many, lose_ack=True)
    history = [("one", one), ("two", many)]
    ids = check(observer, store, history)
    assert ids[1] > before[0] + 1

    # Even a correctly linked event must not fill an earlier hole.
    prev, _ = a.begin(store, "late")
    late = trial.linked(store, one, prev, a.stamp)[0]
    override = "OVERRIDING SYSTEM VALUE" if a.pg else ""
    with pytest.raises((sqlite3.IntegrityError, psycopg.IntegrityError), match="trial link"):
        a.execute(
            f"INSERT INTO e7_{store} (seq, subject, kind, body, stamp, prev_hash, digest, writer) "
            f"{override} VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (ids[0] + 1, *late),
        )
    a.execute("ROLLBACK")
    assert check(observer, store, history) == ids
    assert b.request(store, "three", one) == "accepted"
    history.append(("three", one))
    continued = check(observer, store, history)
    with closing(trial.Writer(db_target)) as reopened:
        assert reopened.request(store, "two", many) == "accepted"
        assert reopened.ids == []
        assert check(observer, store, history) == continued
        assert reopened.request(store, "four", one) == "accepted"
        check(observer, store, [*history, ("four", one)])


@pytest.mark.parametrize("store", MARK)
def test_invalid_batch_rolls_back_and_next_writer_continues(clients: Clients, store: str) -> None:
    a, b, observer = clients
    one, many = OTHER[store], BATCH[store]
    assert b.request(store, "one", one) == "accepted"
    original = check(observer, store, [("one", one)])
    # Some probes deliberately break the writer's type contract at the SQL boundary.
    faults: list[tuple[int, str, Any, str]] = [
        (0, "prev_hash", "f" * 64, "trial link"),
        (1, "prev_hash", "e" * 64, "trial link"),
        (1, "stamp", "2000-01-01T00:00:00.000+00:00", "trial link"),
        (1, "stamp", "bad", "trial_time"),
        (1, "writer", MARK[store] - 1, "trial_writer"),
        (1, "writer", None, "trial_writer"),
    ]
    for index, field, value, why in faults:
        prev, _ = a.begin(store, "two")
        rows = trial.linked(store, many, prev, a.stamp)
        rows[index] = rows[index]._replace(**{field: value})
        with pytest.raises((sqlite3.IntegrityError, psycopg.IntegrityError), match=why):
            a.insert(store, "two", rows)
        if not a.pg:  # ABORT reverses even the first row's trigger before explicit rollback.
            assert check(a, store, [("one", one)]) == original
        a.execute("ROLLBACK")
        assert check(observer, store, [("one", one)]) == original
    prev, _ = a.begin(store, "two")
    a.execute("DELETE FROM e7_heads WHERE store = ?", (store,))
    with pytest.raises((sqlite3.IntegrityError, psycopg.IntegrityError), match="trial link"):
        a.insert(store, "two", trial.linked(store, many, prev, a.stamp))
    a.execute("ROLLBACK")
    assert check(observer, store, [("one", one)]) == original
    assert b.request(store, "two", many) == "accepted"
    check(observer, store, [("one", one), ("two", many)])


@pytest.mark.parametrize("store", MARK)
def test_detect_bad_heads_and_distinguish_genesis(clients: Clients, store: str) -> None:
    a, b, observer = clients
    a.execute("DELETE FROM e7_heads WHERE store = ?", (store,))
    with pytest.raises(trial.MissingHead):
        b.request(store, "one", OTHER[store])
    with pytest.raises(AssertionError, match="missing head"):
        check(observer, store, [])
    a.execute("INSERT INTO e7_heads VALUES (?, 0, ?, NULL, 0)", (store, "0" * 64))
    check(observer, store, [])
    assert b.request(store, "one", OTHER[store]) == "accepted"
    history = [("one", OTHER[store])]
    check(observer, store, history)
    for change, why in [("n = n + 1", "wrong count"), ("seq = 0", "stale head")]:
        prev, _ = a.begin(store, "two")
        a.execute(f"UPDATE e7_heads SET {change} WHERE store = ?", (store,))
        with pytest.raises(AssertionError, match=why):
            check(a, store, history)
        if why == "wrong count":
            # A correct delta carries an already bad count forward. The fold must catch it.
            rows = trial.linked(store, BATCH[store], prev, a.stamp)
            a.insert(store, "two", rows).fetchall()
            with pytest.raises(AssertionError, match=why):
                check(a, store, [*history, ("two", BATCH[store])])
        a.execute("ROLLBACK")
        check(observer, store, history)
    assert b.request(store, "two", BATCH[store]) == "accepted"
    check(observer, store, [*history, ("two", BATCH[store])])


def test_stop_during_keyed_call_and_usage_after_claim_loss(clients: Clients) -> None:
    a, b, observer = clients
    batch = BATCH["engine"]
    hold: list[trial.Event] = [("hold:all", "automation.held", {"org": None})]
    lift: list[trial.Event] = [("hold:all", "automation.lifted", {"org": None})]
    a.begin("engine", "in-flight")
    assert not a.held
    a.execute("ROLLBACK")  # Provider work would happen outside this transaction.
    assert b.request("engine", "hold", hold) == "accepted"
    history = [("hold", hold)]
    cut = check(observer, "engine", history)
    assert a.request("engine", "in-flight", batch) == "skipped"
    assert a.held and not a.ids
    assert check(observer, "engine", history) == cut
    assert b.request("engine", "lift", lift) == "accepted"
    history.append(("lift", lift))
    cut = check(observer, "engine", history)

    # One metered call. A different writer now owns its claim.
    a.execute("INSERT INTO e7_calls VALUES ('metered', 'a', 0)")
    b.execute("UPDATE e7_calls SET claimant = 'b' WHERE ticket = 'metered'")
    a.sent.clear()
    counter = round_trips.install()
    try:
        with counter.measure() as measured:
            assert a.request("engine", "metered", batch, claimant="a") == "skipped"
        assert measured.round_trips == (2 if a.pg else 0)
    finally:
        round_trips.uninstall()
    assert not a.held and not a.ids
    writes = a.sent[3:-1] if a.pg else a.sent[2:-1]
    assert writes == (["WITH"] if a.pg else ["UPDATE", "INSERT"])
    assert observer.execute("SELECT * FROM e7_calls").fetchall() == [("metered", "b", 1)]
    assert check(observer, "engine", history) == cut
    assert b.request("engine", "metered", batch, claimant="b") == "accepted"
    history.append(("metered", batch))
    check(observer, "engine", history)
    assert observer.execute("SELECT * FROM e7_calls").fetchall() == [("metered", "b", 1)]
    assert a.request("engine", "in-flight", batch) == "accepted"
    check(observer, "engine", [*history, ("in-flight", batch)])


@pytest.mark.parametrize("db_target", ["pooled"], indirect=True)
def test_overlapping_stores_fold_as_writers_move_between_pooled_backends(clients: Clients) -> None:
    """The pooler really reassigns backends between a client's transactions here. At each step
    one backend alone is idle, so which one a client gets does not depend on the pooler's order."""
    a, b, observer = clients
    histories: dict[str, History] = {"engine": [], "registry": []}

    def append(db: trial.Writer, store: str, key: str, tip: str) -> int:
        """One more batch on an open transaction, which is committed; the backend it ran on."""
        backend, updated = db.backend(), db.head_updates()
        db.insert(store, key, trial.linked(store, BATCH[store], tip, db.stamp)).fetchall()
        assert db.head_updates() == updated + 1
        db.execute("COMMIT")
        histories[store].append((key, BATCH[store]))
        return backend

    engine, _ = a.begin("engine", "first")
    registry, _ = b.begin("registry", "first")
    one, two = a.backend(), b.backend()
    assert one != two, "two open transactions cannot share a backend"
    assert append(a, "engine", "first", engine) == one
    observer.execute("BEGIN")
    assert observer.backend() == one, "the pooler did not reuse an idle client's backend"
    assert append(b, "registry", "first", registry) == two
    # Writer a now continues on b's former backend, then b on the one a left.
    engine, _ = a.begin("engine", "second")
    assert append(a, "engine", "second", engine) == two
    registry, _ = b.begin("registry", "second")
    assert append(b, "registry", "second", registry) == two
    observer.execute("ROLLBACK")
    for store, history in histories.items():
        check(observer, store, history)


def until(ready: Callable[[], object], what: str, within: float = 60.0) -> None:
    """Wait for a state that comes at once on any machine, and say so where it never does."""
    deadline = time.monotonic() + within
    while not ready():
        if time.monotonic() > deadline:
            raise TimeoutError(f"waited {within:g} seconds, and never saw {what}")
        time.sleep(0.01)


class Cut(Relay):
    """Drop both ends of every connection at one exact point of a COMMIT's exchange, told by the
    bytes themselves, never by time."""

    at: str | None = None
    running: Callable[[], None]
    cuts = 0
    done: threading.Event
    missed: Exception | None = None  # why the write was never seen `running`

    def arm(self, at: str, running: Callable[[], None] = lambda: None) -> None:
        self.at, self.running, self.done = at, running, threading.Event()

    def loses(self, send: Callable[[], None]) -> None:
        """Send, and hold that the cut fell where it was armed and left the client no answer. A
        write that never waited may be answered before the cut: the reason is raised first."""
        heard = True
        try:
            send()
        except psycopg.OperationalError:
            heard = False
        assert self.done.wait(120), "the bytes to cut at never passed"
        if self.missed is not None:
            raise self.missed
        assert not heard, "the client was answered"
        assert self.cuts == 1

    def _pump(self, source: socket.socket, sink: socket.socket, asked: bool) -> None:
        tail = b""
        try:
            while data := source.recv(65536):
                seen, tail = tail + data, (tail + data)[-6:]
                # The client's COMMIT names itself in its Parse message, the server's answer in
                # its CommandComplete, which Postgres sends only once the transaction committed.
                if self.at is not None and asked == (self.at != "answer") and b"COMMIT\0" in seen:
                    if self.at == "running":
                        sink.sendall(data)
                        try:
                            self.running()
                        except Exception as error:  # cut all the same: the client waits on us
                            self.missed = error
                    self.at = None
                    self.cuts += 1
                    self.cut()
                    self.done.set()
                    return
                sink.sendall(data)
        except OSError:
            pass
        finally:
            for end in (source, sink):
                hang_up(end)


@pytest.fixture
def relay(db_target: str) -> Iterator[Cut]:
    served = urlsplit(db_target)
    made = Cut(served.hostname or "127.0.0.1", served.port or 5432)
    yield made
    hang_up(made.listener)
    made.cut()


@pytest.mark.parametrize("db_target", ["postgres", "pooled"], indirect=True)
def test_a_write_that_never_waits_is_cut_and_the_reason_raised(
    clients: Clients, db_target: str, relay: Cut
) -> None:
    """Nothing holds the head here, so the state waited for never comes: the test ends, with why."""
    with closing(trial.Writer(relay.url(db_target))) as lost:
        tip, _ = lost.begin("engine", "two")
        relay.arm("running", lambda: until(lambda: False, "a synthetic state", within=0.1))
        rows = trial.linked("engine", BATCH["engine"], tip, lost.stamp)
        with pytest.raises(TimeoutError, match="never saw a synthetic state"):
            relay.loses(lambda: lost.send("engine", "two", rows))


@pytest.mark.parametrize("db_target", ["postgres", "pooled"], indirect=True)
@pytest.mark.parametrize("at", ["request", "running", "answer"])
@pytest.mark.parametrize("store", MARK)
def test_connection_lost_after_commit_is_sent_never_advances_twice(
    clients: Clients, db_target: str, relay: Cut, store: str, at: str
) -> None:
    """The writer sent COMMIT and heard nothing. The cut falls before the server has it
    (`request`), while the write runs (`running`: it waits for a lock another session holds), or
    once it committed (`answer`). The retry sees the committed head or the original one."""
    _, b, observer = clients
    one, many = OTHER[store], BATCH[store]
    assert postgres(db_target)
    assert b.request(store, "one", one) == "accepted"
    before = check(observer, store, [("one", one)])

    def waiting() -> bool:
        """Whether the write is at the head's lock: the one state this cut is to fall in."""
        return bool(
            observer.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
                "AND wait_event_type = 'Lock' AND query LIKE ?)",
                (f"INSERT INTO e7_{store} %",),
            ).fetchone()[0]
        )

    with closing(trial.Writer(relay.url(db_target))) as lost:
        prev, seen = lost.begin(store, "two")
        assert not seen
        rows = trial.linked(store, many, prev, lost.stamp)
        if at == "running":
            b.execute("BEGIN")
            b.execute("SELECT seq FROM e7_heads WHERE store = ? FOR UPDATE", (store,)).fetchall()
        relay.arm(at, lambda: until(waiting, "the write wait for the head's lock"))
        relay.loses(lambda: lost.send(store, "two", rows))
        assert isinstance(lost.conn, psycopg.Connection)
        assert lost.conn.closed
    if at == "answer":
        committed = check(observer, store, [("one", one), ("two", many)])
    else:
        assert check(observer, store, [("one", one)]) == before
    if at == "running":
        b.execute("ROLLBACK")

    # The retry's opening waits for the chain's lock, so for whatever the lost write is to be.
    history = [("one", one), ("two", many)]
    with closing(trial.Writer(db_target)) as retry:
        assert retry.request(store, "two", many) == "accepted"
        found = check(observer, store, history)
        if at == "request":
            assert retry.ids == found[1:]
        elif at == "answer":
            assert retry.ids == [] and found == committed
        else:  # Which of the two is the server's to decide, and nothing between them.
            assert retry.ids in ([], found[1:])
            print(f"the lost write {'rolled back' if retry.ids else 'committed'}")  # -rP shows it
        assert retry.request(store, "two", many) == "accepted" and retry.ids == []
        assert check(observer, store, history) == found
    assert b.request(store, "three", one) == "accepted"
    check(observer, store, [*history, ("three", one)])
