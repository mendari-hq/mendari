# SPDX-License-Identifier: Apache-2.0
"""Where a late refusal's time went, for the load job (`tests/support/load_job.py`).

The job holds a refusal to 100 ms as its caller saw it. That time is the server's, its
client's or the machine's, and the figure alone does not say which. So three kinds of process
each keep a `Watch`: the server (on its event loop, which answers every refusal), each client
process and the driver, which is otherwise idle (on a thread). A watch records

- each time its tick woke later than `LATE_S` after it was due, with what the ticking thread had
  of it: the CPU, and on Linux the wait for one (`/proc/thread-self/schedstat`: the runner gave
  the thread no CPU). These are deltas between samples. A wait inside a sample can delay the
  tick itself, so its wall deadline starts at the previous wake, before taking the samples.
  The thread can also sleep, wait for the interpreter's lock or block in a system call.
  Record total process CPU over the same span to distinguish work by other threads
  from an idle process. Parallel threads can use more CPU than elapsed time.
- each pause of the garbage collector of `PAUSE_S` or more, which holds that lock from its start
  to its end, so that no thread of the process runs Python meanwhile, with the CPU it took.

The server also tells each caller when its request reached the application and when its answer
left it (`HEADER`). Every figure is on `time.perf_counter()`, which every process of a machine
reads alike. `attribute` puts them together. It measures, and judges nothing: the job's bounds
are the job's.

Only the standard library at import: a server of an older tree loads this file by its path
(`load_server.py`)."""

from __future__ import annotations

import asyncio
import gc
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from typing import Any

HEADER = "x-load-seen"
# How often a watch ticks, and how late a tick is one to keep.
TICK_S = 0.010
LATE_S = 0.020
# A collection this long is kept on its own; a shorter one is only counted.
PAUSE_S = 0.005
# The worst kept in a report.
WORST = 5

Span = tuple[float, float]
Watched = dict[str, Any]

# What a late answer's time is put down to: each of these that covers half of it.
CAUSES = ("runner", "server_gc", "server_loop", "client")


def _runqueue_ns() -> int | None:
    """How long this thread has waited for a CPU since it began, or None off Linux."""
    try:
        with open("/proc/thread-self/schedstat", encoding="ascii") as file:
            return int(file.read().split()[1])
    except (OSError, IndexError, ValueError):
        return None


class Watch:
    """One process's stalls: its collector's pauses, and its ticks that woke late."""

    def __init__(self) -> None:
        self.pauses: list[tuple[float, float, int, float]] = []  # start, end, generation, CPU
        self.collections: Counter[int] = Counter()
        self.late: list[dict[str, Any]] = []
        self._collecting = (0.0, 0.0)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._task: asyncio.Task[None] | None = None  # kept: the loop holds a task weakly

    def collector(self) -> Watch:
        """Time every collection of this process from now on."""
        gc.callbacks.append(self._collected)
        return self

    def _collected(self, phase: str, info: dict[str, int]) -> None:
        now = time.perf_counter()
        if phase == "start":
            self._collecting = now, time.thread_time()
            return
        began, cpu = self._collecting
        self.collections[info["generation"]] += 1
        if now - began >= PAUSE_S:
            self.pauses.append((began, now, info["generation"], time.thread_time() - cpu))

    def _had(self) -> tuple[float, float, int | None]:
        return time.thread_time(), time.process_time(), _runqueue_ns()

    def _woke(self, due: float, before: tuple[float, float, int | None]) -> float:
        """Return the wake time before any diagnostics. Start the next interval there."""
        now = time.perf_counter()
        if now - due < LATE_S:
            return now
        cpu, process, queued = self._had()
        self.late.append(
            {
                "due": due,
                "woke": now,
                "cpu_ms": (cpu - before[0]) * 1000,
                "process_cpu_ms": (process - before[1]) * 1000,
                "runqueue_ms": None
                if queued is None or before[2] is None
                else (queued - before[2]) / 1e6,
            }
        )

        return now

    async def ticks(self, due: float) -> None:
        """Tick on the running event loop until cancelled. A long pause costs one tick."""
        while True:
            before = self._had()
            await asyncio.sleep(max(0.0, due - time.perf_counter()))
            due = self._woke(due, before) + TICK_S

    def on_loop(self) -> None:
        """Begin ticking on the running event loop, once."""
        if self._task is None:
            due = time.perf_counter() + TICK_S
            self._task = asyncio.get_running_loop().create_task(self.ticks(due))

    def on_thread(self) -> Watch:
        """Tick on a thread of this process's own until `stop`."""
        first = time.perf_counter() + TICK_S

        def tick() -> None:
            due = first
            while not self._stop.is_set():
                before = self._had()
                time.sleep(max(0.0, due - time.perf_counter()))
                due = self._woke(due, before) + TICK_S

        self._thread = threading.Thread(target=tick, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        """Stop, once the thread's last tick has woken: a stall it is in is kept too."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(30)
        with suppress(ValueError):
            gc.callbacks.remove(self._collected)

    def take(self) -> Watched:
        """What was recorded since the last `take`."""
        pauses, self.pauses = self.pauses, []
        late, self.late = self.late, []
        collections, self.collections = self.collections, Counter()
        return {"pauses": pauses, "late": late, "collections": dict(collections)}


def joined(taken: Watched, rest: Watched) -> Watched:
    """What a run's `take` recorded with a later one's `rest`: the stalls still running at the
    first, which are recorded only when they end. The collections counted stay the first's."""
    return {
        "pauses": [*taken["pauses"], *rest["pauses"]],
        "late": [*taken["late"], *rest["late"]],
        "collections": taken["collections"],
    }


def install(watch: Watch, patch: Callable[[Any, str, Any], None] = setattr) -> None:
    """In a server's process: watch its collector and its event loop, and tell each caller when
    its request reached the application and when its answer left it."""
    from mendari.server import security_log

    watch.collector()
    request = security_log.RequestLog.__call__

    async def seen(self: Any, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await request(self, scope, receive, send)
            return
        entered = time.perf_counter()
        watch.on_loop()

        async def answered(message: Any) -> None:
            if message["type"] == "http.response.start":
                told = f"{entered!r} {time.perf_counter()!r}".encode()
                message = {
                    **message,
                    "headers": [*message.get("headers", []), (HEADER.encode(), told)],
                }
            await send(message)

        await request(self, scope, receive, answered)

    patch(security_log.RequestLog, "__call__", seen)


def decode(header: str | None) -> Span | None:
    """When the request reached the application and when its answer left it."""
    try:
        entered, left = (float(part) for part in (header or "").split())
    except ValueError:
        return None
    return entered, left


def overlap(span: Span, spans: Iterable[Span]) -> float:
    """How much of `span` the `spans` cover, each instant counted once."""
    covered, reached = 0.0, span[0]
    for start, end in sorted(spans):
        start, end = max(start, reached), min(end, span[1])
        if end > start:
            covered += end - start
            reached = end
    return covered


def _late(watched: Watched) -> list[Span]:
    return [(each["due"], each["woke"]) for each in watched["late"]]


def _pauses(watched: Watched) -> list[Span]:
    return [(start, end) for start, end, *_ in watched["pauses"]]


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)


def summary(watched: Sequence[Watched], began: float, ends: float) -> dict[str, Any]:
    """What `watched` (one process or several of a kind) recorded between `began` and `ends`."""
    late = [
        (each, pauses)
        for one in watched
        for pauses in (_pauses(one),)
        for each in one["late"]
        if each["woke"] > began and each["due"] < ends
    ]
    pauses = [
        pause for one in watched for pause in one["pauses"] if pause[1] > began and pause[0] < ends
    ]
    collections: Counter[int] = Counter()
    for one in watched:
        collections.update({int(k): v for k, v in one["collections"].items()})
    worst = sorted(late, key=lambda item: item[0]["due"] - item[0]["woke"])[:WORST]
    longest = sorted(pauses, key=lambda pause: pause[0] - pause[1])[:WORST]
    return {
        "collections": {str(k): collections[k] for k in sorted(collections)},
        "pauses": len(pauses),
        "longest_pauses": [
            {
                "at_s": round(start - began, 2),
                "ms": _ms(end - start),
                "cpu_ms": _ms(cpu),
                "generation": generation,
            }
            for start, end, generation, cpu in longest
        ],
        "late_ticks": len(late),
        "latest_ticks": [
            {
                "at_s": round(each["due"] - began, 2),
                "ms": _ms(each["woke"] - each["due"]),
                "cpu_ms": round(each["cpu_ms"], 1),
                "process_cpu_ms": None
                if each.get("process_cpu_ms") is None
                else round(each["process_cpu_ms"], 1),
                "runqueue_ms": None
                if each["runqueue_ms"] is None
                else round(each["runqueue_ms"], 1),
                "gc_ms": _ms(overlap((each["due"], each["woke"]), its)),
            }
            for each, its in worst
        ],
    }


def by_second(
    watched: Sequence[Watched], began: float, ends: float
) -> dict[str, list[float] | list[float | None]]:
    """In each second from `began` to `ends` (by when each was due), how late the late ticks were
    in all, the span they were measured over, and what the ticking thread had of that span: its
    CPU and the wait for one (None where a tick of that second does not say, as off Linux). Both
    are counted from before the tick slept, so the span is the lateness and `TICK_S` more a tick.
    What is left of the span is the wait for the interpreter's lock or for a system call, and as
    much of the ticks' own sleep as the thread had nothing to do in: at most `TICK_S` a tick."""
    seconds = max(1, round(ends - began))
    late_ms, span_ms, cpu_ms = ([0.0] * seconds for _ in range(3))
    runqueue_ms: list[float | None] = [0.0] * seconds
    for each in (each for one in watched for each in one["late"]):
        second = int((each["due"] - began) // 1)
        if 0 <= second < seconds:  # a later one is of the take after the last answer
            late = each["woke"] - each["due"]
            late_ms[second] += late * 1000
            span_ms[second] += (late + TICK_S) * 1000
            cpu_ms[second] += each["cpu_ms"]
            waited, queued = runqueue_ms[second], each["runqueue_ms"]
            runqueue_ms[second] = None if waited is None or queued is None else waited + queued
    return {
        "late_ms": [round(value, 1) for value in late_ms],
        "span_ms": [round(value, 1) for value in span_ms],
        "cpu_ms": [round(value, 1) for value in cpu_ms],
        "runqueue_ms": [None if value is None else round(value, 1) for value in runqueue_ms],
    }


def attribute(
    answers: Sequence[Any],
    servers: Sequence[Watched],
    clients: Sequence[Watched],
    driver: Watched,
    began: float,
) -> dict[str, Any]:
    """Where the time of each of `answers` (the late ones: `sent`, `took`, `worker`, `client`,
    `seen`) went: before the application saw it, in it and after it; and how much of it the
    server's collector, the server's loop, its client and the idle driver were stalled for. Each
    counts under every one of `CAUSES` that covers at least half of it, joined by `+` (a
    collection holds the server's loop too, and is then said alone), else `undetermined`.

    `runner` is the idle driver's late ticks, less its own collections: what a busy machine gives
    everyone, the server's own use of its CPUs included. So it does not clear the server."""
    causes: Counter[str] = Counter()
    own = _pauses(driver)
    each_said = []
    for each in answers:
        span = (each.sent, each.sent + each.took)
        server, client = servers[each.worker], clients[each.client]
        covered = {
            "runner": overlap(span, [*_late(driver), *own]) - overlap(span, own),
            "server_gc": overlap(span, _pauses(server)),
            "server_loop": overlap(span, _late(server)),
            "client": overlap(span, [*_late(client), *_pauses(client)]),
        }
        half = [name for name in CAUSES if covered[name] >= each.took / 2]
        if "server_gc" in half and "server_loop" in half:
            half.remove("server_loop")
        cause = "+".join(half) or "undetermined"
        causes[cause] += 1
        seen = decode(each.seen)
        each_said.append(
            {
                "at_s": round(each.sent - began, 2),
                "took_ms": _ms(each.took),
                "before_ms": None if seen is None else _ms(seen[0] - span[0]),
                "inside_ms": None if seen is None else _ms(seen[1] - seen[0]),
                "after_ms": None if seen is None else _ms(span[1] - seen[1]),
                **{f"{name}_ms": _ms(value) for name, value in covered.items()},
                "cause": cause,
            }
        )
    each_said.sort(key=lambda said: -said["took_ms"])
    return {"causes": dict(causes), "latest": each_said[:WORST]}
