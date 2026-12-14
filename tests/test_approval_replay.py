# SPDX-License-Identifier: Apache-2.0
"""An approval, the revocation and an intervening grant are three distinct operations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import retrying
from mendari.client import Client
from mendari.core.audit import AuditStore
from mendari.server import recalls
from mendari.server.app import create_app
from tests.conftest import encrypt_mode, signed_in
from tests.support.registry import OUTSIDE_ID
from tests.test_client_contract import JSON_DROPS, URL, Dropping
from tests.test_governance import CLINICAL
from tests.test_registry_origin import _served


@pytest.mark.parametrize("kind", ["governance", "registry"])
def test_a_lost_approval_and_revoke_never_restore_an_earlier_grant(
    tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    ordinary = kind == "governance"
    body = {"reference": "synthetic decision", "approver": "reviewer"}
    if ordinary:
        app = TestClient(create_app(db_path=db_target))
        url = "/api/governance"
        body.update(agent_id=CLINICAL)
    else:
        monkeypatch.setattr(recalls, "fetch_yanks", lambda _: [])
        monkeypatch.setattr(recalls, "fetch_signs", lambda _: False)
        _, digest, _ = _served(tmp_path, monkeypatch)
        app = TestClient(create_app(db_path=db_target))
        url = "/api/registry-approvals"
        body.update(agent_id=OUTSIDE_ID, agent_digest=digest)
    post = {"Idempotency-Key": "grant"}
    revoke = {"Idempotency-Key": "revoke"}
    with app, AuditStore(db_target) as store:
        first = app.post(url, json=body, headers=post)
        assert first.status_code == 201, first.text
        earlier = first.json()
        path = f"{url}/{earlier['id']}"
        assert app.delete(path, headers=revoke).status_code == 204
        next_one = app.post(url, json=body, headers={"Idempotency-Key": "replacement"})
        assert next_one.status_code == 201 and next_one.json()["id"] != earlier["id"]
        repeat = app.post(url, json=body, headers=post)
        assert repeat.status_code == 201 and repeat.headers["Idempotent-Replayed"] == "true"
        assert repeat.json() == {**earlier, "replay": {"complete": True, "unavailable": {}}}
        lifted = app.delete(path, headers=revoke)
        assert lifted.status_code == 204 and lifted.content == b""
        assert lifted.headers["Idempotent-Replayed"] == "true"
        assert app.delete(path, headers={"Idempotency-Key": "different"}).status_code == 404
        assert (
            app.post(url, json={**body, "reference": "new reference"}, headers=post).status_code
            == 422
        )
        approvals = store.approvals() if ordinary else store.registry_approvals()
        assert [a["id"] for a in approvals if a["revoked_at"] is None] == [next_one.json()["id"]]
        assert store.verify()["ok"]
        with store._db.snapshot() as db:
            rows = db.all("SELECT ids, result_kind FROM idempotency_keys")
            assert len(rows) == 3 and "synthetic decision" not in str(rows)


def test_a_prior_approval_key_never_crosses_an_organization_or_removes_a_later_grant(
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "synthetic")
    encrypt_mode(monkeypatch)
    with TestClient(create_app(db_path=db_target)) as app, AuditStore(db_target) as store:
        sessions = {
            org: signed_in(store, role="admin", org=org, host="testserver")
            for org in ("first", "second")
        }
        values = []
        for org, credentials in sessions.items():
            response = app.post(
                "/api/governance",
                headers={**credentials, "Idempotency-Key": "grant"},
                json={"agent_id": CLINICAL, "reference": "synthetic"},
            )
            assert response.status_code == 201, response.text
            assert response.json()["org"] == org
            values.append(response.json()["id"])
        assert values[0] != values[1]
        assert (
            app.delete(
                f"/api/governance/{values[1]}",
                headers={**sessions["first"], "Idempotency-Key": "revoke"},
            ).status_code
            == 404
        )
        assert store.verify()["ok"]


@pytest.mark.parametrize("lost", JSON_DROPS)
@pytest.mark.parametrize("registry", [False, True])
def test_client_reuses_the_grant_key_after_a_dropped_response(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: str, registry: bool
) -> None:
    monkeypatch.setattr(retrying, "_pause", lambda _: None)
    path = "/api/governance"
    if registry:
        monkeypatch.setattr(recalls, "fetch_yanks", lambda _: [])
        monkeypatch.setattr(recalls, "fetch_signs", lambda _: False)
        _, digest, _ = _served(tmp_path, monkeypatch)
        path = "/api/registry-approvals"
    # Revocations return no body. Cut either before dispatch or after commit.
    revoke_loss = "before" if lost == "before" else "after"
    with TestClient(create_app(db_path=db_target)) as app, AuditStore(db_target) as store:
        plan = {("POST", path): [lost], ("DELETE", path + "/{approval_id}"): [revoke_loss]}
        transport = Dropping(app, plan)
        with Client(URL, transport=transport) as client:
            if registry:
                approval = client.approve_registry_agent(
                    OUTSIDE_ID, digest, "minutes", approver="reviewer", key="approval"
                )
                revoke = client.revoke_registry_approval
            else:
                approval = client.approve_automation(
                    CLINICAL, "minutes", days=20, approver="reviewer", key="approval"
                )
                revoke = client.revoke_approval
            assert approval.status == 201 and approval.replayed == (lost != "before")
            removed = revoke(approval.body["id"], key="revoke")
            assert removed.status == 204 and removed.replayed == (revoke_loss == "after")
            assert revoke(approval.body["id"], key="revoke").replayed
        assert [k for _, _, k in transport.sent] == ["approval"] * 2 + ["revoke"] * 3
        grants = store.registry_approvals() if registry else store.approvals()
        assert len(grants) == 1 and grants[0]["revoked_at"] is not None
        assert store.verify()["ok"]


def test_personal_session_is_bound_to_one_server_and_one_organization() -> None:
    asked = []

    def receive(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        assert request.headers["x-mendari-org"] == "first"
        assert request.headers["x-mendari-request"] == "1"
        assert request.headers["cookie"] == "__Host-mendari_session=" + "a" * 36
        assert "authorization" not in request.headers
        return httpx.Response(204)

    settings: dict[str, Any] = {
        "session_cookie": "__Host-mendari_session=" + "a" * 36,
        "organization": "first",
    }
    with Client(
        "https://engine.example", transport=httpx.MockTransport(receive), **settings
    ) as client:
        assert client.revoke_registry_approval("review").status == 204
    assert asked == ["/api/registry-approvals/review"]
    cases: list[tuple[str, dict[str, Any]]] = [
        ("http://engine.example", {}),
        ("https://engine.example", {"organization": None}),
        ("https://engine.example", {"session_cookie": "bad"}),
        ("https://engine.example", {"token": "other"}),
        ("https://engine.example", {"session_cookie": settings["session_cookie"] + "; extra=bad"}),
        ("https://engine.example", {"organization": "first\nsecond"}),
    ]
    for url, change in cases:
        with pytest.raises(ValueError):
            Client(url, **(settings | change))
