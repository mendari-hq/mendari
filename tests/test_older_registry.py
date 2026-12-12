# SPDX-License-Identifier: Apache-2.0
"""A registry the published wheel wrote, running through the opening of its log (ADR-0039)."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import pytest

from mendari import log_format as fmt
from mendari.errors import HubError, MendariError, NotMigrated
from mendari.hub import yank
from mendari.hub.client import RegistryClient, pull
from mendari.hub.log import RegistryLog
from mendari.hub.registry import RegistryStore
from tests.conftest import TRIAGE_DIR
from tests.support.log_tables import direct
from tests.support.older import older_command, older_engine, served_registry
from tests.support.registry import triage_copy
from tests.support.released import catalog, contents, mark_of
from tests.test_older_releases import installed
from tests.test_registry_chain import NAME, NAMESPACE, TRIAGE
from tests.test_registry_migration import SUBJECT, chain

pytestmark = pytest.mark.older


def test_a_live_050_build_remains_pullable_after_opening_rotation_and_restart(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real 0.5.0 registry and client, then a current pull of the same accepted bytes."""
    wheel = installed("0.5.0")
    acceptance = base64.b64encode(os.urandom(32)).decode()
    with older_engine(wheel, tmp_path / "old-registry") as old:
        assert old.step("registry_open", target=db_target, acceptance=acceptance).ok
        assert old.step("registry_create", name=NAMESPACE).ok
        published = old.step("registry_publish", path=str(TRIAGE_DIR))
        assert published.ok and published.result["ok"], published
    old_chain = chain(db_target)
    monkeypatch.setenv(yank.KEY_ENV, acceptance)
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", "registry.example/upgrade")
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setattr(RegistryLog, "start", lambda self: None)
    with RegistryStore(db_target, migrate=True) as current:
        assert current.migrated == (3, 4)
        opened = RegistryLog(current)
        assert opened.integrator().turn().signed
        with opened.snapshot() as view:
            before = view.head
            root = view.trusted.root
            assert fmt.read_receipt(view.receipt(SUBJECT)).note == view.note
        next_seed = base64.b64encode(os.urandom(32)).decode()
        monkeypatch.setenv("MENDARI_REGISTRY_LOG_NEXT_KEY", next_seed)
        assert RegistryLog(current).integrator().turn(introduce=True).introduced
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", next_seed)
    monkeypatch.delenv("MENDARI_REGISTRY_LOG_NEXT_KEY")
    with served_registry(db_target) as registry, RegistryClient(registry.url) as client:
        log = RegistryLog(registry.operator)
        writer = log.integrator()
        assert writer.turn().signed
        with log.snapshot() as view:
            head = fmt.verify_head(view.note, root, view.trusted.introductions)
            assert head.size > before.size and len(view.trusted.introductions) == 1
        previous = older_command(
            wheel, tmp_path / "old-client", "pull", SUBJECT, "--registry", registry.url
        )
        assert previous.returncode == 0, previous.stderr
        assert pull(SUBJECT, client).digest == TRIAGE.digest
        registry.operator.delete(NAMESPACE, NAME, TRIAGE.version, reason="gone", by="operator")
        assert writer.turn().signed
        with pytest.raises(HubError, match="deleted"):
            pull(SUBJECT, client)
        assert registry.operator.verify(head=old_chain[-1][-1])["ok"]
        assert chain(db_target)[: len(old_chain)] == old_chain


@pytest.mark.parametrize("release", ["0.1.2", "0.3.3", "0.5.0"])
def test_a_registry_written_by_the_release_migrates_and_fences_the_running_writer(
    db_target: str, tmp_path: Path, release: str
) -> None:
    old = installed(release)
    removed = triage_copy(tmp_path, f"{NAMESPACE}/removed")
    with older_engine(old, tmp_path / "running") as running:
        assert running.step("registry_open", target=db_target).ok
        assert running.step("registry_create", name=NAMESPACE).ok
        published = running.step("registry_publish", path=str(TRIAGE_DIR), recall=True)
        assert published.ok and published.result["ok"], published
        assert running.step("registry_publish", path=str(removed)).ok
        deleted = running.step(
            "registry_delete", namespace=NAMESPACE, name="removed", version="1.0.0"
        )
        assert deleted.ok, deleted
        mark = {"0.1.2": 1, "0.3.3": 2, "0.5.0": 3}[release]
        assert mark_of(db_target, "registry") == f"mendari-registry/{mark}"
        made = catalog(db_target), contents(db_target)
        with RegistryStore(db_target) as current:
            assert isinstance(current.writes_refused, NotMigrated)
            assert current.verify()["ok"]
        assert (catalog(db_target), contents(db_target)) == made
        old_chain = chain(db_target)
        with RegistryStore(db_target, migrate=True) as current:
            assert current.migrated == (mark, 4)
            moved = chain(db_target)
            assert moved[: len(old_chain)] == old_chain
            with direct(db_target) as db:
                assert db.all("SELECT leaf, seq FROM hub_log_leaves") == [(0, old_chain[-1][0])]
            assert [
                (e[1], e[2], json.loads(e[3]).get("cause")) for e in moved[len(old_chain) :]
            ] == [
                (f"{NAMESPACE}/removed@1.0.0", "agent.yanked", "delete"),
                (SUBJECT, "agent.published", None),
                (SUBJECT, "agent.yanked", "yank"),
            ]
            assert current.verify(head=old_chain[-1][-1])["after_checkpoint"] == 3
            before = contents(db_target)
            stale = running.step("registry_create", name="stale")
            assert not stale.ok, stale
            if mark > 1:
                assert stale.error_type == "WriterFenced", stale
            assert contents(db_target) == before
            current.create_namespace("new", "community", "New publisher")
            assert current.verify()["ok"]
    before = contents(db_target)
    with older_engine(old, tmp_path / "restarted") as restarted:
        refused = restarted.step("registry_open", target=db_target)
        assert not refused.ok and "newer Mendari" in refused.error, refused
    verified = older_command(old, tmp_path / "cli", "registry", "verify", "--db", db_target)
    assert verified.returncode != 0 and "newer Mendari" in verified.stderr, verified
    assert contents(db_target) == before


def test_a_real_legacy_version_can_be_deleted_by_the_older_release_then_migrated(
    db_target: str, tmp_path: Path
) -> None:
    number = "\U0001d7d9" * 60 + ".2.3"  # Four-byte digits in the first part, 64 characters in all.
    assert len(f"acme/legacy@{number}".encode()) == 256  # too long for a leaf, too
    legacy = triage_copy(tmp_path, "acme/legacy", manifest=lambda data: data.update(version=number))
    with older_engine(installed("0.4.1"), tmp_path / "legacy") as old:
        assert old.step("registry_open", target=db_target).ok
        assert old.step("registry_create", name="acme").ok
        published = old.step("registry_publish", path=str(legacy), recall=True)
        assert published.ok and published.result["ok"], published
        before = catalog(db_target), contents(db_target)
        with pytest.raises(MendariError, match=f"acme/legacy@{number}"):
            RegistryStore(db_target, migrate=True)
        assert (catalog(db_target), contents(db_target)) == before
        deleted = old.step("registry_delete", namespace="acme", name="legacy", version=number)
        assert deleted.ok, deleted
    old_chain = chain(db_target)
    with RegistryStore(db_target, migrate=True) as current:
        assert current.migrated == (3, 4)
        assert current.verify()["ok"] and chain(db_target) == old_chain
