# SPDX-License-Identifier: Apache-2.0
"""ADR-0028, point 7: the scheduled monitor finishes and tells the truth.

A table holds the day of monitoring, an organization a row (`monitor_days`). A run lists the
day's organizations, claims one before it starts it and marks it done once it is, so two runs
at once never take the same organization, and a run that stops leaves the rest to the next. A
claim never finished (a run that crashed, or ran out of time mid-organization) is taken again
once it is older than a run's time. A run that left some is recorded `partial`, with how many;
`ok` means the day is done; `failed` is an error. A further run on a finished day monitors
nothing and sends no alert. The day after, the first run says once which organizations the day
before left. SQLite and Postgres for the claims; the route on SQLite, as the other tests of the
scheduled monitor (`tests/test_monitor_cron.py`)."""

from __future__ import annotations

import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import alerts as alerts_module
from mendari.core import clock as clock_module
from mendari.core import tenancy
from mendari.core.audit import AuditStore
from mendari.evals import monitoring
from mendari.server import scheduled_routes
from tests.test_monitor_cron import (
    CRON,
    ROUTE,
    Webhook,
    degraded,
    encrypted_store,
    healthy,
    run,
    server,
)

DAY = "2026-11-28"


@pytest.fixture
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(alerts_module, "_sleep", lambda seconds: None)


def stale(seconds: float) -> str:
    """A claim's time `seconds` ago, as the store writes one."""
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


# -- the claims, on both databases ---------------------------------------------------------------


def test_only_one_of_many_runs_at_once_claims_an_organization(db_target: str) -> None:
    store = AuditStore(db_target)
    try:
        store.list_monitoring(DAY, ["clinic-a", "clinic-b"])
        won: list[str] = []
        start = threading.Barrier(8)

        def claim(run: str) -> None:
            start.wait(timeout=30)
            if store.claim_monitoring(DAY, "clinic-a", run, stale_before=stale(300)):
                won.append(run)

        threads = [threading.Thread(target=claim, args=(f"run-{i}",)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert len(won) == 1
        assert store.monitoring_day(DAY) == {"listed": 2, "done": 0, "claimed": 1}
        store.finish_monitoring(DAY, "clinic-a", won[0])
        assert not store.claim_monitoring(DAY, "clinic-a", "run-later", stale_before=stale(0))
        assert store.monitoring_day(DAY) == {"listed": 2, "done": 1, "claimed": 0}
    finally:
        store.close()


def test_a_claim_never_finished_is_taken_again_once_older_than_a_run(db_target: str) -> None:
    store = AuditStore(db_target)
    try:
        store.list_monitoring(DAY, ["clinic-a"])
        assert store.claim_monitoring(DAY, "clinic-a", "crashed", stale_before=stale(300))
        # A run that comes while the claim is fresh leaves it: another run may be at it.
        assert not store.claim_monitoring(DAY, "clinic-a", "next", stale_before=stale(300))
        with store._db.session(exclusive=False) as db:  # the claim, as old as a run
            db.all("UPDATE monitor_days SET claimed_at = ?", (stale(301),))
        assert store.claim_monitoring(DAY, "clinic-a", "next", stale_before=stale(300))
        store.finish_monitoring(DAY, "clinic-a", "crashed")  # too late: not its claim now
        assert store.monitoring_day(DAY)["done"] == 0
        store.finish_monitoring(DAY, "clinic-a", "next")
        assert store.monitoring_day(DAY)["done"] == 1
    finally:
        store.close()


def test_listing_a_day_again_keeps_what_was_done_and_adds_what_is_new(db_target: str) -> None:
    store = AuditStore(db_target)
    try:
        store.list_monitoring(DAY, ["clinic-a"])
        assert store.claim_monitoring(DAY, "clinic-a", "r", stale_before=stale(300))
        store.finish_monitoring(DAY, "clinic-a", "r")
        store.list_monitoring(DAY, ["clinic-a", "clinic-b"])  # one more since the first run
        assert store.monitoring_day(DAY) == {"listed": 2, "done": 1, "claimed": 0}
        assert store.monitoring_left(DAY) == ["clinic-b"]
    finally:
        store.close()


def test_a_week_of_days_is_kept(db_target: str) -> None:
    store = AuditStore(db_target)
    try:
        for day in ("2026-11-01", "2026-11-20", "2026-11-21", DAY):
            store.list_monitoring(day, ["clinic-a"])
        assert store.monitoring_day("2026-11-01")["listed"] == 0  # dropped by a later listing
        assert store.monitoring_day("2026-11-21")["listed"] == 1
        assert store.missed_monitoring(DAY) == ("2026-11-21", ["clinic-a"], 0)
    finally:
        store.close()


# -- the route -----------------------------------------------------------------------------------


def on_day(monkeypatch: pytest.MonkeyPatch, day: date) -> None:
    monkeypatch.setattr(clock_module, "today", lambda: day)


def test_two_runs_at_once_never_monitor_the_same_organization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, triage_agent: Any, no_waiting: None
) -> None:
    """While one run monitors its first organization, a second run (another instance) runs to
    its end: it takes every organization but that one, and the first run, going on, finds the
    rest done. Every organization's alert is sent once."""
    hook = Webhook()
    monkeypatch.setattr(alerts_module, "post_within", hook)
    first = server(tmp_path, monkeypatch)
    second = server(tmp_path, monkeypatch)
    store = encrypted_store(tmp_path / "a.db")
    for org in ("clinic-a", "clinic-b", "clinic-c"):
        degraded(store, triage_agent, org)
    real = monitoring.monitor
    interleaved: list[dict[str, Any]] = []

    started: list[bool] = []

    def monitor(store: AuditStore, agent: Any, **kwargs: Any) -> dict[str, Any]:
        if not started:
            started.append(True)
            interleaved.append(run(second))  # the other instance's run, from start to end
        return real(store, agent, **kwargs)

    monkeypatch.setattr(scheduled_routes, "monitor", monitor)
    answered = run(first)
    (other,) = interleaved
    assert answered["organizations"] + other["organizations"] == 3
    assert answered["organizations"] == 1 and other["organizations"] == 2
    assert sorted(sent["body"]["organization"] for sent in hook.sent) == [
        "clinic-a",
        "clinic-b",
        "clinic-c",
    ]
    assert answered["left"] == 0 and answered["monitored"] == 3


def test_a_run_that_leaves_some_is_partial_and_the_next_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, triage_agent: Any, no_waiting: None
) -> None:
    hook = Webhook()
    monkeypatch.setattr(alerts_module, "post_within", hook)
    client = server(tmp_path, monkeypatch)
    store = encrypted_store(tmp_path / "a.db")
    degraded(store, triage_agent, "clinic-a")
    healthy(store, triage_agent, "clinic-b")
    monkeypatch.setattr(scheduled_routes, "MONITOR_SECONDS", -1.0)  # out of time from the start
    stopped = run(client)
    assert (stopped["organizations"], stopped["not_reached"], stopped["left"]) == (0, 2, 2)
    assert store.runs()["monitor"]["outcome"] == "partial"
    assert store.runs()["monitor"]["detail"] == "left:2"
    assert hook.sent == []  # a run that leaves some alerts nothing about it: the next goes on
    monkeypatch.setattr(scheduled_routes, "MONITOR_SECONDS", 180.0)
    went_on = run(client)
    assert (went_on["organizations"], went_on["left"], went_on["monitored"]) == (2, 0, 2)
    assert store.runs()["monitor"]["outcome"] == "ok"
    assert store.runs()["monitor"]["detail"] is None
    assert [sent["body"]["organization"] for sent in hook.sent] == ["clinic-a"]


def test_a_finished_day_does_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, triage_agent: Any, no_waiting: None
) -> None:
    hook = Webhook()
    monkeypatch.setattr(alerts_module, "post_within", hook)
    client = server(tmp_path, monkeypatch)
    store = encrypted_store(tmp_path / "a.db")
    degraded(store, triage_agent, "clinic-a")
    assert run(client)["organizations"] == 1 and len(hook.sent) == 1
    asked: list[str] = []
    monkeypatch.setattr(scheduled_routes, "monitor", lambda *a, **k: asked.append("x"))
    again = run(client)
    assert again["organizations"] == 0 and again["left"] == 0 and again["monitored"] == 1
    assert asked == [] and len(hook.sent) == 1  # nothing monitored, no alert again
    assert store.runs()["monitor"]["outcome"] == "ok"


def test_the_next_day_says_once_which_organizations_the_day_before_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, triage_agent: Any, no_waiting: None
) -> None:
    hook = Webhook()
    monkeypatch.setattr(alerts_module, "post_within", hook)
    client = server(tmp_path, monkeypatch)
    store = encrypted_store(tmp_path / "a.db")
    healthy(store, triage_agent, "clinic-a")
    healthy(store, triage_agent, "clinic-b")
    on_day(monkeypatch, date(2026, 11, 27))
    monkeypatch.setattr(scheduled_routes, "MONITOR_SECONDS", -1.0)
    run(client)
    run(client)  # the day's runs all ran out of time
    assert hook.sent == []
    on_day(monkeypatch, date(2026, 11, 28))
    monkeypatch.setattr(scheduled_routes, "MONITOR_SECONDS", 180.0)
    assert run(client)["left"] == 0
    (report,) = [sent["body"] for sent in hook.sent]
    assert report["event"] == "monitor.incomplete" and report["organization"] is None
    (said,) = report["alerts"]
    assert said["kind"] == "monitor_incomplete"
    assert said["message"] == (
        "2 of 2 organization(s) were not monitored on 2026-11-27 (clinic-a, clinic-b)"
    )
    run(client)  # the second run of the day: the day before was said already
    assert len(hook.sent) == 1


def test_the_next_day_says_what_is_known_of_a_day_a_held_claim_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, triage_agent: Any, no_waiting: None
) -> None:
    """A day ends with an organization not monitored for more than one reason: its runs ran out
    of time, or a run that claimed it never finished it and no later run that day found the
    claim old enough to take again (here), or no run came. The alert says what is known: how
    many were not monitored that day, of how many, and which; never why."""
    hook = Webhook()
    monkeypatch.setattr(alerts_module, "post_within", hook)
    client = server(tmp_path, monkeypatch)
    store = encrypted_store(tmp_path / "a.db")
    healthy(store, triage_agent, "clinic-a")
    healthy(store, triage_agent, "clinic-b")
    on_day(monkeypatch, date(2026, 11, 27))
    store.list_monitoring("2026-11-27", ["clinic-a", "clinic-b"])
    # A run that took clinic-b and stopped mid-organization: its claim is fresh all day here.
    assert store.claim_monitoring("2026-11-27", "clinic-b", "crashed", stale_before=stale(300))
    assert run(client)["left"] == 1  # clinic-a monitored, clinic-b held by the claim
    on_day(monkeypatch, date(2026, 11, 28))
    run(client)
    (report,) = [sent["body"] for sent in hook.sent]
    (said,) = report["alerts"]
    assert said["message"] == "1 of 2 organization(s) were not monitored on 2026-11-27 (clinic-b)"
    assert "time" not in said["message"]


def test_a_route_that_fails_is_recorded_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, triage_agent: Any, no_waiting: None
) -> None:
    client = server(tmp_path, monkeypatch)
    store = encrypted_store(tmp_path / "a.db")
    healthy(store, triage_agent, "clinic-a")

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the monitor broke")

    monkeypatch.setattr(scheduled_routes, "monitor", broken)
    quiet = TestClient(client.app, base_url="https://mendari.test", raise_server_exceptions=False)
    answered = quiet.get(ROUTE, headers={"authorization": f"Bearer {CRON}"})
    assert answered.status_code == 500
    assert store.runs()["monitor"]["outcome"] == "failed"
    today = clock_module.today().isoformat()
    assert store.monitoring_day(today) == {"listed": 1, "done": 0, "claimed": 1}
    assert tenancy.current() is None
