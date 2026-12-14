# SPDX-License-Identifier: Apache-2.0
"""Test-only Postgres queue projections and real prepared-layout plans."""

from __future__ import annotations

import random
import re
import string
from collections.abc import Iterator, Sequence
from typing import Any
from urllib.parse import urlsplit

import pytest

from mendari import AuditStore
from mendari.core import db, preflight, tenancy
from mendari.core.spec import is_agent_id
from mendari.hub.registry import RegistryStore
from tests.conftest import POSTGRES_URL
from tests.support.queue_layout import AGENT, OWNER, prepare
from tests.support.released import execute
from tests.support.round_trips import OPEN, SNAPSHOT, RoundTrips
from tests.test_round_trips import schema_url as schema_url
from tests.test_round_trips import target as target
from tests.test_round_trips import trips as trips


def _nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for child in plan.get("Plans", []):
        yield from _nodes(child)


def test_an_agent_that_fit_the_published_queue_can_still_be_written(schema_url: str) -> None:
    """Avoid enlarging a valid existing B-tree entry past Postgres's per-item bound."""
    rng = random.Random(41)
    chars = string.ascii_lowercase + string.digits
    prefix = "a/" + "".join(rng.choices(chars, k=2540))
    owner = "b" + "".join(rng.choices(chars, k=250))
    labels = [prefix + suffix for suffix in ("-a", "-b")]
    assert all(is_agent_id(agent) for agent in labels)

    def add(store: AuditStore, n: int) -> None:
        with store._db.session(exclusive=False) as session:
            session.all(
                "INSERT INTO decisions (id,created_at,agent_id,agent_version,outcome,priority,"
                "latency_ms,record,review_status,org) VALUES (?,?,?,'1.0.0','HUMAN_REVIEW',"
                "'stat',1,'{}','pending',?)",
                (
                    f"b5a5c2ab-3550-4da3-8864-06289e643a7{n}",
                    "2026-01-01T00:00:00.000+00:00",
                    labels[n],
                    owner,
                ),
            )

    with AuditStore(schema_url) as store:
        add(store, 0)
    prepare(schema_url)
    with AuditStore(schema_url) as store, tenancy.acting_for(owner):
        add(store, 1)
        for agent in labels:
            assert [
                r["agent_id"]
                for r in store.query(
                    review_status="pending",
                    agent_id=agent,
                )
            ] == [agent]
        assert store.query(review_status="pending", agent_id=prefix + "-missing") == []


@pytest.mark.parametrize("revision", [0, 1])
def test_each_split_opening_checks_the_serving_catalog_in_one_unlocked_turn(
    schema_url: str, trips: RoundTrips, revision: int
) -> None:
    served = schema_url + "&application_name=serving_trial"
    AuditStore(schema_url).close()
    RegistryStore(schema_url).close()
    if revision:
        prepare(schema_url)
    for opener in (AuditStore, RegistryStore):
        with trips.measure() as measured, opener(served, migrate_url=schema_url):
            pass
        (held,) = (s for s in measured.sessions if s.kind == OPEN)
        (serving,) = (s for s in measured.sessions if s.kind == SNAPSHOT)
        assert not serving.exclusive and serving.round_trips == 1
        assert held.exclusive and held.statements == 0 and held.round_trips == 2
        assert serving.opening_rows == held.rows_under_lock == 314 + 2 * revision


def test_sparse_pending_pages_use_an_owner_range_and_preserve_every_row(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    direct = target
    name = urlsplit(target).path.lstrip("/")
    if re.fullmatch("round_trips_[a-f0-9]{12}", name):
        direct = re.sub(r"/[^/?]+(\?|$)", f"/{name}\\1", POSTGRES_URL, count=1)
    AuditStore(direct).close()
    # The common agent is also the only one in thousands of unrelated rows.
    execute(
        direct,
        """
        INSERT INTO decisions (id, created_at, agent_id, agent_version, outcome, priority,
                               latency_ms, record, review_status, org)
        SELECT lpad((90000-i)::text, 5, '0'), lpad((i/16)::text, 5, '0'),
           CASE WHEN i%7=0 THEN 'trial/few' ELSE 'trial/common' END, '1.0.0',
           CASE WHEN i%13=0 THEN 'ABSTAIN' ELSE 'HUMAN_REVIEW' END,
           CASE i%8 WHEN 0 THEN 'stat' WHEN 1 THEN 'asap' WHEN 2 THEN 'urgent'
                    WHEN 3 THEN 'legacy' ELSE 'routine' END,
           2, json_build_object('number',i)::text,
           CASE WHEN i%17=0 THEN 'resolved' ELSE 'pending' END,
           CASE WHEN i%40=0 THEN 'small' ELSE 'busy' END
        FROM generate_series(1,8192) AS t(i)""",
    )
    cells = [
        (org, agent, offset)
        for org in ("small", "empty", "busy")
        for agent in (None, "trial/common", "trial/few", "trial/none")
        for offset in (0, 50, 8000)
    ]

    def read(store: AuditStore, org: str, agent: str | None, offset: int) -> list[dict[str, Any]]:
        with tenancy.acting_for(org):
            return store.query(agent_id=agent, review_status="pending", limit=50, offset=offset)

    with AuditStore(target, migrate_url=direct) as existing:
        original = {cell: read(existing, *cell) for cell in cells}
        assert len(original["small", "trial/common", 0]) == 50
        assert original["empty", "trial/common", 0] == []
        prepare(direct)
        execute(direct, "ANALYZE decisions")
        # A process that saw layout zero can finish, without needing the new indexes.
        assert existing._db.layout_revision == 0
        assert read(existing, "small", "trial/common", 0) == original["small", "trial/common", 0]
    report = preflight.inspect_database(
        target, expected=preflight.SETS["engine"], migrate_url=direct
    )
    assert report.fields()["ready"]
    assert report.fields()["stores"][0]["observed"]["layout"] == 1
    statements: list[tuple[str, Sequence[Any]]] = []
    all_rows = db.PostgresSession.all

    def record(
        self: db.PostgresSession, sql: str, params: Sequence[Any] = ()
    ) -> list[dict[str, Any]]:
        statements.append((sql, params))
        return all_rows(self, sql, params)

    with AuditStore(target, migrate_url=direct) as store:
        assert store._db.layout_revision == 1
        for cell in cells:
            statements.clear()
            with monkeypatch.context() as observed:
                observed.setattr(db.PostgresSession, "all", record)
                assert read(store, *cell) == original[cell]
            ((sql, params),) = statements
            assert "review_status = 'pending'" in sql and "INDEXED BY" not in sql
            org, agent, offset = cell
            if org == "busy" or agent in ("trial/few", "trial/none") or offset != 0:
                continue
            with store._db.snapshot() as session:
                (examined,) = session.all(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON, TIMING OFF) " + sql, params
                )
            plan = examined["QUERY PLAN"][0]["Plan"]
            indexes = [p for p in _nodes(plan) if p.get("Index Name") in (OWNER, AGENT)]
            assert any("org =" in node["Index Cond"] for node in indexes), plan
            assert not any(node.get("Temp Written Blocks", 0) for node in _nodes(plan))
