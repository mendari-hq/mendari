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
