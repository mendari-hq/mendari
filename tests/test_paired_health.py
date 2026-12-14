# SPDX-License-Identifier: Apache-2.0
"""The mounted registry is part of the same deployment's readiness and refusal."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from mendari.core import clock
from mendari.errors import WriterFenced
from mendari.server import readiness
from mendari.server.readiness import Readiness
from tests.conftest import message
from tests.support.released import downgrade, execute
from tests.test_log_scheduled import CRON, SECRET
from tests.test_registry_mount import World, served

READY = "/api/health/ready"
LIVE = "/api/health/live"
DECIDE = "/api/agents/mendari-test/triage/decide"


@pytest.fixture
def mounted(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    monkeypatch.setenv("CRON_SECRET", CRON)
    with served(db_target, tmp_path) as world:
        yield world


def test_mount_refusal_invalidates_a_positive_readiness_cache_and_holds_mutations(
    mounted: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(readiness, "READY_SECONDS", 3600.0)
    live = mounted.http
    before = live.get(READY)
    assert before.status_code == 200 and before.json()["checks"]["registry"] == "ok"
    with pytest.raises(WriterFenced):
        mounted.registry._db.judge_mark("mendari-registry/5")
    stale = live.get(READY)
    assert stale.status_code == 503 and stale.json()["checks"]["registry"] == "fenced"
    assert live.post(DECIDE, json=message("synthetic")).status_code == 503
    assert live.get("/api/internal/checkpoint").status_code == 401
    assert live.get("/api/internal/checkpoint", headers=SECRET).status_code == 503
    assert live.get(LIVE).status_code == 200


def test_a_mark_change_blocks_scheduled_work_even_inside_a_positive_cache(mounted: World) -> None:
    assert mounted.http.get(READY).status_code == 200
    execute(mounted.db, "UPDATE hub_meta SET value='mendari-registry/5' WHERE key='schema'")
    reply = mounted.http.get("/api/internal/checkpoint", headers=SECRET)
    assert reply.status_code == 503
    assert mounted.http.get(READY).json()["checks"]["registry"] == "fenced"
    assert mounted.http.get(LIVE).status_code == 200


def test_an_older_registry_keeps_the_pair_unready_without_migrating(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari import AuditStore
    from mendari.hub.registry import RegistryStore

    AuditStore(db_target).close()
    RegistryStore(db_target).close()
    downgrade(db_target, "registry", to=3)
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    with served(db_target, tmp_path) as world:
        answer = world.http.get(READY)
        assert answer.status_code == 503
        assert answer.json()["checks"]["registry"] == "not_migrated"
        assert world.http.post(DECIDE, json=message("hello")).status_code == 503


def test_both_probes_share_one_timeout_and_one_cached_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = [0.0]
    monkeypatch.setattr(clock, "monotonic", lambda: at[0])
    seen = []

    def engine(left: float) -> None:
        seen.append(("engine", left))
        at[0] += 1.0

    def registry(left: float) -> None:
        seen.append(("registry", left))
        raise OSError("private_marker")

    checks = Readiness(engine, "ok")
    checks.mount_registry(registry, lambda: None)
    for _ in range(3):
        reply = checks.answer()
        assert reply.status_code == 503
        assert reply.body["checks"] == {"agents": "ok", "database": "ok", "registry": "unreachable"}
        assert "private_marker" not in str(reply.body)
    assert seen == [
        ("engine", readiness.READY_TIMEOUT_S),
        ("registry", readiness.READY_TIMEOUT_S - 1),
    ]


def test_a_spent_budget_does_not_start_the_peer_read(monkeypatch: pytest.MonkeyPatch) -> None:
    at = [0.0]
    monkeypatch.setattr(clock, "monotonic", lambda: at[0])

    def engine(left: float) -> None:
        at[0] += left

    checks = Readiness(engine, "ok")
    called = []
    checks.mount_registry(lambda left: called.append(left), lambda: None)
    reply = checks.answer()
    assert not called and reply.status_code == 503
    assert reply.body["checks"]["registry"] == "unchecked"


def test_a_refusal_detected_during_the_second_probe_is_never_published_as_ready() -> None:
    known: list[WriterFenced] = []
    ready = Readiness(lambda left: None, "ok", lambda: known[0] if known else None)
    ready.mount_registry(lambda left: known.append(WriterFenced("mendari-engine")), lambda: None)
    for _ in range(2):
        answer = ready.answer()
        assert answer.status_code == 503 and answer.body["checks"]["database"] == "fenced"
