# SPDX-License-Identifier: Apache-2.0
"""The paced driver on a clock the test moves: every wait is virtual, and none is measured."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import replace
from datetime import datetime, timedelta
from fractions import Fraction
from pathlib import Path
from queue import Empty
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from scripts import bench_mixed, bench_soak
from starlette.testclient import httpx

from mendari import AuditStore
from mendari.core import checkpoint
from mendari.hub.registry import RegistryStore
from tests.support import bench_data, bench_data_engine, bench_mounted
from tests.support import e7_soak_driver as soak
from tests.support.bench_data import JSON
from tests.support.bench_scale_limits import Guard, Limits, Stopped
from tests.support.child_env import measured
from tests.support.e7_mixed_evidence import Effects
from tests.support.e7_soak import Observation, Offer, Plan, Sample
from tests.support.e7_soak_driver import Driven, Event, Inbox, drive
from tests.support.e7_soak_plan import MINUTE, NS, Minute

MIB = 1 << 20
REAL_RSS = soak._rss  # the tests of the mixed control replace it
SMALL = Fraction(5, 9)  # 20 requests a minute


class Virtual:
    """Moves only when no task can: to the next instant the driver or a sleeper waits for."""

    name = "virtual"

    def __init__(self, start: int = 77) -> None:
        self.at, self.moved = start, threading.Condition()
        self.asleep: list[int] = []

    def now(self) -> int:
        return self.at

    def sleep(self, ns: int) -> None:
        with self.moved:
            wake = self.at + ns
            self.asleep.append(wake)
            self.moved.notify_all()
            assert self.moved.wait_for(lambda: self.at >= wake, timeout=120)

    def receive(self, inbox: Inbox, until: int, running: int) -> Event | None:
        while True:
            if not inbox.empty():
                return inbox.get()
            with self.moved:
                if running <= len(self.asleep):
                    self.at = max(self.at, min([until, *self.asleep]))
                    self.asleep = [wake for wake in self.asleep if wake > self.at]
                    self.moved.notify_all()
                    if self.at >= until:
                        return None
                    continue
            # A worker answers, or goes to sleep. The wait only yields to it and times nothing.
            with suppress(Empty):
                return inbox.get(timeout=0.001)


class Stub:
    """Answers at once, or as told, and remembers what it was asked in which order."""

    def __init__(
        self,
        clock: Virtual,
        answer: Callable[[Observation], Observation] = lambda o: o,
        rss: Callable[[int], int] = lambda minute: 100 * MIB,
        change: Callable[[Sample], Sample] = lambda s: s,
    ):
        self.clock, self.answer, self.rss, self.change = clock, answer, rss, change
        self.sent: list[Offer] = []
        self.jobs: list[tuple[int, str]] = []

    def dispatch(self, o: Offer) -> Observation:
        self.sent.append(o)
        now = self.clock.now()
        return self.answer(
            Observation(o.minute, o.slot, o.due_ns, o.operation, o.owner, now, now, 200, True)
        )

    def job(self, name: str, minute: Minute) -> None:
        self.jobs.append((minute.index, name))

    def sample(self, minute: Minute, jobs: tuple[str, ...], violations: set[str]) -> Sample:
        rss = self.rss(minute.index)
        return self.change(
            Sample(
                minute=minute.index,
                at_ns=self.clock.now(),
                engine_events=1000 + minute.index,
                registry_events=1000,
                jobs=jobs,
                fault=None,
                rss_bytes=(rss,),
                peak_bytes=(rss,),
                backlog=0,
                leaked_connections=0,
                abandoned_leases=0,
                violations=tuple(violations),
            )
        )


def small(clock: Virtual, minutes: int = 10, *, jobs: bool = False) -> Plan:
    return Plan(SMALL, start_ns=clock.now(), control_minutes=minutes, jobs=jobs)


def test_every_offer_of_the_plan_is_sent_once_at_its_due_instant_in_due_order() -> None:
    clock = Virtual()
    stub = Stub(clock)
    sent_at: list[int] = []

    def dispatch(offer: Offer) -> Observation:
        sent_at.append(clock.now())
        return stub.dispatch(offer)

    plan = Plan(SMALL, start_ns=clock.now(), control_minutes=35, jobs=False)
    # One worker, so the order the stub sees is the order the driver sent. The probes
    # of the burst at minute 30 share due instants with each other and the mix.
    driven = drive(plan, dispatch, stub, clock=clock, workers=1)
    offers = [offer for i in range(35) for offer in plan.offers(i)]
    assert stub.sent == offers and sent_at == [offer.due_ns for offer in offers]
    assert driven.offered == driven.answered == len(offers)
    assert driven.complete and not driven.stopped and driven.score["checks_ok"]
    assert driven.elapsed_ns == 35 * MINUTE
    assert driven.score["qualified"] is driven.score["observed_soak"] is False


def test_the_jobs_of_each_minute_are_those_that_ran_and_one_that_fails_is_charged() -> None:
    clock = Virtual()
    stub = Stub(clock)
    plan = small(clock, jobs=True)
    driven = drive(plan, stub.dispatch, stub, clock=clock)
    assert driven.score["checks_ok"], driven.score["failures"]
    assert stub.jobs == [(i, name) for i in range(10) for name in plan.minute(i).jobs]
    assert [i for i, name in stub.jobs if name == "retention"] == [0, 5]
    assert [i for i, name in stub.jobs if name == "checkpoint"] == [0]

    def broken(name: str, minute: Minute) -> None:
        if (minute.index, name) == (5, "retention"):
            raise RuntimeError("synthetic failure")

    with patch.object(stub, "job", broken):
        plan = small(clock, jobs=True)
        driven = drive(plan, stub.dispatch, stub, clock=clock)
    assert driven.score["minutes"][5]["failures"] == ["failed_job", "jobs"]
    assert driven.score["failures"] == ["failed_job", "jobs"]


def test_a_stall_moves_no_due_time_and_what_waits_behind_it_is_charged_its_lag() -> None:
    clock = Virtual()
    stub = Stub(clock)
    plan = small(clock, 5)
    stalled = next(iter(plan.offers(1)))

    def dispatch(offer: Offer) -> Observation:
        reply = stub.dispatch(offer)
        if offer == stalled:
            clock.sleep(10 * NS)
            return replace(reply, end_ns=clock.now())
        return reply

    # With a second worker the rest keep their own time.
    driven = drive(plan, dispatch, stub, clock=clock, workers=2)
    assert driven.complete and driven.score["totals"]["work"]["late"] == 0
    assert driven.score["totals"]["work"]["useful"] == 100
    # With one, three offers due in those ten seconds leave late, under their own due times.
    plan = small(clock, 5)
    stalled = next(iter(plan.offers(1)))
    stub.sent.clear()
    driven = drive(plan, dispatch, stub, clock=clock, workers=1)
    assert stub.sent == [offer for i in range(5) for offer in plan.offers(i)]
    assert driven.score["totals"]["work"]["late"] == 3
    assert driven.score["failures"][0] == "decision_p99" and "lag" in driven.score["failures"]


def test_lost_replies_are_charged_whether_the_call_failed_or_never_ended() -> None:
    clock = Virtual()
    stub = Stub(clock)
    plan = small(clock, 5)
    failed, silent = list(plan.offers(1))[3:5]

    def dispatch(offer: Offer) -> Observation:
        if offer == failed:
            raise ConnectionError("synthetic private text")
        if offer == silent:
            clock.sleep(20 * MINUTE)
        return stub.dispatch(offer)

    clock_end = clock.now() + 60 * MINUTE
    driven = drive(plan, dispatch, stub, clock=clock)
    cells = driven.score["minutes"][1]["cells"]["work"]
    assert (cells["scheduled"], cells["observed"], cells["useful"]) == (20, 19, 18)
    assert cells["outcome"] == cells["missing"] == 1
    assert {"missing", "outcome"} <= set(driven.score["failures"])
    assert (driven.offered, driven.answered) == (100, 98)
    assert not driven.complete and "synthetic private" not in str(driven)
    with clock.moved:  # let the one worker still asleep end
        clock.at = clock_end
        clock.moved.notify_all()


def test_an_offer_whose_deadline_passed_before_a_worker_was_free_is_never_sent() -> None:
    clock = Virtual()
    stub = Stub(clock)
    plan = small(clock, 5)
    first = next(iter(plan.offers(0)))

    def dispatch(offer: Offer) -> Observation:
        reply = stub.dispatch(offer)
        if offer == first:
            clock.sleep(30 * NS)
        return reply

    driven = drive(plan, dispatch, stub, clock=clock, workers=1, deadline_ns=10 * NS)
    # Those due in the first twenty seconds were already past theirs at the thirtieth.
    assert driven.offered == 100 and driven.answered == len(stub.sent) < 100
    missing = driven.score["totals"]["work"]["missing"]
    assert missing == 100 - driven.answered > 0
    assert not driven.score["checks_ok"]


def test_some_minutes_alone_are_sent_at_their_own_instants_and_never_make_a_whole_run() -> None:
    plan = small(Virtual())
    clock = Virtual(plan.minute(3).start_ns - NS)
    stub = Stub(clock)
    driven = drive(plan, stub.dispatch, stub, clock=clock, only=range(3, 5))
    assert stub.sent == [*plan.offers(3), *plan.offers(4)]
    minutes = driven.score["minutes"]
    assert [m["minute"] for m in minutes if not m["failures"]] == [3, 4]
    assert len(minutes) == plan.total_minutes and not driven.complete
    for wrong in (range(0), range(3, 11), range(0, 4, 2)):
        with pytest.raises(ValueError, match="invalid minutes"):
            drive(plan, stub.dispatch, stub, clock=clock, only=wrong)


@pytest.mark.parametrize("after", [1, 50])
def test_an_early_stop_charges_every_slot_never_sent(after: int) -> None:
    clock = Virtual()
    stub = Stub(clock)
    stop = threading.Event()

    def dispatch(offer: Offer) -> Observation:
        reply = stub.dispatch(offer)
        if len(stub.sent) == after:
            stop.set()
        return reply

    driven = drive(small(clock), dispatch, stub, clock=clock, stop=stop)
    work = driven.score["totals"]["work"]
    assert driven.stopped and not driven.complete and driven.offered == after
    assert (work["scheduled"], work["useful"], work["missing"]) == (200, after, 200 - after)
    assert len(driven.score["minutes"]) == 10
    assert {"missing", "missing_sample"} <= set(driven.score["failures"])


@pytest.mark.parametrize(("violation", "fault"), [("foreign", "misrouted"), ("lost", "unverified")])
def test_one_answer_for_another_owner_or_one_lost_effect_fails(violation: str, fault: str) -> None:
    clock = Virtual()
    plan = small(clock, 5)
    target = list(plan.offers(2))[7]

    def wrong(o: Observation) -> Observation:
        if (o.minute, o.slot) != (target.minute, target.slot):
            return o
        return replace(o, owner=o.owner + 1) if violation == "foreign" else replace(o, useful=False)

    stub = Stub(clock, wrong)
    assert fault in drive(plan, stub.dispatch, stub, clock=clock).score["failures"]
    stub = Stub(clock, change=lambda s: replace(s, violations=(violation,)))
    driven = drive(small(clock, 5), stub.dispatch, stub, clock=clock)
    assert driven.score["failures"] == [violation]


@pytest.mark.parametrize(("extra", "failures"), [(0, []), (2, ["rss_growth"])])
def test_memory_may_end_ten_percent_and_sixteen_mib_over_its_start(
    extra: int, failures: list[str]
) -> None:
    clock = Virtual()
    grown = 100 * MIB * 11 // 10 + 16 * MIB + extra
    stub = Stub(clock, rss=lambda minute: 100 * MIB if minute < 30 else grown)
    plan = Plan(SMALL, start_ns=clock.now(), control_minutes=65, jobs=False)
    driven = drive(plan, stub.dispatch, stub, clock=clock)
    assert driven.score["failures"] == failures


def test_a_sample_that_cannot_be_taken_is_missing_and_stops_nothing() -> None:
    clock = Virtual()

    def refuse(sample: Sample) -> Sample:
        if sample.minute == 2:
            raise OSError("synthetic")
        return sample

    stub = Stub(clock, change=refuse)
    driven = drive(small(clock, 5), stub.dispatch, stub, clock=clock)
    assert driven.score["failures"] == ["missing_sample"] and driven.answered == 100


def test_the_plan_takes_the_sixty_percent_and_the_fixture_bounds_the_rate() -> None:
    for minutes in soak.DEVELOPMENT_MINUTES:
        fast = soak.development_plan(Fraction(1000, 7), minutes)
        assert sum(fast.minute(i).workload for i in range(minutes)) == soak.MOST_OFFERS
        slow = soak.development_plan(Fraction(5, 9), minutes)
        assert [slow.minute(i).workload for i in range(minutes)] == [20] * minutes
        assert slow.capacity == Fraction(5, 9)
    for minutes in (0, 1, 7, 15, 360):
        with pytest.raises(ValueError):
            soak.development_plan(Fraction(5, 9), minutes)


def test_only_a_whole_profile_on_the_real_clock_would_be_an_observed_soak() -> None:
    driven = Driven({"failures": []}, 0, 0, False, True, 1)
    profile = Plan(SMALL, hours=6)
    control = Plan(SMALL, control_minutes=5)
    real, virtual = soak.Monotonic(), Virtual()

    def observed(plan: Plan, clock: soak.Clock, run: Driven = driven) -> bool:
        made = soak.report(run, SMALL, plan, clock, {})
        assert made["qualifying"] is False
        return bool(made["observed_soak"])

    assert observed(profile, real)
    assert not observed(control, real) and not observed(profile, virtual)
    assert not observed(profile, real, replace(driven, complete=False))
    for run, counts in ((replace(driven, complete=False), {}), (driven, None)):
        assert not soak.report(run, SMALL, control, real, counts)["checks_ok"]


def test_the_real_clock_returns_what_is_in_first_and_never_early() -> None:
    clock, inbox = soak.Monotonic(), Inbox()
    event = soak.Worked()
    inbox.put(event)
    assert clock.receive(inbox, clock.now() - 1, 0) is event
    assert clock.receive(inbox, clock.now() - 1, 0) is None
    until = clock.now() + NS // 50
    while clock.receive(inbox, until, 0) is not None or clock.now() < until:
        pass
    assert clock.now() >= until


# -- the mixed control, on a private SQLite copy -----------------------------------------------


@pytest.fixture(scope="module")
def mounted(request: pytest.FixtureRequest) -> Iterator[bench_mounted.Prepared]:
    with (
        patch.dict(os.environ, measured({}), clear=True),
        bench_mounted.prepare(
            bench_mounted.Recipe(200),
            "sqlite",
            limits=Limits(1024, 256, 128, 120),
            layout=request.config.pluginmanager.get_plugin("layout-hook"),
        ) as trial,
    ):
        yield trial


@pytest.fixture
def clone(
    mounted: bench_mounted.Prepared, monkeypatch: pytest.MonkeyPatch
) -> Iterator[bench_mounted.Copy]:
    for name in list(os.environ):
        if name.startswith(bench_data.SETTINGS):
            monkeypatch.delenv(name)
    # The suite's own process is larger than a serving one and is not what is judged here.
    monkeypatch.setattr(soak, "_rss", lambda: 100 * MIB)
    monkeypatch.setattr(soak, "peak_bytes", lambda: 100 * MIB)
    with mounted.copy() as db:
        yield db


def rows(clone: bench_mounted.Copy, sql: str, *arguments: object) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(Path(clone.target).as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql, arguments).fetchall()


def changed(clone: bench_mounted.Copy, sql: str, *arguments: object) -> int:
    with closing(sqlite3.connect(clone.target)) as db, db:
        return db.execute(sql, arguments).rowcount


def test_a_development_run_keeps_the_mix_the_jobs_and_both_chains(
    clone: bench_mounted.Copy,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ended = jobs_ended(monkeypatch)
    inputs = "SELECT decision_id FROM decision_inputs"
    days = timedelta(days=bench_data_engine.DAYS)
    cut = max(datetime.fromisoformat(clone.fixture[p]["cut_utc"]) for p in bench_data.PROFILES)
    old = set(rows(clone, inputs + " WHERE created_at < ?", (cut - days).isoformat()))
    kept = set(rows(clone, inputs)) - old
    recorded = set(rows(clone, "SELECT seq FROM audit_checkpoints"))
    signed = set(rows(clone, "SELECT day FROM checkpoint_statements"))
    assert old and kept
    # As fast as any machine could be found to be: the fixture's whole load, whose hot owner
    # decides more often than a person's allowance holds at once and so needs it to refill.
    made = soak.development(clone, Fraction(1000), 5, clock=Virtual())
    assert made["checks_ok"], made["failures"]
    assert made["mode"] == "development" and made["clock"] == "virtual"
    assert made["qualifying"] is made["observed_soak"] is False and made["reconciled"]
    assert made["offered"] == made["answered"] == made["counts"]["work"] == 300
    assert made["capacity"]["bounded_by_fixture"]
    assert ended == [("integration", "retention", "checkpoint"), *[("integration",)] * 4]
    minutes = made["score"]["minutes"]
    sizes = [m["sample"]["engine_events"] for m in minutes]
    assert sizes == sorted(sizes) and sizes[-1] > clone.fixture["engine"]["events"]
    # What each job left in the file, whatever it said of itself. Retention: one sweep, which
    # removed exactly the inputs that were due.
    swept = "SELECT count(*) FROM audit_events WHERE event = 'retention.purged'"
    assert rows(clone, swept) == [(1,)]
    left = set(rows(clone, inputs))
    assert not old & left and kept <= left
    # A checkpoint: one more, of an event of this run, and the day's statement, signed.
    counts = made["counts"]
    new = set(rows(clone, "SELECT seq FROM audit_checkpoints")) - recorded
    assert [counts["engine_ready"] < seq < counts["engine_end"] for (seq,) in new] == [True]
    ((day, seq, statement),) = (
        row
        for row in rows(clone, "SELECT day, seq, statement FROM checkpoint_statements")
        if row[:1] not in signed
    )
    assert {(seq,)} == new and json.loads(str(statement))["date"] == day
    key = clone.engine.signer("checkpoint").public_key()
    assert checkpoint.problem(json.loads(str(statement)), key) is None
    # Integration: both logs signed larger cuts between the first request and the last drain.
    for prefix, profile in (("", "engine"), ("hub_", "registry")):
        first, last = (counts[f"{profile}_{at}"] + 2 for at in ("ready", "end"))
        grown = f"SELECT count(*) FROM {prefix}log_heads WHERE size > ? AND size < ?"
        ((cuts,),) = rows(clone, grown, first, last)
        assert isinstance(cuts, int) and cuts >= 3, profile
    text = bench_data.encoded(made).decode() + "".join(capsys.readouterr())
    for marker in ("E7-SYNTHETIC", "e7-00", "cookie", "user:", "request_id", clone.target):
        assert marker not in text


def planted(clone: bench_mounted.Copy, *, jobs: bool = False) -> JSON:
    made = soak.development(clone, SMALL, 5, clock=Virtual(), jobs=jobs)
    assert not made["checks_ok"] and not made["reconciled"]
    assert "unreconciled" in made["failures"]
    return made


def test_a_planted_read_of_another_owners_queue_fails_the_report(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, changed = TestClient.send, False

    def swap(self: TestClient, request: httpx.Request, **kwargs: object) -> httpx.Response:
        nonlocal changed
        answer = sent(self, request, **kwargs)  # type: ignore[arg-type]
        if request.url.path != "/api/review":
            return answer
        page = answer.json()
        page[0]["org"], changed = "e7-01", True
        return httpx.Response(200, headers=answer.headers, request=request, json=page)

    monkeypatch.setattr(TestClient, "send", swap)
    assert "outcome" in planted(clone)["failures"]
    assert changed


def test_a_decision_lost_after_its_answer_fails_the_report(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    finish = soak.Lane.finish

    def lose(self: soak.Lane) -> dict[str, int]:
        with AuditStore(clone.target, phi=clone.engine.phi) as store:
            assert store.backend == "sqlite"
        with closing(sqlite3.connect(clone.target)) as db, db:
            last = "(SELECT id FROM decisions ORDER BY rowid DESC LIMIT 1)"
            assert db.execute(f"DELETE FROM decisions WHERE id = {last}").rowcount == 1
        return finish(self)

    monkeypatch.setattr(soak.Lane, "finish", lose)
    made = planted(clone)
    # Every request was good when it was answered. Only the last comparison can tell.
    assert made["failures"] == ["unreconciled"] and made["score"]["checks_ok"]


def jobs_ended(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Each minute's jobs as the witness was told them: the score keeps only the plan's."""
    ended, sample = [], soak.Lane.sample

    def told(
        self: soak.Lane, minute: Minute, jobs: tuple[str, ...], violations: set[str]
    ) -> Sample:
        ended.append(jobs)
        return sample(self, minute, jobs, violations)

    monkeypatch.setattr(soak.Lane, "sample", told)
    return ended


def test_a_sweep_that_takes_another_input_than_the_one_due_is_a_failed_job(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    purge = AuditStore.purge

    def wrong(self: AuditStore, days: int, **kwargs: object) -> JSON:
        ends = "SELECT decision_id, created_at FROM decision_inputs ORDER BY created_at {} LIMIT 1"
        ((due, old),), ((fresh, new),) = (rows(clone, ends.format(o)) for o in ("ASC", "DESC"))
        # The same number go, and nothing overdue is left: only which one went is wrong.
        for item, at in ((due, new), (fresh, old)):
            redated = "UPDATE decision_inputs SET created_at = ? WHERE decision_id = ?"
            assert changed(clone, redated, at, item) == 1
        return purge(self, days, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(AuditStore, "purge", wrong)
    the_sweep_fails(clone, monkeypatch)


def test_a_sweep_whose_event_names_another_decision_is_a_failed_job(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    take = Effects.take

    def misnamed(self: Effects, *kinds: str, registry: bool = False) -> list[JSON]:
        found = take(self, *kinds, registry=registry)
        for event in found:
            if event["event"] == "input.purged":
                event["decision_id"] = "0" * 12
                break
        return found

    monkeypatch.setattr(Effects, "take", misnamed)
    the_sweep_fails(clone, monkeypatch)


def the_sweep_fails(clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch) -> None:
    ended = jobs_ended(monkeypatch)
    made = planted(clone, jobs=True)
    assert "failed_job" in made["score"]["minutes"][0]["failures"]
    assert ended[0] == ("integration", "checkpoint")


@pytest.mark.parametrize("short", ["unsigned", "stale"])
def test_a_checkpoint_not_signed_or_not_of_the_newest_head_is_a_failed_job(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch, short: str
) -> None:
    if short == "unsigned":
        record = AuditStore.record_checkpoint
        monkeypatch.setattr(
            AuditStore, "record_checkpoint", lambda s, signer: {**record(s), "signed": None}
        )
    else:
        monkeypatch.setattr(RegistryStore, "checkpoint", lambda s: {"head": "0" * 64})
    ended = jobs_ended(monkeypatch)
    made = soak.development(clone, SMALL, 5, clock=Virtual())
    assert made["reconciled"] and made["failures"] == ["failed_job", "jobs"]
    assert ended[0] == ("integration", "retention")


# What each sample reads of the process and its files, against one lane at rest.


@contextmanager
def lane(clone: bench_mounted.Copy) -> Iterator[tuple[soak.Lane, Callable[[], Sample]]]:
    """One declared decision behind the lane, sent at the end if the test did not."""
    from tests.support.e7_mixed import mixed

    clock = Virtual()
    plan = small(clock, 5)
    offer = next(o for o in plan.offers(0) if o.operation == "decision")
    declared = replace(offer, due_ns=offer.due_ns - plan.start_ns)
    with mixed(clone, [declared], clock_ns=clock.now) as trial:
        made = soak.Lane(trial, clone, plan, clock)
        with made.serving():
            yield made, lambda: made.sample(plan.minute(0), (), set())
            if trial._offers:
                made.dispatch(offer)
            made.finish()


def test_a_sample_at_rest_is_clean_and_carries_the_process_own_memory(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    with lane(clone) as (_, sample):
        rest = sample()
        assert (rest.backlog, rest.leaked_connections, rest.abandoned_leases) == (0, 0, 0)
        assert rest.violations == ()
        monkeypatch.setattr(soak, "_rss", lambda: 300 * MIB)
        assert sample().rss_bytes == sample().peak_bytes == (300 * MIB,)
        monkeypatch.setattr(soak, "peak_bytes", lambda: 400 * MIB)
        assert (sample().rss_bytes, sample().peak_bytes) == ((300 * MIB,), (400 * MIB,))


def test_the_resident_size_is_this_process_own_in_bytes() -> None:
    now = REAL_RSS()
    # The counters a kernel answers from may trail each other a little. Never by a tenth.
    assert 4 * MIB < now < bench_data.peak_bytes() * 11 // 10


def test_an_event_no_log_has_signed_yet_is_backlog_until_integration(
    clone: bench_mounted.Copy,
) -> None:
    with lane(clone) as (made, sample):
        before = sample()
        (declared,) = made.trial._offers
        made.dispatch(replace(declared, due_ns=declared.due_ns + made.plan.start_ns))
        after = sample()
        assert after.engine_events - before.engine_events == after.backlog == 1
        made.job("integration", made.plan.minute(0))
        assert sample().backlog == 0


def test_handles_on_the_database_beyond_what_the_pools_keep_are_leaks(
    clone: bench_mounted.Copy,
) -> None:
    with lane(clone) as (made, sample):
        assert 0 < soak._descriptors().count(made.database) <= made.kept
        with closing_all() as held:
            # Counted, not computed: SQLite gives a new handle a descriptor a closed one left.
            while soak._descriptors().count(made.database) < made.kept + 2:
                assert len(held) < made.kept + 2
                held.append(sqlite3.connect(clone.target))
                held[-1].execute("SELECT count(*) FROM hub_sites").fetchone()
            assert sample().leaked_connections == 2


@contextmanager
def closing_all() -> Iterator[list[sqlite3.Connection]]:
    held: list[sqlite3.Connection] = []
    try:
        yield held
    finally:
        for connection in held:
            connection.close()


def test_a_reservation_nobody_ends_is_an_abandoned_lease(clone: bench_mounted.Copy) -> None:
    with lane(clone) as (_, sample):
        names = [str(row[1]) for row in rows(clone, "PRAGMA table_info(idempotency_keys)")]
        copied = ", ".join("'planted'" if n == "key_hash" else n for n in names)
        plant = (
            f"INSERT INTO idempotency_keys ({', '.join(names)}) SELECT {copied} "
            "FROM idempotency_keys WHERE state = 'reserved' LIMIT 1"
        )
        assert changed(clone, plant) == 1
        assert sample().abandoned_leases == 1
        assert changed(clone, "DELETE FROM idempotency_keys WHERE key_hash = 'planted'") == 1
        assert sample().abandoned_leases == 0


@pytest.mark.parametrize(
    ("limits", "violation"),
    [(Limits(1024, 1, 1, 120), "scratch"), (Limits(1024, 256, 2**30, 120), "disk")],
)
def test_files_or_a_disk_past_their_limit_are_violations(
    clone: bench_mounted.Copy, limits: Limits, violation: str
) -> None:
    with lane(clone) as (made, sample):
        made.clone = replace(clone, guard=Guard(clone.guard.root, limits))
        assert sample().violations == (violation,)


def test_descriptors_far_beyond_those_at_the_start_are_a_violation(
    clone: bench_mounted.Copy,
) -> None:
    with lane(clone) as (_, sample):
        held = [os.open(os.devnull, os.O_RDONLY) for _ in range(soak.DESCRIPTORS + 16)]
        try:
            assert sample().violations == ("descriptors",)
        finally:
            for descriptor in held:
                os.close(descriptor)
        assert sample().violations == ()


class Ticks(Virtual):
    """Each reading is a millisecond after the one before."""

    def now(self) -> int:
        self.at += NS // 1000
        return self.at


def test_the_unpaced_control_gives_an_exact_rate_and_its_own_evidence(
    clone: bench_mounted.Copy,
) -> None:
    rate, control = soak.measure(clone, Ticks())
    # Three readings a request: the trial's own two, and the one after its evidence.
    assert isinstance(rate, Fraction) and rate == Fraction(1000, 3)
    assert control["counts"]["work"] == 100 and control["qualifying"] is False


# -- the command -------------------------------------------------------------------------------

LIMITS = [
    *("--rss-mib", "1024", "--scratch-mib", "128"),
    *("--reserve-mib", "256", "--worker-seconds", "420"),
]


@pytest.mark.parametrize(
    ("options", "setting"),
    [
        (["--minutes", "5", *LIMITS], "DATABASE_URL"),
        (["--minutes", "5", *LIMITS], "MENDARI_DB"),
        (["--minutes", "7", *LIMITS], None),
        (["--minutes", "60", *LIMITS], None),
        (["--hours", "6", *LIMITS], None),
        (["--minutes", "10", *LIMITS], None),  # a worker would be stopped before its end
        (["--minutes", "5", "--target", "synthetic-private-setting", *LIMITS], None),
        (["--minutes", "5", *LIMITS[:-2]], None),
    ],
)
def test_the_command_refuses_before_creating_anything(
    tmp_path: Path, options: list[str], setting: str | None
) -> None:
    env = measured({"TMPDIR": str(tmp_path)})
    if setting:
        env[setting] = "synthetic-private-setting"
    result = subprocess.run(
        [sys.executable, "scripts/bench_soak.py", *options],
        cwd=bench_data.ROOT,
        env=env,
        timeout=120,
        capture_output=True,
        text=True,
    )
    assert result.returncode and result.stdout == ""
    assert result.stderr.strip() in ("soak trial refused", "soak trial incomplete")
    assert not list(tmp_path.iterdir())


def refused(reason: str, minutes: int = 5, seconds: int = 420, seed: int = 41) -> None:
    with pytest.raises(ValueError, match=reason):
        bench_soak.run(Limits(1024, 128, 256, seconds), minutes, seed, True)


def test_each_refusal_of_the_command_stands_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(bench_data.SETTINGS):
            monkeypatch.delenv(name)
    clean = ("0" * 40, False)
    monkeypatch.setattr(bench_mounted, "_checkout", lambda: clean)

    def reached(*_: object, **__: object) -> None:
        raise ValueError("reached the fixture")

    monkeypatch.setattr(bench_mounted, "prepare", reached)
    refused("reached the fixture")
    refused("reached the fixture", 10, 660)
    refused("needs the paced minutes", 10, 659)
    refused("needs the paced minutes", 5, 359)
    refused("invalid development run", 15, 5000)
    refused("invalid development run", seed=42)
    for setting in ("DATABASE_URL", "MENDARI_DB"):
        with monkeypatch.context() as inherited:
            inherited.setenv(setting, "synthetic-private-setting")
            refused("inherited settings")
    monkeypatch.setattr(bench_mounted, "_checkout", lambda: ("0" * 40, True))
    refused("a clean revision")


@pytest.fixture
def command(
    mounted: bench_mounted.Prepared, monkeypatch: pytest.MonkeyPatch
) -> bench_mounted.Prepared:
    """The command's own code on this module's fixture, from a checkout said to be clean."""
    for name in list(os.environ):
        if name.startswith(bench_data.SETTINGS):
            monkeypatch.delenv(name)
    commit = bench_mounted._checkout()[0]
    monkeypatch.setattr(bench_mounted, "_checkout", lambda: (commit, False))

    @contextmanager
    def prepare(
        recipe: bench_mounted.Recipe, backend: str, *, limits: Limits
    ) -> Iterator[bench_mounted.Prepared]:
        assert (recipe, backend) == (mounted.recipe, "sqlite")
        yield mounted

    monkeypatch.setattr(bench_mounted, "prepare", prepare)
    return mounted


def test_a_fresh_worker_measures_the_capacity_and_a_failed_one_is_no_report(
    command: bench_mounted.Prepared,
) -> None:
    # The real interpreter, pipe, network ban and limits. Its rate is this machine's: any will do.
    source = bench_soak._code()
    made = bench_soak._stage(command, source, {"stage": "capacity"})
    assert set(made) == {"capacity", "control", "peak_rss_bytes"}
    assert Fraction(*made["capacity"]) > 0 and made["peak_rss_bytes"] > MIB
    assert made["control"]["counts"]["work"] == 100
    with pytest.raises(Stopped, match="request-worker"):
        bench_soak._stage(command, source, {"stage": "paced", "capacity": [1, 1], "minutes": 7})
    with pytest.raises(Stopped, match="request-worker"):
        bench_soak._stage(command, "0" * 64, {"stage": "capacity"})


class InProcess:
    """`Guard.run` with the worker's code in this process, on a clock that waits for nobody."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, clocks: Sequence[Virtual]):
        self.patch, self.clocks = monkeypatch, iter(clocks)
        self.requests: list[JSON] = []

    def __call__(self, guard: Guard, args: Sequence[str], **given: object) -> bytes:
        raw, env = given["request"], given["env"]
        assert args[0] == sys.executable and isinstance(raw, bytes) and isinstance(env, dict)
        self.requests.append(json.loads(raw))
        clock = next(self.clocks)
        with self.patch.context() as worker:
            worker.setenv("TMPDIR", env["TMPDIR"])
            worker.setattr(soak, "Monotonic", lambda: clock)
            # A fresh worker's memory is what is judged, not the suite's.
            worker.setattr(soak, "_rss", lambda: 100 * MIB)
            for module in (soak, bench_data):
                worker.setattr(module, "peak_bytes", lambda: 100 * MIB)
            return bench_data.encoded(bench_soak._observe(json.loads(raw)))


def test_the_command_measures_then_paces_and_prints_one_report(
    command: bench_mounted.Prepared,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker = InProcess(monkeypatch, [Ticks(), Virtual()])
    started = Guard.run

    def run(guard: Guard, args: Sequence[str], **given: object) -> bytes:
        if args[-1] == bench_soak.WORKER:
            return worker(guard, args, **given)
        return started(guard, args, **given)  # type: ignore[arg-type]

    monkeypatch.setattr(Guard, "run", run)
    monkeypatch.setattr(sys, "argv", ["bench_soak.py", "--minutes", "5", *LIMITS])
    with pytest.raises(SystemExit) as ended:
        bench_soak.main()
    out, err = capsys.readouterr()
    made = json.loads(out)
    assert made["checks_ok"], made["failures"]
    assert ended.value.code == 0 and not err and out.count("\n") == 1
    first, second = worker.requests
    assert first["stage"] == "capacity" and second["stage"] == "paced"
    # The measured rate, exactly, is what the second stage was given and what the report says.
    assert second["capacity"] == made["capacity"]["measured"] == [1000, 3]
    assert (second["minutes"], second["seed"], second["jobs"]) == (5, 41, True)
    assert made["offered"] == made["answered"] == soak.MOST_OFFERS and made["reconciled"]
    assert made["control"]["counts"]["work"] == 100
    assert made["qualifying"] is made["observed_soak"] is False
    assert made["revision"] == bench_mounted._checkout()[0]
    assert made["source"] == bench_soak._code()
    assert made["limits"]["worker_seconds"] == 420 and made["peak_rss_bytes"] == 100 * MIB
    assert len(out) < bench_soak.MAX_BYTES


def test_a_report_whose_checks_failed_is_printed_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    given: list[object] = []

    def run(*arguments: object) -> JSON:
        given.extend(arguments)
        return {"checks_ok": False}

    monkeypatch.setattr(bench_soak, "run", run)
    options = ["--minutes", "10", "--seed", "4101", "--jobs", "off", *LIMITS]
    monkeypatch.setattr(sys, "argv", ["bench_soak.py", *options])
    with pytest.raises(SystemExit) as ended:
        bench_soak.main()
    assert ended.value.code == 1 and json.loads(capsys.readouterr().out) == {"checks_ok": False}
    assert given == [Limits(1024, 128, 256, 420), 10, 4101, False]


@pytest.mark.parametrize("changed_file", ["database", "witness"])
def test_a_worker_refuses_a_copy_changed_since_its_parent_checked_it(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch, changed_file: str
) -> None:
    monkeypatch.setenv("TMPDIR", str(clone.guard.root))
    request = {
        "fixture": clone.fixture,
        "checks": clone.checks,
        "database": bench_mixed._digest(Path(clone.target)),
        "witness": bench_mixed._digest(clone.queue),
        "source": bench_soak._code(),
        "limits": {"rss_mib": 1024, "scratch_mib": 256, "reserve_mib": 128, "worker_seconds": 120},
    }
    assert bench_soak._borrow(request).target == clone.target
    with Path(clone.target if changed_file == "database" else clone.queue).open("ab") as file:
        file.write(b"\n")
    with pytest.raises(ValueError, match="changed mounted worker input"):
        bench_soak._borrow(request)
