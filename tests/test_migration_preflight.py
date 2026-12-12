# SPDX-License-Identifier: Apache-2.0
"""Machine-readable dry runs. No migration, activation grant or customer identifier."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore
from mendari.cli import main
from mendari.core import layout
from mendari.core.activation import PairedPreflight
from mendari.core.migration import migrate_database
from mendari.errors import MendariError
from mendari.hub.registry import RegistryStore
from tests.conftest import postgres_target
from tests.support.released import catalog, contents, downgrade, execute, postgres
from tests.test_layout_bridge import _make

ENGINE = "mendari-engine"
REGISTRY = "mendari-registry"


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
    _make(db_target, "engine", 5)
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
    _make(db_target, present, 5 if present == "engine" else 4)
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
    _make(target, "engine", 5)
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
