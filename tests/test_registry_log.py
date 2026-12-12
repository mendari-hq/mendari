# SPDX-License-Identifier: Apache-2.0
"""The registry's committed log, alongside the engine's in the same database (ADR-0039)."""

from __future__ import annotations

import base64
import json
import os

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from mendari import log_format as fmt
from mendari import settings
from mendari.core.audit import AuditStore
from mendari.core.log.integrator import Integrator
from mendari.errors import MendariError
from mendari.hub import yank
from mendari.hub.registry import RegistryStore, create_registry_app
from tests.conftest import Registry
from tests.test_registry_chain import NAME, NAMESPACE, TRIAGE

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
        assert Integrator(registry, seed, origin=ORIGIN).turn().signed
        with registry._db.session(exclusive=False) as db:
            engine = db.one("SELECT note FROM log_heads")
            hub = db.one("SELECT note FROM hub_log_heads")
        assert engine and hub
        assert fmt.read_head(fmt.read_note(engine["note"]).text, fmt.ENGINE_LOG).size == 1
        said = fmt.read_head(fmt.read_note(hub["note"]).text, fmt.REGISTRY_LOG)
        assert (said.origin, said.size, said.recalls) == (ORIGIN, 2, fmt.recalls_hash([]))
        assert registry.verify()["ok"] and audit.verify()["ok"]


def test_the_signed_publication_and_withdrawal_disclose_no_private_actor(
    signing: tuple[bytes, bytes], registry: Registry
) -> None:
    seed, public = signing
    assert registry.publish().status_code == 201
    signer = Integrator(registry.operator, seed, origin=ORIGIN)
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
