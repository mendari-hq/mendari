# SPDX-License-Identifier: Apache-2.0
"""Real `mendari serve` processes on one populated store, and what a soak asks of them.

`Service` starts the servers and the synthetic agent service, sends each of the plan's offers
over loopback HTTP, runs the maintenance jobs in processes of their own, injects the plan's six
faults and reads each minute's sample. `Ledger` is the independent witness: what was answered,
in a file of its own, compared with the store once everything has drained.

`FAULTS_ARE` says what each fault really does, and the report repeats it. Two are stand-ins,
since 0.6.0 has neither a key cache nor a key manager to fail. The stalled row is the `load`
job's (`tests/support/load_job.py`), whose bound on a small owner's p99 the score takes: a writer
of the product's own, stopped once its write left. No client of the product can hold that row
while it is stopped (ADR-0038, D3), and a release whose client could would fail here.
"""

from __future__ import annotations

import base64
import http.client
import importlib
import json
import multiprocessing
import os
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from itertools import count as numbers
from pathlib import Path
from typing import Any

from mendari import AuditStore
from mendari.core.log.receipts import receipt_url
from mendari.core.phi import PhiPolicy
from mendari.server.health_routes import LIVE_PATH
from mendari.server.registry_routes import MAX_SITES
from tests.support import bench_data_http as http_bench
from tests.support.bench_data import JSON, ROOT, elapsed, encoded
from tests.support.bench_data_fixture import Scenario, require
from tests.support.bench_mounted_fixture import settings_for
from tests.support.bench_scale_limits import process_peak_bytes, process_rss_bytes
from tests.support.child_env import measured
from tests.support.e7_soak import Observation, Sample
from tests.support.e7_soak_driver import Event, Inbox
from tests.support.e7_soak_plan import NS, Minute, Offer, Plan

sys.path.insert(0, str(ROOT / "scripts"))
chain: Any = importlib.import_module("bench_chain")

HOST = "127.0.0.1"
IDLE_S = 3.0  # below the 5 s after which uvicorn closes a connection kept open
HOLDER = 64  # the owner that sets and lifts holds, with no decision of its own
FAULTS_ARE = {
    "cache_expiry": "every signed-in session replaced and the old ones deleted (no key cache)",
    "manager_outage": "the agent service stopped (no key manager)",
    "dropped_commit_reply": "the answer of one committed decision never read by its caller",
    "stalled_row": "a process writing the hot owner's usage row stopped once its write left",
}
STALL_S = 30.0  # from the kernel's word that the writer stopped
STOPPING_S = 60  # for its start, its imports and its store's open
OUTAGE_S = 10.0
# A session ends after 30 minutes without a request, and after 8 hours. The holder's administrator
# asks only in the bursts, an hour apart, so everyone signs in again well before either.
SIGN_IN_S = 15 * 60
SETTLED_S = 10  # an event older than this and unsigned is backlog
LEASE_MS = 120_000  # a reservation this long past its lease was abandoned
DESCRIPTORS = 64  # what a server may hold open beyond what it held once warm
SERVE = (
    "import os, sys; from mendari import cli; "
    "sys.exit(cli.main(['serve', '--db', os.environ.pop('E7_TARGET'), '--port', sys.argv[1]]))"
)
JOB = "from tests.support.bench_scale_soak import _worker; _worker()"
JOBS = ("retention", "checkpoint", "verification", "rotation")


class Paced:
    """The plan's clock: the monotonic one, or `speed` times as fast in a rehearsal."""

    def __init__(self, speed: int = 1, at: int | None = None) -> None:
        self.speed, self.origin = speed, time.monotonic_ns()
        self.at = self.origin if at is None else at  # what it says now
        self.name = "monotonic" if speed == 1 else f"monotonic x{speed}"

    def now(self) -> int:
        return self.at + (time.monotonic_ns() - self.origin) * self.speed

    def receive(self, inbox: Inbox, until: int, running: int) -> Event | None:
        from queue import Empty

        left = (until - self.now()) / self.speed
        try:
            return inbox.get(timeout=left / NS) if left > 0 else inbox.get_nowait()
        except Empty:
            return None


class Ledger:
    """What the callers were told, kept out of the store and off this process's memory."""

    def __init__(self, path: Path) -> None:
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._guard = threading.Lock()
        self._db.executescript(
            "PRAGMA journal_mode=WAL; PRAGMA synchronous=OFF;"
            "CREATE TABLE decided (key TEXT PRIMARY KEY, id TEXT, owner INTEGER, kind INTEGER);"
            "CREATE TABLE acts (event TEXT, id TEXT);"
            "CREATE TABLE stored (event TEXT, id TEXT);"
        )

    def decided(self, key: str, owner: int, kind: int, found: str | None) -> None:
        with self._guard:
            self._db.execute(
                "INSERT INTO decided VALUES (?, ?, ?, ?) "
                "ON CONFLICT (key) DO UPDATE SET id = excluded.id",
                (key, found, owner, kind),
            )

    def act(self, event: str, subject: str, times: int = 1) -> None:
        with self._guard:
            self._db.executemany("INSERT INTO acts VALUES (?, ?)", [(event, subject)] * times)

    def unanswered(self) -> list[tuple[str, int, int]]:
        with self._guard:
            return self._db.execute(
                "SELECT key, owner, kind FROM decided WHERE id IS NULL ORDER BY key"
            ).fetchall()

    def refused(self, key: str) -> None:
        """Sent again after no answer, and refused: nothing is committed under that key."""
        with self._guard:
            self._db.execute("DELETE FROM decided WHERE key = ? AND id IS NULL", (key,))

    def store(self, rows: Sequence[tuple[str, str]]) -> None:
        with self._guard:
            self._db.executemany("INSERT INTO stored VALUES (?, ?)", rows)

    def compare(self) -> JSON:
        """Both ways. An act with no answer may be in the store, so those are counted apart."""

        def one(statement: str) -> int:
            return int(self._db.execute(statement).fetchone()[0])

        created = "SELECT id FROM stored WHERE event = 'decision.created'"
        told = "SELECT id FROM decided WHERE id IS NOT NULL"
        result: JSON = {
            "decisions": one("SELECT COUNT(*) FROM decided"),
            "unanswered": one("SELECT COUNT(*) FROM decided WHERE id IS NULL"),
            "lost": one(f"SELECT COUNT(*) FROM ({told} EXCEPT {created})"),
            "unexplained": one(f"SELECT COUNT(*) FROM ({created} EXCEPT {told})"),
            "duplicates": one(f"SELECT COUNT(*) - COUNT(DISTINCT id) FROM ({created})")
            + one(f"SELECT COUNT(*) - COUNT(DISTINCT id) FROM ({told})"),
        }
        for event in ("feedback.recorded", "automation.held", "automation.lifted", "input.read"):
            mine = one(f"SELECT COUNT(*) FROM acts WHERE event = '{event}'")
            kept = one(f"SELECT COUNT(*) FROM stored WHERE event = '{event}'")
            result[event] = {"answered": mine, "stored": kept}
        return result

    def close(self) -> None:
        self._db.close()


@dataclass
class _Job:
    name: str
    process: subprocess.Popen[bytes]
    output: Path
    started: int
    dies: bool = False


@dataclass
class _Server:
    port: int
    process: subprocess.Popen[bytes]
    serving: bool = True
    peak: int = 0
    descriptors: int | None = None
    restarts: int = 0


@dataclass
class _Fault:
    name: str
    pending: int = 1
    confirmed: bool = False
    detail: JSON = field(default_factory=dict)


def _stopped(pid: int) -> bool:
    """Whether the kernel says this child stopped itself. One that ended instead never will."""
    found, status = os.waitpid(pid, os.WNOHANG | os.WUNTRACED)
    require(not found or os.WIFSTOPPED(status), "the writer ended")
    return bool(found)


def descriptors(pid: int) -> int | None:
    try:
        return len(os.listdir(f"/proc/{pid}/fd"))
    except OSError:
        return None  # only Linux lists them


class Service:
    """Enter with the worker's own environment clean. One of these per worker process."""

    def __init__(
        self,
        target: str,
        served: str,
        engine: Scenario,
        registry: Scenario,
        folder: Path,
        *,
        processes: int,
        jobs: bool,
        reserve_bytes: int,
    ) -> None:
        self.target, self.served, self.folder = target, served, folder
        self.engine, self.registry, self.jobs = engine, registry, jobs
        self.reserve = reserve_bytes
        self.clock = Paced()
        self.plan: Plan | None = None
        self.servers: list[_Server] = []
        self.ledger = Ledger(folder / "witness.db")
        self.new_key = secrets.token_bytes(32)
        self.phi = PhiPolicy(
            mode="encrypt",
            key=self.new_key,
            hash_key=engine.phi.hash_key,
            read_keys=(engine.phi.key,),
        )
        self.env = self._settings()
        # Whole days back to the fixture's own cut: the first sweep meets its fixed backlog
        # under load, the later ones only what expired since.
        cut: date = engine.now.date()
        self.days = (datetime.now(UTC).date() - cut).days + 30
        self.bodies = (chain._routine_message(), chain._message(chain.URGENT))
        self.people: dict[tuple[int, str], dict[str, str]] = {}
        self.signed_in = 0.0
        self.wal_peak = 0  # the most its write-ahead file held at a sample, on SQLite
        self.recent: dict[int, deque[tuple[str, int, str]]] = defaultdict(lambda: deque(maxlen=50))
        self.unrated: dict[int, deque[str]] = defaultdict(lambda: deque(maxlen=200))
        self.settled: dict[int, list[str]] = defaultdict(list)
        self.sites: Counter[int] = Counter()
        self.holds: deque[str] = deque()
        self.violations: set[str] = set()
        self.running: dict[str, _Job] = {}
        self.ran: dict[str, list[JSON]] = defaultdict(list)
        self.overlapped: Counter[str] = Counter()
        self.faults: list[_Fault] = []
        self.restarted: set[int] = set()
        self.local = threading.local()
        self.guard = threading.RLock()
        self.serial = numbers(1)
        self._agent: Any = None
        self._stack = ExitStack()
        self._drop: set[tuple[int, int]] = set()
        self._asking: set[str] = set()  # decisions on their way, whose caller still waits
        self._unanswering = 0.0
        self._closing = threading.Event()
        self.answers: Counter[str] = Counter()  # by operation and status, and what was not kept

    # -- the processes -------------------------------------------------------------------------

    def _settings(self) -> dict[str, str]:
        values = settings_for(self.engine, self.registry)
        if not self.jobs:
            # No integrator beside the requests: what the regular path costs without it.
            for name in ("MENDARI_LOG_KEY", "MENDARI_REGISTRY_LOG_KEY"):
                values.pop(name, None)
        values.update(
            {
                "MENDARI_PHI_KEY": base64.b64encode(self.new_key).decode(),
                "MENDARI_PHI_READ_KEYS": base64.b64encode(self.engine.phi.key).decode(),
                "MENDARI_OIDC_ISSUER": "https://idp.example.org",
                "MENDARI_OIDC_CLIENT_ID": "mendari",
                "MENDARI_NOTICE_ACKNOWLEDGEMENT": "off",
                "MENDARI_REGISTRY": "on",
                # Quotas on, so that their cost is in the figures, and never reached.
                "MENDARI_RATE_LIMITS": chain.RATE_LIMITS,
                "MENDARI_ORG_DAILY_LIMITS": "decisions=100000000",
                "MENDARI_PRINCIPAL_DAILY_LIMIT": "100000000",
                "MENDARI_CONFIG_DIR": str(self.folder / "config"),
                "MENDARI_CACHE_DIR": str(self.folder / "cache"),
                "HOME": str(self.folder),
                "TMPDIR": str(self.folder),
                "TZ": "UTC",
                "PATH": os.defpath,
                "PYTHONPATH": os.pathsep.join((str(ROOT / "src"), str(ROOT))),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        return values

    def _start_agent(self) -> None:
        context = multiprocessing.get_context("spawn")
        log = str(self.folder / "agent.log")
        args = (self._agent_port, {"AGENT_TOKEN": self._agent_token}, log)
        self._agent = context.Process(target=chain._agent, args=args)
        self._agent.start()
        chain._wait_until_up(f"http://{HOST}:{self._agent_port}/health", self._agent, log)

    def _start_server(self, port: int) -> subprocess.Popen[bytes]:
        log = self.folder / f"server-{port}.log"
        with log.open("ab") as output:
            process = subprocess.Popen(
                [sys.executable, "-c", SERVE, str(port)],
                cwd=self.folder,
                env=measured({**self.env, "E7_TARGET": self.served}),
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
            )
        until = time.monotonic() + 600  # opening a large store can follow a crash's recovery
        while time.monotonic() < until and process.poll() is None:
            with suppress(OSError, http.client.HTTPException):
                connection = http.client.HTTPConnection(HOST, port, timeout=30)
                with closing(connection):
                    connection.request("GET", "/api/health/ready")
                    if connection.getresponse().status == 200:
                        return process
            time.sleep(0.2)
        process.kill()
        process.wait()
        raise ValueError("a server did not come up")

    @contextmanager
    def serving(self, processes: int) -> Iterator[None]:
        self._agent_port, self._agent_token = chain._free_port(), secrets.token_urlsafe(24)
        self.env["MENDARI_AGENT_URL"] = f"http://{HOST}:{self._agent_port}/decide"
        self.env["MENDARI_AGENT_TOKEN"] = self._agent_token
        os.environ.update({k: v for k, v in self.env.items() if k.startswith("MENDARI_")})
        try:
            self._start_agent()
            with AuditStore(self.target, phi=self.phi) as store:
                self.store = store
                self._prepare()
                for _ in range(processes):
                    port = chain._free_port()
                    self.servers.append(_Server(port, self._start_server(port)))
                self._prime()
                yield
        finally:
            self._closing.set()
            for job in self.running.values():
                job.process.kill()
                job.process.wait()
            for server in self.servers:
                server.process.terminate()
            for server in self.servers:
                with suppress(subprocess.TimeoutExpired):
                    server.process.wait(timeout=60)
                if server.process.poll() is None:
                    server.process.kill()
                    server.process.wait()
            if self._agent is not None:
                chain._stop(self._agent)

    # -- what the requests need ----------------------------------------------------------------

    def _sign_in(self) -> dict[tuple[int, str], dict[str, str]]:
        people = {}
        self.signed_in = time.monotonic()
        for owner in range(HOLDER + 1):
            for role in ("reviewer", "admin"):
                people[owner, role] = http_bench._person(self.store, f"e7-{owner:02d}", role)[0]
        return people

    def _prepare(self) -> None:
        for owner in range(HOLDER + 1):
            org = f"e7-{owner:02d}"
            if self.store.organization(org) is None:
                self.store.create_organization(org=org, name=org, created_by="operator")
        self.people = self._sign_in()
        with self.store._db.snapshot(long=True) as db:
            rows = db.all(
                "SELECT id, org FROM (SELECT id, org, ROW_NUMBER() OVER "
                "(PARTITION BY org ORDER BY created_at, id) AS n FROM decisions) AS d WHERE n <= 50"
            )
            for row in rows:
                self.settled[int(row["org"].removeprefix("e7-"))].append(row["id"])
            for row in db.all("SELECT org, COUNT(*) AS n FROM hub_sites GROUP BY org"):
                if str(row["org"]).startswith("e7-") and row["org"][3:].isdigit():
                    self.sites[int(row["org"][3:])] = int(row["n"])
            self.first = int(db.one("SELECT MAX(seq) AS n FROM audit_events")["n"])
            self.reserved = self._abandoned(db)
        self.kind = self.store.backend

    def _prime(self) -> None:
        """One decision for each owner, so that a retry and a review always have one to name,
        and a few holds already set for the lifts that come first."""
        for owner in range(HOLDER - 1):
            reply = self.dispatch(Offer(-1, owner, 0, "decision", owner))
            require(reply.useful, "a prerequisite decision was refused")
        for n in range(4):
            require(self.dispatch(Offer(-1, n, 0, "hold", HOLDER)).useful, "hold refused")

    # -- requests ------------------------------------------------------------------------------

    def _server(self, slot: int) -> _Server:
        with self.guard:
            open_now = [s for s in self.servers if s.serving]
        return open_now[slot % len(open_now)]

    def _send(
        self,
        slot: int,
        method: str,
        path: str,
        person: dict[str, str] | None,
        body: bytes | None = None,
        key: str | None = None,
        *,
        unread: bool = False,
    ) -> tuple[int, Any, bytes]:
        """One request on this thread's own connection to one server, never sent twice. A
        connection left idle long enough for the server to close it is not used again."""
        server = self._server(slot)
        kept: dict[tuple[int, int], tuple[float, http.client.HTTPConnection]]
        kept = self.local.__dict__.setdefault("kept", {})
        place = (server.port, server.restarts)
        used, connection = kept.pop(place, (0.0, None))
        if connection is not None and time.monotonic() - used > IDLE_S:
            connection.close()
            connection = None
        if connection is None:
            connection = http.client.HTTPConnection(HOST, server.port, timeout=60)
        headers = {"content-type": "application/json", **(person or {})}
        if key is not None:
            headers["Idempotency-Key"] = key
        try:
            connection.request(method, path, body=body, headers=headers)
            if unread:
                # The whole request has left. Wait until its answer starts to arrive, so that
                # its commit is done, and close without reading any of it.
                require(
                    connection.sock is not None and connection.sock.recv(1, socket.MSG_PEEK),
                    "no answer",
                )
                raise ConnectionAbortedError("answer dropped")
            answer = connection.getresponse()
            data = answer.read()
        except BaseException:
            connection.close()
            raise
        kept[place] = (time.monotonic(), connection)
        return answer.status, answer.headers, data

    def dispatch(self, offer: Offer) -> Observation:
        sent = self.clock.now()
        self.local.outcome = ""
        status, good, useful, advice = 0, False, False, False
        # No lookup to make, too: a lift with no hold left to lift is an offer not served.
        with suppress(OSError, http.client.HTTPException, ValueError, LookupError, TypeError):
            status, headers, body = self._ask(offer)
            good = 200 <= status < 300
            useful = good and self._kept(offer, status, headers, body)
            after = headers.get("Retry-After", "")
            advice = status == 503 and after.isdigit() and int(after) > 0
        ended = self.clock.now()
        with self.guard:
            self.answers[
                f"{offer.operation}:{status}"
                + ("" if useful or not good else f"{self.local.outcome}:unkept")
            ] += 1
        return Observation(
            offer.minute,
            offer.slot,
            offer.due_ns,
            offer.operation,
            offer.owner,
            sent,
            ended,
            status,
            useful,
            advice,
        )

    def _ask(self, offer: Offer) -> tuple[int, Any, bytes]:
        op, owner, slot = offer.operation, offer.owner, offer.slot
        if op == "live":
            return self._send(slot, "GET", LIVE_PATH, None)
        person = self.people[owner, "admin" if op in ("registry", "hold", "lift") else "reviewer"]
        if op == "decision":
            return self._decide(offer, person)
        if op in ("queue", "queue_probe"):
            return self._send(slot, "GET", "/api/review?limit=50", person)
        if op == "review":
            with self.guard:
                waiting = self.unrated[owner]
                subject = waiting.popleft() if waiting else self.settled[owner][0]
            self.local.subject = subject
            path = f"/api/audit/{subject}/feedback"
            return self._send(slot, "POST", path, person, encoded({"rating": "up"}))
        if op == "retry":
            with self.guard:
                key, kind, found = self.recent[owner][-1]
            self.local.subject = found
            return self._send(slot, "POST", chain.DECIDE, person, self.bodies[kind], key)
        if op == "proof":
            known = self.settled[owner]
            return self._send(slot, "GET", receipt_url(known[slot % len(known)]), person)
        if op == "registry":
            with self.guard:
                # An organization keeps at most MAX_SITES for good: register a few, then read.
                new = self.sites[owner] < min(MAX_SITES, 10)
                self.sites[owner] += new
            if not new:
                return self._send(slot, "GET", "/api/registry/sites", person)
            name = f"Synthetic soak site {next(self.serial)}"
            path = "/api/registry/sites"
            return self._send(slot, "POST", path, person, encoded({"name": name}))
        if op == "hold":
            reason = f"Synthetic hold {next(self.serial)}"
            return self._send(slot, "POST", "/api/holds", person, encoded({"reason": reason}))
        require(op == "lift", "unknown operation")
        with self.guard:
            held = self.holds.popleft()
        return self._send(slot, "DELETE", f"/api/holds/{held}", person)

    def _decide(self, offer: Offer, person: dict[str, str]) -> tuple[int, Any, bytes]:
        number = next(self.serial)
        key, kind = f"e7-soak-{number}", int(number % 5 == 0)  # one in five waits for a person
        self.local.decided = (key, kind)
        drop = (offer.minute, offer.slot) in self._drop
        # Before it leaves, so that a process or a connection that dies forgets nothing.
        with self.guard:
            self._asking.add(key)
        self.ledger.decided(key, offer.owner, kind, None)
        try:
            reply = self._send(
                offer.slot, "POST", chain.DECIDE, person, self.bodies[kind], key, unread=drop
            )
            if reply[0] == 200:
                self.ledger.decided(key, offer.owner, kind, str(json.loads(reply[2])["id"]))
            else:
                self.ledger.refused(key)
            return reply
        finally:
            with self.guard:
                self._asking.discard(key)

    def _kept(self, offer: Offer, status: int, headers: Any, raw: bytes) -> bool:
        """Whether the answer is the one asked for, noted in the witness before it counts."""
        op, owner = offer.operation, offer.owner
        replayed = headers.get("Idempotent-Replayed") == "true"
        if op == "lift":
            self.ledger.act("automation.lifted", "")
            return status == 204 and not raw
        body = json.loads(raw)
        if op == "decision":
            key, kind = self.local.decided
            found = str(body["id"])
            with self.guard:
                self.recent[owner].append((key, kind, found))
                self.unrated[owner].append(found)
            # With no agent service to ask, nothing is automated: the engine abstains.
            self.local.outcome = f":{body['outcome']}"
            awaited: tuple[str, ...] = ("HUMAN_REVIEW",) if kind else ("AUTO",)
            if time.monotonic() < self._unanswering:
                awaited = ("AUTO", "HUMAN_REVIEW", "ABSTAIN")
            return not replayed and body["outcome"] in awaited
        if op == "retry":
            return replayed and body["id"] == self.local.subject
        if op in ("queue", "queue_probe"):
            if any(item["org"] != f"e7-{owner:02d}" for item in body):
                self.violations.add("foreign")
                return False
            shown = sum(bool(item.get("input_read")) for item in body)
            self.ledger.act("input.read", "", shown)
            return len(body) <= 50
        if op == "review":
            self.ledger.act("feedback.recorded", self.local.subject)
            return True
        if op == "hold":
            self.ledger.act("automation.held", "")
            with self.guard:
                self.holds.append(str(body["id"]))
            return status == 201
        if op == "live":
            return bool(body.get("status") == "ok")
        return isinstance(body, dict | list)

    def recover(self) -> int:
        """Ask again for each decision whose answer never came, with its own key: the same
        decision is given back, or is made now, once. How many still have no answer. One whose
        caller still waits is left alone: asked twice at once, it would refuse one of the two."""
        for key, owner, kind in self._lost():
            with suppress(OSError, http.client.HTTPException, ValueError, KeyError):
                status, _, raw = self._send(
                    owner,
                    "POST",
                    chain.DECIDE,
                    self.people[owner, "reviewer"],
                    self.bodies[kind],
                    key,
                )
                if status == 200:
                    self.ledger.decided(key, owner, kind, str(json.loads(raw)["id"]))
        return len(self._lost())

    def _lost(self) -> list[tuple[str, int, int]]:
        # The list first: one that ends meanwhile is asked again, and given back.
        rows = self.ledger.unanswered()
        with self.guard:
            return [row for row in rows if row[0] not in self._asking]

    # -- maintenance ---------------------------------------------------------------------------

    def job(self, name: str, minute: Minute) -> None:
        """Start what is due. A job still running from its last turn is left to finish, and
        counted: at ten million events one can take longer than its interval."""
        if minute.fault and name == minute.jobs[0]:
            self.inject(minute.fault)
        if name == "integration":
            # The servers run the integrator. Its head must reach what was written a while ago.
            require(self.jobs, "no integrator runs")
            return
        self.start(name, dies=name == "rotation" and minute.fault == "interrupted_rotation")

    def start(self, name: str, *, dies: bool = False) -> None:
        require(name in JOBS, "unknown job")
        self.reap()
        if name in self.running:
            self.overlapped[name] += 1
            return
        process, output = self._spawn(name, dies=dies)
        self.running[name] = _Job(name, process, output, time.perf_counter_ns(), dies)

    def _spawn(self, name: str, *, dies: bool = False) -> tuple[subprocess.Popen[bytes], Path]:
        """One job in a process of its own, and the file its result goes to."""
        output = self.folder / f"job-{name}-{next(self.serial)}.json"
        request = {
            "work": "job",
            "job": name,
            "dies": dies,
            "target": self.target,
            "days": self.days,
            "new_key": base64.b64encode(self.new_key).decode(),
            "engine": [self.engine.recipe.events, self.engine.recipe.seed],
            "registry": [self.registry.recipe.events, self.registry.recipe.seed],
            "kind": type(self.engine.recipe).__name__,
            "cuts": [self.engine.now.isoformat(), self.registry.now.isoformat()],
        }
        with output.open("wb") as result:
            process = subprocess.Popen(
                [sys.executable, "-c", JOB],
                cwd=ROOT,
                env=measured(self.env),
                stdin=subprocess.PIPE,
                stdout=result,
                stderr=subprocess.DEVNULL,
            )
        assert process.stdin is not None
        process.stdin.write(encoded(request))
        process.stdin.close()
        return process, output

    def reap(self) -> None:
        for name, job in list(self.running.items()):
            code = job.process.poll()
            if code is None:
                continue
            del self.running[name]
            took = round(elapsed(job.started), 1)
            if job.dies:
                died = code == -signal.SIGKILL
                self.ran[name].append({"elapsed_ms": took, "interrupted": died})
                self.start(name)  # run again: what was done stays done
                for fault in self.faults:
                    if fault.name == "interrupted_rotation" and not fault.detail:
                        # A later turn of this fault can find nothing left to move.
                        moved = any(run.get("inputs") for run in self.ran[name])
                        fault.confirmed, fault.detail = died or moved, {"interrupted": died}
                continue
            try:
                result = json.loads(job.output.read_bytes()) if code == 0 else {"ok": False}
            except ValueError:
                result = {"ok": False}
            self.ran[name].append({"wall_ms": took, **result})
            if result.get("ok") is not True:
                self.violations.add("failed_job")
            for fault in self.faults:
                if fault.name == "interrupted_rotation" and name == "rotation":
                    fault.pending = 0

    def drain(self, seconds: float) -> None:
        """Every job ended, every answer known."""
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self.reap()
            if not (self.running or self.recover() or self._asking or self.pending()):
                return
            time.sleep(0.5)
        if self.running:
            self.violations.add("failed_job")
        if self.ledger.unanswered():
            self.violations.add("lost")

    # -- faults --------------------------------------------------------------------------------

    def dropping(self, plan: Plan) -> None:
        """Which answers the plan itself says are lost (`e7_soak._Interval.drop_slot`)."""
        self.plan = plan
        for i in range(plan.total_minutes):
            minute = plan.minute(i)
            if minute.fault == "dropped_commit_reply":
                for slot in range(min(100, minute.workload)):
                    if plan.cycle[(minute.first + slot) % 100] == ("decision", 0):
                        self._drop.add((i, slot))
                        break

    def pending(self) -> int:
        return sum(fault.pending for fault in self.faults)

    def inject(self, name: str) -> _Fault:
        fault = _Fault(name)
        self.faults.append(fault)
        if name in ("interrupted_rotation", "dropped_commit_reply"):
            # The rotation's own process, and the one dropped answer, carry these out.
            fault.pending = 1
            if name == "dropped_commit_reply":
                fault.confirmed = bool(self._drop)
                fault.pending = 0  # `recover` settles it, and the sample counts what is left
            return fault
        work: dict[str, Callable[[_Fault], None]] = {
            "stalled_row": self._stall,
            "cache_expiry": self._expire,
            "manager_outage": self._outage,
            "signer_restart": self._restart,
        }

        def run() -> None:
            start = time.perf_counter_ns()
            try:
                work[name](fault)
                fault.confirmed, fault.pending = True, 0
            except Exception as error:
                self.violations.add("missed_signal")
                fault.detail["failed"] = type(error).__name__
            fault.detail["elapsed_ms"] = round(elapsed(start), 1)

        threading.Thread(target=run, daemon=True).start()
        return fault

    def _stall(self, fault: _Fault) -> None:
        """A writer of the hot owner's usage row stops once its write left, and is let go."""
        process, output = self._spawn("usage")
        try:
            until = time.monotonic() + STOPPING_S
            while not _stopped(process.pid):
                require(time.monotonic() < until, "the writer did not stop")
                time.sleep(0.01)
            self._closing.wait(STALL_S)
            pid, _ = os.waitpid(process.pid, os.WNOHANG | os.WUNTRACED | os.WCONTINUED)
            require(pid == 0, "the writer did not stay stopped")
            os.kill(process.pid, signal.SIGCONT)
            require(process.wait(timeout=STOPPING_S) == 0, "the writer did not end")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        require(json.loads(output.read_bytes()).get("ok") is True, "the writer failed")
        fault.detail["stopped_s"] = STALL_S

    def _expire(self, fault: _Fault) -> None:
        with self.guard:
            old, self.people = self.people, self._sign_in()
        time.sleep(2)  # a request under way may still carry the old one
        for headers in old.values():
            self.store.smart_delete(headers["cookie"].partition("=")[2], "user")
        fault.detail["sessions"] = len(old)

    def _outage(self, fault: _Fault) -> None:
        self._unanswering = time.monotonic() + 600
        chain._stop(self._agent)
        fault.detail["down_s"] = OUTAGE_S
        self._closing.wait(OUTAGE_S)
        self._start_agent()
        # The engine may go on refusing to ask for a while after a service came back.
        self._unanswering = time.monotonic() + 30

    def _restart(self, fault: _Fault) -> None:
        """The first server signs the log. Stop it with no warning, out of rotation, and have
        the others carry on until it serves again."""
        with self.guard:
            server = self.servers[0]
            alone = len(self.servers) == 1
            server.serving = alone
        time.sleep(2)
        server.process.kill()
        server.process.wait()
        server.process = self._start_server(server.port)
        with self.guard:
            server.peak, server.descriptors, server.serving = 0, None, True
            server.restarts += 1
            self.restarted.add(0)
        fault.detail["process"] = 0

    # -- what a minute looked like -------------------------------------------------------------

    def _abandoned(self, db: Any) -> int:
        row = db.one(
            "SELECT COUNT(*) AS n FROM idempotency_keys WHERE state = 'reserved' "
            "AND lease_until < ?",
            (int(time.time() * 1000) - LEASE_MS,),
        )
        return int(row["n"])

    def keep_signed_in(self) -> None:
        """Everyone signs in again when it is time. The old sessions are left to end."""
        if time.monotonic() - self.signed_in >= SIGN_IN_S:
            people = self._sign_in()
            with self.guard:
                self.people = people

    def sample(self, minute: Minute, jobs: tuple[str, ...], violations: set[str]) -> Sample:
        self.reap()
        self.keep_signed_in()
        unanswered = self.recover()
        found = {*violations, *self.violations}
        self.violations -= found
        with self.store._db.snapshot() as db:
            events = int(db.one("SELECT MAX(seq) AS n FROM audit_events")["n"])
            peers = int(db.one("SELECT MAX(seq) AS n FROM hub_events")["n"])
            signed = int(db.one("SELECT MAX(seq) AS n FROM log_leaves")["n"] or 0)
            before = datetime.fromtimestamp(time.time() - SETTLED_S, UTC).isoformat()
            # With the jobs off nothing signs, so what waits is all of it: read from the two
            # numbers, since counting millions of rows each minute would weigh on the figures.
            backlog = events - signed
            if self.jobs:
                backlog = int(
                    db.one(
                        "SELECT COUNT(*) AS n FROM audit_events WHERE seq > ? AND created_at < ?",
                        (signed, before),
                    )["n"]
                )
            abandoned = self._abandoned(db)
            connections = self._connections(db)
        if shutil.disk_usage(self.folder).free < self.reserve:
            found.add("disk")
        wal = Path(f"{self.target}-wal")
        if self.kind == "sqlite" and wal.exists():
            self.wal_peak = max(self.wal_peak, wal.stat().st_size)
        now_bytes, peaks = [], []
        with self.guard:
            restarted, self.restarted = tuple(sorted(self.restarted)), set()
            servers = list(self.servers)
        for server in servers:
            pid = server.process.pid
            rss = process_rss_bytes(pid)
            server.peak = max(server.peak, rss, process_peak_bytes(pid))
            now_bytes.append(rss)
            peaks.append(server.peak)
            held = descriptors(pid)
            if server.descriptors is None:
                server.descriptors = held
            elif held is not None and held > server.descriptors + DESCRIPTORS:
                found.add("descriptors")
        fault = next((f for f in reversed(self.faults) if f.name == minute.fault), None)
        pending = self.pending() + unanswered
        with (self.folder / "progress.jsonl").open("ab") as progress:
            progress.write(
                encoded({"minute": minute.index, "events": events, "backlog": backlog}) + b"\n"
            )
        return Sample(
            minute=minute.index,
            at_ns=self.clock.now(),
            engine_events=events,
            registry_events=peers,
            jobs=jobs,
            fault=minute.fault if fault else None,
            rss_bytes=tuple(now_bytes),
            peak_bytes=tuple(peaks),
            backlog=backlog + pending,
            leaked_connections=connections,
            abandoned_leases=max(0, abandoned - self.reserved),
            fault_pending=pending,
            restarted=restarted,
            violations=tuple(sorted(found)),
        )

    def stored(self) -> int:
        """The store's bytes now, its write-ahead file included on SQLite."""
        if self.kind == "sqlite":
            return sum(
                path.stat().st_size
                for path in (Path(self.target), Path(f"{self.target}-wal"))
                if path.exists()
            )
        with self.store._db.snapshot() as db:
            return int(db.one("SELECT pg_database_size(current_database()) AS n")["n"])

    def _connections(self, db: Any) -> int:
        """Connections to this database past what the servers, the jobs and this witness may
        hold (`tests/support/connection_budget.py`: 21 a process with both stores)."""
        if self.kind == "sqlite":
            return 0
        row = db.one(
            "SELECT COUNT(*) AS n FROM pg_stat_activity WHERE datname = current_database() "
            "AND backend_type = 'client backend'"
        )
        # Two connections for each job process, this worker's own pool, and the pooler's 40.
        allowed = 21 * len(self.servers) + 2 * (len(self.running) + 1) + 11
        if self.served != self.target:
            allowed += 40
        return max(0, int(row["n"]) - allowed)

    # -- the end -------------------------------------------------------------------------------

    def reconcile(self, store: AuditStore) -> JSON:
        """Everything chained since the start, against what the callers were told."""
        last = self.first
        kinds: Counter[str] = Counter()
        while True:
            with store._db.snapshot() as db:
                rows = db.all(
                    "SELECT seq, event, decision_id FROM audit_events WHERE seq > ? "
                    "ORDER BY seq LIMIT 5000",
                    (last,),
                )
            if not rows:
                break
            last = rows[-1]["seq"]
            kinds.update(row["event"] for row in rows)
            self.ledger.store([(row["event"], row["decision_id"] or "") for row in rows])
        return {**self.ledger.compare(), "events": dict(sorted(kinds.items()))}


def agreed(compared: JSON) -> bool:
    """Nothing lost, nothing twice, nothing unexplained. An act that is no decision has no key,
    so one whose answer never came may be in the store beside those that were answered."""
    return not any(
        compared[k] for k in ("unanswered", "lost", "unexplained", "duplicates")
    ) and all(
        compared[event]["stored"] >= compared[event]["answered"]
        for event in ("feedback.recorded", "automation.held", "automation.lifted", "input.read")
    )
