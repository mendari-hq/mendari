# SPDX-License-Identifier: Apache-2.0
"""The paced driver on a clock the test moves: every wait is virtual, and none is measured."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import closing, suppress
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from queue import Empty
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import httpx

from mendari import AuditStore
from tests.support import bench_data, bench_mounted
from tests.support import e7_soak_driver as soak
from tests.support.bench_data import JSON
from tests.support.bench_scale_limits import Limits
from tests.support.child_env import measured
from tests.support.e7_soak import Observation, Offer, Plan, Sample
from tests.support.e7_soak_driver import Driven, Event, Inbox, drive
from tests.support.e7_soak_plan import MINUTE, NS, Minute

MIB = 1 << 20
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
def mounted() -> Iterator[bench_mounted.Prepared]:
    with (
        patch.dict(os.environ, measured({}), clear=True),
        bench_mounted.prepare(
            bench_mounted.Recipe(200), "sqlite", limits=Limits(1024, 256, 128, 120)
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


def test_a_development_run_keeps_the_mix_the_jobs_and_both_chains(
    clone: bench_mounted.Copy, capsys: pytest.CaptureFixture[str]
) -> None:
    # As fast as any machine could be found to be: the fixture's whole load, whose hot owner
    # decides more often than a person's allowance holds at once and so needs it to refill.
    made = soak.development(clone, Fraction(1000), 5, clock=Virtual())
    assert made["checks_ok"], made["failures"]
    assert made["mode"] == "development" and made["clock"] == "virtual"
    assert made["qualifying"] is made["observed_soak"] is False and made["reconciled"]
    assert made["offered"] == made["answered"] == made["counts"]["work"] == 300
    assert made["capacity"]["bounded_by_fixture"]
    minutes = made["score"]["minutes"]
    assert minutes[0]["jobs"] == ["integration", "retention", "checkpoint"]
    sizes = [m["sample"]["engine_events"] for m in minutes]
    assert sizes == sorted(sizes) and sizes[-1] > clone.fixture["engine"]["events"]
    with closing(sqlite3.connect(Path(clone.target).as_uri() + "?mode=ro", uri=True)) as db:
        swept = "SELECT count(*) FROM audit_events WHERE event = 'retention.purged'"
        assert db.execute(swept).fetchone() == (1,)
    text = bench_data.encoded(made).decode() + "".join(capsys.readouterr())
    for marker in ("E7-SYNTHETIC", "e7-00", "cookie", "user:", "request_id", clone.target):
        assert marker not in text


def planted(clone: bench_mounted.Copy) -> JSON:
    made = soak.development(clone, SMALL, 5, clock=Virtual(), jobs=False)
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


def test_the_unpaced_control_gives_an_exact_rate_and_its_own_evidence(
    clone: bench_mounted.Copy,
) -> None:
    class Ticks(Virtual):
        def now(self) -> int:
            self.at += NS // 1000
            return self.at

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
