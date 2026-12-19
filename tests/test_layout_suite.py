# SPDX-License-Identifier: Apache-2.0
"""Candidate layout evidence is complete, comparable and separate from tag evidence."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts import check_layout_suite as matrix
from scripts import previous_suite as collector

from tests import test_previous_suite as sample

SHA = "1" * 40


def test_a_mounted_copy_must_report_both_stores_from_every_expected_worker() -> None:
    names = matrix.MOUNTED_COMMANDS
    assert sorted(names.values()) == [2, 6] and names.keys() <= matrix.layout_hook.declared().keys()
    evidence: dict[str, Any] = {
        "nodes": {
            node: {
                "outcome": "passed",
                "children": count,
                "observed_children": count,
                "prepared": count,
                "opens": {"sqlite engine template": count, "sqlite registry template": count},
            }
            for node, count in names.items()
        }
    }
    matrix.check_mounted_workers(evidence)
    for node in names:
        for change in (
            {"outcome": "skipped"},
            {"children": 1, "observed_children": 1},
            {"observed_children": 1},
            {"prepared": 0},
            {"opens": {"sqlite engine template": 10}},
        ):
            broken = deepcopy(evidence)
            broken["nodes"][node].update(change)
            with pytest.raises(ValueError, match="mounted"):
                matrix.check_mounted_workers(broken)


def test_a_child_launch_without_the_prepared_file_and_reopen_is_not_layout_coverage() -> None:
    names = matrix.SHARED_COMMANDS
    assert len(names) == 4 and set(names) <= set(matrix.layout_hook.declared())
    good = {
        "children": 1,
        "prepared": 1,
        "outcome": "passed",
        "opens": {"sqlite engine template": 2},
    }
    evidence = {"nodes": {name: dict(good) for name in names}}
    matrix.check_command_stores(evidence)
    changes: list[dict[str, Any]] = [
        {"children": 0},
        {"prepared": 0},
        {"outcome": "skipped"},
        {"opens": {"sqlite engine template": 1}},
        {"opens": {"sqlite registry template": 2}},
    ]
    for name in names:
        for change in changes:
            broken = deepcopy(evidence)
            broken["nodes"][name].update(change)
            with pytest.raises(ValueError, match="command"):
                matrix.check_command_stores(broken)


def test_the_summary_reconciles_real_phases_and_rejects_failed_exits() -> None:
    reference = sample.session(collect=True)
    run = sample.on_the_template()
    run["warnings"] = []
    result = matrix.summarize(reference, run, 0, sample.LAYOUT)
    assert result["passed"] == result["skipped"] == 1
    assert result["layout"]["prepared"] == result["layout"]["opens"] == 2
    assert sample.FIRST not in json.dumps(result)
    invalid: list[dict[str, Any]] = [
        {"controller_returncode": -9},
        {"warnings": [sample.WARNING]},
        {"layout": {}},
    ]
    for bad in invalid:
        with pytest.raises(ValueError):
            matrix.summarize(reference, {**run, **bad}, 0, sample.LAYOUT)
    with pytest.raises(ValueError):
        matrix.summarize(reference, run, 0, None)
    run["layout"]["nodes"][sample.FIRST]["opens"] = {}
    with pytest.raises(ValueError):
        matrix.summarize(reference, run, 0, sample.LAYOUT)


def summaries() -> dict[str, dict[str, Any]]:
    entries = {}
    for backend in ("sqlite", "postgres"):
        for mode in ("ordinary", "0"):
            run = sample.session() if mode == "ordinary" else sample.on_the_template()
            run["warnings"] = []
            layout = None if mode == "ordinary" else sample.LAYOUT
            row = matrix.summarize(sample.session(collect=True), run, 0, layout)
            if layout:
                row["layout"]["template_sha256"] = "a" * 64
            entries[f"{backend}-{mode}"] = {
                **row,
                "commit": SHA,
                "backend": backend,
                "mode": mode,
            }
    return entries


def test_postgres_requires_a_passing_pooled_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    reference, run = sample.session(collect=True), sample.session()
    for observed in (reference, run):
        observed["source"]["postgres_configured"] = True
        observed["warnings"] = []
    for absent_or_skipped in (sample.OTHER, sample.SECOND):
        monkeypatch.setattr(matrix, "POOLER_CASE", absent_or_skipped)
        with pytest.raises(ValueError, match="pooled migration"):
            matrix.summarize(reference, run, 0, None)
    monkeypatch.setattr(matrix, "POOLER_CASE", sample.FIRST)
    assert matrix.summarize(reference, run, 0, None)["passed"] == 1


def test_each_backend_compares_every_outcome_including_why_a_test_skipped(tmp_path: Path) -> None:
    reports = summaries()
    for key, report in reports.items():
        if key.startswith("postgres-"):
            report["results_sha256"] = "c" * 64
        (tmp_path / f"{key}.json").write_text(json.dumps(report))
    matrix.compare(tmp_path, SHA)
    for key in reports:
        path = tmp_path / f"{key}.json"
        path.unlink()
        with pytest.raises(ValueError):
            matrix.compare(tmp_path, SHA)
        path.write_text(json.dumps(reports[key]))
    with pytest.raises(ValueError):
        matrix.compare(tmp_path, "2" * 40)
    path = tmp_path / "postgres-0.json"
    for field, value in [
        ("backend", "sqlite"),
        ("mode", "ordinary"),
        ("selected", 0),
        ("skipped", False),
        ("results_sha256", "d" * 64),
        ("collection_sha256", "e" * 64),
        ("source_sha256", "f" * 64),
        ("layout", None),
    ]:
        path.write_text(json.dumps({**reports["postgres-0"], field: value}))
        with pytest.raises(ValueError):
            matrix.compare(tmp_path, SHA)
    # One layout run per backend (`/6` has only revision 0): nothing of two runs on two layouts of
    # one database is left to compare, and each digest must still be one.
    for field, value in [
        ("template_sha256", "z" * 64),
        ("assignments_sha256", None),
        ("declarations_sha256", "a" * 63),
        ("prepared", 0),
        ("opens", True),
    ]:
        bad = deepcopy(reports["postgres-0"])
        bad["layout"][field] = value
        path.write_text(json.dumps(bad))
        with pytest.raises(ValueError):
            matrix.compare(tmp_path, SHA)


def test_the_candidate_uses_only_disposable_databases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    direct = "postgresql://postgres:test@127.0.0.1:5432/mendari_test"
    pool = direct.replace(":5432/", ":6432/")
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", direct)
    monkeypatch.setenv("MENDARI_TEST_POOLER_URL", pool)
    clean = collector.environment(matrix.ROOT, tmp_path, postgres=True)
    assert "MENDARI_TEST_POOLER_URL" not in clean and "MENDARI_LOCK_RATCHET" not in clean
    configured = matrix.environment(tmp_path, postgres=True)
    assert configured["MENDARI_TEST_POOLER_URL"] == pool
    assert configured["MENDARI_LOCK_RATCHET"] == "check"
    assert "MENDARI_TEST_DATABASE_URL" not in matrix.environment(tmp_path, postgres=False)
    for value in (
        "",
        direct,
        pool + "?options=unsafe",
        pool.replace("127.0.0.1", "elsewhere.invalid"),
    ):
        monkeypatch.setenv("MENDARI_TEST_POOLER_URL", value)
        with pytest.raises(ValueError):
            matrix.environment(tmp_path, postgres=True)


def test_layout_ci_requires_every_cell_and_uploads_only_the_summary() -> None:
    jobs = yaml.safe_load((matrix.ROOT / ".github/workflows/ci.yml").read_bytes())["jobs"]
    job = jobs["layout-run"]
    assert job["strategy"]["fail-fast"] is False
    # `/6` has only layout revision 0: the queue's two indexes are in it (ADR-0040).
    assert job["strategy"]["matrix"] == {
        "backend": ["sqlite", "postgres"],
        "mode": ["ordinary", "0"],
    }
    assert matrix.MODES == ("ordinary", "0")
    assert job["needs"] == "layout-scope"
    assert "layout-scope.outputs" in job["if"]
    (upload,) = [s for s in job["steps"] if "upload-artifact" in s.get("uses", "")]
    assert upload["with"]["if-no-files-found"] == "error"
    assert upload["with"]["path"].endswith(".json") and "*" not in upload["with"]["path"]
    # Only login may fall back to anonymous pulls. Each database, suite and report
    # step stays mandatory. Never attempt login in the SQLite half of the matrix.
    (reference,) = [
        s
        for s in jobs["round-trips"]["steps"]
        if s.get("uses", "").startswith("docker/login-action@")
    ]
    (login,) = [s for s in job["steps"] if s.get("uses", "").startswith("docker/login-action@")]
    assert login == {**reference, "if": "matrix.backend == 'postgres' && " + reference["if"]}
    assert all(not s.get("continue-on-error") for s in job["steps"] if s is not login)
    existing = {step.get("run") for step in jobs["round-trips"]["steps"]}
    database = [
        step["run"] for step in job["steps"] if step.get("if") == "matrix.backend == 'postgres'"
    ]
    assert len(database) == 2 and all(script in existing for script in database)
    assert job["steps"].index(login) < next(
        i for i, step in enumerate(job["steps"]) if step.get("run") in database
    )
    assert any("pgbouncer:" in script and "pg_isready" in script for script in database)
    assert any("pg_dump" in script for script in database)
    steps = jobs["layout-compare"]["steps"]
    assert "layout-run" in jobs["layout-compare"]["needs"]
    assert any("check_layout_suite.py compare" in step.get("run", "") for step in steps)
    scope = jobs["layout-scope"]
    assert scope["if"] == "github.event_name == 'pull_request'"
    script = "\n".join(step.get("run", "") for step in scope["steps"])
    for path in (
        "src/mendari/__init__.py",
        "tests/support/layout_hook.py",
        "tests/support/layout_cohorts.json",
        "scripts/check_previous_layout.py",
        "tests/test_previous_layout.py",
        "tests/test_layout_releases.py",
    ):
        assert path in script


@pytest.mark.parametrize("mode", ["0"])
@pytest.mark.parametrize("postgres", [False, True])
def test_only_a_real_template_open_proves_backend_coverage(
    mode: str, postgres: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SQLite suite deliberately tries an unreachable registry in test_outstanding."""
    expected = {"sqlite", "postgres"} if postgres else {"sqlite"}
    stores: dict[str, dict[str, str | None]] = {
        f"{store}-{kind}": {"layout": None} for kind in expected for store in ("engine", "registry")
    }
    declared = {"example": ("no-database", "A test without a database.")}
    monkeypatch.setattr(matrix.layout_hook, "declared", lambda: declared)
    evidence: dict[str, Any] = {
        "opens": {
            **{
                f"{kind} {store} template": 2
                for kind in expected
                for store in ("engine", "registry")
            },
            "postgres registry unreached": 1,
        },
        "catalogs": {f"{kind} engine+registry template": {} for kind in expected},
        "declared": json.loads(json.dumps(declared)),
    }
    matrix.check_coverage(evidence, {"stores": stores}, mode, postgres=postgres)
    for kind in expected:
        for store in ("engine", "registry"):
            missing = deepcopy(evidence)
            del missing["opens"][f"{kind} {store} template"]
            missing["opens"][f"{kind} {store} absent"] = 2
            with pytest.raises(ValueError, match="missing template"):
                matrix.check_coverage(missing, {"stores": stores}, mode, postgres=postgres)
            wrong = deepcopy(stores)
            wrong[f"{store}-{kind}"]["layout"] = "2"
            with pytest.raises(ValueError, match="wrong layout"):
                matrix.check_coverage(evidence, {"stores": wrong}, mode, postgres=postgres)
    with pytest.raises(ValueError, match="exception inventory"):
        matrix.check_coverage(
            {**evidence, "declared": {}}, {"stores": stores}, mode, postgres=postgres
        )
    if not postgres:
        for section, extra in [
            ("opens", "postgres registry template"),
            ("opens", "postgres registry unreadable"),
            ("catalogs", "postgres registry other"),
        ]:
            unexpected = deepcopy(evidence)
            unexpected[section][extra] = 1
            with pytest.raises(ValueError, match="unexpected backend"):
                matrix.check_coverage(unexpected, {"stores": stores}, mode, postgres=postgres)
