# SPDX-License-Identifier: Apache-2.0
"""One caller, one local engine, no added delay. Every reply goes over loopback HTTP."""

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
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI

from mendari import AuditStore, agent_kit
from mendari.core import clock, tenancy
from mendari.server import sessions
from mendari.server.app import create_app
from mendari.server.origin import OWN_REQUEST
from tests.support import round_trips
from tests.support.bench_data import JSON, ROOT, digest, elapsed, encoded, latencies
from tests.support.bench_data_engine import EMPTY, HOT, MARKER, PRIMARY, PRIORITIES, SMALL
from tests.support.bench_data_fixture import Scenario, count, require
from tests.support.bench_data_stream import list_digest
from tests.support.metered import USAGE, ledger_counts

HOST = "127.0.0.1"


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


def _person(store: AuditStore, org: str, role: str) -> dict[str, str]:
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
    return {"cookie": f"{sessions.cookie_name(sessions.SESSION, HOST)}={sid}", OWN_REQUEST: "1"}


def _check_page(page: list[JSON], expected: list[JSON], readable: bool) -> None:
    for item, row in zip(page, expected, strict=True):
        require(
            (item["id"], item["org"], item["priority"], item["agent_id"])
            == (row["id"], row["org"], row["priority"], row["agent"]),
            "wrong queue order",
        )
        require(
            item["feedback_up"] == row["up"]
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


def _postgres(counter: Any) -> JSON:
    """As in bench_chain, the client-side lock wait includes the opening round trip."""
    if counter is None:
        return {}
    data = counter.take()
    require(data["round_trips"] and data["sessions"], "missing Postgres measurements")
    return {
        "postgres": {
            "round_trips": data["round_trips"],
            "sessions": data["sessions"],
            "connections_opened": data["connections"],
            "locks": len(data["held"]),
            "max_statements_under_lock": max(data["statements"], default=0),
            "pool_wait_ms": 1000 * sum(data["queued"]),
            "lock_wait_ms": 1000 * sum(data["lock_wait"]),
            "lock_held_ms": 1000 * sum(data["held"]),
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


def _queue(
    store: AuditStore, client: httpx.Client, fixture: JSON, witness: Path, counter: Any
) -> JSON:
    pending = _ExpectedQueue(witness, fixture)
    with store._db.snapshot() as db:
        before = db.one("SELECT MAX(seq) AS last FROM audit_events")["last"]
    reads: Counter[str] = Counter()
    total_ms = 0.0
    cells = {}
    for label, org in (("hot", HOT), ("small", SMALL), ("empty", EMPTY)):
        for role in ("viewer", "reviewer"):
            headers = _person(store, org, role)
            for match, agent in (("all", None), ("many", PRIMARY), ("missing", "e7-00/no-hits")):
                wanted = pending.first[org, agent][:50]
                params = {"limit": "50", **({"agent_id": agent} if agent else {})}
                timings = []
                if counter is not None:
                    counter.take()
                for _ in range(1 if fixture["events"] == 200 else 5):
                    start = time.perf_counter_ns()
                    reply = client.get("/api/review", params=params, headers=headers)
                    timings.append(elapsed(start))
                    require(reply.status_code == 200, "queue refused")
                    _check_page(reply.json(), wanted, role == "reviewer")
                    if role == "reviewer":
                        reads.update(r["id"] for r in wanted)
                total_ms += sum(timings)
                cells[f"{label}/{role}/{match}"] = {
                    **latencies(timings),
                    "values_ms": timings,
                    "returned": len(wanted),
                    **_postgres(counter),
                }
            if label == "hot" and role == "viewer":
                for params, limit in (({}, 100), ({"limit": "501"}, 500)):
                    answer = client.get("/api/review", params=params, headers=headers)
                    require(answer.status_code == 200, "queue limit refused")
                    _check_page(answer.json(), pending.first[org, None][:limit], False)
                summary = client.get("/api/review/summary", headers=headers)
                require(summary.status_code == 200, "queue summary refused")
                listed = summary.json()
                require(
                    sorted(row["agent_id"] for row in listed) == sorted(pending.summary),
                    "missing or duplicate summary",
                )
                for item in listed:
                    totals = pending.summary[item["agent_id"]]
                    require(
                        all(item[p] == totals[p] for p in ("pending", "stat", "asap", "urgent")),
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
    with store._db.snapshot() as db:
        events = db.all(
            "SELECT decision_id FROM audit_events WHERE seq > ? AND event = 'input.read'", (before,)
        )
    require(reads == Counter(r["decision_id"] for r in events), "wrong audited reads")
    return {
        "elapsed_ms": total_ms,
        "cells": cells,
        "audited_reads": len(events),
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


def _benchmark(
    store: AuditStore, client: httpx.Client, fixture: JSON, chain: Any, counter: Any
) -> JSON:
    key = store.create_api_key(name="development", role="service", org=HOT, created_by="bench")[
        "key"
    ]
    headers = {"authorization": f"Bearer {key}", "content-type": "application/json"}
    routine = chain._routine_message()
    heavy = encoded({"message": {"body": "Synthetic refill".ljust(5000, ".")}})
    times: dict[str, list[float]] = defaultdict(list)
    seen: set[str] = set()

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
    repeats = 2 if fixture["events"] == 200 else 20
    start = time.perf_counter_ns()
    for n in range(repeats):
        parent = send(routine, "unkeyed")
        keyed = {"Idempotency-Key": f"e7-key-{n}"}
        made = send(routine, "keyed", **keyed)
        require(made == send(routine, "replay", **keyed), "replay changed the id")
        send(routine, "linked", **{"X-Mendari-After": parent})
        send(heavy, "heavy")
    took = elapsed(start)
    trips = _postgres(counter)
    with store._db.snapshot() as db:
        rows = db.all("SELECT id FROM decisions WHERE org = ? AND agent_id = ?", (HOT, chain.AGENT))
        require(
            set(r["id"] for r in rows) == seen
            and count(db, "decisions") == len(seen) + fixture["rows"]["decisions"],
            "lost or duplicate decision",
        )
    require(ledger_counts(store.usage_ledger(), HOT) == (len(seen), len(seen)), "wrong metering")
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


def requests(
    job: str, store: AuditStore, target: str, scenario: Scenario, fixture: JSON, folder: Path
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
        client = stack.enter_context(httpx.Client(base_url=url, trust_env=False, timeout=30))
        if job == "queue":
            return _queue(store, client, fixture, folder.parent / "seed/queue.jsonl", counter)
        return _benchmark(store, client, fixture, chain, counter)
