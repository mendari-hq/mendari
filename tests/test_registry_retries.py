# SPDX-License-Identifier: Apache-2.0
"""The registry's people-only writes commit their answer on the registry chain (ADR-0037)."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Barrier
from typing import Any

import pytest

from mendari.core import failpoints
from mendari.core.idempotency import REGISTRY_TABLES, IdempotencyKeys, KeyRow, KeyScope
from mendari.errors import StoreBusy
from mendari.hub import archive, yank
from mendari.hub.registry import REVIEWER
from mendari.hub.site_signing import init_site
from mendari.server import registry_routes
from mendari.server.auth import person_id
from tests.conftest import encrypted_store
from tests.test_registry_mount import IDP, World, bearer
from tests.test_registry_review import (
    REVIEW,
    REVIEW_ORG,
    VERSION,
    reviewer,
    signing_key,
)
from tests.test_registry_review import (
    world as world,
)

NAMESPACES = "/api/registry/namespaces"
TOKENS = "/api/registry/tokens"
SITES = "/api/registry/sites"
DECIDE = f"{REVIEW}/namespaces/acme"
TYPE = f"{DECIDE}/publisher-type"
KEY = "synthetic-resend-canary"
HEADER = "Idempotency-Key"
REPLAY = "Idempotent-Replayed"
FIRST = {"risk_level": 1, "note": "first synthetic review"}
RECALL = {"reason": "synthetic recall", "severity": "high"}
DELETE = {"reason": "synthetic withdrawal"}
APPROVE = {"decision": "approve", "note": "synthetic verification"}
ISSUE = {"namespace": "acme", "name": "synthetic token", "days": 14}
# Independent of the implementation's inventory. An approval makes public statements,
# a recall withdraws once, and deleting a recalled version adds only its tombstone.
CASES = {
    "claim_namespace": (201, ["namespace.created", "namespace.claimed"]),
    "add_publisher_key": (201, ["key.added"]),
    "mint_publisher_token": (201, ["token.issued"]),
    "revoke_publisher_token": (204, ["token.revoked"]),
    "register_site": (201, ["site.registered"]),
    "add_site_key": (201, ["site.key_added"]),
    "revoke_site_key": (200, ["site.key_revoked"]),
    "decide_site": (200, ["site.verified"]),
    "decide_namespace": (200, ["namespace.approved", "agent.published", "agent.accepted"]),
    "set_publisher_type": (200, ["namespace.publisher_type_set"]),
    "review_version": (201, ["agent.reviewed"]),
    "recall_version": (201, ["agent.recalled", "agent.yanked"]),
    "delete_version": (200, ["agent.deleted"]),
}


@dataclass
class Call:
    path: str
    body: dict[str, Any] | None
    headers: dict[str, str]
    method: str = "POST"

    def send(self, world: World, key: str | None = KEY, **changes: Any) -> Any:
        headers = dict(self.headers)
        if key is not None:
            headers[HEADER] = key
        request = {"method": self.method, "url": self.path, "json": self.body, "headers": headers}
        return world.http.request(**{**request, **changes})


def site_key(world: World, site_id: str, name: str = "site") -> dict[str, Any]:
    key = init_site(site_id, directory=world.tmp_path / name)
    return {"public_pem": key["public_pem"], "proof": key["proof"]}


def prepare(world: World, operation: str, monkeypatch: pytest.MonkeyPatch) -> Call:
    admin = world.person()
    if operation == "claim_namespace":
        return Call(NAMESPACES, {"name": "acme", "display_name": " Acme "}, admin)
    if operation == "register_site":
        return Call(SITES, {"name": "Synthetic site"}, admin)
    if operation in ("add_site_key", "revoke_site_key", "decide_site"):
        site = world.registry.register_site(org="acme", name="Synthetic", by="test")["id"]
        if operation == "decide_site":
            return Call(f"{REVIEW}/sites/{site}", APPROVE, reviewer(world))
        body = site_key(world, site)
        path = f"{SITES}/{site}/keys"
        if operation == "add_site_key":
            return Call(path, body, admin)
        added = world.registry.add_site_key(site, **body, org="acme", by="test")
        return Call(f"{path}/{added['key_id']}", {**DELETE, "compromised": True}, admin, "DELETE")
    if operation in (
        "add_publisher_key",
        "mint_publisher_token",
        "revoke_publisher_token",
        "set_publisher_type",
    ):
        world.claim()
        if operation == "mint_publisher_token":
            return Call(TOKENS, ISSUE, admin)
        if operation == "revoke_publisher_token":
            return Call(f"{TOKENS}/{world.mint()['id']}", None, admin, "DELETE")
        if operation == "set_publisher_type":
            return Call(TYPE, {"publisher_type": "verified"}, reviewer(world))
        return Call(
            f"{NAMESPACES}/acme/keys", {"public_pem": archive.generate_key()[1].decode()}, admin
        )
    signing_key(monkeypatch)
    world.published()
    review = reviewer(world)
    if operation == "decide_namespace":
        return Call(DECIDE, APPROVE, review)
    if operation == "review_version":
        return Call(VERSION, FIRST, review)
    world.registry.decide_claim("acme", approve=True, by="test")
    if operation == "recall_version":
        return Call(f"{VERSION}/recall", RECALL, review)
    assert operation == "delete_version"
    world.registry.recall_as_registry("acme", "inbox", VERSION.split("/")[-1], **RECALL, by="test")
    return Call(f"{VERSION}/delete", DELETE, review)


def rows(world: World) -> list[dict[str, Any]]:
    with world.registry._db.session(exclusive=False) as db:
        assert not db.all("SELECT * FROM idempotency_keys")
        return db.all("SELECT * FROM hub_idempotency")


def same(first: Any, again: Any, status: int) -> None:
    assert first.status_code == again.status_code == status, (first.text, again.text)
    assert REPLAY not in first.headers and again.headers[REPLAY] == "true"
    assert first.headers.get("content-type") == again.headers.get("content-type")
    if status == 204:
        assert first.content == again.content == b""
        return
    original = first.json()
    omitted = {}
    if "token" in original:
        assert original.pop("token").startswith("ohr_")
        omitted["token"] = "shown_once"
    assert again.json() == {**original, "replay": {"complete": not omitted, "unavailable": omitted}}


def verified(world: World) -> None:
    assert world.registry.verify()["ok"]
    with encrypted_store(world.db) as store:
        assert store.verify()["ok"]


@pytest.mark.parametrize("operation", CASES)
def test_duplicate_and_stale_lookup_do_one_write(
    world: World, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = prepare(world, operation, monkeypatch)
    before = len(world.events())
    status, events = CASES[operation]
    for headers in ([(HEADER, 'bad"key')], [(HEADER, KEY), (HEADER, "other")]):
        refused = call.send(world, headers=[*call.headers.items(), *headers])
        assert refused.status_code == 400 and KEY not in refused.text
    first = call.send(world)
    assert first.status_code == status, first.text
    again = call.send(world, f'"{KEY}"')
    same(first, again, status)
    assert call.send(world, params={"changed": "1"}).status_code == 422
    if call.body is not None:
        assert call.send(world, json={**call.body, "changed": 1}).status_code == 422
    other = SITES if call.path != SITES else TOKENS
    if call.path.startswith(REVIEW):
        other = DECIDE if call.path != DECIDE else TYPE
    assert call.send(world, method="POST", url=other).status_code == 422
    # A second caller missed the winner before waiting for the registry lock. It must
    # discover the winner before testing a consumed claim, existing key or tombstone.
    lookup = IdempotencyKeys.look_up
    missed: list[bool] = []

    def stale(keys: IdempotencyKeys, scope: KeyScope, hashed: str) -> KeyRow | None:
        if keys.tables == REGISTRY_TABLES and not missed:
            missed.append(True)
            return None
        return lookup(keys, scope, hashed)

    monkeypatch.setattr(IdempotencyKeys, "look_up", stale)
    same(first, call.send(world), status)
    assert missed
    assert [e["event"] for e in world.events()[before:]] == events
    (row,) = rows(world)
    assert row["org"] == (REVIEW_ORG if call.path.startswith(REVIEW) else "acme")
    assert row["principal"] == person_id(
        IDP, "rita" if call.path.startswith(REVIEW) else "acme-admin"
    )
    assert row["status"] == status and row["state"] == "committed"
    kept = json.dumps(row)
    for sentinel in (KEY, call.headers["cookie"], "synthetic", "ohr_", "BEGIN PUBLIC KEY"):
        assert sentinel not in kept
    verified(world)


@pytest.mark.parametrize("operation", CASES)
def test_cuts_select_the_registry_commit(
    world: World, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = prepare(world, operation, monkeypatch)
    before = len(world.events())
    status, events = CASES[operation]
    hits: list[str] = []

    def opened(name: str, info: Mapping[str, Any]) -> None:
        if info["backend"] is world.registry._db and info["lock"]:
            hits.append(name)

    def cut(name: str, info: Mapping[str, Any]) -> None:
        if hits == ["db.session.open"]:
            hits.append(name)
            raise StoreBusy("statement")

    for point in ("db.commit.before", "db.commit.after"):
        hits.clear()
        with failpoints.install({"db.session.open": opened, point: cut}):
            lost = call.send(world)
        assert hits == ["db.session.open", point]
        assert lost.status_code == 503 or lost.headers.get(REPLAY) == "true", lost.text
        if point.endswith("before"):
            assert not rows(world) and len(world.events()) == before
    assert len(rows(world)) == 1
    recovered = call.send(world)
    assert recovered.status_code == status and recovered.headers[REPLAY] == "true"
    assert [e["event"] for e in world.events()[before:]] == events
    verified(world)


@pytest.mark.parametrize("operation", CASES)
def test_two_owners(world: World, operation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    call = prepare(world, operation, monkeypatch)
    before = len(world.events())
    status, events = CASES[operation]
    opening = Barrier(2)

    def together() -> Any:
        opening.wait(timeout=10)
        return call.send(world)

    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = sorted(
            [f.result() for f in [pool.submit(together) for _ in range(2)]],
            key=lambda a: REPLAY in a.headers,
        )
    same(answers[0], answers[1], status)
    assert [e["event"] for e in world.events()[before:]] == events
    assert len(rows(world)) == 1
    verified(world)


def test_namespace_and_key_replays_preserve_the_initial_view_and_the_cap(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = prepare(world, "claim_namespace", monkeypatch)
    first = call.send(world)
    assert first.status_code == 201, first.text
    monkeypatch.setattr(registry_routes, "MAX_KEYS", 1)
    key = archive.generate_key()
    added = Call(f"{NAMESPACES}/acme/keys", {"public_pem": key[1].decode()}, call.headers)
    made = added.send(world, "add")
    assert made.status_code == 201
    repeated = added.send(world, "same-owner")
    assert repeated.status_code == 201
    assert (
        world.publish(
            world.agent(), archive.load_private_key(key[0]), bearer(world.mint()["token"])
        ).status_code
        == 201
    )
    world.registry.decide_claim("acme", approve=True, by="test", note="later note")
    world.registry.set_publisher_type("acme", "institutional")
    same(first, call.send(world), 201)
    assert first.json()["display_name"] == "Acme" and first.json()["keys"] == []
    same(made, added.send(world, "add"), 201)
    same(repeated, added.send(world, "same-owner"), 201)
    assert [e["event"] for e in world.events()].count("key.added") == 1
    assert (
        added.send(
            world, "other", json={"public_pem": archive.generate_key()[1].decode()}
        ).status_code
        == 409
    )
    assert len(rows(world)) == 3
    verified(world)


def test_one_time_token_at_both_caps_then_used_and_revoked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = prepare(world, "mint_publisher_token", monkeypatch)
    monkeypatch.setattr(registry_routes, "MAX_LIVE_TOKENS", 1)
    monkeypatch.setattr(registry_routes, "MAX_TOKENS_A_DAY", 1)
    first = call.send(world)
    assert first.status_code == 201
    token = first.json()
    world.registry.token_used(token["id"])
    same(first, call.send(world), 201)
    assert call.send(world, "over").status_code == 409
    revoke = Call(f"{TOKENS}/{token['id']}", None, call.headers, "DELETE")
    assert revoke.send(world, "revoke").status_code == 204
    noop = revoke.send(world, "already-revoked")
    same(noop, revoke.send(world, "already-revoked"), 204)
    same(first, call.send(world), 201)
    assert call.send(world, "over").status_code == 429
    assert len(world.registry.tokens()) == 1
    assert len(rows(world)) == 3
    assert [e["event"] for e in world.events()].count("token.revoked") == 1
    assert token["token"] not in json.dumps([rows(world), world.events(), world.registry.tokens()])
    verified(world)


def test_publisher_type_no_op_survives_a_later_change(world: World) -> None:
    world.claim()
    call = Call(TYPE, {"publisher_type": "community"}, reviewer(world))
    first = call.send(world)
    assert first.status_code == 200
    changed = call.send(world, "other", json={"publisher_type": "verified"})
    assert changed.status_code == 200
    world.registry.set_publisher_type("acme", "institutional")
    same(first, call.send(world), 200)
    same(changed, call.send(world, "other", json={"publisher_type": "verified"}), 200)
    assert world.registry.namespace("acme", REVIEWER)["publisher_type"] == "institutional"
    assert [e["event"] for e in world.events()].count("namespace.publisher_type_set") == 2
    assert len(rows(world)) == 2


def test_site_boundaries_include_only_keys_and_decisions_then_present(world: World) -> None:
    admin = world.person()
    register = Call(SITES, {"name": "Synthetic"}, admin)
    made = register.send(world)
    assert made.status_code == 201
    site = made.json()["id"]
    body = site_key(world, site)
    add = Call(f"{SITES}/{site}/keys", body, admin)
    added = add.send(world, "add")
    assert added.status_code == 201
    (key,) = added.json()["keys"]
    decide = Call(f"{REVIEW}/sites/{site}", APPROVE, reviewer(world))
    approved = decide.send(world, "decide")
    assert approved.status_code == 200
    revoke = Call(f"{add.path}/{key['key_id']}", {**DELETE, "compromised": True}, admin, "DELETE")
    revoked = revoke.send(world, "revoke")
    assert revoked.status_code == 200
    assert revoke.send(world, "revoke", json=DELETE).status_code == 422
    next_key = site_key(world, site, "other")
    world.registry.add_site_key(site, **next_key, by="test", org="acme")
    world.registry.close_site(site, org="acme", by="test", reason="done")
    for call, first, key_name in (
        (register, made, KEY),
        (add, added, "add"),
        (decide, approved, "decide"),
        (revoke, revoked, "revoke"),
    ):
        same(first, call.send(world, key_name), first.status_code)
    assert "proof" not in json.dumps(rows(world)) and body["proof"] not in json.dumps(rows(world))
    assert added.json()["status"] == "pending" and key["revoked_at"] is None
    assert revoked.json()["status"] == "verified" and revoked.json()["keys"][0]["compromised"]
    wrong = world.registry.register_site(org="acme", by="test", name="other")["id"]
    other_path = revoke.path.replace(site, wrong)
    assert revoke.send(world, "revoke", url=other_path).status_code == 422
    assert revoke.send(world, "fresh", url=other_path).status_code == 404
    verified(world)


def test_review_recall_and_tombstone_remember_the_exact_version(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = prepare(world, "review_version", monkeypatch)
    first = review.send(world)
    assert first.status_code == 201
    assert first.json()["checked"]["accepted"] is None
    decide = Call(DECIDE, APPROVE, review.headers)
    listed = decide.send(world, "approve")
    assert listed.status_code == 200
    second = review.send(world, "later", json={"risk_level": 3, "note": "later"})
    assert second.status_code == 201 and second.json()["checked"]["accepted"]
    same(first, review.send(world), 201)
    assert first.json()["checked"]["review"]["note"] == FIRST["note"]
    assert "risk" in first.json()["claimed"]
    recall = Call(f"{VERSION}/recall", RECALL, review.headers)
    recalled = recall.send(world, "recall")
    assert recalled.status_code == 201
    monkeypatch.setenv(yank.KEY_ENV, base64.b64encode(b"s" * 32).decode())
    delete = Call(f"{VERSION}/delete", DELETE, review.headers)
    deleted = delete.send(world, "delete")
    assert deleted.status_code == 200
    same(recalled, recall.send(world, "recall"), 201)
    same(deleted, delete.send(world, "delete"), 200)
    same(listed, decide.send(world, "approve"), 200)
    assert [e["event"] for e in world.events()].count("agent.yanked") == 1
    assert [e["event"] for e in world.events()].count("agent.reviewed") == 2
    assert world.http.get(VERSION.replace(REVIEW, "/registry/v1") + "/archive").status_code == 410
    verified(world)


def test_one_person_in_two_organizations_never_crosses_scope(world: World) -> None:
    admin = world.person(sub="alex")
    other = world.person(org="other", sub="alex")
    world.claim()
    mint = Call(TOKENS, ISSUE, admin)
    issued = mint.send(world)
    assert issued.status_code == 201
    for headers in (other, world.person(None, sub="stranger"), world.person("acme", "viewer")):
        refused = mint.send(world, headers={**headers, HEADER: KEY})
        assert refused.status_code in (403, 404) and REPLAY not in refused.headers
    site = Call(SITES, {"name": "Synthetic"}, other)
    made = site.send(world)
    assert made.status_code == 201 and REPLAY not in made.headers
    same(issued, mint.send(world), 201)
    assert {row["org"] for row in rows(world)} == {"acme", "other"}
    wrong = mint.send(world, headers={**admin, HEADER: KEY, "x-mendari-org": "other"})
    assert wrong.status_code in (403, 409) and REPLAY not in wrong.headers
