# SPDX-License-Identifier: Apache-2.0
"""The registry's committed log, alongside the engine's in the same database (ADR-0039)."""

from __future__ import annotations

import base64
import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from mendari import log_format as fmt
from mendari import settings
from mendari.cli import main
from mendari.core import clock
from mendari.core.audit import AuditStore
from mendari.core.log import integrator as integration
from mendari.core.log.integrator import Integrator
from mendari.errors import HubError, MendariError
from mendari.hub import yank
from mendari.hub.client import agents_cache, fetch, pull
from mendari.hub.log import RegistryLog
from mendari.hub.registry import RegistryStore, create_registry_app
from mendari.server.app import create_app
from tests.conftest import Registry
from tests.conftest import hosted as as_hosted
from tests.support.log_http import minis
from tests.test_log_scheduled import CRON, SECRET
from tests.test_registry_acceptance import _client
from tests.test_registry_chain import NAME, NAMESPACE, TRIAGE
from tests.test_registry_claims import Claimed

ORIGIN = "registry.example/mendari/registry-log"
SUBJECT = f"{TRIAGE.id}@{TRIAGE.version}"


@pytest.fixture
def signing(monkeypatch: pytest.MonkeyPatch) -> tuple[bytes, bytes]:
    seed = os.urandom(32)
    acceptance = Ed25519PrivateKey.generate()
    monkeypatch.setenv(yank.KEY_ENV, base64.b64encode(acceptance.private_bytes_raw()).decode())
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", ORIGIN)
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(seed).decode())
    return seed, acceptance.public_key().public_bytes_raw()


@pytest.fixture
def manual_turns(monkeypatch: pytest.MonkeyPatch, signing: tuple[bytes, bytes]) -> None:
    """Use explicit turns so a background signature cannot race an assertion."""
    monkeypatch.setattr(RegistryLog, "start", lambda self: None)


def _head(client: TestClient, root: fmt.TrustEntry) -> fmt.Head:
    keys = fmt.checked_keys(client.get("/v1/log/keys").content, root)
    answer = client.get("/v1/log/head")
    assert answer.status_code == 200
    return fmt.verify_head(answer.json()["note"], root, keys.introductions)


def _leaves(response: Any) -> list[fmt.StreamLeaf]:
    return [
        fmt.StreamLeaf(
            item["index"],
            base64.b64decode(item["leaf"]),
            item["payload"],
            tuple(base64.b64decode(digest) for digest in item["proof"]),
        )
        for item in response.json()["leaves"]
    ]


def test_registry_signing_is_bound_to_its_own_origin_and_key(
    signing: tuple[bytes, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed, _ = signing
    log = settings.registry_log_settings()
    assert log.origin == ORIGIN and log.key == seed
    assert base64.b64encode(seed).decode() not in repr(log)
    monkeypatch.delenv("MENDARI_REGISTRY_LOG_ORIGIN")
    with pytest.raises(MendariError, match="MENDARI_REGISTRY_LOG_ORIGIN"):
        settings.registry_log_settings()
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", ORIGIN)
    monkeypatch.setenv("MENDARI_LOG_KEY", base64.b64encode(seed).decode())
    with pytest.raises(MendariError, match="different"):
        settings.registry_log_settings()
    monkeypatch.delenv("MENDARI_LOG_KEY")
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_NEXT_KEY", base64.b64encode(seed).decode())
    with pytest.raises(MendariError, match="NEXT_KEY"):
        settings.registry_log_settings()


def test_an_unconfigured_registry_draws_a_distinct_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENDARI_PUBLIC_URL", "https://mendari.example")
    monkeypatch.delenv("MENDARI_REGISTRY_LOG_ORIGIN", raising=False)
    monkeypatch.delenv("MENDARI_REGISTRY_LOG_KEY", raising=False)
    assert settings.registry_log_settings().key is None
    one = settings.registry_log_origin()
    assert one.startswith("log.mendari.example/mendari/registry-log/")
    assert one != settings.registry_log_origin()


@pytest.mark.usefixtures("manual_turns")
@pytest.mark.parametrize(
    "operation", ["announce", "publish", "approve", "checkpoint", "countersign", "recall"]
)
def test_registry_operations_share_the_log_acceptance_identity(
    registry: Registry,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    store = registry.operator
    registry.fixture_publisher()
    if operation == "recall":
        assert registry.publish().status_code == 201
    if operation == "approve":
        Claimed(registry, db_target, tmp_path).publish()
    assert RegistryLog(store).integrator().turn().signed
    before = store.verify()
    assert before["ok"]
    public = registry.client.get("/v1/registry-key").json()
    changed = base64.b64encode(os.urandom(32)).decode()
    with monkeypatch.context() as other:
        other.setenv(yank.KEY_ENV, changed)
        if operation in ("announce", "publish"):
            reply = (
                registry.publish()
                if operation == "publish"
                else registry.client.get("/v1/registry-key")
            )
            assert reply.status_code == 503 and changed not in reply.text
        else:
            with pytest.raises(HubError) as rejected:
                if operation == "approve":
                    store.decide_claim("acme", approve=True, by="operator")
                elif operation == "checkpoint":
                    store.checkpoint()
                elif operation == "countersign":
                    store.countersign(by="operator")
                else:
                    store.recall_as_registry(
                        NAMESPACE,
                        NAME,
                        TRIAGE.version,
                        reason="withdrawn",
                        severity="high",
                        by="operator",
                    )
            assert rejected.value.status == 503 and changed not in str(rejected.value)
    assert store.verify() == before
    assert registry.client.get("/v1/registry-key").json() == public


def test_a_lost_signing_turn_keeps_the_hosted_job_incomplete(
    signing: tuple[bytes, bytes], db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with RegistryStore(db_target) as store:
        log = RegistryLog(store)
        assert log.integrator().turn().signed
        store.create_namespace("waiting", "community", "Synthetic")
        with monkeypatch.context() as patch:
            patch.setattr(Integrator, "turn", lambda *a, **kw: integration.Turn(ran=False))
            result, _ = log.scheduled(1.0)
        assert result == {"leaves": 0, "signed": False, "more": True, "alert": None}
        result, _ = log.scheduled(5.0)
        assert result["signed"] and not result["more"]
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", "invalid name")
    with pytest.raises(MendariError, match="MENDARI_REGISTRY_LOG_ORIGIN"):
        settings.registry_log_origin()


def test_registry_and_engine_share_a_database_without_sharing_a_log(
    db_target: str, signing: tuple[bytes, bytes]
) -> None:
    seed, _ = signing
    with AuditStore(db_target) as audit, RegistryStore(db_target) as registry:
        registry.create_namespace("publisher", "community", "Publisher")
        assert Integrator(audit, os.urandom(32)).turn().signed
        # A log key alone cannot introduce itself on a registry.
        assert Integrator(registry, seed, origin=ORIGIN).turn().alert == "log.untrusted"
        assert RegistryLog(registry).integrator().turn().signed
        with registry._db.session(exclusive=False) as db:
            engine = db.one("SELECT note FROM log_heads")
            hub = db.one("SELECT note FROM hub_log_heads")
        assert engine and hub
        assert fmt.read_head(fmt.read_note(engine["note"]).text, fmt.ENGINE_LOG).size == 1
        said = fmt.read_head(fmt.read_note(hub["note"]).text, fmt.REGISTRY_LOG)
        assert (said.origin, said.size, said.recalls) == (ORIGIN, 2, fmt.recalls_hash([]))
        assert registry.verify()["ok"] and audit.verify()["ok"]


@pytest.mark.usefixtures("manual_turns")
def test_the_signed_publication_and_withdrawal_disclose_no_private_actor(
    signing: tuple[bytes, bytes], registry: Registry
) -> None:
    _, public = signing
    assert registry.publish().status_code == 201
    signer = RegistryLog(registry.operator).integrator()
    assert signer.turn().alert is None
    with TestClient(create_registry_app(store=registry.operator)) as client:
        root = fmt.root_entry(client.get("/v1/log/root").json()["note"], public)
        assert root.kind == fmt.REGISTRY_LOG and root.origin == ORIGIN
        keys = fmt.checked_keys(client.get("/v1/log/keys").content, root)
        note = client.get("/v1/log/head").json()["note"]
        first = fmt.verify_head(note, root, keys.introductions)
        params: dict[str, str | int] = {"version": SUBJECT, "size": first.size, "time": first.time}
        receipt = client.get("/v1/log/receipts", params=params)
        assert receipt.status_code == 200
        proved = fmt.verify_receipt(receipt.content, root, keys.introductions)
        assert proved.leaf.org == NAMESPACE and proved.leaf.subject == SUBJECT
        assert proved.note == note and proved.payload is not None
        assert set(proved.payload) == {
            "agent",
            "version",
            "digest",
            "archive_sha256",
            "source_sha256",
        }
        assert proved.payload["digest"] == TRIAGE.digest
        registry.operator.recall_as_registry(
            NAMESPACE, NAME, TRIAGE.version, reason="withdrawn", severity="high", by="private-actor"
        )
        registry.operator.delete(NAMESPACE, NAME, TRIAGE.version, reason="removed", by="operator")
        assert signer.turn().alert is None
        newest = fmt.verify_head(client.get("/v1/log/head").json()["note"], root)
        recalls = fmt.read_recalls(
            client.get("/v1/log/recalls", params={"size": newest.size}).content
        )
        assert [item.version for item in recalls.recalls] == [SUBJECT]
        assert newest.recalls == fmt.recalls_hash(recalls.recalls)
        with registry.operator._db.session(exclusive=False) as db:
            rows = db.all("SELECT payload FROM hub_events WHERE event = 'agent.yanked'")
        assert len(rows) == 1
        public_yank = json.loads(rows[0]["payload"])
        assert set(public_yank) == {"agent", "version", "cause", "source_sha256"}
        assert public_yank["cause"] == "yank"
        assert registry.operator.verify()["ok"]


def test_a_log_without_a_key_is_distinct_from_a_signer_not_caught_up(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with RegistryStore(db_target) as store, TestClient(create_registry_app(store=store)) as client:
        for part in ("keys", "head", "root"):
            assert client.get(f"/v1/log/{part}").status_code == 404
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", ORIGIN)
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(os.urandom(32)).decode())
    with RegistryStore(db_target) as store, pytest.raises(MendariError, match=yank.KEY_ENV):
        RegistryLog(store)


@pytest.mark.usefixtures("manual_turns")
def test_signing_refuses_a_withdrawal_list_too_large_to_serve(
    signing: tuple[bytes, bytes], registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert registry.publish().status_code == 201
    store = registry.operator
    log = RegistryLog(store)
    writer = log.integrator()
    assert writer.turn().signed
    with log.snapshot() as before:
        first = before.head.size
        limit = len(before.recalls())
    store.delete(NAMESPACE, NAME, TRIAGE.version, reason="gone", by="operator")
    with monkeypatch.context() as patch:
        patch.setattr(fmt, "MAX_RECALLS_BYTES", limit)
        blocked = writer.turn()
        assert not blocked.signed and blocked.alert == "log.untrusted"
        assert registry.client.get("/v1/log/head").status_code == 503
        with log.snapshot(first) as kept:
            assert len(kept.recalls()) == limit
    assert writer.turn().signed
    with log.snapshot() as latest:
        assert [item.version for item in fmt.read_recalls(latest.recalls()).recalls] == [SUBJECT]


@pytest.mark.usefixtures("manual_turns")
def test_a_partial_registry_turn_never_signs_past_a_known_withdrawal(
    signing: tuple[bytes, bytes],
    registry: Registry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even a one-event batch cannot expose a published prefix omitting the next withdrawal."""
    assert registry.publish().status_code == 201
    store = registry.operator
    store.delete(NAMESPACE, NAME, TRIAGE.version, reason="gone", by="operator")
    count = store.head()["events"]
    client = registry.client
    monkeypatch.setattr(integration, "MAX_EVENTS", 1)
    writer = RegistryLog(store).integrator()
    for _ in range(count):
        turn = writer.turn(heartbeat=True)
        assert turn.more and turn.leaves == 1 and not turn.signed
        assert client.get("/v1/log/head").status_code == 503
        assert client.get("/v1/log/keys").status_code == 503
    assert writer.turn().signed
    root = fmt.root_entry(client.get("/v1/log/root").json()["note"], signing[1])
    head = _head(client, root)
    assert head.size == count + 1
    recalled = client.get("/v1/log/recalls", params={"size": head.size}).json()["recalls"]
    assert [item["version"] for item in recalled] == [SUBJECT]


@pytest.mark.usefixtures("manual_turns")
def test_pending_claims_and_private_bundles_stay_private_until_approval(
    signing: tuple[bytes, bytes], registry: Registry, db_target: str, tmp_path: Path
) -> None:
    claimed = Claimed(registry, db_target, tmp_path)
    published = claimed.publish()
    claimed.recall()
    log = RegistryLog(registry.operator)
    writer = log.integrator()
    assert writer.turn().alert is None
    client = registry.client
    root = fmt.root_entry(client.get("/v1/log/root").json()["note"], signing[1])
    before = _head(client, root)
    assert before.recalls == fmt.recalls_hash([])
    owner = {"authorization": f"Bearer {claimed.token}"}
    other = {"authorization": f"Bearer {registry.token}"}
    stream = client.get("/v1/log/stream", headers=owner)
    own = _leaves(stream)
    assert fmt.verify_stream(stream.json()["head"], root, claimed.name, own) == len(own)
    decoded = [fmt.decoded(item.entry, "registry") for item in own]
    assert any(
        isinstance(leaf, fmt.EventLeaf) and leaf.kind == "agent.submitted" for leaf in decoded
    )
    for item in own:
        path = f"/v1/log/entries/{item.index}"
        assert client.get(path).status_code == client.get(path, headers=other).status_code == 404
        assert client.get(path, headers=owner).json()["payload"] == item.payload
    bundle = f"/v1/log/tile/entries/000.p/{before.size}"
    assert client.get(bundle).status_code == client.get(bundle, headers=owner).status_code == 404
    subject = f"{published['id']}@{published['version']}"
    assert (
        client.get("/v1/log/receipts", params={"version": subject, "size": before.size}).status_code
        == 404
    )
    registry.operator.decide_claim(claimed.name, approve=True, by="private-reviewer")
    assert writer.turn().alert is None
    after = _head(client, root)
    listed = client.get("/v1/log/recalls", params={"size": after.size}).json()["recalls"]
    assert [item["version"] for item in listed] == [subject]
    report = client.get(f"/v1/log/entries/{listed[0]['index']}")
    assert report.status_code == 200
    assert "private-reviewer" not in report.text and "token:" not in report.text
    assert client.get("/v1/log/stream").status_code == 403
    assert client.get("/v1/log/recalls", params={"size": before.size}).json()["recalls"] == []


def test_the_hosted_job_signs_a_registry_heartbeat_and_stays_authenticated(
    signing: tuple[bytes, bytes], db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_hosted(monkeypatch)
    monkeypatch.setenv("CRON_SECRET", CRON)
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    try:
        with TestClient(app) as client:
            registry = app.state.registry_store
            registry.create_namespace("listed", "community", "Listed")
            assert client.get("/api/internal/log").status_code == 401
            assert client.get("/registry/v1/log/head").status_code == 503
            result = client.get("/api/internal/log", headers=SECRET)
            assert result.status_code == 200 and result.json()["registry"]["signed"]
            root = fmt.root_entry(client.get("/registry/v1/log/root").json()["note"], signing[1])
            first = fmt.verify_head(client.get("/registry/v1/log/head").json()["note"], root)
            assert first.size == 2
            assert client.get("/api/internal/log", headers=SECRET).json()["registry"]["signed"]
            after = fmt.verify_head(client.get("/registry/v1/log/head").json()["note"], root)
            assert after.root == first.root and after.time > first.time
            assert app.state.registry_log.log_lag()["behind"] == 0
    finally:
        app.state.registry_store.close()


@pytest.mark.usefixtures("manual_turns")
def test_a_restart_and_key_rotation_keep_the_accepted_root_and_all_withdrawals(
    signing: tuple[bytes, bytes],
    registry: Registry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert registry.publish().status_code == 201
    store = registry.operator
    store.delete(NAMESPACE, NAME, TRIAGE.version, reason="gone", by="operator")
    monkeypatch.setattr(integration, "CHECKED_A_TURN", 2)
    next_seed = base64.b64encode(os.urandom(32)).decode()
    before = RegistryLog(store)
    assert before.integrator().turn().signed
    with before.snapshot() as view:
        root = fmt.root_entry(before.root(view), signing[1])
        previous = view.head
        assert len(fmt.read_recalls(view.recalls()).recalls) == 1
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_NEXT_KEY", next_seed)
    rotation = RegistryLog(store)
    assert rotation.integrator().turn(introduce=True).introduced
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", next_seed)
    monkeypatch.delenv("MENDARI_REGISTRY_LOG_NEXT_KEY")
    restarted = RegistryLog(store)
    writer = restarted.integrator()
    for _ in range(20):
        turn = writer.turn(heartbeat=True)
        if not turn.more:
            break
    assert turn.alert is None and not turn.more
    with restarted.snapshot() as view:
        assert fmt.root_entry(restarted.root(view), signing[1]) == root
        assert view.head.recalls == previous.recalls
        assert view.head.size == previous.size + 1
        assert len(view.trusted.introductions) == 1
        fmt.verify_head(view.note, root, view.trusted.introductions)
    with store._db.session(exclusive=False) as db:
        assert db.one("SELECT 1 AS present FROM hub_log_walked")


@pytest.mark.usefixtures("manual_turns")
def test_a_validly_signed_head_that_hides_a_withdrawal_fails_the_whole_history_check(
    signing: tuple[bytes, bytes], registry: Registry
) -> None:
    """The signer can lie about the set. The operator's walk of the leaves must catch it."""
    store = registry.operator
    assert registry.publish().status_code == 201
    store.delete(NAMESPACE, NAME, TRIAGE.version, reason="removed", by="operator")
    log = RegistryLog(store)
    writer = log.integrator()
    assert writer.turn().alert is None
    with log.snapshot() as view:
        old = view.head
        lied = replace(old, recalls=fmt.recalls_hash([]))
        assert lied != old
        note = view.trusted.signed(lied, [signing[0]])
        assert view.trusted.head(note) == lied
    store.create_namespace("elsewhere", "community", "Elsewhere")
    assert writer.turn().alert is None and store.verify()["ok"]
    with store._db.session(exclusive=False) as db:
        db.all("UPDATE hub_log_heads SET note = ? WHERE size = ?", (note, old.size))
    result = store.verify()
    assert not result["ok"] and "recalls" in result["problem"]


def test_registry_rotation_selects_only_the_registry_in_a_shared_database(
    db_target: str,
    signing: tuple[bytes, bytes],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    next_key = base64.b64encode(os.urandom(32)).decode()
    with RegistryStore(db_target) as store, AuditStore(db_target) as audit:
        assert RegistryLog(store).integrator().turn().signed
        assert Integrator(audit, os.urandom(32)).turn().signed
        with store._db.snapshot() as db:
            before = db.all("SELECT note FROM log_heads")
        command = ["log", "rotate-key", "--registry", "--db", db_target]
        assert main(command) == 1
        assert "MENDARI_REGISTRY_LOG_NEXT_KEY" in capsys.readouterr().err
        monkeypatch.setenv("MENDARI_REGISTRY_LOG_NEXT_KEY", next_key)
        assert main(command) == 0
        shown = capsys.readouterr().out
        assert "MENDARI_REGISTRY_LOG_KEY" in shown and next_key not in shown
        assert base64.b64encode(signing[0]).decode() not in shown
        assert main(command) == 0
        assert "in force already" in capsys.readouterr().out
        with store._db.snapshot() as db:
            assert db.all("SELECT note FROM log_heads") == before
            assert len(db.all("SELECT note FROM hub_log_heads")) == 2
        assert store.verify()["ok"]


@pytest.mark.usefixtures("manual_turns")
def test_a_real_pull_a_cached_pull_and_a_store_fetch_follow_one_signed_registry(
    signing: tuple[bytes, bytes], registry: Registry
) -> None:
    """Neither a cached archive nor a stale registry response can revive a withdrawn version."""
    assert registry.publish().status_code == 201
    writer = RegistryLog(registry.operator).integrator()
    assert writer.turn().alert is None
    asked: list[str] = []
    target = agents_cache() / TRIAGE.id / TRIAGE.version
    with _client(registry, seen=asked) as client:
        assert pull(SUBJECT, client).digest == TRIAGE.digest
        assert target.is_dir()
        assert pull(SUBJECT, client).digest == TRIAGE.digest
        assert fetch(SUBJECT, client).verified.sha256
        assert len([path for path in asked if path.startswith("/v1/log/receipts?")]) == 3
        registry.operator.create_namespace("other", "community", "Other")
        assert writer.turn().alert is None
        assert pull(SUBJECT, client).digest == TRIAGE.digest
        assert any(path.startswith("/v1/log/proof/consistency?") for path in asked)
        registry.operator.recall_as_registry(
            NAMESPACE, NAME, TRIAGE.version, reason="withdrawn", severity="high", by="operator"
        )
        assert writer.turn().alert is None
        for read in (pull, fetch):
            with pytest.raises(HubError, match="recalled"):
                read(SUBJECT, client)
        registry.operator.delete(NAMESPACE, NAME, TRIAGE.version, reason="removed", by="operator")
        assert writer.turn().alert is None
        with pytest.raises(HubError, match="deleted") as withdrawn:
            pull(SUBJECT, client)
        assert withdrawn.value.status == 410
        assert not target.exists()


@pytest.mark.usefixtures("manual_turns")
@pytest.mark.parametrize("operation", ["delete", "recall"])
def test_a_listed_withdrawal_needs_its_public_statement_before_signing_or_serving(
    signing: tuple[bytes, bytes], registry: Registry, operation: str
) -> None:
    """Incomplete storage must not leave an old signed publication usable as current."""
    from tests.test_registry_statements import recall_of

    assert registry.publish().status_code == 201
    store = registry.operator
    log = RegistryLog(store)
    writer = log.integrator()
    assert writer.turn().alert is None
    with log.snapshot() as before:
        size = before.head.size
    # Suspend the background integrator so this test controls the next signing attempt.
    app: Any = registry.client.app
    app.state.registry_log.stop()
    if operation == "delete":
        store.delete(NAMESPACE, NAME, TRIAGE.version, reason="removed", by="operator")
    else:
        store.recall(NAMESPACE, NAME, TRIAGE.version, recall_of(registry), by="publisher")
    with store._db.session(exclusive=False) as db:
        db.all("DELETE FROM hub_events WHERE event = 'agent.yanked'")
    assert not store.verify()["ok"]
    assert registry.client.get("/v1/log/head").status_code == 503
    turn = writer.turn(heartbeat=True)
    assert not turn.signed and turn.alert == "log.untrusted"
    with store._db.snapshot() as db:
        assert db.one("SELECT MAX(size) AS size FROM hub_log_heads") == {"size": size}


def test_an_idle_registry_refreshes_an_old_head_on_its_first_turn_after_restart(
    signing: tuple[bytes, bytes], db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with RegistryStore(db_target) as store:
        now = clock.epoch_ms()
        monkeypatch.setattr(clock, "epoch_ms", lambda: now - fmt.MAX_HEAD_AGE_MS - 1)
        assert RegistryLog(store).integrator().turn().signed
        monkeypatch.setattr(clock, "epoch_ms", lambda: now)
        log = RegistryLog(store)
        assert log._runner.step()[0].signed
        with log.snapshot() as current:
            assert (current.head.size, current.head.time) == (1, now)
        assert not log._runner.step()[0].signed


@pytest.mark.parametrize("idle", [True, False])
def test_short_hosted_runs_resume_a_walk_under_the_new_key(
    signing: tuple[bytes, bytes], db_target: str, monkeypatch: pytest.MonkeyPatch, idle: bool
) -> None:
    """Every invocation gets a fresh process and time for just one turn."""
    new_key = base64.b64encode(os.urandom(32)).decode()
    with RegistryStore(db_target) as store:
        for index in range(12):
            store.create_namespace(f"namespace-{index}", "community", "Synthetic")
        monkeypatch.setenv("MENDARI_REGISTRY_LOG_NEXT_KEY", new_key)
        log = RegistryLog(store)
        assert log.integrator().turn(introduce=True).introduced
        monkeypatch.delenv("MENDARI_REGISTRY_LOG_NEXT_KEY")
        monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", new_key)
        monkeypatch.setattr(integration, "CHECKED_A_TURN", 3)
        if not idle:
            store.create_namespace("newer", "community", "Synthetic")
        with RegistryLog(store).snapshot() as before:
            now = max(before.head.time, clock.epoch_ms()) + 1_000
        monkeypatch.setattr(clock, "epoch_ms", lambda: now)
        original = Integrator.turn
        elapsed = 0.0
        source = clock.monotonic

        def slow(self: Integrator, **options: bool) -> integration.Turn:
            nonlocal elapsed
            result = original(self, **options)
            elapsed += 5.0
            return result

        monkeypatch.setattr(Integrator, "turn", slow)
        monkeypatch.setattr(clock, "monotonic", lambda: source() + elapsed)
        runs = []
        for _ in range(8):
            result, _ = RegistryLog(store).scheduled(1.0)
            runs.append(result)
            assert result["alert"] is None
            if not result["more"]:
                break
        assert 2 < len(runs) < 8 and runs[-1]["signed"]
        assert store.verify()["ok"]
        with RegistryLog(store).snapshot() as view:
            assert view.head.size == (14 if idle else 15)
            assert view.head.time == now
        with store._db.session(exclusive=False) as db:
            walked = db.one("SELECT walk FROM hub_log_walked")
            assert json.loads(walked["walk"])["size"] >= 14


@pytest.mark.usefixtures("manual_turns")
def test_a_publisher_stream_never_contains_the_reporting_sites_private_evidence(
    signing: tuple[bytes, bytes], registry: Registry, tmp_path: Path
) -> None:
    from tests.test_registry_chain import _share

    assert registry.publish().status_code == 201
    _share(registry, tmp_path)
    store = registry.operator
    assert RegistryLog(store).integrator().turn().signed
    with store._db.snapshot() as db:
        sites = db.all(
            "SELECT e.event, e.payload, l.leaf FROM hub_log_leaves l "
            "JOIN hub_events e ON l.seq = e.seq "
            "WHERE e.event IN ('site.ticket_issued', 'report.shared')"
        )
    assert len(sites) == 2 and all("north-health" in row["payload"] for row in sites)
    client = registry.client
    headers = {"authorization": f"Bearer {registry.fixture_publisher()[0]}"}
    stream = client.get("/v1/log/stream", headers=headers)
    assert stream.status_code == 200
    assert "north-health" not in stream.text
    leaves = _leaves(stream)
    root = fmt.root_entry(client.get("/v1/log/root").json()["note"], signing[1])
    assert fmt.verify_stream(stream.json()["head"], root, NAMESPACE, leaves) == len(leaves)
    assert not {row["leaf"] for row in sites}.intersection(item.index for item in leaves)
    for row in sites:
        entry = f"/v1/log/entries/{row['leaf']}"
        assert client.get(entry, headers=headers).status_code == 404
        assert client.get(entry).status_code == 404
    assert store.verify()["ok"]


@pytest.mark.usefixtures("manual_turns")
def test_a_larger_head_must_follow_the_prior_sizes_latest_heartbeat(
    signing: tuple[bytes, bytes], registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = registry.operator
    assert registry.publish().status_code == 201
    log = RegistryLog(store)
    writer = log.integrator()
    assert writer.turn().signed
    with log.snapshot() as initial:
        now = initial.head.time + 10_000
    monkeypatch.setattr(clock, "epoch_ms", lambda: now)
    assert writer.turn(heartbeat=True).signed
    store.create_namespace("newer", "community", "Synthetic")
    assert writer.turn().signed
    with log.snapshot() as view:
        event = view.db.one("SELECT created_at FROM hub_events ORDER BY seq DESC LIMIT 1")
        assert event and fmt.ms(event["created_at"]) < now
        bad = replace(view.head, time=now - 1)
        note = view.trusted.signed(bad, [signing[0]])
    with store._db.session(exclusive=False) as db:
        db.all(
            "UPDATE hub_log_heads SET note = ?, time = ? WHERE size = ?", (note, bad.time, bad.size)
        )
    assert not store.verify()["ok"]
    for path in ("/v1/log/head", f"/v1/log/recalls?size={bad.size}"):
        response = registry.client.get(path)
        assert response.status_code == 503 and response.json()["error"] == fmt.TIME
    # The preceding size is still good, including the heartbeat.
    with log.snapshot(initial.head.size, now) as prior:
        assert prior.head.time == now
    assert RegistryLog(store).integrator().turn(heartbeat=True).alert == "log.untrusted"


@pytest.mark.usefixtures("manual_turns")
def test_a_backdated_head_is_not_served_or_verified(
    signing: tuple[bytes, bytes], registry: Registry
) -> None:
    assert registry.publish().status_code == 201
    log = RegistryLog(registry.operator)
    assert log.integrator().turn().signed
    with log.snapshot() as view:
        event = view.db.one("SELECT created_at FROM hub_events ORDER BY seq DESC LIMIT 1")
        assert event
        backdated = replace(view.head, time=fmt.ms(event["created_at"]) - 1)
        note = view.trusted.signed(backdated, [signing[0]])
    with registry.operator._db.session(exclusive=False) as db:
        db.all("UPDATE hub_log_heads SET note = ?, time = ?", (note, backdated.time))
    answer = registry.client.get("/v1/log/head")
    assert answer.status_code == 503 and answer.json()["error"] == fmt.TIME
    assert (
        registry.client.get("/v1/log/recalls", params={"size": backdated.size}).status_code == 503
    )
    result = registry.operator.verify()
    assert not result["ok"] and "time" in result["problem"]


@pytest.mark.usefixtures("manual_turns")
@pytest.mark.parametrize("withdrawal", ["yank", "delete"])
def test_withdrawal_rows_without_events_still_block_the_current_head(
    signing: tuple[bytes, bytes],
    registry: Registry,
    withdrawal: str,
) -> None:
    assert registry.publish().status_code == 201
    store = registry.operator
    writer = RegistryLog(store).integrator()
    assert writer.turn().signed
    if withdrawal == "yank":
        store.recall_as_registry(
            NAMESPACE, NAME, TRIAGE.version, reason="gone", severity="high", by="operator"
        )
    else:
        store.delete(NAMESPACE, NAME, TRIAGE.version, reason="gone", by="operator")
    with store._db.session(exclusive=False) as db:
        db.all(
            "DELETE FROM hub_events WHERE event IN "
            "('agent.recalled','agent.deleted','agent.yanked')"
        )
    assert writer.turn(heartbeat=True).alert == "log.untrusted"
    assert registry.client.get("/v1/log/head").status_code == 503


def test_a_full_public_tile_batches_visibility_and_checks_both_levels(
    signing: tuple[bytes, bytes], db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(RegistryLog, "start", lambda self: None)
    with RegistryStore(db_target) as store:
        for i in range(256):
            store.create_namespace(f"listed-{i}", "community", "Synthetic")
        log = RegistryLog(store)
        assert log.integrator().turn().signed
        with log.snapshot() as view:
            original = view.db.one
            checked = []

            def counted(sql: str, *args: Any, **kwargs: Any) -> dict[str, Any] | None:
                if "FROM hub_claims" in sql:
                    checked.append(sql)
                return original(sql, *args, **kwargs)

            monkeypatch.setattr(view.db, "one", counted)
            bundle = view.tile("entries/000", None)
            assert len(checked) == 1
            base = view.tile("0/000", None)
            hashes = [base[i : i + fmt.HASH_BYTES] for i in range(0, len(base), fmt.HASH_BYTES)]
            assert len(fmt.read_entries(bundle, 0, hashes)) == 256
            assert view.tile("1/000.p/1", None) == fmt.tree_levels(hashes)[-1][0]
            assert len(view.tile("0/001.p/1", None)) == fmt.HASH_BYTES
        with TestClient(create_registry_app(store=store)) as client:
            for path in (
                "tile/entries/000.p/1",
                "tile/8/000",
                "tile/0/000.p/1",
                "tile/bad",
                "entries/-1",
                "proof/consistency?from=1&to=258",
            ):
                answer = client.get("/v1/log/" + path)
                assert answer.status_code == 404, (path, answer.text)
        assert store.verify()["ok"]


@pytest.mark.usefixtures("manual_turns")
@pytest.mark.parametrize(
    ("fault", "code"),
    [
        ("payload-shape", fmt.MALFORMED),
        ("payload-keys", fmt.ARTIFACT),
        ("content", fmt.EVENT_HASH),
        ("small", fmt.TOO_LARGE),
        ("origin", fmt.ORIGIN),
        ("time", fmt.FORK),
        ("tile", fmt.TILES),
    ],
)
def test_public_proofs_reject_altered_sources_without_serving_the_payload(
    signing: tuple[bytes, bytes],
    registry: Registry,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    code: str,
) -> None:
    assert registry.publish().status_code == 201
    store = registry.operator
    log = RegistryLog(store)
    assert log.integrator().turn().signed
    with log.snapshot() as snapshot:
        size = snapshot.head.size
    with store._db.session(exclusive=False) as db:
        if fault.startswith("payload") or fault == "content":
            row = db.one("SELECT payload FROM hub_events WHERE event = 'agent.published'")
            assert row
            altered = json.loads(row["payload"])
            altered["archive_sha256"] = "0" * 64
            if fault == "payload-keys":
                altered["private"] = "private-do-not-serve"
            db.all(
                "UPDATE hub_events SET payload = ? WHERE event = 'agent.published'",
                ("[]" if fault == "payload-shape" else json.dumps(altered),),
            )
        elif fault == "origin":
            db.all("UPDATE hub_meta SET value = ? WHERE key = 'log.origin'", ("other/log",))
        elif fault == "time":
            db.all("UPDATE hub_log_heads SET time = time + 1")
        elif fault == "tile":
            db.all("UPDATE hub_log_tiles SET hashes = ?", (bytes(size * fmt.HASH_BYTES),))
        else:
            monkeypatch.setattr(fmt, "MAX_RECEIPT_BYTES", 32)
    result = registry.client.get("/v1/log/receipts", params={"version": SUBJECT, "size": size})
    assert result.status_code == 503 and result.json()["error"] == code, result.text
    assert "private-do-not-serve" not in result.text
    if fault in ("time", "tile"):
        assert not store.verify()["ok"]


def test_the_hosted_registry_does_not_lose_a_committed_write_on_a_missed_turn(
    signing: tuple[bytes, bytes],
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    as_hosted(monkeypatch)
    with RegistryStore(db_target) as store:
        log = RegistryLog(store)
        store.create_namespace("published", "community", "Synthetic")
        with monkeypatch.context() as patch:

            def failed() -> integration.Turn:
                raise RuntimeError("synthetic-private-detail")

            patch.setattr(log._writer, "turn", failed)
            log.after_write()
            assert "synthetic-private-detail" not in caplog.text
            patch.setattr(log._writer, "turn", lambda: integration.Turn(alert="log.untrusted"))
            log.after_write()
            assert "log.untrusted" in caplog.text
        assert log.log_lag()["behind"] == 1
        log.after_write()
        with log.snapshot() as view:
            assert view.head.size == 2
        assert store.verify()["ok"]


def test_two_log_names_must_be_different(
    signing: tuple[bytes, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", ORIGIN)
    with pytest.raises(MendariError, match="different"):
        settings.registry_log_settings()


@pytest.mark.parametrize("raises", [True, False])
def test_a_registry_turn_failure_keeps_the_engine_job_and_reports_the_failure(
    signing: tuple[bytes, bytes],
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raises: bool,
) -> None:
    from tests.support.log_http import signing as engine_signing

    as_hosted(monkeypatch)
    engine_signing(monkeypatch)
    monkeypatch.setenv("CRON_SECRET", CRON)
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))

    def failed(budget_s: float) -> tuple[dict[str, Any], str]:
        if raises:
            raise RuntimeError("private-error")
        return {"alert": "log.order", "more": False, "signed": False}, "log.order"

    monkeypatch.setattr(app.state.registry_log, "scheduled", failed)
    try:
        with TestClient(app) as client:
            answer = client.get("/api/internal/log", headers=SECRET)
            assert answer.status_code == 200 and answer.json()["signed"]
            assert answer.json()["alert"] == ("log.failed" if raises else "log.order")
            assert "private-error" not in answer.text
            with AuditStore(db_target) as store:
                assert store.runs()["log"]["outcome"] == "failed"
    finally:
        app.state.registry_store.close()
