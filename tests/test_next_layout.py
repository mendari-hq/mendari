# SPDX-License-Identifier: Apache-2.0
"""An empty test template is inert. A real predecessor test must notice a bad one."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from mendari import AuditStore
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.layout import LayoutError
from mendari.hub.registry import RegistryStore
from tests.support import next_layout


@pytest.mark.parametrize("kind", ["engine", "registry"])
def test_the_template_reaches_a_private_database_with_its_actual_catalog(
    tmp_path: Path, kind: str
) -> None:
    template, target = tmp_path / "template.db", tmp_path / "trial.db"
    (AuditStore if kind == "engine" else RegistryStore)(template).close()
    before = next_layout.census(template, kind)
    assert before["events"] == 0 and before["layout"] is None
    assert before["trigger_sha256"]
    next_layout.seed(template, target, kind, before)
    assert next_layout.census(target, kind) == before
    with closing(sqlite3.connect(target)) as db:
        db.execute("CREATE TABLE sqlitex_addition (n INTEGER)")
    assert next_layout.census(target, kind)["catalog_sha256"] != before["catalog_sha256"]
    assert next_layout.census(template, kind) == before
    with pytest.raises(FileExistsError):
        next_layout.seed(template, target, kind, before)


@pytest.mark.parametrize(
    "change",
    [
        "DROP TRIGGER audit_events_writer",
        "ALTER TABLE decisions ADD COLUMN opaque TEXT DEFAULT 'changed'",
        # A mark past this release's, which nothing knows.
        f"UPDATE settings SET value='{ENGINE_SCHEMA.name}/{ENGINE_SCHEMA.version + 1}' "
        "WHERE name='schema'",
        "INSERT INTO settings(name, value) VALUES('layout','unknown')",
    ],
)
def test_a_changed_template_is_refused_before_the_first_open(tmp_path: Path, change: str) -> None:
    template, target = tmp_path / "template.db", tmp_path / "trial.db"
    AuditStore(template).close()
    before = next_layout.census(template, "engine")
    with closing(sqlite3.connect(template)) as db, db:
        db.execute(change)
    with pytest.raises(ValueError):
        next_layout.seed(template, target, "engine", before)
    assert not target.exists()


def test_the_trial_rejects_missing_skipped_or_unrelated_failures() -> None:
    for results in ([], ["skipped"], ["passed", "passed"], ["failed"], ["error"]):
        with pytest.raises(ValueError):
            next_layout.require_result(results, control=True)
    next_layout.require_result(["insert refused"], control=True)
    next_layout.require_result(["passed"], control=False)
    with pytest.raises(ValueError):
        next_layout.require_result(["insert refused"], control=False)
    next_layout.require_result(["layout refused"], control=True, refused="layout refused")
    with pytest.raises(ValueError):  # a release that checks its layout never reaches the insert
        next_layout.require_result(["insert refused"], control=True, refused="layout refused")


def test_a_refusal_is_known_by_its_exact_error_and_its_place() -> None:
    column = "NOT NULL constraint failed: decisions.e6_required"
    layout = "mendari-engine/5 layout mismatch: changed table decisions (1)."
    assert next_layout.refusal("call", sqlite3.IntegrityError(column)) == "insert refused"
    assert next_layout.refusal("setup", LayoutError(layout)) == "layout refused"
    for when, error in (
        ("setup", sqlite3.IntegrityError(column)),
        ("call", LayoutError(layout)),
        ("setup", LayoutError("mendari-engine/5 layout is unknown or malformed.")),
        ("call", sqlite3.IntegrityError("UNIQUE constraint failed: decisions.id")),
        ("setup", ValueError(layout)),
    ):
        assert next_layout.refusal(when, error) is None
