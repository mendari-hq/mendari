# SPDX-License-Identifier: Apache-2.0
"""What the load job says of a late refusal (`tests/support/load_stalls.py`): whose stall it
waited for, the server's, its client's or the machine's. The arithmetic is held on written
figures; the watches only on what they must record, never on how fast this machine is."""

from __future__ import annotations

import argparse
import asyncio
import gc
import http.client
import json
import os
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
import uvicorn
from fastapi import FastAPI

from mendari import AuditStore
from mendari.server import security_log
from tests.support import load_job as job
from tests.support import load_stalls
from tests.support.delay_proxy import proxy
from tests.support.load_job import (
    ROOT,
    Answer,
    Offer,
    Run,
    judge_overload,
    servers,
    stalls_found,
    summary_lines,
)
from tests.support.load_stalls import HEADER, Watch, attribute, by_second, decode, joined, overlap
from tests.test_load_job import overload_found


@pytest.fixture(autouse=True)
def _the_jobs_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The figures here are written, not timed: the bounds hold under the tracer too."""
    monkeypatch.setattr(job, "time_bound", lambda seconds: seconds)


def watched(
    late: list[tuple[float, float]] | None = None, pauses: list[tuple[float, float]] | None = None
) -> dict[str, Any]:
    return {
        "late": [
            {"due": start, "woke": end, "cpu_ms": 1.0, "runqueue_ms": None}
            for start, end in late or []
        ],
        "pauses": [(start, end, 2, end - start) for start, end in pauses or []],
        "collections": {2: len(pauses or [])},
    }


def refusal(sent: float, took: float, seen: str | None = None, client: int = 0) -> Answer:
    return Answer("default", sent, sent, took, 503, "1", client=client, seen=seen)


def test_an_instant_covered_twice_counts_once() -> None:
    assert overlap((1.0, 2.0), [(0.0, 1.25), (1.0, 1.5), (1.75, 3.0)]) == pytest.approx(0.75)
    assert overlap((1.0, 2.0), [(2.0, 3.0), (0.0, 1.0)]) == 0.0


STALL = [(10.0, 10.15)]


@pytest.mark.parametrize(
    ("server", "client", "driver", "cause"),
    [
        (watched(STALL, STALL), watched(), watched(), "server_gc"),
        (watched(STALL), watched(), watched(), "server_loop"),
        (watched(), watched(STALL), watched(), "client"),
        # Two that each cover half are both said: a runner too busy to wake the driver does not
        # hide the server's own collection, nor the reverse.
        (watched(STALL, STALL), watched(), watched(STALL), "runner+server_gc"),
        (watched(STALL), watched(STALL), watched(STALL), "runner+server_loop+client"),
        # The driver's own collection is not the machine's stall.
        (watched(), watched(), watched(STALL, STALL), "undetermined"),
        (watched(), watched(), watched(), "undetermined"),
        # A stall of under half the wait does not explain it.
        (watched([(10.0, 10.05)]), watched(), watched(), "undetermined"),
    ],
)
def test_a_late_refusal_is_put_down_to_what_stalled_for_half_of_it(
    server: Any, client: Any, driver: Any, cause: str
) -> None:
    told = attribute([refusal(10.0, 0.16)], [server], [client], driver, 9.0)
    assert told["causes"] == {cause: 1}


def test_a_late_refusals_time_is_split_before_inside_and_after_the_application() -> None:
    answers = [refusal(10.0, 0.16, "10.14 10.141", client=1), refusal(11.0, 0.12)]
    told = attribute(answers, [watched(pauses=STALL)], [watched(STALL), watched()], watched(), 9.0)
    latest, other = told["latest"]
    assert (latest["at_s"], latest["took_ms"]) == (1.0, 160.0)
    assert (latest["before_ms"], latest["inside_ms"], latest["after_ms"]) == (140.0, 1.0, 19.0)
    assert (latest["server_gc_ms"], latest["client_ms"]) == (150.0, 0.0)  # its own client's
    assert other["before_ms"] is None and other["cause"] == "undetermined"


@pytest.mark.parametrize("header", [None, "", "1.0", "a b", "1 2 3"])
def test_an_answer_that_does_not_say_is_not_read_as_zero(header: str | None) -> None:
    assert decode(header) is None


def test_what_a_later_take_adds_is_the_stalls_not_the_collections_after_the_run() -> None:
    both = joined(watched(STALL, STALL), watched([(11.0, 11.2)]))
    assert [each["due"] for each in both["late"]] == [10.0, 11.0]
    assert both["pauses"] == [(10.0, 10.15, 2, pytest.approx(0.15))]
    assert both["collections"] == {2: 1}


def test_a_failed_run_says_whose_stall_it_was_and_the_summary_reports_every_run() -> None:
    taken = [{"stalls": watched(STALL, STALL)}]
    answers = [refusal(10.0, 0.16), refusal(10.2, 0.01)]
    stalls = stalls_found(answers, taken, [watched()], watched(), 9.0, 12.0)
    assert stalls["late_refusals"]["causes"] == {"server_gc": 1}  # the quick one is not asked
    assert stalls["server"]["longest_pauses"][0]["ms"] == 150.0
    assert stalls["server"]["latest_ticks"][0]["gc_ms"] == 150.0
    found = overload_found(misanswered={"count": 1, "examples": ["503 in 160 ms"]}, stalls=stalls)
    (said,) = judge_overload(found)
    assert "within 100 ms" in said and "{'server_gc': 1}" in said
    found |= {"failures": [], "target": "direct", "shape": "install"}
    report = {"minutes": 1, "load": [1], "tree": "t", "baseline": "b", "parts": {"overload": found}}
    assert any(line.startswith("stalls, runner:") for line in summary_lines(report))
    # The evidence explains a failure; it never makes one, nor excuses one.
    assert judge_overload(overload_found(stalls=stalls)) == []


def test_the_report_counts_the_late_refusals_by_second_and_by_new_connection() -> None:
    taken = [{"stalls": watched([(9.5, 9.6), (10.2, 10.35), (10.9, 11.1), (12.4, 12.5)])}]
    # Recorded by the take after the last answer, and due once the run had ended: not the run's.
    taken[0]["stalls"] = joined(taken[0]["stalls"], watched([(13.0, 13.1), (14.2, 14.3)]))
    late, opened = refusal(10.2, 0.16), refusal(10.4, 0.12)
    opened.opened = True
    quick, later = refusal(10.5, 0.01), refusal(12.4, 0.11)
    quick.opened = True
    served = Answer("default", 10.6, 10.6, 0.5, 200, opened=True)  # no refusal: not counted
    answers = [late, opened, quick, later, served]
    stalls = stalls_found(answers, taken, [watched()], watched(), 10.0, 13.0)
    assert stalls["late_refusals"]["by_second"] == {"0": 2, "2": 1}
    assert stalls["late_refusals"]["opened_a_connection"] == {"late": 1, "refused": 2}
    assert stalls["server_loop_by_second"] == {
        "late_ms": [350.0, 0.0, 100.0],  # the one due before the run began is not the run's
        "span_ms": [370.0, 0.0, 110.0],
        "cpu_ms": [2.0, 0.0, 1.0],
        "runqueue_ms": [None, 0.0, None],  # unknown where a tick does not say
    }


def test_the_stalls_of_a_second_say_what_the_thread_had_of_them() -> None:
    one, other = watched([(10.0, 10.1), (10.3, 10.4)]), watched([(10.6, 10.7), (11.2, 11.3)])
    for each, queued in zip([*one["late"], *other["late"]], (30.0, 0.0, 5.0, None), strict=True):
        each["runqueue_ms"] = queued
    assert by_second([one, other], 10.0, 12.0) == {
        "late_ms": [300.0, 100.0],
        "span_ms": [330.0, 110.0],
        "cpu_ms": [3.0, 1.0],
        "runqueue_ms": [35.0, None],
    }
    # One tick that does not say leaves its whole second unknown, whichever comes first.
    one["late"][0]["runqueue_ms"] = None
    assert by_second([one, other], 10.0, 11.0)["runqueue_ms"] == [None]


def test_a_ticks_cpu_is_never_more_than_the_span_it_is_counted_over() -> None:
    """The CPU and the wait for one are counted from before the tick slept, not from when it was
    due: a tick 20 ms late whose thread ran all along had 30 ms."""
    one = watched([(10.01, 10.03)])
    one["late"][0] |= {"cpu_ms": 30.0, "runqueue_ms": 0.0}
    told = by_second([one], 10.0, 11.0)
    assert (told["late_ms"], told["span_ms"], told["cpu_ms"]) == ([20.0], [30.0], [30.0])


def test_late_tick_reports_process_cpu_even_when_the_loop_itself_is_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Process time includes parallel workers and can exceed the elapsed interval."""
    thread = iter((0.0, 0.005))
    process = iter((0.0, 0.180))
    clock = SimpleNamespace(
        thread_time=lambda: next(thread),
        process_time=lambda: next(process),
        perf_counter=lambda: 10.15,
    )
    monkeypatch.setattr(load_stalls, "time", clock)
    monkeypatch.setattr(load_stalls, "_runqueue_ns", lambda: None)
    watch = Watch()
    watch._woke(10.01, watch._had())
    report = load_stalls.summary([watch.take()], 10, 11)
    (tick,) = report["latest_ticks"]
    assert tick["ms"] == 140 and tick["cpu_ms"] == 5
    assert tick["process_cpu_ms"] == 180 and tick["runqueue_ms"] is None
    # Reports from before the new observation still say what they measured.
    (prior,) = load_stalls.summary([watched(STALL)], 10, 11)["latest_ticks"]
    assert prior["process_cpu_ms"] is None


@pytest.mark.parametrize("worker", ["loop", "thread"])
@pytest.mark.parametrize("stall_at", [0, 1])
def test_pauses_while_sampling_the_scheduler_do_not_fall_between_ticks(
    worker: str, stall_at: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop during the first or second scheduler read, never during a sleep."""
    watch = Watch()
    now = 10.0
    sleeps = 0
    paused = False

    def scheduler() -> int:
        nonlocal now, paused
        if sleeps == stall_at and not paused:
            now += 0.25
            paused = True
        return 0

    def advance(seconds: float) -> None:
        nonlocal now, sleeps
        now += seconds
        sleeps += 1
        if sleeps == 3:
            watch._stop.set()

    async def tick(seconds: float) -> None:
        if watch._stop.is_set():
            raise asyncio.CancelledError
        advance(seconds)

    async def run() -> None:
        watch.on_loop()
        assert watch._task is not None
        with pytest.raises(asyncio.CancelledError):
            await watch._task

    fake = SimpleNamespace(**{**vars(time), "sleep": advance, "perf_counter": lambda: now})
    monkeypatch.setattr(load_stalls, "time", fake)
    monkeypatch.setattr(load_stalls, "_runqueue_ns", scheduler)
    if worker == "loop":
        monkeypatch.setattr(
            load_stalls,
            "asyncio",
            SimpleNamespace(get_running_loop=asyncio.get_running_loop, sleep=tick),
        )
        asyncio.run(run())
    else:
        watch.on_thread()
        assert watch._thread is not None
        watch._thread.join(10)
        assert not watch._thread.is_alive()
    watch.stop()
    assert sleeps == 3 and paused
    (late,) = watch.take()["late"]
    assert late["due"] == pytest.approx(10.0 + (1 + stall_at) * load_stalls.TICK_S)
    # The interval is 250 ms long. Its tick was due 10 ms into it.
    assert late["woke"] - late["due"] == pytest.approx(0.25 - load_stalls.TICK_S)


def test_a_watch_keeps_a_loop_held_past_its_tick_and_a_collections_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(load_stalls, "PAUSE_S", 0.0)
    watch = Watch().collector()

    async def held() -> None:
        watch.on_loop()
        watch.on_loop()  # once, however many requests ask
        await asyncio.sleep(0)
        time.sleep(0.06)  # what holds the loop holds its tick
        await asyncio.sleep(0.03)

    try:
        asyncio.run(held())
        gc.collect()
    finally:
        watch.stop()
    found = watch.take()
    assert max(each["woke"] - each["due"] for each in found["late"]) >= 0.04
    assert found["collections"][2] >= 1
    assert any(generation == 2 for _, _, generation, _ in found["pauses"])
    assert watch.take() == {"pauses": [], "late": [], "collections": {}}
    count = len(gc.callbacks)
    watch.stop()  # again: nothing of another's is removed
    assert len(gc.callbacks) == count


def test_a_server_tells_its_caller_when_it_had_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a socket, through the middleware it wraps, on the clock the caller reads."""
    watch = Watch()
    load_stalls.install(watch, monkeypatch.setattr)
    app = FastAPI()

    @app.get("/asked")
    async def asked() -> dict[str, bool]:
        return {"ok": True}

    app.add_middleware(
        security_log.RequestLog,
        routes=lambda: app.routes,
        ip_of=lambda _: "127.0.0.1",
        open_mode=True,
        phi_mode="off",
        on_vercel=False,
    )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        sent = time.perf_counter()
        connection.request("GET", "/asked")
        answer = connection.getresponse()
        answer.read()
        read = time.perf_counter()
        connection.close()
    finally:
        server.should_exit = True
        thread.join(30)
        watch.stop()
    seen = decode(answer.getheader(HEADER))
    assert answer.status == 200 and seen is not None
    assert sent <= seen[0] <= seen[1] <= read


def test_stopping_a_watch_keeps_the_stall_its_thread_is_still_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client's last answer can come before its late tick wakes."""
    slept = threading.Event()

    def sleep(seconds: float) -> None:
        slept.set()
        time.sleep(0.1)

    monkeypatch.setattr(load_stalls, "time", SimpleNamespace(**{**vars(time), "sleep": sleep}))
    watch = Watch().on_thread()
    assert slept.wait(30)
    watch.stop()
    assert watch.take()["late"]


@contextmanager
def _stopped(pid: int) -> Iterator[None]:
    """Hold a whole process while the block runs, and for longer than a tick may be late."""
    os.kill(pid, signal.SIGSTOP)
    try:
        yield
        time.sleep(0.2)
    finally:
        os.kill(pid, signal.SIGCONT)


def test_each_processs_stalls_reach_the_driver_and_each_answer_says_when_it_was_seen(
    tmp_path: Path,
    prepare_child_store: Callable[[str | Path], None],
) -> None:
    """The job's own server and client processes, each stopped for a while by a signal. The client
    is stopped while the server is, once it has connected: waiting for an answer nobody can give
    yet, it is at work whatever the machine's speed, and cannot have ended."""
    run = Run(
        tree=ROOT,
        database=str(tmp_path / "load.db"),
        admin="",
        name="stalls",
        env={},
        logs=tmp_path,
    )
    prepare_child_store(run.database)
    with servers(run, 1), proxy(("127.0.0.1", run.ports[0])) as between:
        run.take()
        began = time.perf_counter()
        with _stopped(run.processes[0].pid):
            offer = Offer([between.port], "", "org", [(began, 20.0)], began + 4.0, workers=2)
            client = offer._running[0][0]
            deadline = time.monotonic() + 60
            while not between.counts().connections:
                assert client.is_alive() and time.monotonic() < deadline, "it never connected"
                time.sleep(0.02)
            assert client.pid is not None
            with _stopped(client.pid):
                pass
        answers = offer.collect()
        (server,) = [each["stalls"] for each in run.take()]
    with AuditStore(run.database, read_only=True) as store:
        assert store.verify()["ok"]
    assert answers and {each.error for each in answers} == {None}  # whatever each was told
    for each in answers:
        seen = decode(each.seen)
        assert seen is not None and each.sent <= seen[0] <= seen[1] <= each.sent + each.took
    # Each of the two callers opens its connection once, and keeps it.
    assert 1 <= sum(each.opened for each in answers) <= 2 < len(answers)
    (told,) = offer.stalls
    for whose, stalled in (("server", server), ("client", told)):
        late = [each["woke"] - each["due"] for each in stalled["late"]]
        assert max(late, default=0.0) >= 0.1, (whose, late, len(answers))
        # Its collections reach the driver too, by generation. A run of a few seconds may have
        # none (CI saw a process with none): that each is counted is the watch's own test's.
        counted = stalled["collections"]
        assert all(int(generation) in (0, 1, 2) and n > 0 for generation, n in counted.items())


def test_the_overload_part_watches_the_driver_and_asks_again_after_the_last_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real part over stand-ins for its processes: a stall still running when the load ends
    is the server's to tell only once the last answer is in."""
    ended = threading.Event()
    ends = 0.0

    def take() -> list[dict[str, Any]]:
        stalls = watched([(ends - 0.01, ends + 0.19)]) if ended.is_set() else watched()
        counted = {"most_total": 0, "most": {}, "pools": {}}
        ended_count = {"most_total": 99, "most": {}, "pools": {}}  # after the run: not its figure
        return [
            {
                "cursor_analysis": False,
                "sessions": {"queued": [0.0], "held": [(ends - 0.02, ends - 0.01, "unit")]},
                "connections": ended_count if ended.is_set() else counted,
                "stalls": stalls,
            }
        ]

    class Offered:
        def __init__(self, *args: Any, **_: Any) -> None:
            nonlocal ends
            ends = args[4]
            self.stalls: list[Any] = []

        def collect(self) -> None:
            ended.set()
            self.stalls.append(watched())

        def between(self, began: float, end: float) -> list[Answer]:
            return [refusal(end - 0.01, 0.2), Answer("o", began, began, 0.01, 200, decision="d")]

    class Idle:
        """The driver's watch: what it keeps itself is the other tests' (`Watch`), so that this
        one, of what the part asks of it and when, waits for nothing and reads no clock."""

        asked: ClassVar[list[str]] = []

        def collector(self) -> Idle:
            self.asked.append("collector")
            return self

        def on_thread(self) -> Idle:
            self.asked.append("on_thread")
            return self

        def stop(self) -> None:
            assert ended.is_set()  # never before the last answer is in
            self.asked.append("stop")

        def take(self) -> dict[str, Any]:
            if "stop" in self.asked:
                return watched([(ends - 0.01, ends + 0.05)])
            return watched([(ends - 0.1, ends - 0.07)], [(ends - 0.1, ends - 0.09)])

    run = SimpleNamespace(ports=[1], admin="", env={"MENDARI_MAX_DECISIONS": "12"}, take=take)
    made = {"ok": True, "keys": {job.LOAD_ORG: "synthetic"}, "people": {}}
    monkeypatch.setattr(job, "world", lambda *_: nullcontext(run))
    monkeypatch.setattr(job, "servers", lambda *_: nullcontext(run))
    monkeypatch.setattr(job, "run_in_tree", lambda *_: made)
    monkeypatch.setattr(job, "recorded_ids", lambda _: {"d"})
    monkeypatch.setattr(job, "Probes", lambda *_: SimpleNamespace(summary=dict))
    monkeypatch.setattr(job, "Offer", Offered)
    monkeypatch.setattr(job, "sleep_until", lambda _: None)
    monkeypatch.setattr(job, "Watch", Idle)
    args = argparse.Namespace(
        tree=ROOT, shape="install", database_url="", seconds=1.0, factor=1.0, diagnostics=None
    )
    found = job.overload(args, json.loads(job.BASELINE.read_text()), "direct", "", tmp_path)
    assert run.lightweight and found["counter"] == {
        "cursor_analysis": False,
        "sessions_by_process": [1],
        "holds_by_process": [1],
    }
    stalls = found["stalls"]
    assert stalls["late_refusals"]["latest"][0]["server_loop_ms"] >= 150
    assert Idle.asked == ["collector", "on_thread", "stop"]
    assert stalls["runner"]["late_ticks"] == 2  # the one still running at `ends` with it
    assert stalls["runner"]["collections"] == {"2": 1}
    assert found["connections"]["most_by_process"] == [0]


def test_the_wait_for_a_cpu_is_unknown_where_the_system_does_not_say() -> None:
    queued = load_stalls._runqueue_ns()
    if Path("/proc/thread-self/schedstat").exists():
        assert queued is not None and queued >= 0
    else:
        assert queued is None
