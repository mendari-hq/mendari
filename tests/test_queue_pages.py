# SPDX-License-Identifier: Apache-2.0
"""The SQLite queue should seek the requested prefix before reading records and feedback.

`six` is a store this release makes, whose revision 0 holds the queue's two indexes (`/6`). `five`
is the same rows in a store taken back to `/5` at its revision 0, without them, as this release
still reads one that waits for the named step: an organization's page then takes the plain read."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core import db, tenancy
from mendari.core.audit import _decisions
from tests.support.queue_layout import AGENT, OWNER, five

PRIMARY = "trial/routing"
FIVE = "mendari-engine/5"
HOT = "queue-a"


def written(store: AuditStore, sql: str, params: Sequence[Any] = ()) -> None:
    """A statement committed beside the store, on a connection of its own: a store `five` is open
    to read only, and this release writes nothing to it."""
    assert isinstance(store._db, db.SqliteBackend)
    with closing(sqlite3.connect(store._db.path)) as other, other:
        other.execute(sql, tuple(params))


def add(store: AuditStore, start: int, count: int) -> None:
    """Projection rows for planning, with tied times and reverse identifier order."""
    written(
        store,
        "WITH RECURSIVE numbers(i) AS (SELECT ? UNION ALL SELECT i+1 FROM numbers WHERE i+1<?) "
        "INSERT INTO decisions(id,created_at,agent_id,agent_version,outcome,priority,"
        "latency_ms,record,review_status,org) SELECT "
        "printf('%08d',999999-i),printf('%08d',i/16),"
        "CASE WHEN i%7=0 THEN 'trial/few' ELSE ? END,'1.0.0',"
        "CASE WHEN i%13=0 THEN 'ABSTAIN' ELSE 'HUMAN_REVIEW' END,"
        "CASE i%8 WHEN 0 THEN 'stat' WHEN 1 THEN 'asap' WHEN 2 THEN 'urgent' "
        "WHEN 3 THEN 'legacy' ELSE 'routine' END,2,printf('{\"number\":%d}',i),"
        "CASE WHEN i%17=0 THEN 'resolved' ELSE 'pending' END,"
        "CASE WHEN i%5=0 THEN 'queue-b' ELSE ? END FROM numbers",
        (start, start + count, PRIMARY, HOT),
    )


@pytest.fixture
def sample(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[AuditStore]:
    path = tmp_path / "projection.db"
    with closing(AuditStore(path)) as store:
        add(store, 0, 1024)
        with store._db.session(exclusive=False) as session:
            for i, (rating, newer) in enumerate([("up", None), ("down", "f0"), ("down", None)]):
                session.all(
                    "INSERT INTO feedback(id,decision_id,created_at,agent_id,rating,superseded_by) "
                    "VALUES (?,'00999991','1',?,?,?)",
                    (f"f{i}", PRIMARY, rating, newer),
                )
    if getattr(request, "param", "six") == "five":
        five(str(path), 0)
    with closing(AuditStore(path)) as store:
        manifest = store._db.manifest
        assert manifest is not None
        assert store._db.holds(*_decisions._PENDING_INDEXES) == (manifest.writer != FIVE)
        yield store


@pytest.mark.parametrize("sample", ["five", "six"], indirect=True)
@pytest.mark.parametrize("org", [HOT, "queue-b", "empty", None])
@pytest.mark.parametrize("agent", [None, PRIMARY, "trial/few", "absent"])
def test_pending_pages_keep_the_original_order_feedback_and_filters(
    sample: AuditStore, org: str | None, agent: str | None
) -> None:
    with tenancy.acting_for(org) if org else nullcontext():
        for outcome in (None, "ABSTAIN"):
            conditions = ["d.review_status='pending'"]
            values: list[str] = []
            for field, value in (("agent_id", agent), ("org", org), ("outcome", outcome)):
                if value is not None:
                    conditions.append(f"d.{field}=?")
                    values.append(value)
            with sample._db.snapshot() as session:
                expected = session.all(
                    "SELECT d.*, (SELECT COUNT(*) FROM feedback f WHERE f.decision_id=d.id "
                    "AND f.superseded_by IS NULL AND f.rating='up') AS feedback_up,"
                    "(SELECT COUNT(*) FROM feedback f WHERE f.decision_id=d.id "
                    "AND f.superseded_by IS NULL AND f.rating='down') AS feedback_down "
                    "FROM decisions d WHERE "
                    + " AND ".join(conditions)
                    + " ORDER BY CASE priority WHEN 'stat' THEN 0 WHEN 'asap' THEN 1 "
                    "WHEN 'urgent' THEN 2 ELSE 3 END,created_at,id",
                    tuple(values),
                )
            wanted = [_decisions._row(r) for r in expected]
            for limit, offset in [
                (0, 0),
                (1, 0),
                (50, 0),
                (500, 0),
                (50, 180),
                (7, 990),
                (2000, 0),
                (-1, 0),
            ]:
                actual = sample.query(
                    agent_id=agent,
                    outcome=outcome,
                    review_status="pending",
                    limit=limit,
                    offset=offset,
                )
                assert actual == wanted[offset : offset + limit if limit >= 0 else None]


@pytest.mark.parametrize("agent", [None, PRIMARY, "trial/few", "absent"])
@pytest.mark.parametrize("analyzed", [False, True])
def test_expanded_queue_seeks_only_the_owner_with_one_ordered_read(
    sample: AuditStore, agent: str | None, analyzed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = db.SqliteSession.all
    instructions = 0
    queries: list[str] = []
    index = OWNER if agent is None else AGENT
    prefix = "org=?" if agent is None else "org=? AND agent_id=?"

    def progress() -> int:
        nonlocal instructions
        instructions += 1
        return 0

    def measure(
        self: db.SqliteSession, sql: str, params: Sequence[Any] = ()
    ) -> list[dict[str, Any]]:
        queries.append(sql)
        plans = [str(r[3]) for r in self.connection.execute("EXPLAIN QUERY PLAN " + sql, params)]
        assert any(f"USING INDEX {index} ({prefix})" in r for r in plans), plans
        assert not any("TEMP B-TREE" in r or "SCAN d" in r for r in plans), plans
        self.connection.set_progress_handler(progress, 1)
        try:
            return original(self, sql, params)
        finally:
            self.connection.set_progress_handler(None, 0)

    def empty() -> int:
        nonlocal instructions
        if analyzed:
            with sample._db.session(exclusive=False) as session:
                session.all("ANALYZE")
        queries.clear()
        instructions = 0
        with tenancy.acting_for("empty"), monkeypatch.context() as patch:
            patch.setattr(db.SqliteSession, "all", measure)
            assert sample.query(review_status="pending", agent_id=agent, limit=50) == []
        assert len(queries) == 1
        return instructions

    before = empty()
    add(sample, 1024, 8192)
    assert 0 < empty() <= 2 * before < 250


@pytest.mark.parametrize("sample", ["five", "six"], indirect=True)
@pytest.mark.parametrize("agent", [None, PRIMARY])
@pytest.mark.parametrize("analyzed", [False, True])
def test_reading_a_full_first_page_does_not_walk_the_remaining_queue(
    sample: AuditStore, agent: str | None, analyzed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = db.SqliteSession.all
    steps = 0

    def progress() -> int:
        nonlocal steps
        steps += 1
        return 0

    def measured(
        self: db.SqliteSession, sql: str, params: Sequence[Any] = ()
    ) -> list[dict[str, Any]]:
        self.connection.set_progress_handler(progress, 100)
        try:
            return original(self, sql, params)
        finally:
            self.connection.set_progress_handler(None, 0)

    def first() -> int:
        nonlocal steps
        if analyzed:
            written(sample, "ANALYZE")
        steps = 0
        with tenancy.acting_for(HOT), monkeypatch.context() as patch:
            patch.setattr(db.SqliteSession, "all", measured)
            rows = sample.query(agent_id=agent, review_status="pending", limit=50)
            assert len(rows) == 50 and all(r["priority"] == "stat" for r in rows)
            assert rows[0]["feedback_up"] == rows[0]["feedback_down"] == 1
        return steps

    small = first()
    add(sample, 1024, 8192)
    assert 0 < first() <= 2 * small


@pytest.mark.parametrize("size", [1, 50, 500])
def test_queue_event_reads_use_the_existing_decision_index(
    sample: AuditStore, size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    plans: list[str] = []
    original = db.SqliteSession.all

    def traced(
        self: db.SqliteSession, sql: str, params: Sequence[Any] = ()
    ) -> list[dict[str, Any]]:
        if "FROM audit_events e" in sql:
            plans.extend(
                str(r[3])
                for r in self.connection.execute("EXPLAIN QUERY PLAN " + sql, tuple(params))
            )
        return original(self, sql, params)

    monkeypatch.setattr(db.SqliteSession, "all", traced)
    with tenancy.acting_for(HOT):
        assert len(sample.pending_reviews(limit=size, followers=True)) == size
    assert any("audit_events_decision" in line and "decision_id=?" in line for line in plans), plans
    assert not any("audit_events_event_seq" in line or "SCAN e" in line for line in plans), plans


@pytest.mark.parametrize("sample", ["five", "six"], indirect=True)
def test_deep_offset_does_not_count_feedback_for_skipped_records(
    sample: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: set[str] = set()
    original = db.SqliteSession.all

    def key(value: str) -> str:
        seen.add(value)
        return value

    def traced(
        self: db.SqliteSession, sql: str, params: Sequence[Any] = ()
    ) -> list[dict[str, Any]]:
        self.connection.create_function("observed", 1, key)
        return original(
            self, sql.replace("f.decision_id = d.id", "f.decision_id = observed(d.id)"), params
        )

    monkeypatch.setattr(db.SqliteSession, "all", traced)
    with tenancy.acting_for(HOT):
        rows = sample.query(review_status="pending", limit=25, offset=600)
    assert seen == {row["id"] for row in rows}


@pytest.mark.parametrize("sample", ["five", "six"], indirect=True)
def test_a_missing_agent_does_not_walk_any_priority_group(
    sample: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    plans: list[str] = []
    original = db.SqliteSession.all

    def traced(
        self: db.SqliteSession, sql: str, params: Sequence[Any] = ()
    ) -> list[dict[str, Any]]:
        if "FROM decisions d" in sql:
            plans.extend(
                str(r[3])
                for r in self.connection.execute("EXPLAIN QUERY PLAN " + sql, tuple(params))
            )
        return original(self, sql, params)

    monkeypatch.setattr(db.SqliteSession, "all", traced)
    with tenancy.acting_for(HOT):
        assert not sample.pending_reviews(agent_id="trial/absent", limit=50)
    # The plain read seeks the agent; the organization's, the owner and the agent together.
    manifest = sample._db.manifest
    assert manifest is not None
    seek = "decisions_agent " if manifest.writer == FIVE else f"{AGENT} (org=? AND agent_id=?)"
    assert any(seek in line for line in plans), plans
    assert not any("decisions_queue" in line for line in plans)


@pytest.mark.parametrize("sample", ["five", "six"], indirect=True)
def test_a_concurrent_resolution_cannot_change_the_rest_of_one_page(
    sample: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = db.SqliteSession.all
    changed = False

    def resolve(
        self: db.SqliteSession, sql: str, params: Sequence[Any] = ()
    ) -> list[dict[str, Any]]:
        nonlocal changed
        batch = original(self, sql, params)
        if not changed and "FROM decisions d" in sql:
            changed = True
            written(
                sample, "UPDATE decisions SET review_status='resolved' WHERE priority <> 'stat'"
            )
        return batch

    with tenancy.acting_for(HOT):
        before = sample.query(review_status="pending", limit=500)
        with monkeypatch.context() as patch:
            patch.setattr(db.SqliteSession, "all", resolve)
            assert sample.query(review_status="pending", limit=500) == before
        later = sample.query(review_status="pending", limit=500)
        assert changed and len(later) < len(before)
        assert all(row["priority"] == "stat" for row in later)
