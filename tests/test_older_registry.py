# SPDX-License-Identifier: Apache-2.0
"""The registry of the latest published release, from its wheel, and this tree's on one database
(ADR-0028's note of 2026-12-15, ADR-0039). 0.6.0 writes this tree's mark, `mendari-registry/4`,
so the two share it, and the scenario that fences the release is skipped. Once the registry's mark
rises, with the engine's or alone, that one runs and the sharing one is skipped (`is_fenced`,
held by `tests/test_older_releases_rule.py`). It knows nothing of what a migration adds to the
chain: a raise of the mark adds those assertions. Until then a store at an older registry mark is
made by hand (`tests/test_registry_migration.py`)."""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest

from mendari import log_format as fmt
from mendari.errors import HubError, NotMigrated
from mendari.hub import yank
from mendari.hub.client import RegistryClient, pull
from mendari.hub.log import RegistryLog
from mendari.hub.registry import REGISTRY_SCHEMA, RegistryStore
from tests.conftest import TRIAGE_DIR
from tests.support.older import (
    LATEST,
    LATEST_REGISTRY_MARK,
    is_fenced,
    older_command,
    older_engine,
    served_registry,
)
from tests.support.registry import triage_copy
from tests.support.released import catalog, contents, mark_of
from tests.test_older_releases import installed
from tests.test_registry_chain import NAME, NAMESPACE, TRIAGE
from tests.test_registry_migration import SUBJECT, chain

pytestmark = pytest.mark.older

FENCED = is_fenced(LATEST_REGISTRY_MARK, REGISTRY_SCHEMA.mark)
# What `RegistryStore(..., migrate=True)` says it moved on a registry the release made.
MOVED = (int(LATEST_REGISTRY_MARK.rpartition("/")[2]), REGISTRY_SCHEMA.version) if FENCED else None
fenced = pytest.mark.skipif(
    not FENCED,
    reason=f"{LATEST.version} writes this tree's registry mark: no released registry to fence yet",
)
sharing = pytest.mark.skipif(
    FENCED,
    reason=f"{LATEST.version} writes an older registry mark: it cannot share this tree's registry",
)


def test_a_published_version_remains_pullable_after_opening_rotation_and_restart(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The release's registry and client, then a current pull of the same accepted bytes."""
    wheel = installed()
    acceptance = base64.b64encode(os.urandom(32)).decode()
    origin = {"MENDARI_REGISTRY_LOG_ORIGIN": "registry.example/upgrade"}  # it names its own log
    with older_engine(wheel, tmp_path / "old-registry", origin) as old:
        assert old.step("registry_open", target=db_target, acceptance=acceptance).ok
        assert old.step("registry_create", name=NAMESPACE).ok
        published = old.step("registry_publish", path=str(TRIAGE_DIR))
        assert published.ok and published.result["ok"], published
    assert mark_of(db_target, "registry") == LATEST_REGISTRY_MARK
    old_chain = chain(db_target)
    monkeypatch.setenv(yank.KEY_ENV, acceptance)
    monkeypatch.setenv(*next(iter(origin.items())))
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setattr(RegistryLog, "start", lambda self: None)
    with RegistryStore(db_target, migrate=True) as current:
        assert current.migrated == MOVED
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


@sharing
def test_the_release_and_this_tree_write_one_registry_in_turn(
    db_target: str, tmp_path: Path
) -> None:
    """The release makes the registry and keeps running. This tree opens it as it is, with nothing
    to migrate, and writes; the running release writes after it, and so does the release started
    again, whose own `registry verify` passes. Nothing either chained is ever rewritten."""
    old = installed()
    removed = triage_copy(tmp_path, f"{NAMESPACE}/removed")
    with older_engine(old, tmp_path / "running") as running:
        assert running.step("registry_open", target=db_target).ok
        assert running.step("registry_create", name=NAMESPACE).ok
        published = running.step("registry_publish", path=str(TRIAGE_DIR), recall=True)
        assert published.ok and published.result["ok"], published
        assert running.step("registry_publish", path=str(removed)).ok
        assert mark_of(db_target, "registry") == REGISTRY_SCHEMA.mark
        made = catalog(db_target), contents(db_target)
        with RegistryStore(db_target) as current:
            assert current.writes_refused is None and current.verify()["ok"]
        with RegistryStore(db_target, migrate=True) as current:
            assert current.migrated is None
            assert (catalog(db_target), contents(db_target)) == made
            theirs = chain(db_target)
            # This tree withdraws what the release published, and the release goes on.
            current.delete(NAMESPACE, "removed", "1.0.0", reason="gone", by="operator")
            ours = chain(db_target)
            assert ours[: len(theirs)] == theirs and len(ours) > len(theirs)
            assert running.step("registry_create", name="beside").ok
            assert current.verify(head=ours[-1][-1])["ok"]
    both = chain(db_target)
    assert both[: len(ours)] == ours and len(both) > len(ours)
    with older_engine(old, tmp_path / "restarted") as restarted:
        assert restarted.step("registry_open", target=db_target).ok
        assert restarted.step("registry_create", name="after").ok
    verified = older_command(old, tmp_path / "cli", "registry", "verify", "--db", db_target)
    assert verified.returncode == 0, verified.stderr
    with RegistryStore(db_target) as current:
        assert current.verify(head=both[-1][-1])["ok"]
    assert chain(db_target)[: len(both)] == both


@fenced
def test_a_registry_written_by_the_release_migrates_and_fences_the_running_writer(
    db_target: str, tmp_path: Path
) -> None:
    """The release makes the registry and keeps running. This tree writes nothing to it until the
    named migration has run; after it, the running release writes nothing more, the release
    started again refuses the registry, as its `registry verify` does, and this tree writes."""
    old = installed()
    with older_engine(old, tmp_path / "running") as running:
        assert running.step("registry_open", target=db_target).ok
        assert running.step("registry_create", name=NAMESPACE).ok
        published = running.step("registry_publish", path=str(TRIAGE_DIR), recall=True)
        assert published.ok and published.result["ok"], published
        assert mark_of(db_target, "registry") == LATEST_REGISTRY_MARK
        made = catalog(db_target), contents(db_target)
        with RegistryStore(db_target) as current:
            assert isinstance(current.writes_refused, NotMigrated)
            assert current.verify()["ok"]
        assert (catalog(db_target), contents(db_target)) == made
        theirs = chain(db_target)
        with RegistryStore(db_target, migrate=True) as current:
            assert current.migrated == MOVED
            assert mark_of(db_target, "registry") == REGISTRY_SCHEMA.mark
            assert chain(db_target)[: len(theirs)] == theirs
            before = contents(db_target)
            stale = running.step("registry_create", name="stale")
            assert not stale.ok and stale.error_type == "WriterFenced", stale
            assert contents(db_target) == before
            current.create_namespace("new", "community", "New publisher")
            assert current.verify(head=theirs[-1][-1])["ok"]
    before = contents(db_target)
    with older_engine(old, tmp_path / "restarted") as restarted:
        refused = restarted.step("registry_open", target=db_target)
        assert not refused.ok and "newer Mendari" in refused.error, refused
    verified = older_command(old, tmp_path / "cli", "registry", "verify", "--db", db_target)
    assert verified.returncode != 0 and "newer Mendari" in verified.stderr, verified
    assert contents(db_target) == before
