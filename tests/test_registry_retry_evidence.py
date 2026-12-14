# SPDX-License-Identifier: Apache-2.0
"""Corrupt or misdirect a synthetic registry reference. Never repair it by writing again."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from mendari.core.db import Insert
from mendari.hub.opening import laid
from tests.test_registry_mount import World
from tests.test_registry_retries import (
    APPROVE,
    DECIDE,
    DELETE,
    ISSUE,
    KEY,
    RECALL,
    REPLAY,
    SITES,
    TOKENS,
    Call,
    prepare,
    rows,
    same,
    site_key,
    verified,
)
from tests.test_registry_review import VERSION
from tests.test_registry_review import world as world


def gone(result: Any) -> None:
    assert result.status_code == 410 and result.json()["error"] == "KeyGone", result.text
    assert "Retry-After" not in result.headers and REPLAY not in result.headers


@contextmanager
def missing(world: World, table: str) -> Iterator[None]:
    """Remove and restore a source row, in just this test's disposable registry."""
    with world.registry._db.session(exclusive=True) as db:
        saved = db.all(f"SELECT * FROM {table}")
        assert saved
        db.all(f"DELETE FROM {table}")
    try:
        yield
    finally:
        with world.registry._db.session(exclusive=True, reads=[]) as db:
            db.commit_with([Insert(table, *laid(*saved))], "")


@pytest.mark.parametrize(
    "operation, other",
    [
        ("register_site", {"name": "Another organization site"}),
        ("review_version", {"risk_level": 2, "note": "a replacement review"}),
        ("mint_publisher_token", {**ISSUE, "name": "another publisher"}),
        ("mint_publisher_token", {**ISSUE, "days": 7}),
    ],
)
def test_another_result_of_the_same_person_and_target_is_not_this_answer(
    world: World, monkeypatch: pytest.MonkeyPatch, operation: str, other: dict[str, Any]
) -> None:
    call = prepare(world, operation, monkeypatch)
    first = call.send(world)
    assert first.status_code == 201
    (original,) = rows(world)
    assert call.send(world, "new", json=other).status_code == 201
    (replacement,) = [row for row in rows(world) if row["key_hash"] != original["key_hash"]]
    before = world.registry.head()
    with world.registry._db.session(exclusive=False, counter=True) as db:
        db.all(
            "UPDATE hub_idempotency SET ids = ? WHERE key_hash = ?",
            (replacement["ids"], original["key_hash"]),
        )
    gone(call.send(world))
    assert world.registry.head() == before


def test_references_require_their_version_rows(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = prepare(world, "review_version", monkeypatch)
    assert review.send(world).status_code == 201
    decide = Call(DECIDE, APPROVE, review.headers)
    assert decide.send(world, "approve").status_code == 200
    assert (
        Call(VERSION + "/recall", RECALL, review.headers).send(world, "recall").status_code == 201
    )
    delete = Call(VERSION + "/delete", DELETE, review.headers)
    first = delete.send(world, "delete")
    assert first.status_code == 200
    before = world.registry.head()
    for table in ("hub_versions", "hub_reviews", "hub_acceptances", "hub_yanks", "hub_deletions"):
        with missing(world, table):
            gone(delete.send(world, "delete"))
    with missing(world, "hub_claims"):
        gone(decide.send(world, "approve"))
    assert world.registry.head() == before
    same(first, delete.send(world, "delete"), 200)
    verified(world)


def test_missing_site_key_and_token_references(world: World) -> None:
    admin = world.person()
    register = Call(SITES, {"name": "Synthetic"}, admin)
    made = register.send(world)
    site = made.json()["id"]
    add = Call(f"{SITES}/{site}/keys", site_key(world, site), admin)
    added = add.send(world, "add")
    key_id = added.json()["keys"][0]["key_id"]
    world.registry.close_site(site, org="acme", by="test", reason="done")
    revoke = Call(f"{add.path}/{key_id}", DELETE, admin, "DELETE")
    closed = revoke.send(world, "revoke")
    assert closed.json()["status"] == "closed"
    same(closed, revoke.send(world, "revoke"), 200)
    same(added, add.send(world, "add"), 201)
    world.claim()
    token = Call(TOKENS, ISSUE, admin)
    issued = token.send(world, "token")
    assert issued.status_code == 201
    undo = Call(f"{TOKENS}/{issued.json()['id']}", None, admin, "DELETE")
    assert undo.send(world, "undo").status_code == 204
    before = world.registry.head()
    with missing(world, "hub_sites"):
        gone(register.send(world))
    with missing(world, "hub_site_keys"):
        gone(add.send(world, "add"))
    with missing(world, "hub_publisher_tokens"):
        gone(token.send(world, "token"))
        gone(undo.send(world, "undo"))
    for call, key in (
        (register, KEY),
        (add, "add"),
        (revoke, "revoke"),
        (token, "token"),
        (undo, "undo"),
    ):
        assert call.send(world, key).headers[REPLAY] == "true"
    assert world.registry.head() == before
    verified(world)


def test_preconditions_and_malformed_json_never_bind_a_retry_key(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mendari.core.idempotency import IdempotencyKeys
    from mendari.errors import StoreBusy
    from tests.test_registry_retries import HEADER
    from tests.test_registry_review import REVIEW, reviewer

    admin = world.person()
    for path in (TOKENS + "/invalid", TOKENS + "/0123456789abcdef"):
        assert Call(path, None, admin, "DELETE").send(world).status_code == 404
    review = reviewer(world)
    assert Call(f"{REVIEW}/sites/missing", APPROVE, review).send(world).status_code == 404
    assert Call(f"{REVIEW}/namespaces/missing", APPROVE, review).send(world).status_code == 404
    malformed = world.http.post(
        SITES,
        content=b'{"name":"secret-input\\ud800"}',
        headers={**admin, HEADER: KEY, "content-type": "application/json"},
    )
    assert malformed.status_code == 422 and "secret-input" not in malformed.text

    def busy(*args: Any) -> None:
        raise StoreBusy("connection")

    with monkeypatch.context() as patch:
        patch.setattr(IdempotencyKeys, "look_up", busy)
        blocked = Call(SITES, {"name": "later"}, admin).send(world)
        assert blocked.status_code == 503 and "Retry-After" in blocked.headers
    assert not rows(world)
    call = Call(SITES, {"name": "later"}, admin)
    first = call.send(world)
    same(first, call.send(world), 201)


def test_an_unknown_key_state_is_never_taken_over_and_expiry_reuses_the_slot(
    world: World,
) -> None:
    call = Call(SITES, {"name": "one"}, world.person())
    assert call.send(world).status_code == 201
    with world.registry._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE hub_idempotency SET state = 'reserved', lease_until = expires_at")
    busy = call.send(world)
    assert busy.status_code == 409 and busy.headers["Retry-After"] == "30"
    with world.registry._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE hub_idempotency SET state = 'released'")
    unsettled = call.send(world)
    assert unsettled.status_code == 503 and "Retry-After" in unsettled.headers
    assert len(world.registry.sites()) == 1
    with world.registry._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE hub_idempotency SET state = 'committed', expires_at = 0")
    again = Call(SITES, {"name": "new write"}, call.headers)
    first = again.send(world)
    same(first, again.send(world), 201)
    (held,) = rows(world)
    assert held["generation"] == 1 and len(world.registry.sites()) == 2
    verified(world)


def test_guard_refuses_a_foreign_store_or_a_second_condition(
    world: World,
) -> None:
    from dataclasses import replace

    from mendari.core.db import GUARD, Read
    from mendari.core.idempotency import Claim, KeyScope, claiming
    from mendari.hub import admin_keys
    from mendari.hub.opening import Opening
    from mendari.hub.registry import RegistryStore

    key = Claim(
        keys=world.registry.idempotency,
        scope=KeyScope("acme", "person"),
        key_hash="1" * 64,
        fingerprint="2" * 64,
        route="POST /api/registry/sites",
        result_kind="registry.register_site",
        in_write=True,
        status=201,
    )
    with claiming(key):
        with pytest.raises(RuntimeError, match="one caller"):
            world.registry.register_site(org="different", name="not allowed", by="person")
        locked = Opening().read("one", "SELECT id FROM hub_sites LIMIT 1")
        locked.reads[0] = Read(locked.reads[0].sql, lock=True)
        with pytest.raises(ValueError, match="row lock"):
            admin_keys.prepare(locked, "register_site", "person", "acme", join="one")
        opening = Opening().read("one", "SELECT 1 AS one")
        pending = admin_keys.prepare(opening, "register_site", "person", "acme", join="one")
        assert pending is not None
        with pytest.raises(RuntimeError, match="opening"):
            pending.reservation(("id",))
        with (
            RegistryStore(world.db) as other,
            pytest.raises(RuntimeError, match="own database"),
        ):
            other.register_site(org="acme", name="wrong store", by="person", most=2)
        with world.registry._db.session(exclusive=True, reads=opening.reads) as db:
            admin_keys.opened(db, opening, pending)
            insert = Insert("hub_sites", ("id",), (("id",),))
            with pytest.raises(ValueError, match="unconditional"):
                admin_keys.commit(db, pending, ("id",), [replace(insert, when=GUARD)])
    assert not rows(world) and not world.registry.sites()


def test_a_late_namespace_refusal_blocks_mint_before_any_token_is_drawn(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from mendari.hub import admin_keys

    call = prepare(world, "mint_publisher_token", monkeypatch)
    original = admin_keys.prepare

    def refused(*args: Any, **kwargs: Any) -> Any:
        pending = original(*args, **kwargs)
        if pending is not None:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(world.registry.decide_claim, "acme", approve=False, by="other").result()
        return pending

    monkeypatch.setattr(admin_keys, "prepare", refused)
    refusal = call.send(world)
    assert refusal.status_code == 409
    assert not rows(world) and not world.registry.tokens()
    verified(world)


def test_approval_and_refusal_commit_as_one_order(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from tests.test_registry_review import reviewer

    approve = prepare(world, "decide_namespace", monkeypatch)
    refuse = Call(
        DECIDE, {"decision": "refuse", "note": "second reviewer"}, reviewer(world, "other")
    )
    barrier = Barrier(2)

    def compete(call: Call) -> tuple[Call, Any]:
        barrier.wait(timeout=20)
        return call, call.send(world)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [f.result() for f in [pool.submit(compete, call) for call in (approve, refuse)]]
    assert sorted(answer.status_code for _, answer in results) == [200, 409]
    winner, first = next((call, answer) for call, answer in results if answer.status_code == 200)
    before = world.registry.head()
    same(first, winner.send(world), 200)
    assert world.registry.head() == before and len(rows(world)) == 1
    events = [r["event"] for r in world.events()]
    assert (
        events.count("agent.accepted") == events.count("agent.published") == int(winner is approve)
    )
    assert events.count("namespace.approved") + events.count("namespace.refused") == 1
    verified(world)


def test_a_deletion_without_a_recall_withdraws_exactly_once(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready = prepare(world, "recall_version", monkeypatch)
    delete = Call(VERSION + "/delete", DELETE, ready.headers)
    first = delete.send(world)
    same(first, delete.send(world), 200)
    assert first.json()["yank"] is None and first.json()["deleted"]["reason"] == DELETE["reason"]
    withdrawals = [event for event in world.events() if event["event"] == "agent.yanked"]
    assert len(withdrawals) == 1 and withdrawals[0]["cause"] == "delete"
    assert ready.send(world, "later").status_code == 409
    verified(world)


@pytest.mark.parametrize(
    "operation",
    [
        "add_publisher_key",
        "mint_publisher_token",
        "review_version",
        "recall_version",
        "delete_version",
    ],
)
def test_a_keyed_writer_never_loads_the_whole_live_view_before_the_lock(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """Do not enumerate all pending namespaces, current reviews or publisher keys
    to operate on a single immutable target and its own authorization."""
    call = prepare(world, operation, monkeypatch)
    reads: list[str] = []
    namespace, version = world.registry.namespace, world.registry.version

    def read_namespace(*args: Any, **kwargs: Any) -> Any:
        reads.append("namespace")
        return namespace(*args, **kwargs)

    def read_version(*args: Any, **kwargs: Any) -> Any:
        reads.append("version")
        return version(*args, **kwargs)

    monkeypatch.setattr(world.registry, "namespace", read_namespace)
    monkeypatch.setattr(world.registry, "version", read_version)
    first = call.send(world)
    assert first.status_code == (200 if operation == "delete_version" else 201)
    same(first, call.send(world), first.status_code)
    assert reads == []


def test_registry_retry_secrets_never_enter_telemetry_logs_or_key_rows(
    world: World,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    import hashlib
    import json
    import logging

    from mendari.core import telemetry
    from tests.support.otel_capture import Capture

    admin = world.person()
    world.claim()
    observed = Capture()
    caplog.set_level(logging.DEBUG)
    capsys.readouterr()
    name = "zqregistryissuancecanary58"
    mint = Call(TOKENS, {**ISSUE, "name": name}, admin)
    with telemetry.override(
        tracer_provider=observed.tracer_provider, meter_provider=observed.meter_provider
    ):
        issued = mint.send(world)
        same(issued, mint.send(world), 201)
        invalid = mint.send(world, json={**ISSUE, "name": name + "2"})
        assert invalid.status_code == 422
        site = Call(SITES, {"name": "synthetic"}, admin).send(world, "another-site").json()["id"]
        proof = site_key(world, site)
        add = Call(f"{SITES}/{site}/keys", proof, admin)
        same(add.send(world, "proof"), add.send(world, "proof"), 201)
    captured = capsys.readouterr()
    traces = observed.text()
    assert observed.spans and "mendari.idempotency" in traces
    exposed = " ".join((captured.out, captured.err, caplog.text, traces, invalid.text))
    secret = issued.json()["token"]
    ledger = rows(world)
    for value in (
        KEY,
        name,
        secret,
        hashlib.sha256(secret.encode()).hexdigest(),
        admin["cookie"].split("=", 1)[1],
        proof["proof"],
        proof["public_pem"],
    ):
        assert value not in exposed
        assert value not in json.dumps(ledger)
    for row in ledger:
        assert row["fingerprint"] not in exposed and row["key_hash"] not in exposed
