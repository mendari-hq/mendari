# SPDX-License-Identifier: Apache-2.0
"""One registry selection per key, an organization's pins and one historical draft."""

from __future__ import annotations

import json
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari.core import failpoints
from mendari.core.agent_store import OrgPins
from mendari.core.idempotency import claimed
from mendari.errors import StoreBusy
from mendari.hub.client import RegistryClient
from mendari.server import hub_routes
from mendari.server.app import create_app
from mendari.server.auth import person_id
from tests.conftest import DASHBOARD
from tests.support.registry import HTTPS
from tests.test_auth import IDP
from tests.test_hub_client import hub as hub
from tests.test_hub_routes import ACME, Adopting, counting
from tests.test_hub_routes import world as world
from tests.test_store_admin_retry import HEADER, KEY, REPLAY, agents, business, gone, same
from tests.test_store_admission_retry import only_key, usage
from tests.test_store_uploads import ORG_A, ORG_B

PATH = "/api/store/pulls"
AUTHOR = person_id(IDP, f"agent_author-{ORG_A}")


def send(
    world: Adopting,
    client: TestClient | None = None,
    *,
    ref: str = ACME,
    accept: bool = False,
    key: str = KEY,
    **changes: Any,
) -> httpx.Response:
    defaults = {
        "headers": {**world.as_(ORG_A, "agent_author"), HEADER: key},
        "json": {"ref": ref, "accept_new_key": accept},
    }
    return (client or world.client).post(PATH, **{**defaults, **changes})


def instance(world: Adopting) -> TestClient:
    return TestClient(create_app(db_path=world.target), base_url=HTTPS, headers=DASHBOARD)


def pins(world: Adopting) -> list[dict[str, Any]]:
    with world.store.db._db.snapshot() as db:
        return db.all("SELECT * FROM store_pins ORDER BY org, registry, name")


def expire(world: Adopting) -> None:
    with world.store.db._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE idempotency_keys SET lease_until = 0")


def one_pull(world: Adopting, response: httpx.Response) -> None:
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["agent_id"] == ACME and body["source"] == "hub" and body["state"] == "draft"
    assert body["pulled"]["registry"] == world.hub.url
    assert body["pulled"]["digest"] == body["digest"]
    (version,) = world.versions()
    row = only_key(world.store)
    assert row["route"] == "POST " + PATH and row["result_kind"] == "store_version.created"
    assert row["principal"] == AUTHOR and row["org"] == ORG_A
    assert row["state"] == "committed" and row["status"] == 201
    assert row["ids"].split()[0] == version["id"]
    assert version["digest"] == body["digest"] and json.loads(version["pulled"]) == body["pulled"]
    assert world.kinds().count("store_version.created") == usage(world.store)["uploads"] == 1
    assert world.store.db.verify()["ok"]


def unexpected(*args: Any, **kwargs: Any) -> None:
    pytest.fail("historical or refused request attempted new registry or admission work")


def test_the_draft_and_its_original_origin_survive_a_changed_registry_and_withdrawal(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = world.publish()
    original = send(world)
    one_pull(world, original)
    world.publish(version="2.0.0")
    store = agents(world.store)
    store.withdraw(ORG_A, first.digest, by="author")
    assert store.purge(now=datetime.now(UTC) + timedelta(days=31)) > 0
    saved = business(world.store), pins(world), usage(world.store)
    monkeypatch.setattr(hub_routes, "fetch", unexpected)
    monkeypatch.setattr(OrgPins, "read", unexpected)
    monkeypatch.setattr(OrgPins, "compare_and_set", unexpected)
    monkeypatch.setattr(store, "admit_pulled", unexpected)
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "store_uploads=1")
    monkeypatch.setenv("MENDARI_REGISTRY_URL", world.hub.url + "/other")
    monkeypatch.setenv("MENDARI_REGISTRY_COUNTERSIGNATURE", "shipped")
    with instance(world) as changed:
        same(original, send(world, changed, key=f'"{KEY}"'), 201)
        for different in ({"accept": True}, {"ref": first.ref}, {"params": {"extra": "1"}}):
            other = send(world, changed, **different)
            assert other.status_code == 422 and other.json()["error"] == "KeyMismatch"
    assert (business(world.store), pins(world), usage(world.store)) == saved
    for setting in ("MENDARI_AGENT_STORE", "MENDARI_REGISTRY_URL"):
        with monkeypatch.context() as off:
            off.delenv(setting)
            with instance(world) as disabled:
                assert send(world, disabled).status_code == 404
    with world.store.db._db.session(exclusive=True) as db:
        db.all("UPDATE store_versions SET pulled = '{}'")
    gone(send(world))


def test_a_busy_first_pin_already_binds_latest_and_the_registry_before_a_restart(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = world.publish()
    seen: list[str] = []

    def busy(*args: Any, **kwargs: Any) -> None:
        reserved = only_key(world.store)
        assert reserved["state"] == "reserved"
        seen.append(reserved["ids"])
        raise StoreBusy("row")

    with monkeypatch.context() as patch:
        patch.setattr(OrgPins, "compare_and_set", busy)
        stopped = send(world)
    assert stopped.status_code == 503 and "retry-after" in stopped.headers, stopped.text
    reserved = only_key(world.store)
    assert reserved["state"] == "released" and seen == [reserved["ids"]]
    assert not pins(world) and not world.versions()
    assert all(value not in json.dumps(reserved) for value in (KEY, world.hub.url, ACME, "cookie"))
    world.publish(version="2.0.0")
    asked = counting(monkeypatch, "version")
    with monkeypatch.context() as patch:
        patch.setenv("MENDARI_REGISTRY_URL", world.hub.url + "/replacement")
        with instance(world) as moved:
            conflict = send(world, moved)
            assert conflict.status_code == 409 and "retry-after" not in conflict.headers
            assert "registry" in conflict.json()["detail"] and not asked
    with instance(world) as restarted:
        answer = send(world, restarted)
    one_pull(world, answer)
    assert asked == [("acme", "portal-agent", first.version)]
    assert answer.json()["digest"] == first.digest
    assert only_key(world.store)["ids"].split()[0] == reserved["ids"].split()[0]


@pytest.mark.parametrize("field", ["archive_sha256", "digest", "key_id", "version"])
def test_a_replacement_build_or_signer_cannot_inherit_acceptance(
    world: Adopting, field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = world.publish()

    def busy(*args: Any, **kwargs: Any) -> None:
        raise StoreBusy("row")

    with monkeypatch.context() as patch:
        patch.setattr(agents(world.store), "admit_pulled", busy)
        refused = send(world, accept=True)
    assert refused.status_code == 503 and "retry-after" in refused.headers
    original = pins(world)
    assert original and not world.versions()
    real = RegistryClient.version
    substitute = {
        "archive_sha256": "a" * 64,
        "digest": "sha256:" + "b" * 64,
        "key_id": "ed25519:" + "c" * 16,
        "version": "9.9.9",
    }[field]

    def changed(client: RegistryClient, *args: Any) -> dict[str, Any]:
        return {**real(client, *args), field: substitute}

    with monkeypatch.context() as patch:
        patch.setattr(RegistryClient, "version", changed)
        patch.setattr(RegistryClient, "archive", unexpected)
        patch.setattr(OrgPins, "compare_and_set", unexpected)
        conflict = send(world, accept=True)
        assert conflict.status_code == 409 and "retry-after" not in conflict.headers, conflict.text
        assert "key_changed" not in conflict.json() and substitute not in conflict.text
    assert pins(world) == original and not world.versions()
    answer = send(world, accept=True)
    one_pull(world, answer)
    assert answer.json()["version"] == agent.version


@pytest.mark.parametrize("point", ["listing", "pin", "files"])
def test_a_paused_owner_cannot_rebind_or_write_after_takeover(
    world: Adopting, point: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = world.publish()
    world.as_(ORG_A, "agent_author")
    ready, resume = Event(), Event()
    store = agents(world.store)
    obj, name = {
        "listing": (RegistryClient, "version"),
        "pin": (OrgPins, "compare_and_set"),
        "files": (store, "_keep_files"),
    }[point]
    run = getattr(obj, name)

    def pause(*args: Any, **kwargs: Any) -> Any:
        claim = claimed()
        if claim is not None and claim.generation == 0 and not ready.is_set():
            ready.set()
            assert resume.wait(30)
        return run(*args, **kwargs)

    monkeypatch.setattr(obj, name, pause)
    with instance(world) as other, ThreadPoolExecutor(max_workers=1) as worker:
        stale = worker.submit(send, world)
        try:
            assert ready.wait(15)
            old = only_key(world.store)
            conflict = send(world, other)
            assert conflict.status_code == 409 and 1 <= int(conflict.headers["retry-after"]) <= 30
            expire(world)
            if point != "listing":
                world.publish(version="2.0.0")
            winner = send(world, other)
            one_pull(world, winner)
            saved = pins(world)
        finally:
            resume.set()
        same(winner, stale.result(timeout=30), 201)
    assert pins(world) == saved and winner.json()["digest"] == agent.digest
    committed = only_key(world.store)
    assert committed["generation"] == 1 and committed["claim"] != old["claim"]
    assert committed["ids"].split()[0] == old["ids"].split()[0]
    one_pull(world, winner)


def test_a_stale_key_cannot_change_a_pin_before_the_new_owner_runs(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.publish()
    compare = OrgPins.compare_and_set

    def displace(*args: Any, **kwargs: Any) -> bool:
        owner = claimed()
        assert owner
        expire(world)
        assert owner.keys.take_over(owner.scope, owner.key_hash, lease_s=60)
        return compare(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(OrgPins, "compare_and_set", displace)
        refused = send(world)
    assert refused.status_code == 409 and "retry-after" in refused.headers, refused.text
    assert not pins(world) and not world.versions() and not usage(world.store)["uploads"]
    expire(world)
    one_pull(world, send(world))


@pytest.mark.parametrize("when", ["before_pin", "before_admission", "before_replay"])
def test_an_author_who_lost_the_role_cannot_pin_admit_or_replay(
    world: Adopting, when: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = world.publish()
    world.as_(ORG_A, "agent_author")
    membership = world.store.db.membership_in_force(AUTHOR, ORG_A)
    assert membership

    def demote() -> None:
        world.store.db.set_membership_roles(
            membership["id"], ["viewer"], org=ORG_A, changed_by="test"
        )

    if when == "before_replay":
        one_pull(world, send(world))
        demote()
        monkeypatch.setattr(hub_routes, "fetch", unexpected)
    else:
        obj, name = (
            (OrgPins, "compare_and_set")
            if when == "before_pin"
            else (agents(world.store), "_keep_files")
        )
        original = getattr(obj, name)

        def changed(*args: Any, **kwargs: Any) -> Any:
            demote()
            return original(*args, **kwargs)

        monkeypatch.setattr(obj, name, changed)
    denied = send(world)
    assert denied.status_code == 403 and REPLAY not in denied.headers, denied.text
    assert agent.digest not in denied.text and KEY not in denied.text
    assert bool(pins(world)) is (when != "before_pin")
    assert len(world.versions()) == int(when == "before_replay")


def test_a_cut_around_the_creation_commit_preserves_the_resolved_version_and_id(
    world: Adopting,
) -> None:
    selected = world.publish()
    attempted: list[str] = []

    def writing(name: str, info: Mapping[str, Any]) -> None:
        if claimed() is not None and "INSERT INTO audit_events" in info["sql"]:
            attempted.append(name)

    def cut(name: str, info: Mapping[str, Any]) -> None:
        if attempted == ["db.statement.before"]:
            attempted.append(name)
            raise StoreBusy("statement")

    for point in ("db.commit.before", "db.commit.after"):
        attempted.clear()
        with failpoints.install({"db.statement.before": writing, point: cut}):
            lost = send(world)
        assert attempted == ["db.statement.before", point]
        assert lost.status_code == 503 or lost.headers.get(REPLAY) == "true", lost.text
        if point.endswith("before"):
            assert "retry-after" in lost.headers and not world.versions()
            assert only_key(world.store)["state"] == "released"
            assert pins(world)
            world.publish(version="3.0.0")
    with instance(world) as restarted:
        again = send(world, restarted)
    assert again.headers.get(REPLAY) == "true"
    assert again.json()["digest"] == selected.digest
    one_pull(world, again)


def test_current_authentication_and_scoping_precede_work_and_replay(world: Adopting) -> None:
    world.publish()
    author = world.as_(ORG_A, "agent_author")
    first = send(world)
    one_pull(world, first)
    for headers, status in (
        ({HEADER: KEY}, 401),
        ({**world.as_(ORG_A, "viewer"), HEADER: KEY}, 403),
        ({**author, HEADER: 'bad"key'}, 400),
        ({**author, HEADER: KEY, "x-mendari-org": ORG_B}, 409),
        ({**author, HEADER: KEY, "x-mendari-principal": "changed"}, 409),
        ({**author, HEADER: KEY, "content-type": "text/plain"}, 422),
    ):
        refusal = send(world, headers=headers)
        assert refusal.status_code == status and REPLAY not in refusal.headers
        assert KEY not in refusal.text and first.json()["digest"] not in refusal.text
    same(first, send(world), 201)
    other = send(world, headers={**world.as_(ORG_B, "agent_author"), HEADER: KEY})
    assert other.status_code == 201 and REPLAY not in other.headers
    assert sorted(p["org"] for p in pins(world)) == [ORG_A, ORG_B]
    for other_key in (None, "another"):
        duplicate = world.pull() if other_key is None else send(world, key=other_key)
        assert duplicate.status_code == 409 and "retry-after" not in duplicate.headers
