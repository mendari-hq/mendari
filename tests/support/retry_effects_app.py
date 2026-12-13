# SPDX-License-Identifier: Apache-2.0
"""Disposable application fixtures for the keyed business-commit matrix."""

from __future__ import annotations

import socket
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.client import Answer, Client
from mendari.core.agent import load_agent
from mendari.core.idempotency import derived_key, key_hash
from mendari.evals import store_jobs
from mendari.hub import archive
from mendari.hub.client import RegistryClient
from mendari.hub.registry import RegistryStore, create_registry_app
from mendari.server import hub_routes, store_tests
from mendari.server.app import create_app
from mendari.server.security_log import InternalError
from tests.conftest import Registry, encrypted_store, message
from tests.support.chart_fixture import ORDERS_SERVICE, order_sign
from tests.support.contract_world import APP, RECIPES, TRIAGE, World, small_copy
from tests.support.retry_effects import AFTER, BEFORE, KEY, Case, CutReply, interrupt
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


@contextmanager
def application(case: Case, path: Path, patch: pytest.MonkeyPatch) -> Iterator[Application]:
    patch.setattr(socket, "create_connection", _offline)
    patch.setattr(socket, "getaddrinfo", _offline)
    patch.setattr(httpx.HTTPTransport, "handle_request", _offline)
    target = str(path / "effect.db")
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
        with World("memberships", path, patch) as world, encrypted_store(world.db) as store:
            app = _engine(case, world, store)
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

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert _operation(request.method, request.url.path) == self.case.call.route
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
    keys: list[Body]
    parts: list[Body]
    others: list[Body]
    usage: int


def snapshot(case: Case, app: Application) -> State:
    with app.store._db.snapshot() as db:
        events = db.all(f"SELECT event FROM {case.chain} ORDER BY seq")
        count = db.all(f"SELECT COUNT(*) AS n FROM {case.count}")[0]["n"] if case.count else 0
        all_keys = db.all(f"SELECT * FROM {case.keys}")
        keys = [k for k in all_keys if k["route"] == case.call.operation]
        others = [k for k in all_keys if k["route"] != case.call.operation]
        parts = db.all("SELECT * FROM idempotency_parts ORDER BY part")
        usage = sum(row["calls"] for row in db.all("SELECT calls FROM usage_ledger"))
        if case.registry:
            assert not db.all("SELECT * FROM idempotency_keys")
        return State(tuple(row["event"] for row in events), count, keys, parts, others, usage)


def check_progress(case: Case, start: State, state: State, progress: int) -> None:
    """Require the exact durable prefix even while the first request is still unanswered."""
    total = 2 if case.part is not None else 1
    added = state.events[len(start.events) :]
    assert state.events[: len(start.events)] == start.events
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
        assert added.count("input.read") in (3, 6), added
        added = added[added.count("input.read") :]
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
    if not state.keys:
        assert progress == 0 and not state.parts
        return
    (key,) = state.keys
    assert key["route"] == case.call.operation
    assert key["state"] in (
        {"committed"} if progress == total else {"reserved", "released", "partial"}
    )
    assert key["status"] == (case.call.status if progress == total else None)
    if case.part is not None:
        ids = key["ids"].split()[:2]
        assert len(set(ids)) == key["parts"] == 2
        assert [(p["part"], p["id"], p["state"]) for p in state.parts] == [
            (n, ident, "committed" if n < progress else "reserved") for n, ident in enumerate(ids)
        ]
    else:
        assert not state.parts


def exercise(case: Case, point: str, path: Path, patch: pytest.MonkeyPatch) -> None:
    with application(case, path, patch) as app:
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

            first = None
            with interrupt(session, case, point, secret):
                try:
                    first = send()
                except CutReply as lost:
                    assert lost.args == (point,)
                except InternalError as redacted:
                    assert redacted.args == (CutReply.__name__,)
            assert len(relay.sent) == 1
            total = 2 if case.part is not None else 1
            progress = (case.part or 0) + int(point == AFTER)
            if case.name == "advance_job" and point == BEFORE:
                assert first and first.body["done"] == 1
                progress = 1
            else:
                assert first is None
            cut = snapshot(case, app)
            check_progress(case, start, cut, progress)
            if cut.keys and cut.keys[0]["state"] == "reserved":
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
                            tuple(
                                lease[k]
                                for k in ("org", "principal", "key_hash", "claim", "generation")
                            ),
                        )
                        assert changed == [{"generation": lease["generation"]}]
            answer = send()
            assert answer.status == case.call.status and answer.replayed == (progress == total)
            final = snapshot(case, app)
            check_progress(case, start, final, total)
            if progress == total:
                assert cut == final
            (key,) = final.keys
            assert key["key_hash"] == key_hash(secret, key["org"], key["principal"], KEY)
            if cut.keys:
                assert key["fingerprint"] == cut.keys[0]["fingerprint"]
            again = send()
            assert again.replayed and again.status == case.call.status
            assert snapshot(case, app) == final
            check_reply(case, app, key, answer, again)
            assert app.store.verify()["ok"]
            if app.registry:
                assert app.registry.verify()["ok"]
