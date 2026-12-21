# SPDX-License-Identifier: Apache-2.0
"""Requests to the populated cut over loopback HTTP.

The queue, and one caller's five kinds of decision (`_operations`), go to one engine inside the
measured worker, with no added delay. Then the grid (`_benchmark`, a cell at a time): 1 and 8
callers of 1 and 2 engines, each a process of its own as `scripts/bench_chain.py` starts them,
on Postgres 0, 1 and 5 ms away, directly and through a pooler where one is given.
"""

from __future__ import annotations

import base64
import importlib
import json
import os
import secrets
import socket
import sys
import threading
import time
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from functools import partial
from itertools import groupby
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import psycopg
import uvicorn
from fastapi import FastAPI

from mendari import AuditStore, agent_kit
from mendari.core import clock, tenancy
from mendari.server import sessions
from mendari.server.app import create_app
from mendari.server.origin import OWN_REQUEST
from tests.support import round_trips
from tests.support.bench_data import (
    JSON,
    PATHS,
    ROOT,
    SIZES,
    Cell,
    Recipe,
    digest,
    elapsed,
    encoded,
    grid,
    grid_offered,
    latencies,
    scheduled,
)
from tests.support.bench_data_engine import EMPTY, HOT, MARKER, PRIMARY, PRIORITIES, SMALL
from tests.support.bench_data_fixture import Scenario, count, require
from tests.support.bench_data_stream import list_digest
from tests.support.bench_scale_limits import process_peak_bytes
from tests.support.delay_proxy import proxy
from tests.support.metered import USAGE, ledger_counts

HOST = "127.0.0.1"
# A cell offers this share of what its own callers just completed flat out, so that a slow
# machine is offered less instead of falling ever further behind its schedule.
OFFERED_SHARE = 0.6
REFUSED = (429, 503)


@contextmanager
def _serve(app: FastAPI) -> Iterator[str]:
    # No gap between choosing a port and starting a listener. Both threads are in the
    # measured worker, so its OS peak includes the client, engine and synthetic service.
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, access_log=False, log_level="error", loop="asyncio", ws="none")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            until = time.monotonic() + 30
            while thread.is_alive() and not server.started and time.monotonic() < until:
                time.sleep(0.01)
            require(server.started, "server did not start")
            yield f"http://{HOST}:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=30)
            require(not thread.is_alive(), "server did not stop")


def _person(store: AuditStore, org: str, role: str) -> tuple[dict[str, str], str]:
    """The synthetic claims-mode session used by tests.conftest.signed_in, at our cut."""
    sid = secrets.token_urlsafe(32)
    actor = f"{role}@{org}.example.org"
    row, expiry = sessions.begin(
        {
            "iss": os.environ["MENDARI_OIDC_ISSUER"],
            "sub": f"{org}-{role}",
            "actor": actor,
            "name": role,
            "org": org,
            "claims": {"roles": [role], "email": actor, "email_verified": True},
        },
        int(clock.epoch_s()),
        sessions.Lifetime(),
    )
    store.smart_put(sid, "user", row, expiry)
    cookie = f"{sessions.cookie_name(sessions.SESSION, HOST)}={sid}"
    return {"cookie": cookie, OWN_REQUEST: "1"}, actor


def _check_page(page: list[JSON], expected: list[JSON], readable: bool) -> None:
    for item, row in zip(page, expected, strict=True):
        require(
            (item["id"], item["org"], item["priority"], item["agent_id"])
            == (row["id"], row["org"], row["priority"], row["agent"]),
            "wrong queue order",
        )
        require(
            all(
                type(item.get(k, 0)) is int for k in ("feedback_up", "feedback_down", "followed_by")
            )
            and item["feedback_up"] == row["up"]
            and item["feedback_down"] == 0
            and item.get("followed_by", 0) == row["followers"],
            "wrong queue counts",
        )
        actions, drafts = item.get("actions", []), item.get("outputs", [])
        require(
            [a["id"] for a in actions] == row["actions"]
            and [d["name"] for d in drafts] == row["outputs"],
            "wrong actions or drafts",
        )
        shown = item["record"]["input"]
        require(
            (digest(encoded(shown)) == row["input"] if readable else shown is None)
            and bool(item.get("input_read")) == readable,
            "wrong input disclosure",
        )
        require(
            all((a.get("arguments") is not None) == readable for a in actions)
            and all(
                (d.get("text") == f"{MARKER} draft" if readable else "text" not in d)
                for d in drafts
            ),
            "wrong note disclosure",
        )


def _postgres(samples: list[JSON]) -> JSON:
    """As in bench_chain, the client-side lock wait includes the opening round trip."""
    if not samples:
        return {}
    require(
        all(s["round_trips"] and s["sessions"] for s in samples), "missing Postgres measurements"
    )

    def milliseconds(key: str) -> float:
        return 1000 * sum(value for sample in samples for value in sample[key])

    return {
        "postgres": {
            "round_trips": sum(s["round_trips"] for s in samples),
            "sessions": sum(s["sessions"] for s in samples),
            "connections_opened": sum(s["connections"] for s in samples),
            "locks": sum(len(s["held"]) for s in samples),
            "max_statements_under_lock": max(
                (n for s in samples for n in s["statements"]), default=0
            ),
            "pool_wait_ms": milliseconds("queued"),
            "lock_wait_ms": milliseconds("lock_wait"),
            "lock_held_ms": milliseconds("held"),
        }
    }


class _ExpectedQueue:
    """Check the whole independent witness, retaining only the pages the caller requests."""

    def __init__(self, path: Path, fixture: JSON) -> None:
        self.first: dict[tuple[str, str | None], list[JSON]] = defaultdict(list)
        self.summary: dict[str, Counter[str]] = defaultdict(Counter)
        self.last: deque[str] = deque(maxlen=50)
        self.hot = 0
        self.total = 0
        require(list_digest(self._read(path)) == fixture["queue_sha256"], "wrong queue witness")
        require(self.total == fixture["reviews"]["pending"] and self.hot > 0, "missing pending")
        self.offset = self.hot - 50 if self.hot > 50 else self.hot // 2

    def _read(self, path: Path) -> Iterator[bytes]:
        previous = (-1, "", "")
        with path.open("rb") as source:
            for line in source:
                row = json.loads(line)
                order = (PRIORITIES.index(row["priority"]), row["at"], row["id"])
                require(previous < order, "unsorted queue witness")
                previous = order
                self.total += 1
                org, agent = row["org"], row["agent"]
                if org == HOT:
                    self.hot += 1
                    self.summary[agent]["pending"] += 1
                    self.summary[agent][row["priority"]] += 1
                    self.last.append(row["id"])
                if org in (HOT, SMALL, EMPTY):
                    if len(self.first[org, None]) < (500 if org == HOT else 50):
                        self.first[org, None].append(row)
                    if len(self.first[org, agent]) < 50:
                        self.first[org, agent].append(row)
                yield line.rstrip(b"\n")


def _expected_reads(
    store: AuditStore, page: list[JSON], reader: str
) -> tuple[dict[str, JSON], dict[tuple[str, str], str]]:
    """The witness names actions and drafts. Their original events commit to the note IDs."""
    noted = [row["id"] for row in page if row["actions"] or row["outputs"]]
    sources = store.decision_events(noted) if noted else {}
    expected: dict[str, JSON] = {}
    arguments: dict[tuple[str, str], str] = {}
    for row in page:
        decision = row["id"]
        actions, outputs, notes = [], [], []
        for event in sources.get(decision, []):  # chain order within each decision
            payload = event["payload"]
            if event["event"] == "action.proposed":
                actions.append(payload["action_id"])
                identity = decision, payload["action_id"]
                require(identity not in arguments, "duplicate queue action")
                arguments[identity] = payload["arguments_hash"]
            elif event["event"] == "output.held":
                outputs.append(payload["output"])
            else:
                continue  # feedback notes and earlier reads are not queue disclosures
            ref = payload.get("note_ref")
            require(
                payload.get("org") == row["org"]
                and isinstance(ref, dict)
                and isinstance(ref.get("id"), str)
                and ref["id"],
                "wrong queue note source",
            )
            notes.append(ref["id"])
        require(
            actions == row["actions"]
            and outputs == row["outputs"]
            and len(set(notes)) == len(notes),
            "wrong queue note source",
        )
        expected[decision] = {
            "reader": reader,
            "org": row["org"],
            **({"notes": notes} if notes else {}),
        }
    require(len(expected) == len(page), "duplicate queue decision")
    return expected, arguments


class _QueueAudit:
    """One caller on a private copy. No setup or other request may supply a missing read."""

    def __init__(self, store: AuditStore) -> None:
        self.store = store
        self.last = self._head()
        self.count = 0

    def _head(self) -> int:
        with self.store._db.snapshot() as db:
            return int(db.one("SELECT COALESCE(MAX(seq), 0) AS last FROM audit_events")["last"])

    @contextmanager
    def request(self, expected: dict[str, JSON] | None = None) -> Iterator[None]:
        require(self._head() == self.last, "wrong audited reads")
        yield
        # The first snapshot after the reply closes this interval. One extra row is a failure.
        remaining = dict(expected or {})
        with self.store._db.snapshot() as db:
            events = db.all(
                "SELECT seq, event, decision_id, payload FROM audit_events "
                "WHERE seq > ? ORDER BY seq LIMIT ?",
                (self.last, len(remaining) + 1),
            )
        require(len(events) == len(remaining), "wrong audited reads")
        for event in events:  # decision order can differ between backends
            decision = event["decision_id"]
            require(
                event["event"] == "input.read"
                and decision in remaining
                and json.loads(event["payload"]) == remaining.pop(decision),
                "wrong audited reads",
            )
            self.last = event["seq"]
        self.count += len(events)


def _queue(
    store: AuditStore,
    client: httpx.Client,
    fixture: JSON,
    witness: Path,
    counter: Any,
    samples_each: int | None = None,
) -> JSON:
    samples_each = samples_each or (1 if fixture["events"] == SIZES[0] else 5)
    pending = _ExpectedQueue(witness, fixture)
    audit = _QueueAudit(store)
    total_ms = 0.0
    cells = {}
    for label, org in (("hot", HOT), ("small", SMALL), ("empty", EMPTY)):
        for role in ("viewer", "reviewer"):
            headers, actor = _person(store, org, role)
            for match, agent in (("all", None), ("many", PRIMARY), ("missing", "e7-00/no-hits")):
                wanted = pending.first[org, agent][:50]
                params = {"limit": "50", **({"agent_id": agent} if agent else {})}
                expected, arguments = (
                    _expected_reads(store, wanted, actor) if role == "reviewer" else ({}, {})
                )
                timings = []
                samples = []
                for _ in range(samples_each):
                    with audit.request(expected):
                        if counter is not None:
                            counter.take()  # discard setup and evidence traffic
                        start = time.perf_counter_ns()
                        reply = client.get("/api/review", params=params, headers=headers)
                        timings.append(elapsed(start))
                        if counter is not None:
                            samples.append(counter.take())
                    require(reply.status_code == 200, "queue refused")
                    page = reply.json()
                    _check_page(page, wanted, role == "reviewer")
                    if role == "reviewer":
                        require(
                            {
                                (item["id"], action["id"]): store.phi.arguments_hash(
                                    action["arguments"]
                                )
                                for item in page
                                for action in item.get("actions", [])
                            }
                            == arguments,
                            "wrong action arguments",
                        )
                total_ms += sum(timings)
                cells[f"{label}/{role}/{match}"] = {
                    **latencies(timings),
                    "values_ms": timings,
                    "returned": len(wanted),
                    **_postgres(samples),
                }
            if label == "hot" and role == "viewer":
                for params, limit in (({}, 100), ({"limit": "501"}, 500)):
                    with audit.request():
                        answer = client.get("/api/review", params=params, headers=headers)
                    require(answer.status_code == 200, "queue limit refused")
                    _check_page(answer.json(), pending.first[org, None][:limit], False)
                with audit.request():
                    summary = client.get("/api/review/summary", headers=headers)
                require(summary.status_code == 200, "queue summary refused")
                listed = summary.json()
                require(
                    sorted(row["agent_id"] for row in listed) == sorted(pending.summary),
                    "missing or duplicate summary",
                )
                for item in listed:
                    totals = pending.summary[item["agent_id"]]
                    counts = {p: totals[p] for p in ("pending", "stat", "asap", "urgent")}
                    require(
                        all(type(item.get(key)) is int for key in counts)
                        and item == {"agent_id": item["agent_id"], **counts},
                        "wrong summary",
                    )
        if org == HOT:
            offset = pending.offset
            with tenancy.acting_for(org):
                start = time.perf_counter_ns()
                deep = store.query(review_status="pending", limit=50, offset=offset)
                deep_ms = elapsed(start)
                require(
                    [r["id"] for r in deep] == list(pending.last)[-(pending.hot - offset) :],
                    "wrong deep page",
                )
    return {
        "elapsed_ms": total_ms,
        "cells": cells,
        "audited_reads": audit.count,
        "deep_offset": offset,
        "deep_ms": deep_ms,
    }


def _provider(case: agent_kit.Case) -> JSON:
    # The same answer and metering as bench_chain's local agent. Never contact a model.
    return agent_kit.respond(
        case,
        {"request": ("refill", 0.96), "urgent_symptoms": ("no", 0.98)},
        model="bench-agent",
        service_version="0.1.0",
        usage=USAGE,
        actions=[("assign_queue", {"queue": "refill"})],
        outputs={"acknowledgement": "Thank you for your message. We have received it."},
    )


def _reconcile(
    store: AuditStore, fixture: JSON, chain: Any, seen: set[str], due: int, refused: int
) -> int:
    """Every decision answered is in the store once, nothing else is, and each was metered and
    priced once: the ledger holds `due` calls, and at most one more for each request `refused`
    since it was last read, whose provider may have answered first. The calls it holds."""
    with store._db.snapshot() as db:
        rows = db.all("SELECT id FROM decisions WHERE org = ? AND agent_id = ?", (HOT, chain.AGENT))
        require(
            set(r["id"] for r in rows) == seen
            and count(db, "decisions") == len(seen) + fixture["rows"]["decisions"],
            "lost or duplicate decision",
        )
    calls, priced = ledger_counts(store.usage_ledger(), HOT)
    require(calls == priced and due <= calls <= due + refused, "wrong metering")
    return calls


def _path_of(held: Sequence[Sequence[int]], processes: set[int]) -> str:
    """The path the engines' connections took, from the process numbers each engine's were given
    (`RoundTrips.backends`) and those of the server's own `processes`: a direct connection has
    one of the server's, and PgBouncer gives its clients numbers it makes up."""
    require(bool(held) and all(held), "an engine without a connection")
    direct = {number in processes for each in held for number in each}
    require(len(direct) == 1, "engines on two paths")
    return "direct" if direct.pop() else "pooled"


def _observed_path(target: str, servers: Sequence[Any]) -> str:
    """`_path_of` the engines now, asking Postgres itself (`target`), never the pooler."""
    held = [server.take()["backends"] for server in servers]
    with psycopg.connect(target) as connection:
        found = connection.execute(
            "SELECT pid FROM pg_stat_activity WHERE datname = current_database()"
        ).fetchall()
    return _path_of(held, {row[0] for row in found})


def _operations(
    store: AuditStore,
    client: httpx.Client,
    fixture: JSON,
    chain: Any,
    counter: Any,
    key: str,
    seen: set[str],
    repeats: int,
) -> JSON:
    """One caller, one engine: what each kind of decision costs, one after another."""
    headers = {"authorization": f"Bearer {key}", "content-type": "application/json"}
    routine = chain._routine_message()
    heavy = encoded({"message": {"body": "Synthetic refill".ljust(5000, ".")}})
    times: dict[str, list[float]] = defaultdict(list)

    def send(body: bytes, kind: str, **additional: str) -> str:
        start = time.perf_counter_ns()
        reply = client.post(chain.DECIDE, headers={**headers, **additional}, content=body)
        times[kind].append(elapsed(start))
        require(
            reply.status_code == 200 and reply.json()["outcome"] == "AUTO",
            "decision refused or capped",
        )
        found = str(reply.json()["id"])
        require(
            (reply.headers.get("Idempotent-Replayed") == "true") == (kind == "replay")
            and (found in seen) == (kind == "replay"),
            "wrong idempotency result",
        )
        seen.add(found)
        return found

    for _ in range(chain.WARM):
        send(routine, "warm")
    if counter is not None:
        counter.take()
    start = time.perf_counter_ns()
    for n in range(repeats):
        parent = send(routine, "unkeyed")
        keyed = {"Idempotency-Key": f"e7-key-{n}"}
        made = send(routine, "keyed", **keyed)
        require(made == send(routine, "replay", **keyed), "replay changed the id")
        send(routine, "linked", **{"X-Mendari-After": parent})
        send(heavy, "heavy")
    took = elapsed(start)
    trips = _postgres([counter.take()] if counter is not None else [])
    _reconcile(store, fixture, chain, seen, len(seen), 0)
    return {
        "elapsed_ms": took,
        "callers": 1,
        "processes": 1,
        "added_delay_ms": 0,
        "warmup": chain.WARM,
        **trips,
        "offered": repeats * 5,
        "admitted": repeats * 5,
        "replies": repeats * 5,
        "replies_per_s": repeats * 5000 / took,
        "created": len(seen) - chain.WARM,
        "refused": 0,
        "decisions_per_s": 4000 * repeats / took,
        "cells": {k: {**latencies(v), "values_ms": v} for k, v in times.items()},
    }


class _Callers:
    """`cell.callers` callers, each with a connection kept open to every engine of the cell."""

    def __init__(
        self,
        chain: Any,
        servers: Sequence[Any],
        key: str,
        cell: Cell,
        person: dict[str, str] | None = None,
    ) -> None:
        body = chain._routine_message()
        self.each = [
            [chain.Caller(server.port, key, body) for server in servers]
            for _ in range(cell.callers)
        ]
        for connection in (c for each in self.each for c in each) if person else ():
            connection.headers = {"content-type": "application/json", **(person or {})}

    def close(self) -> None:
        for caller in self.each:
            for connection in caller:
                connection.close()

    def together(self, due: Sequence[float]) -> tuple[list[tuple[float, Any]], float]:
        """One request at each time of `due` (seconds from now), by the next caller free then:
        each answer with its milliseconds since it was due, so that waiting for a caller counts.
        And how long it all took. A request that gets no answer fails the measurement."""
        answers: list[Any] = [None] * len(due)
        waiting = iter(range(len(due)))
        guard = threading.Lock()
        failed: list[BaseException] = []
        start = time.perf_counter()

        def work(caller: list[Any]) -> None:
            try:
                while not failed:
                    with guard:
                        n = next(waiting, None)
                    if n is None:
                        return
                    time.sleep(max(0.0, start + due[n] - time.perf_counter()))
                    reply = caller[n % len(caller)].send()
                    took = 1000 * (time.perf_counter() - start - due[n])
                    answers[n] = (round(took, 3), reply)
            except BaseException as error:
                failed.append(error)

        threads = [threading.Thread(target=work, args=(caller,)) for caller in self.each]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if failed:
            raise failed[0]
        return answers, time.perf_counter() - start


def _benchmark(
    chain: Any,
    servers: Sequence[Any],
    key: str,
    cell: Cell,
    offered: int | Callable[[float], int],
    seen: set[str],
    person: dict[str, str] | None = None,
) -> JSON:
    """One cell: the callers flat out, for what they can complete, then `offered` requests (or
    what it gives for that rate) on a fixed schedule at OFFERED_SHARE of it. Each decision
    answered joins `seen`. The callers sign in as `person`, where one is given."""

    def settle(answers: Sequence[tuple[float, Any]]) -> tuple[list[float], int]:
        took, refused = [], 0
        for waited, reply in answers:
            if reply.status in REFUSED:
                refused += 1
                continue
            made = str(chain.Caller.automated(reply)["id"])
            require(not reply.replayed and made not in seen, "one decision answered twice")
            seen.add(made)
            took.append(waited)
        return took, refused

    callers = _Callers(chain, servers, key, cell, person)
    try:
        answers, flat_out = callers.together(
            [0.0] * (max(chain.WARM, 2 * cell.callers) * len(servers))
        )
        warm, warm_refused = settle(answers)
        require(warm, "every request of the warm-up was refused")
        per_s = OFFERED_SHARE * len(warm) / flat_out
        if callable(offered):
            offered = offered(per_s)
        for server in servers:
            server.take()  # what the warm-up cost is no part of the cell
        answers, whole = callers.together([n / per_s for n in range(offered)])
        costs = [server.take() for server in servers]
    finally:
        callers.close()
    values, refused = settle(answers)
    require(values, "every scheduled request was refused")
    cost: JSON = {
        name: sum((each[name] for each in costs), [] if isinstance(value, list) else 0)
        for name, value in costs[0].items()
    }
    return {
        **asdict(cell),
        "warmup": len(warm),
        "warmup_refused": warm_refused,
        "offered": offered,
        "admitted": len(answers) - refused,
        "completed": len(values),
        "refused": refused,
        "created": len(values),
        "offered_per_s": per_s,
        "completed_per_s": len(values) / whole,
        **latencies(values),
        "values_ms": values,
        **(_postgres([cost]) if cost["sessions"] else {}),
    }


def _populated(
    store: AuditStore,
    target: str,
    pooler: str | None,
    fixture: JSON,
    chain: Any,
    key: str,
    seen: set[str],
    logs: Path,
    recipe: Recipe | None = None,
) -> JSON:
    """Every cell of the cut's grid on this one copy, reconciled before the next begins. Later
    cells meet the few decisions earlier ones added. Each says the calls it was `metered` and,
    on Postgres, the path its engines' connections were seen on (`_check_grid` holds both)."""
    cells: JSON = {}
    calls = len(seen)  # `_operations` left the ledger at exactly these
    paths = PATHS if pooler else PATHS[:1]
    shown = {name: value for name, value in os.environ.items() if name.startswith("MENDARI_")}
    with chain._agent_service(logs) as agent:
        for (path, delay, processes), group in groupby(
            grid(store.backend, fixture["events"], paths),
            key=lambda cell: (cell.path, cell.added_delay_ms, cell.processes),
        ):
            with ExitStack() as stack:
                database, reached = target, {}
                if store.backend == "postgres":
                    database = pooler if path == "pooled" and pooler else target
                    parts = urlsplit(database)
                    if delay:
                        wire = stack.enter_context(
                            proxy((HOST, parts.port or 5432), delay / 1000, process=True)
                        )
                        database = chain._with_database(
                            database, parts.path.removeprefix("/"), host=HOST, port=wire.port
                        )
                    # The real distance, never the nominal one.
                    reached["round_trip_ms"] = round(chain._round_trip_ms(database, delay), 3)
                servers = stack.enter_context(
                    chain._servers(processes, database, {**shown, **agent}, logs)
                )
                for cell in group:
                    if recipe is None or not recipe.signed_in:
                        offered = recipe.offered if recipe else grid_offered(fixture["events"])
                        got = _benchmark(chain, servers, key, cell, offered, seen)
                    else:
                        person, _ = _person(store, HOT, "reviewer")
                        got = _benchmark(
                            chain, servers, key, cell, partial(scheduled, recipe), seen, person
                        )
                        got["signed_in"] = True
                        got["server_peak_bytes"] = [
                            process_peak_bytes(server.process.pid) for server in servers
                        ]
                    if store.backend == "postgres":
                        reached["observed_path"] = _observed_path(target, servers)
                    due = calls + got["warmup"] + got["created"]
                    refused = got["refused"] + got["warmup_refused"]
                    held = _reconcile(store, fixture, chain, seen, due, refused)
                    cells[cell.label] = {**got, "metered": held - calls, **reached}
                    calls = held
    return cells


def _client(url: str, recipe: Recipe) -> httpx.Client:
    return httpx.Client(base_url=url, trust_env=False, timeout=recipe.reply_seconds)


def requests(
    job: str,
    store: AuditStore,
    target: str,
    scenario: Scenario,
    fixture: JSON,
    folder: Path,
    *,
    pooler: str | None = None,
) -> JSON:
    sys.path.insert(0, str(ROOT / "scripts"))
    chain = importlib.import_module("bench_chain")
    settings = chain.server_settings()
    settings.update(
        {
            "MENDARI_PHI_KEY": base64.b64encode(scenario.phi.key).decode(),
            "MENDARI_INPUT_HASH_KEY": base64.b64encode(scenario.phi.hash_key).decode(),
            "MENDARI_NOTICE_ACKNOWLEDGEMENT": "off",
        }
    )
    with ExitStack() as stack:
        if job == "benchmark":
            os.environ["AGENT_TOKEN"] = secrets.token_urlsafe(24)
            provider = agent_kit.create_app(_provider, service_version="0.1.0")
            settings["MENDARI_AGENT_URL"] = stack.enter_context(_serve(provider)) + "/decide"
            settings["MENDARI_AGENT_TOKEN"] = os.environ["AGENT_TOKEN"]
        counter = None
        if store.backend == "postgres":
            counter = chain._Taken(round_trips.install())
            stack.callback(round_trips.uninstall)
        os.environ.update(settings)
        app = create_app(db_path=target, agents_paths=[ROOT / "agents/portal-message-agent"])
        url = stack.enter_context(_serve(app))
        client = stack.enter_context(_client(url, scenario.recipe))
        if job == "queue":
            witness = folder.parent / "seed/queue.jsonl"
            return _queue(store, client, fixture, witness, counter, scenario.recipe.queue_samples)
        key = store.create_api_key(name="development", role="service", org=HOT, created_by="bench")[
            "key"
        ]
        seen: set[str] = set()
        repeats = scenario.recipe.repeats
        result = _operations(store, client, fixture, chain, counter, key, seen, repeats)
    # The engine above has stopped: the grid's engines have the store to themselves.
    folder.mkdir(exist_ok=True)
    cells = _populated(store, target, pooler, fixture, chain, key, seen, folder, scenario.recipe)
    return {**result, "grid": cells}
