# SPDX-License-Identifier: Apache-2.0
"""Machine-readable dry runs. No migration, activation grant or customer identifier."""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from mendari import AuditStore
from mendari.cli import main
from mendari.core import layout, preflight
from mendari.core.activation import PairedPreflight
from mendari.core.migration import migrate_database
from mendari.errors import MendariError, StoreBusy
from mendari.hub.registry import RegistryStore
from tests.conftest import POSTGRES_URL, postgres_target
from tests.support.released import (
    BASELINES,
    catalog,
    contents,
    downgrade,
    execute,
    postgres,
)
from tests.test_layout_bridge import _make
from tests.test_round_trips import target as target

ENGINE = "mendari-engine"
REGISTRY = "mendari-registry"


@pytest.mark.parametrize("phase", ["_checked_layout", "_identity"])
def test_a_busy_probe_cannot_diagnose_store_damage_or_authorize_an_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    target = str(tmp_path / "busy.db")
    _make(target, "engine", BASELINES["engine"].version)
    before = catalog(target), contents(target)

    def busy(*a: Any, **kw: Any) -> None:
        raise StoreBusy("connection", "synthetic private database path")

    monkeypatch.setattr(preflight, phase, busy)
    with pytest.raises(StoreBusy):
        preflight.inspect_database(target, expected=(ENGINE,))
    report = preflight.command(target, expected="engine", direct=False, expected_plan=None)
    assert report["blockers"] == ["unavailable"] and not report["ready"]
    assert report["stores"] == [] and "private" not in json.dumps(report)
    assert (catalog(target), contents(target)) == before


def test_a_paired_check_refuses_divergent_catalogs_before_migration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    from mendari.core import migration
    from mendari.core.db import Session, schema_snapshot

    paths = [str(tmp_path / f"paired-{i}.db") for i in range(2)]
    for i, path in enumerate(paths):
        _make(path, "engine", 4 + i)
    before = [(catalog(name), contents(name)) for name in paths]

    @contextmanager
    def diverged(*args: Any) -> Iterator[tuple[Session, Session]]:
        # Simulate a layout change between the serving and direct snapshots.
        with schema_snapshot(paths[0]) as first, schema_snapshot(paths[1]) as second:
            yield first, second

    monkeypatch.setattr(preflight, "checked_targets", diverged)
    monkeypatch.setattr(migration, "checked_targets", diverged)
    with pytest.raises(migration.DifferentTarget, match="same layout"):
        preflight.inspect_database(paths[0], expected=(ENGINE,))
    with pytest.raises(migration.DifferentTarget, match="same layout"):
        migrate_database(paths[0])
    assert [(catalog(name), contents(name)) for name in paths] == before


def run(
    capsys: pytest.CaptureFixture[str], target: str, *options: str, code: int = 0
) -> dict[str, Any]:
    capsys.readouterr()
    assert main(["migrate", "--db", target, "--check", "--json", *options]) == code
    shown = capsys.readouterr()
    assert not shown.err and target not in shown.out
    assert "private_marker" not in shown.out
    result = json.loads(shown.out)
    assert result["format"] == "mendari.migration-check/1"
    assert result["activation_allowed"] is False
    assert result["ok"] == (code == 0)
    return dict(result)


def test_check_both_catalogs_including_the_unchanged_store(
    db_target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _make(db_target, "engine", BASELINES["engine"].version)
    _make(db_target, "registry", 3)
    before = catalog(db_target), contents(db_target)
    result = run(capsys, db_target, "--expect-stores", "both")
    assert not result["ready"] and result["drain_required"]
    assert len(result["plan_sha256"]) == 64 and not result["blockers"]
    assert result["expected_stores"] == [ENGINE, REGISTRY]
    engine, registry = result["stores"]
    assert engine["action"] == "keep" and engine["ready"]
    assert engine["observed"] == engine["target"]
    assert registry["action"] == "migrate" and not registry["ready"]
    assert registry["rollback"] == "verified_restore_before_admission"
    assert registry["drain_required"] and "verified_backup" in registry["preconditions"]
    backend = "postgres" if postgres(db_target) else "sqlite"
    for side, version in (("observed", 3), ("target", 4)):
        writer = f"mendari-registry/{version}"
        expected = layout.manifests()[backend, writer, 0]
        assert registry[side] == {"writer": writer, "layout": 0, "digest": expected.digest}
    assert run(capsys, db_target, "--expect-stores", "both") == result
    assert before == (catalog(db_target), contents(db_target))
    migrate_database(db_target)
    upgraded = catalog(db_target), contents(db_target)
    stale = run(
        capsys,
        db_target,
        "--expect-stores",
        "both",
        "--expected-plan",
        result["plan_sha256"],
        code=1,
    )
    assert "stale_plan" in stale["blockers"] and not stale["ready"]
    fresh = run(capsys, db_target, "--expect-stores", "both")
    assert fresh["ready"] and not fresh["drain_required"]
    assert all(s["rollback"] == "unchanged" for s in fresh["stores"])
    assert fresh["plan_sha256"] == stale["plan_sha256"] != result["plan_sha256"]
    assert upgraded == (catalog(db_target), contents(db_target))


@pytest.mark.parametrize("present", ["engine", "registry"])
def test_declared_store_set_is_not_inferred_from_what_survived(
    db_target: str, present: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _make(db_target, present, BASELINES[present].version)
    before = catalog(db_target), contents(db_target)
    absent = "registry" if present == "engine" else "engine"
    result = run(capsys, db_target, "--expect-stores", "both", code=1)
    assert f"missing:mendari-{absent}" in result["blockers"]
    assert not result["ready"]
    extra = run(capsys, db_target, "--expect-stores", absent, code=1)
    assert f"unexpected:mendari-{present}" in extra["blockers"]
    assert run(capsys, db_target, "--expect-stores", present)["ready"]
    observed = run(capsys, db_target)
    assert observed["expected_stores"] is None and not observed["ready"]
    assert before == (catalog(db_target), contents(db_target))


def test_damaged_current_pair_lists_known_missing_objects_but_no_unknown_names(
    db_target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    AuditStore(db_target).close()
    RegistryStore(db_target).close()
    execute(
        db_target,
        "DROP INDEX audit_events_prev_hash",
        "DROP INDEX hub_events_prev_hash",
        "CREATE TABLE private_marker (data TEXT)",
    )
    before = catalog(db_target), contents(db_target)
    result = run(capsys, db_target, "--expect-stores", "both", code=1)
    engine, registry = result["stores"]
    assert engine["missing"] == ["index audit_events.audit_events_prev_hash"]
    assert registry["missing"] == ["index hub_events.hub_events_prev_hash"]
    assert engine["unexpected_count"] == 1 and registry["unexpected_count"] == 0
    assert all(s["action"] == "blocked" for s in result["stores"])
    assert not result["ready"]
    assert before == (catalog(db_target), contents(db_target))


def test_configuration_conflict_blocks_the_plan_before_any_ddl(
    db_target: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    AuditStore(db_target).close()
    RegistryStore(db_target).close()
    downgrade(db_target, "engine", to=4)
    downgrade(db_target, "registry", to=3)
    before = catalog(db_target), contents(db_target)
    key = base64.b64encode(bytes(range(32))).decode()
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "example.org/engine")
    monkeypatch.setenv("MENDARI_LOG_KEY", key)
    monkeypatch.setenv("MENDARI_REGISTRY_SIGNING_KEY", key)
    result = run(capsys, db_target, "--expect-stores", "both", code=1)
    assert "identity:mendari-registry" in result["blockers"]
    assert key not in json.dumps(result)
    assert (catalog(db_target), contents(db_target)) == before


def test_never_create_a_missing_file_or_accept_a_dry_run_flag_for_a_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "private_marker.db"
    result = run(capsys, str(path), code=1)
    assert not path.exists() and result["blockers"] == ["unavailable"]
    _make(str(path), "engine", 4)
    before = path.read_bytes()
    for args in (
        ["--json"],
        ["--check-direct"],
        ["--expected-plan", "a" * 64],
        ["--expect-stores", "engine"],
    ):
        assert main(["migrate", "--db", str(path), *args]) == 1
        assert before == path.read_bytes()
        assert "private_marker" not in capsys.readouterr().err


def test_separate_targets_must_name_the_same_postgres_database_and_schema(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    with postgres_target() as serving, postgres_target() as wrong:
        for target in (serving, wrong):
            _make(target, "engine", 4)
        before = [(catalog(t), contents(t)) for t in (serving, wrong)]
        monkeypatch.setenv("DATABASE_URL_UNPOOLED", wrong)
        result = run(capsys, serving, "--check-direct", "--expect-stores", "engine", code=1)
        assert "different_target" in result["blockers"]
        with pytest.raises(MendariError, match="same"):
            migrate_database(serving, migrate_url=wrong)
        assert before == [(catalog(t), contents(t)) for t in (serving, wrong)]
        monkeypatch.setenv("DATABASE_URL_UNPOOLED", serving + "&application_name=private_marker")
        result = run(capsys, serving, "--check-direct", "--expect-stores", "engine")
        assert result["direct"] == "verified" and result["serving_role"] == result["migration_role"]
        assert len(result["database_id"]) == len(result["migration_role"]) == 64
        assert before == [(catalog(t), contents(t)) for t in (serving, wrong)]


def test_a_controller_plan_requires_explicit_deployment_and_integrity_evidence(
    tmp_path: Path,
) -> None:
    from mendari.core.preflight import inspect_database

    target = str(tmp_path / "audit.db")
    _make(target, "engine", BASELINES["engine"].version)
    _make(target, "registry", 3)
    images = {
        "deployment_id": "synthetic-site",
        "predecessor": "sha256:" + "1" * 64,
        "candidate": "sha256:" + "2" * 64,
    }
    seen = inspect_database(target, expected=(ENGINE, REGISTRY))
    report = seen.paired(**images)
    assert isinstance(report, PairedPreflight)
    assert report.stores[0].before == report.stores[0].after
    assert report.stores[1].before.writer == "mendari-registry/3"
    assert report.stores[1].after.writer == "mendari-registry/4"
    assert report.database_id == seen.database_id
    with pytest.raises(MendariError):
        inspect_database(target).paired(**images)
    with pytest.raises(MendariError):
        inspect_database(target, expected=(ENGINE,)).paired(**images)


@pytest.mark.parametrize("target", ["pooler"], indirect=True)
def test_a_pooler_and_direct_connection_can_prove_the_same_live_target(
    target: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    name = urlsplit(target).path.lstrip("/")
    assert re.fullmatch("round_trips_[a-f0-9]{12}", name)
    direct = re.sub(r"/[^/?]+(\?|$)", f"/{name}\\1", POSTGRES_URL, count=1)
    _make(direct, "engine", 5)
    _make(direct, "registry", 3)
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", direct)
    result = run(capsys, target, "--expect-stores", "both", "--check-direct")
    assert result["direct"] == "verified" and result["drain_required"]
    assert result["database_id"] == run(capsys, direct)["database_id"]
    migrate_database(target, migrate_url=direct)
    assert run(capsys, target, "--expect-stores", "both", "--check-direct")["ready"]


def test_empty_and_incomplete_deployments_have_no_activatable_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core.preflight import inspect_database

    path = tmp_path / "private_marker.db"
    path.touch()
    result = run(capsys, str(path), code=1)
    assert "no_store" in result["blockers"] and not path.read_bytes()
    with pytest.raises(MendariError):
        inspect_database(str(path), expected=(REGISTRY, ENGINE))
    monkeypatch.delenv("DATABASE_URL_UNPOOLED", raising=False)
    assert run(capsys, str(path), "--check-direct", code=1)["blockers"] == ["different_target"]
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", "private_marker")
    assert run(capsys, str(path), "--check-direct", code=1)["blockers"] == ["different_target"]
    execute(
        str(path),
        "CREATE TABLE settings (name TEXT, value TEXT)",
        "INSERT INTO settings VALUES ('schema', 'private_marker')",
    )
    report = run(capsys, str(path), "--expect-stores", "engine", code=1)
    assert report["stores"][0]["action"] == "blocked"


def test_the_dry_run_commits_to_both_signing_identities_without_echoing_them(
    db_target: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core.log.integrator import Integrator
    from mendari.hub.log import RegistryLog

    engine, signer, accept = (bytes([n]) * 32 for n in (11, 12, 13))

    def set_key(name: str, key: bytes) -> None:
        monkeypatch.setenv(name, base64.b64encode(key).decode())

    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "private_marker.example/engine")
    monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", "private_marker.example/registry")
    set_key("MENDARI_LOG_KEY", engine)
    set_key("MENDARI_REGISTRY_LOG_KEY", signer)
    set_key("MENDARI_REGISTRY_SIGNING_KEY", accept)
    with AuditStore(db_target) as audit, RegistryStore(db_target) as hub:
        committed = run(capsys, db_target, "--expect-stores", "both")
        set_key("MENDARI_REGISTRY_LOG_KEY", b"X" * 32)
        mismatch = run(capsys, db_target, "--expect-stores", "both", code=1)
        assert "identity:mendari-registry" in mismatch["blockers"]
        set_key("MENDARI_REGISTRY_LOG_KEY", signer)
        assert Integrator(audit, engine).turn().signed
        assert RegistryLog(hub).integrator().turn().signed
    checked = run(capsys, db_target, "--expect-stores", "both")
    assert checked["plan_sha256"] != committed["plan_sha256"]
    for table in ("log_heads", "hub_log_heads"):
        execute(db_target, f"UPDATE {table} SET time = time + 1")
        bad = run(capsys, db_target, "--expect-stores", "both", code=1)
        assert not bad["ready"] and bad["plan_sha256"] != checked["plan_sha256"]
        execute(db_target, f"UPDATE {table} SET time = time - 1")
        assert run(capsys, db_target, "--expect-stores", "both") == checked
    for missing in (
        ("MENDARI_LOG_KEY",),
        ("MENDARI_REGISTRY_LOG_KEY",),
        ("MENDARI_REGISTRY_SIGNING_KEY", "MENDARI_REGISTRY_LOG_KEY"),
    ):
        with monkeypatch.context() as patch:
            for name in missing:
                patch.delenv(name)
            report = run(capsys, db_target, "--expect-stores", "both", code=1)
            assert not report["ready"]
            inventory = run(capsys, db_target)
            assert not inventory["ready"] and len(inventory["stores"]) == 2
            assert not any(s["ready"] for s in inventory["stores"])
    assert all(
        base64.b64encode(k).decode() not in json.dumps(checked) for k in (engine, signer, accept)
    )
    for key in ("MENDARI_LOG_KEY", "MENDARI_REGISTRY_SIGNING_KEY"):
        with monkeypatch.context() as patch:
            patch.setenv(key, base64.b64encode(b"Z" * 32).decode())
            assert not run(capsys, db_target, "--expect-stores", "both", code=1)["ready"]
    with monkeypatch.context() as patch:
        patch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", "private_marker.example/changed")
        assert not run(capsys, db_target, "--expect-stores", "both", code=1)["ready"]
    execute(db_target, "DELETE FROM hub_meta WHERE key='log.root'")
    refused = run(capsys, db_target, "--expect-stores", "both", code=1)
    assert "identity:mendari-registry" in refused["blockers"]
