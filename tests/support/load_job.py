# SPDX-License-Identifier: Apache-2.0
"""The load job (docs/engineering-standard.md, statement 5; notes/plans/e3-completion.md, batch
8; CI's job `load`): real servers on Postgres, offered more than they can serve, held to what
statement 5 says of overload, of one organization against another, and of connections.

    uv run python -m tests.support.load_job --part overload --part orgs \\
        [--shape install] [--pooler] [--seconds 60] [--json load.json] [--summary FILE] [--tree DIR]

The `overload` part also records what stalled, in the server, its clients and the idle driver,
and where each late refusal's time went (`tests/support/load_stalls.py`): reported by every run,
judged by none.

The ordinary overload run times every session's wait and lock hold and counts every connection,
but reads no statement: no shape, parameter or row count (`round_trips.py`, `lightweight`). This
job never reported those. What a session may run, send and read under the lock is held by
`tests/lock_ratchet.py` over the whole suite, and a request's round trips by
`tests/test_round_trips.py`. The `orgs` part, `--diagnostics` and any run that names `--tree`
(this checkout too, so that both arms are observed alike) keep the full counter, and the report's
`counter` says which a run had.

**A hold of the chain's lock** (`lock_share`, `longest_hold_stopped_s`) begins as the round trip
that takes the lock is answered, or sooner by the time of the reads a pipelined opening ran under
it, and ends as the commit is answered, in every part and with either counter (`load_server.py`,
`Sessions`). The full counter used to begin a pipelined opening's hold before its wait for the
lock, and counted that wait as held: in the overload part the hold probe's two sessions, never a
decision's, whose opening is one statement. So an earlier ordinary report's `lock_share` is not to
be compared with this one's. A report whose holds leave the wait out says `lock_waits_apart`; it
is false for a `--tree` whose counter cannot time a pipelined opening.

`--move-callers` is one fixed experiment on that run, never the ordinary job: at 30 s the same
schedule passes to callers that have never connected, and the report compares the two windows
(`tests/support/late_refusal.py`). It judges nothing: what the job would have failed is under
`unjudged`, and the exit status is 0. Its windows are under `late_refusal_runs`, read by no rule:
both trials that read them are over (`late_refusal.py`, `late_refusal_pairs.py`). With
`--gil-samples` it also records which thread held the interpreter's lock in two of its windows
(`tests/support/gil_samples.py`).

`--calibrate-isolation` is the orgs part with nobody beside B: A and the strangers offer nothing,
so B's p99 "beside A" is B's alone again. It judges nothing either, and records what the 1.20
check would have said of a server nothing disturbed (`tests/support/isolation_calibration.py`).

`--matched-cap ARM` is one arm of a pair of the matched cap trial (`tests/support/matched_cap.py`):
both parts as the ordinary job runs them, with the shipped slots (`default`) or
`MENDARI_MAX_DECISIONS=12` (`cap12`), each server saying what it runs at once. It judges nothing
(`unjudged`), and its record for the trial's rule is the report's `matched_cap`.

`--org-isolation ARM` is one arm of a pair of the organization isolation trial
(`tests/support/org_isolation.py`): both parts again, with the server as it ships (`default`) or
with `MENDARI_TURNS=1` (`turns1`), each server saying its slots, its turns and the waits for one.
It judges nothing either, and its record is the report's `org_isolation`.

`--late-cure ARM --block BLOCK --round N` is one run of the late cure trial (`tests/support/
late_cure.py`): the overload part alone, with the server as it ships (`shipped`),
`MENDARI_MAX_DECISIONS=12` (`cap12`) or `MENDARI_DECISIONS_AT_WORK=8` (`atwork8`), at the block's
shape and with its agent. It judges nothing, and its record is the report's `late_cure`.

These three trials are over. In each, "as it ships" is the server they were written against, with no
limit on the decisions at work (`TRIAL_SETTINGS`). The ordinary job runs what ships now, 8.

`--diagnostics` also measures the request's waits and scores each stream in each interval
independently, including B's isolation. See notes/plans/e3-trials/load-diagnostics.md.

Needs `MENDARI_TEST_DATABASE_URL` (Mendari's own test container: `docker ps` first) and, with
`--pooler`, `MENDARI_TEST_POOLER_URL` (PgBouncer in transaction mode in front of it). Each part
makes a database of its own on that server and drops it after. Exit status 1 when a part's
statement does not hold, each failure named.

**The capacity** is the bench's measured rate (`scripts/bench_chain.py`'s baseline:
`tests/baselines/bench_chain.json` here, `bench_chain_ci.json` on CI's runners, `--baseline`
otherwise) at the shape measured (`SHAPES`): the one-machine install's (one process, its 28
callers, 0 ms) and two processes of 8 callers at 1 ms (and at 5 ms, on demand). Load is
offered open loop, at a fixed rate whatever the answers (a caller that waited for each answer
would offer less as the server slowed, and hide the overload it is there to make).

**Overload** (`--part overload`): twice the capacity for `--seconds` (60), at one organization,
with three probes beside it, each a person or a check of the deployment's: liveness
(`/api/health/live`), the review queue (`GET /api/review`, a reviewer) and a hold (`POST
/api/holds` and its lift, a governance lead of an organization of its own, so that it holds no
decision of the load). It fails unless every answer is a success or a `503` with `Retry-After`
answered within `SHED_S` (100 ms) of its request (at most one refusal in 1,000 later, and none
past `SHED_MOST_S`, 250 ms: `LATE_SHARE`); each probe answers, each of its requests' p99 under
`PROBE_S` (500 ms; `PROBE_REQUESTS`); every decision answered is in the database (decided and not
recorded: 0); the chain verifies; and no process held more connections than the settings'
budget (below). It reports the chain's lock's share of each second (the holds the servers'
sessions report, summed by second), and the rate served.

**One organization against another** (`--part orgs`) offers B a tenth of capacity for four
equal phases on one metered installation. First B runs alone, then beside invalid credentials,
then beside A, then beside A with a writer of A's ledger row stopped (`SIGSTOP` after
`add_usage`, `tests/support/stopped_writer.py`). A and strangers each get twice the reference
share (16 of 28 shared slots) during their phases, even when a trial sets different limits.
B must never be refused. The ordinary job reports the beside/alone margin under
`NOT_YET_HELD` and checks the stopped allowance against beside, A's progress and the longest
lock hold (`ROW_WAIT_S`). The optional trial also enforces the margin and checks that A
finishes recorded work inside the confirmed stop.

**Connections** (`tests/support/connection_budget.py`): each server process counts every
connection psycopg makes and closes, in all and by the pool that made it (`tests/support/
load_server.py`), so the most it held at once is a count, not a sample; through PgBouncer the
pooler's own `SHOW CLIENTS` for the run's database (each a client connection, which counts
against the pooler's limit) and `SHOW POOLS` are read with the load at its height. Each is held
to the budget the settings give.

`--tree DIR` runs the servers, the setup, the stopped child and the chain's check on another
checkout's code (a worktree of an older commit), with this tree's driver: how a run on the
plan's base (`3646db54`) is made, to know which of these the wave changed."""

from __future__ import annotations

import argparse
import contextlib
import http.client
import importlib
import json
import math
import multiprocessing
import os
import queue
import secrets
import select
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import astuple, dataclass, field
from fractions import Fraction
from multiprocessing.connection import Connection, Listener
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import psycopg

from mendari.core.db import Bounds
from tests.support.connection_budget import OPEN, Shape, most_connections, per_process
from tests.support.e3_latency_routing import PATTERNS, ROUTE_HEADER, Plan, Trial, confirm
from tests.support.load_server import SETTINGS_CLEARED
from tests.support.load_stalls import HEADER as SEEN_HEADER
from tests.support.load_stalls import Watch, Watched, attribute, by_second, joined, summary
from tests.support.timing import time_bound

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
bench: Any = importlib.import_module("bench_chain")

FORMAT = "mendari-load/1"
SERVER = ROOT / "tests" / "support" / "load_server.py"
WRITER = ROOT / "tests" / "support" / "stopped_writer.py"
BASELINE = ROOT / "tests" / "baselines" / "bench_chain.json"
CI_BASELINE = ROOT / "tests" / "baselines" / "bench_chain_ci.json"
AGENT = "mendari/portal-message-agent"
DECIDE = f"/api/agents/{AGENT}/decide"
LIVE = "/api/health/live"
QUEUE = "/api/review"
HOLDS = "/api/holds"

# A refusal of work the server cannot take is answered at once: within this of its request.
SHED_S = 0.100
# But for at most this share of a run's refusals, each answered within `SHED_MOST_S` all the same:
# one of some 11,000 took 108 ms on a shared CI runner (4ab719e4, 2026-12-09), on the code that
# had none there an hour before. What the bound is for stays far over it: before the wave
# (3646db54) 35 to 58 of 14,000 were late (0.25% or more), and in 0.4.1 nearly all of 18,000.
LATE_SHARE = 0.001
SHED_MOST_S = 0.250
# A probe (liveness, the review queue, a hold) answers within this at its 99th percentile,
# over the probe's answers in the run (about 240 of a hold's or the queue's in 60 s, so that
# one scheduler's stall on a loaded machine is not the p99; `PROBE_EVERY_S`).
PROBE_S = 0.500
# B's p99 with A beside it, at most this much over B's alone (`NOT_YET_HELD`).
ORG_MARGIN = 0.20
# B's p99 with A's ledger row's writer stopped, against B's with A beside it: over by at most
# the margin or this, whichever is more. What a stopped writer can do is make the chain's lock
# wait for its row, which before the wave held it its whole bound (5 s: B's p99 15 s there);
# that, and B refused, are held on their own (`ROW_WAIT_S`, B's refusals). Two runs of this
# branch at load 5 to 9 differed by 54 ms at B's p99 (about the 4th of 390 answers) with the
# writer moving nothing: a fifth of a few tens of ms is noise there, a quarter of a second is
# not.
ORG_FLOOR_S = 0.250
# The client processes kept to the schedule: each request sent within this of when it was due
# (p99), and the rate sent at least `SENT_SHARE` of the rate offered. Below either, the job
# offered less than it says, and fails as the harness's failure, not the server's.
CLIENT_LAG_S = 0.050
SENT_SHARE = 0.95
# Every `KEYED_EVERY`th decision carries a fresh `Idempotency-Key`, as `mendari.client` sends
# each of its decisions; the others none, as a CDS hook or a script may: both paths measured.
KEYED_EVERY = 2
# Statements the job measures and reports but does not yet hold, each with why: a run fails
# on none of them, and says so when one holds after all (then it leaves this list). The run
# prints its own figures beside it.
NOT_YET_HELD = {
    "isolation": (
        "an organization's share (16 of the 28 shared slots) bounds what it holds, not what it "
        "costs the others: one process serves its capacity with about 8 decisions at once, so A "
        "at its share queues B's every decision behind its own, and B's p99 beside A is several "
        "times B's alone. Fair queuing, or a smaller share, is the owner's decision (E3 batch 8)"
    ),
}
# The longest hold of the chain's lock while a writer of A's ledger row is stopped outside it:
# one statement's time, on a loaded machine (invariant W, (d)). Before the wave such a hold
# waited the lock's bound (5 s) for the stopped writer's row.
ROW_WAIT_S = 1.0
# Settings given to the servers beside the bench's (`--setting NAME=VALUE`: a trial's).
EXTRA_SETTINGS: dict[str, str] = {}
# And to every arm of the three trials below, before its own: each was written against a server
# with no limit on the decisions at work, whose default is 8 since the last (late-cure.md). The
# ordinary job is given neither: it runs what ships.
TRIAL_SETTINGS = {"MENDARI_DECISIONS_AT_WORK": "0"}
# The arms of the matched cap trial (`--matched-cap`, `tests/support/matched_cap.py`, `ARMS`).
MATCHED_CAP_ARMS = ("default", "cap12")
# And of the organization isolation trial (`--org-isolation`, `tests/support/org_isolation.py`).
ORG_ISOLATION_ARMS = ("default", "turns1")
# And of the late cure trial (`--late-cure`, `tests/support/late_cure.py`).
LATE_CURE_ARMS = ("shipped", "cap12", "atwork8")
# How long the stopped writer may take to start and stop (its imports, its store's open).
STOPPING_S = 10.0
# How often each probe asks, in seconds.
PROBE_EVERY_S = {"live": 0.2, "queue": 0.25, "hold": 0.25}
# The requests each probe makes, one after the other, each answer timed on its own: a hold set
# and then lifted are two answers, each held to `PROBE_S`. Timed as one until 2026-12-10, they
# took 531 ms at p99 on a CI runner half as fast as most (57 decisions a second served, not 82 to
# 109), on a change to no server code.
PROBE_REQUESTS = {"live": ("live",), "queue": ("queue",), "hold": ("hold", "lift")}
# Before anything is measured: the servers' pools, what each reads once.
WARM_S = 3.0
# The callers a stream of load may have waiting for an answer at once: more than its server
# admits, so that what the server refuses is seen refused.
WORKERS = 96
# The organizations: the load's, the two of `orgs` (A's is the stopped writer's), and the
# probes' people's, whose hold covers none of the load's decisions.
LOAD_ORG, ORG_A, ORG_B, PROBES_ORG = "default", "org-a", "org-b", "probes"
# The stream of credentials that are no key's (`orgs`, its phase `strangers`): each request a
# key never made.
STRANGERS = "strangers"

# Check specific subclasses before their parents (RemoteDisconnected is also a reset).
TRANSPORT_ERRORS = {
    http.client.RemoteDisconnected: "remote_disconnected",
    http.client.IncompleteRead: "incomplete_read",
    TimeoutError: "timeout",
    BrokenPipeError: "broken_pipe",
    ConnectionResetError: "reset",
    ConnectionRefusedError: "refused",
    http.client.HTTPException: "http",
    OSError: "os",
    ValueError: "invalid_response",
}
IDLE_BANDS = ("lt_100ms", "100ms_to_1s", "1s_to_4s", "4s_to_5s", "ge_5s")
_IDLE_NS = (100_000_000, 1_000_000_000, 4_000_000_000, 5_000_000_000)


@dataclass(frozen=True)
class ShapeRow:
    """A shape the bench measured: its processes, the database's delay, and the callers whose
    rate is the capacity."""

    name: str
    processes: int
    delay_ms: float
    callers: int


SHAPES = {
    "install": ShapeRow("install", 1, 0.0, 28),
    "two": ShapeRow("two", 2, 1.0, 8),
    "two-5ms": ShapeRow("two-5ms", 2, 5.0, 8),
}


# The documented single-machine install has two CPUs. Only its Linux CI run asks
# for placement. Keep the normal local command and the multi-process shapes unbound.
SITE_CPUS = "MENDARI_TEST_LOAD_CPUS"


def _cpu_ids(pid: int) -> list[int]:
    read = getattr(os, "sched_getaffinity", None)
    if read is None:
        raise RuntimeError("the install load profile needs Linux CPU affinity")
    return sorted(read(pid))


def install_cpus() -> str:
    """The same two allowed CPU ids for the engine, Postgres and PgBouncer."""
    allowed = _cpu_ids(0)
    if len(allowed) < 2:
        raise RuntimeError("the install load profile needs two CPUs")
    return ",".join(map(str, allowed[:2]))


def checked_cpus(pid: int = 0) -> list[int] | None:
    """Read the actual server mask. A subset or a superset changes the profile."""
    expected = os.environ.get(SITE_CPUS)
    if expected is None:
        return None
    actual = _cpu_ids(pid)
    if len(actual) != 2 or ",".join(map(str, actual)) != expected:
        raise RuntimeError("load server CPU affinity differs from the install profile")
    return actual


@contextmanager
def placement(shape: str) -> Iterator[dict[str, list[int]] | None]:
    """Keep the synthetic clients and agent off the site's CPUs where the runner permits."""
    expected = os.environ.get(SITE_CPUS)
    if expected is None:
        yield None
        return
    if shape != "install" or expected != install_cpus():
        raise RuntimeError("invalid CPU affinity for the install profile")
    original = _cpu_ids(0)
    clients = original[2:] or original
    bind = getattr(os, "sched_setaffinity", None)
    if bind is None:
        raise RuntimeError("the install load profile needs Linux CPU affinity")
    try:
        bind(0, clients)
        if _cpu_ids(0) != clients:
            raise RuntimeError("load driver CPU affinity differs from the requested CPUs")
        yield {"site": original[:2], "driver": clients}
    finally:
        bind(0, original)


def capacity(baseline: dict[str, Any], shape: ShapeRow, target: str) -> float:
    """Decisions a second the bench measured at `shape` on `target` (`direct`, `pooler`)."""
    for row in baseline["rows"]:
        if (
            row["target"] == target
            and float(row["delay_ms"]) == shape.delay_ms
            and int(row["processes"]) == shape.processes
            and str(shape.callers) in row["callers"]
        ):
            return float(row["callers"][str(shape.callers)]["decisions_per_s"])
    raise SystemExit(f"the baseline has no {target} row for {shape}")


def org_share(rate: float, total: int, per_org: int | None, cds: int) -> float:
    """An organization's share of `rate`: the slots it may hold over the slots every route
    shares (`server/capacity.py`)."""
    shared = total - cds
    return rate * min(per_org if per_org is not None else shared, shared) / shared


# -- what was answered, and what it means ------------------------------------------------------


@dataclass
class Answer:
    """One request: its organization, when it was meant to leave and when it did (perf_counter),
    how long its answer took, its status and `Retry-After`, the decision's id."""

    org: str
    intended: float
    sent: float
    took: float
    status: int
    retry_after: str | None = None
    decision: str | None = None
    error: str | None = None
    keyed: bool = False  # sent with an `Idempotency-Key`
    worker: int = 0  # index of the server's port, never its pid
    timing: str | None = None  # private counters, only with an enabled meter
    client: int = 0  # process within this organization's stream
    ordinal: int = 0  # due order in that process, including warm-up
    confirmed_worker: int | None = None  # observed at the server, not the requested port
    confirmed_keyed: bool | None = None
    mixed: bool | None = None
    idle_band: str = "unknown"
    seen: str | None = None  # when the server's application had the request, and answered it
    opened: bool = False  # the first request on its connection, which it opened
    retired_idle: str | None = None  # idle band of a socket discarded before the only send


def percentile(values: Sequence[float], part: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    return ordered[min(len(ordered) - 1, int(part * len(ordered)))]


def misanswered(
    answers: Sequence[Answer], shed_s: float = SHED_S, expected: int = 200
) -> list[Answer]:
    """Answers that are neither `expected` (a success; a stranger's 401) nor a `503` with
    `Retry-After` within `shed_s`; at most `LATE_SHARE` of the refusals may take up to
    `SHED_MOST_S` (past that share, every late one is named)."""
    refused = [each for each in answers if each.status == 503 and each.retry_after]
    late = late_refusals(answers, shed_s)
    most = time_bound(shed_s if len(late) > LATE_SHARE * len(refused) else SHED_MOST_S)
    return [
        each
        for each in answers
        if not (
            each.status == expected
            or (each.status == 503 and each.retry_after and each.took <= most)
        )
    ]


def late_refusals(answers: Sequence[Answer], shed_s: float = SHED_S) -> list[Answer]:
    """The refusals with `Retry-After` that took longer than `shed_s`: reported by every run,
    whether or not they are few enough to pass (`misanswered`)."""
    bound = time_bound(shed_s)
    return [a for a in answers if a.status == 503 and a.retry_after and a.took > bound]


def p99_answered(answers: Sequence[Answer]) -> float:
    """The 99th percentile of how long an answer took, a refusal (anything but a success)
    counted as never served: infinite. A stream refused more than once in a hundred has an
    infinite p99, never the p99 of the successes it had left."""
    return percentile([a.took if a.status == 200 else math.inf for a in answers], 0.99)


def judge_offered(name: str, found: dict[str, Any]) -> list[str]:
    """Whether the harness offered what it says (`SENT_SHARE`, `CLIENT_LAG_S`): its failure,
    named as the harness's, not the server's."""
    said = []
    if found["sent_per_s"] < SENT_SHARE * found["offered_per_s"]:
        said.append(
            f"the harness sent {name} {found['sent_per_s']}/s of the {found['offered_per_s']}/s "
            f"it offers (under {SENT_SHARE:.0%}): its client processes fell behind, so the run "
            "measured less than it says (the harness's failure, not the server's)"
        )
    if found["client_lag_p99_ms"] > time_bound(CLIENT_LAG_S) * 1000:
        said.append(
            f"the harness sent {name} {found['client_lag_p99_ms']} ms late at p99, over "
            f"{CLIENT_LAG_S * 1000:.0f} ms (the harness's failure, not the server's)"
        )
    return said


def judge_overload(found: dict[str, Any]) -> list[str]:
    """What an overload run did that statement 5 says it may not, each named; nothing when it
    holds. `found`: `misanswered` (a count and examples), `probes` (each probe's p99 and how many
    failed), `unrecorded`, `verified`, `connections` (each process's most against the budget)."""
    said = []
    wrong = found["misanswered"]
    if wrong["count"]:
        said.append(
            f"{wrong['count']} answer(s) neither a success nor a 503 with Retry-After within "
            f"{SHED_S * 1000:.0f} ms: {wrong['examples']}"
        )
        if found.get("stalls") and found["stalls"]["late_refusals"]["latest"]:
            late = found["stalls"]["late_refusals"]
            said[-1] += (
                f"; the late refusals by what stalled for half of their time or more: "
                f"{late['causes']}, the latest: {late['latest'][0]}"
            )
    for name, probe in found["probes"].items():
        if probe["failed"]:
            said.append(f"the probe {name} failed {probe['failed']} time(s): {probe['why']}")
        if not probe["count"]:
            said.append(f"the probe {name} never answered")
        elif probe["p99_s"] > time_bound(PROBE_S):
            said.append(
                f"the probe {name}: p99 {probe['p99_s'] * 1000:.0f} ms, over "
                f"{PROBE_S * 1000:.0f} ms"
            )
    said += judge_kept(found)
    said += judge_connections(found["connections"])
    said += judge_counted(found["counter"])
    said += judge_offered("the load", found)
    if not found.get("successes"):
        said.append("no decision succeeded")
    return said


def judge_kept(found: dict[str, Any]) -> list[str]:
    """Whether every decision answered was recorded, in a chain that verifies."""
    said = []
    if found["unrecorded"]:
        said.append(f"{found['unrecorded']} decision(s) answered and not recorded")
    if not found["verified"]:
        said.append("the chain does not verify")
    return said


def judge_counted(counter: dict[str, Any]) -> list[str]:
    """Whether the harness timed each server's sessions and holds of the chain's lock."""
    return [
        f"server {index} timed {timed[0]} session(s) and {timed[1]} hold(s) of the "
        "chain's lock: the lock's share was not measured"
        for index, timed in enumerate(
            zip(counter["sessions_by_process"], counter["holds_by_process"], strict=True)
        )
        if not all(timed)
    ]


def judge_connections(connections: dict[str, Any]) -> list[str]:
    """Each process's most connections, each opener's in it (the store's open, `direct`, at
    most `OPEN`; each pool at most its size), and the pooler's clients, against the budget."""
    said = []
    budget = connections["budget"]
    for index, most in enumerate(connections["most_by_process"]):
        if most > budget["per_process"]:
            said.append(
                f"server {index} held {most} connections at once, over its budget of "
                f"{budget['per_process']}"
            )
    for index, by_opener in enumerate(connections.get("most_by_pool", [])):
        for opener, most in sorted(by_opener.items()):
            kind = "direct" if opener == "direct" else opener.rsplit("-", 1)[-1]
            bound = budget["direct"] if kind == "direct" else budget["pools"].get(kind)
            if bound is None:
                said.append(f"server {index} opened connections by {opener}, no pool of the budget")
            elif most > bound:
                said.append(
                    f"server {index} held {most} connections by {opener} at once, over its "
                    f"bound of {bound}"
                )
    pooler = connections.get("pooler")
    if pooler is not None and (pooler.get("error") or not pooler.get("reads")):
        said.append(
            "PgBouncer's clients were never read "
            f"({pooler.get('error') or 'no read'}): the pooler's count is unknown"
        )
    elif pooler is not None and pooler["most_clients"] > budget["total"]:
        said.append(
            f"PgBouncer saw {pooler['most_clients']} client connections of the run's database, "
            f"over the budget of {budget['total']}"
        )
    return said


def org_limit_ns(reference_ns: int, *, stopped: bool = False) -> int:
    """Largest whole nanosecond admitted by the inclusive isolation threshold."""
    increase = int(reference_ns * Fraction(str(ORG_MARGIN)))
    if stopped:
        increase = max(increase, round(ORG_FLOOR_S * 1e9))
    return reference_ns + increase


def _over_limit(observed: float, reference: float, *, stopped: bool = False) -> bool:
    if not math.isfinite(observed) or not math.isfinite(reference):
        return observed > reference
    return round(observed * 1e9) > org_limit_ns(round(reference * 1e9), stopped=stopped)


def isolation(found: dict[str, Any]) -> list[str]:
    """What A at twice its share did to B that B alone did not meet: its p99 over B's alone by
    more than the margin (`NOT_YET_HELD`). B refused is held, not reported (`judge_orgs`)."""
    said = []
    alone, beside = (found["b_p99_s"][phase] for phase in ("alone", "beside"))
    if _over_limit(beside, alone):
        said.append(
            f"B's p99 with A beside it {beside * 1000:.1f} ms, over B's alone "
            f"{alone * 1000:.1f} ms by more than {ORG_MARGIN:.0%}"
        )
    return said


# Each phase of `orgs` as B's refusal in it is told.
PHASES = {
    "alone": "alone",
    STRANGERS: "beside credentials no key's",
    "beside": "with A beside it",
    "stopped": "with A's ledger row's writer stopped",
}


def judge_orgs(found: dict[str, Any]) -> list[str]:
    """What a run of one organization against another did that statement 5 says it may not,
    but for its isolation while that is not yet held (`isolation`, `NOT_YET_HELD`): B refused
    in any phase fails it, held whatever that list says."""
    said = [] if "isolation" in NOT_YET_HELD else isolation(found)
    for phase, told in PHASES.items():
        refused = sum(n for code, n in found["b_statuses"].get(phase, {}).items() if code != "200")
        if refused:
            said.append(f"B was refused {refused} time(s) {told}")
    beside, stopped = (found["b_p99_s"][phase] for phase in ("beside", "stopped"))
    if _over_limit(stopped, beside, stopped=True):
        said.append(
            f"B's p99 with A's ledger row's writer stopped {stopped * 1000:.1f} ms, over B's "
            f"with A beside it {beside * 1000:.1f} ms by more than {ORG_MARGIN:.0%} or "
            f"{ORG_FLOOR_S * 1000:.0f} ms"
        )
    strangers = found.get("strangers_misanswered", {"count": 0})
    if strangers["count"]:
        said.append(
            f"{strangers['count']} answer(s) to credentials no key's neither a 401 nor a 503 "
            f"with Retry-After within {SHED_S * 1000:.0f} ms: {strangers['examples']}"
        )
    if found["longest_hold_stopped_s"] > time_bound(ROW_WAIT_S):
        said.append(
            f"the chain's lock was held {found['longest_hold_stopped_s']:.2f} s while A's "
            f"ledger row's writer was stopped, over {ROW_WAIT_S:.1f} s"
        )
    if not found["a_recorded_stopped"]:
        said.append("no decision of A's was recorded while its ledger row's writer was stopped")
    wrong = found["misanswered"]
    if wrong["count"]:
        said.append(
            f"{wrong['count']} answer(s) neither a success nor a 503 with Retry-After within "
            f"{SHED_S * 1000:.0f} ms: {wrong['examples']}"
        )
    if found["unrecorded"]:
        said.append(f"{found['unrecorded']} decision(s) answered and not recorded")
    if not found["verified"]:
        said.append("the chain does not verify")
    said += judge_connections(found["connections"])
    if "a_offered" in found:
        said += judge_offered("A", found["a_offered"])
    return said


def lock_share_by_second(
    holds: Sequence[tuple[float, float]], start: float, seconds: float
) -> list[float]:
    """The share of each second from `start` the chain's lock was held, from the holds
    (granted, released) the servers reported."""
    count = max(1, int(seconds))
    share = [0.0] * count
    for granted, released in holds:
        first, last = int(max(granted - start, 0)), int(min(released - start, count - 1e-9))
        for second in range(first, min(last, count - 1) + 1):
            low, high = start + second, start + second + 1
            share[second] += max(0.0, min(released, high) - max(granted, low))
    return [round(min(each, 1.0), 3) for each in share]


# -- servers, callers and probes ---------------------------------------------------------------


@dataclass
class Run:
    """One part's world: its database, its servers and their control connections."""

    tree: Path
    database: str  # the URL the servers reach it by
    admin: str  # the same database, straight, for the job's own reads
    name: str
    env: dict[str, str]
    logs: Path
    ports: list[int] = field(default_factory=list)
    processes: list[subprocess.Popen[bytes]] = field(default_factory=list)
    controls: list[Connection] = field(default_factory=list)
    diagnostics: str | None = None
    trial: Trial | None = None
    stop_confirmed: bool = False
    lightweight: bool = False

    def take(self) -> list[dict[str, Any]]:
        if SITE_CPUS in os.environ:
            for process in self.processes:
                checked_cpus(process.pid)
        taken = []
        for control in self.controls:
            control.send("take")
            if not control.poll(30):
                raise RuntimeError("a server did not answer what it counted")
            taken.append(control.recv())
        return taken


def child_env(settings: dict[str, str]) -> dict[str, str]:
    """This process's environment, less what a shell may have left of Mendari's, its database's
    and its model's, with `settings`."""
    kept = {
        name: value for name, value in os.environ.items() if not name.startswith(SETTINGS_CLEARED)
    }
    return {**kept, **settings}


def _tree_command(tree: Path, *arguments: str) -> list[str]:
    return [sys.executable, "-P", str(SERVER), str(tree), *arguments]


def run_in_tree(run: Run, *arguments: str) -> dict[str, Any]:
    """A command of `load_server.py` on the run's tree, its JSON answer."""
    done = subprocess.run(
        _tree_command(run.tree, *arguments),
        env=child_env(run.env),
        capture_output=True,
        text=True,
        timeout=300,
    )
    if done.returncode != 0:
        raise RuntimeError(f"{arguments[0]} failed: {done.stderr[-2000:]}")
    answer: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return answer


@contextmanager
def servers(run: Run, count: int) -> Iterator[Run]:
    """`count` servers on the run's database, started one at a time (the first makes the
    schema), each answering what it counted."""
    authkey = secrets.token_bytes(16)
    listener = Listener(("127.0.0.1", 0), authkey=authkey)
    try:
        for _ in range(count):
            port = bench._free_port()
            log = str(run.logs / f"server-{run.name}-{port}.log")
            command = _tree_command(run.tree, "serve")
            if run.trial:
                command = [
                    sys.executable,
                    "-P",
                    str(SERVER.with_name("e3_latency_server.py")),
                    str(run.tree),
                    str(len(run.ports)),
                    "wire" if run.trial.wire else "on" if run.trial.observe else "off",
                    DECIDE,
                    *(("--lightweight",) if run.lightweight else ()),
                ]
            elif run.lightweight:
                command = _tree_command(run.tree, "serve-sessions")
            if SITE_CPUS in os.environ:
                # Pin before starting the server so its worker threads inherit the mask.
                command = ["taskset", "--cpu-list", os.environ[SITE_CPUS], *command]
            process = subprocess.Popen(
                [
                    *command,
                    str(port),
                    run.database,
                    str(listener.address[1]),
                    authkey.hex(),
                    log,
                    *((DECIDE,) if run.diagnostics else ()),
                ],
                env=child_env(run.env),
            )
            run.processes.append(process)
            accepted: list[Connection] = []
            accepting = threading.Thread(
                target=lambda into=accepted: into.append(listener.accept())
            )
            accepting.daemon = True
            accepting.start()
            accepting.join(90)
            if not accepted:
                raise RuntimeError(f"a server never reported in: {Path(log).read_text()[-2000:]}")
            run.controls.append(accepted[0])
            _wait_up(f"http://127.0.0.1:{port}/api/health/live", process, log)
            run.ports.append(port)
        yield run
    finally:
        for process in run.processes:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
        for process in run.processes:
            try:
                process.wait(40)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(10)
        for control in run.controls:
            control.close()
        listener.close()


def _wait_up(url: str, process: subprocess.Popen[bytes], log: str) -> None:
    import urllib.error
    import urllib.request

    deadline = time.monotonic() + 90
    while time.monotonic() < deadline and process.poll() is None:
        try:
            with urllib.request.urlopen(url, timeout=5) as answer:
                if answer.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            time.sleep(0.1)
    raise RuntimeError(f"a server did not come up at {url}: {Path(log).read_text()[-2000:]}")


Schedule = list[tuple[float, float]]  # (from this perf_counter() reading, decisions a second)


def due_times(schedule: Schedule, ends: float) -> Iterator[float]:
    """When each decision of an open-loop `schedule` is meant to leave, until `ends`: at each
    segment's rate from its start to the next's."""
    for index, (starts, rate) in enumerate(schedule):
        until = schedule[index + 1][0] if index + 1 < len(schedule) else ends
        if rate <= 0:
            continue
        count = 0
        while (due := starts + count / rate) < until:
            yield due
            count += 1


def _idle_readable(connection: http.client.HTTPConnection) -> bool:
    """A fully read, non-pipelined HTTP connection should have nothing left to read.

    Readability while idle includes EOF after the server's keep-alive timeout.
    Poll without blocking. A close after this check still fails the original offer.
    """
    sock = connection.sock
    if not isinstance(sock, socket.socket):
        return False
    if hasattr(select, "poll"):
        poll = select.poll()
        poll.register(sock, select.POLLIN)
        return bool(poll.poll(0))
    return bool(select.select([sock], [], [], 0)[0])


class _Stream:
    """Decisions offered on a schedule for one organization, open loop: each meant to leave at
    its time whatever the answers before it, taken by the first of `workers` callers free;
    every `KEYED_EVERY`th with a fresh `Idempotency-Key`, as `mendari.client` sends them. With
    `strangers`, each request signs in with a key never made instead of `key`. A process of its
    own runs it (`_offer`), so that its callers wait on no interpreter but their own."""

    def __init__(
        self,
        ports: Sequence[int],
        key: str,
        org: str,
        body: bytes,
        strangers: bool = False,
        diagnostics: str | None = None,
        trial: Trial | None = None,
        client: int = 0,
    ):
        self.trial, self.client = trial, client
        self.ports, self.key, self.org, self.body = ports, key, org, body
        self.strangers = strangers
        self.diagnostics = diagnostics
        self.answers: list[Answer] = []
        self._due: queue.Queue[tuple[float, int] | None] = queue.Queue()
        self._guard = threading.Lock()

    def run(
        self,
        schedule: Schedule,
        ends: float,
        workers: int,
        drained: threading.Barrier | None = None,
        moved_at: float | None = None,
    ) -> list[Answer]:
        """Offer `schedule` from `workers` callers. From `moved_at` on, the same offers go to as
        many other callers, started with the first and idle until then (`late_refusal.py`).
        Each caller's first offer is then its own, in turn: otherwise one that has answered can
        take an offer before a caller still to connect wakes, and how many of a window's requests
        open a connection rests on that race."""
        # Do not send a burst of connection closes to the server while another caller
        # is timing its last response. Keep each idle socket until this entire stream,
        # including its other client processes, has finished reading its replies.
        idle: list[http.client.HTTPConnection] = []
        offers = [self._due] if moved_at is None else [self._due, queue.Queue()]
        firsts: list[list[queue.Queue[tuple[float, int] | None]]] = [
            [] if moved_at is None else [queue.Queue() for _ in range(workers)] for _ in offers
        ]
        unused = [iter(each) for each in firsts]
        callers = [
            threading.Thread(
                target=self._caller,
                args=(index, idle, due, own[index] if own else None),
                daemon=True,
            )
            for due, own in zip(offers, firsts, strict=True)
            for index in range(workers)
        ]
        for caller in callers:
            caller.start()
        for index, due in enumerate(due_times(schedule, ends)):
            now = time.perf_counter()
            if due > now:
                time.sleep(due - now)
            moved = moved_at is not None and due >= moved_at
            next(unused[moved], offers[moved]).put((due, index))
        for own, waiting in zip(unused, offers, strict=True):
            for _ in range(workers):
                next(own, waiting).put(None)
        try:
            for caller in callers:
                caller.join(90)
                if caller.is_alive():
                    raise RuntimeError("a load caller did not finish")
            if drained is not None:
                drained.wait()
            return self.answers
        finally:
            for connection in idle:
                connection.close()

    def _caller(
        self,
        index: int,
        idle: list[http.client.HTTPConnection] | None = None,
        offers: queue.Queue[tuple[float, int] | None] | None = None,
        first: queue.Queue[tuple[float, int] | None] | None = None,
    ) -> None:
        offers = self._due if offers is None else offers
        metered = self.diagnostics is not None or (self.trial is not None and self.trial.observe)
        routing = self.trial.routing if self.trial else self.diagnostics
        if routing:
            from tests.support.load_diagnostics import worker_for
            from tests.support.load_observer import HEADER, MAX_HEADER

        worker = index % len(self.ports)
        connections: dict[int, http.client.HTTPConnection] = {}
        last_read: dict[int, int] = {}  # this caller's last full read on each connection
        # No timeout: the stream puts one `None` for each caller when its schedule ends, however
        # long before its first decision a caller starts.
        while (item := (first or offers).get()) is not None:
            first = None
            due, ordinal = item
            keyed = ordinal % KEYED_EVERY == 0
            if routing and routing != "natural":
                worker = worker_for(
                    routing, self.org, ordinal, self.trial.mirror if self.trial else False
                )
            if worker not in connections:
                connections[worker] = http.client.HTTPConnection(
                    "127.0.0.1", self.ports[worker], timeout=60
                )
            connection = connections[worker]
            previous = (
                last_read.get(worker)
                if self.trial and getattr(connection, "sock", None) is not None
                else None
            )
            key = f"ohk_{secrets.token_urlsafe(30)}" if self.strangers else self.key
            headers = {"authorization": f"Bearer {key}", "content-type": "application/json"}
            if keyed:
                headers["idempotency-key"] = f"load-{secrets.token_urlsafe(24)}"
            # Subtract integer timestamps before converting to seconds.
            # At long uptimes a float timestamp can lose the last nanosecond.
            sent_ns = time.perf_counter_ns()
            answer = Answer(
                self.org,
                due,
                sent_ns / 1e9,
                0.0,
                0,
                keyed=keyed,
                worker=worker,
                client=self.client,
                ordinal=ordinal,
                opened=getattr(connection, "sock", None) is None,
            )
            try:
                if previous is not None and _idle_readable(connection):
                    # The timer already started. Charge closing and reconnecting to
                    # this offer, on its scheduled port, before sending any bytes.
                    connection.close()
                    answer.retired_idle = IDLE_BANDS[bisect_right(_IDLE_NS, sent_ns - previous)]
                    answer.opened = True
                    previous = None
                connection.request("POST", DECIDE, body=self.body, headers=headers)
                got = connection.getresponse()
                read = got.read()
                finished = time.perf_counter_ns()
                answer.took = (finished - sent_ns) / 1e9
                answer.status = got.status
                answer.retry_after = got.getheader("retry-after")
                answer.seen = got.getheader(SEEN_HEADER)
                if self.trial:
                    last_read[worker] = finished
                    confirm(answer, got.getheader(ROUTE_HEADER))
                if metered:
                    timing = got.getheader(HEADER)
                    if timing and len(timing) <= MAX_HEADER:
                        answer.timing = timing
                if got.status == 200:
                    body = json.loads(read)
                    if self.trial and (
                        not isinstance(body, dict) or not isinstance(body.get("id"), str)
                    ):
                        raise ValueError("invalid decision response")
                    answer.decision = body.get("id")
            except (OSError, http.client.HTTPException, ValueError) as error:
                if not self.trial or not answer.status:  # preserve an already timed full read
                    answer.took = (time.perf_counter_ns() - sent_ns) / 1e9
                if self.trial:
                    answer.error = next(
                        (code for cls, code in TRANSPORT_ERRORS.items() if isinstance(error, cls)),
                        "other",
                    )
                    last_read.pop(worker, None)
                    with contextlib.suppress(OSError):
                        connections.pop(worker).close()
                else:
                    answer.error = f"{type(error).__name__}: {error}"[:200]
                    connections.pop(worker).close()
            if self.trial:
                answer.idle_band = (
                    "new"
                    if previous is None
                    else IDLE_BANDS[bisect_right(_IDLE_NS, sent_ns - previous)]
                )
            with self._guard:
                self.answers.append(answer)
        if idle is None:
            for connection in connections.values():
                connection.close()
        else:
            with self._guard:
                idle.extend(connections.values())


def _offer(
    ports: list[int],
    key: str,
    org: str,
    body: bytes,
    schedule: Schedule,
    ends: float,
    workers: int,
    strangers: bool,
    out: Connection,
    diagnostics: str | None = None,
    trial: Trial | None = None,
    client: int = 0,
    drained: threading.Barrier | None = None,
    moved_at: float | None = None,
) -> None:
    """One process's share of a stream: its answers sent back when it ends."""
    stream = _Stream(ports, key, org, body, strangers, diagnostics, trial, client)
    watch = Watch()
    if diagnostics is None and trial is None:  # a trial times its own requests
        watch.collector().on_thread()
    answers = stream.run(schedule, ends, workers, drained, moved_at)
    watch.stop()
    out.send(([astuple(answer) for answer in answers], watch.take()))
    out.close()


def interleaved(share: Schedule, index: int, processes: int) -> Schedule:
    """Process `index`'s schedule of a stream's `share`: each segment that offers anything
    starts later by `index` of the stream's gaps, so that the processes' decisions leave
    between each other's. A segment that offers nothing keeps its start: shifted by a gap of a
    rate of 0, it would start never, and the segment before it run on for ever."""
    return [
        (starts + (index / (rate * processes) if rate > 0 else 0.0), rate) for starts, rate in share
    ]


class Offer:
    """A stream of one organization's decisions, open loop, on a schedule, shared among
    `processes` client processes (each its own interpreter, so that the clients' own waits do not
    pass for the server's)."""

    def __init__(
        self,
        ports: Sequence[int],
        key: str,
        org: str,
        schedule: Schedule,
        ends: float,
        *,
        processes: int = 1,
        workers: int = WORKERS,
        strangers: bool = False,
        diagnostics: str | None = None,
        trial: Trial | None = None,
        moved_at: float | None = None,
    ):
        context = multiprocessing.get_context("spawn")
        self.answers: list[Answer] = []
        self.stalls: list[Watched] = []  # each client process's, in order
        self._running: list[tuple[multiprocessing.process.BaseProcess, Connection]] = []
        body = bench._routine_message()
        share = [(starts, rate / processes) for starts, rate in schedule]
        # The parent must keep the shared barrier alive while spawned clients attach.
        self._drained = context.Barrier(processes, timeout=90) if processes > 1 else None
        for index in range(processes):
            shifted = interleaved(share, index, processes)
            ours, theirs = context.Pipe(duplex=False)
            process = context.Process(
                target=_offer,
                args=(
                    list(ports),
                    key,
                    org,
                    body,
                    shifted,
                    ends,
                    workers,
                    strangers,
                    theirs,
                    diagnostics,
                    trial,
                    index,
                    self._drained,
                    moved_at,
                ),
                daemon=True,
            )
            process.start()
            theirs.close()
            self._running.append((process, ours))
        self.ends = ends

    def collect(self) -> list[Answer]:
        """Every answer, once each process has ended (at the schedule's end and its last answer)."""
        for process, ours in self._running:
            if not ours.poll(max(0.0, self.ends - time.perf_counter()) + 120):
                raise RuntimeError("a client process sent no answers")
            answers, stalls = ours.recv()
            self.answers += [Answer(*each) for each in answers]
            self.stalls.append(stalls)
            process.join(30)
        return self.answers

    def between(self, start: float, end: float) -> list[Answer]:
        return [each for each in self.answers if start <= each.sent < end]


Timed = dict[str, tuple[list[float], list[str]]]


def _probe(port: int, people: dict[str, str], name: str, ends: float) -> Timed:
    """The probe `name` until `ends`: for each request it makes, by the request's name (a hold's
    are two, `hold` and `lift`), what every answer took and why each that failed did."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    found: Timed = {asked: ([], []) for asked in PROBE_REQUESTS[name]}
    while time.perf_counter() + PROBE_EVERY_S[name] < ends:
        time.sleep(PROBE_EVERY_S[name])
        made: dict[str, str] = {}
        for asked in PROBE_REQUESTS[name]:
            took, why = found[asked]
            started = time.perf_counter()
            try:
                ok, said = _ask(connection, people, asked, made)
            except (OSError, http.client.HTTPException, ValueError) as error:
                ok, said = False, f"{type(error).__name__}"
                connection.close()
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
            took.append(time.perf_counter() - started)
            if not ok:
                why.append(said)
                break  # a hold that was not set has no lift
    connection.close()
    return found


def _ask(
    connection: http.client.HTTPConnection,
    people: dict[str, str],
    asked: str,
    made: dict[str, str],
) -> tuple[bool, str]:
    """One request of a probe's, and whether it was answered as it should be. `made`: what the
    probe's earlier request made (the hold a lift lifts)."""
    own = {"x-mendari-request": "1"}
    if asked == "live":
        connection.request("GET", LIVE)
        wanted = 200
    elif asked == "queue":
        connection.request("GET", QUEUE, headers={"cookie": people["reviewer"], **own})
        wanted = 200
    else:
        headers = {"cookie": people["governance"], "content-type": "application/json", **own}
        if asked == "hold":
            body = json.dumps({"reason": "the load job's probe"}).encode()
            connection.request("POST", HOLDS, body=body, headers=headers)
            wanted = 201
        else:
            connection.request("DELETE", f"{HOLDS}/{made['hold']}", headers=headers)
            wanted = 204
    got = connection.getresponse()
    read = got.read()
    if got.status != wanted:
        return False, f"{got.status} {read[:120]!r}"
    if asked == "hold":
        made["hold"] = json.loads(read)["id"]
    return True, str(got.status)


def _probes(port: int, people: dict[str, str], ends: float, out: Connection) -> None:
    found: Timed = {}

    def probe(name: str) -> None:
        found.update(_probe(port, people, name, ends))

    threads = [threading.Thread(target=probe, args=(name,)) for name in PROBE_EVERY_S]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0.0, ends - time.perf_counter()) + 120)
    out.send(found)
    out.close()


class Probes:
    """Liveness, the review queue and a hold (set and lifted), each asked on a clock of its own
    beside the load until `ends`, from a process of their own: what each took, and each
    failure."""

    def __init__(self, port: int, people: dict[str, str], ends: float):
        context = multiprocessing.get_context("spawn")
        self._ours, theirs = context.Pipe(duplex=False)
        self._process = context.Process(
            target=_probes, args=(port, people, ends, theirs), daemon=True
        )
        self._process.start()
        theirs.close()
        self.ends = ends

    def summary(self) -> dict[str, Any]:
        if not self._ours.poll(max(0.0, self.ends - time.perf_counter()) + 180):
            raise RuntimeError("the probes sent nothing")
        found: Timed = self._ours.recv()
        self._process.join(30)
        return {
            name: {
                "count": len(took),
                "p50_s": round(percentile(took, 0.50), 4),
                "p99_s": round(percentile(took, 0.99), 4),
                "most_s": round(max(took, default=0.0), 4),
                "failed": len(why),
                "why": sorted(set(why))[:5],
            }
            for name, (took, why) in found.items()
        }


# -- a part's database and settings ------------------------------------------------------------


@contextmanager
def world(
    tree: Path,
    admin_url: str,
    upstream: str,
    delay_ms: float,
    logs: Path,
    name: str,
    agent_delay_ms: float = 0.0,
) -> Iterator[Run]:
    """A database of its own on the server, reached through `upstream` (straight, or the
    pooler), `delay_ms` away through the bench's proxy; the servers' settings, beside the live,
    metered agent service, each of its answers `agent_delay_ms` late."""
    with ExitStack() as stack:
        database_name = stack.enter_context(bench._database(admin_url))
        database = bench._with_database(upstream, database_name)
        if delay_ms:
            parts = urlsplit(upstream)
            address = (parts.hostname or "127.0.0.1", parts.port or 5432)
            from tests.support.delay_proxy import proxy

            wire = stack.enter_context(proxy(address, delay_ms / 1000, process=True))
            database = bench._with_database(
                upstream, database_name, host="127.0.0.1", port=wire.port
            )
        agent = stack.enter_context(bench._agent_service(logs, agent_delay_ms))
        settings = {**bench.server_settings(), **agent, **EXTRA_SETTINGS}
        yield Run(
            tree=tree,
            database=database,
            admin=bench._with_database(admin_url, database_name),
            name=name,
            env=settings,
            logs=logs,
        )


def recorded_ids(run: Run) -> set[str]:
    """The ids of the decisions the database holds (the table every release has kept)."""
    with psycopg.connect(run.admin, autocommit=True) as connection:
        return {row[0] for row in connection.execute("SELECT id FROM decisions").fetchall()}


def outcomes(run: Run) -> dict[str, int]:
    """The decisions the database holds by outcome: the load asks for none but `AUTO`."""
    with psycopg.connect(run.admin, autocommit=True) as connection:
        rows = connection.execute("SELECT outcome, count(*) FROM decisions GROUP BY 1 ORDER BY 1")
        return {str(outcome): int(count) for outcome, count in rows.fetchall()}


def unrecorded(run: Run, answers: Sequence[Answer], held: set[str] | None = None) -> int:
    if held is None:
        held = recorded_ids(run)
    return len([each for each in answers if each.status == 200 and each.decision not in held])


def misanswered_summary(answers: Sequence[Answer], expected: int = 200) -> dict[str, Any]:
    wrong = misanswered(answers, expected=expected)
    late = late_refusals(answers)
    neither = [
        each
        for each in answers
        if each.status
        and not (each.status == expected or (each.status == 503 and each.retry_after))
    ]
    return {
        "late": len(late),
        # Neither `expected` nor a refusal with `Retry-After`, however soon: a wrong answer.
        "neither": len(neither),
        # No answer came (a transport error: the server's or the runner's, which none can tell).
        "unanswered": len([each for each in answers if not each.status]),
        # What each said, which `examples` can leave out behind five late refusals.
        "errors": dict(Counter(each.error or "unknown" for each in answers if not each.status)),
        "latest_ms": round(max((each.took for each in late), default=0.0) * 1000, 1),
        "count": len(wrong),
        "examples": [
            f"{each.status or each.error} in {each.took * 1000:.0f} ms"
            + (f" (Retry-After {each.retry_after})" if each.retry_after else "")
            for each in wrong[:5]
        ],
    }


def when_late(answers: Sequence[Answer], began: float) -> dict[str, Any]:
    """How many refusals were late in each second of the run (by when each was sent; a second
    with none is left out), and how many of them, and of all refusals, opened the connection they
    were sent on: the server takes that up in several turns of its loop, a request on an open
    connection in one."""
    late = late_refusals(answers)
    counted = Counter(int(each.sent - began) for each in late)
    refused = [each for each in answers if each.status == 503 and each.retry_after]
    return {
        "by_second": {str(second): counted[second] for second in sorted(counted)},
        "opened_a_connection": {
            "late": sum(each.opened for each in late),
            "refused": sum(each.opened for each in refused),
        },
    }


def stalls_found(
    answers: Sequence[Answer],
    taken: Sequence[dict[str, Any]],
    clients: Sequence[Watched],
    driver: Watched,
    began: float,
    ends: float,
) -> dict[str, Any]:
    """What stalled in the run, by whose process it was, and where each late refusal's time went
    (`load_stalls.py`): reported by every run, for `judge_overload` to say beside a failure."""
    servers = [server["stalls"] for server in taken]
    return {
        "late_refusals": {
            **attribute(late_refusals(answers), servers, clients, driver, began),
            **when_late(answers, began),
        },
        "server": summary(servers, began, ends),
        "server_loop_by_second": by_second(servers, began, ends),
        "clients": summary(clients, began, ends),
        "runner": summary([driver], began, ends),
    }


def statuses(answers: Sequence[Answer]) -> dict[str, int]:
    counted: dict[str, int] = {}
    for each in answers:
        key = str(each.status) if each.status else "error"
        counted[key] = counted.get(key, 0) + 1
    return counted


def latency(answers: Sequence[Answer], status: int = 200) -> dict[str, float]:
    took = [each.took for each in answers if each.status == status]
    return {
        "count": len(took),
        "p50_ms": round(percentile(took, 0.50) * 1000, 2),
        "p99_ms": round(percentile(took, 0.99) * 1000, 2),
    }


def wait_ms(taken: Sequence[dict[str, Any]]) -> dict[str, float]:
    """How long the servers' sessions waited for a connection of their pools."""
    queued = [value for server in taken for value in server["sessions"]["queued"]]
    return {
        "p50": round(percentile(queued, 0.50) * 1000, 2),
        "p99": round(percentile(queued, 0.99) * 1000, 2),
    }


def connections_found(
    taken: Sequence[dict[str, Any]], budget: dict[str, int], pooler: dict[str, Any] | None
) -> dict[str, Any]:
    each = [server["connections"] for server in taken]
    return {
        "budget": budget,
        "most_by_process": [server["most_total"] for server in each],
        "most_by_pool": [server["most"] for server in each],
        "pools": [server["pools"] for server in each],
        "pooler": pooler,
    }


class PoolerWatch:
    """PgBouncer's own count of the run's database's client connections (`SHOW CLIENTS`) and its
    pool's (`SHOW POOLS`), read as the load runs: the most seen."""

    def __init__(self, pooler_url: str, database: str):
        parts = urlsplit(pooler_url)
        self.url = parts._replace(path="/pgbouncer").geturl()
        self.database = database
        self.most_clients = 0
        self.most_active = 0
        self.most_waiting = 0
        self.reads = 0
        self.error: str | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _watch(self) -> None:
        """Read until stopped; an error ends the watch and is kept, so that a run whose pooler
        was never read fails as one (`judge_connections`), never passes with no clients."""
        try:
            with psycopg.connect(self.url, autocommit=True, prepare_threshold=None) as connection:
                while not self._stop.wait(0.25):
                    self.read(connection)
        except (psycopg.Error, OSError, KeyError, ValueError) as error:
            self.error = f"{type(error).__name__}: {error}"[:300]

    def read(self, connection: psycopg.Connection[Any]) -> None:
        cursor = connection.cursor()
        cursor.execute("SHOW CLIENTS")
        names = [column.name for column in cursor.description or []]
        rows = [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
        clients = [row for row in rows if row["database"] == self.database]
        cursor.execute("SHOW POOLS")
        names = [column.name for column in cursor.description or []]
        pools = [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
        mine = [row for row in pools if row["database"] == self.database]
        self.most_clients = max(self.most_clients, len(clients))
        self.most_active = max(self.most_active, sum(int(row["cl_active"]) for row in mine))
        self.most_waiting = max(self.most_waiting, sum(int(row["cl_waiting"]) for row in mine))
        self.reads += 1

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        self._thread.join(10)
        return {
            "most_clients": self.most_clients,
            "most_active": self.most_active,
            "most_waiting": self.most_waiting,
            "reads": self.reads,
            "error": self.error,
        }


def bounds_of(env: dict[str, str]) -> Bounds:
    """The database's bounds the servers are given: the settings read as their environment
    (`child_env(env)`: the job's, and a trial's `--setting`) has them."""
    from unittest import mock

    from mendari.settings import database_bounds

    with mock.patch.dict(os.environ, child_env(env), clear=True):
        return database_bounds()


def budget_of(env: dict[str, str], processes: int, registry: bool = False) -> dict[str, Any]:
    """The connections the run's servers may open, from the settings they are given: a
    process's and all of theirs, each pool's size and the open's own (`direct`)."""
    bounds = bounds_of(env)
    shape = Shape(processes=processes, stores=2 if registry else 1, bounds=bounds)
    return {
        "per_process": per_process(shape),
        "total": most_connections(shape),
        "direct": OPEN,
        "pools": {
            "readers": bounds.readers,
            "writers": bounds.writers,
            "counters": bounds.counters,
            "unchained": bounds.unchained,
        },
    }


# -- the parts -------------------------------------------------------------------------------


def sleep_until(instant: float) -> None:
    """Until `instant` (a perf_counter() reading)."""
    while (left := instant - time.perf_counter()) > 0:
        time.sleep(min(left, 1.0))


# `--move-callers`: when, from the start of the overload, its schedule passes to new callers.
MOVE_S = 30.0
# The client processes need this long to start before the first decision is due.
STARTING_S = 5.0


# The processes a stream of this many decisions a second is offered from (each its own
# interpreter, `Offer`): about a hundred a second each.
def client_processes(rate: float) -> int:
    return max(1, round(rate / 100))


def offered_found(answers: Sequence[Answer], offered: float, seconds: float) -> dict[str, float]:
    """What the harness sent against what it offers, for `judge_offered`."""
    return {
        "offered_per_s": round(offered, 1),
        "sent_per_s": round(len(answers) / seconds, 1) if seconds > 0 else 0.0,
        "client_lag_p99_ms": round(
            percentile([a.sent - a.intended for a in answers], 0.99) * 1000, 1
        ),
    }


def pooler_watch(target: str, upstream: str, run: Run) -> PoolerWatch | None:
    if target != "pooler":
        return None
    return PoolerWatch(upstream, urlsplit(run.database).path.lstrip("/"))


def by_keyed(answers: Sequence[Answer]) -> dict[str, dict[str, int]]:
    """Each status, apart for the decisions sent with an `Idempotency-Key` and without."""
    return {
        "keyed": statuses([a for a in answers if a.keyed]),
        "unkeyed": statuses([a for a in answers if not a.keyed]),
    }


def _aggregate_errors(found: dict[str, Any]) -> None:
    """Leave counts for the same judges, excluding raw probe bodies, headers and driver
    exceptions from diagnostic artifacts and from the judges' failure messages."""
    for group in ("misanswered", "strangers_misanswered"):
        if group in found:
            found[group]["examples"] = []
            found[group]["errors"] = {}
    for probe in found.get("probes", {}).values():
        probe["why"] = []
    pooler = found["connections"]["pooler"]
    if pooler and pooler.get("error"):
        pooler["error"] = "statistics unavailable"


def _diagnose(
    found: dict[str, Any],
    regime: str,
    taken: Sequence[dict[str, Any]],
    phases: dict[str, tuple[float, float]],
    streams: dict[str, tuple[float, list[Answer]]],
    recorded: set[str],
    *,
    experiment: Trial | None = None,
    plans: dict[str, Plan] | None = None,
    priming: tuple[set[str], list[dict[str, Any]]] | None = None,
    stop_confirmed: bool = False,
    lightweight: bool = False,
) -> None:
    from tests.support.load_diagnostics import assess

    ids, snapshots = priming or (set(), [])
    trial = assess(
        phases,
        streams,
        recorded,
        len(taken),
        regime,
        trial=experiment,
        plans=plans,
        primed=ids,
    )
    trial["limits_by_worker"] = [server["limits"] for server in taken]
    if experiment:
        trial["lightweight"] = lightweight
        trial["check_idle_socket"] = True
        trial["stop_confirmed"] = stop_confirmed
        trial["priming"] = {
            "successes": len(ids),
            "recorded": len(ids & recorded),
            "limits_by_worker": snapshots,
        }
        if experiment.controlled and (
            len(ids & recorded) != 4 or snapshots != trial["limits_by_worker"]
        ):
            trial["failures"].append("priming harness: missing records or differing worker limits")
        if not stop_confirmed:
            trial["failures"].append("stopped harness: no confirmed stop")
    found["diagnostics"] = trial
    found["failures"].extend(
        f"diagnostics: {line}"
        for line in trial["failures"]
        if experiment is None or experiment.score or "harness:" in line
    )
    # The ordinary job has already judged infinities. Keep diagnostic JSON strict.
    for phase, value in found.get("b_p99_s", {}).items():
        if not math.isfinite(value):
            found["b_p99_s"][phase] = None


def time_sessions_only(compared: bool, diagnostics: str | None) -> bool:
    """Whether an overload run only times its sessions: the ordinary one. One that names its
    `--tree` is an arm of a comparison with a checkout whose counter may have no such mode, so
    each arm has the full one."""
    return not compared and not diagnostics


def counter_evidence(
    taken: Sequence[dict[str, Any]], processes: int, lightweight: bool
) -> dict[str, Any]:
    """What each server's counter measured. One that answered for another counter, or none, is
    the harness's failure: its timings are not read. A server that timed no session or no hold
    is judged with the rest (`judge_overload`), so that the report of its run is kept."""
    cursor_analysis = not lightweight
    if (
        processes < 1
        or len(taken) != processes
        or any(server.get("cursor_analysis") is not cursor_analysis for server in taken)
    ):
        raise RuntimeError("missing or mismatched overload counter")
    return {
        "cursor_analysis": cursor_analysis,
        "sessions_by_process": [len(server["sessions"]["queued"]) for server in taken],
        "holds_by_process": [len(server["sessions"]["held"]) for server in taken],
    }


def waits_apart(taken: Sequence[dict[str, Any]]) -> bool:
    """Whether every server's holds leave out the wait for the lock (`load_server.py`,
    `time_openings`): a report without it may count that wait as lock held."""
    return all(server.get("lock_waits_apart") is True for server in taken)


def overload(
    args: argparse.Namespace, baseline: dict[str, Any], target: str, upstream: str, logs: Path
) -> dict[str, Any]:
    shape = SHAPES[args.shape]
    rate = capacity(baseline, shape, target)
    offered = 2 * rate * args.factor
    moving = getattr(args, "move_callers", False)
    agent_delay_ms = getattr(args, "agent_delay_ms", 0.0)
    slow_agent = {"agent_delay_ms": agent_delay_ms} if agent_delay_ms else {}
    with world(
        args.tree, args.database_url, upstream, shape.delay_ms, logs, "overload", **slow_agent
    ) as run:
        run.diagnostics = getattr(args, "diagnostics", None)
        run.lightweight = time_sessions_only(getattr(args, "compared", False), run.diagnostics)
        made = run_in_tree(
            run, "setup", run.admin, json.dumps({"orgs": [LOAD_ORG], "people": PROBES_ORG})
        )
        with servers(run, shape.processes):
            first = time.perf_counter() + STARTING_S
            began = first + WARM_S
            ends = began + args.seconds
            stream = Offer(
                run.ports,
                made["keys"][LOAD_ORG],
                LOAD_ORG,
                [(first, rate / 4), (began, offered)],
                ends,
                processes=client_processes(offered),
                diagnostics=run.diagnostics,
                moved_at=began + MOVE_S if moving else None,
            )
            probes = Probes(run.ports[0], made["people"], ends)
            watch = pooler_watch(target, upstream, run)
            sampler = None
            if sampling := getattr(args, "gil_samples", None):
                from tests.support import gil_samples

                pids = [each.pid for each in run.processes]
                sampler = gil_samples.Sampler(args.py_spy, pids, began, sampling)
                sampler.start()
            sleep_until(began)
            run.take()
            if watch is not None:
                watch.start()
            # The runner's own stalls; a trial times its own requests.
            idle = None if run.diagnostics else Watch().collector().on_thread()
            sleep_until(ends)
            taken = run.take()
            idled = idle.take() if idle is not None else None
            sampled = sampler.join() if sampler is not None else None
            pooler = watch.stop() if watch is not None else None
            stream.collect()
            if idle is not None and idled is not None:
                # A stall still running at `ends` is recorded when it ends, and a refusal sent
                # before `ends` can have waited for it. Only the stalls: the rest is the run's.
                idle.stop()
                idled = joined(idled, idle.take())
                for server, after in zip(taken, run.take(), strict=True):
                    server["stalls"] = joined(server["stalls"], after["stalls"])
            probed = probes.summary()
        answers = stream.between(began, ends)
        checked = run_in_tree(run, "check", run.admin)
        holds = [(g, r) for server in taken for (g, r, _) in server["sessions"]["held"]]
        shares = lock_share_by_second(holds, began, ends - began)
        served = [a for a in answers if a.status == 200]
        held_ids = recorded_ids(run)
        found = {
            "shape": shape.name,
            "counter": counter_evidence(taken, shape.processes, run.lightweight),
            "target": target,
            "capacity": rate,
            "seconds": round(ends - began, 1),
            **offered_found(answers, offered, ends - began),
            "served_per_s": round(len(served) / (ends - began), 1),
            "statuses": statuses(answers),
            "statuses_by_key": by_keyed(answers),
            "successes": len(served),
            "latency_ok": latency(answers),
            "latency_shed": latency(answers, 503),
            "latency_shed_keyed": latency([a for a in answers if a.keyed], 503),
            "pool_wait_ms": wait_ms(taken),
            "misanswered": misanswered_summary(answers),
            "stalls": None
            if idled is None
            else stalls_found(answers, taken, stream.stalls, idled, began, ends),
            "probes": probed,
            "unrecorded": unrecorded(run, answers, held_ids),
            "verified": checked["ok"],
            "lock_waits_apart": waits_apart(taken),
            "lock_share": {
                "by_second": shares,
                "median": round(statistics.median(shares), 3) if shares else 0.0,
                "most": max(shares, default=0.0),
            },
            "connections": connections_found(taken, budget_of(run.env, shape.processes), pooler),
        }
        # The decisions at work each server let run at once, and the waits for a place among them.
        found["turns"] = [server.get("turns") for server in taken]
        if paired(args) or EXTRA_SETTINGS:
            # What each server said it runs at once: the arm's setting, as it took effect.
            found["limits"] = [server.get("limits") for server in taken]
        if getattr(args, "late_cure", None):
            found["outcomes"] = outcomes(run)
            found["agent_delay_ms"] = agent_delay_ms
    if run.diagnostics:
        _aggregate_errors(found)
    found["failures"] = judge_overload(found)
    if moving:
        from tests.support.late_refusal import windows_found

        assert idled is not None
        found["unjudged"], found["failures"] = found["failures"], []
        windows = windows_found(
            answers,
            [server["stalls"] for server in taken],
            stream.stalls,
            idled,
            began,
            offered,
            statistics.median(found["stalls"]["server_loop_by_second"]["late_ms"]),
        )
        # Read by no rule: both trials are over, and neither reader takes a report of this key.
        found["late_refusal_runs"] = {**windows, "rule": None}
        if sampled is not None:
            found["gil_sampling"] = sampled
    if run.diagnostics:
        _diagnose(
            found,
            run.diagnostics,
            taken,
            {"overload": (began, ends)},
            {LOAD_ORG: (offered, stream.answers)},
            held_ids,
        )
    return found


class TrialError(RuntimeError):
    """A failed fixture precondition. Persist its stage without the underlying exception."""

    def __init__(self, stage: Literal["priming", "stopped writer"], reason: str = "") -> None:
        self.stage = stage
        super().__init__(f"{stage} harness: {reason or 'could not confirm the trial'}")


def prime(run: Run, keys: dict[str, str]) -> tuple[set[str], list[dict[str, Any]]]:
    """One serial unkeyed success per tenant and worker, drained before any clock starts."""
    from mendari.server.capacity import cds_slots

    ids: set[str] = set()
    body = bench._routine_message()
    for worker, port in enumerate(run.ports):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        try:
            for org in (ORG_A, ORG_B):
                headers = {
                    "authorization": f"Bearer {keys[org]}",
                    "content-type": "application/json",
                    "x-load-prime": "1",
                }
                connection.request("POST", DECIDE, body=body, headers=headers)
                response = connection.getresponse()
                data = response.read()
                row = Answer(org, 0, 0, 0, response.status)
                confirm(row, response.getheader(ROUTE_HEADER))
                decision = json.loads(data).get("id") if row.status == 200 else None
                if (
                    not isinstance(decision, str)
                    or not decision
                    or decision in ids
                    or row.confirmed_worker != worker
                    or row.confirmed_keyed is not False
                    or (org == ORG_B and not row.mixed)
                ):
                    raise TrialError("priming", "missing, repeated or misrouted success")
                ids.add(decision)
        except (OSError, http.client.HTTPException, ValueError, AttributeError):
            raise TrialError("priming", "incomplete response") from None
        finally:
            connection.close()
    snapshots = [s["limits"] for s in run.take()]
    if len(ids) != 4 or len(snapshots) != 2 or snapshots[0] != snapshots[1]:
        raise TrialError("priming", "worker limits or counts differ")
    for limits in snapshots:
        total, share = limits["total"], limits["per_org"]
        shared = total - cds_slots(total) if total else None
        effective = min((n for n in (shared, share) if n is not None), default=None)
        if (
            not limits.get("mixed")
            or limits.get("held") != 0
            or "effective_share" not in limits
            or limits["effective_share"] != effective
        ):
            raise TrialError("priming", "no drained mixed-tenant share")
    return ids, snapshots


def orgs(
    args: argparse.Namespace, baseline: dict[str, Any], target: str, upstream: str, logs: Path
) -> dict[str, Any]:
    """Four phases of a quarter of `--seconds` each: B alone; B beside a stream of credentials
    that are no key's (at A's rate: they hold no slot while they are looked up, and are told
    401); B beside A at twice its share; the same with A's ledger row's writer stopped."""
    from mendari.server.capacity import cds_slots
    from mendari.settings import DEFAULT_MAX_DECISIONS

    shape = SHAPES[args.shape]
    rate = capacity(baseline, shape, target)
    share = org_share(
        rate, DEFAULT_MAX_DECISIONS, DEFAULT_MAX_DECISIONS // 2, cds_slots(DEFAULT_MAX_DECISIONS)
    )
    # Nobody beside B: A and the strangers offer nothing (`isolation_calibration.py`).
    calibrating = getattr(args, "calibrate_isolation", False)
    a_rate, b_rate = 0.0 if calibrating else 2 * share * args.factor, rate / 10
    phase_s = args.seconds / 4
    with world(args.tree, args.database_url, upstream, shape.delay_ms, logs, "orgs") as run:
        run.diagnostics = getattr(args, "diagnostics", None)
        run.trial = trial = getattr(args, "trial", None)
        run.lightweight = getattr(args, "lightweight", False)
        made = run_in_tree(
            run, "setup", run.admin, json.dumps({"orgs": [ORG_A, ORG_B], "people": PROBES_ORG})
        )
        with servers(run, shape.processes):
            priming = prime(run, made["keys"]) if trial and trial.controlled else None
            first = time.perf_counter() + STARTING_S
            alone = first + WARM_S
            strangers_at = alone + phase_s
            beside = strangers_at + phase_s
            # The stopped writer starts when the phase beside ends, and its phase begins once it
            # has stopped: the streams run on past it for as long as that may take.
            ends = beside + 2 * phase_s + STOPPING_S
            b = Offer(
                run.ports,
                made["keys"][ORG_B],
                ORG_B,
                [(first, b_rate)],
                ends,
                workers=16,
                diagnostics=run.diagnostics,
                trial=trial,
            )
            strangers = Offer(
                run.ports,
                "",
                STRANGERS,
                [(first, 0.0), (strangers_at, a_rate), (beside, 0.0)],
                ends,
                processes=client_processes(a_rate),
                strangers=True,
                diagnostics=run.diagnostics,
                trial=trial,
            )
            a = Offer(
                run.ports,
                made["keys"][ORG_A],
                ORG_A,
                [(first, 0.0), (beside, a_rate)],
                ends,
                processes=client_processes(a_rate),
                diagnostics=run.diagnostics,
                trial=trial,
            )
            watch = pooler_watch(target, upstream, run)
            sleep_until(alone)
            warm = run.take()
            if watch is not None:
                watch.start()
            sleep_until(beside + phase_s)
            before_stop = run.take()
            with stopped_writer(run) as stopped_at:
                stopped = time.perf_counter()
                sleep_until(min(stopped + phase_s, ends))
                # Keep exactly the planned window for paired trials even on a late wake-up.
                stopped_until = min(stopped + phase_s, ends) if trial else time.perf_counter()
                during_stop = run.take()
            pooler = watch.stop() if watch is not None else None
            b.collect()
            strangers.collect()
            a.collect()
            # A session crossing the last boundary reports its hold only after it ends.
            drained = run.take() if trial else []
        held_stopped = [r - g for server in during_stop for (g, r, _) in server["sessions"]["held"]]
        phases = {
            "alone": (alone, strangers_at),
            STRANGERS: (strangers_at, beside),
            "beside": (beside, beside + phase_s),
            "stopped": (stopped, stopped_until),
        }
        b_in = {name: b.between(*span) for name, span in phases.items()}
        a_in = {name: a.between(*span) for name, span in phases.items() if name in PHASES_OF_A}
        told = strangers.between(*phases[STRANGERS])
        every = [each for answers in (*b_in.values(), *a_in.values()) for each in answers]
        checked = run_in_tree(run, "check", run.admin)
        held_ids = recorded_ids(run)
        merged = [
            {
                "connections": {
                    "most_total": max(
                        before["connections"]["most_total"], during["connections"]["most_total"]
                    ),
                    "most": {
                        name: max(
                            before["connections"]["most"].get(name, 0),
                            during["connections"]["most"].get(name, 0),
                        )
                        for name in {
                            *before["connections"]["most"],
                            *during["connections"]["most"],
                        }
                    },
                    "pools": during["connections"]["pools"],
                }
            }
            for before, during in zip(before_stop, during_stop, strict=True)
        ]
        a_answers = [x for name in PHASES_OF_A for x in a_in[name]]
        a_seconds = phase_s + (stopped_until - stopped)
        found = {
            "shape": shape.name,
            "target": target,
            "capacity": rate,
            "a_offered_per_s": round(a_rate, 1),
            "b_offered_per_s": round(b_rate, 1),
            "strangers_offered_per_s": round(a_rate, 1),
            "phase_s": round(phase_s, 1),
            "stopped_after_s": round(stopped_at, 2),
            "stopped_phase_s": round(stopped_until - stopped, 1),
            "b": {name: latency(answers) for name, answers in b_in.items()},
            "b_statuses": {name: statuses(answers) for name, answers in b_in.items()},
            "a": {name: latency(answers) for name, answers in a_in.items()},
            "a_statuses": {name: statuses(answers) for name, answers in a_in.items()},
            "a_statuses_by_key": by_keyed(a_answers),
            "a_offered": offered_found(a_answers, a_rate, a_seconds),
            "strangers_statuses": statuses(told),
            "strangers_misanswered": misanswered_summary(told, expected=401),
            "b_p99_s": {name: p99_answered(answers) for name, answers in b_in.items()},
            "lock_waits_apart": waits_apart(during_stop),
            "longest_hold_stopped_s": round(max(held_stopped, default=0.0), 3),
            "a_recorded_stopped": len(
                [x for x in a_in["stopped"] if x.status == 200 and x.decision in held_ids]
            ),
            "misanswered": misanswered_summary(every),
            "unrecorded": unrecorded(run, every, held_ids),
            "verified": checked["ok"],
            "connections": connections_found(merged, budget_of(run.env, shape.processes), pooler),
        }
        found["turns"] = [server.get("turns") for server in during_stop]
        if paired(args) or EXTRA_SETTINGS:
            # What each server said it runs at once, and what B's stream sent in each phase.
            found["limits"] = [server.get("limits") for server in during_stop]
            found["b_offered"] = {
                phase: offered_found(b_in[phase], b_rate, span[1] - span[0])
                for phase, span in phases.items()
            }
    if trial:
        holds = [
            (g, r)
            for server in (*warm, *before_stop, *during_stop, *drained)
            for g, r, _ in server["sessions"]["held"]
        ]
        found["longest_hold_stopped_s"] = max(
            (r - g for g, r in holds if g < stopped_until and r > stopped), default=0.0
        )
        found["delay_ms"] = shape.delay_ms
        found["lock_share"] = {
            name: lock_share_by_second(holds, start, end - start)
            for name, (start, end) in phases.items()
        }
    if run.diagnostics or trial:
        _aggregate_errors(found)
    found["failures"] = judge_orgs(found)
    found["not_yet_held"] = {"isolation": isolation(found)} if "isolation" in NOT_YET_HELD else {}
    if calibrating:
        from tests.support import isolation_calibration

        found["unjudged"], found["failures"] = found["failures"], []
        found[isolation_calibration.PART] = isolation_calibration.run_found(
            found,
            {
                phase: offered_found(b_in[phase], b_rate, phases[phase][1] - phases[phase][0])
                for phase in isolation_calibration.COMPARED
            },
            len(a.answers) + len(strangers.answers),
        )
    if trial or run.diagnostics:
        plans = (
            {
                ORG_A: Plan(beside, ends, a_rate, client_processes(a_rate)),
                ORG_B: Plan(first, ends, b_rate, 1),
                STRANGERS: Plan(strangers_at, beside, a_rate, client_processes(a_rate)),
            }
            if trial
            else None
        )
        _diagnose(
            found,
            trial.routing if trial else str(run.diagnostics),
            during_stop,
            phases,
            {
                ORG_A: (a_rate, a.answers),
                ORG_B: (b_rate, b.answers),
                STRANGERS: (a_rate, strangers.answers),
            },
            held_ids,
            experiment=trial,
            plans=plans,
            priming=priming,
            stop_confirmed=run.stop_confirmed if trial else False,
            lightweight=run.lightweight,
        )
    return found


# The phases A offers in.
PHASES_OF_A = ("beside", "stopped")


@contextmanager
def stopped_writer(run: Run) -> Iterator[float]:
    """A process writing A's row of today's ledger through `add_usage` on the run's tree,
    stopped (`SIGSTOP`) at the fail point after its write left (`tests/support/
    stopped_writer.py`); let go and reaped after. Yields how long it took to stop."""
    started = time.perf_counter()
    child = subprocess.Popen(
        [sys.executable, "-P", str(WRITER), str(run.tree / "src"), run.admin, "usage_ledger"],
        stdout=subprocess.PIPE,
        env=child_env({}),
        text=True,
    )
    try:
        assert child.stdout is not None
        line = child.stdout.readline().strip()
        if line != "stopping":
            if run.trial:
                raise TrialError("stopped writer", "no stop announcement")
            raise RuntimeError(f"the stopped writer said {line!r} ({child.poll()})")
        if run.diagnostics or run.trial:
            # The child prints just BEFORE raising SIGSTOP. Measure only from the
            # kernel's confirmation.
            while True:
                pid, status = os.waitpid(child.pid, os.WUNTRACED | os.WNOHANG)
                if pid and os.WIFSTOPPED(status) and os.WSTOPSIG(status) == signal.SIGSTOP:
                    break
                if pid or time.perf_counter() - started >= STOPPING_S:
                    if run.trial:
                        raise TrialError("stopped writer", "no kernel stop confirmation")
                    raise RuntimeError("the harness could not confirm the stopped writer")
                time.sleep(0.001)
        yield time.perf_counter() - started
        if run.diagnostics or run.trial:
            pid, _ = os.waitpid(child.pid, os.WNOHANG | os.WUNTRACED | os.WCONTINUED)
            if pid:
                if run.trial:
                    raise TrialError("stopped writer", "exited or resumed early")
                raise RuntimeError("the writer did not stay stopped through the interval")
            run.stop_confirmed = True
    finally:
        if child.poll() is None:
            os.kill(child.pid, signal.SIGCONT)
            child.kill()
        child.wait(10)
        if child.stdout is not None:
            child.stdout.close()


# -- the job -----------------------------------------------------------------------------------


def summary_lines(report: dict[str, Any]) -> list[str]:
    """The report as Markdown, for the job's summary."""
    lines = [
        f"### Load ({report['minutes']} min, load {report['load']})",
        "",
        f"tree `{report['tree']}`, capacity from `{report['baseline']}`",
        "",
    ]
    if cpus := report.get("cpu_affinity"):
        lines += [f"CPU affinity for the site {cpus['site']} and driver {cpus['driver']}", ""]
    for name, found in report["parts"].items():
        moved = found.get("late_refusal_runs")
        calibrated = found.get("isolation_calibration")
        unjudged = moved or calibrated or "unjudged" in found
        verdict = "not judged" if unjudged else "held" if not found["failures"] else "FAILED"
        lines.append(f"**{name}** ({found['target']}, {found['shape']}): {verdict}")
        lines.append("")
        if trial := found.get("diagnostics"):
            lines += [f"Diagnostic routing `{trial['routing']}`", ""]
            if trial.get("aborted"):
                lines.extend([*found["failures"], ""])
                continue
            if bound := trial.get("isolation"):
                lines += [f"B's 1.20 bound and first arrival `{json.dumps(bound)}`", ""]
        for statement, said in found.get("not_yet_held", {}).items():
            told = "; ".join(said) or "held in this run"
            lines += [f"Not yet held, {statement}: {told}. Why: {NOT_YET_HELD[statement]}", ""]
        lines.append("```")
        lines.append(
            json.dumps(
                {
                    k: v
                    for k, v in found.items()
                    if k not in ("connections", "diagnostics", "stalls")
                    and not k.startswith("late_refusal_")
                    and k not in ("gil_sampling", "isolation_calibration")
                },
                indent=1,
            )[:6000]
        )
        lines.append(
            json.dumps(found["connections"]["budget"])
            + " most by process "
            + str(found["connections"]["most_by_process"])
        )
        for of, stalled in (found.get("stalls") or {}).items():
            lines.append(f"stalls, {of}: {json.dumps(stalled)}")
        if moved:
            lines.append(f"late refusal run (for the record): {json.dumps(moved)}")
        if sampled := found.get("gil_sampling"):
            lines.append(f"GIL sampling: {json.dumps(sampled)}")
        if calibrated:
            lines.append(f"isolation calibration: {json.dumps(calibrated)}")
        lines.append("```")
    for trial in ("matched_cap", "org_isolation", "late_cure"):
        if arm := report.get(trial):
            named = f"{trial.replace('_', ' ')} arm (not judged)"
            lines += ["```", f"{named}: {json.dumps(arm)}", "```"]
    return lines


def paired(args: argparse.Namespace) -> bool:
    """Whether this run is one arm of a trial of runs compared on one machine."""
    return any(getattr(args, of, None) for of in ("matched_cap", "org_isolation", "late_cure"))


def pairs_rule(args: argparse.Namespace) -> Any:
    """The module of the trial this run is an arm of, and its arm, or None."""
    if args.matched_cap:
        from tests.support import matched_cap

        return matched_cap, args.matched_cap
    if args.org_isolation:
        from tests.support import org_isolation

        return org_isolation, args.org_isolation
    if args.late_cure:
        from tests.support import late_cure

        return late_cure, args.late_cure
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--part", action="append", choices=("overload", "orgs"))
    parser.add_argument("--shape", choices=sorted(SHAPES), default="install")
    parser.add_argument("--pooler", action="store_true", help="through MENDARI_TEST_POOLER_URL")
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--factor", type=float, default=1.0, help="of twice the capacity")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--tree", type=Path, help="the checkout to serve, in a comparison")
    parser.add_argument("--setting", action="append", default=[], help="NAME=VALUE, a trial's")
    parser.add_argument(
        "--diagnostics",
        nargs="?",
        const="natural",
        choices=("natural", "balanced", "skewed", "segregated"),
        help="score the synthetic trial and attribute waits (optional two-worker routing)",
    )
    parser.add_argument(
        "--routing",
        choices=("natural", *PATTERNS),
        help="audit delivery in orgs (controlled placement requires two workers)",
    )
    parser.add_argument("--mirror", action="store_true", help="swap controlled worker numbers")
    parser.add_argument("--observe", action="store_true", help="time the routing experiment")
    parser.add_argument("--wire", action="store_true", help="observe database costs by caller")
    parser.add_argument(
        "--lightweight",
        action="store_true",
        help="skip cursor analysis in the orgs experiment, retaining turns and lock times",
    )
    parser.add_argument("--score", action="store_true", help="enforce experiment verdict too")
    parser.add_argument(
        "--move-callers",
        action="store_true",
        help="the late refusal experiment, reported and not judged: at 30 s of the overload the "
        "same rate passes to callers that have never connected (needs --part overload alone)",
    )
    parser.add_argument(
        "--gil-samples",
        type=Path,
        help="with --move-callers: also sample which thread holds the interpreter's lock in the "
        "start and steady windows, with py-spy, into this folder (a diagnostic, never judged)",
    )
    parser.add_argument("--py-spy", help="the pinned py-spy to sample with (--gil-samples)")
    parser.add_argument(
        "--calibrate-isolation",
        action="store_true",
        help="the orgs part with nobody beside B, reported and not judged: the isolation "
        "check's noise floor (needs --part orgs alone)",
    )
    parser.add_argument(
        "--matched-cap",
        choices=MATCHED_CAP_ARMS,
        help="one arm of the matched cap trial, reported and not judged: the ordinary job's two "
        "parts with the shipped slots (default) or MENDARI_MAX_DECISIONS=12 (cap12)",
    )
    parser.add_argument(
        "--org-isolation",
        choices=ORG_ISOLATION_ARMS,
        help="one arm of the organization isolation trial, reported and not judged: the ordinary "
        "job's two parts with the server as it ships (default) or MENDARI_TURNS=1 (turns1)",
    )
    parser.add_argument(
        "--late-cure",
        choices=LATE_CURE_ARMS,
        help="one run of the late cure trial, reported and not judged: the overload part alone "
        "with the server as it ships (shipped), MENDARI_MAX_DECISIONS=12 (cap12) or "
        "MENDARI_DECISIONS_AT_WORK=8 (atwork8). Needs --block, --round and --json",
    )
    parser.add_argument("--block", help="with --late-cure: install, agent300 or two-5ms")
    parser.add_argument("--round", type=int, help="with --late-cure: which of the block's rounds")
    parser.add_argument("--json", type=Path)
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args(argv)
    if (args.gil_samples or args.py_spy) and not (
        args.move_callers and args.gil_samples and args.py_spy
    ):
        parser.error("--gil-samples needs --move-callers and --py-spy, and --py-spy needs it")
    args.trial = None
    if args.routing or args.mirror or args.observe or args.score or args.wire or args.lightweight:
        if args.diagnostics:
            parser.error("use --diagnostics alone for the original trial")
        if args.part != ["orgs"]:
            parser.error("routing experiments need --part orgs alone")
        if args.routing in PATTERNS and SHAPES[args.shape].processes != 2:
            parser.error("controlled routing needs --shape two or two-5ms")
        if args.mirror and args.routing not in PATTERNS:
            parser.error("--mirror needs controlled --routing")
        if not all(math.isfinite(n) and n > 0 for n in (args.seconds, args.factor)):
            parser.error("routing experiments need a positive duration and offer")
        args.trial = Trial(
            args.routing or "natural", args.mirror, args.observe or args.wire, args.score, args.wire
        )
    if args.diagnostics:
        if args.diagnostics != "natural" and SHAPES[args.shape].processes != 2:
            parser.error("controlled routing needs --shape two or two-5ms")
        if args.diagnostics == "segregated" and args.part != ["orgs"]:
            parser.error("segregated routing needs --part orgs alone")
        if not all(math.isfinite(n) and n > 0 for n in (args.seconds, args.factor)):
            parser.error("diagnostics need a positive duration and offer")
    if args.move_callers and (
        (args.part, args.shape, args.seconds, args.factor) != (["overload"], "install", 60.0, 1.0)
        or args.pooler
        or args.setting
        or args.tree
        or args.diagnostics
    ):
        parser.error(
            "--move-callers is one fixed experiment: --part overload alone, the install's shape "
            "straight to Postgres for 60 s, and no other option of a trial's"
        )
    if args.calibrate_isolation and (
        (args.part, args.shape, args.seconds, args.factor) != (["orgs"], "install", 60.0, 1.0)
        or args.pooler
        or args.setting
        or args.tree
        or args.diagnostics
        or args.trial
    ):
        parser.error(
            "--calibrate-isolation is one fixed experiment: --part orgs alone, as the ordinary job "
            "runs it at the install's shape straight to Postgres, and no other option of a trial's"
        )
    if args.matched_cap and args.org_isolation:
        parser.error("--matched-cap and --org-isolation are two trials: one at a time")
    if args.late_cure or args.block or args.round is not None:
        from tests.support import late_cure

        if wrong := late_cure.fix(args):
            parser.error(wrong)
    if (args.matched_cap or args.org_isolation) and (
        (args.part, args.shape, args.seconds, args.factor)
        != (["overload", "orgs"], "install", 60.0, 1.0)
        or args.pooler
        or args.setting
        or args.tree
        or args.diagnostics
        or args.trial
        or args.move_callers
        or args.calibrate_isolation
    ):
        parser.error(
            f"{'--matched-cap' if args.matched_cap else '--org-isolation'} is one fixed "
            "experiment: --part overload --part orgs, as the ordinary job runs them at the "
            "install's shape straight to Postgres, and no other option of a trial's"
        )
    EXTRA_SETTINGS.update(dict(each.split("=", 1) for each in args.setting))
    trial_of_pairs = pairs_rule(args)
    if trial_of_pairs:
        rule, arm = trial_of_pairs
        EXTRA_SETTINGS.update({**TRIAL_SETTINGS, **rule.SETTINGS[arm]})
    args.database_url = os.environ.get("MENDARI_TEST_DATABASE_URL", "").strip()
    if not args.database_url:
        raise SystemExit("MENDARI_TEST_DATABASE_URL names the Postgres to run on")
    pooler_url = os.environ.get("MENDARI_TEST_POOLER_URL", "").strip()
    if args.pooler and not pooler_url:
        raise SystemExit("--pooler needs MENDARI_TEST_POOLER_URL")
    target, upstream = ("pooler", pooler_url) if args.pooler else ("direct", args.database_url)
    baseline_path = args.baseline or (CI_BASELINE if os.environ.get("CI") else BASELINE)
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    args.compared = args.tree is not None
    args.tree = (args.tree or ROOT).resolve()
    started, load = time.monotonic(), [round(os.getloadavg()[0], 1)]
    # On the clock every process of a machine reads alike: the order of a pair's two arms.
    began_at = time.time()
    report: dict[str, Any] = {
        "format": FORMAT,
        "tree": str(args.tree),
        "commit": _commit(args.tree),
        "baseline": str(
            baseline_path.relative_to(ROOT) if baseline_path.is_relative_to(ROOT) else baseline_path
        ),
        "parts": {},
    }
    with (
        placement(args.shape) as cpus,
        tempfile.TemporaryDirectory(prefix="mendari-load-") as folder,
    ):
        if cpus is not None:
            report["cpu_affinity"] = cpus
        logs = Path(folder)
        for part in args.part or ["overload", "orgs"]:
            measure: Callable[..., dict[str, Any]] = overload if part == "overload" else orgs
            try:
                report["parts"][part] = measure(args, baseline, target, upstream, logs)
            except TrialError as error:
                if not args.trial:
                    raise
                report["parts"][part] = {
                    "shape": args.shape,
                    "target": target,
                    "delay_ms": SHAPES[args.shape].delay_ms,
                    "failures": [str(error)],
                    "diagnostics": {
                        "aborted": error.stage,
                        "routing": args.trial.routing,
                        "mirrored": args.trial.mirror,
                        "observed": args.trial.observe,
                        "wire": args.trial.wire,
                        "lightweight": args.lightweight,
                        "check_idle_socket": True,
                        "scored": args.trial.score,
                    },
                }
            load.append(round(os.getloadavg()[0], 1))
            print(json.dumps({part: report["parts"][part]}, indent=1, default=str), flush=True)
    if trial_of_pairs:
        rule, arm = trial_of_pairs
        which = {"block": args.block, "round_": args.round} if args.late_cure else {}
        report[rule.PART] = rule.run_found(report["parts"], arm, began_at, **which)
        for found in report["parts"].values():
            found["unjudged"], found["failures"] = found["failures"], []
    report["minutes"] = round((time.monotonic() - started) / 60, 2)
    report["load"] = load
    failures = [
        f"{part}: {line}" for part, found in report["parts"].items() for line in found["failures"]
    ]
    report["failures"] = failures
    if args.json:
        args.json.write_text(json.dumps(report, indent=1, default=str) + "\n", encoding="utf-8")
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as out:
            out.write("\n".join(summary_lines(report)) + "\n")
    for line in failures:
        print(f"FAILED {line}", flush=True)
    for part, found in report["parts"].items():
        for statement, lines in found.get("not_yet_held", {}).items():
            told = "; ".join(lines) or "it held in this run: take it off NOT_YET_HELD"
            print(f"NOT YET HELD {part}: {statement}: {told}", flush=True)
    print(f"load job: {report['minutes']} min, the machine's load {load}", flush=True)
    return 1 if failures else 0


def _commit(tree: Path) -> str:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=tree,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    return ""


if __name__ == "__main__":
    raise SystemExit(main())
