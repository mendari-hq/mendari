# SPDX-License-Identifier: Apache-2.0
"""An independent machine checks a registry upgrade from public reads alone."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import sys
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from scripts import check_registry_upgrade as check

from mendari import log_format as fmt
from mendari.core.log.heads import verifier_key
from mendari.core.log.tiles import recall_document
from mendari.errors import HubError
from mendari.hub import acceptance, yank
from mendari.hub import checkpoint as signed
from mendari.hub.client import Fetched, RegistryClient, agents_cache, config_dir
from mendari.hub.log import RegistryLog
from mendari.hub.registry import RegistryStore, create_registry_app
from mendari.server import security_log
from mendari.server.app import create_app
from tests.conftest import Registry
from tests.conftest import hosted as as_hosted
from tests.support.log_http import minis
from tests.test_log_scheduled import CRON, SECRET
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


@pytest.mark.usefixtures("manual_turns")
def test_release_needs_the_migrated_pull_and_its_authenticated_idle_turn(
    registry: Registry,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert registry.publish().status_code == 201
    metadata = registry.client.get("/v1/agents/" + SUBJECT.replace("@", "/")).json()
    accepted = tmp_path / "accepted.json"
    accepted.write_text(json.dumps(metadata["checked"]["accepted"]))
    public = registry.client.get("/v1/registry-key").json()
    as_released(registry.operator, db_target)
    checkpoint = tmp_path / "checkpoint.json"
    checkpoint.write_text(json.dumps(registry.operator.checkpoint()))
    with RegistryStore(db_target, migrate=True) as store:
        key = RegistryLog(store).config.key
        assert key
        root = {"origin": ORIGIN, "keys": [fmt.key_text(verifier_key(ORIGIN, key))]}
        listing = {"format": "mendari.registry-keys/2", "keys": [{**public, "log": root}]}
        path = tmp_path / "keys.json"
        path.write_text(json.dumps(listing))
        monkeypatch.setattr(acceptance, "KEYS_FILE", path)
    as_hosted(monkeypatch)
    monkeypatch.setenv("CRON_SECRET", CRON)
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    url = "https://registry.example/registry"
    previous = tmp_path / "previous.json"
    scheduled = tmp_path / "scheduled.json"
    try:
        with (
            TestClient(app) as http,
            _client(replace(registry, client=http), url=url) as client,
        ):
            # Keep the in-process server's access log separate from the operator CLI's stdout.
            monkeypatch.setattr(
                security_log.logger, "handlers", [logging.StreamHandler(io.StringIO())]
            )
            assert http.get("/api/internal/log").status_code == 401
            first = http.get("/api/internal/log", headers=SECRET)
            assert first.status_code == 200 and first.json()["registry"]["leaves"] > 0
            with pytest.raises(check.CheckFailed, match="acceptance"):
                check.verify(client, ref=SUBJECT, checkpoint=checkpoint, release=True)
            # An authentic counter-signature can still be too new to predate migration.
            signer = yank.registry_key()
            assert signer is not None
            day = yank.at(metadata["checked"]["accepted"])
            assert day is not None
            too_early = tmp_path / "earlier-checkpoint.json"
            old_hash = json.loads(checkpoint.read_bytes())["head"]
            too_early.write_text(
                json.dumps(signed.sign(old_hash, day.date() - timedelta(days=1), signer))
            )
            with pytest.raises(check.CheckFailed, match="checkpoint day"):
                check.verify(
                    client, ref=SUBJECT, checkpoint=too_early, accepted=accepted, release=True
                )
            monkeypatch.setattr(check, "RegistryClient", lambda _: nullcontext(client))
            command = [
                "check_registry_upgrade.py",
                "--release",
                "--registry",
                url,
                "--ref",
                SUBJECT,
                "--checkpoint",
                str(checkpoint),
                "--accepted",
                str(accepted),
            ]
            monkeypatch.setattr(sys, "argv", command)
            capsys.readouterr()  # Earlier fixture setup and requests are outside this CLI call.
            assert check.main() == 0
            original = json.loads(capsys.readouterr().out)
            assert original["progress"] == "initial" and original["compared_archive"]
            previous.write_text(json.dumps(original))
            options = ["--previous", str(previous), "--scheduled", str(scheduled), "--idle"]

            def fails(args: list[str]) -> None:
                monkeypatch.setattr(sys, "argv", command + args)
                capsys.readouterr()
                assert check.main() == 1
                captured = capsys.readouterr()
                assert not captured.out and "failed" in captured.err and CRON not in captured.err

            scheduled.write_bytes(first.content)
            fails(options)  # no second signature
            beat = http.get("/api/internal/log", headers=SECRET)
            assert beat.status_code == 200
            turn = beat.json()["registry"]
            assert turn["signed"] and turn["leaves"] == 0
            fails(options[:2])  # an extension or uncorrelated heartbeat cannot release
            fails([*options[:2], "--idle"])
            fails(options[:-1])
            fails(options)  # a stale response cannot be rebound to this newer signature
            scheduled.write_bytes(beat.content)
            monkeypatch.setattr(sys, "argv", command + options)
            assert check.main() == 0
            current = json.loads(capsys.readouterr().out)
            assert current["progress"] == "heartbeat"
            assert current["signed_ms"] > original["signed_ms"]
            assert current["log_size"] == original["log_size"]
            assert hashlib.sha256(current["note"].encode()).hexdigest() == turn["head_sha256"]
            assert current["scheduled_heartbeat"] is True
            for name, value in (
                ("origin", "other"),
                ("root", "0" * 64),
                ("bridge", "1" * 64),
                ("archive_sha256", "2" * 64),
                ("ref", "another/name@1.0.0"),
                ("compared_archive", 1),
                ("compared_archive", False),
                ("signed_ms", 1),
                ("log_size", True),
                ("accepted_sha256", "3" * 64),
                ("checkpoint_sha256", "4" * 64),
                ("progress", "extension"),
            ):
                previous.write_text(json.dumps({**original, name: value}))
                fails(options)
            previous.write_text(json.dumps(original))
            for change in (
                {"more": True},
                {"signed": False},
                {"signed": 1},
                {"alert": "log.failed"},
                {"leaves": 1},
                {"leaves": False},
                {"head_sha256": "5" * 64},
            ):
                scheduled.write_text(json.dumps({**beat.json(), "registry": {**turn, **change}}))
                fails(options)
            for failure in ({"more": True}, {"alert": "failed"}, {"registry": None}):
                scheduled.write_text(json.dumps({**beat.json(), **failure}))
                fails(options)
            scheduled.write_bytes(beat.content)
            app.state.registry_store.create_namespace("growth", "community", "Another")
            grown = http.get("/api/internal/log", headers=SECRET)
            assert grown.status_code == 200
            assert grown.json()["registry"]["leaves"] > 0
            scheduled.write_bytes(grown.content)
            fails(options)
            # A replacement observation may only extend the saved anchor. Never
            # discard the withdrawal set just because this interval was busy.
            extension = tmp_path / "extension.json"
            grow_args = [*options[:2], "--extend"]
            with monkeypatch.context() as changed:

                def inconsistent(*args: object) -> None:
                    raise check.CheckFailed("withdrawals changed")

                changed.setattr(check, "_withdrawals", inconsistent)
                with pytest.raises(check.CheckFailed, match="withdrawals changed"):
                    check.verify(
                        client,
                        ref=SUBJECT,
                        checkpoint=checkpoint,
                        accepted=accepted,
                        previous=previous,
                        idle=True,
                        scheduled=scheduled,
                        release=True,
                    )
                fails(grow_args)
            monkeypatch.setattr(sys, "argv", command + grow_args)
            assert check.main() == 0
            follow = json.loads(capsys.readouterr().out)
            assert follow["progress"] == "extension" and not follow["scheduled_heartbeat"]
            assert follow["previous_sha256"] == check._digest(original)
            extension.write_text(json.dumps(follow))
            later = http.get("/api/internal/log", headers=SECRET)
            assert later.status_code == 200
            scheduled.write_bytes(later.content)
            more = ["--previous", str(extension)]
            fails([*more, *options[2:]])  # dropped anchor
            fails([*options[:2], *more, "--extend"])  # unchanged size
            proof = [*options[:2], *more, *options[2:]]
            for previous_hash in (None, "a" * 64):
                extension.write_text(json.dumps({**follow, "previous_sha256": previous_hash}))
                fails(proof)
            extension.write_text(json.dumps(follow))
            monkeypatch.setattr(sys, "argv", command + proof)
            assert check.main() == 0
            final = json.loads(capsys.readouterr().out)
            assert final["progress"] == "heartbeat" and final["scheduled_heartbeat"]
            assert final["previous_sha256"] == check._digest(follow)
    finally:
        app.state.registry_store.close()


def test_a_growing_tree_must_still_honor_every_earlier_withdrawal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recall = fmt.Recall(SUBJECT, 1, "a" * 64)
    old = fmt.Head(ORIGIN, 2, bytes(32), 100, fmt.recalls_hash([recall]))
    with RegistryClient("https://registry.example") as client:

        def read(route: str, cap: int, **params: int) -> tuple[int, bytes]:
            assert (route, cap, params) == ("recalls", fmt.MAX_RECALLS_BYTES, {"size": 2})
            return 200, recall_document(ORIGIN, 2, [recall])

        monkeypatch.setattr(client, "log_read", read)
        current = {SUBJECT: recall.event_hash, "mendari-test/later@1.0.0": "b" * 64}
        check._withdrawals(client, old, current)
        for changed in ({}, {SUBJECT: "c" * 64}):
            with pytest.raises(check.CheckFailed, match="withdrawal"):
                check._withdrawals(client, old, changed)
        for other in (replace(old, origin="other"), replace(old, recalls=fmt.recalls_hash([]))):
            with pytest.raises(check.CheckFailed, match="withdrawal"):
                check._withdrawals(client, other, current)
        monkeypatch.setattr(client, "log_read", lambda *_args, **_kwargs: (503, b""))
        with pytest.raises(check.CheckFailed, match="unavailable"):
            check._withdrawals(client, old, current)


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
