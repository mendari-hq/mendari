# SPDX-License-Identifier: Apache-2.0
"""Person-scoped joins survive a lost answer, an organization switch and a masked request."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.client import Client
from mendari.core import accounts, idempotency
from mendari.server.auth import person_id
from tests.conftest import member
from tests.test_admin_retry import ORG
from tests.test_admin_retry import admin as admin
from tests.test_client_contract import JSON_DROPS, Dropping
from tests.test_written_routes import HTTPS, IDP

ASK = "/api/auth/access-requests"
ACCEPT = "/api/auth/invitations/accept"
EMAIL = "join@example.org"


@pytest.mark.parametrize("cut", JSON_DROPS)
def test_a_join_key_is_the_persons_even_when_they_act_for_someone_else(
    admin: tuple[TestClient, AuditStore, dict[str, str]], cut: str
) -> None:
    app, store, _ = admin
    person = member(store, org=None, sub="new", email=EMAIL)
    transport = Dropping(app, {("POST", ASK): [cut], ("POST", ACCEPT): [cut]})
    token = store.create_invitation(org=ORG, email=EMAIL, created_by="ops", roles=["viewer"])[
        "token"
    ]
    with Client(
        HTTPS, session_cookie=person["cookie"], joining_only=True, transport=transport
    ) as client:
        asked = client.request_access(ORG, key="join")
        assert asked.status == 202 and asked.replayed == (cut != "before")
        assert asked.body["requested"] is True and asked.body["org"] == ORG
        assert len(store.access_requests(ORG)) == 1
        accepted = client.accept_invitation(token, key="accept")
        assert accepted.status == 200 and accepted.replayed == (cut != "before")
        if cut == "before":
            assert accepted.body["selected"] is True
        else:
            assert "selected" not in accepted.body and accepted.unavailable == {
                "selected": "not_kept"
            }
        assert accepted.body["org"] == ORG and accepted.body["roles"] == ["viewer"]
        assert store.access_requests(ORG) == []
        assert client.request_access(ORG, key="join").replayed
        with pytest.raises(ValueError, match="joining"):
            client.remove_membership("another", key="private")
    same = member(store, org="west", roles=["reviewer"], sub="new", email=EMAIL)
    hdr = {**same, "Idempotency-Key": "accept"}
    before = store.verify()["head"]
    reply = app.post(ACCEPT, json={"token": token}, headers=hdr)
    assert reply.status_code == 200 and reply.headers["Idempotent-Replayed"] == "true"
    assert reply.json()["replay"]["unavailable"] == {"selected": "not_kept"}
    assert "selected" not in reply.json() and "set-cookie" not in reply.headers
    assert app.get("/api/auth/me", headers=same).json()["principal"]["org"] == "west"
    assert store.verify()["head"] == before
    with store._db.snapshot() as db:
        rows = db.all("SELECT * FROM idempotency_keys")
    assert len(rows) == 2
    assert not any(accounts.is_org_id(row["org"]) for row in rows)
    assert all(row["principal"] == person_id(IDP, "new") for row in rows)
    assert all(x not in json.dumps(rows, default=str) for x in (token, EMAIL))


def test_a_request_that_discloses_nothing_cannot_create_access_later(
    admin: tuple[TestClient, AuditStore, dict[str, str]],
) -> None:
    app, store, _ = admin
    person = member(store, org=None, sub="visitor")
    another = member(store, org=None, sub="other")
    payload = {"org": "later"}
    headers = {**person, "Idempotency-Key": "ask"}
    first = app.post(ASK, json=payload, headers=headers)
    assert first.status_code == 202 and first.json() == {**payload, "requested": True}
    store.create_organization(org="later", name="Later", created_by="ops")
    assert app.post(ASK, json=payload, headers=headers).headers["Idempotent-Replayed"] == "true"
    assert app.post(ASK, json={"org": ORG}, headers=headers).status_code == 422
    assert store.access_requests("later") == []
    foreign = {**another, "Idempotency-Key": "ask"}
    assert app.post(ASK, json=payload, headers=foreign).status_code == 202
    [original] = store.access_requests("later")
    assert original["user_id"] == person_id(IDP, "other")
    repeat = {**another, "Idempotency-Key": "open"}
    assert app.post(ASK, json=payload, headers=repeat).status_code == 202
    store.handle_access_request(original["id"], org="later", outcome="refused", handled_by="ops")
    for hdr in (foreign, repeat):
        assert app.post(ASK, json=payload, headers=hdr).headers["Idempotent-Replayed"] == "true"
    assert store.access_requests("later") == [] and store.verify()["ok"]


def test_a_replayed_invitation_still_needs_its_original_membership_and_verified_address(
    admin: tuple[TestClient, AuditStore, dict[str, str]],
) -> None:
    app, store, _ = admin
    token = store.create_invitation(org=ORG, roles=["viewer"], email=EMAIL, created_by="ops")[
        "token"
    ]
    headers = {**member(store, org=None, sub="invited", email=EMAIL), "Idempotency-Key": "link"}
    body = {"token": token}
    assert app.post(ACCEPT, json=body, headers=headers).status_code == 200
    for address in ("another@example.org", None):
        other = {**member(store, org=None, sub="invited", email=address), "Idempotency-Key": "link"}
        refused = app.post(ACCEPT, json=body, headers=other)
        assert refused.status_code == 410 and "roles" not in refused.json()
    user = person_id(IDP, "invited")
    original = store.membership_in_force(user, ORG)
    assert original and store.remove_membership(original["id"], org=ORG, removed_by="ops")
    store.add_membership(org=ORG, roles=["admin"], user_id=user, created_by="ops")
    denied = app.post(ACCEPT, json=body, headers=headers)
    assert denied.status_code == 410 and "roles" not in denied.json()
    assert store.verify()["ok"]


@pytest.mark.parametrize("masked", [True, False])
def test_a_replaced_reservation_cannot_create_or_even_acknowledge_a_join(
    admin: tuple[TestClient, AuditStore, dict[str, str]], masked: bool
) -> None:
    _, store, _ = admin
    keys = store.idempotency
    scope = idempotency.KeyScope(idempotency.PERSON_SCOPE, person_id(IDP, "paused"))
    row, inserted = keys.reserve(
        scope,
        "a" * 64,
        fingerprint="f" * 64,
        route="POST " + ASK,
        result_kind="request_access",
        ids=(),
        lease_s=-1,
    )
    assert inserted
    old = idempotency.Claim(
        keys,
        scope,
        row.key_hash,
        row.fingerprint,
        row.route,
        row.result_kind,
        generation=row.generation,
        owner=row.claim,
        status=202,
    )
    current = keys.take_over(scope, row.key_hash, lease_s=60)
    assert current is not None
    before = store.verify()["head"]
    with idempotency.claiming(old), pytest.raises(idempotency.ClaimFenced):
        if masked:
            keys.acknowledge(old)
        else:
            store.request_access(
                user_id=scope.principal, org=ORG, asker={"issuer": IDP, "subject": "paused"}
            )
    assert old.fenced and not old.committed
    assert store.user(scope.principal) is None
    assert store.access_requests(ORG) == [] and store.verify()["head"] == before
    remaining = keys.look_up(scope, row.key_hash)
    assert remaining and remaining.state == "reserved" and remaining.claim == current.claim


def test_ambiguous_key_headers_cannot_consume_an_invitation(
    admin: tuple[TestClient, AuditStore, dict[str, str]],
) -> None:
    app, store, _ = admin
    person = member(store, org=None, sub="receiver", email=EMAIL)
    token = store.create_invitation(org=ORG, roles=["viewer"], email=EMAIL, created_by="ops")[
        "token"
    ]
    headers = [
        *person.items(),
        ("Idempotency-Key", "first-value"),
        ("idempotency-key", "second-value"),
    ]
    reply = app.post(ACCEPT, json={"token": token}, headers=headers)
    assert reply.status_code == 400
    assert all(value not in reply.text for value in ("first-value", "second-value", token))
    assert store.membership_in_force(person_id(IDP, "receiver"), ORG) is None
    assert app.post(ACCEPT, json={"token": token}, headers=person).status_code == 200
