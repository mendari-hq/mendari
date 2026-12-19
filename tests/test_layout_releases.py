# SPDX-License-Identifier: Apache-2.0
"""The catalog the latest published release makes, read by this tree, and this tree's read by it."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from mendari import AuditStore, Decision, load_agent
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.migration import migrate_database
from mendari.errors import MendariError
from mendari.hub.registry import REGISTRY_SCHEMA, RegistryStore
from tests.conftest import DEMO_AGENT_DIR, TRIAGE_DIR, message
from tests.support import stored_contracts
from tests.support.log_tables import direct
from tests.support.older import LATEST, install, older_command, older_engine
from tests.support.queue_layout import five
from tests.support.released import catalog, contents, execute, mark_of
from tests.test_retry_predecessor import back_up, fresh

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


@pytest.mark.parametrize("broken", [False, True], ids=["as-made", "required"])
def test_the_released_writer_takes_this_trees_catalog_and_refuses_a_required_column(
    db_target: str, tmp_path: Path, broken: bool
) -> None:
    """The store this tree makes, opened cold by the release, which writes to it and changes none
    of it. `/6` has one layout, so there is no second one to take: a column nobody knows is
    refused at the open, by the release and by this tree, before anything is inserted."""
    wheel = install(LATEST)
    with AuditStore(db_target) as made:
        assert made._db.layout_revision == 0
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
        state = migrate_database(db_target, check=True)[0]
        assert (state.layout, state.due) == (0, False)


@pytest.mark.parametrize("revision", [0, 1])
@pytest.mark.parametrize("path", ["sqlite", "postgres"])
def test_the_release_and_this_tree_migrate_a_store_of_mark_5_alike(
    tmp_path: Path, path: str, revision: int
) -> None:
    """A store at `/5`, at either of its layouts, as a site not converted yet holds it, with a
    decision in it. The release's `mendari migrate` and this tree's, each on its own copy, leave
    the same catalog and the same rows, and change nothing but the mark and the layout. The
    release then writes to what this tree migrated, and this tree to both."""
    wheel = install(LATEST)
    for name in ("ours", "theirs"):
        (tmp_path / name).mkdir()
    with (
        fresh(path, tmp_path / "ours") as made,
        fresh(path, tmp_path / "theirs") as copy,
    ):
        ours, theirs = made.target, copy.target
        agent = load_agent(DEMO_AGENT_DIR)
        # The record as a release before `/6` kept it, with no replay member.
        with AuditStore(ours) as store, stored_contracts.earlier_records():
            kept = Decision(agent, store=store)(message("Synthetic refill request.")).id
        five(ours, revision)
        with AuditStore(ours, read_only=True) as store:
            assert store._db.layout_revision == revision
        back_up(made, copy, tmp_path / "trial.dump")
        before = catalog(ours), contents(ours)
        assert (catalog(theirs), contents(theirs)) == before
        ran = older_command(wheel, tmp_path / "migrate", "migrate", "--db", theirs)
        assert ran.returncode == 0, ran.stderr
        assert migrate_database(ours)[0].migrated
        after = catalog(ours), contents(ours)
        assert (catalog(theirs), contents(theirs)) == after
        assert mark_of(theirs, "engine") == mark_of(ours, "engine") == LATEST.mark
        changed = {name for name, rows in after[1].items() if rows != before[1][name]}
        assert changed == {"settings"}
        with older_engine(wheel, tmp_path / "writer") as old:
            assert old.step("open", target=ours).ok
            wrote = old.step("decide", input=message("Synthetic refill request."))
            assert wrote.ok, wrote.error
        for target in (ours, theirs):
            with AuditStore(target) as store:
                Decision(agent, store=store)(message("Synthetic billing question."))
                assert store.verify()["ok"] and store.get(kept) is not None
