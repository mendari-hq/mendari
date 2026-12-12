# SPDX-License-Identifier: Apache-2.0
"""One registry selection per key, an organization's pins and one historical draft."""

from __future__ import annotations

import json
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Any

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
) -> Any:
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


def one_pull(world: Adopting, response: Any) -> None:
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


def test_a_rotated_key_requires_a_new_confirmation_and_only_that_key_is_accepted(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.hub import archive
    from tests.test_hub_routes import as_published

    world.publish()
    assert world.pull().status_code == 201
    token, original = world.publisher("acme")
    registry = world.hub.client(token)
    private, public = archive.generate_key()
    registry.add_key("acme", public)
    signer = archive.load_private_key(private)
    agent = as_published(world.tmp, version="2.0.0")
    registry.push(agent, signer)
    old, new = (archive.key_id(key.public_key()) for key in (original, signer))
    prompt = send(world, ref=agent.ref)
    assert prompt.status_code == 409 and "retry-after" not in prompt.headers
    assert prompt.json()["key_changed"] == {"namespace": "acme", "pinned": [old], "key_id": new}
    assert prompt.json()["request_id"]
    assert send(world, ref=agent.ref, accept=True).status_code == 422

    def failed(*args: Any, **kwargs: Any) -> None:
        raise StoreBusy("row")

    with monkeypatch.context() as patch:
        patch.setattr(RegistryClient, "archive", failed)
        assert send(world, ref=agent.ref, accept=True, key="accepted").status_code == 503
    assert json.loads(pins(world)[0]["value"]) == sorted([old, new])
    registry.add_key("acme", archive.generate_key()[1])
    made = send(world, ref=agent.ref, accept=True, key="accepted")
    assert made.status_code == 201 and made.json()["pulled"]["key_id"] == new
    assert json.loads(pins(world)[0]["value"]) == sorted([old, new])
    same(made, send(world, ref=agent.ref, accept=True, key="accepted"), 201)


def test_unverifiable_reservations_and_unknown_results_never_start_another_fetch(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.publish()
    with monkeypatch.context() as patch:
        patch.setattr(hub_routes, "PULL_FETCH_S", 0.0)
        timed_out = send(world)
        assert timed_out.status_code == 502 and "retry-after" not in timed_out.headers
    row = only_key(world.store)
    assert row["state"] == "released"
    with world.store.db._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE idempotency_keys SET ids = ?", (row["ids"] + " bad",))
    with monkeypatch.context() as patch:
        patch.setattr(hub_routes, "fetch", unexpected)
        gone(send(world))
    with world.store.db._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE idempotency_keys SET ids = ?", (row["ids"],))
    one_pull(world, send(world))
    monkeypatch.setattr(hub_routes, "fetch", unexpected)
    with world.store.db._db.session(exclusive=False, counter=True) as db:
        db.all("UPDATE idempotency_keys SET result_kind = 'unknown'")
    gone(send(world))


def test_a_changed_registry_policy_must_be_satisfied_until_the_draft_commits(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.publish()
    asked = counting(monkeypatch, "archive")
    with monkeypatch.context() as patch:
        patch.setenv("MENDARI_REGISTRY_COUNTERSIGNATURE", "required")
        refused = send(world)
        assert refused.status_code == 422 and "signing key" in refused.text
        assert not asked and not world.versions()
    original = send(world)
    one_pull(world, original)
    assert len(asked) == 1
    monkeypatch.setenv("MENDARI_REGISTRY_COUNTERSIGNATURE", "required")
    same(original, send(world), 201)
    assert len(asked) == 1


def test_a_registry_error_cannot_prompt_for_trust_or_reveal_remote_text(
    world: Adopting, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mendari.errors import HubError

    private = "synthetic-remote-never-echo"
    prompt = "acme is signed by ed25519:0123456789abcdef, which this machine has not seen"

    def refused(*args: Any, **kwargs: Any) -> None:
        raise HubError(f"the registry answered HTTP 503: {prompt} {private}")

    monkeypatch.setattr(RegistryClient, "version", refused)
    capsys.readouterr()
    answer = send(world)
    assert answer.status_code == 502 and "key_changed" not in answer.text
    exposed = answer.text + capsys.readouterr().out + json.dumps(only_key(world.store))
    assert all(s not in exposed for s in (KEY, private, prompt))
    assert not pins(world) and not world.versions()


def test_unrecognized_or_inconsistent_registry_evidence_is_refused(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    world.publish()
    version = RegistryClient.version
    for field, value in (
        ("key_id", "unknown-key"),
        ("digest", "unknown-build"),
        ("archive_sha256", "unknown-archive"),
        ("deleted", "unknown-deletion"),
        ("yank", "unknown-withdrawal"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(
                RegistryClient,
                "version",
                lambda *args, field=field, value=value: {**version(*args), field: value},
            )
            refused = send(world, key=field)
            assert refused.status_code == 422 and value not in refused.text, refused.text
            assert not pins(world)
    fetch = hub_routes.fetch

    def inconsistent(*args: Any, **kwargs: Any) -> Any:
        fetched = fetch(*args, **kwargs)
        return replace(fetched, verified=replace(fetched.verified, sha256="a" * 64))

    monkeypatch.setattr(hub_routes, "fetch", inconsistent)
    refused = send(world)
    assert refused.status_code == 422 and "selected" in refused.text
    assert not world.versions()


def test_the_signed_loader_and_verifier_remain_mandatory_on_takeover(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.hub import archive

    world.publish()
    with monkeypatch.context() as patch:
        patch.setattr(RegistryClient, "archive", lambda *args: b"synthetic wrong bytes")
        denied = send(world)
        assert denied.status_code == 422 and "downloaded archive" in denied.text
        assert "synthetic wrong bytes" not in denied.text
    assert only_key(world.store)["state"] == "released"
    assert not world.versions() and pins(world)
    with monkeypatch.context() as patch:
        patch.setattr(RegistryClient, "namespace", lambda *args: {"keys": []})
        denied = send(world)
        assert denied.status_code == 422 and "signing key" in denied.text
        assert not world.versions()
    real = archive.verify
    verified = []

    def check(*args: Any, **kwargs: Any) -> Any:
        verified.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(archive, "verify", check)
    made = send(world)
    one_pull(world, made)
    assert verified


def test_separate_keys_that_race_a_first_pin_must_recheck_it(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    from threading import Barrier

    agent = world.publish()
    world.as_(ORG_A, "agent_author")
    rendezvous = Barrier(2)
    compare = OrgPins.compare_and_set

    def together(pins: OrgPins, registry: str, expected: Any, changes: Any) -> bool:
        if "acme" in changes and expected["acme"] is None:
            rendezvous.wait(timeout=30)
        return compare(pins, registry, expected, changes)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(OrgPins, "compare_and_set", together)
        futures = {key: pool.submit(send, world, key=key) for key in ("one", "two")}
        replies = {key: result.result(timeout=45) for key, result in futures.items()}
    assert sorted(answer.status_code for answer in replies.values()) == [201, 503]
    blocked = next(key for key, response in replies.items() if response.status_code == 503)
    assert "retry-after" in replies[blocked].headers
    world.publish(version="2.0.0")
    again = send(world, key=blocked)
    assert (
        again.status_code == 409 and "already" in again.text and "retry-after" not in again.headers
    )
    assert [v["digest"] for v in world.versions()] == [agent.digest]
    assert usage(world.store)["uploads"] == len(pins(world)) == 1
    assert world.store.db.verify()["ok"]


def test_purging_a_lapsed_key_does_not_let_an_old_generation_zero_worker_pin(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core.db import repeatable

    world.publish()
    world.as_(ORG_A, "agent_author")
    compare = OrgPins.compare_and_set
    ready, resume = Event(), Event()

    def paused(*args: Any, **kwargs: Any) -> bool:
        if not ready.is_set():
            ready.set()
            assert resume.wait(30)
        return compare(*args, **kwargs)

    monkeypatch.setattr(OrgPins, "compare_and_set", paused)
    with instance(world) as other, ThreadPoolExecutor(max_workers=1) as worker:
        old = worker.submit(send, world)
        try:
            assert ready.wait(20)
            prior = only_key(world.store)
            with repeatable(), world.store.db._db.session(exclusive=False, counter=True) as db:
                db.all("UPDATE idempotency_keys SET expires_at = 0")
            assert world.store.db.idempotency.purge() == 1
            latest = world.publish(version="2.0.0")
            reply = send(world, other)
            one_pull(world, reply)
            assert reply.json()["digest"] == latest.digest
            saved = pins(world)
        finally:
            resume.set()
        same(reply, old.result(timeout=30), 201)
    assert pins(world) == saved and len(world.versions()) == 1
    replacement = only_key(world.store)
    assert replacement["generation"] == prior["generation"] == 0
    assert replacement["claim"] != prior["claim"]
    assert replacement["ids"].split()[0] != prior["ids"].split()[0]


def test_a_key_reaching_the_handler_without_a_reservation_is_never_an_unkeyed_pull(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.server.idempotency import ROUTES, Route

    monkeypatch.setitem(ROUTES, ("POST", PATH), Route("excluded", "synthetic unrecognized route"))
    monkeypatch.setattr(hub_routes, "fetch", unexpected)
    refused = send(world)
    assert refused.status_code == 503 and "retry-after" in refused.headers
    assert not business(world.store)["idempotency_keys"] and not world.versions()


def test_a_loader_without_the_last_pin_check_cannot_finish_the_pull(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.hub.pull_log import PullLog

    world.publish()
    with monkeypatch.context() as patch:
        patch.setattr(PullLog, "recheck", lambda self: None)
        refused = send(world)
        assert refused.status_code == 422 and "registry check" in refused.text
        assert not world.versions() and not usage(world.store)["uploads"]
    one_pull(world, send(world))


def test_quota_refuses_a_new_pull_before_fetch_but_permits_recovery(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = world.publish()
    original = send(world)
    one_pull(world, original)
    world.publish(version="2.0.0")
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "store_uploads=1")
    monkeypatch.setattr(hub_routes, "fetch", unexpected)
    refused = send(world, key="another")
    assert refused.status_code == 429 and "retry-after" not in refused.headers
    same(original, send(world), 201)
    assert [v["digest"] for v in world.versions()] == [agent.digest]
    assert usage(world.store)["uploads"] == 1


def test_a_missing_session_or_dropped_reservation_cannot_authorize_an_admission(
    world: Adopting, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.server.auth import Auth

    world.publish()
    acting = Auth.acting

    def without_membership(auth: Auth, request: Any) -> Any:
        principal = acting(auth, request)
        if request.url.path == PATH:
            request.state.member_session = {}
        return principal

    with monkeypatch.context() as patch:
        patch.setattr(Auth, "acting", without_membership)
        patch.setattr(hub_routes, "fetch", unexpected)
        assert send(world).status_code == 403
    store = agents(world.store)
    admit = store.admit

    def without_reservation(*args: Any, **kwargs: Any) -> Any:
        kwargs.pop("pull")
        return admit(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store, "admit", without_reservation)
        denied = send(world)
        assert denied.status_code == 409 and "reservation" in denied.text
        assert "retry-after" not in denied.headers and not world.versions()
    one_pull(world, send(world))


def test_a_signed_archive_that_fails_the_local_detector_exposes_only_a_sanitized_report(
    world: Adopting, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    from mendari.core import telemetry
    from mendari.core.agent import load_agent
    from tests.support.otel_capture import Capture
    from tests.test_store_uploads import SECRET_PHONE, agent_dir

    token, signer = world.publisher("acme")
    root = agent_dir(world.tmp, ACME, case={"message": {"body": f"phone {SECRET_PHONE}"}})
    world.hub.client(token).push(load_agent(root), signer)
    cookie = world.as_(ORG_A, "agent_author")["cookie"]
    capture = Capture()
    capsys.readouterr()
    with telemetry.override(
        tracer_provider=capture.tracer_provider, meter_provider=capture.meter_provider
    ):
        refused = send(world)
    assert refused.status_code == 422 and refused.json()["phi"]["counts"] == {"phone": 1}
    assert refused.json()["request_id"] == refused.headers["x-request-id"]
    output = capsys.readouterr()
    row = only_key(world.store)
    assert row["state"] == "released" and pins(world) and not world.versions()
    assert capture.spans and "mendari.idempotency" in capture.text()
    seen = " ".join((refused.text, caplog.text, output.out, output.err, capture.text()))
    for hidden in (KEY, SECRET_PHONE, cookie.partition("=")[2], token):
        assert hidden not in seen and hidden not in json.dumps(row)
    for field in ("ids", "fingerprint", "claim", "key_hash"):
        assert row[field] not in seen
