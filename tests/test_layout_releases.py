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
from tests.support.queue_layout import prepare
from tests.support.released import catalog, contents, execute

pytestmark = pytest.mark.older


def test_the_release_made_the_layout_this_tree_recognizes(db_target: str, tmp_path: Path) -> None:
    """A database of both stores, made by the release's wheel and served by it: this tree names its
    layout, finds nothing to migrate and changes nothing, asked and told; and the release's own
    `mendari migrate`, run on it afterwards, finds nothing to do either."""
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
    current = (ENGINE_SCHEMA.version, REGISTRY_SCHEMA.version)
    assert [(s.found, s.layout, s.due) for s in states] == [(mark, 0, False) for mark in current]
    with (
        AuditStore(db_target, read_only=True) as audit,
        RegistryStore(db_target, read_only=True) as hub,
    ):
        assert audit.verify()["ok"] and hub.verify()["ok"]
    assert not any(s.migrated for s in migrate_database(db_target))
    ran = older_command(wheel, tmp_path / "again", "migrate", "--db", db_target)
    assert ran.returncode == 0, ran.stderr
    assert (catalog(db_target), contents(db_target)) == before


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
