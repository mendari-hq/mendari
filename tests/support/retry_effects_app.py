# SPDX-License-Identifier: Apache-2.0
"""Disposable application fixtures for the keyed business-commit matrix."""

from __future__ import annotations

import socket
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore, Decision
from mendari.client import Answer, Client
from mendari.core.agent import load_agent
from mendari.core.idempotency import derived_key, key_hash
from mendari.errors import StoreBusy
from mendari.evals import store_jobs
from mendari.hub import archive
from mendari.hub.client import RegistryClient
from mendari.hub.registry import RegistryStore, create_registry_app
from mendari.server import hub_routes, store_tests
from mendari.server.app import create_app
from mendari.server.idempotency import ROUTES
from mendari.server.security_log import InternalError
from mendari.standards import cds_hooks
from tests.conftest import Registry, encrypted_store, message
from tests.support import contract_world
from tests.support.chart_fixture import ORDERS_SERVICE, order_sign
from tests.support.contract_world import APP, ORG, RECIPES, TRIAGE, World, small_copy
from tests.support.retry_effects import BEFORE, KEY, SENT, Case, CutReply, Result, interrupt
from tests.support.retry_effects_replies import check_reply
from tests.test_backend_services import EC_KEY, RSA_KEY
from tests.test_cds_decision_replay import orders
from tests.test_client_contract import Dropping, _operation
from tests.test_registry_mount import served, sign_in_on
from tests.test_registry_retries import prepare
from tests.test_registry_retry_client import arguments
from tests.test_registry_review import REVIEW, REVIEW_ORG, review_org

Body = dict[str, Any]
REGISTRY_URL = "https://registry.example.test"


@dataclass
class Application:
    http: TestClient
    store: AuditStore
    args: Body
    auth: Body = field(default_factory=dict)
    registry: RegistryStore | None = None
    measured: list[Body] = field(default_factory=list)
    fetched: list[str] = field(default_factory=list)
    ehr_reads: list[httpx.Request] = field(default_factory=list, repr=False)
    service_keys: list[str] = field(default_factory=list, repr=False)


def _offline(*args: Any, **kwargs: Any) -> None:
    pytest.fail("effect matrix attempted a network request")


@contextmanager
def _publisher(tmp_path: Path, patch: pytest.MonkeyPatch, fetched: list[str]) -> Iterator[None]:
    """Use the real signed archive and pull verification against a second in-process app."""
    remote = tmp_path / "publisher.db"
    with RegistryStore(remote) as operator, TestClient(create_registry_app(remote)) as http:
        private, public = archive.generate_key()
        publisher = Registry(http, "", archive.load_private_key(private), operator)
        token = publisher.namespace("acme")
        added = http.post(
            "/v1/namespaces/acme/keys",
            json={"public_pem": public.decode()},
            headers={"authorization": f"Bearer {token}"},
        )
        assert added.status_code == 201
        agent = load_agent(small_copy(tmp_path, "acme/synthetic"))
        assert publisher.publish(agent, token=token).status_code == 201
        relay = Dropping(http)

        def get(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET" and str(request.url).startswith(REGISTRY_URL + "/")
            fetched.append(request.url.path)
            return relay.handle_request(request)

        patch.setattr(
            hub_routes,
            "RegistryClient",
            partial(RegistryClient, transport=httpx.MockTransport(get)),
        )
        yield


def _engine(case: Case, world: World, store: AuditStore) -> Application:
    """Use the contract's prerequisites, but invoke the public SDK on every attempt."""
    name = case.name
    made: Body
    if name == "decide":
        made = {"json": {"case": message("A synthetic refill request.")}}
    elif name == "acknowledge_notice":
        made = {"headers": world.caller("reviewer")}
        if not case.events:
            assert world.ask("reviewer", "POST", case.call.route[1])["acknowledged"]
    elif name == "pull_agent":
        made = {"json": {"ref": "acme/synthetic"}}
    elif name in ("register_client", "replace_client_keys", "revoke_client"):
        body = {
            "name": "synthetic",
            "role": "service",
            "scope": "system/*.rs",
            "jwks": {"keys": [EC_KEY.jwk]},
        }
        made = {"json": body}
        if name != "register_client":
            registered = world.ask("admin", "POST", "/api/auth/clients", json=body)
            ident = registered["client_id"]
            store.issue_token(ident, "system/*.rs", 300)
            made = {"path": {"client_id": ident}}
            if name == "replace_client_keys":
                made["json"] = {"jwks": {"keys": [RSA_KEY.jwk]}}
    else:
        made = RECIPES[case.call.operation](world)
    headers = made.get("headers") or world.headers_for(*case.call.route)
    params = dict(made.get("path", {}))
    if "{namespace}/{name}" in case.call.operation:
        namespace = params.pop("namespace", TRIAGE[0])
        params["agent_id"] = namespace + "/" + params.pop("name", TRIAGE[1])
    body = made.get("json", {})
    if name == "upload_archive":
        body = {"archive": made["content"]}
    elif name == "upload_part":
        body = {"data": made["content"]}
    elif name == "decide_fhir":
        body = {"data": body}
    elif name == "fhir_decide":
        agent, data = body["parameter"]
        body = {"agent_id": agent["valueString"], "data": data["resource"]}
    elif name == "card_feedback":
        body = {"items": body["feedback"]}
    elif name == "smart_decide":
        launch = world.ask(headers, "GET", "/api/smart/session")
        return Application(
            world.client,
            store,
            {
                **body,
                "launch_cookie": headers["cookie"],
                "launch_id": launch["launch_id"],
            },
        )
    joining = name in ("request_access", "accept_invitation")
    org = (
        None
        if joining
        else next(org for (_, org), caller in world.callers.items() if caller == headers)
    )
    auth = {
        "session_cookie": headers["cookie"],
        "organization": org,
        "joining_only": joining,
    }
    return Application(world.client, store, {**params, **body}, auth)


def _loopback(target: str) -> str:
    """The CI service is published on IPv4 loopback. Avoid driver DNS inside the fixture."""
    parts = urlsplit(target)
    if parts.hostname != "localhost":
        return target
    prefix, separator, _ = parts.netloc.rpartition("@")
    port = "" if parts.port is None else f":{parts.port}"
    return parts._replace(netloc=f"{prefix}{separator}127.0.0.1{port}").geturl()


@contextmanager
def _database(backend: str, path: Path) -> Iterator[str]:
    from tests.conftest import POSTGRES_URL, postgres_target
    from tests.test_idempotency import POOLER_URL, pooled_database

    if backend == "sqlite":
        yield str(path / "effect.db")
        return
    if backend not in ("postgres", "pooler") or not POSTGRES_URL:
        raise ValueError("the requested application trial needs a disposable Postgres fixture")
    if backend == "pooler" and not POOLER_URL:
        raise ValueError("the requested application trial needs a transaction pooler")
    with pooled_database() if backend == "pooler" else postgres_target() as target:
        yield _loopback(target)


@contextmanager
def application(
    case: Case, path: Path, patch: pytest.MonkeyPatch, target: str
) -> Iterator[Application]:
    # Restore the resolver before the test framework removes its database.
    with patch.context() as isolation:
        isolation.setattr(socket, "create_connection", _offline)
        isolation.setattr(socket, "getaddrinfo", _offline)
        isolation.setattr(httpx.HTTPTransport, "handle_request", _offline)
        with _application(case, path, patch, target) as running:
            yield running


@contextmanager
def _application(
    case: Case, path: Path, patch: pytest.MonkeyPatch, target: str
) -> Iterator[Application]:
    if case.registry:
        sign_in_on(patch)
        patch.setenv("MENDARI_REGISTRY", "on")
        patch.setenv("MENDARI_REGISTRY_REVIEW_ORG", REVIEW_ORG)
        review_org(target)
        with served(target, path) as registry, encrypted_store(target) as store:
            req = prepare(registry, case.name, patch)
            auth = {
                "session_cookie": req.headers["cookie"],
                "organization": REVIEW_ORG if req.path.startswith(REVIEW) else "acme",
            }
            yield Application(
                registry.http, store, arguments(case.name, req), auth, registry.registry
            )
    elif case.name == "cds_invoke":
        twin = order_sign(path / "agents")
        with (
            TestClient(create_app(db_path=target, agents_paths=[twin])) as http,
            AuditStore(target) as store,
        ):
            yield Application(
                http, store, {"service_id": ORDERS_SERVICE.split("/")[-1], "request": orders(2)}
            )
    else:
        if case.call.route[1].startswith("/api/store/"):
            patch.setenv("MENDARI_AGENT_STORE", "on")
        if case.call.route[1].startswith("/api/auth/clients"):
            patch.setenv("MENDARI_BACKEND_SERVICES", "on")
        if case.name == "pull_agent":
            patch.setenv("MENDARI_REGISTRY_URL", REGISTRY_URL)
        service_keys: list[str] = []
        if case.name == "smart_decide":
            mock_service = contract_world.replayed

            def counted(provider: Any, request: httpx.Request) -> httpx.Response:
                service_keys.append(request.headers["idempotency-key"])
                return mock_service(provider, request)

            patch.setattr(contract_world, "replayed", counted)
        with (
            World("memberships", path, patch, target=target) as world,
            encrypted_store(world.db) as store,
        ):
            app = _engine(case, world, store)
            world.ehr.requests.clear()
            app.ehr_reads, app.service_keys = world.ehr.requests, service_keys
            if case.name == "advance_job":
                patch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
            if case.name == "test_version":
                run = store_tests._execute

                def observed(*args: Any, **kwargs: Any) -> Body:
                    result = run(*args, **kwargs)
                    app.measured.append(result)
                    return result

                patch.setattr(store_tests, "_execute", observed)
            if case.name == "pull_agent":
                with _publisher(path, patch, app.fetched):
                    yield app
            else:
                yield app


class Pending(Exception):
    """A live, interrupted reservation. Never let the client poll it for minutes."""


class Relay:
    def __init__(self, case: Case, app: Application) -> None:
        self.case = case
        self.transport = Dropping(app.http)
        self.sent: list[tuple[str, bytes]] = []
        self.route: tuple[str, str] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.route = _operation(request.method, request.url.path)
        assert self.route == self.case.call.route
        assert request.headers.get_list("idempotency-key") == [KEY]
        self.sent.append((str(request.url), request.content))
        assert self.sent[0] == self.sent[-1]
        response = self.transport.handle_request(request)
        if response.status_code == 409 and "retry-after" in response.headers:
            assert 0 < int(response.headers["retry-after"]) <= 30
            raise Pending
        assert response.status_code == self.case.call.status, (self.case.name, response.status_code)
        expected = (
            ""
            if self.case.call.status == 204
            else "application/fhir+json"
            if self.case.name == "fhir_decide"
            else "application/json"
        )
        assert response.headers.get("content-type", "").split(";")[0] == expected
        assert "set-cookie" not in response.headers or "idempotent-replayed" not in response.headers
        return response


@dataclass(frozen=True)
class State:
    events: tuple[str, ...]
    count: int
    keys: list[Body] = field(repr=False)
    parts: list[Body] = field(repr=False)
    others: list[Body] = field(repr=False)
    hashes: tuple[str, ...] = field(repr=False)
    usage: list[Body] = field(repr=False)
    business: list[Body] = field(repr=False)


def snapshot(case: Case, app: Application) -> State:
    with app.store._db.snapshot() as db:
        events = db.all(f"SELECT event, hash FROM {case.chain} ORDER BY seq")
        count = db.all(f"SELECT COUNT(*) AS n FROM {case.count}")[0]["n"] if case.count else 0
        all_keys = db.all(f"SELECT * FROM {case.keys}")
        keys = [k for k in all_keys if k["route"] == case.call.operation]
        others = [k for k in all_keys if k["route"] != case.call.operation]
        parts = db.all(f"SELECT * FROM {case.children} ORDER BY part")
        usage = db.all("SELECT * FROM usage_ledger")
        business = db.all(f"SELECT * FROM {case.count.split()[0]}") if case.count else []
        if case.call.route[1].startswith("/api/store/"):
            usage += db.all("SELECT * FROM store_usage")
        if case.registry:
            assert not db.all("SELECT * FROM idempotency_keys")
            assert not db.all("SELECT * FROM idempotency_parts")
        return State(
            tuple(row["event"] for row in events),
            count,
            keys,
            parts,
            others,
            tuple(row["hash"] for row in events),
            usage,
            business,
        )


def check_progress(
    case: Case, start: State, state: State, progress: int, *, attempts: int = 1
) -> None:
    """Require the exact durable prefix even while the first request is still unanswered."""
    total = 2 if case.part is not None else 1
    added = state.events[len(start.events) :]
    assert state.hashes[: len(start.hashes)] == start.hashes
    if progress == 0:
        assert state.business == start.business, case.name
    if case.name in (
        "decide",
        "decide_fhir",
        "fhir_decide",
        "smart_decide",
        "cds_invoke",
        "evaluate",
    ):
        assert added[0] == "deployment.recorded"
        added = added[1:]
    if case.name == "build_improvement":
        reads = ("input.read",) * (3 * attempts)
        assert added[: len(reads)] == reads, (added, attempts)
        added = added[len(reads) :]
    if case.name == "complete_upload":
        (consumption,) = state.others
        assert consumption["route"] == "store_upload.consume"
        assert (consumption["state"], consumption["status"]) == (
            ("committed", 201) if progress else ("reserved", None)
        )
    else:
        assert state.others == start.others
    assert added == case.events * progress, (case.name, added, case.events, progress)
    assert state.count == start.count + (case.change * progress // total if case.count else 0), (
        case.name,
        start.count,
        state.count,
        progress,
    )
    # Only an in-write claim or an unused access request may leave no key here.
    if progress == 0 and (
        ROUTES[case.call.route].policy == "in_write" or case.name == "request_access"
    ):
        assert not state.keys and not state.parts
        return
    (key,) = state.keys
    assert key["route"] == case.call.operation
    if progress == total:
        assert key["state"] == "committed"
    elif case.name == "cds_invoke":
        assert key["state"] in ("reserved", "partial")
    else:
        assert key["state"] == ("released" if case.name == "evaluate" else "reserved")
    assert key["status"] == (case.call.status if progress == total else None)
    if case.part is not None:
        ids = key["ids"].split()[:2]
        assert len(set(ids)) == key["parts"] == 2
        assert all(
            part[k] == key[k] for part in state.parts for k in ("org", "principal", "key_hash")
        )
        assert [(p["part"], p["id"], p["state"]) for p in state.parts] == [
            (n, ident, "committed" if n < progress else "reserved") for n, ident in enumerate(ids)
        ]
    else:
        assert key["parts"] == 1 and not state.parts


def _partial(send: Callable[[], Answer]) -> Body:
    """An actual HTTP 200 with a committed prefix and an undecided-order warning."""
    original = Decision.decide_fhir
    calls = []

    def yield_second(self: Decision, *args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs["focus"]["id"])
        if len(calls) == 2:
            raise StoreBusy("connection")
        return original(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as stop:
        stop.setattr(Decision, "decide_fhir", yield_second)
        answer = send()
    assert calls == ["draft-0", "draft-1"]
    assert not answer.replayed and answer.status == 200
    card, warning = answer.body["cards"]
    assert warning["summary"] == cds_hooks.NOT_DECIDED_SUMMARY and "suggestions" not in warning
    return dict(card)


def _expire(case: Case, app: Application, cut: State, send: Callable[[], Answer]) -> None:
    """Only after a real 409. Advance the live owner's lease, never the operation lifetime."""
    with pytest.raises(Pending):
        send()
    assert snapshot(case, app) == cut
    with app.store._db.session(exclusive=False, counter=True) as writer:
        leases = cut.keys + (cut.others if case.name == "complete_upload" else [])
        for lease in leases:
            assert lease["lease_until"] > 0 and lease["state"] == "reserved"
            changed = writer.all(
                "UPDATE idempotency_keys SET lease_until=0 WHERE org=? AND principal=? "
                "AND key_hash=? AND state='reserved' AND claim=? AND generation=? "
                "RETURNING generation",
                tuple(lease[k] for k in ("org", "principal", "key_hash", "claim", "generation")),
            )
            assert changed == [{"generation": lease["generation"]}]


def _replay_only(patch: pytest.MonkeyPatch) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> NoReturn:
        raise AssertionError("a committed replay attempted new work")

    patch.setattr(Decision, "decide", unexpected)
    patch.setattr(Decision, "decide_fhir", unexpected)
    patch.setattr(store_jobs.JobStore, "_slice", unexpected)
    patch.setattr(store_tests, "_execute", unexpected)
    patch.setattr(hub_routes, "fetch", unexpected)
    patch.setattr(AuditStore, "chain_input_reads", unexpected)


def exercise(
    case: Case,
    point: str,
    path: Path,
    patch: pytest.MonkeyPatch,
    *,
    partial_hook: bool = False,
    backend: str = "sqlite",
) -> Result:
    with _database(backend, path) as target, application(case, path, patch, target) as app:
        relay = Relay(case, app)
        secret = derived_key(app.store.phi.hash_key)
        with app.store._db.snapshot() as db:
            session = type(db)
        start = snapshot(case, app)
        assert not start.keys and not start.parts
        if case.name == "card_feedback":
            (hook,) = start.others
            assert (
                hook["route"] == "POST /cds-services/{service_id}" and hook["state"] == "committed"
            )
        else:
            assert not start.others
        with Client(APP, transport=httpx.MockTransport(relay), **app.auth) as client:

            def send() -> Answer:
                return case.call.method(client, key=KEY, **app.args)

            partial_card = None
            if partial_hook:
                assert case.part == 1
                partial_card = _partial(send)
                prefix = snapshot(case, app)
                check_progress(case, start, prefix, 1)
                (owner,) = prefix.keys
                assert owner["state"] == "partial" and owner["generation"] == 0
                assert partial_card["uuid"] == prefix.parts[0]["id"]
            first = None
            with interrupt(session, case, point, secret, backend=backend, target=target) as hits:
                try:
                    first = send()
                except CutReply as lost:
                    assert lost.args == (point,)
                except InternalError as redacted:
                    assert redacted.args == (CutReply.__name__,)
            (hit,) = hits
            assert len(relay.sent) == 1 + int(partial_hook)
            total = 2 if case.part is not None else 1
            progress = (case.part or 0) + int(point != BEFORE)
            if case.name == "advance_job" and point == BEFORE:
                assert first and first.body["done"] == 1
                progress = 1
            elif point == SENT:
                assert first is not None
            else:
                assert first is None
            cut = snapshot(case, app)
            check_progress(case, start, cut, progress)
            if hit.hashes:
                if point == BEFORE:
                    assert set(hit.hashes).isdisjoint(cut.hashes)
                else:
                    assert hit.hashes == cut.hashes[-len(hit.hashes) :]
            if partial_hook:
                assert cut.keys[0]["generation"] == 1
                assert cut.parts[0] == prefix.parts[0]
            if case.name == "complete_upload":
                assert cut.others[0]["principal"] == "internal:upload:" + app.args["upload_id"]
            reads_at_cut = len(app.ehr_reads)
            if cut.keys and cut.keys[0]["state"] == "reserved":
                _expire(case, app, cut, send)
            if progress == total:
                _replay_only(patch)
            answer = send()
            assert answer.status == case.call.status and answer.replayed == (progress == total)
            final = snapshot(case, app)
            check_progress(case, start, final, total, attempts=1 + int(progress < total))
            if case.name == "pull_agent":
                assert any(p.endswith("/archive") for p in app.fetched)
            if case.name == "test_version":
                assert len(app.measured) == 1 + int(point == BEFORE)
            if partial_card is not None:
                assert answer.body["cards"][0] == partial_card
            if case.part is not None:
                assert [p["id"] for p in final.parts] == [p["id"] for p in cut.parts]
            if progress == total:
                assert cut == final
            (key,) = final.keys
            if app.auth.get("joining_only"):
                assert key["org"] == "@person"
            elif case.name == "smart_decide":
                assert key["org"] == ORG
            else:
                assert key["org"] == app.auth.get("organization", "default")
            assert key["key_hash"] == key_hash(secret, key["org"], key["principal"], KEY)
            if cut.keys:
                assert key["fingerprint"] == cut.keys[0]["fingerprint"]
                if progress < total:
                    assert key["ids"].split()[0] == cut.keys[0]["ids"].split()[0]
                    assert key["generation"] == cut.keys[0]["generation"] + 1
                    assert key["claim"] != cut.keys[0]["claim"]
            if progress < total:
                _replay_only(patch)
            again = send()
            assert again.replayed and again.status == case.call.status
            assert snapshot(case, app) == final
            check_reply(case, app, key, answer, again)
            if case.name == "smart_decide":
                attempts = 1 + int(point == BEFORE)
                assert reads_at_cut > 0 and len(app.ehr_reads) == attempts * reads_at_cut
                assert len(app.service_keys) == attempts and len(set(app.service_keys)) == 1
                assert sum(row["calls"] for row in cut.usage) == 1
                assert sum(row["calls"] for row in final.usage) == attempts
            if first is not None:
                assert not first.replayed or point == SENT
                check_reply(case, app, key, first, again)
            assert app.store.verify()["ok"]
            if app.registry:
                assert app.registry.verify()["ok"]
            assert relay.route is not None
            return Result(case.name, relay.route, point, hit)
