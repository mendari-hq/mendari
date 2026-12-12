# SPDX-License-Identifier: Apache-2.0
"""The log where no thread runs, and how far behind it is (ADR-0039, point 4: "When it runs", "The
signer down"; notes/plans/e5-log.md, phase 2): the hosted scheduled integration
(`GET /api/internal/log`, authenticated as every scheduled route, bounded in time, then a
heartbeat), its place in `vercel.json`, and the lag `/api/health` shows and the System view checks.

Every event, key and secret is synthetic."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari.core import clock
from mendari.core.audit import AuditStore
from mendari.core.log import runner as runner_module
from mendari.core.log.integrator import Integrator, Turn
from mendari.server import scheduled_routes, system
from mendari.server.app import create_app
from tests.conftest import ROOT
from tests.conftest import hosted as as_hosted
from tests.support.log_http import KEY, minis, signing
from tests.support.log_tables import direct, heads, notes, verified
from tests.test_log_integrator import chained, every_event_is_a_leaf

CRON = "zq-log-cron-secret-0123456789abcdef"
SECRET = {"authorization": f"Bearer {CRON}"}


@pytest.fixture
def hosted(
    tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, str]]:
    """A deployment with the scheduled jobs' secret and the log's key, and no thread of its own:
    as the hosted service runs (`VERCEL`)."""
    monkeypatch.setenv("CRON_SECRET", CRON)
    signing(monkeypatch)
    as_hosted(monkeypatch)
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    with TestClient(app) as client:
        assert not app.state.log_runner.running
        yield client, db_target


def test_the_scheduled_integration_answers_only_the_cron_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CRON_SECRET", raising=False)
    client = TestClient(
        create_app(db_path=tmp_path / "none.db", agents_paths=minis(tmp_path / "none"))
    )
    assert client.get("/api/internal/log").status_code == 404  # no secret set: no route
    monkeypatch.setenv("CRON_SECRET", CRON)
    client = TestClient(
        create_app(db_path=tmp_path / "some.db", agents_paths=minis(tmp_path / "some"))
    )
    assert client.get("/api/internal/log").status_code == 401
    wrong = {"authorization": "Bearer " + CRON[:-1] + "x"}
    assert client.get("/api/internal/log", headers=wrong).status_code == 401


def test_the_scheduled_integration_takes_everything_and_signs_a_head(
    hosted: tuple[TestClient, str],
) -> None:
    client, target = hosted
    with AuditStore(target) as store:
        chained(store, 5_000)
    ran = client.get("/api/internal/log", headers=SECRET)
    assert ran.status_code == 200, ran.text
    assert ran.json() == {"leaves": 5_000, "signed": True, "more": False, "alert": None}
    every_event_is_a_leaf(target)
    assert verified(target, KEY).leaves == 5_001
    # Nothing new: a heartbeat, so a head is never older than the schedule's interval.
    again = client.get("/api/internal/log", headers=SECRET).json()
    assert again == {"leaves": 0, "signed": True, "more": False, "alert": None}
    said = heads(target)
    assert said[-1].size == said[-2].size and said[-1].time > said[-2].time
    run = client.get("/api/health").json()  # open mode: the details too
    assert run["log"]["behind"] == 0


def test_the_scheduled_integration_is_bounded_in_time(
    hosted: tuple[TestClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that has more than its time leaves the rest to the next: it says so, and what it
    wrote is whole."""
    client, target = hosted
    with AuditStore(target) as store:
        chained(store, 5_000)
    with monkeypatch.context() as patch:
        original = Integrator.turn
        source = clock.monotonic
        elapsed = 0.0

        def expensive(self: Integrator, **options: bool) -> Turn:
            nonlocal elapsed
            turn = original(self, **options)
            elapsed += runner_module.LOG_RUN_S
            return turn

        patch.setattr(Integrator, "turn", expensive)
        patch.setattr(clock, "monotonic", lambda: source() + elapsed)
        first = client.get("/api/internal/log", headers=SECRET).json()
    assert first["more"] is True and first["leaves"] == 4_096
    second = client.get("/api/internal/log", headers=SECRET).json()
    assert (second["more"], second["leaves"]) == (False, 904)
    every_event_is_a_leaf(target)
    verified(target, KEY)


@pytest.mark.parametrize("seconds", [0.0, 1.0])
def test_spent_integration_budget_starts_no_turn_or_heartbeat(
    db_target: str, monkeypatch: pytest.MonkeyPatch, seconds: float
) -> None:
    from mendari import settings

    now = 10.0
    started: list[bool] = []

    class Idle:
        def turn(self, *, heartbeat: bool = False, introduce: bool = False) -> Turn:
            nonlocal now
            started.append(heartbeat)
            now += 2.0
            return Turn()

    with AuditStore(db_target) as store:
        monkeypatch.setattr(clock, "monotonic", lambda: now)
        ran, why = runner_module.run_scheduled(
            store, settings.log_settings(), integrator=Idle(), budget_s=seconds
        )
    assert started == ([] if seconds == 0 else [False])
    assert ran == {"leaves": 0, "signed": False, "more": True, "alert": None}
    assert why is None


def test_the_scheduled_integration_says_what_a_turn_found(
    hosted: tuple[TestClient, str],
) -> None:
    client, target = hosted
    with AuditStore(target) as store:
        chained(store, 3)
    assert client.get("/api/internal/log", headers=SECRET).json()["signed"]
    signed = notes(target)
    with direct(target) as db:
        db.all("UPDATE log_tiles SET hashes = ? WHERE level = 0", (bytes(32 * 4),))
    ran = client.get("/api/internal/log", headers=SECRET).json()
    assert (ran["alert"], ran["signed"]) == ("log.untrusted", False)
    assert notes(target) == signed  # nothing signed over the tiles


def test_a_scheduled_integration_that_raises_is_alerted_and_recorded(
    hosted: tuple[TestClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next run is a day away: a run that raised says so now, `log.failed` by the error's
    type alone, and is recorded failed for the System view, before the error is raised on."""
    client, target = hosted
    said: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        scheduled_routes.security_log, "event", lambda kind, **f: said.append((kind, f))
    )

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("synthetic: nothing to see")

    monkeypatch.setattr(runner_module, "run_scheduled", broken)
    with pytest.raises(Exception, match="RuntimeError"):  # the error's type, raised on
        client.get("/api/internal/log", headers=SECRET)
    assert ("log.failed", {"outcome": "error", "reason": "failed"}) in said
    with AuditStore(target) as store:
        run = store.runs()["log"]
    assert (run["outcome"], run["detail"]) == ("failed", "error")
    assert not [f for _, f in said if "synthetic" in str(f)]  # the type, never the message


@pytest.mark.parametrize("run", ["raises", "says"])
def test_an_alert_that_cannot_be_sent_never_hides_the_run_s_failure(
    hosted: tuple[TestClient, str], monkeypatch: pytest.MonkeyPatch, run: str
) -> None:
    """The run is recorded failed before its alert is sent, and an alert that cannot leave (the
    webhook down, its record refused) is logged by its error's type (`alert.unsent`): the run
    stays recorded, and a run that raised raises its own error, never the alert's."""
    client, target = hosted
    said: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        scheduled_routes.security_log, "event", lambda kind, **f: said.append((kind, f))
    )

    def unsent(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("synthetic: the webhook is down")

    monkeypatch.setattr(scheduled_routes, "_alert", unsent)
    if run == "raises":

        def broken(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("synthetic: nothing to see")

        monkeypatch.setattr(runner_module, "run_scheduled", broken)
        with pytest.raises(Exception, match="RuntimeError"):  # its own, not ConnectionError
            client.get("/api/internal/log", headers=SECRET)
        detail = "error"
    else:

        def untrusted(*args: Any, **kwargs: Any) -> Any:
            return {"leaves": 0, "signed": False, "more": False, "alert": "log.untrusted"}, "x"

        monkeypatch.setattr(runner_module, "run_scheduled", untrusted)
        answered = client.get("/api/internal/log", headers=SECRET)
        assert answered.status_code == 200, answered.text
        detail = "log.untrusted"
    with AuditStore(target) as store:
        recorded = store.runs()["log"]
    assert (recorded["outcome"], recorded["detail"]) == ("failed", detail)
    assert ("alert.unsent", {"outcome": "error", "reason": "ConnectionError"}) in said


def test_vercel_schedules_a_heartbeat_even_with_the_largest_jitter() -> None:
    """A 30 minute cadence and up to 15 minutes of jitter fit an hour between runs."""
    config = json.loads((ROOT / "vercel.json").read_text())
    assert "crons" not in config
    assert config["schedules"]["integrate-logs"] == {
        "path": "/api/internal/log",
        "schedule": "*/30 * * * *",
        "requestMethod": "GET",
    }


# -- the lag --------------------------------------------------------------------------------------


def lag_of(client: TestClient) -> dict[str, Any]:
    found: dict[str, Any] = client.get("/api/health").json()["log"]
    return found


def test_health_shows_how_far_the_log_is_behind(
    tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Events no signed head covers, and how long since the oldest of them was chained; whether a
    key signs here, and the bound past which it alerts."""
    signing(monkeypatch)
    monkeypatch.setenv("MENDARI_LOG_LAG_ALERT_S", "120")
    as_hosted(monkeypatch)  # no thread: the test integrates
    client = TestClient(create_app(db_path=db_target, agents_paths=minis(tmp_path)))
    assert lag_of(client) == {"signing": True, "behind": 0, "behind_s": 0, "alert_s": 120}
    with AuditStore(db_target) as store:
        chained(store, 7)
        said = lag_of(client)
        assert said["behind"] == 7 and said["behind_s"] >= 0
        Integrator(store, KEY).turn()
    assert lag_of(client)["behind"] == 0


def test_the_system_view_checks_the_log() -> None:
    def deployment(log: dict[str, Any]) -> system.Deployment:
        return system.Deployment(health={"log": log}, ready={}, now=system.engine_clock.utc_now())

    unsigned = system._log(
        deployment({"signing": False, "behind": 3, "behind_s": 9, "alert_s": 300})
    )
    assert unsigned.state == "not_set" and "MENDARI_LOG_KEY" in str(unsigned.action)
    behind = system._log(
        deployment({"signing": True, "behind": 40, "behind_s": 301, "alert_s": 300})
    )
    assert behind.state == "attention" and "40 events" in behind.detail
    assert "301" in behind.detail or "5 minutes" in behind.detail
    current = system._log(deployment({"signing": True, "behind": 0, "behind_s": 0, "alert_s": 300}))
    assert current.state == "ok" and current.area == system.AUDIT
