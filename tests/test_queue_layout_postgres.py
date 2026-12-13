# SPDX-License-Identifier: Apache-2.0
"""Test-only Postgres queue projections and real prepared-layout plans."""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from typing import Any
from urllib.parse import urlsplit

import pytest

from mendari import AuditStore
from mendari.core import db, preflight, tenancy
from tests.conftest import POSTGRES_URL
from tests.support.queue_layout import AGENT, OWNER, prepare
from tests.support.released import execute
from tests.test_round_trips import schema_url as schema_url
from tests.test_round_trips import target as target


def _nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for child in plan.get("Plans", []):
        yield from _nodes(child)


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
