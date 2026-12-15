# SPDX-License-Identifier: Apache-2.0
"""What the load job says of a late refusal (`tests/support/load_stalls.py`): whose stall it
waited for, the server's, its client's or the machine's. The arithmetic is held on written
figures; the watches only on what they must record, never on how fast this machine is."""

from __future__ import annotations

import asyncio
import gc
import http.client
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI

from mendari.server import security_log
from tests.support import load_stalls
from tests.support.load_job import Answer, judge_overload, stalls_found, summary_lines
from tests.support.load_stalls import HEADER, Watch, attribute, decode, overlap
from tests.test_load_job import overload_found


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
        # A machine that stalls everything is not the server, whatever the server's own watch says.
        (watched(STALL), watched(STALL), watched(STALL), "runner"),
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


def test_the_wait_for_a_cpu_is_unknown_where_the_system_does_not_say() -> None:
    queued = load_stalls._runqueue_ns()
    if Path("/proc/thread-self/schedstat").exists():
        assert queued is not None and queued >= 0
    else:
        assert queued is None
