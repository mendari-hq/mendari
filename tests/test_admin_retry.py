# SPDX-License-Identifier: Apache-2.0
"""A lost administrative 204 must not repeat the operation or disclose a secret."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.client import Client
from mendari.core import connections
from mendari.core.connections import ConnectionStore
from mendari.server.app import create_app
from tests.conftest import encrypted_store, member
from tests.test_backend_services import EC_KEY, on
from tests.test_client_contract import Dropping
from tests.test_written_routes import HTTPS, memberships

ORG = "north"
AGENT = "fixture/inbox"
OPS = {
    "clear_connection": ("/api/connections/{namespace}/{name}", "agent_connection.cleared"),
    "revoke_api_key": ("/api/auth/keys/{key_id}", "key.revoked"),
    "revoke_invitation": ("/api/auth/invitations/{invitation_id}", "invitation.revoked"),
    "revoke_client": ("/api/auth/clients/{client_id}", "client.revoked"),
    "remove_membership": ("/api/auth/members/{membership_id}", "membership.removed"),
}


@pytest.fixture
def admin(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, AuditStore, dict[str, str]]]:
    on(monkeypatch, public_url=HTTPS)
    memberships(monkeypatch)
    monkeypatch.setenv("MENDARI_AGENT_CONNECTIONS", "on")
    monkeypatch.setattr(
        connections,
        "admitted",
        lambda address, **kwargs: (address, "https://synthetic.example", connections.PUBLIC),
    )
    with (
        TestClient(create_app(db_path=db_target), base_url=HTTPS) as app,
        encrypted_store(db_target) as store,
    ):
        who = member(store, org=ORG, roles=["admin"], sub="ops")
        yield app, store, who


def fresh(store: AuditStore, operation: str) -> str:
    if operation == "clear_connection":
        ConnectionStore(store).set(
            ORG, AGENT, endpoint="https://synthetic.example/endpoint", by="ops", token="synthetic"
        )
        return AGENT
    if operation == "revoke_api_key":
        return str(
            store.create_api_key(name="viewer", role="viewer", org=ORG, created_by="ops")["id"]
        )
    if operation == "revoke_client":
        return str(
            store.register_client(
                name="integration",
                role="service",
                org=ORG,
                created_by="ops",
                scopes="system/*.rs",
                jwks=[EC_KEY.jwk],
            )["client_id"]
        )
    email = "synthetic@example.org"
    if operation == "revoke_invitation":
        return str(
            store.create_invitation(
                org=ORG,
                roles=["viewer"],
                created_by="ops",
                email=email,
            )["id"]
        )
    person = store.add_membership(org=ORG, roles=["viewer"], created_by="ops", email=email)
    # All of the pending membership's old invitations end on its first removal.
    store.create_invitation(org=ORG, roles=["viewer"], created_by="ops", email=email)
    return str(person["id"])


@pytest.mark.parametrize("operation", list(OPS))
@pytest.mark.parametrize("drop", ["before", "after"])
def test_admin_retries_preserve_a_later_replacement_and_return_only_the_original_status(
    admin: tuple[TestClient, AuditStore, dict[str, str]],
    operation: str,
    drop: str,
) -> None:
    app, store, who = admin
    template, kind = OPS[operation]
    transport = Dropping(app, {("DELETE", template): [drop]})
    old = fresh(store, operation)
    path = template.split("{", 1)[0] + old
    unauthorized = member(store, org=ORG, roles=["viewer"], sub="reader")
    assert app.delete(path, headers={**unauthorized, "Idempotency-Key": "once"}).status_code == 403
    with Client(
        HTTPS, session_cookie=who["cookie"], organization=ORG, transport=transport
    ) as client:
        remove = getattr(client, operation)
        first = remove(old, key="once")
        assert first.status == 204 and first.content == b"" and first.replayed == (drop == "after")
        replacement = fresh(store, operation)
        assert replacement != old or operation == "clear_connection"
        again = remove(old, key="once")
        assert again.status == 204 and again.replayed and again.content == b""
        assert [key for _, _, key in transport.sent] == ["once"] * 3
    with store._db.session(exclusive=False) as db:
        assert db.one("SELECT count(*) AS n FROM audit_events WHERE event = ?", (kind,))["n"] == 1
        (saved,) = db.all("SELECT ids,result_kind,status FROM idempotency_keys")
        assert saved["status"] == 204 and "synthetic" not in str(saved)
        if operation == "remove_membership":
            assert (
                db.one("SELECT COUNT(*) AS n FROM invitations WHERE revoked_at IS NULL")["n"] == 1
            )
    other = member(store, org="south", roles=["admin"], sub="ops")
    assert app.delete(path, headers={**other, "Idempotency-Key": "once"}).status_code == 404
    assert app.delete(template.split("{", 1)[0] + replacement, headers=who).status_code == 204
    assert store.verify()["ok"]


def test_revoking_an_active_client_stops_its_tokens_and_never_includes_them_in_a_retry(
    admin: tuple[TestClient, AuditStore, dict[str, str]],
) -> None:
    app, store, who = admin
    ident = fresh(store, "revoke_client")
    token, _ = store.issue_token(ident, "system/*.rs", 300)
    assert store.access_token(token)
    path = f"/api/auth/clients/{ident}"
    headers = {**who, "Idempotency-Key": "token-removal"}
    response = app.delete(path, headers=headers)
    assert response.status_code == 204 and not response.content
    assert store.access_token(token) is None
    retried = app.delete(path, headers=headers)
    assert retried.status_code == 204 and not retried.content
    assert retried.headers["Idempotent-Replayed"] == "true"
    with store._db.session(exclusive=False) as db:
        assert db.one("SELECT 1 FROM oauth_tokens WHERE client_id = ?", (ident,)) is None
        assert token not in str(db.all("SELECT * FROM idempotency_keys"))
    assert store.verify()["ok"]


def test_replaying_membership_removal_cannot_cancel_a_later_join(
    admin: tuple[TestClient, AuditStore, dict[str, str]],
) -> None:
    app, store, who = admin
    email = "member@example.org"
    original = store.add_membership(org=ORG, roles=["viewer"], created_by="ops", email=email)
    path = f"/api/auth/members/{original['id']}"
    hdr = {**who, "Idempotency-Key": "end-membership"}
    assert app.delete(path, headers=hdr).status_code == 204
    replacement = store.add_membership(org=ORG, roles=["viewer"], created_by="ops", email=email)
    assert app.delete(path, headers=hdr).status_code == 204
    assert app.delete(path, headers=who).status_code == 404
    assert app.delete(f"/api/auth/members/{replacement['id']}", headers=hdr).status_code == 422
    assert store.remove_membership(replacement["id"], org=ORG, removed_by="operator")
    assert store.verify()["ok"]
