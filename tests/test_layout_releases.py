# SPDX-License-Identifier: Apache-2.0
"""The catalog the latest published release makes, read by this tree, and this tree's read by it."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from mendari import AuditStore
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.migration import migrate_database
from mendari.errors import MendariError
from mendari.hub.registry import REGISTRY_SCHEMA, RegistryStore
from tests.conftest import TRIAGE_DIR, message
from tests.support.log_tables import direct
from tests.support.older import LATEST, install, older_command, older_engine
from tests.support.queue_layout import AGENT, OWNER, prepare
from tests.support.released import catalog, contents, execute

pytestmark = pytest.mark.older


def test_the_release_made_the_layout_this_tree_migrates(db_target: str, tmp_path: Path) -> None:
    """A database of both stores, made by the release's wheel and served by it: this tree names
    its layout and finds the engine due for this mark and the registry current, and the check
    changes nothing. Read only, both chains verify. The named step migrates the engine alone,
    and the release's own `mendari migrate`, run on it afterwards, refuses the newer mark and
    changes nothing."""
    wheel = install(LATEST)
    path = wheel.folder / wheel.release.wheel
    assert hashlib.sha256(path.read_bytes()).hexdigest() == wheel.release.sha256
    with older_engine(wheel, tmp_path / "made") as old:
        assert old.step("open", target=db_target).ok
        assert old.step("registry_open", target=db_target).ok
        assert old.step("registry_create", name="mendari-test").ok
        published = old.step("registry_publish", path=str(TRIAGE_DIR), recall=True)
        assert published.ok and published.result["ok"]
    before = catalog(db_target), contents(db_target)
    states = migrate_database(db_target, check=True)
    assert [(s.name, s.found, s.layout, s.due) for s in states] == [
        ("mendari-engine", ENGINE_SCHEMA.version - 1, 0, True),
        ("mendari-registry", REGISTRY_SCHEMA.version, 0, False),
    ]
    assert (catalog(db_target), contents(db_target)) == before
    with (
        AuditStore(db_target, read_only=True) as audit,
        RegistryStore(db_target, read_only=True) as hub,
    ):
        assert audit.verify()["ok"] and hub.verify()["ok"]
    assert (catalog(db_target), contents(db_target)) == before
    assert [s.migrated for s in migrate_database(db_target)] == [True, False]
    after = catalog(db_target), contents(db_target)
    assert [(s.found, s.layout, s.due) for s in migrate_database(db_target, check=True)] == [
        (ENGINE_SCHEMA.version, 0, False),
        (REGISTRY_SCHEMA.version, 0, False),
    ]
    with (
        AuditStore(db_target, read_only=True) as audit,
        RegistryStore(db_target, read_only=True) as hub,
    ):
        assert audit.verify()["ok"] and hub.verify()["ok"]
    ran = older_command(wheel, tmp_path / "again", "migrate", "--db", db_target)
    assert ran.returncode != 0
    assert f"/{ENGINE_SCHEMA.version}" in ran.stderr + ran.stdout, ran.stderr
    assert (catalog(db_target), contents(db_target)) == after


@pytest.mark.parametrize("broken", [False, True], ids=["inert", "required"])
def test_the_released_writer_takes_the_inert_index_and_refuses_a_required_column(
    db_target: str, tmp_path: Path, broken: bool
) -> None:
    """The real writer sees each template on a cold open, with its trigger unchanged. It checks
    the layout, so the broken one is refused there, before anything is inserted."""
    wheel = install(LATEST)
    with older_engine(wheel, tmp_path / "template") as making:
        assert making.step("open", target=db_target).ok
    prepare(db_target)
    if broken:
        execute(db_target, "ALTER TABLE decisions ADD COLUMN e6_required TEXT NOT NULL")
    before = catalog(db_target)
    with older_engine(wheel, tmp_path / "writer") as old:
        opened = old.step("open", target=db_target)
        assert opened.ok is not broken, opened
        wrote = old.step("decide", input=message("Synthetic refill request."))
    assert catalog(db_target) == before
    if broken:
        assert opened.error_type == "LayoutError" and "decisions" in opened.error, opened
        assert not wrote.ok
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


def test_the_published_wheel_writes_on_both_sides_of_a_queue_layout_return(
    db_target: str, tmp_path: Path
) -> None:
    """Reverse the two test indexes on a populated, isolated database shared by both stores.
    The first reversal stops part way. A new process verifies and extends both chains after
    the complete return. This changes a layout within a mark, never the writer mark itself.
    """
    wheel = install(LATEST)
    decisions = []

    def write(stage: str) -> None:
        with older_engine(wheel, tmp_path / stage) as old:
            assert old.step("open", target=db_target).ok
            registry = old.step("registry_open", target=db_target)
            assert registry.ok and registry.result["ok"]
            assert old.step("registry_create", name=f"synthetic-{stage}").ok
            wrote = old.step("decide", input=message("Synthetic refill request."))
            assert wrote.ok, wrote.error
            assert wrote.result["id"] not in decisions
            decisions.append(wrote.result["id"])
            verified = old.step("verify")
            assert verified.ok and verified.result["ok"]
        with (
            AuditStore(db_target, read_only=True) as engine,
            RegistryStore(db_target, read_only=True) as hub,
        ):
            assert engine.verify()["ok"] and hub.verify()["ok"]
            assert all(engine.get(identifier) is not None for identifier in decisions)

    write("original")
    original, before = catalog(db_target), contents(db_target)
    prepare(db_target)
    marker = repr(("layout", "1"))
    before["settings"] = sorted([*before["settings"], marker])
    assert contents(db_target) == before
    write("expanded")
    expanded = catalog(db_target), contents(db_target)
    assert expanded[0] != original
    for name in ("audit_events", "hub_events"):
        assert len(expanded[1][name]) > len(before[name])
        assert set(before[name]) <= set(expanded[1][name])

    # An interruption before commit leaves the complete expanded catalog in place.
    execute(db_target, "BEGIN", f"DROP INDEX {OWNER}", "ROLLBACK")
    assert (catalog(db_target), contents(db_target)) == expanded
    execute(
        db_target,
        "BEGIN",
        f"DROP INDEX {OWNER}",
        f"DROP INDEX {AGENT}",
        "DELETE FROM settings WHERE name = 'layout' AND value = '1'",
        "COMMIT",
    )
    kept = expanded[1]
    kept["settings"].remove(marker)
    assert catalog(db_target) == original and contents(db_target) == kept
    write("returned")
    returned = contents(db_target)
    assert catalog(db_target) == original
    for name in ("audit_events", "hub_events"):
        assert len(returned[name]) > len(kept[name])
        assert set(kept[name]) <= set(returned[name])
