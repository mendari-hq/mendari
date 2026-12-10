# SPDX-License-Identifier: Apache-2.0
"""The deterministic simulator (ADR-0031, wave E2): `tests/sim/scheduler.py` and
`tests/sim/simulator.py`, on SQLite and on Postgres.

- **The scheduler**: one worker runs at a time, in an order its seed fixes; a worker that
  wants a lock is not chosen while it is held; time is the scheduler's; a run that cannot go
  on is stuck, never hung.
- **A seed is a run.** The same seed gives the same hand-overs, the same operations and
  answers, the same chain to the byte and the same latencies, twice on SQLite, twice on
  Postgres, and on one as on the other (`tests/sim/seeds.json`, `replay`).
- **The hold faults of 0.3.0** (ADR-0031), each made from a committed seed, on both
  databases: a decision automated past a hold set while it was being made; an action released
  on a decision's own word past such a hold; a decision automated on one instance within the
  seconds it keeps what it read, past a hold set on another; and one begun on the instance
  that set the hold before it forgot. Wave E4's phase 1 closed them (ADR-0037): each seed
  still makes its race, and finds nothing (`check_stop_order`, the product's, passes the
  chain).
- **What a run can meet**: a crash, which ends every operation of its instance and keeps what
  had committed; a commit that ran out of time, tried again on the run's clock; a commit that
  failed, which keeps nothing.
- **The log** (ADR-0039): at the end of every run each committed event is exactly one leaf and the
  log verifies; in the runs of the plan `log`, integrators race each other beside the decisions and
  die where each is.

Every message is synthetic."""

from __future__ import annotations

import itertools
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core.audit._order import check_stop_order
from mendari.server.serving import HOLD_SECONDS
from tests.conftest import ROOT
from tests.sim.review_machine import versions
from tests.sim.scheduler import BEGAN_S, EPOCH, Scheduler, Stuck
from tests.sim.simulator import PLANS, Op, Plan, Reader, Run, run_on, simulate

SEEDS = json.loads((ROOT / "tests" / "sim" / "seeds.json").read_text())
BACKENDS = ["sqlite", "postgres"]
# What no run of unchanged code finds. A hold passed was live in 0.3.0, until ADR-0037's
# phase 1 closed it: no run finds one either now.
NEVER = ("verify", "kept", "model", "error", "stuck", "hold passed", "hold order", "log")


class Boom(Exception):
    """An error a worker's own work raises."""


@pytest.fixture(scope="module")
def folders(tmp_path_factory: pytest.TempPathFactory) -> list[Path]:
    """The fixture agent in its two versions, made once for the module's runs."""
    return [made.agent.root for made in versions(tmp_path_factory.mktemp("agents"))]


def named(entry: dict[str, Any]) -> str:
    return f"{entry['plan']} {entry['seed']}"


# A run is what its seed, its plan and its database make it, so one made is kept for the tests
# that read the same one: (database, plan, seed, which time).
RUNS: dict[tuple[str, str, int, int], Run] = {}


def ran(kind: str, base: Path, folders: list[Path], entry: dict[str, Any], time: int = 0) -> Run:
    key = (kind, entry["plan"], entry["seed"], time)
    if key not in RUNS:
        RUNS[key] = run_on(kind, base, folders, entry["seed"], entry["plan"])
    return RUNS[key]


# -- the scheduler ----------------------------------------------------------------------------


def stepped(seed: int, *, workers: int = 4, steps: int = 6) -> tuple[list[Any], int]:
    """A run of workers that only step: its trace, and the most workers that ran at once."""
    scheduler = Scheduler(seed, stay=0.5)
    running, most = [0], [0]

    def work() -> None:
        for step in range(steps):
            running[0] += 1
            most[0] = max(most[0], running[0])
            time.sleep(0.0002)  # long enough for another thread to run, were one let to
            running[0] -= 1
            scheduler.pause(f"step {step}")

    for n in range(workers):
        scheduler.spawn(f"w{n}", work)
    scheduler.run()
    return scheduler.trace, most[0]


def test_one_worker_runs_at_a_time_in_an_order_the_seed_fixes() -> None:
    trace, most = stepped(3)
    assert most == 1
    assert (trace, 1) == stepped(3)
    assert trace != stepped(4)[0]
    # Every worker made every step, a tick each, and the workers took turns.
    assert {at for _, _, at in trace} == {f"step {n}" for n in range(6)} | {"end"}
    assert [tick for tick, _, _ in trace] == list(range(1, len(trace) + 1))
    assert len(trace) == 4 * 7 and len({worker for _, worker, _ in trace}) == 4
    turns = sum(1 for before, after in itertools.pairwise(trace) if before[1] != after[1])
    assert turns > 4


@pytest.mark.parametrize("seed", range(5))
def test_a_worker_that_wants_a_lock_is_not_chosen_while_it_is_held(seed: int) -> None:
    held = [True]
    order: list[str] = []
    scheduler = Scheduler(seed, stay=0.0, held=lambda lock: held[0])

    def holder() -> None:
        for step in range(6):
            scheduler.pause(f"holding {step}")
        held[0] = False
        order.append("given back")

    def waiter(name: str) -> None:
        scheduler.pause("wants", wants="the lock")
        order.append(f"{name} went on")

    scheduler.spawn("holder", holder)
    scheduler.spawn("first", lambda: waiter("first"))
    scheduler.spawn("second", lambda: waiter("second"))
    scheduler.run()
    assert order[0] == "given back" and sorted(order[1:]) == ["first went on", "second went on"]


def test_time_is_the_schedulers_and_jumps_to_the_soonest_sleeper_when_nobody_can_run() -> None:
    scheduler = Scheduler(2)
    slept: dict[str, tuple[int, int]] = {}

    def sleeper(name: str, seconds: float) -> None:
        began = scheduler.now
        scheduler.sleep(seconds)
        slept[name] = (began, scheduler.now)

    def stepper() -> None:
        for step in range(10):
            scheduler.pause(f"step {step}")

    scheduler.spawn("short", lambda: sleeper("short", 0.05))
    scheduler.spawn("long", lambda: sleeper("long", 600.0))
    scheduler.spawn("stepper", stepper)
    began = time.monotonic()
    scheduler.run()
    assert time.monotonic() - began < 300  # ten minutes of the run's time, none of ours
    for name, least in (("short", 50), ("long", 600_000)):
        asleep, awake = slept[name]
        assert least <= awake - asleep <= least + 12, name
    assert len(scheduler.trace) < 30  # the time jumped: it was not stepped through
    assert scheduler.monotonic() == BEGAN_S + scheduler.now / 1000
    assert (scheduler.utc() - EPOCH).total_seconds() == scheduler.now / 1000


def test_a_run_that_cannot_go_on_is_stuck_and_says_who_waits() -> None:
    scheduler = Scheduler(5, held=lambda lock: True)
    scheduler.spawn("w0", lambda: scheduler.pause("wants", wants="a lock nobody gives back"))
    with pytest.raises(Stuck, match="w0 at wants"):
        scheduler.run()
    assert not any(thread.name == "sim-w0" for thread in threading.enumerate())


def test_a_worker_that_keeps_the_baton_ends_the_run() -> None:
    scheduler = Scheduler(5, patience_s=0.2)
    let_go = threading.Event()

    def keeps_it() -> None:
        let_go.wait(10)

    scheduler.spawn("w0", keeps_it)
    try:
        with pytest.raises(Stuck, match="w0 did not hand the baton back"):
            scheduler.run()
    finally:
        let_go.set()


def test_a_workers_error_is_kept_and_the_others_end() -> None:
    scheduler = Scheduler(7)
    ended: list[str] = []

    def fails() -> None:
        scheduler.pause("before it fails")
        raise Boom("synthetic")

    def steps() -> None:
        for step in range(4):
            scheduler.pause(f"step {step}")
        ended.append("stepped")

    failing = scheduler.spawn("fails", fails)
    stepping = scheduler.spawn("steps", steps)
    scheduler.run()
    assert isinstance(failing.error, Boom) and stepping.error is None
    assert ended == ["stepped"] and failing.done and stepping.done


def test_a_thread_that_is_no_worker_never_waits_for_the_baton() -> None:
    scheduler = Scheduler(1)
    scheduler.pause("anywhere")  # the scheduler's own thread, a library's: it goes on
    scheduler.sleep(5.0)
    assert scheduler.now == 0 and scheduler.trace == []


# -- the lock, asked of the database -------------------------------------------------------------


def test_the_reader_asks_the_database_whether_the_chains_lock_is_held(db_target: str) -> None:
    with AuditStore(db_target) as store:
        reader = Reader(db_target, getattr(store._db, "lock_key", None))
        try:
            assert reader.lock_held() is False
            with store._db.session(exclusive=True) as db:
                db.all("SELECT 1 AS one")
                assert reader.lock_held() is True
            assert reader.lock_held() is False
            with store._db.session(exclusive=False) as db:  # a read takes none
                db.all("SELECT 1 AS one")
                assert reader.lock_held() is False
        finally:
            reader.close()


def test_a_simulation_runs_on_a_database_file(folders: list[Path]) -> None:
    with pytest.raises(ValueError, match="database file"):
        simulate(":memory:", folders, 0)


# -- a seed is a run -----------------------------------------------------------------------------


@pytest.mark.parametrize("kind", BACKENDS)
@pytest.mark.parametrize("entry", SEEDS["replay"], ids=named)
def test_a_seed_is_the_same_run_each_time(
    kind: str, entry: dict[str, Any], folders: list[Path], tmp_path: Path
) -> None:
    first = ran(kind, tmp_path, folders, entry)
    again = ran(kind, tmp_path, folders, entry, time=1)
    assert first is not again and first.same_as(again)
    assert first.head is not None and first.head == again.head
    assert first.latencies == again.latencies and all(first.latencies.values())
    # A run worth the name: every worker took part, taking turns, on the run's own clock.
    plan = PLANS[entry["plan"]]
    assert {worker for _, worker, _ in first.trace} == {f"w{n}" for n in range(plan.workers)}
    turns = sum(1 for a, b in itertools.pairwise(first.trace) if a[1] != b[1])
    assert turns > 3 * plan.workers
    assert all(event["created_at"].startswith("2026-12-05T09:0") for event in first.events)
    assert first.found(*NEVER) == []


def test_another_seed_is_another_run(folders: list[Path], tmp_path: Path) -> None:
    one, other = (ran("sqlite", tmp_path, folders, entry) for entry in SEEDS["replay"][:2])
    assert one.plan == other.plan and one.seed != other.seed
    assert one.trace != other.trace and one.written() != other.written()
    assert not one.same_as(other) and one.head != other.head


@pytest.mark.parametrize("entry", SEEDS["replay"], ids=named)
def test_a_seed_is_the_same_run_on_sqlite_and_on_postgres(
    entry: dict[str, Any], folders: list[Path], tmp_path: Path
) -> None:
    lite = ran("sqlite", tmp_path, folders, entry)
    post = ran("postgres", tmp_path, folders, entry)
    assert lite.trace == post.trace
    assert lite.written() == post.written()
    assert lite.same_as(post)


def test_the_replayed_runs_meet_what_a_deployment_meets(
    folders: list[Path], tmp_path: Path
) -> None:
    """What the replay is held on is no quiet run: among the committed seeds an operation
    dies and its instance is opened again, a commit runs out of time and is tried again, a
    commit fails, a review is refused, a workflow run is joined, a hold is set and lifted (and
    one is passed), and two instances serve."""
    runs = [ran("sqlite", tmp_path, folders, entry) for entry in SEEDS["replay"]]
    log = [line for run in runs for line in run.log]
    ops = [op for run in runs for op in run.ops]
    for said in ("died at", "again", "raised ReviewError refused", "failed as told", "after 1"):
        assert any(said in line for line in log), said
    for told in ("crash", "busy", "fail"):
        assert any(op.told is not None and op.told[0] == told for op in ops), told
    assert any(op.crashed and op.committed is not None for op in ops)  # an answer dropped
    assert {op.instance for op in ops} == {"i0", "i1"}
    assert {op.kind for op in ops} >= {"decide", "decide_after", "ask", "hold", "lift", "review"}
    assert not any(run.found("hold passed", "hold order") for run in runs)  # closed (E4)


# -- the hold faults of 0.3.0, closed (ADR-0037, phase 1) ---------------------------------------


def in_flight(op: Op, hold: Op) -> bool:
    """`op` read the holds before `hold` was committed, and was committed after it."""
    return (
        op.began is not None
        and hold.committed is not None
        and op.committed is not None
        and op.began <= hold.committed < op.committed
    )


def raced(run: Run, fault: str) -> list[tuple[Op, Op]]:
    """Each (operation, hold) of the run in the window `fault` names: what the seed made
    happen, and what was passed in 0.3.0. `decide` and `authorize`: begun before the hold was
    committed, committed after it (a decision, or an action asked of an automated one).
    `cache`: begun on the other instance within `HOLD_SECONDS` after the hold was committed.
    `forgetting`: begun on the hold's own instance after it was committed and before the
    operation that set it was done."""
    holds = [op for op in run.ops if op.kind == "hold" and op.committed is not None]
    found = []
    for op in run.ops:
        if op.committed is None or op.kind not in ("decide", "ask_released"):
            continue
        for hold in holds:
            began, committed = op.began, hold.committed
            assert committed is not None
            if began is None or op.committed <= committed:
                continue
            if fault in ("decide", "authorize"):
                kind = "decide" if fault == "decide" else "ask_released"
                hit = op.kind == kind and in_flight(op, hold)
            elif fault == "cache":
                hit = op.instance != hold.instance and 0 < began - committed < HOLD_SECONDS * 1000
            else:
                hit = (
                    op.instance == hold.instance
                    and hold.ended is not None
                    and committed < began <= hold.ended
                )
            if hit:
                found.append((op, hold))
    return found


@pytest.mark.parametrize("kind", BACKENDS)
@pytest.mark.parametrize("fault", ["decide", "authorize", "cache", "forgetting"])
def test_each_hold_fault_of_0_3_0_now_finds_nothing(
    kind: str, fault: str, folders: list[Path], tmp_path: Path
) -> None:
    """The four windows of 0.3.0 (ADR-0031; ADR-0037, Context): a decision automated past a
    hold set while it was made (`decide`); an action released on a decision's own word past
    such a hold (`authorize`); a decision automated on one instance within the seconds it keeps
    what it read, past a hold set on another (`cache`); and one begun on the instance that set
    the hold before it forgot what it kept (`forgetting`). Each committed seed still makes its
    race, and now finds nothing: the stops are read under the chain's lock, so whatever a
    decision read before, its write is capped where a hold covers it (`check_stop_order`
    passes the chain, and every operation in the window went to a person)."""
    run = ran(kind, tmp_path, folders, SEEDS["hold_faults"][fault])
    assert run.findings == [], run.findings
    assert check_stop_order(run.events, run.rows) == []
    assert run.passages() == []
    assert raced(run, fault), f"the seed no longer makes the {fault} race"
    assert run.plan.served is (fault in ("cache", "forgetting"))


# -- the log -------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", BACKENDS)
@pytest.mark.parametrize("entry", SEEDS["log"], ids=named)
def test_integrators_that_race_and_die_make_each_event_one_leaf(
    kind: str, entry: dict[str, Any], folders: list[Path], tmp_path: Path
) -> None:
    """The invariant is the run's own (`Simulation.judge_log`); here, that the seed makes what it is
    kept for. Not held to be one run on both databases: the integrator writes under SQLite's one
    lock, and takes none of the chain's on Postgres."""
    run = ran(kind, tmp_path, folders, entry)
    assert run.findings == [], run.findings
    turns = [op for op in run.ops if op.kind == "integrate"]
    assert {op.instance for op in turns} == {"i0", "i1"}
    assert any(op.answer is not None and op.answer.leaves for op in turns)
    assert run.same_as(ran(kind, tmp_path, folders, entry, time=1))


@pytest.mark.parametrize("kind", BACKENDS)
def test_the_seeds_of_the_log_meet_what_an_integrator_meets(
    kind: str, folders: list[Path], tmp_path: Path
) -> None:
    """Among them a turn dies at each of its fail points, and two are under way at once, so that
    one gives way or begins again."""
    ops = [
        op
        for entry in SEEDS["log"]
        for op in ran(kind, tmp_path, folders, entry).ops
        if op.kind == "integrate"
    ]
    died = {op.crashed for op in ops if op.told is not None and op.crashed == op.told[1]}
    assert died == {"log.integrate.read", "log.sign", "log.integrate.write"}
    if kind == "postgres":
        assert any(op.answer is not None and not op.answer.ran for op in ops)
    else:
        assert any(op.reached["log.integrate.read"] > 1 for op in ops)


# -- what a run can meet -------------------------------------------------------------------------


@pytest.mark.parametrize("kind", BACKENDS)
def test_a_crash_ends_every_operation_of_its_instance_and_keeps_what_had_committed(
    kind: str, folders: list[Path], tmp_path: Path
) -> None:
    plan = Plan(ops=4, weights={"decide": 1}, crash=600)
    run = run_on(kind, tmp_path, folders, 3, plan)
    assert run.findings == []
    died = [op for op in run.ops if op.crashed]
    # Operations that died where they were told to, and others that died with their instance,
    # wherever they were.
    where_told = [op for op in died if op.told is not None and op.crashed == op.told[1]]
    assert where_told and len(died) > len(where_told)
    assert sum("opened i0 again" in line for line in run.log) >= 2
    # What had committed is kept, answered or not; what had not is nowhere.
    assert set(run.rows) == {op.ids["decision"] for op in run.ops if op.committed is not None}
    assert any(op.committed is not None for op in died)
    assert any(op.committed is None for op in died)


@pytest.mark.parametrize("kind", BACKENDS)
def test_a_commit_that_ran_out_of_time_is_tried_again_on_the_runs_clock(
    kind: str, folders: list[Path], tmp_path: Path
) -> None:
    plan = Plan(workers=2, ops=3, weights={"decide": 1}, kinds={"refill": 1}, busy=1000)
    run = run_on(kind, tmp_path, folders, 1, plan)
    assert run.findings == [] and len(run.rows) == 6  # each decision was kept, on a later try
    # Each waited between its tries, on the run's clock: a step of the schedule, not a sleep.
    assert sum(1 for _, _, at in run.trace if at == "sleep") == 6
    assert all(op.error is None and op.answer.id in run.rows for op in run.ops)
    # How long each waited is drawn from the seed: the run is the same again, to the tick.
    again = run_on(kind, tmp_path, folders, 1, plan)
    assert run.same_as(again) and run.trace[-1][0] == again.trace[-1][0]
    other = run_on(kind, tmp_path, folders, 2, plan)
    assert [tick for tick, _, at in run.trace if at == "sleep"] != [
        tick for tick, _, at in other.trace if at == "sleep"
    ]


def test_a_write_cut_once_sent_is_looked_up_and_answered_as_recorded(
    folders: list[Path], tmp_path: Path
) -> None:
    """On Postgres a decision's write and its `COMMIT` go in one round trip (ADR-0033). Cut
    once sent, as the server completes it, the record looks the write up by its transaction's
    id and is answered as recorded, on its first try: the model, told at the commit, holds each
    answer to what the store holds."""
    plan = Plan(workers=2, ops=3, weights={"decide": 1}, kinds={"refill": 1}, cut=1000)
    run = run_on("postgres", tmp_path, folders, 1, plan)
    assert run.findings == [] and len(run.rows) == 6
    assert sum(line.endswith("once sent") for line in run.log) == 6
    # Each reached the cut once: none was tried again.
    assert all(op.reached["db.commit.sent"] == 1 for op in run.ops)
    assert all(op.error is None and op.answer.id in run.rows for op in run.ops)


def test_a_turn_of_the_integrator_cut_once_sent_is_looked_up(
    folders: list[Path], tmp_path: Path
) -> None:
    """The integrator's write and its `COMMIT` go in one round trip too, outside the chain's lock.
    Cut once sent, as the server completes it, the turn looks its write up and is answered as
    done: each event is one leaf, and the log verifies (`Simulation.judge_log`)."""
    plan = Plan(workers=2, ops=4, weights={"decide": 1, "integrate": 2}, cut=1000)
    run = run_on("postgres", tmp_path, folders, 1, plan)
    assert run.findings == [], run.findings
    turns = [op for op in run.ops if op.kind == "integrate"]
    cut_turns = [op for op in turns if op.reached["db.commit.sent"] == 1]
    assert cut_turns and all(op.error is None and op.answer.alert is None for op in cut_turns)
    assert any(op.answer.leaves for op in cut_turns)
    assert run.same_as(run_on("postgres", tmp_path, folders, 1, plan))


@pytest.mark.parametrize("kind", BACKENDS)
def test_a_commit_that_failed_keeps_nothing_and_its_caller_is_told(
    kind: str, folders: list[Path], tmp_path: Path
) -> None:
    plan = Plan(workers=2, ops=3, weights={"decide": 1}, kinds={"refill": 1}, fail=1000)
    run = run_on(kind, tmp_path, folders, 1, plan)
    assert run.findings == [] and run.rows == {} and run.events == []
    assert [op.result for op in run.ops] == ["failed as told"] * 6
