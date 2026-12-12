# SPDX-License-Identifier: Apache-2.0
"""A membership answer describes the committed operation, even after a later change."""

from __future__ import annotations

from typing import Literal

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.client import Client
from tests.test_admin_retry import ORG
from tests.test_admin_retry import admin as admin
from tests.test_client_contract import Dropping
from tests.test_written_routes import HTTPS, IDP

ACCESS = "/api/auth/access-requests"
MEMBERS = "/api/auth/members"


@pytest.mark.parametrize("cut", ["before", "after"])
@pytest.mark.parametrize("granted", [True, False])
def test_access_handled_once_even_when_the_new_membership_ends(
    admin: tuple[TestClient, AuditStore, dict[str, str]], cut: str, granted: bool
) -> None:
    app, store, who = admin
    user = store.record_user(issuer=IDP, subject="joiner", email=None, name="Joiner")
    request = store.request_access(user_id=user["id"], org=ORG)
    path = f"{ACCESS}/{request['id']}"
    outcome: Literal["granted", "refused"] = "granted" if granted else "refused"
    role = ["reviewer"]
    transport = Dropping(app, {("POST", ACCESS + "/{request_id}"): [cut]})
    with Client(
        HTTPS, session_cookie=who["cookie"], organization=ORG, transport=transport
    ) as client:
        answer = client.handle_access_request(request["id"], outcome, roles=role, key="grant")
        assert answer.status == 200 and answer.replayed == (cut == "after")
        assert answer.body["outcome"] == outcome
        initial = answer.body["membership"]
        if granted:
            assert initial["user_id"] == user["id"] and initial["roles"] == role
            store.set_membership_roles(initial["id"], ["viewer"], org=ORG, changed_by="ops")
            assert store.remove_membership(initial["id"], org=ORG, removed_by="ops")
        else:
            assert initial is None
        another = store.request_access(user_id=user["id"], org=ORG)
        assert another["id"] != request["id"]
        before = store.verify()["head"]
        replay = client.handle_access_request(request["id"], outcome, roles=role, key="grant")
        assert replay.replayed and not replay.unavailable
        assert replay.body["membership"] == initial and replay.body["id"] == request["id"]
        assert store.verify()["head"] == before
        assert store.membership_in_force(user["id"], ORG) is None
    headers = {**who, "Idempotency-Key": "grant"}
    assert (
        app.post(path, headers=headers, json={"outcome": outcome, "roles": ["admin"]}).status_code
        == 422
    )
    assert app.post(path, headers=who, json={"outcome": outcome}).status_code == 404
    assert store.verify()["ok"]


@pytest.mark.parametrize("cut", ["before", "after"])
def test_role_retries_keep_the_first_choice_and_do_not_expand_personal_data(
    admin: tuple[TestClient, AuditStore, dict[str, str]], cut: str
) -> None:
    app, store, who = admin
    email = "pending@example.org"
    target = store.add_membership(org=ORG, roles=["viewer"], created_by="ops", email=email)
    ident = target["id"]
    transport = Dropping(app, {("PUT", MEMBERS + "/{membership_id}/roles"): [cut]})
    with Client(
        HTTPS, session_cookie=who["cookie"], organization=ORG, transport=transport
    ) as client:
        answer = client.set_membership_roles(ident, ["reviewer"], key="change")
        assert answer.status == 200 and answer.replayed == (cut == "after")
        assert answer.body["pending_email"] == email and answer.body["user_id"] is None
        store.set_membership_roles(ident, ["viewer"], org=ORG, changed_by="ops")
        again = client.set_membership_roles(ident, ["reviewer"], key="change")
        assert again.replayed and not again.unavailable
        assert again.body["roles"] == ["reviewer"]
        user = store.record_user(issuer=IDP, subject="new", email=email, name="New")
        store.bind_pending(user["id"], email)
        before = store.verify()["head"]
        bound = client.set_membership_roles(ident, ["reviewer"], key="change")
        assert bound.replayed and bound.body["roles"] == ["reviewer"]
        assert {"user_id", "pending_email"} <= set(bound.unavailable)
        assert "user_id" not in bound.body and "pending_email" not in bound.body
        assert user["id"].encode() not in bound.content and email.encode() not in bound.content
        assert store.verify()["head"] == before
        active = store.membership_in_force(user["id"], ORG)
        assert active and active["roles"] == ["viewer"]
    assert store.verify()["ok"]
