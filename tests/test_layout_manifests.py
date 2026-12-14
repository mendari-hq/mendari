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
from mendari.core.migration import migrate_database
from mendari.errors import MendariError
from mendari.hub.registry import RegistryStore
from tests.conftest import postgres_target
from tests.support.queue_layout import AGENT, MARKER, OWNER, indexes, prepare
from tests.support.released import catalog, contents, execute, postgres


def test_the_installed_manifests_are_immutable_and_exhaustive() -> None:
    from mendari.core import layout

    known: Any = layout.manifests()
    assert set(known) == {
        (backend, f"mendari-{store}/{writer}", 0)
        for backend in ("sqlite", "postgres")
        for store, marks in [("engine", range(1, 6)), ("registry", range(1, 5))]
        for writer in marks
    } | {(backend, ENGINE_SCHEMA.mark, 1) for backend in ("sqlite", "postgres")}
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
    prepare(db_target)
    after = preflight.inspect_database(db_target, expected=expected)
    assert after.fields(expected_plan=initial["plan_sha256"])["blockers"] == ["stale_plan"]
    assert after.fields()["ready"] and not after.fields()["drain_required"]
    if first == "engine":
        RegistryStore(db_target).close()  # first creation beside an expanded, verified peer
    expected = preflight.SETS["both"]
    before = catalog(db_target), contents(db_target)
    report = preflight.inspect_database(db_target, expected=expected)
    assert report.fields()["ready"]
    assert not report.fields()["activation_allowed"]
    engine, registry = report.fields()["stores"]
    for obj in (engine, registry):
        assert obj["action"] == "keep" and not obj["drain_required"]
        assert obj["observed"] == obj["target"]
    assert engine["target"]["layout"] == 1 and registry["target"]["layout"] == 0
    plan = report.paired(
        deployment_id="synthetic-site",
        predecessor="sha256:" + "a" * 64,
        candidate="sha256:" + "b" * 64,
    )
    assert all(store.before == store.after for store in plan.stores)
    assert engine["target"]["digest"] == layout.manifests()[backend, ENGINE_SCHEMA.mark, 1].digest
    for reading in (False, True):
        with AuditStore(db_target, read_only=reading, migrate=not reading) as store:
            assert store._db.layout_revision == 1
            assert store.verify()["ok"] and store.migrated is None
        with RegistryStore(db_target, read_only=reading) as peer:
            assert peer._db.layout_revision == 0
            assert peer.verify()["ok"]
    states = migrate_database(db_target, check=True)
    assert states[0].layout == 1 and not states[0].due
    assert not any(s.migrated for s in migrate_database(db_target))
    assert (catalog(db_target), contents(db_target)) == before


def test_neither_indexes_nor_a_layout_marker_can_authorize_a_partial_catalog(
    db_target: str,
) -> None:
    AuditStore(db_target).close()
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
    with postgres_target() as direct, postgres_target() as served:
        AuditStore(direct).close()
        AuditStore(served).close()
        prepare(direct)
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
