# SPDX-License-Identifier: Apache-2.0
"""One synthetic ASGI request in a fresh interpreter. Never unwind the selected transaction."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari.client import OPERATIONS
from mendari.core import db, failpoints
from mendari.core.db import SqliteSession, Write, Writes
from mendari.core.idempotency import derived_key, key_hash
from mendari.evals import store_jobs
from mendari.hub.client import RegistryClient
from mendari.hub.registry import create_registry_app
from mendari.server import hub_routes, store_tests
from mendari.server.app import create_app
from tests import conftest
from tests.support import contract_world
from tests.support.contract_world import World
from tests.support.retry_effects import AFTER, BEFORE, CASES, KEY, Case, inventory, selected
from tests.support.retry_effects_app import REGISTRY_URL, Body, _offline
from tests.test_client_contract import Dropping, _operation
from tests.test_registry_mount import served, sign_in_on
from tests.test_registry_review import REVIEW_ORG, signing_key

EXIT = {BEFORE: 81, AFTER: 82}


def synthetic(path: Path, patch: pytest.MonkeyPatch) -> None:
    """Give the two interpreters identical, test-only encryption and hashing material."""
    for name, value, encoded in (
        ("PHI_KEY", bytes(range(32)), "PHI_KEY_B64"),
        ("INPUT_HASH_KEY", bytes(range(32, 64)), "HASH_KEY_B64"),
    ):
        patch.setattr(conftest, name, value)
        patch.setattr(conftest, encoded, base64.b64encode(value).decode())
    for name in (
        "RATE_LIMITS",
        "REGISTRY_RATE_LIMITS",
        "REGISTRY_REGRESSION",
        "NOTICE_ACKNOWLEDGEMENT",
    ):
        patch.setenv("MENDARI_" + name, "off")
    patch.setenv("MENDARI_PHI_MODE", "off")
    patch.setenv("MENDARI_CONFIG_DIR", str(path / "config"))
    patch.setenv("MENDARI_CACHE_DIR", str(path / "cache"))
    patch.setattr(socket, "create_connection", _offline)
    patch.setattr(socket, "getaddrinfo", _offline)
    patch.setattr(httpx.HTTPTransport, "handle_request", _offline)


def wire(request: httpx.Request) -> Body:
    return {
        "method": request.method,
        "url": str(request.url),
        "headers": request.headers.multi_items(),
        "body": base64.b64encode(request.content).decode(),
    }


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def owner(key: Body) -> str:
    return digest(
        [key[k] for k in ("org", "principal", "key_hash", "fingerprint", "claim", "generation")]
    )


class Existing(World):
    def caller(self, *roles: str, org: str | None = None) -> dict[str, str]:
        # The parent already created the operator organization and authenticated the caller.
        assert roles == ("admin",) and org is None
        return {}


@contextmanager
def _app(case: Case, path: Path, patch: pytest.MonkeyPatch, seen: Body) -> Iterator[TestClient]:
    target = path.parent / "effect.db"
    assert target.is_file()
    if case.registry:
        sign_in_on(patch)
        signing_key(patch)
        patch.setenv("MENDARI_REGISTRY", "on")
        patch.setenv("MENDARI_REGISTRY_REVIEW_ORG", REVIEW_ORG)
        with served(str(target), path) as registry:
            yield registry.http
        return
    if case.name == "cds_invoke":
        patch.setenv("MENDARI_CDS_SANDBOX", "1")
        twin = path.parent / "agents" / "chart-orders"
        with TestClient(create_app(db_path=target, agents_paths=[twin])) as http:
            yield http
        return
    if case.call.route[1].startswith("/api/store/"):
        patch.setenv("MENDARI_AGENT_STORE", "on")
    if case.call.route[1].startswith("/api/auth/clients"):
        patch.setenv("MENDARI_BACKEND_SERVICES", "on")
    if case.name == "advance_job":
        patch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    if case.name == "smart_decide":
        replay = contract_world.replayed

        def counted(provider: Any, request: httpx.Request) -> httpx.Response:
            assert "service" not in seen
            seen["service"] = digest(request.headers["idempotency-key"])
            return replay(provider, request)

        patch.setattr(contract_world, "replayed", counted)
    if case.name == "test_version":
        run = store_tests._execute

        def measured(*args: Any, **kwargs: Any) -> Body:
            result = run(*args, **kwargs)
            assert "measured" not in seen
            # Only the pass flags and aggregates cross back, never a test's inputs.
            proposed = result["proposed"]
            seen["measured"] = {
                "digest": result["digest"],
                "passed": result["passed"],
                "failed": result["failed"],
                "cases": [c["passed"] for c in result["cases"]],
                "proposed": None
                if proposed is None
                else {k: proposed[k] for k in ("passed", "failed")},
            }
            return result

        patch.setattr(store_tests, "_execute", measured)
    if case.name == "pull_agent":
        patch.setenv("MENDARI_REGISTRY_URL", REGISTRY_URL)
    with Existing("memberships", path, patch, target=str(target)) as world:
        if case.name == "smart_decide":
            # FakeEhr keeps issuance in memory. This is its first synthetic launch, issued
            # in the parent. The server must still open and validate the sealed launch.
            assert not world.ehr.tokens
            world.ehr.tokens.add(f"{world.ehr.token_prefix}-0")
            seen["ehr"] = world.ehr.requests
        if case.name != "pull_agent":
            yield world.client
            return
        # Serve the parent's signed archive, including the same publisher identity.
        with TestClient(create_registry_app(path.parent / "publisher.db")) as remote:
            relay = Dropping(remote)

            def get(request: httpx.Request) -> httpx.Response:
                assert request.method == "GET" and str(request.url).startswith(REGISTRY_URL + "/")
                if request.url.path.endswith("/archive"):
                    seen["archive"] = True
                return relay.handle_request(request)

            patch.setattr(
                hub_routes,
                "RegistryClient",
                partial(RegistryClient, transport=httpx.MockTransport(get)),
            )
            yield world.client


def _arm(case: Case, point: str, patch: pytest.MonkeyPatch, seen: Body) -> None:
    secret = derived_key(b"" if case.name == "cds_invoke" else conftest.INPUT_HASH_KEY)
    original = SqliteSession.commit_with

    def guarded(
        session: SqliteSession, inserts: Sequence[Write] | Writes, returning: str
    ) -> list[Body]:
        plan, _ = session._planned(inserts, returning)
        if not selected(case, plan, secret):
            return original(session, inserts, returning)

        def stop(name: str, context: Mapping[str, Any]) -> None:
            # The same connection can see the guard on both sides, including before COMMIT.
            main = session.connection.execute("PRAGMA database_list").fetchone()
            assert main["name"] == "main"
            assert Path(main["file"]).samefile(Path.home().parent / "effect.db")
            (record,) = session.connection.execute(
                f"SELECT * FROM {case.keys} WHERE route=?", (case.call.operation,)
            )
            key = dict(record)
            assert key["key_hash"] == key_hash(secret, key["org"], key["principal"], KEY)
            assert (key["state"], key["status"]) == ("committed", case.call.status)
            assert not db.BYTES_OVER
            events = [
                fields for w in plan.writes if w.table == case.chain for _, _, fields in w.pinned()
            ]
            if "ehr" in seen:
                seen["ehr"] = len(seen["ehr"])
            if case.count:
                count = session.connection.execute(f"SELECT COUNT(*) FROM {case.count}")
                seen["business_count"] = count.fetchone()[0]
            proof = {
                **seen,
                "pid": os.getpid(),
                "point": name,
                "started": session.commit_started,
                "committed": session.committed,
                "in_transaction": session.connection.in_transaction,
                "fenced": session.fenced,
                "guard": plan.guard,
                "tables": [w.table for w in plan.writes],
                "counts": session.counts,
                "expected": [w.count for w in plan.writes],
                "events": [event["event"] for event in events],
                "hashes": [event["hash"] for event in events],
                "owner": owner(key),
                "row": digest(key),
            }
            payload = json.dumps(proof).encode()
            written = os.write(1, payload)
            os._exit(EXIT[name] if written == len(payload) else 83)

        with failpoints.install({point: stop}):
            return original(session, inserts, returning)

    patch.setattr(SqliteSession, "commit_with", guarded)


def main() -> None:
    sys.stdout = sys.stderr  # reserve descriptor 1 for the one unbuffered boundary record
    point, sent = json.load(sys.stdin)
    assert point in EXIT
    request = httpx.Request(
        sent["method"],
        sent["url"],
        headers=sent["headers"],
        content=base64.b64decode(sent["body"], validate=True),
    )
    assert request.headers.get_list("idempotency-key") == [KEY]
    route = _operation(request.method, request.url.path)
    case = inventory(CASES)[OPERATIONS[route]]
    seen = {"route": route, "request": digest(wire(request))}
    path = Path.home()
    with pytest.MonkeyPatch.context() as patch:
        synthetic(path, patch)
        with _app(case, path, patch, seen) as app:
            _arm(case, point, patch, seen)
            result = Dropping(app).handle_request(request)
            raise AssertionError(f"missed {case.name} at {point}, returned {result.status_code}")


if __name__ == "__main__":
    main()
