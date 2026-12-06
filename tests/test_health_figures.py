# SPDX-License-Identifier: Apache-2.0
"""What `/api/health` reads of the store it reads in one snapshot (`AuditStore.health_figures`):
one connection, not one per figure, and the figures the store's own reads give apart."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari.core import clock
from mendari.core.audit import AuditStore
from mendari.core.db import SqliteBackend
from mendari.server.app import create_app
from tests.conftest import TRIAGE_DIR, message

DECIDE = "/api/agents/mendari-test/triage/decide"


def test_health_reads_the_store_on_one_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open mode, no credential to look up and no limit to count: the store's figures are the
    only database work health does, and they take one connection (they took four)."""
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    with TestClient(app) as client:
        assert client.post(DECIDE, json=message("a refill please")).status_code == 200
        connect = SqliteBackend._connect
        opened: list[str] = []

        @contextmanager
        def counted(self: SqliteBackend, *args: Any, **kwargs: Any) -> Iterator[Any]:
            opened.append("connection")
            with connect(self, *args, **kwargs) as taken:
                yield taken

        monkeypatch.setattr(SqliteBackend, "_connect", counted)
        health = client.get("/api/health").json()
    assert len(opened) == 1
    assert health["holds"] == 0 and health["last_purge"] is None
    assert health["llm"]["calls_today"] == 0
    assert health["org_quotas"]["used_today"] == {}


def test_the_figures_are_those_the_store_reads_apart(tmp_path: Path) -> None:
    """Each figure is what the store's read of it alone gives: a hold of the organization and
    one of the deployment, a purge, today's calls, and what a principal and an organization
    used."""
    with AuditStore(tmp_path / "a.db") as store:
        for org in ("north", None, "south"):
            store.hold_automation(
                org=org, agent_id=None, agent_digest=None, reason="a check", set_by="user:a"
            )
        store.purge(0, source="command")
        store.consume_call("llm", budget=True)
        assert store.consume_principal("key:k1", daily_limit=10, cost=3) == 3
        assert store.consume_org("north", "decisions", daily_limit=10) == 1
        figures = store.health_figures(
            org="north", usage_org="north", principal="key:k1", calls_of="llm"
        )
        assert figures.holds == len(store.holds("north")) == 2
        assert figures.last_purge == store.last_purge() is not None
        assert figures.calls_today == store.usage("llm") == 1
        assert figures.principal_used == store.principal_usage("key:k1") == 3
        assert figures.org_used == store.org_usage("north") == {"decisions": 1}
        unasked = store.health_figures(
            org="south", usage_org="south", principal=None, calls_of=None
        )
        assert (unasked.calls_today, unasked.principal_used, unasked.holds) == (None, None, 2)
        assert unasked.org_used == {}


def test_every_figure_is_of_the_same_day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Midnight falling between two of the snapshot's reads changes none of its figures: the day
    is read once, and each usage figure is of that day."""
    with AuditStore(tmp_path / "a.db") as store:
        store.consume_call("llm", budget=True)
        assert store.consume_principal("key:k1", daily_limit=10, cost=3) == 3
        assert store.consume_org("north", "decisions", daily_limit=10) == 1
        today = clock.today()
        asked: list[date] = []

        def turning() -> date:  # the first read is today's; every later one, tomorrow's
            asked.append(today if not asked else today + timedelta(days=1))
            return asked[-1]

        monkeypatch.setattr(clock, "today", turning)
        figures = store.health_figures(
            org="north", usage_org="north", principal="key:k1", calls_of="llm"
        )
    assert len(asked) == 1
    assert (figures.calls_today, figures.principal_used) == (1, 3)
    assert figures.org_used == {"decisions": 1}
