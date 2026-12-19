# SPDX-License-Identifier: Apache-2.0
"""Only a compiled, explicit reader may tolerate an exact additive layout."""

from __future__ import annotations

import hashlib
import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core import preflight
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.layout import LayoutError
from mendari.core.migration import migrate_database
from mendari.errors import MendariError
from mendari.hub.registry import RegistryStore
from tests.conftest import postgres_target
from tests.support.queue_layout import AGENT, MARKER, OWNER, five, indexes
from tests.support.released import BASELINES, catalog, contents, execute, postgres


def test_the_installed_manifests_are_immutable_and_exhaustive() -> None:
    from mendari.core import layout

    known: Any = layout.manifests()
    assert set(known) == {
        (backend, f"{baseline.name}/{writer}", 0)
        for backend in ("sqlite", "postgres")
        for baseline in BASELINES.values()
        for writer in range(1, baseline.version + 1)
    } | {(backend, "mendari-engine/5", 1) for backend in ("sqlite", "postgres")}
    for key, manifest in known.items():
        assert len(manifest.digest) == 64
        if manifest.revision:
            assert manifest.predecessor == 0
            original = known[key[0], key[1], 0]
            assert original.objects.items() <= manifest.objects.items()
            assert manifest.objects.keys() - original.objects.keys() == {
                f"index decisions.{OWNER}",
                f"index decisions.{AGENT}",
            }
            with pytest.raises(ValueError):
                original.extended({"table decisions": ""})
        else:
            assert manifest.predecessor is None
        with pytest.raises(FrozenInstanceError):
            manifest.revision = 1
        with pytest.raises(TypeError):
            manifest.objects["table decisions"] = ""
        with pytest.raises(TypeError):
            known[key] = None


@pytest.mark.parametrize("first", ["engine", "registry"])
def test_recognition_keeps_an_explicit_queue_layout_without_creating_it(
    db_target: str, first: str
) -> None:
    """The explicit queue layout is `/5`'s revision 1, as a site of 0.5.2 has it. This release
    reads it as that, exactly, and makes nothing: opens, the preflight and `--check` leave it as it
    was, and the plan is the named step to `/6`, whose revision 0 holds the same indexes."""
    from mendari.core import layout

    backend = "postgres" if postgres(db_target) else "sqlite"
    if first == "registry":
        RegistryStore(db_target).close()
    with AuditStore(db_target, migrate=True) as store:
        assert store._db.layout_revision == 0
        store.hold_automation(
            org="fixture", agent_id=None, agent_digest=None, reason="seed", set_by="owner"
        )
        assert store.verify()["ok"]
    expected = preflight.SETS["both" if first == "registry" else "engine"]
    initial = preflight.inspect_database(db_target, expected=expected).fields()
    assert initial["ready"] and initial["stores"][0]["observed"]["layout"] == 0
    five(db_target, 1)
    after = preflight.inspect_database(db_target, expected=expected)
    assert after.fields(expected_plan=initial["plan_sha256"])["blockers"] == ["stale_plan"]
    assert after.fields()["ok"] and after.fields()["drain_required"]
    if first == "engine":
        RegistryStore(db_target).close()  # first creation beside an expanded, verified peer
    expected = preflight.SETS["both"]
    before = catalog(db_target), contents(db_target)
    report = preflight.inspect_database(db_target, expected=expected)
    assert report.fields()["ok"] and not report.fields()["ready"]
    assert not report.fields()["activation_allowed"]
    engine, registry = report.fields()["stores"]
    assert registry["action"] == "keep" and not registry["drain_required"]
    assert registry["observed"] == registry["target"] and registry["target"]["layout"] == 0
    assert engine["action"] == "migrate" and engine["drain_required"]
    known = layout.manifests()
    assert engine["observed"] == {
        "writer": "mendari-engine/5",
        "layout": 1,
        "digest": known[backend, "mendari-engine/5", 1].digest,
    }
    assert engine["target"] == {
        "writer": ENGINE_SCHEMA.mark,
        "layout": 0,
        "digest": known[backend, ENGINE_SCHEMA.mark, 0].digest,
    }
    # `/6` less its fence is `/5` revision 1: the step adds no object, it raises the mark.
    assert not engine["missing"] and engine["unexpected_count"] == 0
    plan = report.paired(
        deployment_id="synthetic-site",
        predecessor="sha256:" + "a" * 64,
        candidate="sha256:" + "b" * 64,
    )
    assert [store.before == store.after for store in plan.stores] == [False, True]
    for reading in (False, True):
        with AuditStore(db_target, read_only=reading) as store:
            assert store._db.layout_revision == 1
            assert store.verify()["ok"] and store.migrated is None
        with RegistryStore(db_target, read_only=reading) as peer:
            assert peer._db.layout_revision == 0
            assert peer.verify()["ok"]
    states = migrate_database(db_target, check=True)
    assert states[0].layout == 1 and states[0].due
    assert (catalog(db_target), contents(db_target)) == before


def test_neither_indexes_nor_a_layout_marker_can_authorize_a_partial_catalog(
    db_target: str,
) -> None:
    """At `/6` the indexes are revision 0's, and neither one less nor a marker of revision 1 makes
    another layout of it. At `/5`, where they were a revision of their own, the indexes without
    the marker, or the marker without both, are refused as they always were."""
    AuditStore(db_target).close()
    execute(db_target, f"DROP INDEX {AGENT}")
    opens: list[dict[str, Any]] = [{}, {"migrate": True}, {"read_only": True}]
    for told in opens:
        with pytest.raises(MendariError, match=f"missing.*{AGENT}"):
            AuditStore(db_target, **told).close()
    execute(db_target, indexes(db_target)[1], MARKER)
    with pytest.raises(MendariError, match="unknown"):
        AuditStore(db_target, migrate=True).close()
    execute(db_target, "DELETE FROM settings WHERE name = 'layout'")
    five(db_target, 0)
    execute(db_target, *indexes(db_target))
    with pytest.raises(MendariError, match="unexpected"):
        AuditStore(db_target).close()
    execute(db_target, MARKER, f"DROP INDEX {AGENT}")
    with pytest.raises(MendariError, match=f"missing.*{AGENT}"):
        AuditStore(db_target, migrate=True).close()
    report = preflight.inspect_database(db_target, expected=preflight.SETS["engine"]).fields()
    assert not report["ok"] and report["stores"][0]["missing"] == (f"index decisions.{AGENT}",)
    assert report["stores"][1]["action"] == "absent"
    assert report["blockers"] == ["layout:mendari-engine"]
    execute(db_target, indexes(db_target)[1].replace("pending'", "resolved'"))
    for reading in (False, True):
        with pytest.raises(MendariError, match=f"changed.*{AGENT}"):
            AuditStore(db_target, read_only=reading).close()
    with pytest.raises(MendariError, match=f"changed.*{AGENT}"):
        migrate_database(db_target, check=True)
    execute(
        db_target,
        f"DROP INDEX {AGENT}",
        indexes(db_target)[1],
        "UPDATE settings SET value='2' WHERE name='layout'",
    )
    with pytest.raises(MendariError, match="unknown"):
        AuditStore(db_target).close()


def test_a_separate_serving_schema_cannot_inherit_the_direct_targets_indexes() -> None:
    """A `/5` direct schema at revision 1 and a serving one at revision 0: the serving schema does
    not hold what the direct one does, whichever is which."""
    with postgres_target() as direct, postgres_target() as served:
        AuditStore(direct).close()
        AuditStore(served).close()
        five(direct, 1)
        five(served, 0)
        with pytest.raises(MendariError, match="layout"):
            AuditStore(served, migrate_url=direct).close()
        with pytest.raises(MendariError, match="layout"):
            AuditStore(direct, migrate_url=served).close()
        with AuditStore(direct + "&application_name=queue_trial", migrate_url=direct) as same:
            assert same._db.layout_revision == 1 and same.verify()["ok"]
        execute(direct, f"DROP INDEX {AGENT}")
        with pytest.raises(MendariError, match=f"missing.*{AGENT}"):
            AuditStore(direct, migrate_url=served).close()


@pytest.mark.parametrize("fault", ["missing", "modified", "inconsistent", "addition"])
def test_an_incomplete_distribution_refuses_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from mendari.core import layout

    target = str(tmp_path / "existing.db")
    AuditStore(target).close()
    before = contents(target)
    if fault == "modified":
        (tmp_path / "layouts.json").write_bytes(b"{}")
    elif fault in ("inconsistent", "addition"):
        # A distribution rebuilt with a damaged historical delta but an intact file hash.
        data = json.loads(layout.files("mendari.core").joinpath("layouts.json").read_bytes())
        if fault == "inconsistent":
            del data["mendari-engine/1"]["sqlite"]["definitions"]["table decisions"]
        else:
            successor = data["mendari-engine/5"]["additions"][0]["sqlite"]
            del successor["definitions"][f"index decisions.{AGENT}"]
        damaged = json.dumps(data).encode()
        (tmp_path / "layouts.json").write_bytes(damaged)
        monkeypatch.setattr(layout, "_FILE_SHA256", hashlib.sha256(damaged).hexdigest())
    monkeypatch.setattr(layout, "files", lambda _: tmp_path)
    layout.manifests.cache_clear()
    with pytest.raises(MendariError, match="installed database layout"):
        AuditStore(target).close()
    assert contents(target) == before


def test_catalog_limits_and_ambiguous_identifiers_fail_closed() -> None:
    from mendari.core.layout_catalog import LIMIT, census

    entry = {"kind": "table", "owner": "e6_canary", "name": "e6_canary", "definition": ""}
    with pytest.raises(MendariError, match="too many objects"):
        census("sqlite", [entry] * (LIMIT + 1))
    with pytest.raises(MendariError, match="duplicate") as error:
        census("sqlite", [entry, entry])
    assert "e6_canary" not in str(error.value)


# PostgreSQL 18 records each NOT NULL column as a constraint of its own (contype 'n'), which
# 0.5.1's census counted: a fresh store overflowed `LIMIT` and production, on Neon's
# PostgreSQL 18, refused to start. CI runs these on the hosted deployment's server too (the
# job `postgres-hosted`, tests/baselines/postgres.json's `hosted`).
NOT_NULL_CATALOGED = 180000


def _census(target: str) -> dict[str, str]:
    import psycopg
    from psycopg.rows import dict_row

    from mendari.core.layout_catalog import POSTGRES_CATALOG, census

    with psycopg.connect(target, row_factory=dict_row) as connection:
        return census("postgres", connection.execute(POSTGRES_CATALOG).fetchall())


def _one(target: str, query: str) -> Any:
    import psycopg

    with psycopg.connect(target) as connection:
        row = connection.execute(query).fetchone()
    assert row is not None
    return row[0]


def _nullable(target: str) -> str:
    """The first column of `decisions` the layout leaves nullable."""
    return str(
        _one(
            target,
            "SELECT column_name FROM information_schema.columns WHERE table_schema ="
            " current_schema() AND table_name = 'decisions' AND is_nullable = 'YES'"
            " ORDER BY ordinal_position LIMIT 1",
        )
    )


def _cataloging_not_null(target: str) -> None:
    version = int(_one(target, "SHOW server_version_num"))
    if version < NOT_NULL_CATALOGED:
        pytest.skip(f"server_version_num {version}: NOT NULL is cataloged as a constraint from 18")


def test_a_server_that_catalogs_not_null_censuses_both_stores_as_installed() -> None:
    """Both stores in one schema, as the hosted deployment runs them: the census is exactly the
    installed manifests, the server's own NOT NULL constraints never among it, and both reopen."""
    from mendari.core import layout
    from mendari.hub.registry import REGISTRY_SCHEMA

    with postgres_target() as target:
        _cataloging_not_null(target)
        AuditStore(target, migrate=True).close()
        RegistryStore(target).close()
        not_null = _one(
            target,
            "SELECT count(*) FROM pg_catalog.pg_constraint WHERE contype = 'n' AND connamespace"
            " = quote_ident(current_schema())::regnamespace",
        )
        assert int(not_null) > 0  # what 0.5.1 counted
        known = layout.manifests()
        expected = {
            **known["postgres", ENGINE_SCHEMA.mark, 0].objects,
            **known["postgres", REGISTRY_SCHEMA.mark, 0].objects,
        }
        assert _census(target) == expected
        for reading in (False, True):
            with AuditStore(target, read_only=reading) as store:
                assert store._db.layout_revision == 0 and store.verify()["ok"]
            with RegistryStore(target, read_only=reading) as peer:
                assert peer._db.layout_revision == 0 and peer.verify()["ok"]


def test_a_not_valid_not_null_constraint_is_an_unknown_object() -> None:
    """PostgreSQL 18 lets a NOT NULL constraint be added NOT VALID, which `attnotnull` cannot tell
    from a validated one: the census keeps it, so recognition fails closed."""
    with postgres_target() as target:
        _cataloging_not_null(target)
        AuditStore(target, migrate=True).close()
        column = _nullable(target)
        execute(
            target, f'ALTER TABLE decisions ADD CONSTRAINT nn_probe NOT NULL "{column}" NOT VALID'
        )
        assert "constraint decisions.nn_probe" in _census(target)
        for reading in (False, True):
            with pytest.raises(LayoutError, match="unexpected objects"):
                AuditStore(target, read_only=reading).close()


def test_a_not_null_made_not_valid_again_is_an_unknown_object() -> None:
    """A column the layout holds NOT NULL, its constraint dropped and added again NOT VALID: the
    table's fingerprint is the same (`attnotnull` stays set), so only the kept constraint shows
    the change, and recognition fails closed."""
    with postgres_target() as target:
        _cataloging_not_null(target)
        AuditStore(target, migrate=True).close()
        import psycopg

        with psycopg.connect(target, autocommit=True) as connection:
            found = connection.execute(
                "SELECT k.conname, a.attname FROM pg_catalog.pg_constraint k "
                "JOIN pg_catalog.pg_attribute a ON a.attrelid = k.conrelid "
                "AND a.attnum = k.conkey[1] WHERE k.contype = 'n' "
                "AND k.conrelid = 'decisions'::regclass AND NOT EXISTS (SELECT 1 FROM "
                "pg_catalog.pg_constraint p WHERE p.conrelid = k.conrelid AND p.contype = 'p' "
                "AND a.attnum = ANY(p.conkey)) ORDER BY a.attnum LIMIT 1"
            ).fetchone()
        assert found is not None
        name, column = found
        before = _census(target)
        execute(
            target,
            f'ALTER TABLE decisions DROP CONSTRAINT "{name}"',
            f'ALTER TABLE decisions ADD CONSTRAINT "{name}" NOT NULL "{column}" NOT VALID',
        )
        after = _census(target)
        assert after["table decisions"] == before["table decisions"]
        assert f"constraint decisions.{name}" in after
        for reading in (False, True):
            with pytest.raises(LayoutError, match="unexpected objects"):
                AuditStore(target, read_only=reading).close()


def test_a_validated_not_null_still_changes_the_table() -> None:
    """Only a validated NOT NULL constraint leaves the census, and the table's fingerprint holds
    it: setting one on a column the layout leaves nullable is a changed table on every server."""
    with postgres_target() as target:
        AuditStore(target, migrate=True).close()
        execute(target, f'ALTER TABLE decisions ALTER COLUMN "{_nullable(target)}" SET NOT NULL')
        for reading in (False, True):
            with pytest.raises(LayoutError, match="changed table decisions"):
                AuditStore(target, read_only=reading).close()
