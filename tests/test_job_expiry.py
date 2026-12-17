# SPDX-License-Identifier: Apache-2.0
"""An evaluation job nobody finishes does not hold its cases' ledger lines forever
(docs/engineering-standard.md, statement 11): the upload sweep (`AgentStore.purge_uploads`) fails
a job still running `IDLE_JOB_DAYS` after it was made, with the write `JobStore._fail` makes for
a failed job. Its age counts from `created_at`, since nothing records when it last moved.

What it never ends: a job younger than that, to the millisecond, whatever precision its time was
stored with; a queued, finished or failed job; a row whose time it cannot read. None of those
stops the sweep, and nothing new is chained."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from mendari.core import agent_store, clock
from mendari.core.agent_store import AgentStore
from mendari.evals._job_steps import _CHANGED
from mendari.evals.store_jobs import JobStore
from mendari.server.security_log import InternalError
from tests.test_job_advance_replay import advance, job, keys, stored
from tests.test_job_failure_lines import _emptied, _partly, _set
from tests.test_job_held import held_by_another_call
from tests.test_job_steps import Counted
from tests.test_store_uploads import ORG_A, Store
from tests.test_store_uploads import world as world

MADE = "2026-01-01T00:00:00+00:00"


def _sweep_at(world: Store, at: datetime) -> int:
    with clock.override(utc=lambda: at, monotonic=time.monotonic):
        return AgentStore(world.db).purge_uploads()


def _past_its_days(made: str = MADE) -> datetime:
    return datetime.fromisoformat(made) + timedelta(days=30, milliseconds=1)


def _events(world: Store) -> int:
    with world.db._db.snapshot() as db:
        return int(db.one("SELECT COUNT(*) AS n FROM audit_events")["n"])


@pytest.mark.parametrize(
    "made", [MADE, "2026-01-01T00:00:00.000+00:00", "2026-01-01T00:00:00.250+00:00"]
)
def test_a_running_job_ends_the_millisecond_after_its_thirtieth_day(
    world: Store, monkeypatch: pytest.MonkeyPatch, made: str
) -> None:
    assert agent_store.IDLE_JOB_DAYS == 30
    ident = _partly(world, monkeypatch)
    _set(world, ident, created_at=made)
    before, events = stored(world, ident), _events(world)
    assert len(json.loads(before["lines"])) == 1 and before["claim"] is None
    boundary = datetime.fromisoformat(made) + timedelta(days=30)
    assert _sweep_at(world, boundary) == 0
    assert stored(world, ident) == before  # exactly thirty days: still its own
    ended = boundary + timedelta(milliseconds=1)
    assert _sweep_at(world, ended) == 0  # the count stays the uploads'
    row = _emptied(world, ident, 1)
    # What `JobStore._fail` changes, and nothing else: no event, no new key.
    assert {name for name in row if row[name] != before[name]} == {
        "state",
        "error",
        "finished_at",
        "lines",
    }
    assert row["error"] == agent_store.IDLE_JOB_ERROR
    assert row["finished_at"] == ended.isoformat(timespec="milliseconds")
    assert _events(world) == events
    # What every reader is shown is a failed job, which goes no further.
    answer = advance(world, ident, None)
    assert answer.status_code == 200, answer.text
    assert (answer.json()["state"], answer.json()["error"]) == ("failed", row["error"])
    assert stored(world, ident) == row
    assert _sweep_at(world, ended + timedelta(days=1)) == 0 and stored(world, ident) == row


def test_only_a_running_job_ends(world: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """A queued job holds no line, and a finished or failed one has ended already."""
    going = _partly(world, monkeypatch)
    queued, done, failed = (job(world, name=f"router-{n}") for n in range(3))
    assert advance(world, done, "one").json()["done"] == 1
    assert advance(world, done, "two").json()["state"] == "done"
    _set(world, failed, state="failed", error="x", finished_at=MADE)
    for ident in (going, queued, done, failed):
        _set(world, ident, created_at=MADE)
    before = {ident: stored(world, ident) for ident in (queued, done, failed)}
    assert before[queued]["state"] == "queued"
    _sweep_at(world, _past_its_days())
    assert stored(world, going)["state"] == "failed"
    assert {ident: stored(world, ident) for ident in before} == before


@pytest.mark.parametrize(
    "malformed", ["not a time", "2026-01-01T00:00:00", "", "2026-13-01T00:00:00+00:00"]
)
def test_a_row_whose_time_cannot_be_read_neither_stops_nor_stalls_the_sweep(
    world: Store, monkeypatch: pytest.MonkeyPatch, malformed: str
) -> None:
    """A batch of one: every page is read, each once, and the readable rows on either side of
    the one that is not are ended."""
    monkeypatch.setattr(agent_store, "STALE_BATCH", 1)
    jobs = [_partly(world, monkeypatch)] + [job(world, name=f"router-{n}") for n in range(4)]
    for ident in jobs:
        _set(world, ident, state="running", created_at=MADE)
    broken = sorted(jobs)[2]
    _set(world, broken, created_at=malformed)
    kept = stored(world, broken)
    backend = world.db._db
    opened = backend.unchained
    sessions: list[int] = []

    @contextmanager
    def counted(*args: Any, **kw: Any) -> Iterator[Any]:
        sessions.append(1)
        with opened(*args, **kw) as db:
            yield db

    monkeypatch.setattr(backend, "unchained", counted)
    assert _sweep_at(world, _past_its_days()) == 0
    assert len(sessions) <= 2 * len(jobs) + 2
    assert stored(world, broken) == kept
    for ident in jobs:
        if ident != broken:
            assert stored(world, ident)["state"] == "failed", ident
            assert stored(world, ident)["lines"] == "[]"


def test_a_call_holding_the_slice_learns_the_end_it_did_not_write(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The age counts from creation: a slice under way does not keep the job past it. The call
    that holds it fails it no further, and is answered the end that stands."""
    made = Counted(world, monkeypatch)
    ident = made.a_job()
    assert made.advance(ident)["done"] == 1
    held_by_another_call(world, ident)
    _set(world, ident, created_at=MADE)
    _sweep_at(world, _past_its_days())
    row = made.row(ident)
    assert (row["state"], row["lines"], row["claim"]) == ("failed", "[]", None)
    answer = made.jobs._fail(ORG_A, ident, "another-call", "synthetic job error")
    assert (answer["state"], answer["error"]) == ("failed", agent_store.IDLE_JOB_ERROR)
    assert made.row(ident) == row


def test_a_key_left_reserved_on_a_job_that_then_ended_is_refused_as_changed(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process died after it reserved the key and before it settled it. The job ends by age
    meanwhile. The key sent again once its lease ran out finds the job moved, as it does when
    any other write failed it: 409, and never a step of a job that has ended."""
    ident = _partly(world, monkeypatch)

    def crashed(*args: Any, **kw: Any) -> None:
        raise RuntimeError("synthetic interruption before settlement")

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "advance", crashed)
        with pytest.raises(InternalError, match="RuntimeError"):
            advance(world, ident)
    assert [row["state"] for row in keys(world)].count("reserved") == 1
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE idempotency_keys SET lease_until=0 WHERE state='reserved'")
    _set(world, ident, created_at=MADE)
    _sweep_at(world, _past_its_days())
    row = _emptied(world, ident, 1)
    refused = advance(world, ident)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == _CHANGED
    assert stored(world, ident) == row
    fresh = advance(world, ident, "after-the-end")
    assert fresh.status_code == 200 and fresh.json()["error"] == agent_store.IDLE_JOB_ERROR


def test_the_boundary_is_the_engine_s_clock_now(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Made just now, a job is not ended; made thirty days and a second ago, it is."""
    young, old = _partly(world, monkeypatch), job(world, name="router-old")
    now = datetime.now(UTC)
    _set(world, young, created_at=(now - timedelta(days=29)).isoformat(timespec="milliseconds"))
    _set(world, old, state="running")
    _set(world, old, created_at=(now - timedelta(days=30, seconds=1)).isoformat())
    AgentStore(world.db).purge_uploads()
    assert stored(world, young)["state"] == "running"
    assert stored(world, old)["state"] == "failed"
