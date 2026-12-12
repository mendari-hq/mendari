# SPDX-License-Identifier: Apache-2.0
"""Only a compiled, explicit reader may tolerate an exact additive layout."""

from __future__ import annotations

import hashlib
import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.migration import migrate_database
from mendari.errors import MendariError
from tests.support.released import catalog, contents, execute, postgres


def test_the_installed_manifests_are_immutable_and_exhaustive() -> None:
    from mendari.core import layout

    known: Any = layout.manifests()
    assert set(known) == {
        (backend, f"mendari-{store}/{writer}", 0)
        for backend in ("sqlite", "postgres")
        for store, marks in [("engine", range(1, 6)), ("registry", range(1, 5))]
        for writer in marks
    }
    for key, manifest in known.items():
        assert len(manifest.digest) == 64 and manifest.predecessor is None
        with pytest.raises(FrozenInstanceError):
            manifest.revision = 1
        with pytest.raises(TypeError):
            manifest.objects["table decisions"] = ""
        with pytest.raises(TypeError):
            known[key] = None


def test_an_inert_addition_needs_the_exact_marker_and_a_reader_that_knows_it(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extra index and marker exist only in this disposable store. Exercise the full open."""
    from mendari.core import layout

    backend = "postgres" if postgres(db_target) else "sqlite"
    AuditStore(db_target).close()
    add = "CREATE INDEX e6_inert ON decisions (held_from)"
    execute(db_target, add)
    with pytest.raises(MendariError, match=r"unexpected"):
        AuditStore(db_target).close()
    execute(db_target, "INSERT INTO settings (name, value) VALUES ('layout', '1')")
    with pytest.raises(MendariError, match=r"layout"):
        AuditStore(db_target).close()

    # Supply only a reviewed test manifest. The installed module has no such revision.
    known = layout.manifests()
    key = backend, ENGINE_SCHEMA.mark
    original = known[(*key, 0)]
    expanded = original.extended({"index decisions.e6_inert": INERT[backend]})
    assert expanded.predecessor == 0 and expanded.revision == 1
    assert expanded.digest != original.digest
    with pytest.raises(ValueError):
        original.extended({"table decisions": INERT[backend]})
    monkeypatch.setattr(
        layout, "manifests", lambda: MappingProxyType({**known, (*key, 1): expanded})
    )
    before = catalog(db_target), contents(db_target)
    for reading in (False, True):
        with AuditStore(db_target, read_only=reading) as store:
            assert store.verify()["ok"] and store.migrated is None
    states = migrate_database(db_target, check=True)
    assert states[0].layout == 1 and not states[0].due
    assert not any(s.migrated for s in migrate_database(db_target))
    assert (catalog(db_target), contents(db_target)) == before

    # No marker, no inference from an addition. No matching definition, no trust in a marker.
    execute(db_target, "DELETE FROM settings WHERE name='layout'")
    with pytest.raises(MendariError, match=r"unexpected"):
        AuditStore(db_target).close()
    execute(
        db_target,
        "INSERT INTO settings (name, value) VALUES ('layout', '1')",
        "DROP INDEX e6_inert",
    )
    with pytest.raises(MendariError, match=r"missing.*e6_inert"):
        AuditStore(db_target, migrate=True).close()
    execute(db_target, "CREATE UNIQUE INDEX e6_inert ON decisions (held_from)")
    with pytest.raises(MendariError, match=r"changed.*e6_inert"):
        migrate_database(db_target, check=True)


# Independent fingerprints of CREATE INDEX e6_inert ON decisions (held_from).
INERT = {
    "sqlite": "9f19e0a59d03772150c6207614c6a5e17449f09c011426d650afc3b2e5a5260d",
    "postgres": "5cc63a8c3fc7da9937bfa3ecbe34b0b809cc712f6cc6234c45b233b1fe610b36",
}


@pytest.mark.parametrize("fault", ["missing", "modified", "inconsistent"])
def test_an_incomplete_distribution_refuses_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from mendari.core import layout

    target = str(tmp_path / "existing.db")
    AuditStore(target).close()
    before = contents(target)
    if fault == "modified":
        (tmp_path / "layouts.json").write_bytes(b"{}")
    elif fault == "inconsistent":
        # A distribution rebuilt with a damaged historical delta but an intact file hash.
        data = json.loads(layout.files("mendari.core").joinpath("layouts.json").read_bytes())
        del data["mendari-engine/1"]["sqlite"]["definitions"]["table decisions"]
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
