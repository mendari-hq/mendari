# SPDX-License-Identifier: Apache-2.0
"""Reproducible SQL and ordered results for one disposable, closed queue copy. The trial compares
`/5` at its two layout revisions, as the seed it reads was made: this release reads both without
migrating them."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from mendari import AuditStore
from tests.support import queue_layout_trial as trial
from tests.support.queue_layout import AGENT, INDEXES, OWNER, five, prepare
from tests.support.released import execute
from tests.test_queue_pages import HOT, PRIMARY, add


def test_pages_bind_complete_rows_exact_statements_and_the_executed_plan(tmp_path: Path) -> None:
    path = tmp_path / "sample.db"
    with AuditStore(path) as store:
        add(store, 0, 1024)
    five(str(path), 0)
    for agent, index in ((None, OWNER), (PRIMARY, AGENT)):
        page = trial.Page(HOT, agent, 7, 9)
        with AuditStore(path, read_only=True) as store:
            ids = trial.observe(store, page)["ids_sha256"]
            before = trial.observe(store, page)
            assert before["returned"] == 7
            assert ids != trial.observe(store, replace(page, offset=10))["ids_sha256"]
            assert all(
                "ORDER BY" in step["sql"] or "LIMIT 1" in step["sql"] for step in before["queries"]
            )
        prepare(str(path))
        with AuditStore(path, read_only=True) as store:
            after = trial.observe(store, page)
            trial.compare(before, after, ids)
            (query,) = after["queries"]
            assert query["params"] == [HOT, *([agent] if agent else []), 7, 9]
            assert "review_status = 'pending'" in query["sql"]
            assert any(index in line for line in query["plan"])
            assert "trial/routing" not in query["sql"]
        execute(str(path), "UPDATE decisions SET latency_ms = 7")
        with AuditStore(path, read_only=True) as store:
            changed = trial.observe(store, page)
        assert changed["ids_sha256"] == ids
        with pytest.raises(ValueError, match="page"):
            trial.compare(before, changed, ids)
        with pytest.raises(ValueError, match="witness"):
            trial.compare(before, after, "0" * 64)
        execute(
            str(path),
            f"DROP INDEX {OWNER}",
            f"DROP INDEX {AGENT}",
            "DELETE FROM settings WHERE name='layout'",
            "UPDATE decisions SET latency_ms=2",
        )


def test_only_the_closed_synthetic_image_matches_the_expected_seed(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    source.write_bytes(b"synthetic")
    recipe = {"database_bytes": 9, "database_sha256": trial.digest(b"synthetic")}
    trial.validate(source, recipe)
    for suffix in ("-wal", "-shm", "-journal"):
        extra = tmp_path / (source.name + suffix)
        extra.touch()
        with pytest.raises(ValueError, match="closed"):
            trial.validate(source, recipe)
        extra.unlink()
    for other in (b"changed!!", b"short"):
        source.write_bytes(other)
        with pytest.raises(ValueError, match="seed"):
            trial.validate(source, recipe)
    link = tmp_path / "pointer"
    link.symlink_to(source)
    with pytest.raises(ValueError, match="closed"):
        trial.validate(link, recipe)


def test_saved_pages_identify_the_source_queries_and_complete_ordered_results() -> None:
    file = trial.REFERENCE.with_name("queue-layout-reader.json")
    report = json.loads(file.read_bytes())
    reference = json.loads(trial.REFERENCE.read_bytes())
    assert report["qualifying"] is False and report["seed_source"] == reference["source"]
    assert report["database_sha256"] == reference["database_sha256"]
    assert report["queue_sha256"] == reference["queue_sha256"]
    assert report["index_ddl"] == list(INDEXES)
    before = report["arms"]["original"]
    after = report["arms"]["prepared"]
    cells = {
        f"{org}/{match}"
        for org in ("hot", "small", "empty")
        for match in ("all", "many", "missing")
    }
    assert set(before) == set(after) == cells | {"hot/default", "hot/cap", "hot/deep"}
    assert report["matched_pages"] == len(before)
    for name, page in after.items():
        trial.compare(before[name], page, page["ids_sha256"])
        for field in ("rows_sha256", "ids_sha256"):
            assert len(bytes.fromhex(page[field])) == 32
        (query,) = page["queries"]
        index = AGENT if name.endswith(("/many", "/missing")) else OWNER
        assert f"INDEXED BY {index} " in query["sql"]
        assert any(f"USING INDEX {index} (" in line for line in query["plan"])
        assert not any("TEMP B-TREE" in line for line in query["plan"])
        for step in [query, *before[name]["queries"]]:
            assert step["sql"].startswith("SELECT ")
            assert step["sql"].count("?") == len(step["params"])
    assert after["hot/deep"]["queries"][0]["params"][-2:] == [50, 79950]
    assert after["hot/cap"]["returned"] == 500
