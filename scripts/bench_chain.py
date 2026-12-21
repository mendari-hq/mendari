# SPDX-License-Identifier: Apache-2.0
"""What the audit chain's lock costs a deployment: decisions a second through the HTTP route,
with the database 0, 1 and 5 ms away, straight to Postgres and through a pooler.

    uv run python scripts/bench_chain.py --database-url postgresql://... \\
        [--pooler-url postgresql://...] [--runs 5] [--json out.json] [--check baseline.json]
    uv run python scripts/bench_chain.py --keyed [--replays 20] [--sqlite] ...

Every decision is recorded in one hash chain, appended to under one lock, so the time the lock
is held bounds what a deployment records however many processes serve it. Each **setting** here
is a target (`direct`: Postgres itself; `pooler`: PgBouncer in transaction mode in front of
it), a delay and a number of server processes. For each one this starts real servers
(`mendari serve`, each a process with its own pools: four connections for reads and two for
the chain's writes, ADR-0029), signed in with a service key, PHI mode `encrypt`, rate limits
on, the bundled demo agent answered by a live agent service (`mendari.agent_kit`), so that
every decision is automated, as a deployment's are, and metered: the service reports each call's
tokens and price (`tests/support/metered.py`, the metered provider the round trips' scenarios
use too), so that every decision's record writes its priced row of the usage ledger, as a paid
model's would (each setting's row says how many calls the ledger holds for it, `metered`, and
the measurement fails when the ledger's calls for a setting are not one for each decision it
answered, or one is unpriced). It measures:

- **round trips** for one decision, and the statements it runs between taking the chain's lock
  and its commit, on a warm server and one caller: counted in the server
  (`tests/support/round_trips.py`) and, where a proxy is in the way, on the wire as well;
- with **1 caller and with 8**: decisions a second, each caller's latency (p50, p95), how long
  the chain's lock is held, how long a writer waits for it (the statement that takes it), how
  long a session waits for one of the pool's connections, and the lock's share of each second
  (the holds summed over the time measured);
- with 8 callers over **2 processes** as well;
- at 0 ms, the **one-machine install's shape** (`deploy/site`: one engine with its defaults):
  one process and as many callers as its decide calls run at once (`INSTALL_CALLERS`: the work
  at once, `MENDARI_MAX_DECISIONS`, 32, less the 4 slots CDS Hooks keep, `server/capacity.py`;
  one more is refused at once, `decide.shed`), its p95 and the lock's share of each second
  beside its rate (ADR-0033, point 6). The servers run the install's own settings of the work
  at once (`server_settings` sets none). Reported, never held: at 0 ms the figures follow the
  machine's load.

**The delay** is a proxy's (`tests/support/delay_proxy.py`), added once to every round trip, in
a process of its own. It is measured, never assumed: `round trip` in the table is what one
round trip really takes on that path, and the JSON holds what the proxy really added
(`added_ms`). At 0 ms there is no proxy: the servers reach the target itself.

**A database for each setting**, made on the server and dropped after: no pooler keeps the
startup option the test suite isolates its tests with (tests/test_round_trips.py says what
PgBouncer does with it), and any takes a database's name.

`--runs N` measures everything N times and reports each figure's median, with the spread of
decisions a second over the runs; `--merge A.json B.json ...` puts measurements taken apart
together the same way (runs of a busy machine's quiet moments, or of a CI runner), their runs
one after another.

`--check FILE` compares a measurement with a baseline (a `--json` file) and fails when a
round-trip count rose, or when decisions a second with the database 1 ms or 5 ms away, where
the delay dominates, fell below the baseline's by more than that figure's tolerance. It
measures as a baseline is taken, the median of a few runs (`CHECK_RUNS`, unless `--runs` says
otherwise), so that one run's dip on a shared machine is not read as the code's. Each figure is
held to its own runs' spread in the baseline (`figure_tolerance`: re-check 8, N8-2, where every
figure was held to the widest spread of any, and the eight-caller figures, which measure the
chain's lock, could fall a fifth and pass), at least `MIN_TOLERANCE`; a figure whose runs spread
wider than `STEADY_SPREAD` is not steady, and is reported only, as the 0 ms ones are, where the
figure follows the machine and its load, and as one caller at 1 ms is however steady one
measurement's runs were (`REPORTED_ONLY`). `--tolerance` holds every figure at 1 and 5 ms to the
one given instead. `round trip` tells a busy machine from a slow change: when one round trip
takes much longer than the baseline's on the same path, the machine is the cause.

Two baselines are kept (`tests/baselines/README.md`): this machine's (`bench_chain.json`), and
a CI runner's (`bench_chain_ci.json`, merged from the CI job's own measurements), each with
what it holds and lets pass written beside each figure (`tolerance`).

`--log-batch-ms N` measures with the log's integrator running in every server (ADR-0039: a key
of its own, `MENDARI_LOG_BATCH_MS` N), as a deployment with the log runs; without it, as one
without a key, where no integrator runs. Either is held to the same baseline: the log is turned
outside the chain's lock and must not take decisions a second below its tolerance.

`--keyed` measures each setting once more, on a database and servers of its own after the unkeyed
measurement (which it leaves as it was), with a fresh `Idempotency-Key` (a UUID) on every
decision, and writes it under the row's own key, `keyed`: the same figures, what the keys cost
(`storage`: rows and bytes a request, read in the database, indexes and dead rows included;
`row_bytes`, a row's own) and how long the retention job takes to purge one whole batch of
expired keys over the same path (`purge`; the run's own keys, and copies of one of them up to
`PURGE_BATCH`). Then it sends `--replays` of its requests again (20; 0 sends none), timed apart
(`replay`): each must be answered as a replay, with the decision it was first answered with,
and add no call to the usage ledger. Reported: `--check` compares `keyed` only where the
baseline's own row has it, and neither kept baseline does.

`--waiting` has every decision wait for a person instead: the demo agent's example message of
chest pressure, which its rule for symptoms sends to review. `--template NAME` starts each
setting on a copy of that database of the same server, vacuumed and analyzed, instead of an empty
one, and `--queue-indexes` counts the entries of the two queue indexes, which every database of
`mendari-engine/6` holds (its layout revision 0) and which hold the decisions that wait and no
other. With `--waiting` or `--queue-indexes` each row says how many decisions wait and how many
entries each index holds (`queue`), read in the database after it, and the measurement fails
when as many more do not wait as were answered, or an index does not hold every one. Reported
only: a baseline is of automated decisions on a new database.

`--sqlite` measures a SQLite file too, at 0 ms: there is no distance to add, and no round trip or
lock the counter can read, so its rows hold rates, latencies, the ledger and the keys' cost. Give
`--database-url ''` for it alone.

Synthetic data only: the demo agent's own example message. Needs Postgres (never another
project's: `docker ps` first) and, for the pooler rows, PgBouncer; CLAUDE.md has both commands.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import math
import multiprocessing
import os
import platform
import re
import secrets
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from multiprocessing.connection import Connection
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # tests.support: the counter and the proxy the tests use too

import psycopg  # noqa: E402
from tests.support import round_trips  # noqa: E402
from tests.support.delay_proxy import Proxy, proxy  # noqa: E402
from tests.support.metered import USAGE, ledger_counts  # noqa: E402
from tests.support.queue_layout import AGENT as AGENT_INDEX  # noqa: E402
from tests.support.queue_layout import OWNER as OWNER_INDEX  # noqa: E402
from tests.support.queue_layout import settle  # noqa: E402
from tests.support.round_trips import SessionTrips  # noqa: E402

from mendari.server.capacity import cds_slots  # noqa: E402
from mendari.settings import DEFAULT_MAX_DECISIONS  # noqa: E402

if TYPE_CHECKING:
    from mendari.core.audit import AuditStore
    from mendari.core.phi import PhiPolicy

FORMAT = "mendari-bench-chain/1"
AGENT = "mendari/portal-message-agent"
DECIDE = f"/api/agents/{AGENT}/decide"
EXAMPLES = ROOT / "agents" / "portal-message-agent" / "data" / "examples.jsonl"
ROUTINE = "ex-01"  # a routine refill: automated when a live agent service answers
URGENT = "ex-09"  # chest pressure: the demo's rule for symptoms has it wait for a person
DELAYS_MS = (0.0, 1.0, 5.0)
CALLERS = (1, 8)
PROCESSES = (1, 2)
# The one-machine install's shape (deploy/site/docker-compose.yml, its defaults): one process,
# the database 0 ms away, and as many callers as its decide calls run at once: the work at once
# (MENDARI_MAX_DECISIONS) less the slots CDS Hooks keep (`server/capacity.py`), 28; the 29th is
# refused at once. Reported only.
INSTALL_CALLERS = DEFAULT_MAX_DECISIONS - cds_slots(DEFAULT_MAX_DECISIONS)
# Decisions made before any is measured, on each server: its pool's connections, what it reads
# once. Then the decisions counted one by one for their round trips.
WARM, COUNTED = 6, 5
# Where the delay dominates, so that decisions a second are steady enough to hold to a baseline.
CHECKED_DELAYS_MS = (1.0, 5.0)
# How far below the baseline each figure there may fall is its own tolerance, taken from the
# spread of its runs (`figure_tolerance`): a baseline is this many runs at least.
BASELINE_RUNS = 5
# However steady a figure's runs were, it is allowed this much.
MIN_TOLERANCE = 0.05
# A figure whose runs spread wider than this about their median is not steady: reported only.
STEADY_SPREAD = 0.15
# Figures reported only however steady one measurement's runs were, as (delay in ms, callers):
# one caller at 1 ms waits on its own work as long as on the delay, so it follows the machine's
# load. Main's measurements of it spread 22% and 24%; stage 1's 18% to 22% at loads of 6 to 17,
# 7% at 4.7 to 6.2, and 3% to 17% at 5.1 to 9.4 (ADR-0033's re-check, RC-18).
REPORTED_ONLY = frozenset({(1.0, 1)})
# A measurement of fewer runs is no baseline; held to as one all the same, it allows this much.
TOLERANCE = 0.15
# How many runs `--check` measures, unless `--runs` says: their medians are held to the baseline.
CHECK_RUNS = 3
# A round trip this many times the baseline's on the same path says the machine is busier.
SLOWER_PATH = 1.25
# How many of a keyed setting's requests are sent again, unless `--replays` says.
REPLAYS = 20
SQLITE = "sqlite"  # the target that is a file: no server, no distance
# What the counter around Postgres reads: no figure of a SQLite row.
POSTGRES_FIGURES = (
    "lock_held_ms",
    "lock_wait_ms",
    "pool_wait_ms",
    "lock_share",
    "round_trips_per_decision",
)
# A rate nobody reaches: the limiter still takes from its bucket for every decision.
RATE_LIMITS = "on,decide=6000000/min:100000"
LOG_ORIGIN = "bench.example.org/mendari/log"  # the log's name, where `--log-batch-ms` runs it
SETTINGS_CLEARED = ("MENDARI_", "DATABASE_", "POSTGRES_", "VERCEL", "AI_GATEWAY", "LLM_", "AGENT_")


# -- a server process, counted from inside ---------------------------------------------------


class _Taken:
    """What a server's sessions cost since it was last asked (`take`)."""

    def __init__(self, counter: round_trips.RoundTrips) -> None:
        self.counter = counter
        self._guard = threading.Lock()
        self._clear()
        counter.listen(self._session)

    def _clear(self) -> None:
        self._round_trips = self.counter.round_trips
        self._connections = self.counter.connections
        self.sessions = 0
        self.queued: list[float] = []
        self.statements: list[int] = []
        self.held: list[float] = []
        self.lock_wait: list[float] = []

    def _session(self, session: SessionTrips) -> None:
        with self._guard:
            self.sessions += 1
            self.queued.append(session.queued_s)
            if session.exclusive and session.entered:
                self.statements.append(session.statements)
                self.held.append(session.held_s)
                self.lock_wait.append(session.lock_wait_s)

    def take(self) -> dict[str, Any]:
        with self._guard:
            taken = {
                "round_trips": self.counter.round_trips - self._round_trips,
                "connections": self.counter.connections - self._connections,
                "sessions": self.sessions,
                "queued": self.queued,
                "statements": self.statements,
                "held": self.held,
                "lock_wait": self.lock_wait,
                "backends": self.counter.backends(),  # as they are now, not since
            }
            self._clear()
        return taken

    def answer(self, control: Connection) -> None:
        while True:
            try:
                control.recv()
            except (EOFError, OSError):
                return
            control.send(self.take())


def _own_settings(env: dict[str, str], log: str) -> None:
    """This process's settings are `env` and nothing a shell left behind, and what it prints
    goes to `log`."""
    for name in list(os.environ):
        if name.startswith(SETTINGS_CLEARED):
            del os.environ[name]
    os.environ.update(env)
    out = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    os.dup2(out, 1)
    os.dup2(out, 2)


def _serve(port: int, database: str, env: dict[str, str], control: Connection, log: str) -> None:
    """One server, as `mendari serve` runs it, with the counter in place around its database."""
    _own_settings(env, log)
    taken = _Taken(round_trips.install())
    threading.Thread(target=taken.answer, args=(control,), daemon=True).start()
    from mendari import cli

    raise SystemExit(cli.main(["serve", "--db", database, "--port", str(port)]))


def _agent(port: int, env: dict[str, str], log: str, delay_ms: float = 0.0) -> None:
    """A live agent service for the demo agent: a routine refill, confidently, for any case,
    with symptoms in the one whose message has them (`URGENT`), each call metered
    (`tests/support/metered.py`), and each answered `delay_ms` later (none in the bench: the load
    job's `--late-cure` asks for a slow one)."""
    _own_settings(env, log)
    urgent = json.loads(_message(URGENT))["message"]["body"]
    import uvicorn

    from mendari.agent_kit import Case, create_app, respond

    def handler(case: Case) -> dict[str, Any]:
        symptoms = "yes" if case.input["message"]["body"] == urgent else "no"
        if delay_ms:
            time.sleep(delay_ms / 1000)  # in a thread of the service: its other calls go on
        return respond(
            case,
            {"request": ("refill", 0.96), "urgent_symptoms": (symptoms, 0.98)},
            model="bench-agent",
            service_version="0.1.0",
            actions=[("assign_queue", {"queue": "refill"})],
            outputs={"acknowledgement": "Thank you for your message. We have received it."},
            usage=USAGE,
        )

    app = create_app(handler, service_version="0.1.0")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)


@dataclass
class Server:
    process: multiprocessing.process.BaseProcess
    port: int
    control: Connection

    def take(self) -> dict[str, Any]:
        self.control.send("take")
        taken: dict[str, Any] = self.control.recv()
        return taken


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_until_up(url: str, process: multiprocessing.process.BaseProcess, log: str) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if not process.is_alive():
            break
        try:
            with urllib.request.urlopen(url, timeout=5) as answer:
                if answer.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            time.sleep(0.1)
    tail = Path(log).read_text(encoding="utf-8", errors="replace")[-2000:]
    raise RuntimeError(f"a process did not come up at {url}:\n{tail}")


def _stop(process: multiprocessing.process.BaseProcess) -> None:
    process.terminate()
    process.join(timeout=20)
    if process.is_alive():
        process.kill()
        process.join(timeout=5)


@contextmanager
def _servers(count: int, database: str, env: dict[str, str], logs: Path) -> Iterator[list[Server]]:
    context = multiprocessing.get_context("spawn")
    servers: list[Server] = []
    try:
        for _ in range(count):
            port, log = _free_port(), str(logs / f"server-{uuid.uuid4().hex[:8]}.log")
            ours, theirs = context.Pipe()
            process = context.Process(target=_serve, args=(port, database, env, theirs, log))
            process.start()
            theirs.close()
            servers.append(Server(process, port, ours))
            # One at a time: the first makes the schema, under the lock the others would wait for.
            _wait_until_up(f"http://127.0.0.1:{port}/api/health", process, log)
        yield servers
    finally:
        for server in servers:
            _stop(server.process)
            server.control.close()


@contextmanager
def _agent_service(logs: Path, delay_ms: float = 0.0) -> Iterator[dict[str, str]]:
    """The live agent service, each answer `delay_ms` late, and the settings that point a server
    at it."""
    port, token, log = _free_port(), secrets.token_urlsafe(24), str(logs / "agent.log")
    context = multiprocessing.get_context("spawn")
    process = context.Process(target=_agent, args=(port, {"AGENT_TOKEN": token}, log, delay_ms))
    process.start()
    try:
        _wait_until_up(f"http://127.0.0.1:{port}/health", process, log)
        yield {
            "MENDARI_AGENT_URL": f"http://127.0.0.1:{port}/decide",
            "MENDARI_AGENT_TOKEN": token,
        }
    finally:
        _stop(process)


# -- the database: one for each setting, straight or through the delay ------------------------


def _with_database(url: str, name: str, *, host: str | None = None, port: int | None = None) -> str:
    """`url` for database `name`, at another host and port when given, never over TLS (the
    proxy reads the first byte of each turn) and with no startup option (no pooler keeps one)."""
    parts = urlsplit(url)
    login = parts.netloc.rpartition("@")[0]
    where = f"{host or parts.hostname}:{port or parts.port or 5432}"
    return f"{parts.scheme}://{login + '@' if login else ''}{where}/{name}?sslmode=disable"


@contextmanager
def _database(admin_url: str, template: str | None = None) -> Iterator[str]:
    """A new database, or a copy of `template`."""
    name = f"bench_{uuid.uuid4().hex[:12]}"
    copied = f' TEMPLATE "{template}"' if template else ""
    with psycopg.connect(admin_url, autocommit=True) as connection:
        connection.execute(f'CREATE DATABASE "{name}"{copied}')
    try:
        yield name
    finally:
        with psycopg.connect(admin_url, autocommit=True) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _round_trip_ms(url: str, delay_ms: float) -> float:
    """What one round trip really takes on this path: the median of many."""
    count = 300 if delay_ms < 5 else 120
    with psycopg.connect(url, autocommit=True) as connection:
        for _ in range(20):
            connection.execute("SELECT 1")
        took = []
        for _ in range(count):
            started = time.perf_counter()
            connection.execute("SELECT 1")
            took.append(time.perf_counter() - started)
    return statistics.median(took) * 1000


# -- callers ----------------------------------------------------------------------------------


def _message(name: str) -> bytes:
    lines = EXAMPLES.read_text(encoding="utf-8").splitlines()
    found = next(case for case in map(json.loads, lines) if case["id"] == name)
    return json.dumps(found["input"]).encode()


def _routine_message() -> bytes:
    return _message(ROUTINE)


@dataclass(frozen=True)
class Reply:
    """One answer, whatever its status. `resent`: the server had closed the idle connection, and
    the same request went once more on a new one."""

    status: int
    headers: http.client.HTTPMessage
    body: bytes
    took: float
    resent: bool

    @property
    def replayed(self) -> bool:
        return self.headers.get("Idempotent-Replayed") == "true"


class Caller:
    """One caller: a connection kept open to one server, deciding one case at a time. Every
    caller's decisions answered are counted (`Caller.decided`), for the usage ledger's check."""

    decided = 0
    _counting = threading.Lock()
    outcome = "AUTO"

    def __init__(self, port: int, key: str, body: bytes) -> None:
        self.connection = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
        self.headers = {"authorization": f"Bearer {key}", "content-type": "application/json"}
        self.body = body

    def send(self, **more: str) -> Reply:
        headers, resent = {**self.headers, **more}, False
        started = time.perf_counter()
        try:
            self.connection.request("POST", DECIDE, body=self.body, headers=headers)
            answer = self.connection.getresponse()
        except (ConnectionError, http.client.RemoteDisconnected):
            # The server closed a connection it had kept open and idle: once more, on a new one.
            resent = True
            self.connection.close()
            self.connection.request("POST", DECIDE, body=self.body, headers=headers)
            answer = self.connection.getresponse()
        read = answer.read()
        took = time.perf_counter() - started
        return Reply(answer.status, answer.headers, read, took, resent)

    @classmethod
    def automated(cls, reply: Reply) -> dict[str, Any]:
        """The decision a reply carries, which must be of this caller's `outcome`: an
        automated one, but a `WaitingCaller`'s."""
        if reply.status != 200:
            raise RuntimeError(f"a decision was refused ({reply.status}): {reply.body[:300]!r}")
        decided: dict[str, Any] = json.loads(reply.body)
        if decided["outcome"] != cls.outcome:
            raise RuntimeError(f"a decision was not {cls.outcome}: {decided.get('reasons')}")
        return decided

    @staticmethod
    def count() -> None:
        with Caller._counting:
            Caller.decided += 1

    def decide(self) -> float:
        reply = self.send()
        self.automated(reply)
        self.count()
        return reply.took

    def close(self) -> None:
        self.connection.close()


class WaitingCaller(Caller):
    """A caller whose every decision waits for a person."""

    outcome = "HUMAN_REVIEW"


class KeyedCaller(Caller):
    """A caller that gives each decision a key of its own, and writes in `sent` the key with the
    decision it was answered with, so that a sample can be sent again (`replay`)."""

    def __init__(self, port: int, key: str, body: bytes, sent: list[tuple[str, str]]) -> None:
        super().__init__(port, key, body)
        self.sent = sent

    def decide(self) -> float:
        name = str(uuid.uuid4())
        reply = self.send(**{"Idempotency-Key": name})
        decided = self.automated(reply)
        if reply.replayed and not reply.resent:
            raise RuntimeError("a key never sent before was answered as a replay")
        self.count()
        self.sent.append((name, decided["id"]))
        return reply.took

    def replay(self, name: str, decision_id: str) -> float:
        """The request of `name` once more: answered as a replay, with the same decision."""
        reply = self.send(**{"Idempotency-Key": name})
        if self.automated(reply)["id"] != decision_id or not reply.replayed:
            raise RuntimeError("a request sent again was not answered as its first was")
        return reply.took


def _load(
    servers: Sequence[Server],
    callers: int,
    seconds: float,
    caller_of: Callable[[int], Caller],
) -> dict[str, Any]:
    """`callers` callers deciding for `seconds`, spread over the servers (`caller_of`: one on a
    server's port): what they saw, and what the servers' sessions cost meanwhile."""
    made = [caller_of(servers[n % len(servers)].port) for n in range(callers)]
    try:
        # The clock starts for every caller at once, when each has decided twice (its
        # connection, its server's pool) and the servers have forgotten what that cost.
        def forget() -> None:
            for each in servers:
                each.take()

        barrier = threading.Barrier(callers + 1, action=forget)
        latencies: list[list[float]] = [[] for _ in made]
        failed: list[BaseException] = []
        ends = [0.0] * callers

        def run(index: int) -> None:
            try:
                made[index].decide()
                made[index].decide()
                barrier.wait()
                deadline = time.perf_counter() + seconds
                while time.perf_counter() < deadline:
                    latencies[index].append(made[index].decide())
                ends[index] = time.perf_counter()
            except BaseException as error:
                failed.append(error)
                barrier.abort()

        threads = [threading.Thread(target=run, args=(index,)) for index in range(callers)]
        for thread in threads:
            thread.start()
        with suppress(threading.BrokenBarrierError):  # a caller failed first: it says why below
            barrier.wait()
        started = time.perf_counter()
        for thread in threads:
            thread.join()
        if failed:
            raise next(e for e in failed if not isinstance(e, threading.BrokenBarrierError))
        elapsed = max(ends) - started
    finally:
        for caller in made:
            caller.close()
    took = sorted(latency for each in latencies for latency in each)
    taken = [server.take() for server in servers]
    held = sorted(value for each in taken for value in each["held"])
    # The chain's lock is held by one session at a time: its holds summed, over the time
    # measured, are the share of each second it was held.
    lock_share = round(sum(held) / elapsed, 3) if elapsed > 0 else 0.0
    lock_wait = sorted(value for each in taken for value in each["lock_wait"])
    queued = sorted(value for each in taken for value in each["queued"])
    return {
        "decisions": len(took),
        "decisions_per_s": round(len(took) / elapsed, 2),
        "p50_ms": _ms(_percentile(took, 0.50)),
        "p95_ms": _ms(_percentile(took, 0.95)),
        "lock_held_ms": _spread_ms(held),
        "lock_wait_ms": _spread_ms(lock_wait),
        "pool_wait_ms": _spread_ms(queued),
        "lock_share": lock_share,
        "round_trips_per_decision": round(
            sum(each["round_trips"] for each in taken) / max(1, len(took)), 2
        ),
    }


def callers_of(processes: int, delay_ms: float) -> tuple[int, ...]:
    """The numbers of callers a setting measures: 1 and 8 on one process, 8 on two, and on one
    process with no delay the one-machine install's shape as well (`INSTALL_CALLERS`)."""
    if processes > 1:
        return CALLERS[-1:]
    return CALLERS + (() if delay_ms else (INSTALL_CALLERS,))


def _percentile(ordered: Sequence[float], part: float) -> float:
    return ordered[min(len(ordered) - 1, int(part * len(ordered)))] if ordered else 0.0


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 3)


def _spread_ms(ordered: Sequence[float]) -> dict[str, float]:
    return {"p50": _ms(_percentile(ordered, 0.50)), "p95": _ms(_percentile(ordered, 0.95))}


def _one_decision(server: Server, caller: Caller, wire: Proxy | None) -> dict[str, int]:
    """One decision alone, counted in the server and, through a proxy, on the wire."""
    server.take()
    if wire is not None:
        wire.reset()
    caller.decide()
    taken = server.take()
    counted = {
        "decision": taken["round_trips"],
        "sessions": taken["sessions"],
        "under_lock": sum(taken["statements"]),
    }
    if wire is not None:
        counted["wire"] = wire.counts().round_trips
    return counted


# -- one setting, and all of them ------------------------------------------------------------


@dataclass
class Setting:
    """One target at one delay: a database of its own, and how it is reached."""

    target: str
    delay_ms: float
    database: str  # as the servers reach it, through the delay and the pooler
    straight: str  # Postgres itself, or the file
    policy: PhiPolicy
    key: str
    wire: Proxy | None = None
    round_trip_ms: float | None = None
    body: bytes = field(default_factory=_routine_message)
    calls: int = 0  # what the usage ledger held when it was last read (`metered`)
    indexed: bool = False
    waiting: bool = False
    pending: int = 0  # the decisions that waited when they were last counted (`queue`)

    @property
    def counted(self) -> bool:
        """Whether the counter in the servers (`_Taken`) reads this backend: Postgres."""
        return self.target != SQLITE

    def store(self, database: str) -> AuditStore:
        from mendari.core.audit import AuditStore

        return AuditStore(database, phi=self.policy)

    def metered(self) -> int:
        """The calls the usage ledger gained since it was last read, which must be one, priced,
        for each decision answered meanwhile (`Caller.decided`, counted from 0 again)."""
        with self.store(self.straight) as store:
            calls, priced = ledger_counts(store.usage_ledger())
        if priced != calls or calls - self.calls != Caller.decided:
            raise RuntimeError(
                f"the usage ledger holds {calls} calls, {priced} of them priced, after "
                f"{self.calls}, for {Caller.decided} decisions: a decision's usage was "
                "not written, or not priced"
            )
        gained, self.calls, Caller.decided = calls - self.calls, calls, 0
        return gained

    def waits(self) -> int:
        """How many decisions wait for a person."""
        with psycopg.connect(self.straight) as connection:
            held = connection.execute(
                "SELECT COUNT(*) FROM decisions WHERE review_status = 'pending'"
            ).fetchone()
        assert held is not None
        return int(held[0])

    def queue(self, answered: int) -> dict[str, int]:
        """How many decisions wait for a person, which must be `answered` more than when last
        counted (none more where they are automated), and how many entries each queue index
        holds, which must be all of them."""
        found = {"pending": self.waits()}
        if self.indexed:
            with psycopg.connect(self.straight) as connection:
                connection.execute("CREATE EXTENSION pgstattuple")
                for name in (OWNER_INDEX, AGENT_INDEX):
                    row = connection.execute(
                        "SELECT tuple_count FROM pgstattuple(%s::regclass)", (name,)
                    ).fetchone()
                    assert row is not None
                    found[name] = int(row[0])
                connection.rollback()  # the extension is no part of the catalog a server opens
        gained, self.pending = found["pending"] - self.pending, found["pending"]
        if gained != (answered if self.waiting else 0):
            raise RuntimeError(f"{gained} more decisions wait after {answered} were answered")
        if len(set(found.values())) != 1:
            raise RuntimeError(f"a queue index does not hold every waiting decision: {found}")
        return found

    def load(
        self, servers: Sequence[Server], processes: int, seconds: float, caller_of: Any
    ) -> dict[str, Any]:
        """Each number of callers this setting measures (`callers_of`), one after another."""
        measured = {}
        numbers = callers_of(processes, self.delay_ms) if self.counted else CALLERS
        for callers in numbers if processes == 1 else numbers[-1:]:
            got = _load(servers, callers, seconds, caller_of)
            if not self.counted:
                got = {name: got[name] for name in got if name not in POSTGRES_FIGURES}
            measured[str(callers)] = got
        return measured


@contextmanager
def _setting(
    target: str,
    upstream: str,
    admin_url: str,
    delay_ms: float,
    env: dict[str, str],
    logs: Path,
    *,
    indexed: bool = False,
    waiting: bool = False,
    template: str | None = None,
) -> Iterator[Setting]:
    """A database for one setting, dropped after, with a service key made in it; its two queue
    indexes counted when `indexed` (every database of `mendari-engine/6` holds them), the message
    of a decision that waits when `waiting`, and what `template` holds when one is named."""
    from mendari.core.phi import PhiPolicy

    policy = PhiPolicy(
        mode="encrypt",
        key=base64.b64decode(env["MENDARI_PHI_KEY"]),
        hash_key=base64.b64decode(env["MENDARI_INPUT_HASH_KEY"]),
    )
    with ExitStack() as stack:
        wire: Proxy | None = None
        if target == SQLITE:
            database = straight = str(logs / f"bench-{uuid.uuid4().hex[:12]}.db")
        else:
            parts = urlsplit(upstream)
            name = stack.enter_context(_database(admin_url, template))
            database, straight = _with_database(upstream, name), _with_database(admin_url, name)
            if delay_ms:
                address = (parts.hostname or "127.0.0.1", parts.port or 5432)
                wire = stack.enter_context(proxy(address, delay_ms / 1000, process=True))
                database = _with_database(upstream, name, host="127.0.0.1", port=wire.port)
        made = Setting(
            target, delay_ms, database, straight, policy, key="", wire=wire,
            body=_message(URGENT if waiting else ROUTINE), indexed=indexed, waiting=waiting,
        )  # fmt: skip
        with made.store(straight) as store:
            made.key = store.create_api_key(
                name="bench", role="service", org="default", created_by="bench_chain"
            )["key"]
        if template:
            settle(straight)
            made.pending = made.waits()
        if made.counted:
            made.round_trip_ms = round(_round_trip_ms(database, delay_ms), 3)
        yield made


def _warm(servers: Sequence[Server], caller_of: Callable[[int], Caller]) -> None:
    for server in servers:
        warm = caller_of(server.port)
        for _ in range(WARM):
            warm.decide()
        warm.close()


def _counted(
    server: Server, caller_of: Callable[[int], Caller], wire: Proxy | None
) -> dict[str, int]:
    """One decision's round trips and statements under the lock: the least of a few."""
    one = caller_of(server.port)
    counted = [_one_decision(server, one, wire) for _ in range(COUNTED)]
    one.close()
    return min(counted, key=lambda each: each["decision"])


def _measure(
    target: str,
    upstream: str,
    admin_url: str,
    delay_ms: float,
    env: dict[str, str],
    seconds: float,
    logs: Path,
    *,
    indexed: bool = False,
    waiting: bool = False,
    template: str | None = None,
) -> list[dict[str, Any]]:
    """The rows of one target at one delay: one process with 1 and 8 callers, then two."""
    rows = []
    layout: dict[str, Any] = {"indexed": indexed, "waiting": waiting, "template": template}
    with _setting(target, upstream, admin_url, delay_ms, env, logs, **layout) as setting:
        wire = setting.wire

        def caller_of(port: int) -> Caller:
            return (WaitingCaller if waiting else Caller)(port, setting.key, setting.body)

        for processes in PROCESSES:
            Caller.decided = 0
            with _servers(processes, setting.database, env, logs) as servers:
                row: dict[str, Any] = {
                    "target": target,
                    "delay_ms": delay_ms,
                    "processes": processes,
                    "round_trip_ms": setting.round_trip_ms,
                    "callers": {},
                }
                _warm(servers, caller_of)
                if processes == 1 and setting.counted:
                    row["round_trips"] = _counted(servers[0], caller_of, wire)
                if wire is not None:
                    wire.reset()  # what it adds, over this row's callers alone
                row["callers"] = setting.load(servers, processes, seconds, caller_of)
                if wire is not None:
                    added = wire.counts().added
                    row["added_ms"] = {"mean": _ms(added.mean), "p95": _ms(added.p95)}
            # Every call of the setting's decisions is in the usage ledger, priced: one call a
            # decision answered (the warm-up's, the counted ones and the load's).
            row["metered"] = setting.metered()
            if setting.counted and (indexed or waiting):
                row["queue"] = setting.queue(row["metered"])
            rows.append(row)
            _show(row)
    return rows


# -- the same with a key on every decision ------------------------------------------------------


def _key_storage(setting: Setting) -> dict[str, Any]:
    """The engine's key rows as they are stored: how many, a row's own bytes (their mean) and
    the bytes of both tables with their indexes, dead rows and free space included (None where
    this SQLite was built without `dbstat`)."""
    from mendari.core.idempotency import ENGINE_TABLES, KEY_COLUMNS

    keys, parts = ENGINE_TABLES
    with setting.store(setting.straight) as store, store._db.snapshot() as db:
        if setting.counted:
            row_bytes = f"SELECT AVG(pg_column_size(k.*)) AS n FROM {keys} k"
            whole = (
                f"SELECT pg_total_relation_size('{keys}') + pg_total_relation_size('{parts}') AS n"
            )
        else:
            each = " + ".join(f"COALESCE(LENGTH(CAST({c} AS BLOB)), 0)" for c in KEY_COLUMNS)
            row_bytes = f"SELECT AVG({each}) AS n FROM {keys}"
            whole = (
                "SELECT SUM(pgsize) AS n FROM dbstat WHERE name IN (SELECT name FROM "
                f"sqlite_master WHERE tbl_name IN ('{keys}', '{parts}'))"
            )
            built = "SELECT sqlite_compileoption_used('ENABLE_DBSTAT_VTAB') AS n"
            if not db.one(built)["n"]:
                whole = "SELECT NULL AS n"
        stored = db.one(whole)["n"]
        return {
            "rows": sum(int(db.one(f"SELECT COUNT(*) AS n FROM {t}")["n"]) for t in (keys, parts)),
            "row_bytes": float(db.one(row_bytes)["n"] or 0),
            "bytes": None if stored is None else int(stored),
        }


def _by_hand(setting: Setting, statements: Sequence[str]) -> None:
    """Statements on this setting's own disposable database, beside the product."""
    if setting.counted:
        with psycopg.connect(setting.straight) as connection:
            for statement in statements:
                connection.execute(statement)
        return
    file = sqlite3.connect(setting.straight, timeout=30)
    try:
        with file:
            for statement in statements:
                file.execute(statement)
    finally:
        file.close()


def _purge_one_batch(setting: Setting) -> dict[str, Any]:
    """How long the retention job's one batch takes over the servers' own path: the setting's
    keys, all past their day, and copies of one of them up to a whole batch. Then none is
    left for the next measurement."""
    from mendari.core.idempotency import ENGINE_TABLES, KEY_COLUMNS, PURGE_BATCH, IdempotencyKeys

    table = ENGINE_TABLES[0]
    copied = ", ".join(
        "k.key_hash || '-' || n.i" if c == "key_hash" else f"k.{c}" for c in KEY_COLUMNS
    )
    with setting.store(setting.database) as store:
        keys = IdempotencyKeys(store._db)
        if keys.purge():  # none is past its day; the pool has its connection now
            raise RuntimeError("a key of this run was already past its day")
        _by_hand(
            setting,
            [
                f"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < "
                f"{PURGE_BATCH}) INSERT INTO {table} ({', '.join(KEY_COLUMNS)}) SELECT {copied} "
                f"FROM (SELECT * FROM {table} LIMIT 1) k CROSS JOIN n",
                f"UPDATE {table} SET expires_at = 0",
            ],
        )
        started = time.perf_counter()
        gone = keys.purge(batch=PURGE_BATCH)
        took = time.perf_counter() - started
    if gone != PURGE_BATCH:
        raise RuntimeError(f"a whole batch of {PURGE_BATCH} keys was not purged: {gone}")
    _by_hand(setting, [f"TRUNCATE {table}" if setting.counted else f"DELETE FROM {table}"])
    return {"rows": gone, "ms": _ms(took)}


def _replayed(
    setting: Setting, server: Server, sent: Sequence[tuple[str, str]], replays: int
) -> dict[str, Any]:
    """A sample of the requests already answered (`sent`), spread over them all, each sent once
    more: what each took and cost, and no call of a provider (the usage ledger gains none).
    Where fewer than `replays` were answered, the sample is all of them."""
    count = min(replays, len(sent))
    sample = [sent[n * len(sent) // count] for n in range(count)]
    caller, took, trips = KeyedCaller(server.port, setting.key, setting.body, []), [], []
    for name, decision_id in sample:
        server.take()
        took.append(caller.replay(name, decision_id))
        cost = server.take()
        trips.append(
            {
                "decision": cost["round_trips"],
                "sessions": cost["sessions"],
                "under_lock": sum(cost["statements"]),
            }
        )
    caller.close()
    took.sort()
    got: dict[str, Any] = {
        "replays": len(sample),
        "p50_ms": _ms(_percentile(took, 0.50)),
        "p95_ms": _ms(_percentile(took, 0.95)),
        # `metered` raises unless the ledger gained one call a decision answered: none was.
        "provider_calls": setting.metered(),
    }
    if setting.counted:
        got["round_trips"] = min(trips, key=lambda each: each["decision"])
    return got


def _measure_keyed(
    rows: Sequence[dict[str, Any]],
    target: str,
    upstream: str,
    admin_url: str,
    delay_ms: float,
    env: dict[str, str],
    seconds: float,
    logs: Path,
    replays: int,
    *,
    indexed: bool = False,
) -> None:
    """`rows` (`_measure`'s, of the same target and delay), each given its `keyed` figures: the
    same callers on a database of their own, a fresh key on every decision."""
    with _setting(target, upstream, admin_url, delay_ms, env, logs, indexed=indexed) as setting:
        for row in rows:
            processes = row["processes"]
            sent: list[tuple[str, str]] = []

            def caller_of(port: int, sent: list[tuple[str, str]] = sent) -> KeyedCaller:
                return KeyedCaller(port, setting.key, setting.body, sent)

            Caller.decided = 0
            before = _key_storage(setting)
            keyed: dict[str, Any] = {}
            with _servers(processes, setting.database, env, logs) as servers:
                _warm(servers, caller_of)
                if processes == 1 and setting.counted:
                    keyed["round_trips"] = _counted(servers[0], caller_of, setting.wire)
                keyed["callers"] = setting.load(servers, processes, seconds, caller_of)
                keyed["metered"] = setting.metered()
                if replays:
                    keyed["replay"] = _replayed(setting, servers[0], sent, replays)
            after = _key_storage(setting)
            added = None if after["bytes"] is None else after["bytes"] - before["bytes"]
            keyed["storage"] = {
                "requests": len(sent),
                "rows_per_request": round((after["rows"] - before["rows"]) / len(sent), 3),
                "row_bytes": round(after["row_bytes"], 1),
                "bytes_per_request": None if added is None else round(added / len(sent), 1),
            }
            keyed["purge"] = _purge_one_batch(setting)
            row["keyed"] = keyed
            _show_keyed(row)


def _machine() -> dict[str, Any]:
    """What measured: the machine, and the code, as the commit checked out and whether the
    tree's tracked files differ from it (`dirty`: then the commit is not what was measured)."""

    def git(*arguments: str) -> str:
        return subprocess.run(
            ["git", *arguments], cwd=ROOT, capture_output=True, text=True
        ).stdout.strip()

    return {
        "system": f"{platform.system()} {platform.release()} {platform.machine()}",
        "cpus": os.cpu_count(),
        "python": platform.python_version(),
        "psycopg": psycopg.__version__,
        "commit": git("rev-parse", "--short", "HEAD"),
        "dirty": bool(git("status", "--porcelain", "--untracked-files=no")),
    }


def server_settings(log_batch_ms: int | None = None) -> dict[str, str]:
    """What every server measured is given, beside its agent service: sign-in, PHI mode
    `encrypt` with keys of its own, and rate limits nobody reaches. Nothing of the work it runs
    at once (`MENDARI_MAX_DECISIONS`, `MENDARI_THREADS`, `MENDARI_MAX_DECISIONS_PER_ORG`,
    `MENDARI_DECISIONS_AT_WORK`): those stay the install's defaults, which `INSTALL_CALLERS`
    follows. With `log_batch_ms`, the log's key, its name and its batch: every server runs the
    integrator (ADR-0039)."""
    settings = {
        "MENDARI_OIDC_ISSUER": "https://idp.example.org",
        "MENDARI_OIDC_CLIENT_ID": "mendari",
        "MENDARI_PHI_MODE": "encrypt",
        "MENDARI_PHI_KEY": base64.b64encode(os.urandom(32)).decode(),
        "MENDARI_INPUT_HASH_KEY": base64.b64encode(os.urandom(32)).decode(),
        "MENDARI_RATE_LIMITS": RATE_LIMITS,
    }
    if log_batch_ms is not None:
        settings |= {
            "MENDARI_LOG_KEY": base64.b64encode(os.urandom(32)).decode(),
            "MENDARI_LOG_ORIGIN": LOG_ORIGIN,
            "MENDARI_LOG_BATCH_MS": str(log_batch_ms),
        }
    return settings


def measure(args: argparse.Namespace) -> dict[str, Any]:
    """Every setting, `args.runs` times: each figure the median over the runs."""
    targets = {"direct": args.database_url} if args.database_url else {}
    if args.database_url and args.pooler_url:
        targets["pooler"] = args.pooler_url
    if args.sqlite:
        targets[SQLITE] = ""
    if args.log_batch_ms is not None:  # each database's log is named as it is made, here
        os.environ["MENDARI_LOG_ORIGIN"] = LOG_ORIGIN
    runs: list[list[dict[str, Any]]] = []
    load: list[list[float]] = []  # the machine's one-minute load as each run began and ended
    with tempfile.TemporaryDirectory(prefix="mendari-bench-") as folder, ExitStack() as stack:
        logs = Path(folder)
        env = {**server_settings(args.log_batch_ms), **stack.enter_context(_agent_service(logs))}
        for run in range(args.runs):
            if args.runs > 1:
                print(f"-- run {run + 1} of {args.runs}")
            _show(None)
            rows = []
            began = os.getloadavg()[0]
            for target, upstream in targets.items():
                for delay_ms in args.delays if target != SQLITE else (0.0,):
                    where = (target, upstream, args.database_url, delay_ms, env, args.seconds, logs)
                    measured = _measure(
                        *where,
                        indexed=args.queue_indexes,
                        waiting=args.waiting,
                        template=args.template if target != SQLITE else None,
                    )
                    if args.keyed:
                        _measure_keyed(measured, *where, args.replays, indexed=args.queue_indexes)
                    rows += measured
            runs.append(rows)
            load.append([round(began, 1), round(os.getloadavg()[0], 1)])
    result = {
        "format": FORMAT,
        "taken": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "machine": _machine(),
        "load": load,
        "runs": len(runs),
        "seconds": args.seconds,
        "log_batch_ms": args.log_batch_ms,  # None: no integrator ran
        "queue_indexes": args.queue_indexes,
        "waiting": args.waiting,
        "template": args.template,
        "tolerance": TOLERANCE,
        "rows": [_median(list(same)) for same in zip(*runs, strict=True)],
    }
    # Its own tolerances, as a baseline: one given to hold it to another baseline is not one.
    held_by(result, None if args.check else args.tolerance, args.floor)
    return result


def kinds(row: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """A row's figures by what its callers sent, as a line names them: the decisions with no key,
    and, where they were measured (`--keyed`), those with one."""
    return [("", row), *([("keyed, ", row["keyed"])] if "keyed" in row else [])]


def spread(got: dict[str, Any]) -> float | None:
    """How far a figure's runs spread about their median, (max - min) / median; None for one
    measured once."""
    each = got.get("decisions_per_s_runs", [])
    if len(each) < 2 or not got["decisions_per_s"]:
        return None
    return (max(each) - min(each)) / got["decisions_per_s"]


def figure_tolerance(
    result: dict[str, Any], got: dict[str, Any], floor: float = MIN_TOLERANCE
) -> float | None:
    """How far below a baseline (`result`) one of its figures (`got`, under a number of callers,
    at 1 or 5 ms) may fall: the spread of its own runs, rounded up to the next percent and never
    under `floor` (MIN_TOLERANCE, or a runner's own: CI's runners differ from one another more
    than one runner's runs show); a single run falls below the median by at most about half the
    spread, and a check holds a median of runs. None for a figure whose runs spread wider than
    STEADY_SPREAD: it is not steady, and is reported only. Under BASELINE_RUNS runs there is no
    spread to take: the baseline's own tolerance (`TOLERANCE`, or one given) holds every
    figure."""
    if result["runs"] < BASELINE_RUNS:
        return float(result.get("tolerance", TOLERANCE))
    wide = spread(got)
    if wide is None or wide > STEADY_SPREAD:
        return None
    return max(floor, math.ceil(wide * 100 - 1e-9) / 100)


def own_tolerance(
    result: dict[str, Any], delay_ms: float, callers: int, got: dict[str, Any]
) -> float | None:
    """A baseline's own tolerance for one of its figures at 1 or 5 ms (`got`, under `callers`
    callers, the database `delay_ms` away): `figure_tolerance`, or None, reported only, for a
    figure in `REPORTED_ONLY` whatever its runs spread."""
    if (float(delay_ms), int(callers)) in REPORTED_ONLY:
        return None
    return figure_tolerance(result, got, result["floor"])


def held_by(result: dict[str, Any], given: float | None, floor: float | None = None) -> None:
    """Write a measurement's own tolerances, the ones it holds another to as a baseline: the one
    given for every figure (`tolerance`), else each figure's own at 1 and 5 ms (its `tolerance`:
    `own_tolerance`, None where it is reported only), none under `floor` (written as the file's
    `floor`)."""
    result["tolerance"] = TOLERANCE if given is None else given
    result["floor"] = MIN_TOLERANCE if floor is None else floor
    for row in result["rows"]:
        for _, figures in kinds(row):
            for callers, got in figures["callers"].items():
                got.pop("tolerance", None)
                if given is None and float(row["delay_ms"]) in CHECKED_DELAYS_MS:
                    got["tolerance"] = own_tolerance(result, row["delay_ms"], int(callers), got)


def tolerance_of(
    baseline: dict[str, Any], got: dict[str, Any], given: float | None
) -> float | None:
    """What a baseline's figure (`got`, at 1 or 5 ms) holds a measurement to: the tolerance given
    (`--tolerance`), else its own (`held_by`), else the baseline's (one with no tolerance for
    each figure: fewer than BASELINE_RUNS runs, or one tolerance given when it was written).
    None: it is reported only."""
    if given is not None:
        return given
    if "tolerance" in got:
        return None if got["tolerance"] is None else float(got["tolerance"])
    return float(baseline.get("tolerance", TOLERANCE))


def _median(rows: list[Any]) -> Any:
    """Each figure's median over the runs; under each number of callers, decisions a second
    run by run as well (`decisions_per_s_runs`), for their spread."""
    first = rows[0]
    if isinstance(first, dict):
        # A figure every run has: one a later measurement adds (`metered`) is not in an older's.
        kept = [key for key in first if all(key in row for row in rows)]
        merged = {key: _median([row[key] for row in rows]) for key in kept}
        if "decisions_per_s" in first:
            merged["decisions_per_s_runs"] = [row["decisions_per_s"] for row in rows]
        return merged
    if isinstance(first, bool) or not isinstance(first, int | float):
        return first
    middle = statistics.median(rows)
    return int(middle) if all(isinstance(row, int) for row in rows) else round(middle, 3)


def merge(taken: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Measurements taken apart, of the same settings, as one of all their runs: decisions a
    second each figure's median over every run (each measurement's own runs one after another,
    `decisions_per_s_runs`), every other figure the median of the measurements' (a measurement
    of one run is that run; a check's, `CHECK_RUNS` runs, is their medians already)."""
    for each in taken:
        if each.get("format") != FORMAT or each["runs"] < 1:
            raise SystemExit(f"--merge takes {FORMAT} files")
        if [_key(row) for row in each["rows"]] != [_key(row) for row in taken[0]["rows"]]:
            raise SystemExit("--merge takes measurements of the same settings")
    rows = [_median(list(same)) for same in zip(*(t["rows"] for t in taken), strict=True)]
    for row, same in zip(rows, zip(*(t["rows"] for t in taken), strict=True), strict=True):
        for kind, figures in kinds(row):
            for callers, got in figures["callers"].items():
                runs = [dict(kinds(kept))[kind]["callers"][callers] for kept in same]
                every: list[float] = [
                    float(value)
                    for run in runs
                    for value in run.get("decisions_per_s_runs", [run["decisions_per_s"]])
                ]
                got["decisions_per_s_runs"] = every
                got["decisions_per_s"] = round(statistics.median(every), 3)
    return {
        **taken[-1],
        "load": [run for each in taken for run in each["load"]],
        "runs": sum(int(each["runs"]) for each in taken),
        "rows": rows,
    }


# -- the table --------------------------------------------------------------------------------

HEAD = (
    "target  delay  added  round trip  proc  round trips   callers  decisions/s    p50 ms    "
    "p95 ms  lock held p50/p95  lock wait p50/p95  pool wait p50/p95  lock share"
)


def _show(row: dict[str, Any] | None) -> None:
    """A setting's lines in the table (None: the heading). Times are milliseconds: `delay` is
    the nominal delay, `added` what the proxy really added to a round trip (its mean), `round
    trip` what one round trip took on that path; `round trips` is a decision's in all, then the
    statements it runs between the lock and the commit."""
    if row is None:
        print(HEAD)
        return
    added = f"{row['added_ms']['mean']:5.3f}" if row.get("added_ms") else "    -"
    path = "        -" if row["round_trip_ms"] is None else f"{row['round_trip_ms']:7.3f} ms"
    _lines(f"{row['target']:7} {row['delay_ms']:3.0f} ms  {added}  {path:>10}  ", row, row)


def _lines(lead: str, row: dict[str, Any], figures: dict[str, Any]) -> None:
    """The table's lines for one setting's callers (`figures`, a row or its `keyed`)."""
    counted = figures.get("round_trips")
    trips = f"{counted['decision']:3} / {counted['under_lock']:<3}" if counted else " " * 9
    lead = f"{lead}{row['processes']:4}  {trips:11}"
    for callers, got in figures["callers"].items():

        def pair(name: str, got: dict[str, Any] = got) -> str:
            if name not in got:
                return f"{'-':>8} {'':8}"
            return f"{got[name]['p50']:8.2f}/{got[name]['p95']:<8.2f}"

        share = f"{got['lock_share']:.3f}" if "lock_share" in got else "-"
        print(
            f"{lead}   {callers:>7}  {got['decisions_per_s']:11.1f}  {got['p50_ms']:8.1f}  "
            f"{got['p95_ms']:8.1f}  {pair('lock_held_ms')}  {pair('lock_wait_ms')}  "
            f"{pair('pool_wait_ms')}  {share:>10}",
            flush=True,
        )
        lead = " " * len(lead)


def _show_keyed(row: dict[str, Any]) -> None:
    """A setting's lines again with a key on every decision, and what the keys cost."""
    keyed = row["keyed"]
    _lines(f"{'  keyed':7} {row['delay_ms']:3.0f} ms  {'':5}  {'':10}  ", row, keyed)
    stored, purged, replay = keyed["storage"], keyed["purge"], keyed.get("replay")
    size = stored["bytes_per_request"]
    said = (
        f"{stored['rows_per_request']:g} key row(s) a request, {stored['row_bytes']:.0f} bytes a "
        f"row, {'-' if size is None else f'{size:.0f}'} stored a request; a batch of "
        f"{purged['rows']} keys purged in {purged['ms']:.1f} ms"
    )
    if replay:
        said += (
            f"; {replay['replays']} replays, p50 {replay['p50_ms']:.1f} ms, p95 "
            f"{replay['p95_ms']:.1f} ms, {replay['provider_calls']} provider calls"
        )
    print(f"          {said}", flush=True)


def show(result: dict[str, Any]) -> None:
    print(f"\n{result['runs']} run(s) of {result['seconds']:g} s a line; {result['machine']}")
    print(f"the machine's load as each run began and ended: {result['load']}")
    if result["runs"] > 1:
        print("each figure's median over the runs:")
        _show(None)
        for row in result["rows"]:
            _show(row)
            if "keyed" in row:
                _show_keyed(row)
    for row in result["rows"]:
        for kind, figures in kinds(row):
            for callers, got in figures["callers"].items():
                each, wide = got.get("decisions_per_s_runs", []), spread(got)
                if wide is not None:
                    print(
                        f"spread  {row['target']:7} {row['delay_ms']:3.0f} ms  "
                        f"{row['processes']} proc {kind}{callers:>2} callers: {min(each):8.1f} to "
                        f"{max(each):8.1f} decisions/s ({wide:.1%} of the median)"
                    )


def holds(baseline: dict[str, Any], given: float | None) -> list[str]:
    """What a baseline holds a measurement to, figure by figure, and so what it lets pass: each
    figure at 1 and 5 ms held to its tolerance, or reported only."""
    said = []
    for row in baseline["rows"]:
        if float(row["delay_ms"]) not in CHECKED_DELAYS_MS:
            continue
        setting = f"{row['target']}, {row['delay_ms']:g} ms, {row['processes']} proc"
        for kind, figures in kinds(row):
            for callers, got in figures["callers"].items():
                allowed = tolerance_of(baseline, got, given)
                name = f"{setting}, {kind}{callers}"
                if allowed is None:
                    why = (
                        "it follows the machine's load"
                        if (float(row["delay_ms"]), int(callers)) in REPORTED_ONLY
                        else f"its runs spread wider than {STEADY_SPREAD:.0%}: not steady"
                    )
                    said.append(f"{name} caller(s): reported only ({why})")
                else:
                    said.append(f"{name} caller(s): held, a fall of {allowed:.0%} passes")
    return said


# -- holding a measurement to a baseline --------------------------------------------------------


def _key(row: dict[str, Any]) -> tuple[str, float, int]:
    return row["target"], float(row["delay_ms"]), int(row["processes"])


def check(
    baseline: dict[str, Any], measured: dict[str, Any], tolerance: float | None = None
) -> list[str]:
    """What a measurement does worse than the baseline: nothing when it holds. A round-trip
    count that rose; decisions a second that fell by more than the figure's tolerance where the
    delay dominates (`tolerance_of`: its own, or the one given; a figure that is not steady is
    reported only); a setting of the baseline that was not measured; and, whatever the
    baseline, a count the server and the wire disagree on, which is no count."""
    now = {_key(row): row for row in measured["rows"]}
    said = [line for row in measured["rows"] for line in _disagree(row, "", row)]
    for row in baseline["rows"]:
        name = f"{row['target']}, {row['delay_ms']:g} ms, {row['processes']} process(es)"
        found = now.get(_key(row))
        if found is None:
            said.append(f"{name}: in the baseline and not measured")
            continue
        for kind, figures in kinds(row):  # keyed figures only where the baseline holds them
            got = dict(kinds(found)).get(kind)
            if got is None:
                said.append(f"{name}: {kind}in the baseline and not measured")
                continue
            if kind:
                said += _disagree(found, kind, got)
            for figure in ("decision", "under_lock"):
                was = figures.get("round_trips", {}).get(figure)
                is_now = got.get("round_trips", {}).get(figure)
                if was is not None and is_now is not None and is_now > was:
                    said.append(f"{name}: {kind}round trips, {figure}, rose from {was} to {is_now}")
            if float(row["delay_ms"]) not in CHECKED_DELAYS_MS:
                continue
            for callers, held in figures["callers"].items():
                allowed = tolerance_of(baseline, held, tolerance)
                if allowed is None:
                    continue
                was, is_now = held["decisions_per_s"], got["callers"][callers]["decisions_per_s"]
                if is_now < was * (1 - allowed):
                    said.append(
                        f"{name}, {kind}{callers} caller(s): {is_now:.1f} decisions a second, "
                        f"more than {allowed:.0%} below the baseline's {was:.1f}"
                    )
    return said


def _disagree(row: dict[str, Any], kind: str, figures: dict[str, Any]) -> list[str]:
    """A decision's round trips, where the server and the wire counted differently."""
    counted = figures.get("round_trips", {})
    if counted.get("wire", counted.get("decision")) == counted.get("decision"):
        return []
    return [
        f"{row['target']}, {row['delay_ms']:g} ms: {kind}the server counted "
        f"{counted['decision']} round trips for a decision and the wire carried {counted['wire']}"
    ]


def lower(baseline: dict[str, Any], measured: dict[str, Any]) -> list[str]:
    """The round-trip counts a measurement beats: the baseline should be lowered to keep them."""
    now = {_key(row): row for row in measured["rows"]}
    said = []
    for row in baseline["rows"]:
        found = dict(kinds(now.get(_key(row), {})))
        for kind, figures in kinds(row):
            for figure in ("decision", "under_lock"):
                was = figures.get("round_trips", {}).get(figure)
                is_now = found.get(kind, {}).get("round_trips", {}).get(figure)
                if was is not None and is_now is not None and is_now < was:
                    said.append(
                        f"{row['target']}, {row['delay_ms']:g} ms: {kind}round trips, {figure}, "
                        f"fell from {was} to {is_now}: write a new baseline (--json) to keep the "
                        "gain"
                    )
    return said


def busier(baseline: dict[str, Any], measured: dict[str, Any]) -> list[str]:
    """The settings whose own round trip took much longer than the baseline's: there the
    machine or the path is slower than it was, and a shortfall may be its, not the code's."""
    now = {_key(row): row for row in measured["rows"]}
    said = []
    for row in baseline["rows"]:
        got = now.get(_key(row))
        if got is None or row["round_trip_ms"] is None:  # a SQLite file has none
            continue
        if got["round_trip_ms"] > row["round_trip_ms"] * SLOWER_PATH:
            said.append(
                f"{row['target']}, {row['delay_ms']:g} ms, {row['processes']} process(es): a "
                f"round trip took {got['round_trip_ms']:.2f} ms, the baseline's "
                f"{row['round_trip_ms']:.2f} ms: the machine is busier or the path slower"
            )
    return said


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--database-url",
        default=os.environ.get("MENDARI_TEST_DATABASE_URL", ""),
        help="Postgres itself (Mendari's own test server); default MENDARI_TEST_DATABASE_URL",
    )
    parser.add_argument(
        "--pooler-url",
        default=os.environ.get("MENDARI_TEST_POOLER_URL", ""),
        help="PgBouncer in transaction mode in front of it; default MENDARI_TEST_POOLER_URL",
    )
    parser.add_argument("--delays", default=",".join(f"{delay:g}" for delay in DELAYS_MS))
    parser.add_argument("--seconds", type=float, default=8.0, help="each line's measured time")
    parser.add_argument(
        "--runs", type=int, help=f"measure this many times: medians (1; {CHECK_RUNS} to --check)"
    )
    parser.add_argument(
        "--merge", type=Path, nargs="+", help="measure nothing: put these one-run files together"
    )
    parser.add_argument(
        "--log-batch-ms",
        type=int,
        help="run the log's integrator in every server, a batch every N ms (50 to 1,000)",
    )
    parser.add_argument(
        "--keyed",
        action="store_true",
        help="each setting once more with a fresh Idempotency-Key on every decision (`keyed`)",
    )
    parser.add_argument(
        "--replays",
        type=int,
        help=f"with --keyed: how many requests are sent again, timed apart ({REPLAYS}; 0: none)",
    )
    parser.add_argument(
        "--sqlite", action="store_true", help="a SQLite file as well, at 0 ms (its rates alone)"
    )
    parser.add_argument(
        "--queue-indexes",
        action="store_true",
        help="count the entries of each database's two queue indexes (reported only)",
    )
    parser.add_argument(
        "--waiting",
        action="store_true",
        help="every decision waits for a person instead of being automated (reported only)",
    )
    parser.add_argument(
        "--template",
        metavar="NAME",
        help="each setting on a copy of this database of the server's, not on an empty one",
    )
    parser.add_argument("--json", type=Path, help="write the measurement here")
    parser.add_argument("--check", type=Path, help="a baseline (a --json file) to hold it to")
    parser.add_argument("--tolerance", type=float, help="instead of the baseline's own")
    parser.add_argument(
        "--floor",
        type=float,
        help=f"as a baseline: no figure held tighter than this ({MIN_TOLERANCE:g}; a runner's own)",
    )
    args = parser.parse_args(argv)
    if not args.database_url and not args.merge and not args.sqlite:
        parser.error("give --database-url (or MENDARI_TEST_DATABASE_URL), or --sqlite")
    if args.replays is None:
        args.replays = REPLAYS if args.keyed else 0
    if args.replays < 0 or (args.replays and not args.keyed):
        parser.error("--replays is a number of --keyed requests to send again, 0 or more")
    if args.log_batch_ms is not None and not 50 <= args.log_batch_ms <= 1_000:
        parser.error("--log-batch-ms is 50 to 1,000, as MENDARI_LOG_BATCH_MS is")
    if (args.waiting or args.template) and (args.check or args.keyed or args.sqlite):
        parser.error("--waiting and --template are for Postgres, unkeyed and held to no baseline")
    if args.template and not re.fullmatch(r"[a-z0-9_]{1,63}", args.template):
        parser.error("--template names a database: letters, digits and underscores")
    args.delays = [float(delay) for delay in args.delays.split(",")]
    if args.runs is None:  # a check measures as a baseline is taken: the median of a few runs
        args.runs = CHECK_RUNS if args.check else 1
    baseline = json.loads(args.check.read_text(encoding="utf-8")) if args.check else None
    if baseline is not None and baseline.get("format") != FORMAT:
        parser.error(f"{args.check} is not a {FORMAT} file")
    if args.merge:
        result = merge([json.loads(path.read_text(encoding="utf-8")) for path in args.merge])
        held_by(result, None if args.check else args.tolerance, args.floor)
    else:
        # Stopped from outside, it still stops its servers and drops its databases.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        result = measure(args)
    show(result)
    if args.json:
        args.json.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.json}")
    if baseline is None:
        return 0
    for line in lower(baseline, result) + busier(baseline, result):
        print(f"note: {line}")
    for line in holds(baseline, args.tolerance):
        print(f"held: {line}")
    said = check(baseline, result, args.tolerance)
    for line in said:
        print(f"FAIL: {line}")
    if not said:
        print(f"holds to {args.check}")
    return 1 if said else 0


if __name__ == "__main__":
    raise SystemExit(main())
