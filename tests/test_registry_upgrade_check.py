# SPDX-License-Identifier: Apache-2.0
"""An independent machine checks a registry upgrade from public reads alone."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from scripts import check_registry_upgrade as check

from mendari import log_format as fmt
from mendari.core.log.heads import verifier_key
from mendari.errors import HubError
from mendari.hub import acceptance
from mendari.hub.client import Fetched, RegistryClient, agents_cache, config_dir
from mendari.hub.log import RegistryLog
from mendari.hub.registry import RegistryStore, create_registry_app
from tests.conftest import Registry
from tests.test_registry_acceptance import _client
from tests.test_registry_log import ORIGIN, SUBJECT, manual_turns, signing  # noqa: F401
from tests.test_registry_migration import as_released


@pytest.mark.usefixtures("manual_turns")
def test_compare_a_checkpoint_to_the_migrated_tree_and_pull_in_memory(
    registry: Registry, db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert registry.publish().status_code == 201
    record = registry.client.get("/v1/agents/" + SUBJECT.replace("@", "/")).json()["checked"][
        "accepted"
    ]
    accepted = tmp_path / "accepted.json"
    accepted.write_text(json.dumps(record))
    as_released(registry.operator, db_target)
    statement = registry.operator.checkpoint()
    data = tmp_path / "checkpoint.json"
    data.write_text(json.dumps(statement))
    with RegistryStore(db_target, migrate=True) as store:
        log = RegistryLog(store)
        assert log.config.key
        key = verifier_key(ORIGIN, log.config.key)
        public = registry.client.get("/v1/registry-key").json()
        root = {"origin": ORIGIN, "keys": [fmt.key_text(key)]}
        listing = {"format": "mendari.registry-keys/2", "keys": [{**public, "log": root}]}
        path = tmp_path / "keys.json"
        path.write_text(json.dumps(listing))
        monkeypatch.setattr(acceptance, "KEYS_FILE", path)
        assert log.integrator().turn().alert is None
        before = {p for p in config_dir().rglob("*")}
        with (
            TestClient(create_registry_app(store=store)) as app,
            _client(replace(registry, client=app, operator=store)) as client,
        ):
            result = check.verify(client, ref=SUBJECT, checkpoint=data, accepted=accepted)
            assert result["compared_archive"] and result["progress"] == "initial"
            accepted.write_text(json.dumps({**record, "archive_sha256": "0" * 64}))
            with pytest.raises(check.CheckFailed, match="earlier acceptance"):
                check.verify(client, ref=SUBJECT, checkpoint=data, accepted=accepted)
            assert result["bridge"] == statement["head"]
            assert result["root"] == fmt.entry_hash(acceptance.log_root(root)).hex()
            assert result["ref"] == SUBJECT
            assert result["log_size"] > 1
            _require_the_same_counter_signature(client, data, monkeypatch)
            previous = tmp_path / "earlier.json"
            previous.write_text(json.dumps(result))
            with pytest.raises(HubError, match="newer"):
                check.verify(client, ref=SUBJECT, checkpoint=data, previous=previous)
            assert log.integrator().turn(heartbeat=True).signed
            idle = check.verify(client, ref=SUBJECT, checkpoint=data, previous=previous, idle=True)
            assert idle["progress"] == "heartbeat"
            assert idle["log_size"] == result["log_size"]
            assert idle["signed_ms"] > result["signed_ms"]
            previous.write_text(json.dumps(idle))
            store.create_namespace("newer", "community", "Another")
            assert log.integrator().turn().alert is None
            again = check.verify(client, ref=SUBJECT, checkpoint=data, previous=previous)
            assert again["progress"] == "extension"
            assert again["log_size"] > result["log_size"]
            assert again["signed_ms"] > result["signed_ms"]
            with pytest.raises(check.CheckFailed, match="idle heartbeat"):
                check.verify(client, ref=SUBJECT, checkpoint=data, previous=previous, idle=True)
            changes: tuple[dict[str, object], ...] = (
                {"proof": []},
                {"index": False},
                {"leaf": "AAAA"},
                {"head": "other"},
            )
            for change in changes:
                _wrong_evidence(client, data, change, monkeypatch)
            data.write_text(json.dumps(store.checkpoint()))
            with pytest.raises(HubError, match="bridge"):
                check.verify(client, ref=SUBJECT, checkpoint=data)
            data.write_text(json.dumps({**statement, "head": "0" * 64}))
            with pytest.raises(HubError, match="checkpoint"):
                check.verify(client, ref=SUBJECT, checkpoint=data)
        assert not agents_cache().exists()
        assert {p for p in config_dir().rglob("*")} == before


def _require_the_same_counter_signature(
    client: RegistryClient, data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch = check.fetch
    other = Ed25519PrivateKey.generate()

    def changed(ref: str, server: RegistryClient) -> Fetched:
        pulled = fetch(ref, server)
        accepted = pulled.meta["checked"]["accepted"]
        replacement = acceptance.sign(
            **{field: accepted[field] for field in acceptance.NAMED},
            key=other,
        )
        return replace(pulled, meta={**pulled.meta, "checked": {"accepted": replacement}})

    with monkeypatch.context() as isolated:
        isolated.setattr(check, "fetch", changed)
        with pytest.raises(HubError, match="acceptance"):
            check.verify(client, ref=SUBJECT, checkpoint=data)


def _wrong_evidence(
    client: RegistryClient, data: Path, change: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = client.log_read

    def altered(route: str, cap: int, **params: str | int) -> tuple[int, bytes]:
        status, body = original(route, cap, **params)
        if route == "entries/0":
            body = json.dumps({**json.loads(body), **change}).encode()
        return status, body

    with monkeypatch.context() as isolated:
        isolated.setattr(client, "log_read", altered)
        with pytest.raises((HubError, ValueError)):
            check.verify(client, ref=SUBJECT, checkpoint=data)


@pytest.mark.parametrize(
    "source", [None, b"{}", b'{"key_id":"bad","key_id":"bad"}', b"x" * (check.LIMIT + 1)]
)
def test_the_upgrade_command_refuses_incomplete_evidence_before_network_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: bytes | None,
) -> None:
    data = tmp_path / "sensitive-filename"
    if source is not None:
        data.write_bytes(source)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check_registry_upgrade.py",
            "--registry",
            "https://example.invalid",
            "--ref",
            SUBJECT,
            "--checkpoint",
            str(data),
        ],
    )
    monkeypatch.setattr(RegistryClient, "registry_key", lambda _: pytest.fail("unexpected request"))
    assert check.main() == 1
    captured = capsys.readouterr()
    assert not captured.out and "failed" in captured.err
    assert data.name not in captured.err


@pytest.mark.parametrize("failure", [httpx.InvalidURL, httpx.ReadTimeout])
def test_the_upgrade_checker_never_prints_transport_details(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: type[Exception]
) -> None:
    def refused(*args: object, **kwargs: object) -> None:
        raise failure("synthetic-private-detail")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check_registry_upgrade.py",
            "--registry",
            "https://example.invalid",
            "--ref",
            SUBJECT,
            "--checkpoint",
            "synthetic.json",
        ],
    )
    monkeypatch.setattr(check, "verify", refused)
    assert check.main() == 1
    captured = capsys.readouterr()
    assert not captured.out and "synthetic-private-detail" not in captured.err
