# SPDX-License-Identifier: Apache-2.0
"""What turns a soak's evidence into its failures. The servers and the pacing are stand-ins that
answer well, and each test spoils one thing: a soak that says nothing of it would qualify."""

from __future__ import annotations

import json
import os
import signal
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core import tenancy
from mendari.providers.base import Metered
from tests.conftest import postgres_target
from tests.support import bench_data as bench
from tests.support import bench_scale_service as service_module
from tests.support import bench_scale_soak as soak
from tests.support.bench_data_fixture import Scenario
from tests.support.bench_scale_service import Service, _Fault, _Job, _Server
from tests.support.e7_soak_driver import Driven
from tests.support.e7_soak_plan import FAULTS, Minute, Offer, Plan

JSON = dict[str, Any]
Change = Callable[["Stage"], None]
REQUEST: JSON = {
    "speed": 1,
    "hours": 6,
    "seed": 41,
    "jobs": True,
    "control_minutes": None,
    "workers": 7,
    "processes": 2,
    "capacity_seconds": 1,
    "drain_seconds": 1,
    "room_bytes": 2**60,
}


@pytest.fixture
def service(tmp_path: Path) -> Iterator[Service]:
    engine, registry = (Scenario(bench.Recipe(profile, 200, 41)) for profile in bench.PROFILES)
    made = Service(
        str(tmp_path / "store.db"),
        "unused",
        engine,
        registry,
        tmp_path,
        processes=2,
        jobs=True,
        reserve_bytes=0,
    )
    made.people[0, "reviewer"] = {}
    yield made
    made.ledger.close()


class Stage:
    """One whole soak or drill in which everything goes well, until a test changes it."""

    def __init__(self, service: Service, folder: Path, patch: pytest.MonkeyPatch) -> None:
        self.service, self.folder = service, folder
        self.asked: list[JSON] = []  # of the pacing, each time
        self.failures: list[str] = []  # of the score
        self.minute_failures: list[str] = []  # of each fault's minute
        self.over = False
        self.complete = True
        self.reconciled = True
        self.settled = {"confirmed": True, "pending": 0}
        self.flat: set[str] = set()  # violations seen flat out, and by the last drain
        self.left: set[str] = set()
        self.drains = 0

        @contextmanager
        def serving(processes: int) -> Iterator[None]:
            yield

        def flat_out(*_: Any) -> tuple[Fraction, JSON]:
            service.violations |= self.flat
            return Fraction(100), {"useful": 100, "refused": 0}

        def drain(_: float) -> None:
            self.drains += 1
            if self.drains > 1:
                service.violations |= self.left

        patch.setattr(service, "serving", serving)
        patch.setattr(service, "stored", lambda: 0)
        patch.setattr(service, "drain", drain)
        patch.setattr(soak, "_service", lambda *_: service)
        patch.setattr(soak, "flat_out", flat_out)
        patch.setattr(soak, "drive", self._drive)
        patch.setattr(soak, "_finished", lambda *_: {"reconciled": self.reconciled})

    def _drive(self, plan: Plan, dispatch: Any, witness: Any, **asked: Any) -> Driven:
        self.asked.append(asked)
        only = asked.get("only") or range(plan.total_minutes)
        pairs = []
        for i in only:
            name = plan.minute(i).fault
            if name:
                self.service.faults.append(_Fault(name, **self.settled))  # type: ignore[arg-type]
            if name == "stalled_row":
                pairs.append({"minute": i, "over": self.over})
        minutes = [
            {"minute": i, "failures": self.minute_failures if plan.minute(i).fault else []}
            for i in range(plan.total_minutes)
        ]
        score = {"failures": self.failures, "minutes": minutes, "isolation": {"pairs": pairs}}
        return Driven(score, 9, 9, False, self.complete, 1)

    def soak(self, **change: Any) -> JSON:
        return soak._soak({**REQUEST, **change}, self.folder)

    def drill(self) -> JSON:
        return soak._drill(REQUEST, self.folder)


@pytest.fixture
def stage(service: Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Stage:
    return Stage(service, tmp_path, monkeypatch)


def test_a_soak_in_which_nothing_is_wrong_has_no_failure(stage: Stage) -> None:
    found = stage.soak()
    assert found["failures"] == [] and found["observed_soak"] is True
    assert [f["fault"] for f in found["faults"]] == list(FAULTS)
    asked = stage.asked[0]
    assert asked["processes"] == 2 and asked["workers"] == 7  # both servers' memory is held
    assert json.loads((stage.folder / "driven.json").read_bytes())["score"]["failures"] == []


SPOILED: list[tuple[str, Any, str]] = [
    ("reconciled", False, "unreconciled"),
    ("settled", {"confirmed": False, "pending": 0}, "unconfirmed_fault"),
    ("settled", {"confirmed": True, "pending": 1}, "unconfirmed_fault"),
    ("left", {"lost"}, "lost"),
    ("left", {"failed_job"}, "failed_job"),
    ("flat", {"foreign"}, "foreign"),  # another organization's row is never forgiven
]


@pytest.mark.parametrize(
    ("name", "value", "failure"),
    [*SPOILED, ("failures", ["lag"], "lag"), ("complete", False, "incomplete")],
)
def test_each_thing_wrong_is_a_failure_of_the_soak(
    stage: Stage, name: str, value: Any, failure: str
) -> None:
    setattr(stage, name, value)
    found = stage.soak()
    assert found["failures"] == [failure]
    assert found["observed_soak"] is (name != "complete")


def test_only_the_whole_schedule_on_the_real_clock_is_a_soak(stage: Stage) -> None:
    assert stage.soak(speed=15)["observed_soak"] is False
    assert stage.soak(control_minutes=35)["observed_soak"] is False


def test_a_decision_still_unanswered_flat_out_is_asked_for_again_and_not_held_against_it(
    stage: Stage,
) -> None:
    stage.flat = {"lost", "failed_job"}
    assert stage.soak()["failures"] == []


def test_the_drill_gives_each_fault_its_own_minute_at_the_soaks_load(stage: Stage) -> None:
    found = stage.drill()
    assert found["failures"] == []
    plan = Plan(100)
    assert [plan.minute(a["only"][-1]).fault for a in stage.asked] == list(FAULTS)
    assert [f["fault"] for f in found["faults"]] == list(FAULTS)
    for fault, asked in zip(found["faults"], stage.asked, strict=True):
        before, during = (plan.minute(m["minute"]) for m in fault["minutes"])
        assert list(asked["only"]) == [before.index, during.index]
        assert before.mode == "steady" and during.mode == "fault"
        assert asked["processes"] == 2 and asked["clock"].speed == 1


@pytest.mark.parametrize(
    ("name", "value", "failure"),
    [*SPOILED, ("minute_failures", ["outcome"], "outcome"), ("over", True, "stalled")],
)
def test_each_thing_wrong_is_a_failure_of_the_drill(
    stage: Stage, name: str, value: Any, failure: str
) -> None:
    setattr(stage, name, value)
    assert stage.drill()["failures"] == [failure]


def test_a_fault_that_was_never_injected_fails_the_drill(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    paced = stage._drive

    def drive(plan: Plan, *args: Any, **asked: Any) -> Driven:
        driven = paced(plan, *args, **asked)
        if plan.minute(asked["only"][-1]).fault == "signer_restart":
            stage.service.faults.pop()
        return driven

    monkeypatch.setattr(soak, "drive", drive)
    assert stage.drill()["failures"] == ["unconfirmed_fault"]


# -- the last checks ---------------------------------------------------------------------------


@pytest.fixture
def stores(service: Service, monkeypatch: pytest.MonkeyPatch) -> JSON:
    """The last checks' own steps, each a good answer. The witness is real."""
    good: JSON = {"verified_events": 3, "elapsed_ms": 1.0, "notes": 0}

    @contextmanager
    def opened(*_: Any, **__: Any) -> Iterator[None]:
        yield

    for name in ("AuditStore", "RegistryStore"):
        monkeypatch.setattr(soak, name, opened)
    monkeypatch.setattr(soak.base, "integrate", lambda *_: {"leaves": 3})
    monkeypatch.setattr(soak.base, "_checked", lambda *_: good)
    monkeypatch.setattr(soak.base, "_export", lambda *_: {"ok": True})
    monkeypatch.setattr(service, "reconcile", lambda _: service.ledger.compare())
    return {"fixture": {}, "registry_fixture": {}, "verifier_seconds": 1}


def test_the_end_compares_the_store_with_the_witness(
    service: Service, stores: JSON, tmp_path: Path
) -> None:
    service.ledger.decided("k", 0, 0, "d1")
    service.ledger.store([("decision.created", "d1")])
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    assert soak._finished(service, stores, first)["reconciled"] is True
    service.ledger.decided("k2", 0, 0, "d2")  # told to its caller, and not in the store
    found = soak._finished(service, stores, second)
    assert found["reconciled"] is False and found["witness"]["lost"] == 1


@pytest.mark.parametrize("step", ["integrate", "_checked", "_export"])
def test_a_chain_or_an_export_that_does_not_verify_ends_the_soak(
    service: Service, stores: JSON, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    def wrong(*_: Any) -> Any:
        raise ValueError("chain broken")

    monkeypatch.setattr(soak.base, step, wrong)
    with pytest.raises(ValueError, match="chain broken"):
        soak._finished(service, stores, tmp_path)


# -- what a minute's sample says ---------------------------------------------------------------


class Database:
    """What the sample asks of the store, with nothing left behind unless a test says so."""

    def __init__(self) -> None:
        self.waiting = self.abandoned = 0

    @contextmanager
    def snapshot(self) -> Iterator[Database]:
        yield self

    def one(self, statement: str, parameters: Any = ()) -> JSON:
        if "idempotency_keys" in statement:
            return {"n": self.abandoned}
        return {"n": self.waiting if "COUNT(*)" in statement else 10}


@pytest.fixture
def database(service: Service, monkeypatch: pytest.MonkeyPatch) -> Database:
    made = Database()
    monkeypatch.setattr(service, "store", SimpleNamespace(_db=made), raising=False)
    monkeypatch.setattr(service, "kind", "sqlite", raising=False)
    monkeypatch.setattr(service, "reserved", 0, raising=False)
    monkeypatch.setattr(service, "keep_signed_in", lambda: None)
    service.servers = [
        _Server(n, SimpleNamespace(pid=os.getpid()))  # type: ignore[arg-type]
        for n in range(2)
    ]
    return made


STEADY = Plan(1).minute(20)


def sampled(service: Service, minute: Minute = STEADY) -> Any:
    return service.sample(minute, ("integration",), set())


def test_a_quiet_minute_samples_every_server_and_finds_nothing(
    service: Service, database: Database
) -> None:
    found = sampled(service)
    assert found.violations == () and found.backlog == 0 and found.abandoned_leases == 0
    assert len(found.rss_bytes) == len(found.peak_bytes) == 2
    assert found.jobs == ("integration",) and found.minute == STEADY.index


def test_a_minute_says_what_waits_and_what_was_left(
    service: Service, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    database.waiting, database.abandoned = 3, 2
    found = sampled(service)
    assert found.backlog == 3 and found.abandoned_leases == 2
    # A decision nobody answered, and a fault not yet over, wait too.
    monkeypatch.setattr(service, "recover", lambda: 1)
    service.faults.append(_Fault("stalled_row"))
    found = sampled(service)
    assert found.backlog == 5 and found.fault_pending == 2


def test_a_disk_past_its_reserve_is_a_violation(service: Service, database: Database) -> None:
    service.reserve = 2**62
    assert sampled(service).violations == ("disk",)


def test_descriptors_that_pile_up_are_a_violation(
    service: Service, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = [100]
    monkeypatch.setattr(service_module, "descriptors", lambda _: held[0])
    for count, violations in (
        (100, ()),
        (100 + service_module.DESCRIPTORS, ()),
        (101 + service_module.DESCRIPTORS, ("descriptors",)),
    ):
        held[0] = count
        assert sampled(service).violations == violations


def test_a_violation_is_said_once_by_the_next_sample(service: Service, database: Database) -> None:
    service.violations = {"foreign"}
    assert sampled(service).violations == ("foreign",)
    assert sampled(service).violations == ()


# -- jobs --------------------------------------------------------------------------------------


def job(service: Service, code: int, output: bytes, *, dies: bool = False) -> None:
    path = service.folder / "job.json"
    path.write_bytes(output)
    process: Any = SimpleNamespace(poll=lambda: code)
    service.running["rotation"] = _Job("rotation", process, path, 0, dies)


@pytest.mark.parametrize(
    ("code", "output", "violations"),
    [
        (0, b'{"ok":true}', set()),
        (0, b'{"ok":false}', {"failed_job"}),
        (0, b'{"worker_failed":{}}', {"failed_job"}),
        (0, b"half a rec", {"failed_job"}),
        (1, b'{"ok":true}', {"failed_job"}),
    ],
)
def test_a_job_that_did_not_end_well_is_a_violation(
    service: Service, code: int, output: bytes, violations: set[str]
) -> None:
    job(service, code, output)
    service.reap()
    assert service.violations == violations and not service.running
    assert len(service.ran["rotation"]) == 1


def test_an_interrupted_rotation_is_run_again_and_confirmed(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []
    monkeypatch.setattr(service, "start", lambda name, **_: started.append(name))
    for code, confirmed in ((-signal.SIGKILL, True), (0, False)):
        service.faults = [_Fault("interrupted_rotation")]
        service.ran.clear()
        job(service, code, b"", dies=True)
        service.reap()
        assert service.faults[0].confirmed is confirmed and service.faults[0].pending == 1
    assert started == ["rotation", "rotation"] and not service.violations
    job(service, 0, b'{"ok":true}')
    service.reap()
    assert service.faults[0].pending == 0


# -- the stalled row ---------------------------------------------------------------------------


@pytest.fixture
def pg_url() -> Iterator[str]:
    with postgres_target() as url:
        yield url


@pytest.fixture(params=["sqlite", "postgres"])
def used(
    service: Service, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[AuditStore]:
    """The service's store, in which the hot owner has used its agent once today."""
    if request.param == "postgres":
        # A job reaches 127.0.0.1 and no other name for it (`bench.local_only`).
        url = request.getfixturevalue("pg_url")
        service.target = url.replace("@localhost:", "@127.0.0.1:")
    monkeypatch.setattr(service_module, "STALL_S", 1.0)
    # A day of the ledger is the local one, and every process of a run is in UTC (`Service.env`).
    with monkeypatch.context() as zone:
        zone.setenv("TZ", "UTC")
        time.tzset()
        with AuditStore(service.target, phi=service.phi) as store:
            add(store)
            yield store
    time.tzset()


def add(store: AuditStore) -> None:
    with tenancy.acting_for("e7-00"):
        store.add_usage("decision", {"agent": Metered(calls=1)})


def test_the_stalled_row_is_the_products_own_writer_and_holds_nobody_up(
    service: Service, used: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    beside: list[float] = []

    def stopped(_: float) -> None:
        start = time.monotonic()
        add(used)  # the same row: a writer that held it would refuse this after 5 s
        beside.append(time.monotonic() - start)

    monkeypatch.setattr(service._closing, "wait", stopped)
    fault = _Fault("stalled_row")
    service._stall(fault)
    assert fault.detail == {"stopped_s": 1.0} and len(beside) == 1
    # The first, the one beside it and the stopped one's, once: on two rows only at midnight.
    assert sum(row["calls"] for row in used.usage_ledger("e7-00")) == 3


@pytest.mark.parametrize("job", ["pass", "import time; time.sleep(60)"])
def test_a_writer_that_does_not_stop_is_a_missed_fault(
    service: Service, monkeypatch: pytest.MonkeyPatch, job: str
) -> None:
    monkeypatch.setattr(service_module, "JOB", job)
    monkeypatch.setattr(service_module, "STOPPING_S", 3 if job == "pass" else 0.2)
    fault = service.inject("stalled_row")
    until = time.monotonic() + 60
    while "elapsed_ms" not in fault.detail:
        assert time.monotonic() < until
        time.sleep(0.02)
    assert not fault.confirmed and fault.pending == 1
    assert service.violations == {"missed_signal"} and fault.detail["failed"] == "ValueError"


# -- answers -----------------------------------------------------------------------------------


def asked(service: Service, operation: str, status: int, headers: JSON, body: Any) -> Any:
    service._send = lambda *_, **__: (status, headers, json.dumps(body).encode())  # type: ignore[method-assign]
    return service.dispatch(Offer(0, 0, 0, operation, 0))


def test_a_retry_counts_only_as_the_same_decision_given_back(service: Service) -> None:
    service.recent[0].append(("k", 0, "d1"))
    replayed = {"Idempotent-Replayed": "true"}
    assert asked(service, "retry", 200, replayed, {"id": "d1"}).useful
    assert not asked(service, "retry", 200, replayed, {"id": "d2"}).useful
    assert not asked(service, "retry", 200, {}, {"id": "d1"}).useful  # made a second time


def test_a_decision_counts_only_as_new_and_as_the_one_expected(service: Service) -> None:
    good = {"id": "d1", "outcome": "AUTO"}
    assert asked(service, "decision", 200, {}, good).useful
    assert not asked(service, "decision", 200, {"Idempotent-Replayed": "true"}, good).useful
    assert not asked(service, "decision", 200, {}, {**good, "outcome": "ABSTAIN"}).useful


def test_another_organizations_row_is_a_violation(service: Service) -> None:
    mine = {"org": "e7-00", "input_read": True}
    assert asked(service, "queue", 200, {}, [mine]).useful and not service.violations
    assert not asked(service, "queue", 200, {}, [mine, {"org": "e7-01"}]).useful
    assert service.violations == {"foreign"}


def test_a_clock_can_begin_at_a_minute_of_the_plan() -> None:
    plan = Plan(1)
    clock = service_module.Paced(at=plan.minute(90).start_ns)
    assert plan.minute(90).start_ns <= clock.now() < plan.minute(91).start_ns
    assert replace(plan.minute(90), index=0).fault == "stalled_row"
