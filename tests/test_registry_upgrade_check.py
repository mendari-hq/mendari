# SPDX-License-Identifier: Apache-2.0
"""An independent machine checks a registry upgrade from public reads alone."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mendari import log_format as fmt
from mendari.core.log.heads import verifier_key
from mendari.errors import HubError
from mendari.hub import acceptance
from mendari.hub.client import RegistryClient, agents_cache, config_dir
from mendari.hub.log import RegistryLog
from mendari.hub.registry import RegistryStore, create_registry_app
from scripts import check_registry_upgrade as check
from tests.conftest import Registry
from tests.test_registry_acceptance import _client
from tests.test_registry_log import ORIGIN, SUBJECT, manual_turns, signing  # noqa: F401
from tests.test_registry_migration import as_released


@pytest.mark.usefixtures("manual_turns")
def test_compare_a_checkpoint_to_the_migrated_tree_and_pull_in_memory(
    registry: Registry, db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert registry.publish().status_code == 201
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
        with TestClient(create_registry_app(store=store)) as app:
            with _client(replace(registry, client=app, operator=store)) as client:
                result = check.verify(client, ref=SUBJECT, checkpoint=data)
                assert result["bridge"] == statement["head"]
                assert result["root"] == fmt.entry_hash(acceptance.log_root(root)).hex()
                assert result["ref"] == SUBJECT
                assert result["log_size"] > 1
                previous = tmp_path / "earlier.json"
                previous.write_text(json.dumps(result))
                with pytest.raises(HubError, match="newer"):
                    check.verify(client, ref=SUBJECT, checkpoint=data, previous=previous)
                store.create_namespace("newer", "community", "Another")
                assert log.integrator().turn().alert is None
                again = check.verify(client, ref=SUBJECT, checkpoint=data, previous=previous)
                assert again["log_size"] > result["log_size"]
                assert again["signed_ms"] > result["signed_ms"]
                for change in ({"proof": []}, {"index": False}, {"leaf": "AAAA"}, {"head": "other"}):
                    _wrong_evidence(client, data, change, monkeypatch)
                data.write_text(json.dumps(store.checkpoint()))
                with pytest.raises(HubError, match="bridge"):
                    check.verify(client, ref=SUBJECT, checkpoint=data)
                data.write_text(json.dumps({**statement, "head": "0" * 64}))
                with pytest.raises(HubError, match="checkpoint"):
                    check.verify(client, ref=SUBJECT, checkpoint=data)
        assert not agents_cache().exists()
        assert {p for p in config_dir().rglob("*")} == before


def _wrong_evidence(
    client: RegistryClient, data: Path, change: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(change, dict)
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
