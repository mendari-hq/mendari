# SPDX-License-Identifier: Apache-2.0
"""Daily service levels (`core/slo.py`, `AuditStore.daily_service_levels`, `mendari system slo`,
`GET /api/system/slo`; ADR-0031, section 6).

- The days: the last `days` local calendar days, today the last, each bounded by its own local
  midnights, so the days the clocks change on are 23 and 25 hours long, a day whose midnight
  the clocks skip begins when they skip to, and every instant falls in one day; 1 to 90 days.
- Each day's figures are what a reference computes in Python from the same decisions, whatever
  the decisions (a property, on both databases): how many, how many had every question
  answered, the 50th, 95th and 99th percentiles of their latency by the nearest rank, and the
  outcome mix; with the decisions awaiting a person and how long the oldest has waited. An
  organization's figures are its own decisions' only.
- The monitoring days are told for the days the monitor keeps, and are null before them.
- The audit chain is told by its jobs' last runs and its last checkpoint's time, never by a
  hash; its last event only with the deployment's figures.
- The command line gives the deployment's figures, or one organization's with `--org`; the
  route in open mode, the deployment's. (The signed-in route, an operator's:
  tests/test_system_routes.py and tests/test_two_organizations.py.)

SQLite and Postgres."""

from __future__ import annotations

import json
import math
import time as _time
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from mendari import Agent, AuditStore, Decision
from mendari.cli import main
from mendari.core import clock, slo, tenancy
from mendari.core.audit import MONITOR_KEPT_DAYS
from mendari.core.spec import Outcome
from mendari.server.app import create_app
from tests.conftest import message

ZONE = ZoneInfo("America/New_York")
# 10 AM on 3 November 2026 in New York; the clocks went back at 2 AM on 1 November.
NOW = datetime(2026, 11, 3, 15, 0, tzinfo=UTC)
TODAY = date(2026, 11, 3)
DAYS = 5  # 30 October to 3 November: the 25-hour day among them
WINDOW = slo.local_days(TODAY, DAYS, ZONE)
FIRST = datetime.fromisoformat(WINDOW[0].start)
SPAN_MS = int((datetime.fromisoformat(WINDOW[-1].end) - FIRST).total_seconds() * 1000)
EDGES_MS = [
    int((datetime.fromisoformat(day.start) - FIRST).total_seconds() * 1000) for day in WINDOW
]
HOUR_MS = 3_600_000
MARK = "zq-slo-days-81374"  # a value sent, searched for in the answer
ORGS = ("north", "south")
INSERT = (
    "INSERT INTO decisions (id, created_at, agent_id, agent_version, outcome, priority, "
    "latency_ms, record, review_status, org, provider_errors) "
    "VALUES (?, ?, 'mendari-test/triage', '1.0.0', ?, 'routine', ?, '{}', ?, ?, ?)"
)


@pytest.fixture(autouse=True)
def new_york(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENDARI_TIMEZONE", ZONE.key)


@contextmanager
def at(now: datetime) -> Iterator[None]:
    """The engine's clock stands at `now` in this thread."""
    with clock.override(utc=lambda: now, monotonic=_time.monotonic):
        yield


def hours(day: slo.Day) -> float:
    return (datetime.fromisoformat(day.end) - datetime.fromisoformat(day.start)) / timedelta(
        hours=1
    )


# -- the days ------------------------------------------------------------------------------------


def test_the_days_are_local_calendar_days_bounded_by_their_own_midnights() -> None:
    assert [day.date for day in WINDOW] == [
        "2026-10-30",
        "2026-10-31",
        "2026-11-01",
        "2026-11-02",
        "2026-11-03",
    ]
    # Midnight in New York is 4 AM UTC before the clocks go back, 5 AM after.
    assert WINDOW[0].start == "2026-10-30T04:00:00.000+00:00"
    assert WINDOW[-1].end == "2026-11-04T05:00:00.000+00:00"
    assert [hours(day) for day in WINDOW] == [24, 24, 25, 24, 24]
    assert all(before.end == after.start for before, after in pairwise(WINDOW))
    spring = slo.local_days(date(2026, 3, 9), 2, ZONE)  # the clocks went forward on 8 March
    assert [(day.date, hours(day)) for day in spring] == [("2026-03-08", 23), ("2026-03-09", 24)]
    # Santiago's clocks skip from midnight to 1 AM on 6 September 2026: that day begins at 1.
    santiago = ZoneInfo("America/Santiago")
    skipped = slo.local_days(date(2026, 9, 6), 2, santiago)
    assert [hours(day) for day in skipped] == [24, 23]
    begins = datetime.fromisoformat(skipped[1].start).astimezone(santiago)
    assert (begins.date(), begins.time()) == (date(2026, 9, 6), time(1))
    assert [hours(day) for day in slo.local_days(TODAY, 3, ZoneInfo("UTC"))] == [24, 24, 24]


@pytest.mark.parametrize("days", [0, -1, slo.MAX_DAYS + 1])
def test_a_report_covers_one_to_ninety_days(days: int) -> None:
    with pytest.raises(ValueError, match=r"^days is 1 to 90$"):
        slo.local_days(TODAY, days, ZONE)
    assert len(slo.local_days(TODAY, 1, ZONE)) == 1
    assert len(slo.local_days(TODAY, slo.MAX_DAYS, ZONE)) == slo.MAX_DAYS


def test_a_store_refuses_a_number_of_days_it_does_not_report(db_target: str) -> None:
    with AuditStore(db_target) as store:
        for days in (0, slo.MAX_DAYS + 1):
            with pytest.raises(ValueError, match=r"^days is 1 to 90$"):
                store.daily_service_levels(days)


def test_each_percentile_s_rank_is_the_nearest_on_either_database(store: AuditStore) -> None:
    """`rank_sql`, as the database computes it, for every count from 1 to 2,000: the smallest
    rank that holds the share, ceil(pct * count / 100)."""
    shares = (*slo.PERCENTILES, 1, 100)
    ranks = ", ".join(f"{slo.rank_sql(pct, 'k')} AS r{pct}" for pct in shares)
    with store._db.session(exclusive=False) as db:
        rows = db.all(
            "WITH RECURSIVE counts(k) AS (SELECT 1 UNION ALL SELECT k + 1 FROM counts "
            f"WHERE k < 2000) SELECT k, {ranks} FROM counts ORDER BY k"
        )
    assert [int(row["k"]) for row in rows] == list(range(1, 2001))
    for row in rows:
        count = int(row["k"])
        for pct in shares:
            assert int(row[f"r{pct}"]) == math.ceil(Fraction(pct * count, 100)), (pct, count)


# -- each day's figures, against a reference -----------------------------------------------------


@dataclass(frozen=True)
class Made:
    """A decision, as the figures read it."""

    at: str
    outcome: str
    latency: float
    errors: int | None
    pending: bool
    org: str


def made(
    offset_ms: int, outcome: str, latency: float, errors: int | None, pending: bool, org: str
) -> Made:
    instant = FIRST + timedelta(milliseconds=offset_ms)
    return Made(instant.isoformat(timespec="milliseconds"), outcome, latency, errors, pending, org)


DECISION = st.builds(
    made,
    # Within the days, on a day's first instant, before or after them all; and often on the
    # 25-hour day, so that a day holds enough decisions for each percentile to be its own rank.
    st.one_of(
        st.integers(0, SPAN_MS - 1),
        st.sampled_from(EDGES_MS),
        st.integers(EDGES_MS[2], EDGES_MS[3] - 1),
        st.integers(-30 * HOUR_MS, -1),
        st.integers(SPAN_MS, SPAN_MS + 5 * HOUR_MS),
    ),
    st.sampled_from([outcome.value for outcome in Outcome]),
    # Few distinct latencies, so that many tie.
    st.one_of(st.sampled_from([3.0, 12.5, 12.5, 250.0]), st.floats(0, 60_000, allow_nan=False)),
    st.sampled_from([None, 0, 1, 3]),
    st.booleans(),
    st.sampled_from(ORGS),
)
# Up to 80 decisions, of every size alike (a list's own sizes are mostly small).
DECISIONS = st.integers(0, 80).flatmap(
    lambda size: st.lists(DECISION, min_size=size, max_size=size)
)


def put(store: AuditStore, decisions: Sequence[Made]) -> None:
    """These decisions, and no other, behind the store's back."""
    with store._db.session(exclusive=True) as db:
        db.all("DELETE FROM decisions")
        for number, one in enumerate(decisions):
            db.all(
                INSERT,
                (
                    f"slo-{number}",
                    one.at,
                    one.outcome,
                    one.latency,
                    "pending" if one.pending else "not_required",
                    one.org,
                    one.errors,
                ),
            )


def reference(decisions: Sequence[Made], now: datetime) -> dict[str, Any]:
    """What the figures should be, worked out another way: each decision's day by its local
    date, each percentile's rank by the definition."""
    by_day: dict[str, list[Made]] = {day.date: [] for day in WINDOW}
    for one in decisions:
        local = clock.local_date(one.at, ZONE)
        if local in by_day:
            by_day[local].append(one)
    daily = []
    for day, ones in by_day.items():
        latencies = sorted(one.latency for one in ones)
        answered = sum(not one.errors for one in ones)
        daily.append(
            {
                "date": day,
                "decisions": len(ones),
                "available": answered,
                "availability": answered / len(ones) if ones else None,
                "latency_ms": {
                    f"p{pct}": (
                        latencies[math.ceil(Fraction(pct * len(ones), 100)) - 1] if ones else None
                    )
                    for pct in slo.PERCENTILES
                },
                "outcomes": {
                    outcome.value: Counter(one.outcome for one in ones)[outcome.value]
                    for outcome in Outcome
                },
            }
        )
    waiting = [one.at for one in decisions if one.pending]
    oldest = min(waiting) if waiting else None
    return {
        "daily": daily,
        "review": {
            "pending": len(waiting),
            "oldest_at": oldest,
            "waited_minutes": (
                None
                if oldest is None
                else max(0, math.floor((now - datetime.fromisoformat(oldest)).total_seconds() / 60))
            ),
        },
    }


def figures(answer: dict[str, Any]) -> dict[str, Any]:
    """What the reference computes, of an answer."""
    return {
        "daily": [
            {key: value for key, value in day.items() if key != "monitoring"}
            for day in answer["daily"]
        ],
        "review": answer["review"],
    }


def test_each_day_is_what_a_reference_computes_from_the_same_decisions(store: AuditStore) -> None:
    @settings(
        max_examples=60,
        derandomize=True,
        database=None,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    @given(DECISIONS)
    def check(decisions: list[Made]) -> None:
        put(store, decisions)
        with at(NOW):
            every = store.daily_service_levels(DAYS)
            assert figures(every) == reference(decisions, NOW)
            assert every["scope"] == "deployment" and every["days"] == DAYS
            for org in ORGS:
                with tenancy.acting_for(org):
                    own = store.daily_service_levels(DAYS)
                theirs = [one for one in decisions if one.org == org]
                assert figures(own) == reference(theirs, NOW)
                assert own["scope"] == "organization"

    check()


@pytest.mark.parametrize(
    ("count", "ranks"),
    [(1, (1, 1, 1)), (12, (6, 12, 12)), (20, (10, 19, 20)), (101, (51, 96, 100))],
)
def test_each_percentile_is_the_latency_at_its_nearest_rank(
    store: AuditStore, count: int, ranks: tuple[int, int, int]
) -> None:
    """The latencies 1 to `count` ms in a day, in another order: each percentile is the
    latency at its rank (of 12, the 95th percentile is the 12th, where rounding would give
    the 11th)."""
    on = EDGES_MS[3] + HOUR_MS
    put(
        store,
        [
            made(on + number, "AUTO", float((number * 7) % count + 1), 0, False, "north")
            for number in range(count)
        ],
    )
    with at(NOW):
        day = store.daily_service_levels(DAYS)["daily"][3]
    assert (day["date"], day["decisions"]) == ("2026-11-02", count)
    assert day["latency_ms"] == {
        f"p{pct}": float(rank) for pct, rank in zip(slo.PERCENTILES, ranks, strict=True)
    }


def test_a_day_with_one_decision_has_it_at_every_percentile(store: AuditStore) -> None:
    put(store, [made(EDGES_MS[2] + HOUR_MS, "AUTO", 41.5, 2, False, "north")])
    with at(NOW):
        answer = store.daily_service_levels(DAYS)
    day = answer["daily"][2]
    assert day["date"] == "2026-11-01"
    assert day["latency_ms"] == {"p50": 41.5, "p95": 41.5, "p99": 41.5}
    assert (day["decisions"], day["available"], day["availability"]) == (1, 0, 0.0)
    assert answer["generated_at"] == "2026-11-03T15:00:00.000+00:00"
    assert answer["zone"] == "America/New_York"


# -- the monitoring days -------------------------------------------------------------------------


def test_the_monitoring_days_are_told_while_the_monitor_keeps_them(store: AuditStore) -> None:
    """The monitor keeps the last `MONITOR_KEPT_DAYS` days before today; before them nothing is
    left to tell, even where a row happens to remain."""
    assert MONITOR_KEPT_DAYS == 7
    done = "2026-11-03T14:00:00.000+00:00"
    rows = [
        (TODAY - timedelta(days=back), org, done if finished else None)
        for back, finished_by in ((9, ORGS), (8, ORGS), (7, ("north",)), (1, ORGS), (0, ("north",)))
        for org in ORGS
        for finished in [org in finished_by]
    ]
    with store._db.session(exclusive=True) as db:
        for day, org, done_at in rows:
            db.all(
                "INSERT INTO monitor_days (day, org, claimed_at, claimed_by, done_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (day.isoformat(), org, done_at, None if done_at is None else "run-1", done_at),
            )
    with at(NOW):
        every = [day["monitoring"] for day in store.daily_service_levels(10)["daily"]]
        with tenancy.acting_for("south"):
            south = [day["monitoring"] for day in store.daily_service_levels(10)["daily"]]
    none = {"listed": 0, "done": 0}
    assert every == [
        None,
        None,
        {"listed": 2, "done": 1},
        *[none] * 5,
        {"listed": 2, "done": 2},
        {"listed": 2, "done": 1},
    ]
    assert south == [
        None,
        None,
        {"listed": 1, "done": 0},
        *[none] * 5,
        {"listed": 1, "done": 1},
        {"listed": 1, "done": 0},
    ]


# -- the audit chain -----------------------------------------------------------------------------


def chain(store: AuditStore) -> tuple[dict[str, Any], set[str]]:
    """The chain's last event, and every hash the database holds of it."""
    with store._db.session(exclusive=False) as db:
        events = db.all("SELECT seq, created_at, prev_hash, hash FROM audit_events ORDER BY seq")
        checkpoints = db.all("SELECT hash FROM audit_checkpoints")
    hashes = {str(row[key]) for row in events for key in ("prev_hash", "hash")}
    last = events[-1]
    return {"seq": int(last["seq"]), "at": str(last["created_at"])}, hashes | {
        str(row["hash"]) for row in checkpoints
    }


def test_the_chain_is_told_by_its_jobs_and_last_checkpoint_never_by_a_hash(
    store: AuditStore, triage_agent: Agent
) -> None:
    unseen = store.daily_service_levels()["audit"]
    assert unseen == {"head": None, "verified": None, "checkpointed": None, "checkpoint_at": None}
    decide = Decision(triage_agent, store=store)
    with tenancy.acting_for("north"):
        decide(message("Can you send a refill for metformin?"))
    with at(datetime(2026, 1, 1, tzinfo=UTC)):
        first = store.record_checkpoint()["recorded"]
    with tenancy.acting_for("south"):
        decide(message("Is my lab result back yet?"))
    recorded = store.record_checkpoint()["recorded"]
    # Two checkpoints, at two times: the last one is told.
    assert first is not None and recorded is not None
    assert first["created_at"] != recorded["created_at"]
    verified = store.record_run("audit.verify", "ok", "full")
    checkpointed = store.record_run("checkpoint", "failed", "chain")
    store.record_run("backup", "ok")  # not the chain's: never told here
    with tenancy.acting_for("south"):
        decide(message("Please move my appointment to Friday."))
    head, hashes = chain(store)
    jobs = {
        "verified": {key: verified[key] for key in ("ran_at", "outcome", "detail")},
        "checkpointed": {key: checkpointed[key] for key in ("ran_at", "outcome", "detail")},
        "checkpoint_at": recorded["created_at"],
    }
    every = store.daily_service_levels()
    assert every["audit"] == {"head": head, **jobs}
    with tenancy.acting_for("north"):
        own = store.daily_service_levels()
    # An organization's figures leave out a count of every organization's events.
    assert own["audit"] == {"head": None, **jobs}
    for answer in (every, own):
        text = json.dumps(answer)
        assert not [value for value in hashes if value in text]
    assert sum(day["decisions"] for day in every["daily"]) == 3
    assert sum(day["decisions"] for day in own["daily"]) == 1


# -- the command and the route in open mode -------------------------------------------------------


def test_the_command_tells_the_deployment_or_one_organization(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "mendari.db"
    with AuditStore(db) as store, at(NOW):
        put(
            store,
            [
                made(EDGES_MS[-1] + HOUR_MS, "AUTO", 10.0, 0, False, "north"),
                made(EDGES_MS[-1] + 2 * HOUR_MS, "HUMAN_REVIEW", 30.0, 1, True, "south"),
            ],
        )

    def slo_of(*argv: str) -> dict[str, Any]:
        with at(NOW):
            assert main(["system", "slo", "--db", str(db), *argv]) == 0
        told: dict[str, Any] = json.loads(capsys.readouterr().out)
        return told

    every = slo_of()
    assert (every["scope"], every["days"], len(every["daily"])) == ("deployment", 7, 7)
    assert every["daily"][-1]["outcomes"] == {
        "AUTO": 1,
        "HUMAN_REVIEW": 1,
        "ABSTAIN": 0,
        "BLOCK": 0,
    }
    assert every["review"]["pending"] == 1
    north = slo_of("--org", "north", "--days", "2")
    assert (north["scope"], [day["date"] for day in north["daily"]]) == (
        "organization",
        ["2026-11-02", "2026-11-03"],
    )
    assert north["daily"][-1]["decisions"] == 1 and north["review"]["pending"] == 0
    for days in ("0", "91"):
        assert main(["system", "slo", "--db", str(db), "--days", days]) == 1
        assert "--days is 1 to 90" in capsys.readouterr().err


def test_the_deployment_s_figures_leave_out_the_status_organization(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The status checks' synthetic decisions (MENDARI_STATUS_ORG) wait in review forever: the
    deployment's figures leave that organization out and say so; asked for, it has its own."""
    monkeypatch.setenv("MENDARI_STATUS_ORG", "south")
    db = tmp_path / "mendari.db"
    with AuditStore(db) as store, at(NOW):
        put(
            store,
            [
                made(EDGES_MS[-1] + HOUR_MS, "AUTO", 10.0, 0, False, "north"),
                made(EDGES_MS[0] + HOUR_MS, "HUMAN_REVIEW", 2.0, 0, True, "south"),
                made(EDGES_MS[-1] + 2 * HOUR_MS, "HUMAN_REVIEW", 2.0, 0, True, "south"),
            ],
        )

    def slo_of(*argv: str) -> dict[str, Any]:
        with at(NOW):
            assert main(["system", "slo", "--db", str(db), *argv]) == 0
        told: dict[str, Any] = json.loads(capsys.readouterr().out)
        return told

    every = slo_of()
    assert (every["scope"], every["excluded"]) == ("deployment", ["south"])
    assert [day["decisions"] for day in every["daily"]][-5:] == [0, 0, 0, 0, 1]
    assert every["daily"][-1]["outcomes"]["HUMAN_REVIEW"] == 0
    assert every["daily"][-1]["latency_ms"]["p50"] == 10.0
    assert every["review"] == {"pending": 0, "oldest_at": None, "waited_minutes": None}
    south = slo_of("--org", "south")
    assert (south["scope"], south["excluded"]) == ("organization", [])
    assert [day["decisions"] for day in south["daily"]][-5:] == [1, 0, 0, 0, 1]
    assert south["review"]["pending"] == 2
    with TestClient(create_app(db_path=str(db))) as client, at(NOW):
        answer = client.get("/api/system/slo")
    assert answer.status_code == 200, answer.text
    assert answer.json()["excluded"] == ["south"] and answer.json()["review"]["pending"] == 0
    capsys.readouterr()  # what the server said as it started
    monkeypatch.delenv("MENDARI_STATUS_ORG")
    everyone = slo_of()
    assert everyone["excluded"] == [] and everyone["review"]["pending"] == 2


def test_open_mode_answers_with_the_deployment_s_figures(db_target: str) -> None:
    with TestClient(create_app(db_path=db_target)) as client:
        answer = client.get("/api/system/slo", params={"days": 3})
        assert answer.status_code == 200, answer.text
        assert (answer.json()["scope"], answer.json()["days"]) == ("deployment", 3)
        assert len(answer.json()["daily"]) == 3
        assert client.get("/api/system/slo").json()["days"] == slo.DEFAULT_DAYS
        for days in ("0", "91"):
            assert client.get("/api/system/slo", params={"days": days}).status_code == 422
        refused = client.get("/api/system/slo", params={"days": MARK})
        assert refused.status_code == 422
        assert MARK not in refused.text  # an error repeats no value it was sent
