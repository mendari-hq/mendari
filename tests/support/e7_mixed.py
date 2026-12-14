# SPDX-License-Identifier: Apache-2.0
"""A finite, serial ASGI adapter for a private 200 + 200 SQLite copy.

The parent supplies offers, a monotonic clock and the worker boundary. No rate,
sleep or synthetic elapsed time here. Keep the session inside its copy context.
"""

from __future__ import annotations

import os
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, closing, contextmanager, redirect_stdout
from dataclasses import replace
from fractions import Fraction
from typing import Any, TextIO
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.testclient import httpx

from mendari import AuditStore, __version__
from mendari.core import clock, idempotency
from mendari.core.accounts import person_id
from mendari.core.log.receipts import receipt_url
from mendari.hub.registry import RegistryStore
from mendari.providers.agent import AgentProvider
from mendari.server.app import create_app
from mendari.server.health_routes import LIVE_PATH
from mendari.server.registry_routes import MAX_SITES
from tests.support import bench_data_engine as engine
from tests.support import bench_data_fixture as base
from tests.support import bench_data_http as http
from tests.support import bench_mounted as mounted
from tests.support import bench_mounted_fixture as fixture
from tests.support.bench_data import JSON, PROFILES, check_notes
from tests.support.bench_data_fixture import count, require
from tests.support.e7_mixed_evidence import Effects, Original, Person
from tests.support.e7_soak import Observation
from tests.support.e7_soak_plan import PROBES, Offer, Plan

_WORK = ("decision", "queue", "review", "retry", "proof", "registry")
_PROBES = {name: owner for name, owner, *_ in PROBES}
_ISSUER = "https://idp.example.org"
_URL = f"http://{http.HOST}"
_STATUS = {"registry": 201, "hold": 201, "lift": 204}
_SETTINGS = {
    "MENDARI_OIDC_ISSUER": _ISSUER,
    "MENDARI_OIDC_CLIENT_ID": "mendari",
    "MENDARI_NOTICE_ACKNOWLEDGEMENT": "off",
    "MENDARI_REGISTRY": "on",
    "MENDARI_RATE_LIMITS": "on",
    "MENDARI_ORG_DAILY_LIMITS": "decisions=500",
    "MENDARI_PRINCIPAL_DAILY_LIMIT": "500",
}


def control_offers() -> tuple[Offer, ...]:
    """Select one actual cycle and one example of each additional probe. Never pace it."""
    plan = Plan(Fraction(25, 9), seed=41, control_minutes=35, jobs=False)
    probes = tuple(next(o for o in plan.offers(30) if o.operation == op) for op in _PROBES)
    return (*plan.offers(0), *probes)


def _check(offer: Offer) -> None:
    require(
        type(offer) is Offer
        and all(type(n) is int and n >= 0 for n in (offer.minute, offer.slot, offer.due_ns))
        and type(offer.owner) is int
        and type(offer.operation) is str
        and (
            0 <= offer.owner < 63
            if offer.operation in _WORK
            else _PROBES.get(offer.operation) == offer.owner
        ),
        "invalid mixed offer",
    )


def _starting_copy(clone: mounted.Copy) -> None:
    # A borrowed copy is the only accepted input. Refuse a different target before opening it.
    mounted._clean("sqlite")
    root = clone.guard.root
    path = root / "verify.db"
    require(
        clone.target == str(path)
        and clone.folder == root / "verify"
        and not clone.folder.is_symlink()
        and all(
            p.is_file() and not p.is_symlink() and p.stat().st_nlink == 1
            for p in (path, clone.queue)
        )
        and clone.checks["backend"] == "sqlite"
        and clone.checks["fixture_sha256"] == clone.fixture["sha256"],
        "expected a private mounted SQLite copy",
    )
    recipe = mounted.Recipe(200, clone.engine.recipe.seed, clone.registry.recipe.seed)
    mounted._check_fixture(recipe, clone.fixture)
    for scenario, profile in zip((clone.engine, clone.registry), PROFILES, strict=True):
        require(
            scenario.recipe == recipe.store(profile)
            and scenario.now.isoformat() == clone.fixture[profile]["cut_utc"]
            and clone.checks[profile]["verified_events"] == 200,
            "wrong starting scenario",
        )
    # Recheck the catalog, all rows, queue witness, both signed cuts and rotation keys
    # here. A parent could have changed the copy since prepare() lent it out.
    fixture._exercise(recipe, list(PROFILES), clone.target, clone.folder, clone.fixture)


def _person(client: TestClient, store: AuditStore, owner: int, role: str) -> Person:
    org = f"e7-{owner:02d}"
    headers, actor = http._person(store, org, role)
    principal = person_id(_ISSUER, f"{org}-{role}")
    reply = client.get("/api/auth/me", headers=headers)
    body = reply.json()
    who = body.get("principal", {})
    require(
        reply.status_code == 200
        and body.get("mode") == "sign-in"
        and body.get("signed_in") is True
        and isinstance(who, dict)
        and who.get("kind") == "user"
        and who.get("id") == principal
        and who.get("org") == org
        and who.get("roles") == [role]
        and who.get("actor") == actor == f"{role}@{org}.example.org",
        "wrong mixed claims",
    )
    return Person(org, actor, principal, headers)


def _expiry(store: AuditStore, clone: mounted.Copy) -> dict[str, int]:
    expired, _ = engine._population(store, replace(clone.engine, now=clock.utc_now()))
    with store._db.snapshot() as db:
        tickets = count(
            db,
            "hub_tickets",
            "WHERE status = 'open' AND expires_at <= ?",
            (clock.utc_iso("seconds"),),
        )
    return {
        "expired_inputs": expired["inputs"],
        "expired_notes": expired["notes"],
        "expired_written": expired["written"],
        "expired_keys": expired["idempotency_keys"],
        "expired_tickets": tickets,
    }


def _role(offer: Offer) -> str:
    return "admin" if offer.operation in ("registry", "hold", "lift") else "reviewer"


class Trial:
    """Only dispatch and finish produce observations. No other requests run between sends."""

    def __init__(
        self,
        clone: mounted.Copy,
        offers: tuple[Offer, ...],
        clock_ns: Callable[[], int],
        serving: ExitStack,
        sink: TextIO,
    ):
        self._clone, self._clock, self._serving = clone, clock_ns, serving
        self._offers = {offer: index for index, offer in enumerate(offers, 1)}
        self._counts: Counter[str] = Counter()
        self._ready: dict[Offer, Original] = {}
        self._holds: dict[Offer, str] = {}
        self._active = self._finished = False
        self._sent = self._end = 0
        self._draws = 0
        self._sink = sink
        self._store = serving.enter_context(AuditStore(clone.target, phi=clone.engine.phi))
        self._registry = serving.enter_context(RegistryStore(clone.target))
        self._expiry = _expiry(self._store, clone)
        agent = engine._agent(clone.folder, "mixed", "1.0.0")
        self._path = f"/api/agents/{agent.id}/decide"
        self._effects = Effects(self._store, clone, agent)
        app = create_app(db_path=clone.target, agents_paths=[agent.root], migrate=False)
        serving.callback(app.state.log_runner._store.close)
        serving.callback(app.state.registry_store.close)
        # Use the ASGI transport only. A lifespan would start background integrators.
        self._client = serving.enter_context(
            closing(TestClient(app, base_url=_URL, follow_redirects=False))
        )
        self._observe_provider(serving)
        ready = self._client.get("/api/health/ready")
        require(
            ready.status_code == 200
            and ready.json()
            == {
                "status": "ready",
                "version": __version__,
                "checks": {"database": "ok", "agents": "ok", "registry": "ok"},
            },
            "mixed application not ready",
        )
        self._prepare(offers)
        self._active = True

    def _observe_provider(self, serving: ExitStack) -> None:
        original = AgentProvider._answer_fixture

        def counted(provider: AgentProvider, inputs: Mapping[str, Any]) -> Any:
            self._draws += 1
            return original(provider, inputs)

        serving.enter_context(patch.object(AgentProvider, "_answer_fixture", counted))

    def _prepare(self, offers: tuple[Offer, ...]) -> None:
        """Everything needed even if the caller dispatches a dependent operation first."""
        people = {(o.owner, _role(o)) for o in offers if o.operation != "live"}
        sites = Counter(o.owner for o in offers if o.operation == "registry")
        for owner in sorted({index for index, _ in people}):
            org = f"e7-{owner:02d}"
            if self._store.organization(org) is None:
                made = self._store.create_organization(org=org, name=org, created_by="operator")
                self._effects.organization(org, made)
                self._counts["ready_organizations"] += 1
            if sites[owner]:
                with self._store._db.snapshot() as db:
                    existing = count(db, "hub_sites", "WHERE org = ?", (org,))
                require(existing + sites[owner] <= MAX_SITES, "insufficient site slots")
        self._people = {
            identity: _person(self._client, self._store, *identity) for identity in sorted(people)
        }
        for offer in offers:
            op = offer.operation
            if op in ("review", "retry", "proof"):
                self._ready[offer] = self._prime(offer)
            elif op == "lift":
                person = self._people[offer.owner, "admin"]
                reason = f"prepared lift {self._offers[offer]}"
                held = self._store.hold_automation(
                    org=person.org,
                    agent_id=None,
                    agent_digest=None,
                    reason=reason,
                    set_by=person.actor,
                )
                self._holds[offer] = self._effects.held(person, reason, held)
        for offer in offers:
            if offer.operation in ("queue", "queue_probe"):
                org = self._people[offer.owner, "reviewer"].org
                if not self._effects.page(org):
                    self._prime(offer)
        # A decision-only subset also needs the one-time deployment write outside its interval.
        if not self._effects.originals:
            for offer in offers:
                if offer.operation == "decision":
                    self._prime(offer)
                    break
        self._integrate()
        self._effects.ready()
        self._check_usage(self._store)
        self._starting = tuple(self._effects.sizes)
        self._counts["ready_decisions"] = len(self._effects.originals)
        self._counts["ready_keys"] = sum(x.key is not None for x in self._ready.values())
        self._counts["ready_holds"] = len(self._holds)

    def _prime(self, offer: Offer) -> Original:
        person = self._people[offer.owner, "reviewer"]
        n = self._offers[offer]
        inputs = engine.message(1000 + n, "auto", False)
        key = f"e7-mixed-{n}" if offer.operation == "retry" else None
        reply = self._send("decision", "POST", self._path, person, inputs, key, timed=False)
        return self._effects.created(person, inputs, reply, key, first=not self._effects.originals)

    def _send(
        self,
        op: str,
        method: str,
        path: str,
        person: Person | None = None,
        body: JSON | None = None,
        key: str | None = None,
        *,
        timed: bool = True,
    ) -> httpx.Response:
        self._effects.quiet(self._store)
        headers = {} if person is None else dict(person.headers)
        if key is not None:
            headers["Idempotency-Key"] = key
        request = self._client.build_request(method, path, headers=headers, json=body)
        draws, previous = self._draws, self._end
        with redirect_stdout(self._sink):
            if timed:
                self._sent = self._clock()
            reply = self._client.send(request)
            reply.read()
            if timed:
                self._end = self._clock()
        require(
            type(self._sent) is int
            and type(self._end) is int
            and previous <= self._sent <= self._end,
            "invalid mixed clock",
        )
        require(
            type(reply.status_code) is int
            and reply.status_code == _STATUS.get(op, 200)
            and reply.request.method == method
            and reply.request.url == _URL + path
            and reply.headers.get_list("Idempotent-Replayed") == (["true"] if op == "retry" else [])
            and self._draws - draws == int(op == "decision"),
            "unexpected mixed response",
        )
        return reply

    def _queue(self, op: str, person: Person) -> httpx.Response:
        wanted = self._effects.page(person.org)
        require(wanted, "empty mixed queue")
        reads, arguments = http._expected_reads(self._store, wanted, person.actor)
        audit = http._QueueAudit(self._store)
        with audit.request(reads):
            reply = self._send(op, "GET", "/api/review?limit=50", person)
        self._effects.take(*(["input.read"] * len(wanted)))
        self._effects.queued(reply.json(), wanted, arguments)
        self._counts["audited_reads" if op == "queue" else "probe_audited_reads"] += audit.count
        return reply

    def _dispatch(self, offer: Offer, n: int) -> httpx.Response:
        op, evidence = offer.operation, self._effects
        if op == "live":
            reply = self._send(op, "GET", LIVE_PATH)
            evidence.take()
            require(reply.json() == {"status": "ok", "version": __version__}, "wrong liveness")
            return reply
        person = self._people[offer.owner, _role(offer)]
        if op == "decision":
            inputs = engine.message(2000 + n, "auto", False)
            reply = self._send(op, "POST", self._path, person, inputs)
            evidence.created(person, inputs, reply, None, first=False)
        elif op in ("queue", "queue_probe"):
            reply = self._queue(op, person)
        elif op == "review":
            target = self._ready[offer]
            path = f"/api/audit/{target.subject}/feedback"
            reply = self._send(op, "POST", path, person, {"rating": "up"})
            evidence.rated(person, target, reply.json())
        elif op == "retry":
            reply = self._send(
                op,
                "POST",
                self._path,
                person,
                engine.message(1000 + n, "auto", False),
                f"e7-mixed-{n}",
            )
            evidence.replayed(self._ready[offer], reply.json())
        elif op == "proof":
            target = self._ready[offer]
            reply = self._send(op, "GET", receipt_url(target.subject), person)
            evidence.take()
            evidence.signed(target, reply.content)
        elif op == "registry":
            name = f"Synthetic mixed site {n}"
            reply = self._send(op, "POST", "/api/registry/sites", person, {"name": name})
            evidence.registered(person, name, reply.json())
        elif op == "hold":
            reason = f"Synthetic hold {n}"
            reply = self._send(op, "POST", "/api/holds", person, {"reason": reason})
            evidence.held(person, reason, reply.json())
        else:
            identity = self._holds[offer]
            reply = self._send(op, "DELETE", f"/api/holds/{identity}", person)
            require(not reply.content, "unexpected lift content")
            evidence.lifted(person, identity)
        return reply

    def dispatch(self, offer: Offer) -> Observation:
        """One predeclared slot. Failure invalidates this trial, even if caught by the caller."""
        require(self._active, "mixed trial inactive")
        self._active = False
        _check(offer)
        require(offer in self._offers, "undeclared or repeated mixed offer")
        n = self._offers.pop(offer)
        try:
            reply = self._dispatch(offer, n)
        except Exception:
            raise ValueError("mixed request evidence failed") from None
        self._counts[offer.operation] += 1
        self._active = True
        return Observation(
            offer.minute,
            offer.slot,
            offer.due_ns,
            offer.operation,
            offer.owner,
            self._sent,
            self._end,
            reply.status_code,
            True,
        )

    def _integrate(self) -> None:
        base.integrate(self._store, self._clone.engine)
        base.integrate(self._registry, self._clone.registry)

    def _check_usage(self, store: AuditStore) -> None:
        for org, calls in self._effects.calls.items():
            principal = person_id(_ISSUER, f"{org}-reviewer")
            require(
                store.principal_usage(principal) == store.org_usage(org).get("decisions") == calls,
                "unexpected mixed quota charges",
            )

    def finish(self) -> dict[str, int]:
        """Drain, close, verify the growing cuts independently and publish only fixed counts."""
        require(self._active and not self._offers, "incomplete mixed trial")
        self._active = False
        clone = self._clone
        self._integrate()
        self._serving.close()
        with (
            AuditStore(clone.target, phi=clone.engine.phi, read_only=True) as store,
            RegistryStore(clone.target, read_only=True) as registry,
        ):
            self._effects.reconcile(store)
            self._check_usage(store)
            checked = base._checked(store, clone.engine, clone.fixture["engine"])
            check_notes(clone.fixture["engine"], "verify", checked)
            require(store.phi_check()["ready"], "unreadable mixed input")
            peer = base._checked(registry, clone.registry, clone.fixture["registry"])
            end = checked["verified_events"], peer["verified_events"]
            require(end == tuple(self._effects.sizes), "wrong mixed end cuts")
            self._effects.check_heads(store)
        counts = self._counts
        report = {
            **{op: counts[op] for op in (*_WORK, *_PROBES)},
            "work": sum(counts[op] for op in _WORK),
            "probes": sum(counts[op] for op in _PROBES),
            "ready_decisions": counts["ready_decisions"],
            "ready_keys": counts["ready_keys"],
            "ready_holds": counts["ready_holds"],
            "ready_organizations": counts["ready_organizations"],
            "audited_reads": counts["audited_reads"],
            "probe_audited_reads": counts["probe_audited_reads"],
            "engine_start": clone.fixture["engine"]["events"],
            "registry_start": clone.fixture["registry"]["events"],
            "engine_ready": self._starting[0],
            "registry_ready": self._starting[1],
            "engine_end": end[0],
            "registry_end": end[1],
            **self._expiry,
        }
        require(all(type(n) is int and n >= 0 for n in report.values()), "invalid mixed counters")
        self._finished = True
        return report


@contextmanager
def mixed(
    clone: mounted.Copy, offers: Iterable[Offer], *, clock_ns: Callable[[], int] = time.monotonic_ns
) -> Iterator[Trial]:
    """One fresh mounted copy, one finite list of slots, one isolated process.

    Enter with a clean worker environment. We validate slots and the supplied copy
    before installing any of its settings. Call finish() inside the context.
    """
    declared = tuple(offers)
    for offer in declared:
        _check(offer)
    require(
        declared and len({(o.minute, o.slot) for o in declared}) == len(declared),
        "missing or duplicate mixed slots",
    )
    _starting_copy(clone)
    now = max(clone.engine.now, clone.registry.now)
    settings = {
        **clone.settings(),
        **_SETTINGS,
        "MENDARI_CONFIG_DIR": str(clone.folder / "config"),
        "MENDARI_CACHE_DIR": str(clone.folder / "cache"),
    }
    with (
        patch.dict(os.environ, settings),
        clock.override(
            utc=lambda: now, monotonic=time.monotonic, chain_uses_clock=True, process_wide=True
        ),
        patch.dict(idempotency._NOW_MS, {"sqlite": str(clock.epoch_ms())}),
        open(os.devnull, "w") as sink,
        ExitStack() as serving,
    ):
        with redirect_stdout(sink):
            trial = Trial(clone, declared, clock_ns, serving, sink)
        try:
            yield trial
            require(trial._finished, "finish the mixed trial")
        finally:
            trial._active = False
