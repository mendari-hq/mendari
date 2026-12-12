# SPDX-License-Identifier: Apache-2.0
"""The registry guard, scoped access and less common outcomes of a lost reply."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from time import perf_counter
from typing import Any

import pytest

from mendari.core.db import Session, timing_the_lock
from mendari.core.idempotency import REGISTRY_TABLES, IdempotencyKeys, KeyScope
from mendari.errors import StoreBusy
from mendari.hub import admin_keys, archive, registry
from mendari.hub.opening import Found, Opening
from mendari.server import registry_routes
from mendari.server.auth import person_id
from tests.conftest import encrypted_store, postgres_target
from tests.support import round_trips
from tests.test_idempotency import pooled_database
from tests.test_registry_mount import IDP, World, bearer, served, sign_in_on
from tests.test_registry_retries import (
    APPROVE,
    CASES,
    DECIDE,
    DELETE,
    FIRST,
    ISSUE,
    NAMESPACES,
    RECALL,
    REPLAY,
    SITES,
    TOKENS,
    TYPE,
    Call,
    prepare,
    rows,
    same,
    site_key,
    verified,
)
from tests.test_registry_review import (
    REVIEW,
    REVIEW_ORG,
    VERSION,
    review_org,
    reviewer,
    signing_key,
)
from tests.test_registry_review import (
    world as world,
)


def _business(world: World) -> dict[str, list[dict[str, Any]]]:
    with world.registry._db.snapshot() as db:
        return {
            table: db.all(f"SELECT * FROM hub_{table} ORDER BY 1, 2")
            for table in (
                "events",
                "claims",
                "namespaces",
                "sites",
                "site_keys",
                "publisher_tokens",
                "keys",
                "versions",
                "reviews",
                "acceptances",
                "yanks",
                "deletions",
                "archives",
                "idempotency",
            )
        }


@pytest.mark.parametrize("operation", CASES)
def test_a_short_final_guard_discards_every_staged_row(
    world: World, operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hide a conflicting key in *both* reads. Only the commit guard can stop it."""
    call = prepare(world, operation, monkeypatch)
    if call.path.startswith(REVIEW):
        world.registry.create_namespace("another", "community", "Another")
        winner = Call(
            TYPE.replace("acme", "another"), {"publisher_type": "community"}, call.headers
        )
    else:
        winner = Call(SITES, {"name": "Winner"}, call.headers)
    assert winner.send(world).is_success
    before = _business(world)
    opened, lookup = admin_keys.opened, IdempotencyKeys.look_up
    steps: list[str] = []

    def missed(keys: IdempotencyKeys, scope: KeyScope, hashed: str) -> Any:
        if keys.tables == REGISTRY_TABLES and not steps:
            steps.append("admission")
            return None
        return lookup(keys, scope, hashed)

    def late(db: Session, opening: Opening, key: admin_keys.Pending | None) -> Found:
        assert key is not None
        steps.append("opening")
        db.found[key.slot][0]["retry_expiry"] = None
        return opened(db, opening, key)

    monkeypatch.setattr(IdempotencyKeys, "look_up", missed)
    monkeypatch.setattr(admin_keys, "opened", late)
    result = call.send(world)
    assert result.status_code == 422 and result.json()["error"] == "KeyMismatch", result.text
    assert steps == ["admission", "opening"]
    assert _business(world) == before
    verified(world)


def test_approval_lists_a_pending_recall_once_without_reissuing_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    signing_key(monkeypatch)
    world.published()
    review = reviewer(world)
    recall = Call(f"{VERSION}/recall", RECALL, review)
    original = recall.send(world)
    assert original.status_code == 201
    assert world.http.get(VERSION.replace(REVIEW, "/registry/v1")).status_code == 404
    assert not any(e["event"] in ("agent.published", "agent.yanked") for e in world.events())
    decision = Call(DECIDE, APPROVE, review)
    first = decision.send(world, "approval")
    assert first.status_code == 200
    assert [e["event"] for e in world.events()[-4:]] == [
        "namespace.approved",
        "agent.published",
        "agent.yanked",
        "agent.accepted",
    ]
    assert decision.send(world, "approval", json={"decision": "refuse"}).status_code == 422
    assert decision.send(world, "refusal", json={"decision": "refuse"}).status_code == 409
    monkeypatch.setattr(registry, "_signing_key", lambda *a: pytest.fail("a replay signed"))
    before = _business(world)
    same(original, recall.send(world), 201)
    same(first, decision.send(world, "approval"), 200)
    assert _business(world) == before
    verified(world)


def test_publisher_claim_and_review_authority_are_current(world: World) -> None:
    world.claim()
    mint = Call(TOKENS, ISSUE, world.person())
    issued = mint.send(world)
    assert issued.status_code == 201
    rita = reviewer(world)
    decision = Call(DECIDE, {"decision": "refuse", "note": "not approved"}, rita)
    first = decision.send(world, "refuse")
    same(first, decision.send(world, "refuse"), 200)
    refused = mint.send(world)
    assert refused.status_code == 409 and REPLAY not in refused.headers
    with encrypted_store(world.db) as store:
        membership = store.membership_in_force(person_id(IDP, "rita"), REVIEW_ORG)
        assert membership is not None
        store.set_membership_roles(membership["id"], ["viewer"], org=REVIEW_ORG, changed_by="test")
    denied = decision.send(world, "refuse")
    assert denied.status_code == 403 and REPLAY not in denied.headers
    assert "not approved" not in denied.text
    assert len(rows(world)) == 2


def test_same_person_cannot_review_their_own_claim_or_site(world: World) -> None:
    admin = world.person("acme", sub="rita")
    assert Call(NAMESPACES, {"name": "acme"}, admin).send(world).status_code == 201
    review = reviewer(world)
    refuse = {"decision": "refuse"}
    for path, body in ((DECIDE, refuse), (TYPE, {"publisher_type": "verified"})):
        assert Call(path, body, review).send(world).status_code == 403
    site = Call(SITES, {"name": "Another"}, admin).send(world, "site").json()
    other = world.registry.register_site(org=REVIEW_ORG, name="Ours", by="someone else")
    for target in (site, other):
        denied = Call(f"{REVIEW}/sites/{target['id']}", APPROVE, review).send(world)
        assert denied.status_code == 403 and REPLAY not in denied.headers
    assert len(rows(world)) == 2


def test_unreadable_or_corrupt_key_never_grants_new_work(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = Call(SITES, {"name": "First"}, world.person())

    def busy(keys: IdempotencyKeys, scope: KeyScope, hashed: str) -> None:
        assert keys.tables == REGISTRY_TABLES
        raise StoreBusy("row")

    with monkeypatch.context() as patch:
        patch.setattr(IdempotencyKeys, "look_up", busy)
        blocked = call.send(world)
        assert blocked.status_code == 503 and "Retry-After" in blocked.headers
    assert not rows(world) and not world.registry.sites()
    first = call.send(world)
    assert first.status_code == 201
    (stored,) = rows(world)
    for field, bad in (
        ("ids", "invalid"),
        ("result_kind", "decision"),
        ("route", "POST /api/holds"),
        ("status", 204),
    ):
        with world.registry._db.session(exclusive=False, counter=True) as db:
            db.all(f"UPDATE hub_idempotency SET {field} = ?", (bad,))
        gone = call.send(world)
        assert gone.status_code == 410 and "Retry-After" not in gone.headers
        with world.registry._db.session(exclusive=False, counter=True) as db:
            db.all(f"UPDATE hub_idempotency SET {field} = ?", (stored[field],))
    same(first, call.send(world), 201)
    assert len(world.registry.sites()) == 1


def test_no_duplicate_at_the_rate_limit_and_registry_key_retention(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sign_in_on(monkeypatch)
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    monkeypatch.setenv("MENDARI_REGISTRY_REVIEW_ORG", REVIEW_ORG)
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "on, label=1/min:1")
    cron = "synthetic-registry-purge-credential"
    monkeypatch.setenv("CRON_SECRET", cron)
    review_org(db_target)
    with served(db_target, tmp_path) as app:
        app.claim()
        review = Call(TYPE, {"publisher_type": "verified"}, reviewer(app))
        first = review.send(app)
        assert first.status_code == 200, first.text
        assert review.send(app, "other").status_code == 429
        same(first, review.send(app), 200)
        assert review.send(app, json={"publisher_type": "institutional"}).status_code == 422
        assert Call(SITES, {"name": "retained"}, app.person()).send(app).status_code == 201
        with app.registry._db.session(exclusive=False, counter=True) as db:
            db.all("UPDATE hub_idempotency SET expires_at = 0 WHERE org = ?", (REVIEW_ORG,))
        assert review.send(app).status_code == 429
        result = app.http.get("/api/internal/retention", headers=bearer(cron))
        assert result.status_code == 200, result.text
        assert [row["org"] for row in rows(app)] == ["acme"]
        verified(app)


def test_two_distinct_keys_and_exact_token_cap_boundaries(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.claim()
    admin = world.person()
    call = Call(TOKENS, {**ISSUE, "days": 1}, admin)
    moment = datetime(2026, 12, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(registry, "_now", lambda: moment.isoformat(timespec="seconds"))
    monkeypatch.setattr(registry_routes, "MAX_LIVE_TOKENS", 1)
    monkeypatch.setattr(registry_routes, "MAX_TOKENS_A_DAY", 1)
    first = call.send(world)
    assert first.status_code == 201
    moment += timedelta(days=1, seconds=-1)
    assert call.send(world, "next").status_code == 409
    moment += timedelta(seconds=1)
    next_one = call.send(world, "next")
    assert next_one.status_code == 201
    assert next_one.json()["id"] != first.json()["id"]
    same(first, call.send(world), 201)
    same(next_one, call.send(world, "next"), 201)
    assert len(rows(world)) == 2


def test_revoke_during_publication_keeps_its_own_committed_key(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.claim()
    key = world.key()
    minted = world.mint()
    revoke = Call(f"{TOKENS}/{minted['id']}", None, world.person(), "DELETE")
    keep = world.registry._keep_archive

    ready, proceed = Event(), Event()

    def staged(sha: str, data: bytes) -> None:
        keep(sha, data)
        ready.set()
        assert proceed.wait(20)

    monkeypatch.setattr(world.registry, "_keep_archive", staged)
    with ThreadPoolExecutor(max_workers=1) as pool:
        publication = pool.submit(world.publish, world.agent(), key, bearer(minted["token"]))
        try:
            assert ready.wait(20)
            first = revoke.send(world)
            assert first.status_code == 204
        finally:
            proceed.set()
        assert publication.result().status_code == 403
    same(first, revoke.send(world), 204)
    assert [e["event"] for e in world.events()].count("token.revoked") == 1
    assert not any(e["event"] == "agent.submitted" for e in world.events())
    verified(world)


@pytest.mark.parametrize("backend", ["sqlite", "postgres", "transaction_pool"])
@pytest.mark.parametrize("keyed", [False, True], ids=["plain", "keyed"])
def test_registry_write_costs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    keyed: bool,
) -> None:
    """Run the same sequence on all three backends. Only the registry's lock
    is timed. Report timings without holding shared-machine latency to a budget."""
    sign_in_on(monkeypatch)
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    monkeypatch.setenv("MENDARI_REGISTRY_REVIEW_ORG", REVIEW_ORG)
    signing_key(monkeypatch)
    targets: dict[str, AbstractContextManager[str]] = {
        "sqlite": nullcontext(str(tmp_path / "keys.db")),
        "postgres": postgres_target(),
        "transaction_pool": pooled_database(),
    }
    with ExitStack() as stack:
        url = stack.enter_context(targets[backend])
        review_org(url)
        app = stack.enter_context(served(url, tmp_path))
        admin, review = app.person(), reviewer(app)
        sent: list[tuple[Call, Any, str]] = []
        trips = round_trips.install()
        stack.callback(round_trips.uninstall)
        holds: list[float] = []
        store: Any = app.registry._db
        timed = store._lock_timed

        def measure_hold(*args: Any, **kwargs: Any) -> None:
            with timing_the_lock() as timing:
                timed(*args, **kwargs)
            holds.append(timing.held_ms)

        monkeypatch.setattr(store, "times_lock", True)
        monkeypatch.setattr(store, "_lock_timed", measure_hold)

        def measure(call: Call, key: str, phase: str) -> Any:
            start = perf_counter()
            holds.clear()
            with trips.measure() as seen:
                answer = call.send(app, key if keyed else None)
            elapsed = (perf_counter() - start) * 1000
            sessions = [t for t in seen.exclusive if t.site.startswith("mendari.hub.")]
            if phase == "replay":
                assert not sessions and not holds
            else:
                assert len(holds) == 1
                if backend != "sqlite":
                    (session,) = sessions
                    assert session.statements <= 1
                    if keyed:
                        assert session.statements == session.held_trips == 1
                        assert any("hub_idempotency" in shape for shape in session.shapes)
            print(
                "registry-cost",
                json.dumps(
                    {
                        "backend": backend,
                        "phase": phase,
                        "case": key,
                        "held_ms": sum(holds),
                        "ms": elapsed,
                        "trips": seen.round_trips,
                        "rows": sum(t.rows_under_lock for t in sessions),
                        "bytes": sum(t.param_bytes for t in sessions),
                        "params": sum(t.most_parameters for t in sessions),
                    }
                ),
            )
            return answer

        def perform(case: str, call: Call, status: int) -> dict[str, Any]:
            first = measure(call, case, "keyed" if keyed else "plain")
            assert first.status_code == status, first.text
            sent.append((call, first, case))
            return first.json() if first.content else {}

        perform("claim", Call(NAMESPACES, {"name": "acme"}, admin), 201)
        key = archive.generate_key()
        add = Call(f"{NAMESPACES}/acme/keys", {"public_pem": key[1].decode()}, admin)
        perform("add_key", add, 201)
        perform("existing_key", add, 201)
        token = perform("mint_token", Call(TOKENS, ISSUE, admin), 201)
        published = app.publish(
            app.agent(), archive.load_private_key(key[0]), bearer(token["token"])
        )
        assert published.status_code == 201, published.text
        change = Call(TYPE, {"publisher_type": "verified"}, review)
        perform("set_publisher_type", change, 200)
        perform("same_type", change, 200)
        perform("review", Call(VERSION, FIRST, review), 201)
        perform("decide_claim", Call(DECIDE, APPROVE, review), 200)
        perform("recall", Call(VERSION + "/recall", RECALL, review), 201)
        perform("delete", Call(VERSION + "/delete", DELETE, review), 200)
        revoke = Call(f"{TOKENS}/{token['id']}", None, admin, "DELETE")
        perform("revoke_token", revoke, 204)
        perform("revoked_token", revoke, 204)
        site = perform("register_site", Call(SITES, {"name": "Synthetic site"}, admin), 201)["id"]
        keys = perform(
            "add_site_key", Call(f"{SITES}/{site}/keys", site_key(app, site), admin), 201
        )["keys"]
        perform("decide_site", Call(f"{REVIEW}/sites/{site}", APPROVE, review), 200)
        perform(
            "revoke_site_key",
            Call(f"{SITES}/{site}/keys/{keys[0]['key_id']}", DELETE, admin, "DELETE"),
            200,
        )
        assert len(sent) == 16
        if keyed:
            before = _business(app)
            for call, original, identity in sent:
                same(original, measure(call, identity, "replay"), original.status_code)
            assert _business(app) == before
        assert len(rows(app)) == (16 if keyed else 0)
        verified(app)


def test_approval_does_not_read_or_verify_archive_bytes_under_the_lock(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = prepare(world, "decide_namespace", monkeypatch)
    verified_before_lock: list[str] = []
    genuine = registry._not_genuine
    original = admin_keys.opened

    def checked(*args: Any) -> str | None:
        verified_before_lock.append("checked")
        return genuine(*args)

    def opening(db: Session, requests: Opening, key: admin_keys.Pending | None) -> Found:
        verified_before_lock.append("locked")
        if any(
            isinstance(v, (bytes, memoryview))
            for group in db.found
            for r in group
            for v in r.values()
        ):
            verified_before_lock.append("archive")
        return original(db, requests, key)

    monkeypatch.setattr(registry, "_not_genuine", checked)
    monkeypatch.setattr(admin_keys, "opened", opening)
    first = call.send(world)
    same(first, call.send(world), 200)
    assert verified_before_lock == ["checked", "locked"]
    verified(world)


def test_missing_preliminary_lookup_does_not_sign_a_second_recall(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = prepare(world, "recall_version", monkeypatch)
    first = call.send(world)
    assert first.status_code == 201
    lookup = IdempotencyKeys.look_up
    seen: list[str] = []

    def stale(keys: IdempotencyKeys, scope: KeyScope, hashed: str) -> Any:
        if not seen:
            seen.append("miss")
            return None
        return lookup(keys, scope, hashed)

    monkeypatch.setattr(IdempotencyKeys, "look_up", stale)
    sign = registry.yank.sign

    def signed_again(**kw: Any) -> dict[str, str]:
        seen.append("signed again")
        return sign(**kw)

    monkeypatch.setattr(registry.yank, "sign", signed_again)
    same(first, call.send(world), 201)
    assert seen == ["miss"]


def test_delete_preserves_bytes_if_another_live_record_still_names_them(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Archive signatures normally bind a single version. Simulate an imported duplicate
    reference directly in this disposable store, then remove it before checking the chains."""
    call = prepare(world, "delete_version", monkeypatch)
    with world.registry._db.session(exclusive=True) as db:
        db.all(
            "INSERT INTO hub_versions (namespace, name, version, created_at, "
            "archive_sha256, metadata) "
            "SELECT namespace, name, '9.9.9', created_at, archive_sha256, "
            "metadata FROM hub_versions"
        )
    first = call.send(world)
    same(first, call.send(world), 200)
    with world.registry._db.session(exclusive=True) as db:
        assert db.one("SELECT 1 FROM hub_archives") is not None
        db.all("DELETE FROM hub_versions WHERE version = '9.9.9'")
    assert world.events()[-1]["archive_removed"] is False
    verified(world)


def test_engine_and_registry_on_one_database_do_not_share_keys_after_restart(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sign_in_on(monkeypatch)
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    with served(db_target, tmp_path) as first:
        admin = first.person()
        site = Call(SITES, {"name": "Sample"}, admin)
        hold = Call("/api/holds", {"reason": "separate scope"}, admin)
        made = site.send(first)
        held = hold.send(first)
        assert made.status_code == held.status_code == 201
        assert REPLAY not in made.headers and REPLAY not in held.headers
    with served(db_target, tmp_path) as second:
        same(made, site.send(second), 201)
        assert hold.send(second).headers[REPLAY] == "true"
        with second.registry._db.snapshot() as db:
            assert len(db.all("SELECT * FROM hub_idempotency")) == 1
            assert len(db.all("SELECT * FROM idempotency_keys")) == 1
        verified(second)


def test_approval_rechecks_new_candidate_and_leaves_key_unspent(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = prepare(world, "decide_namespace", monkeypatch)
    original = registry.admin_approval.prepare
    key = archive.generate_key()[1].decode()

    def changed(*args: Any) -> Any:
        result = original(*args)
        with ThreadPoolExecutor(max_workers=1) as publisher:
            publisher.submit(world.registry.add_key, "acme", key).result()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(registry.admin_approval, "prepare", changed)
        busy = call.send(world)
        assert busy.status_code == 503 and "Retry-After" in busy.headers
        assert not rows(world)
        assert world.registry.claims()[0]["status"] == "pending"
        assert not any(e["event"] == "agent.published" for e in world.events())
    first = call.send(world)
    same(first, call.send(world), 200)
    verified(world)


def test_header_and_media_checks_precede_a_cached_result(world: World) -> None:
    call = Call(SITES, {"name": "Sample"}, world.person())
    first = call.send(world)
    assert first.status_code == 201
    sent = [*call.headers.items(), ("Idempotency-Key", "synthetic-resend-canary")]
    for extra, status in (
        ([("x-mendari-org", "acme"), ("x-mendari-org", "other")], 400),
        ([("content-type", "text/plain")], 422),
        ([("content-type", "application/json"), ("content-type", "text/plain")], 422),
        ([("origin", "https://outside.example"), ("sec-fetch-site", "cross-site")], 403),
    ):
        rejected = call.send(world, headers=[*sent, *extra])
        assert rejected.status_code == status and REPLAY not in rejected.headers
        assert "Sample" not in rejected.text
    same(first, call.send(world), 201)
    expected = person_id(IDP, "acme-admin")
    same(first, call.send(world, headers=[*sent, ("x-mendari-principal", expected)]), 201)
    other = world.person("acme", sub="replacement")
    changed = call.send(
        world,
        headers={
            **other,
            "Idempotency-Key": "synthetic-resend-canary",
            "x-mendari-principal": expected,
        },
    )
    assert changed.status_code == 409 and "Retry-After" not in changed.headers
    assert expected not in changed.text and len(world.registry.sites()) == 1


def test_issuing_and_reviewing_are_pinned_to_the_caller_on_replay(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = prepare(world, "review_version", monkeypatch)
    first = call.send(world)
    other = Call(VERSION, FIRST, reviewer(world, "someone-else"))
    second = other.send(world)
    assert first.status_code == second.status_code == 201
    assert (
        first.json()["checked"]["review"]["reviewer"]
        != second.json()["checked"]["review"]["reviewer"]
    )
    same(first, call.send(world), 201)
    same(second, other.send(world), 201)
    before = rows(world)
    assert len(before) == 2
    by_actor = {r["principal"]: r for r in before}
    with world.registry._db.session(exclusive=False, counter=True) as db:
        db.all(
            "UPDATE hub_idempotency SET ids = ? WHERE principal = ?",
            (by_actor[person_id(IDP, "someone-else")]["ids"], person_id(IDP, "rita")),
        )
    wrong = call.send(world)
    assert wrong.status_code == 410 and "Retry-After" not in wrong.headers
    assert FIRST["note"] not in wrong.text
    assert [e["event"] for e in world.events()].count("agent.reviewed") == 2


def test_retries_do_not_add_public_statements_or_move_the_signed_head(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64

    from mendari import log_format as fmt
    from mendari.hub.log import RegistryLog

    sign_in_on(monkeypatch)
    signing_key(monkeypatch)
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    monkeypatch.setenv("MENDARI_REGISTRY_REVIEW_ORG", REVIEW_ORG)
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", "registry.example/mendari/registry-log")
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(b"s" * 32).decode())
    monkeypatch.setattr(RegistryLog, "start", lambda self: None)
    review_org(db_target)
    with served(db_target, tmp_path) as app:
        app.published()
        review = reviewer(app)
        decision = Call(DECIDE, APPROVE, review)
        recall = Call(VERSION + "/recall", RECALL, review)
        delete = Call(VERSION + "/delete", DELETE, review)
        approved = decision.send(app, "approve")
        assert approved.status_code == 200
        log = app.app.state.registry_log
        writer = log.integrator()
        assert writer.turn().alert is None
        prefix = "/registry/v1/log"
        signer = registry.yank.registry_key()
        assert signer is not None
        root = fmt.root_entry(
            app.http.get(prefix + "/root").json()["note"], signer.public_key().public_bytes_raw()
        )
        head = fmt.verify_head(app.http.get(prefix + "/head").json()["note"], root)
        name = "acme/inbox@" + VERSION.split("/")[-1]
        receipt = app.http.get(
            prefix + "/receipts", params={"version": name, "size": head.size, "time": head.time}
        )
        proved = fmt.verify_receipt(receipt.content, root)
        assert proved.leaf.subject == name and proved.payload is not None
        assert "by" not in proved.payload and "org" not in proved.payload
        recalled = recall.send(app, "recall")
        deleted = delete.send(app, "delete")
        assert writer.turn().alert is None
        note = app.http.get(prefix + "/head").json()["note"]
        latest = fmt.verify_head(note, root)
        recalls = fmt.read_recalls(
            app.http.get(prefix + "/recalls", params={"size": latest.size}).content
        )
        assert [r.version for r in recalls.recalls] == [name]
        assert fmt.recalls_hash(recalls.recalls) == latest.recalls
        before = app.registry.head()
        same(approved, decision.send(app, "approve"), 200)
        same(recalled, recall.send(app, "recall"), 201)
        same(deleted, delete.send(app, "delete"), 200)
        assert before == app.registry.head()
        assert app.http.get(prefix + "/head").json()["note"] == note
        verified(app)


def test_a_key_only_noop_checks_the_registry_writer_mark(world: World) -> None:
    """A no-op appends no event, so the event trigger alone cannot fence it.
    Simulate a newer writer taking over this test's disposable registry."""
    from mendari.core.db import SCHEMA_ROW
    from mendari.errors import WriterFenced

    world.claim()
    call = Call(TYPE, {"publisher_type": "community"}, reviewer(world))
    before = world.events()
    mark = registry.REGISTRY_SCHEMA
    with world.registry._db.session(exclusive=True) as db:
        db.all(
            "UPDATE hub_meta SET value = ? WHERE key = ?",
            (f"{mark.name}/{mark.version + 1}", SCHEMA_ROW),
        )
    response = call.send(world)
    assert response.status_code == 503 and response.json()["error"] == "WriterFenced"
    assert isinstance(world.registry.writes_refused, WriterFenced)
    assert world.events() == before and not rows(world)
