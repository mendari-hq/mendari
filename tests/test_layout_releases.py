# SPDX-License-Identifier: Apache-2.0
"""Read the catalogs left by the published migration commands as well as fresh installs."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from mendari import AuditStore
from mendari.core import layout
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.migration import migrate_database
from mendari.errors import MendariError
from mendari.hub.registry import RegistryStore
from tests.conftest import TRIAGE_DIR, message
from tests.support.log_tables import direct
from tests.support.older import RELEASES, install, older_command, older_engine
from tests.support.released import catalog, contents, execute, postgres
from tests.test_layout_manifests import INERT

pytestmark = pytest.mark.older


def test_recognize_the_actual_sequence_of_published_upgrades(
    db_target: str, tmp_path: Path
) -> None:
    """Migrate one two-store database forward using the wheels, checking *before* each step.
    The bridge only changes the registry after the final released engine migration."""
    steps = [
        ("0.1.2", 1, 1),
        ("0.2.1", 2, 2),
        ("0.3.0", 3, 2),
        ("0.4.0", 4, 3),
        ("0.5.0", 5, 3),
    ]
    for version, engine, registry in steps:
        wheel = install(RELEASES[version])
        path = wheel.folder / wheel.release.wheel
        assert hashlib.sha256(path.read_bytes()).hexdigest() == wheel.release.sha256
        if engine == 1:
            with older_engine(wheel, tmp_path / version) as old:
                assert old.step("open", target=db_target).ok
                assert old.step("registry_open", target=db_target).ok
                assert old.step("registry_create", name="mendari-test").ok
        else:
            run = older_command(wheel, tmp_path / version, "migrate", "--db", db_target)
            assert run.returncode == 0, run.stderr
        if version == "0.5.0":
            with older_engine(wheel, tmp_path / version) as old:
                assert old.step("registry_open", target=db_target).ok
                published = old.step("registry_publish", path=str(TRIAGE_DIR), recall=True)
                assert published.ok and published.result["ok"]
        before = contents(db_target)
        states = migrate_database(db_target, check=True)
        assert [(s.found, s.layout) for s in states] == [(engine, 0), (registry, 0)]
        with (
            AuditStore(db_target, read_only=True) as audit,
            RegistryStore(db_target, read_only=True) as hub,
        ):
            assert audit.verify()["ok"] and hub.verify()["ok"]
        assert contents(db_target) == before
    with direct(db_target) as db:
        prior = db.all("SELECT * FROM hub_events ORDER BY seq")
    assert [s.migrated for s in migrate_database(db_target)] == [False, True]
    with direct(db_target) as db:
        assert db.all("SELECT leaf, seq FROM hub_log_leaves") == [(0, prior[-1][0])]
        assert db.all("SELECT * FROM hub_events ORDER BY seq")[: len(prior)] == prior
        assert db.all(
            "SELECT event, writer FROM hub_events WHERE seq > ? ORDER BY seq", (prior[-1][0],)
        ) == [("agent.published", 4), ("agent.yanked", 4)]
    after = contents(db_target)
    assert not any(s.migrated for s in migrate_database(db_target))
    assert contents(db_target) == after


@pytest.mark.parametrize("broken", [False, True], ids=["inert", "required"])
def test_the_same_released_insert_proves_the_inert_index_and_rejects_a_required_column(
    db_target: str, tmp_path: Path, broken: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real writer sees each template on a cold open, with its trigger unchanged."""
    wheel = install(RELEASES["0.5.0"])
    with older_engine(wheel, tmp_path / "template") as making:
        assert making.step("open", target=db_target).ok
    execute(
        db_target,
        "CREATE INDEX e6_inert ON decisions (held_from)",
        "INSERT INTO settings (name, value) VALUES ('layout', '1')",
    )
    if broken:
        execute(db_target, "ALTER TABLE decisions ADD COLUMN e6_required TEXT NOT NULL")
    before = catalog(db_target)
    with older_engine(wheel, tmp_path / "writer") as old:
        opened = old.step("open", target=db_target)
        assert opened.ok, opened.error
        wrote = old.step("decide", input=message("Synthetic refill request."))
    assert catalog(db_target) == before
    key = ("postgres" if postgres(db_target) else "sqlite", ENGINE_SCHEMA.mark)
    known = layout.manifests()
    example = known[(*key, 0)].extended({"index decisions.e6_inert": INERT[key[0]]})
    monkeypatch.setattr(layout, "manifests", lambda: {**known, (*key, 1): example})
    if broken:
        expected = "NotNullViolation" if postgres(db_target) else "IntegrityError"
        assert not wrote.ok and wrote.error_type == expected and "e6_required" in wrote.error
        with direct(db_target) as db:
            assert db.all("SELECT COUNT(*) FROM audit_events") == [(0,)]
            assert db.all("SELECT COUNT(*) FROM decisions") == [(0,)]
        with pytest.raises(MendariError, match=r"changed.*decisions"):
            migrate_database(db_target, check=True)
    else:
        assert wrote.ok, wrote.error
        with AuditStore(db_target, read_only=True) as store:
            assert store.verify()["ok"] and store.get(wrote.result["id"]) is not None
        assert migrate_database(db_target, check=True)[0].layout == 1
