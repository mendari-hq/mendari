# SPDX-License-Identifier: Apache-2.0
"""No wait without a limit (ADR-0029; docs/engineering-standard.md, statement 5;
notes/plans/e3-completion.md, batch 8): every wait the package's source makes (a pool's
connection, a queue's get, an event's or a condition's wait, a lock's acquire, a thread's join,
a future's result, an advisory lock, a sleep outside `core/clock.py`, a subprocess's wait, an
answer read as it comes, an HTTP client that reads answers whole) is bounded by its form, as
`tests/support/waits.py` reads it, or listed here with why.

A site is named by its file, function, kind and call's text, never by its line: one that moves
keeps its record, one whose call changes is found again. A listed site no longer found fails, so
that the list says only what is true. The forms that bound a wait are recognised from the code,
never from a name: `hub/regression.py`'s two `child.wait()` pass because a started
`threading.Timer` kills that child, and the wait in its `finally` follows a kill
(`test_a_timer_that_kills_bounds_a_wait_and_one_that_does_not_does_not`)."""

from __future__ import annotations

from collections import Counter

import pytest

from mendari.core.db import Bounds
from tests.conftest import ROOT
from tests.support.waits import CLOCK, read_package, read_source

PACKAGE = ROOT / "src" / "mendari"

# Each wait whose form does not bound it, with how many such calls its function makes and why
# it waits no longer than it may. A sleep outside `core/clock.py` is always listed: it is
# bounded by its length, and is here because the simulator's clock does not replace it.
LISTED: dict[tuple[str, str, str, str], tuple[int, str]] = {
    ("alerts.py", "send", "sleep", "_sleep(RETRY_DELAYS[min(tried - 2, len(RETRY_DELAYS) - 1)])"): (
        1,
        "an alert's pause between its posts, of a length given (`RETRY_DELAYS`), on the "
        "alert's own thread, never a request's; replaced in its tests",
    ),
    (
        "core/db.py",
        "_Watchdog._run",
        "wait",
        "self._lock.wait(None if wakes == math.inf else wakes - now)",
    ): (
        1,
        "the watchdog's own thread, waiting for the next armed round trip's end, or, with none "
        "armed, until one is armed (`arm` notifies it): nobody waits on this thread",
    ),
    (
        "core/db.py",
        "PostgresBackend._transaction",
        "connection",
        "pool.connection(timeout=waited)",
    ): (
        1,
        "a wait for a connection of the store's pool: `MENDARI_DB_CONNECT_WAIT_S` (30 s; a "
        "counter's the lock's bound at most) and the work's own time left (`_at_most`); with "
        "the setting 0, the operator's choice of no bound of Mendari's, `_connection_wait` "
        "gives `threading.TIMEOUT_MAX`, as commit_with's statement bound off is listed below",
    ),
    (
        "core/db.py",
        "PostgresSession.commit_with",
        "wait",
        "self.connection.wait(generators.send(self.connection.pgconn))",
    ): (
        1,
        "psycopg's wait for a pipeline's bytes to leave, armed just before on the watchdog "
        "(`_WATCHDOG.arm`, twice the statement's bound and the client's margin), which shuts "
        "the socket and ends it; with the statement's bound off (0), the operator's choice, the "
        "server's TCP keepalives (`client_options`) end it",
    ),
    ("parallel.py", "parallel_map", "futures", "wait(futures, return_when=FIRST_EXCEPTION)"): (
        1,
        "the caller's own items, each bounded by its own waits (a decision's deadline, a "
        "provider's timeouts or the archive session's shared deadline checked on each "
        "worker and S3 request). A stop or Ctrl-C cancels what has not started",
    ),
    ("parallel.py", "parallel_map", "result", "future.result()"): (
        2,
        "the same items' answers, read after `wait` (above) found them done or failed",
    ),
    ("providers/http.py", "_posted", "wait", "asking.wait()"): (
        1,
        "a model account's pacing (`providers/pace.py`, `Asking.wait`): its own waits are "
        "found here, a turn taken with a timeout of `STEP_S` and a sleep of at most what the "
        "run's deadline leaves, so it ends with the run",
    ),
    ("providers/http.py", "_posted", "sleep", "_sleep(delay)"): (
        1,
        "a provider's retry pause, of a length given (its `Retry-After`, or the backoff), "
        "never more than `MAX_RETRY_WAIT_S` nor what the call's deadline leaves",
    ),
    ("providers/pace.py", "Asking.wait", "sleep", "_sleep(min(STEP_S, left))"): (
        1,
        "the pacing's step: at most `STEP_S`, and at most what the run's deadline leaves",
    ),
    ("retrying.py", "_pause", "sleep", "time.sleep(seconds)"): (
        1,
        "the client's pause between tries (`mendari.client`), of a length given: a "
        "`Retry-After` of at most `LONGEST_WAIT_S`, or the backoff, within its deadline",
    ),
    ("client/_logs.py", "LogHeads._locked", "sleep", "time.sleep(LOCK_STEP_S)"): (
        1,
        "the client's wait for another process's lock on its state file of the log's heads, "
        "`LOCK_STEP_S` at a time, until `LOCK_WAIT_S` (10 s) has passed: then `state`",
    ),
    ("sandbox/fhir_workflow.py", "wait_for", "sleep", "time.sleep(3)"): (
        1,
        "the sandbox's worker (docker compose's demo, not the engine) polling for its FHIR "
        "server, 3 s at a time, until its deadline",
    ),
    ("sandbox/fhir_workflow.py", "run_worker", "sleep", "time.sleep(interval)"): (
        1,
        "the sandbox's worker between its batches, its interval given",
    ),
    ("core/log/receipts.py", "Signal.changed", "wait", "waiting[1].wait()"): (
        1,
        "a `Prefer: wait` caller's wait for a signed head, on the event loop: inside "
        "`asyncio.wait_for` with the caller's timeout (at most 5 s, its deadline's)",
    ),
    ("core/turns.py", "Turns._ask_on_loop", "wait", "granted.wait()"): (
        1,
        "a decision's wait for its turn, on the event loop: inside `asyncio.timeout` with the "
        "time of the line below; past it the decision goes on without its turn",
    ),
    ("core/turns.py", "Turns._wait_on_thread", "wait", "granted.wait(self._patience(turn))"): (
        1,
        "a decision's wait for its turn, on its thread: `WAIT_S` (1 s) at most, `PIECE_WAIT_S` "
        "(5 s) over all of one decision's, and never past its work's own time "
        "(tests/test_turns.py)",
    ),
    ("server/guard.py", "to_its_threads_end", "futures", "asyncio.wait((task,))"): (
        1,
        "a request cancelled while its work runs on a thread: the work's end is waited for, "
        "and that work's every wait is bounded (this list); the thread cannot be stopped",
    ),
    (
        "providers/http.py",
        "_shared_client",
        "client",
        "_ORIGINAL_CLIENT(follow_redirects=False, limits=httpx.Limits("
        "max_connections=_POOLED_SIZE, max_keepalive_connections=32))",
    ): (
        1,
        "the providers' pooled client: read only by `_post_once`'s stream, which checks the "
        "attempt's end and the decision's deadline as each part arrives (a `stream` site, "
        "bounded by its form), and every step of its connections through `Budgeted`",
    ),
    (
        "providers/http.py",
        "_posted",
        "client",
        "httpx.Client(timeout=timeout, follow_redirects=False)",
    ): (
        1,
        "a provider's own client where the pooled one is replaced (tests): read only by "
        "`_post_once`'s stream, as the pooled one",
    ),
    (
        "providers/reach.py",
        "public_client",
        "client",
        "httpx.Client(transport=transport, follow_redirects=False, trust_env=False)",
    ): (
        1,
        "an agent's service reached on the public internet: read only by `_post_once`'s "
        "stream, as the providers' pooled client",
    ),
    ("standards/bulk.py", "_wait", "sleep", "sleep(pause)"): (
        1,
        "a Bulk Data export's poll, its pause the server's `Retry-After` or the backoff, "
        "refused before it would pass the export's limit (`limit`)",
    ),
}


def unlisted(found: Counter[tuple[str, str, str, str]]) -> list[str]:
    """What the source holds that the list does not say, and what the list says that the source
    no longer holds."""
    said = []
    for key, count in sorted(found.items()):
        listed = LISTED.get(key, (0, ""))[0]
        if count > listed:
            said.append(f"unbounded and not listed ({count - listed}): {key}")
    for key, (count, _) in sorted(LISTED.items()):
        if found.get(key, 0) < count:
            said.append(f"listed and no longer found: {key}")
    return said


def test_every_wait_in_the_package_is_bounded_or_listed_with_why() -> None:
    sites = read_package(PACKAGE)
    found = Counter(site.key for site in sites if not site.bounded)
    assert not unlisted(found), "\n".join(unlisted(found))
    assert all(reason.strip() for _, reason in LISTED.values())
    # The walk finds what it should: the pool's connection, an advisory lock, the timer's waits.
    kinds = {site.kind for site in sites}
    assert {"connection", "advisory lock", "wait", "acquire", "sleep", "stream", "client"} <= kinds
    assert not [site for site in sites if site.kind == "sleep" and site.path == CLOCK]


def test_the_plans_seven_sites_are_each_judged() -> None:
    """The first search's seven (the plan's batch 8): the sleeps of a given length outside the
    clock and the sandbox's, listed; the clock's own, allowed there; the pacing wait, listed with
    its bound; `hub/regression.py`'s two `child.wait()`, bounded by their form alone."""
    sites = {(site.path, site.text): site for site in read_package(PACKAGE)}
    assert not sites[("retrying.py", "time.sleep(seconds)")].bounded
    assert ("core/clock.py", "_time.sleep(seconds)") not in sites  # the clock's own
    assert not sites[("sandbox/fhir_workflow.py", "time.sleep(3)")].bounded
    assert not sites[("sandbox/fhir_workflow.py", "time.sleep(interval)")].bounded
    assert not sites[("providers/http.py", "asking.wait()")].bounded
    regression = [site for site in read_package(PACKAGE) if site.path == "hub/regression.py"]
    waits = [site for site in regression if site.text == "child.wait()"]
    assert len(waits) == 2 and all(site.bounded for site in waits)
    assert not [key for key in LISTED if key[0] == "hub/regression.py"]


def test_the_bounds_an_advisory_lock_relies_on_are_sent() -> None:
    """An advisory lock passes where its statement is built with the transaction's bounds:
    those carry `lock_timeout`, the lock's bound, at the defaults."""
    begun = Bounds().begin("READ COMMITTED", lock_key=7)
    assert "SET LOCAL lock_timeout = 5000" in begun
    assert begun.index("lock_timeout") < begun.index("pg_advisory_xact_lock(7)")


PLANTED = """
import subprocess
import threading
import time
from concurrent.futures import wait
from contextvars import ContextVar

_NOW = ContextVar("now", default=None)
_nap = time.sleep


def event(e: threading.Event) -> None:
    e.wait()


def condition(c: threading.Condition) -> None:
    c.wait_for(lambda: True)


def queue(q) -> None:
    q.get()


def pool(p) -> None:
    with p.connection():
        pass


def thread(t: threading.Thread) -> None:
    t.join()


def future(f) -> None:
    f.result()


def futures(fs) -> None:
    wait(fs)


def process(args) -> None:
    subprocess.run(args)
    child = subprocess.Popen(args)
    child.communicate()
    child.wait()


def sleeps(nap=time.sleep) -> None:
    time.sleep(1)
    _nap(1)
    nap(1)


def locks(lock: threading.Lock) -> None:
    lock.acquire()


def advisory(db) -> None:
    db.execute("SELECT pg_advisory_xact_lock(1)")


def maybe_none(e: threading.Event, t: float | None) -> None:
    e.wait(None if t is None else t)


def bounded(e, c, q, p, t, f, lock, args, db, bounds) -> None:
    e.wait(1.5)
    c.wait_for(lambda: True, 2)
    q.get(timeout=1)
    q.get(block=False)
    with p.connection(timeout=3):
        pass
    t.join(timeout=4)
    f.result(timeout=5)
    lock.acquire(timeout=6)
    lock.acquire(blocking=False)
    subprocess.run(args, timeout=7)
    _NOW.get()
    db.execute(bounds.begin("READ COMMITTED") + "; SELECT pg_advisory_xact_lock(1)")
    db.execute("SELECT pg_try_advisory_xact_lock(1)")
"""


def test_a_planted_unbounded_wait_of_each_kind_is_found() -> None:
    """Each kind's unbounded form, planted, is found; its bounded forms, beside them, are not;
    the list would have to say each of the first. Seen failing on the package with one of them
    planted in `core/db.py` (`threading.Event().wait()`): the first test names it."""
    sites = read_source(PLANTED, "planted.py")
    loose = sorted((site.function, site.kind) for site in sites if not site.bounded)
    assert loose == sorted(
        [
            ("advisory", "advisory lock"),
            ("condition", "wait"),
            ("event", "wait"),
            ("future", "result"),
            ("futures", "futures"),
            ("locks", "acquire"),
            ("maybe_none", "wait"),
            ("pool", "connection"),
            ("process", "subprocess"),
            ("process", "subprocess"),
            ("process", "wait"),
            ("queue", "get"),
            ("sleeps", "sleep"),
            ("sleeps", "sleep"),
            ("sleeps", "sleep"),
            ("thread", "join"),
        ]
    )
    assert all(site.bounded for site in sites if site.function == "bounded")
    assert len([site for site in sites if site.function == "bounded"]) == 11
    planted = Counter(site.key for site in sites if not site.bounded)
    assert len(unlisted(planted)) == len(planted) + len(LISTED)


TIMED = """
import subprocess
import threading


def killed_by_its_timer(args) -> None:
    child = subprocess.Popen(args)

    def stop() -> None:
        child.kill()

    timer = threading.Timer(5, stop)
    timer.start()
    try:
        child.wait()
    finally:
        timer.cancel()
    child.kill()
    child.wait()


def a_timer_that_kills_another(args, other) -> None:
    child = subprocess.Popen(args)

    def stop() -> None:
        other.kill()

    timer = threading.Timer(5, stop)
    timer.start()
    child.wait()


def a_timer_never_started(args) -> None:
    child = subprocess.Popen(args)
    timer = threading.Timer(5, lambda: child.kill())
    child.wait()
    timer.start()


def a_wait_before_its_kill(args) -> None:
    child = subprocess.Popen(args)
    child.wait()
    child.kill()
"""


def test_a_timer_that_kills_bounds_a_wait_and_one_that_does_not_does_not() -> None:
    """A wait passes on a started timer that kills the object waited on, or a kill just before
    it; a timer that kills something else, one started after the wait and a kill after the
    wait bound nothing. And `hub/regression.py` with its timer's kill taken out is found."""
    sites = read_source(TIMED, "timed.py")
    judged = [(site.function, site.bounded) for site in sites if site.kind == "wait"]
    assert judged == [
        ("killed_by_its_timer", True),
        ("killed_by_its_timer", True),
        ("a_timer_that_kills_another", False),
        ("a_timer_never_started", False),
        ("a_wait_before_its_kill", False),
    ]
    source = (PACKAGE / "hub" / "regression.py").read_text(encoding="utf-8")
    stop = "                killed.set()\n                child.kill()\n"
    assert source.count(stop) == 1
    unkilled = read_source(source.replace(stop, "                killed.set()\n"), "r.py")
    waits = [site.bounded for site in unkilled if site.text == "child.wait()"]
    assert waits == [False, True]  # the timer's no longer kills; the reaping still follows one


@pytest.mark.parametrize("planted", ["threading.Event().wait()", "time.sleep(1)"])
def test_the_package_with_a_planted_wait_fails_the_listing(planted: str) -> None:
    """The listing's check over the package's own source with one unbounded wait planted in
    `core/db.py`'s `Bounds.limits`: the planted call is named, and nothing else."""
    sources = {
        path.relative_to(PACKAGE).as_posix(): path.read_text(encoding="utf-8")
        for path in PACKAGE.rglob("*.py")
    }
    db = sources["core/db.py"]
    anchor = "        idle_s = self.idle_s\n        if long and idle_s:\n"
    assert db.count(anchor) == 1
    sources["core/db.py"] = db.replace(anchor, f"        {planted}\n{anchor}")
    found: Counter[tuple[str, str, str, str]] = Counter()
    for path, source in sources.items():
        found.update(site.key for site in read_source(source, path) if not site.bounded)
    # The package-wide context variables aside (read_package knows them), as read_package reads.
    baseline: Counter[tuple[str, str, str, str]] = Counter(
        site.key for site in read_package(PACKAGE) if not site.bounded
    )
    added = found - baseline
    said = [line for line in unlisted(baseline + added) if "Bounds.limits" in line]
    assert len(said) == 1 and planted in said[0], said


FORMS = """
import asyncio
import concurrent.futures
import math
import subprocess as sp
import threading
import time as t
from concurrent import futures
from subprocess import check_output, run


def _wait_of(bound_s):
    return bound_s or threading.TIMEOUT_MAX


class Held:
    timeout = None

    def acquired(self, lock):
        lock.acquire(True, self.timeout)


def parameter_none(e, timeout=None):
    e.wait(timeout)


def get_parameter_none(q, timeout=None):
    q.get(timeout=timeout)


def endless(e, lock):
    e.wait(float('inf'))
    e.wait(math.inf)
    lock.acquire(True, -1)
    lock.acquire(timeout=-1)


def off_switch(pool, own_s):
    waited = min(_wait_of(own_s), 5)
    with pool.connection(timeout=waited):
        pass


def aliased(args):
    t.sleep(5)
    sp.run(args)
    run(args)
    check_output(args)


def positional(q, th, f):
    q.get(True)
    q.get(True, None)
    th.join(None)
    f.result(None)


def futures_waits(fs, tasks):
    concurrent.futures.wait(fs)
    futures.wait(fs)
    asyncio.wait(tasks)


def timer_cancelled_first(args):
    child = sp.Popen(args)
    timer = threading.Timer(5, lambda: child.kill())
    timer.start()
    timer.cancel()
    child.wait()


def timer_in_a_branch(args, timed):
    child = sp.Popen(args)
    timer = threading.Timer(5, lambda: child.kill())
    if timed:
        timer.start()
    child.wait()


def bounded(e, q, th, f, lock, fs, pool, given, t2=5.0):
    e.wait(t2)
    e.wait(given)
    q.get(True, 3)
    q.get(False)
    th.join(5)
    f.result(2.5)
    lock.acquire(True, 1)
    futures.wait(fs, 5)
    concurrent.futures.wait(fs, timeout=5)
    waited = min(given, 5)
    with pool.connection(timeout=waited):
        pass
"""


def test_the_forms_the_review_found_are_judged_by_what_they_wait_for() -> None:
    """The two reviews' forms (E3 batch 8): a `None` default, a class attribute set to `None`,
    `float('inf')`, `math.inf`, a negative time, the off switch's `TIMEOUT_MAX` through a local
    and a function of the module, aliased imports of `time`, `subprocess` and
    `concurrent.futures`, positional `True` and `None`, `futures.wait` and `asyncio.wait`, a
    timer cancelled before the wait or started only in a branch: each found, and found
    unbounded; their bounded forms beside them are not."""
    sites = read_source(FORMS, "forms.py")
    loose = sorted((site.function, site.kind) for site in sites if not site.bounded)
    assert loose == sorted(
        [
            ("Held.acquired", "acquire"),
            ("parameter_none", "wait"),
            ("get_parameter_none", "get"),
            ("endless", "wait"),
            ("endless", "wait"),
            ("endless", "acquire"),
            ("endless", "acquire"),
            ("off_switch", "connection"),
            ("aliased", "sleep"),
            ("aliased", "subprocess"),
            ("aliased", "subprocess"),
            ("aliased", "subprocess"),
            ("positional", "get"),
            ("positional", "get"),
            ("positional", "join"),
            ("positional", "result"),
            ("futures_waits", "futures"),
            ("futures_waits", "futures"),
            ("futures_waits", "futures"),
            ("timer_cancelled_first", "wait"),
            ("timer_in_a_branch", "wait"),
        ]
    )
    held = [site for site in sites if site.function == "bounded"]
    assert len(held) == 10 and all(site.bounded for site in held), held


STREAMS = """
import time

from mendari.core import clock


def no_deadline(response):
    for chunk in response.iter_bytes():
        pass


def a_check_that_does_not_raise(response, deadline):
    for chunk in response.iter_raw():
        if clock.monotonic() > deadline:
            break


def a_check_before_the_loop(response, deadline):
    if clock.monotonic() > deadline:
        raise TimeoutError
    for line in response.iter_lines():
        pass


def a_check_of_something_else(response, cap):
    taken = 0
    for chunk in response.iter_bytes():
        taken += len(chunk)
        if taken > cap:
            raise ValueError


def joined(response):
    return b"".join(response.iter_bytes())


async def awaited(response):
    async for chunk in response.aiter_bytes():
        pass


def bounded(response, deadline, stop):
    for chunk in response.iter_bytes():
        if clock.monotonic() > deadline:
            raise TimeoutError
    for text in response.iter_text():
        if (stop is not None and stop()) or time.monotonic() > deadline:
            raise TimeoutError("late")
    for chunk in response.iter_raw():
        if len(chunk) > 5:
            raise ValueError
        elif _monotonic() - deadline > 0:
            raise TimeoutError


async def bounded_async(response, deadline):
    async for chunk in response.aiter_bytes():
        if clock.monotonic() > deadline:
            raise TimeoutError
"""


def test_an_answer_read_as_it_comes_is_bounded_only_by_a_deadline_checked_in_its_loop() -> None:
    """httpx's timeout bounds each read, never the whole answer (a host that sends a byte a
    little inside it holds the reader as long as it likes): a stream's read passes only as a
    loop whose body compares a monotonic clock and raises. A loop with no such check, a check
    that does not raise, one before the loop, one of the size alone, and a read joined whole
    are each found unbounded; the bounded forms beside them are not."""
    sites = [site for site in read_source(STREAMS, "streams.py") if site.kind == "stream"]
    loose = sorted(site.function for site in sites if not site.bounded)
    assert loose == sorted(
        [
            "no_deadline",
            "a_check_that_does_not_raise",
            "a_check_before_the_loop",
            "a_check_of_something_else",
            "joined",
            "awaited",
        ]
    )
    held = [site for site in sites if site.function in ("bounded", "bounded_async")]
    assert len(held) == 4 and all(site.bounded for site in held), held


# The deadline check of each answer the package reads as it comes, as its source writes it, and
# what it was before (the E5 re-check's three readers): with that, the reader is found unbounded.
# `_send`'s was a decision's `stop` alone, which a read given none does not have.
DEADLINES = {
    "hub/client.py": [
        (
            "                if clock.monotonic() > deadline:\n"
            "                    raise HubError(f\"the registry's {what} took longer than "
            '{limit:g} s")\n',
            "",
            "RegistryClient._bounded",
        )
    ],
    "standards/fhir_client.py": [
        (
            "                    if clock.monotonic() > deadline:\n"
            "                        raise _late()\n",
            "",
            "GuardedHttp.raw",
        ),
        (
            "                        if clock.monotonic() > deadline:\n"
            "                            raise FhirError(\n"
            '                                f"the download took longer than {bound_s:g} s", '
            'reason="timeout"\n'
            "                            )\n",
            "",
            "GuardedHttp.download",
        ),
        (
            "                    if (stop is not None and stop()) or "
            "clock.monotonic() > deadline:\n"
            "                        raise _late()\n",
            "                    if stop is not None and stop():\n"
            "                        raise _late()\n",
            "GuardedHttp._send",
        ),
    ],
}


@pytest.mark.parametrize(
    ("path", "check", "before", "function"),
    [(path, *entry) for path, entries in DEADLINES.items() for entry in entries],
)
def test_each_answer_read_as_it_comes_is_held_by_its_deadline(
    path: str, check: str, before: str, function: str
) -> None:
    source = (PACKAGE / path).read_text(encoding="utf-8")
    assert source.count(check) == 1
    streams = {
        site.function: site.bounded for site in read_source(source, path) if site.kind == "stream"
    }
    assert streams[function]
    without = read_source(source.replace(check, before), path)
    assert [site.bounded for site in without if site.function == function] == [False]


CLIENTS = """
import httpx
import httpx as h
from httpx import Client, post

from mendari.retrying import read_within

_Made = httpx.Client


def unbounded(transport, hooks):
    httpx.Client(timeout=5)
    h.AsyncClient(timeout=5, transport=transport)
    Client(event_hooks={"response": [print]})
    _Made(timeout=5)
    httpx.get("https://example.org", timeout=5)
    post("https://example.org", timeout=5)
    httpx.stream("GET", "https://example.org")
    read_within(h.AsyncClient(timeout=5), 5)
    httpx.Client(timeout=5, event_hooks=hooks(read_within))
    read_within(hooks, httpx.Client(timeout=5))


def bounded(transport, hooks):
    read_within(httpx.Client(timeout=5), 5)
    read_within(Client(event_hooks={"request": [print]}), 5, hooks)
    read_within(_Made(transport=transport), 60)
"""


def test_a_client_reads_its_answers_within_a_bound_only_built_through_read_within() -> None:
    """httpx's timeout bounds each read of an answer, never the whole: a client the package
    builds passes only as the first argument of `read_within`, by any name it is built under (an
    alias, an import of the class, a name bound to it); an `httpx.AsyncClient` never does, nor
    a client merely near a call of `read_within`, nor httpx's module functions, which build a
    client of their own."""
    sites = [site for site in read_source(CLIENTS, "clients.py") if site.kind == "client"]
    loose = [site.function for site in sites if not site.bounded]
    assert loose == ["unbounded"] * 10
    held = [site for site in sites if site.function == "bounded"]
    assert len(held) == 3 and all(site.bounded for site in held), held


@pytest.mark.parametrize(
    ("path", "function"),
    [
        ("alerts.py", "_post"),
        ("install.py", "reachable"),
        ("hub/client.py", "RegistryClient.__init__"),
        ("client/_client.py", "Client.__init__"),
        ("standards/fhir_client.py", "GuardedHttp.__init__"),
        ("server/recalls.py", "fetch_yanks"),
    ],
)
def test_each_client_without_its_hook_is_found(path: str, function: str) -> None:
    """Each of the package's clients (or its call of `retrying`'s bounded `get_within` or
    `post_within`), with `read_within` taken out or httpx's own function put back, is found."""
    source = (PACKAGE / path).read_text(encoding="utf-8")
    loose = (
        source.replace("post_within(", "httpx.post(").replace("get_within(", "httpx.get(")
        if function in ("_post", "reachable")
        else source.replace("read_within(", "list(")
    )
    assert loose != source
    judged = {
        site.function: site.bounded for site in read_source(loose, path) if site.kind == "client"
    }
    assert judged[function] is False
    assert all(
        site.bounded
        for site in read_source(source, path)
        if site.kind == "client" and site.function == function
    )
