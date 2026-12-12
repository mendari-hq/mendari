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
from mendari.core.idempotency import KeyScope, derived_key, key_hash
from mendari.server.app import create_app
from mendari.server.auth import person_id
from tests.conftest import encrypted_store, member
from tests.test_backend_services import EC_KEY, RSA_KEY, on
from tests.test_client_contract import Dropping
from tests.test_written_routes import HTTPS, IDP, memberships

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


@pytest.mark.parametrize("cut", ["before", "after"])
def test_lost_credential_replies_recover_metadata_without_issuing_another_secret(
    admin: tuple[TestClient, AuditStore, dict[str, str]], cut: str
) -> None:
    app, store, who = admin
    transport = Dropping(
        app,
        {
            ("POST", "/api/auth/keys"): [cut],
            ("POST", "/api/auth/keys/{key_id}/rotate"): [cut],
            ("POST", "/api/auth/invitations"): [cut],
        },
    )
    address = "reader@example.org"
    with Client(
        HTTPS, session_cookie=who["cookie"], organization=ORG, transport=transport
    ) as client:
        key = client.create_api_key("observer", "viewer", days=5, key="issue")
        assert key.status == 201 and key.replayed == (cut == "after")
        original = key.body["id"]
        replacement = client.rotate_api_key(original, overlap_hours=0, key="rotate")
        assert replacement.status == 201 and replacement.body["replaces"]["id"] == original
        invitation = client.create_invitation(address, ["viewer"], key="invite")
        assert invitation.status == 201 and invitation.body["status"] == "open"
        assert client.revoke_api_key(replacement.body["id"]).status == 204
        assert client.revoke_invitation(invitation.body["id"]).status == 204
        for first, repeated, field in (
            (key, client.create_api_key("observer", "viewer", days=5, key="issue"), "key"),
            (replacement, client.rotate_api_key(original, overlap_hours=0, key="rotate"), "key"),
            (invitation, client.create_invitation(address, ["viewer"], key="invite"), "link"),
        ):
            assert (field in first.body) == (cut == "before")
            assert first.unavailable == ({field: "shown_once"} if cut == "after" else {})
            assert repeated.replayed and repeated.status == 201
            assert repeated.unavailable == {field: "shown_once"}
            assert not repeated.body["replay"]["complete"]
            assert field not in repeated.body and "token" not in repeated.body
            assert {k: v for k, v in repeated.body.items() if k != "replay"} == {
                k: v for k, v in first.body.items() if k not in ("replay", field)
            }
            if cut == "before":
                assert first.body[field].encode() not in repeated.content
    with store._db.session(exclusive=False) as db:
        assert db.one("SELECT COUNT(*) AS n FROM api_keys")["n"] == 2
        assert db.one("SELECT COUNT(*) AS n FROM invitations")["n"] == 1
        keys = str(db.all("SELECT * FROM idempotency_keys"))
    assert all(value not in keys for value in (address, "observer", "ohk_", "/invite#"))
    assert store.verify()["ok"]


@pytest.mark.parametrize("cut", ["before", "after"])
def test_a_backend_registration_or_replacement_key_never_repeats_a_key_change(
    admin: tuple[TestClient, AuditStore, dict[str, str]], cut: str
) -> None:
    app, store, who = admin
    transport = Dropping(
        app,
        {
            ("POST", "/api/auth/clients"): [cut],
            ("POST", "/api/auth/clients/{client_id}/keys"): [cut],
        },
    )
    public = {"keys": [EC_KEY.jwk]}
    new = {"keys": [RSA_KEY.jwk]}
    with Client(
        HTTPS, session_cookie=who["cookie"], organization=ORG, transport=transport
    ) as client:
        made = client.register_client("synthetic", "service", public, key="register")
        ident = made.body["client_id"]
        assert made.replayed == (cut == "after") and made.status == 201
        assert made.body["token_endpoint"].startswith(HTTPS)
        token, _ = store.issue_token(ident, "system/*.rs", 300)
        changed = client.replace_client_keys(ident, new, key="replace")
        assert changed.replayed == (cut == "after") and not store.access_token(token)
        assert changed.body["tokens_dropped"] == 1
        later, _ = store.issue_token(ident, "system/*.rs", 300, keys_version=1)
        same = client.replace_client_keys(ident, new, key="replace")
        assert same.replayed and same.body["tokens_dropped"] == 1 and store.access_token(later)
        assert client.revoke_client(ident).status == 204
        prior = client.register_client("synthetic", "service", public, key="register")
        assert prior.replayed and prior.body["client_id"] == ident
        assert prior.body["keys"] == made.body["keys"]
        assert not any(k in prior.body for k in ("jwks", "token"))
    assert store.verify()["ok"]


def test_a_changed_configuration_cannot_redirect_a_replayed_registration(
    admin: tuple[TestClient, AuditStore, dict[str, str]],
) -> None:
    app, store, who = admin
    keys = {"keys": [EC_KEY.jwk, RSA_KEY.jwk]}
    with Client(
        HTTPS, session_cookie=who["cookie"], organization=ORG, transport=Dropping(app)
    ) as client:
        made = client.register_client("integration", "service", keys, key="two-public-keys")
        ident = made.body["client_id"]
        changed = client.replace_client_keys(ident, keys, key="empty-before")
        assert changed.body["tokens_dropped"] == 0
        tokens = [store.issue_token(ident, "system/*.rs", 300, keys_version=1)[0] for _ in range(2)]
        assert all(store.access_token(token) for token in tokens)
        next_keys = {"keys": [RSA_KEY.jwk]}
        answer = client.replace_client_keys(ident, next_keys, key="drop-both")
        assert answer.body["tokens_dropped"] == 2
        assert all(store.access_token(token) is None for token in tokens)
        before = client.replace_client_keys(ident, keys, key="empty-before")
        assert before.replayed and before.body["tokens_dropped"] == 0
        assert before.body["keys"] == made.body["keys"]
    principal = person_id(IDP, "ops")
    scope = KeyScope(ORG, principal)
    hashed = key_hash(derived_key(store.phi.hash_key), ORG, principal, "two-public-keys")
    row = store.idempotency.look_up(scope, hashed)
    assert row is not None
    redirected = store.replay_client(row, "https://different.example/auth/token")
    assert redirected is not None
    assert "token_endpoint" not in redirected.body
    assert redirected.unavailable == {"token_endpoint": "not_kept"}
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
