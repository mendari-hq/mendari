# SPDX-License-Identifier: Apache-2.0
"""ADR-0040. A mark is a writer contract, never permission to repair a catalog."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mendari import AuditStore
from mendari.cli import main
from mendari.core.db import found_version
from mendari.core.migration import migrate_database
from mendari.errors import MendariError, NotMigrated
from mendari.hub.registry import RegistryStore
from tests.support.log_tables import direct
from tests.support.released import (
    BASELINES,
    catalog,
    contents,
    downgrade,
    execute,
    make_released,
    postgres,
    raise_rule,
)

STORES = {"engine": AuditStore, "registry": RegistryStore}


def _make(target: str, kind: str, version: int) -> None:
    if version == 1:
        make_released(target, kind)
    else:
        STORES[kind](target).close()
        if version < BASELINES[kind].version:
            downgrade(target, kind, to=version)


@pytest.mark.parametrize(
    ("kind", "version"),
    [(kind, v) for kind, baseline in BASELINES.items() for v in range(1, baseline.version + 1)],
)
def test_each_historical_layout_matches_its_own_catalog_before_a_named_upgrade(
    db_target: str, kind: str, version: int
) -> None:
    _make(db_target, kind, version)
    schema, rows = catalog(db_target), contents(db_target)
    if not postgres(db_target) and version > 1:
        pin = Path(__file__).parent / "pins" / f"mendari-{kind}-{version}.json"
        assert json.loads(json.dumps(schema)) == json.loads(pin.read_bytes())["schema"]
    baseline = BASELINES[kind]
    assert found_version(db_target, baseline) == version
    for reading in (True, False):
        with STORES[kind](db_target, read_only=reading) as store:
            assert store.verify()["ok"]
            if not reading:
                assert isinstance(store.writes_refused, NotMigrated) == (version < baseline.version)
    states = migrate_database(db_target, check=True)
    (present,) = [s for s in states if s.found is not None]
    (absent,) = [s for s in states if s.found is None]
    assert (present.name, present.found, present.layout) == (baseline.name, version, 0)
    assert absent.layout is None
    assert (catalog(db_target), contents(db_target)) == (schema, rows)
    assert sum(s.migrated for s in migrate_database(db_target)) == (version < baseline.version)
    current = catalog(db_target), contents(db_target)
    assert found_version(db_target, baseline) == baseline.version
    assert not any(s.migrated for s in migrate_database(db_target))
    with STORES[kind](db_target, migrate=True) as store:
        assert store.migrated is None and store.verify()["ok"]
    assert (catalog(db_target), contents(db_target)) == current
    with direct(db_target) as db:
        assert db.all(f"SELECT value FROM {baseline.table} WHERE {baseline.key} = 'layout'") == []


@pytest.mark.parametrize("engine", range(1, BASELINES["engine"].version + 1))
@pytest.mark.parametrize("registry", range(1, BASELINES["registry"].version + 1))
def test_mounted_stores_have_distinct_layouts_and_share_the_rate_table(
    db_target: str, engine: int, registry: int
) -> None:
    pair = [("engine", engine), ("registry", registry)]
    for kind, version in pair if (engine + registry) % 2 else reversed(pair):
        _make(db_target, kind, version)
    before = catalog(db_target), contents(db_target)
    states = migrate_database(db_target, check=True)
    assert [(s.found, s.layout) for s in states] == [(engine, 0), (registry, 0)]
    assert (catalog(db_target), contents(db_target)) == before
    current = [baseline.version for baseline in BASELINES.values()]
    assert [s.migrated for s in migrate_database(db_target)] == [
        engine < current[0],
        registry < current[1],
    ]
    assert [s.found for s in migrate_database(db_target, check=True)] == current


@pytest.mark.parametrize(
    ("kind", "change", "diagnosis"),
    [
        ("engine", "DROP INDEX audit_events_prev_hash", "missing.*audit_events_prev_hash"),
        ("engine", "DROP TABLE log_heads", "missing.*log_heads"),
        ("engine", "DROP TABLE audit_events", "missing.*audit_events"),
        ("registry", "DROP TABLE hub_log_leaves", "missing.*hub_log_leaves"),
        ("registry", "DROP INDEX hub_events_statement", "missing.*hub_events_statement"),
        ("engine", "DROP INDEX rate_limits_expiry", "missing.*rate_limits_expiry"),
        ("registry", "DROP TABLE rate_limits", "missing.*rate_limits"),
        ("engine", "ALTER TABLE decisions DROP COLUMN held_from", "changed.*decisions"),
        ("registry", "ALTER TABLE hub_events ADD COLUMN extra TEXT", "changed.*hub_events"),
        ("engine", "CREATE TABLE e6_canary (v INTEGER)", "unexpected"),
        ("registry", "CREATE TABLE hub_e6_canary (v INTEGER)", "unexpected"),
        ("engine", "CREATE VIEW e6_canary AS SELECT 1 AS n", "unexpected"),
        ("registry", "CREATE INDEX e6_canary ON hub_events (seq)", "unexpected"),
    ],
)
def test_equal_marks_never_authorize_repairs_or_undeclared_extensions(
    db_target: str, kind: str, change: str, diagnosis: str
) -> None:
    opener = STORES[kind]
    opener(db_target).close()
    execute(db_target, change)
    before = catalog(db_target), contents(db_target)
    for check in (True, False):
        with pytest.raises(MendariError, match=diagnosis) as error:
            migrate_database(db_target, check=check)
        assert "e6_canary" not in str(error.value) and BASELINES[kind].name in str(error.value)
    with pytest.raises(MendariError, match=diagnosis):
        found_version(db_target, BASELINES[kind])
    for read_only, migrate in [(True, False), (False, False), (False, True)]:
        with pytest.raises(MendariError, match=diagnosis):
            opener(db_target, read_only=read_only, migrate=migrate).close()
    assert (catalog(db_target), contents(db_target)) == before


@pytest.mark.parametrize("kind", STORES)
@pytest.mark.parametrize("fault", ["missing", "wrong", "nonunique", "wrong_index"])
def test_a_name_alone_does_not_identify_a_writer_fence_or_index(
    db_target: str, kind: str, fault: str
) -> None:
    baseline = BASELINES[kind]
    table = baseline.anchor
    STORES[kind](db_target).close()
    if fault == "missing":
        suffix = f" ON {table}" if postgres(db_target) else ""
        execute(db_target, f"DROP TRIGGER {table}_writer{suffix}")
    elif fault == "wrong":
        raise_rule(db_target, kind, baseline.version + 1)
    else:
        index = f"{table}_prev_hash"
        unique, column = ("", "prev_hash") if fault == "nonunique" else ("UNIQUE", "hash")
        execute(
            db_target, f"DROP INDEX {index}", f"CREATE {unique} INDEX {index} ON {table} ({column})"
        )
    before = catalog(db_target), contents(db_target)
    with pytest.raises(MendariError, match=f"layout.*{table}"):
        STORES[kind](db_target, migrate=True).close()
    with pytest.raises(MendariError, match=f"layout.*{table}"):
        migrate_database(db_target, check=True)
    assert (catalog(db_target), contents(db_target)) == before


@pytest.mark.parametrize("kind", STORES)
@pytest.mark.parametrize("marker", ["", "00", "+0", "1", "2", "e6_canary", "0\n", "\u0660"])
def test_an_unrecognized_layout_is_refused_even_with_a_complete_catalog(
    db_target: str, kind: str, marker: str
) -> None:
    STORES[kind](db_target).close()
    baseline = BASELINES[kind]
    with direct(db_target) as db:
        db.all(
            f"INSERT INTO {baseline.table} ({baseline.key}, value) VALUES ('layout', ?)", (marker,)
        )
    before = contents(db_target)
    with pytest.raises(MendariError, match=r"layout") as error:
        migrate_database(db_target, check=True)
    assert "e6_canary" not in str(error.value)
    for reading in (True, False):
        with pytest.raises(MendariError, match=r"layout"):
            STORES[kind](db_target, read_only=reading).close()
    assert contents(db_target) == before


@pytest.mark.parametrize("kind", STORES)
def test_removing_both_anchor_and_metadata_cannot_turn_partial_ddl_into_a_new_store(
    db_target: str, kind: str
) -> None:
    baseline = BASELINES[kind]
    opener = STORES[kind]
    opener(db_target).close()
    execute(db_target, f"DROP TABLE {baseline.table}", f"DROP TABLE {baseline.anchor}")
    before = catalog(db_target), contents(db_target)
    with pytest.raises(MendariError, match=r"layout"):
        opener(db_target, migrate=True).close()
    with pytest.raises(MendariError, match=r"layout"):
        migrate_database(db_target, check=True)
    assert (catalog(db_target), contents(db_target)) == before


def test_check_diagnoses_both_stores_before_upgrading_either(
    db_target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    make_released(db_target, "engine")
    RegistryStore(db_target).close()
    execute(db_target, "DROP INDEX hub_events_statement")
    before = catalog(db_target), contents(db_target)
    assert main(["migrate", "--db", db_target]) == 1
    result = capsys.readouterr()
    assert result.out == "" and "hub_events_statement" in result.err
    assert (catalog(db_target), contents(db_target)) == before
    execute(db_target, "DROP INDEX decisions_created")
    before = catalog(db_target), contents(db_target)
    assert main(["migrate", "--db", db_target, "--check"]) == 1
    result = capsys.readouterr()
    assert result.out == "" and "decisions_created" in result.err
    assert "hub_events_statement" in result.err and "up to date" not in result.err
    assert (catalog(db_target), contents(db_target)) == before


@pytest.mark.parametrize("kind", STORES)
@pytest.mark.parametrize("shared_index", [False, True])
def test_first_open_requires_an_empty_catalog_or_a_verified_peer(
    db_target: str, kind: str, shared_index: bool
) -> None:
    execute(db_target, "CREATE TABLE unrelated_table (n INTEGER)")
    if shared_index:
        execute(db_target, "CREATE INDEX rate_limits_expiry ON unrelated_table (n)")
    before = catalog(db_target), contents(db_target)
    with pytest.raises(MendariError, match="layout") as refused:
        STORES[kind](db_target).close()
    assert "unrelated_table" not in str(refused.value)
    assert (catalog(db_target), contents(db_target)) == before


@pytest.mark.parametrize("kind", STORES)
def test_new_peer_requires_the_existing_stores_entire_catalog(db_target: str, kind: str) -> None:
    STORES[kind](db_target).close()
    execute(db_target, f"DROP INDEX {BASELINES[kind].anchor}_prev_hash")
    before = catalog(db_target), contents(db_target)
    other = "engine" if kind == "registry" else "registry"
    with pytest.raises(MendariError, match="missing"):
        STORES[other](db_target).close()
    assert (catalog(db_target), contents(db_target)) == before


def test_a_mounted_start_beside_a_damaged_store_changes_neither(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.server.app import create_app

    _make(db_target, "engine", 4)
    _make(db_target, "registry", 3)
    execute(db_target, "DROP INDEX hub_events_prev_hash")
    monkeypatch.setenv("MENDARI_MIGRATE", "on")
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    before = catalog(db_target), contents(db_target)
    with pytest.raises(MendariError, match="hub_events_prev_hash"):
        create_app(db_path=db_target)
    assert (catalog(db_target), contents(db_target)) == before


def test_an_old_mark_cannot_disguise_part_of_the_new_catalog(db_target: str) -> None:
    _make(db_target, "registry", 3)
    execute(db_target, "CREATE TABLE hub_log_walked (one INTEGER PRIMARY KEY)")
    before = catalog(db_target), contents(db_target)
    with pytest.raises(MendariError, match=r"layout.*unexpected"):
        RegistryStore(db_target, migrate=True).close()
    assert (catalog(db_target), contents(db_target)) == before


@pytest.mark.parametrize("kind", STORES)
def test_adding_the_other_store_never_rebuilds_damaged_shared_objects(
    db_target: str, kind: str
) -> None:
    STORES[kind](db_target).close()
    execute(db_target, "DROP INDEX rate_limits_expiry")
    before = catalog(db_target), contents(db_target)
    other = "engine" if kind == "registry" else "registry"
    with pytest.raises(MendariError, match=r"missing.*rate_limits_expiry"):
        STORES[other](db_target).close()
    assert (catalog(db_target), contents(db_target)) == before


def test_a_changed_default_and_a_disabled_fence_are_not_the_published_layout(
    db_target: str,
) -> None:
    AuditStore(db_target).close()
    if postgres(db_target):
        execute(db_target, "ALTER TABLE audit_events DISABLE TRIGGER audit_events_writer")
        with pytest.raises(MendariError, match=r"changed.*audit_events_writer"):
            AuditStore(db_target).close()
        execute(
            db_target,
            "ALTER TABLE audit_events ENABLE TRIGGER audit_events_writer",
            "ALTER TABLE store_datasets ALTER COLUMN kind SET DEFAULT 'e6_canary'",
        )
    else:
        # Preserve every other token, including case and quoting.
        with direct(db_target) as db:
            [(ddl,)] = db.all("SELECT sql FROM sqlite_master WHERE name='store_datasets'")
            indexes = db.all(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND tbl_name='store_datasets' AND sql IS NOT NULL"
            )
        execute(
            db_target,
            "DROP TABLE store_datasets",
            ddl.replace("'upload'", "'e6_canary'"),
            *(sql for (sql,) in indexes),
        )
    with pytest.raises(MendariError, match=r"changed.*store_datasets") as error:
        migrate_database(db_target, check=True)
    assert "e6_canary" not in str(error.value)


def test_bad_metadata_cannot_be_read_as_a_store_or_as_an_empty_database(
    db_target: str,
) -> None:
    AuditStore(db_target).close()
    execute(db_target, "ALTER TABLE settings RENAME COLUMN value TO renamed")
    before = catalog(db_target), contents(db_target)
    with pytest.raises(MendariError, match=r"layout.*settings"):
        AuditStore(db_target).close()
    with pytest.raises(MendariError, match=r"layout.*settings"):
        migrate_database(db_target, check=True)
    assert (catalog(db_target), contents(db_target)) == before


@pytest.mark.parametrize("mode", ["DELETE", "WAL"])
def test_refused_sqlite_opens_do_not_change_journal_mode_or_leave_sidecars(
    tmp_path: Path, mode: str
) -> None:
    path = tmp_path / "damaged.db"
    target = str(path)
    AuditStore(target).close()
    execute(target, f"PRAGMA journal_mode={mode}", "DROP INDEX decisions_created")
    before = path.read_bytes()
    for check in (True, False):
        with pytest.raises(MendariError, match="decisions_created"):
            migrate_database(target, check=check)
    for reading in (True, False):
        with pytest.raises(MendariError, match="decisions_created"):
            AuditStore(target, read_only=reading).close()
        assert list(tmp_path.iterdir()) == [path]
        assert path.read_bytes() == before


def test_postgres_catalog_qualification_is_independent_of_the_schema_name() -> None:
    from urllib.parse import quote

    import psycopg
    from psycopg import sql

    from tests.conftest import POSTGRES_URL, postgres_target

    # Use the fixture's own schema. Restore its name for normal fixture cleanup.
    with postgres_target() as target, psycopg.connect(POSTGRES_URL, autocommit=True) as db:
        original = target.rsplit("%3D", 1)[1]
        name = "Layout-" + original
        rename = sql.SQL("ALTER SCHEMA {} RENAME TO {}")
        db.execute(rename.format(sql.Identifier(original), sql.Identifier(name)))
        try:
            target = target.removesuffix(original) + quote(f'"{name}"')
            AuditStore(target).close()
            RegistryStore(target).close()
            assert [s.layout for s in migrate_database(target, check=True)] == [0, 0]
            assert found_version(target, BASELINES["engine"]) == BASELINES["engine"].version
        finally:
            db.execute(rename.format(sql.Identifier(name), sql.Identifier(original)))


@pytest.mark.parametrize("kind", STORES)
def test_explicit_zero_needs_the_same_catalog_as_an_absent_marker(
    db_target: str, kind: str
) -> None:
    baseline = BASELINES[kind]
    STORES[kind](db_target).close()
    execute(
        db_target, f"INSERT INTO {baseline.table} ({baseline.key}, value) VALUES ('layout', '0')"
    )
    assert found_version(db_target, baseline) == baseline.version
    execute(db_target, f"DROP INDEX {baseline.anchor}_prev_hash")
    with pytest.raises(MendariError, match="missing"):
        found_version(db_target, baseline)


@pytest.mark.parametrize(
    ("kind", "ddl"),
    [
        ("engine", "CREATE VIEW settings AS SELECT 1 AS n"),
        ("registry", "CREATE VIEW hub_events AS SELECT 1 AS seq"),
        ("engine", "CREATE TABLE audit_events_prev_hash (n INTEGER)"),
        ("registry", "CREATE TABLE hub_events_prev_hash (n INTEGER)"),
    ],
)
def test_an_object_of_the_wrong_kind_cannot_look_like_a_new_store(
    db_target: str, kind: str, ddl: str
) -> None:
    execute(db_target, ddl)
    before = catalog(db_target), contents(db_target)
    with pytest.raises(MendariError, match="layout"):
        found_version(db_target, BASELINES[kind])
    with pytest.raises(MendariError, match="layout"):
        STORES[kind](db_target).close()
    assert (catalog(db_target), contents(db_target)) == before


def test_an_existing_shared_table_is_required_even_for_the_first_peer_open(db_target: str) -> None:
    RegistryStore(db_target).close()
    execute(db_target, "DROP TABLE rate_limits")
    with pytest.raises(MendariError, match=r"missing.*rate_limits"):
        AuditStore(db_target).close()
    assert "rate_limits" not in catalog(db_target)["columns"]


def test_a_complete_shared_table_alone_is_not_an_empty_database(db_target: str) -> None:
    from mendari.core.rate_buckets import SCHEMA

    execute(db_target, *SCHEMA.split(";"))
    before = catalog(db_target), contents(db_target)
    for opener in STORES.values():
        with pytest.raises(MendariError, match="layout"):
            opener(db_target).close()
    assert (catalog(db_target), contents(db_target)) == before


def test_an_older_label_does_not_make_an_older_catalog(db_target: str) -> None:
    AuditStore(db_target).close()
    execute(db_target, "UPDATE settings SET value='mendari-engine/2' WHERE name='schema'")
    before = catalog(db_target), contents(db_target)
    for migrate in (False, True):
        with pytest.raises(MendariError, match=r"mendari-engine/2 layout.*decisions"):
            AuditStore(db_target, migrate=migrate).close()
    assert (catalog(db_target), contents(db_target)) == before
    downgrade(db_target, "engine", to=2)
    with AuditStore(db_target) as store, pytest.raises(NotMigrated):
        store.rate_take("bucket", 1000, 1000, 1)
