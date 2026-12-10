# SPDX-License-Identifier: Apache-2.0
"""The chain's events become visible in the order of their `seq` (ADR-0039, point 1;
notes/plans/e5-log.md, phase 0): each `seq` is drawn under the chain's lock, so a reader that asks
for what is past the last `seq` it read never passes over an event that commits later. The log's
integrator will read so. Its safety does not rest on it (it checks that each event follows the one
before); its progress does.

Eight writers on two stores, as two instances of a deployment, chain decisions of three events
each, and roll back every other write, while a reader reads in a loop: on SQLite, on Postgres, and
on Postgres through a pooler (`MENDARI_TEST_POOLER_URL`, PgBouncer in transaction mode). For a
second each; `MENDARI_LOG_ORDER_S=10` runs them for the plan's ten seconds.

Every message and text is synthetic."""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from mendari.core.agent import Agent
from mendari.core.audit import AuditStore
from mendari.core.audit._schema import ENGINE_SCHEMA
from mendari.core.db import Update
from mendari.core.decision import Decision, DecisionResult
from mendari.core.spec import Outcome
from mendari.errors import ChainWriteDiverged
from tests.conftest import message, postgres_target
from tests.support.log_order import OrderReader
from tests.test_idempotency import pooled_database

SECONDS = float(os.environ.get("MENDARI_LOG_ORDER_S", "1"))
WRITERS = 8
ROUNDS = 4  # what each writer does at least, however slow the machine: one of each kind
GROWTH = 10  # the reads that must find something new before the writers stop
LONGEST_S = 120.0  # past this the writers stop whatever was read, and the test fails
TEXT = "Synthetic: a refill of the blood pressure tablets, please."


@pytest.fixture(params=["sqlite", "postgres", "pooled"])
def target(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[str]:
    """An empty database: a SQLite file, a Postgres schema, or a Postgres database through the
    pooler."""
    if request.param == "sqlite":
        yield str(tmp_path / "order.db")
        return
    with postgres_target() if request.param == "postgres" else pooled_database() as url:
        yield url


@pytest.fixture(autouse=True)
def _pools_for_the_writers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Four writers at once on each store, and no other connection than they need; a wait for the
    chain's lock that a busy machine does not run out."""
    monkeypatch.setenv("MENDARI_DB_WRITERS", str(WRITERS // 2))
    monkeypatch.setenv("MENDARI_DB_POOL", "1")
    monkeypatch.setenv("MENDARI_DB_COUNTERS", "1")
    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "60")
    monkeypatch.setenv("MENDARI_DB_STATEMENT_S", "60")


@pytest.fixture(scope="module")
def base(triage_agent: Agent) -> DecisionResult:
    """The decision each recorded one is a copy of: it awaits a person and holds two texts, so its
    record chains three events in one statement."""
    texts = {"reply": "Synthetic reply.", "summary": "Synthetic summary."}
    return replace(
        Decision(triage_agent)(message(TEXT)), outcome=Outcome.HUMAN_REVIEW, outputs=texts
    )


class Abandoned(Exception):
    """A writer's own error between its insert and its commit."""


class Writers:
    """What the writers did: the decisions recorded, and the subjects and (where the insert
    answered) `seq`s of the events rolled back."""

    def __init__(self, base: DecisionResult):
        self.base = base
        self.stop = threading.Event()
        self.recorded: list[str] = []
        self.rolled_back: list[str] = []
        self.rolled_back_seqs: list[int] = []
        self.errors: list[BaseException] = []

    def record(self, store: AuditStore) -> None:
        """A decision's record: its events in one statement, sent with `COMMIT`."""
        result = replace(self.base, id=uuid.uuid4().hex)
        store.record(result, message(TEXT))
        self.recorded.append(result.id)

    def refused(self, store: AuditStore) -> None:
        """The same form of write, refused by its own row counts once its event was inserted and
        before `COMMIT` (a row to update that is not there)."""
        subject = f"refused-{uuid.uuid4().hex}"
        self.rolled_back.append(subject)
        missing = Update("settings", ("name",), ("value",), ((subject, "none"),))
        with (
            pytest.raises(ChainWriteDiverged),
            store._db.session(exclusive=True, reads=()) as db,
        ):
            store._append(db, subject, "input_hash.epoch", {"key_id": "synthetic"})
            db.commit_with([missing], "")

    def abandoned(self, store: AuditStore) -> None:
        """Events inserted in a statement of their own, their `seq`s answered, and the
        transaction rolled back by its caller's error."""
        subject = f"abandoned-{uuid.uuid4().hex}"
        self.rolled_back.append(subject)
        with pytest.raises(Abandoned), store._db.session(exclusive=True) as db:
            entries = [(subject, {"key_id": "synthetic"})] * 2
            chained = store._append_many(db, "input_hash.epoch", entries)
            self.rolled_back_seqs.extend(int(event["seq"]) for event in chained)
            raise Abandoned

    def work(self, store: AuditStore) -> None:
        kinds = (self.record, self.refused, self.record, self.abandoned)
        done = 0
        try:
            while done < ROUNDS or not self.stop.is_set():
                kinds[done % len(kinds)](store)
                done += 1
        except BaseException as error:  # reported by the test, never lost in the thread
            self.errors.append(error)


def test_events_become_visible_in_seq_order_beside_eight_writers(
    target: str, base: DecisionResult
) -> None:
    """No read sees a `seq` below one it saw before, every event read follows the one before it,
    no event that was rolled back is ever read, and the reader passes over none."""
    writers = Writers(base)
    with AuditStore(target) as one, AuditStore(target) as other:
        reader = OrderReader(one)
        threads = [
            threading.Thread(target=writers.work, args=(store,))
            for store in (one, other)
            for _ in range(WRITERS // 2)
        ]
        began = time.monotonic()
        for thread in threads:
            thread.start()
        try:
            while not (writers.errors or reader.faults):
                reader.read()
                ran = time.monotonic() - began
                if (ran >= SECONDS and reader.grew >= GROWTH) or ran >= LONGEST_S:
                    break
        finally:
            writers.stop.set()
            for thread in threads:
                thread.join()
        reader.read()
        assert reader.faults == []
        assert writers.errors == []
        assert reader.missed() == []
        assert reader.grew >= GROWTH
        subjects = list(reader.seen.values())
        assert set(subjects) == set(writers.recorded)
        assert len(subjects) == 3 * len(writers.recorded)
        assert len(writers.rolled_back) >= 2 * WRITERS
        assert not set(subjects) & set(writers.rolled_back)
        if one._db.kind == "postgres":  # a `seq` drawn is never drawn again (SQLite's is)
            assert writers.rolled_back_seqs
            assert not set(reader.seen) & set(writers.rolled_back_seqs)
        verified = one.verify()
        assert verified["ok"] is True, verified


def test_the_reader_finds_an_event_made_visible_late(target: str, base: DecisionResult) -> None:
    """The check itself: an event written outside the chain's lock, its `seq` below one already
    read, is a fault as soon as it is visible. On Postgres its transaction is held open while a
    decision is recorded and read; SQLite has one writer at a time, so there the event is given a
    `seq` below the chain's."""
    columns = "decision_id, event, payload, created_at, prev_hash, hash, writer"
    payload = '{"key_id":"synthetic"}'
    late = ("late", "input_hash.epoch", payload, base.created_at, "late", "late")
    row = (*late, ENGINE_SCHEMA.version)
    writers = Writers(base)
    with AuditStore(target) as store:
        reader = OrderReader(store)
        if store._db.kind == "sqlite":
            writers.record(store)
            reader.read()
            assert (len(reader.seen), reader.faults) == (3, [])
            with store._db.session(exclusive=False) as db:
                db.all(
                    f"INSERT INTO audit_events ({columns}, seq) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (*row, 0),
                )
            seq = 0
        else:
            with store._db.session(exclusive=False, counter=True) as db:  # not the chain's lock
                written = db.one(
                    f"INSERT INTO audit_events ({columns}) VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "RETURNING seq",
                    row,
                )
                assert written is not None
                seq = int(written["seq"])
                writers.record(store)
                reader.read()
                assert (len(reader.seen), reader.faults) == (3, [])
        assert reader.missed() == [seq]
        last = reader.last
        reader.read()
        assert reader.faults == [f"seq {seq} became visible after seq {last} was read"]
