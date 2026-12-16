# SPDX-License-Identifier: Apache-2.0
"""Bridge-owned collection and two small SQLite sessions. Never run the whole suite here."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from scripts import e6_fixture_inventory as cli

from tests.support import e6_fixture_inventory as inventory

AUDIT = "tests/test_audit.py::test_confirming_is_not_an_override[sqlite]"
REGISTRY = "tests/test_registry.py::test_a_signed_agent_is_published_once_and_read_back[sqlite]"
MEMORY = "tests/test_workflow_run_decisions.py::test_a_decision_after_an_automated_one_can_automate"
EMPTY = (
    "tests/test_migrate.py::test_an_empty_database_is_made_at_the_current_mark_by_whoever_opens_it"
    "[sqlite-engine]"
)
PURE = "tests/test_migrate.py::test_the_marks_for_this_release"
HISTORY = (
    "tests/test_layout_bridge.py::"
    "test_each_historical_layout_matches_its_own_catalog_before_a_named_upgrade[sqlite-engine-2]"
)
BROKEN = (
    "tests/test_layout_bridge.py::"
    "test_a_name_alone_does_not_identify_a_writer_fence_or_index[sqlite-missing-engine]"
)
EXACT = "tests/test_writer_pin.py::test_the_schema_a_new_store_has_is_the_pin_s[engine]"
PROCESS = (
    "tests/test_sqlite_connections.py::"
    "test_a_read_as_a_file_keeps_another_process_out_until_it_ends"
)
Document = dict[str, Any]


def test_exceptions_are_closed_over_literal_full_ids_including_the_parameters() -> None:
    declarations = inventory.REVIEW
    ids = [row.node for row in declarations]
    future = [HISTORY.replace("engine-2", "engine-6"), PURE + "[new]", BROKEN + "-copy"]
    names = inventory.reviewed([*ids, *future], declarations)
    assert len(names) == len(ids) == len(set(ids))
    for node, purpose in [
        (HISTORY, "historical"),
        (BROKEN, "broken"),
        (EXACT, "exact-schema"),
        (EMPTY, "absent"),
        (PURE, "no-database"),
        (PROCESS, "subprocess"),
    ]:
        assert names[node].kind == purpose
        assert names[node].reason.strip()
    assert not set(future) & names.keys()
    for rows in [
        (*declarations, declarations[0]),
        (inventory.Named(PURE, "no-database", "  "),),
        (inventory.Named(PURE, "anything", "not reviewed"),),
        (inventory.Named(PURE + "[new]", "broken", "stale"),),
    ]:
        with pytest.raises(ValueError):
            inventory.reviewed(ids, rows)


def test_a_same_named_local_fixture_or_parameter_is_not_the_suite_store() -> None:
    node = "tests/test_example.py::test_one[sqlite]"
    for origin in ("tests.test_example", "_pytest.python"):
        profile = {"store": [origin, "store", "function"]}
        assert inventory.classify(node, profile, None) == "unclassified"
    profile = {"store": ["tests.conftest", "store", "function"]}
    assert inventory.classify(node, profile, None) == "ordinary"
    assert inventory.classify(node, {}, None) == "unclassified"


@pytest.fixture(scope="module")
def pair(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("bridge") / "evidence"
    cli.capture(out, sample=True)
    return out


def evidence(folder: Path) -> list[Document]:
    return [
        json.loads((folder / f"{name}.json").read_bytes())
        for name in ("collection", "ordinary", "prepared")
    ]


def test_pytest_and_both_store_observers_saw_the_same_five_existing_tests(pair: Path) -> None:
    summary = cli.check(pair)
    assert summary == json.loads((pair / "summary.json").read_bytes())
    assert summary["scope"] == "sample"
    assert summary["selected"] == 5 and summary["release_evidence"] is False
    collection, ordinary, prepared = evidence(pair)
    selected = collection["session"]["collection"]["selected"]
    assert set(selected) == {AUDIT, REGISTRY, EMPTY, PURE, MEMORY}
    records = collection["inventory"]["nodes"]
    assert records[EMPTY]["kind"] == "absent" and records[PURE]["kind"] == "no-database"
    assert records[AUDIT]["backend"] == "sqlite" and records[MEMORY]["backend"] is None
    assert records[MEMORY]["kind"] == "ordinary"
    fixtures = collection["inventory"]["profiles"][records[AUDIT]["profile"]]
    assert fixtures["store"] == ["tests.conftest", "store", "function"]
    assert fixtures["triage_agent"] == ["tests.conftest", "triage_agent", "session"]
    assert ordinary["run_id"] != prepared["run_id"]
    for run in (ordinary, prepared):
        session = run["session"]
        assert session["worker_process_returncodes"] == {"gw0": 0}
        assert session["final_sessions"] == {"controller": 0, "gw0": 0}
        assert session["worker_returncodes"] == {"gw0": 0}
        assert session["controller_command"] == session["controller_returncode"] == 0
        assert set(session["reports"]["gw0"]) == set(selected)
        worker = run["worker"]["report"]
        assert worker["context"]["run_id"] == run["run_id"]
        assert worker["context"]["worker"] == "gw0"
        nodes = worker["nodes"]
        assert nodes[PURE]["steps"] == []
        assert nodes[EMPTY]["steps"][0]["before"]["objects"] == 0
        assert nodes[MEMORY]["steps"][0]["memory"]
        assert nodes[MEMORY]["steps"][0]["phase"] == "call"
        for node in (MEMORY, AUDIT, REGISTRY):
            first = nodes[node]["steps"][0]
            if run is prepared:
                assert first["before"] == first["after"]
                assert first["before"]["marks"] == {
                    "mendari-engine/5": None,
                    "mendari-registry/4": None,
                }
            else:
                assert first["before"]["objects"] == 0
        for node in (AUDIT, REGISTRY):
            opened, *_, verify = nodes[node]["steps"]
            assert opened["phase"] == "setup"
            child = verify["child"]["report"]
            assert child["context"] == verify["launch"]
            assert child["context"]["role"] == "verifier"
            assert child["context"]["node"] == node
            assert child["context"]["phase"] == "teardown"
            assert child["steps"][0]["file_id"] == opened["file_id"]
            assert child["steps"][0]["read_only"] is True
            assert child["chain"]["ok"] is True and child["chain"]["events"] > 0
    body = json.dumps([collection, ordinary, prepared])
    assert str(Path.cwd()) not in body and str(pair.parent) not in body


@pytest.mark.parametrize(
    "change",
    [
        "wrong mode",
        "run reuse",
        "wrong inventory",
        "wrong marker",
        "hidden case",
        "different fixture",
        "changed reason",
        "worker ticket",
        "wrong worker",
        "worker process",
        "worker command",
        "late session",
        "controller command",
        "controller process",
        "child ticket",
        "child pid",
        "child phase",
        "child node",
        "child ordinal",
        "child role",
        "child return",
        "child process",
        "child omitted",
        "child reused",
        "child verification",
        "fixture skipped",
        "fixture phase",
        "fixture unobserved",
        "duplicate open",
        "unregistered operation",
        "runner phase",
        "wrong template",
        "changed warning",
        "fresh memory",
        "raw open in no-db",
    ],
)
def test_a_green_pytest_summary_alone_cannot_account_for_the_fixture(
    pair: Path, change: str
) -> None:
    collection, ordinary, run = evidence(pair)
    session = run["session"]
    report = run["worker"]["report"]
    nodes = report["nodes"]
    steps = nodes[AUDIT]["steps"]
    verifier = steps[-1]["child"]
    context = verifier["report"]["context"]
    if change == "wrong mode":
        run["mode"] = "ordinary"
    elif change == "run reuse":
        run["run_id"] = ordinary["run_id"]
    elif change == "wrong inventory":
        report["context"]["inventory_sha256"] = "0" * 64
    elif change == "wrong marker":
        steps[0]["before"]["marks"]["mendari-engine/5"] = "1"
    elif change == "hidden case":
        collection["session"]["collection"]["selected"].remove(PURE)
    elif change == "different fixture":
        collection["inventory"]["nodes"][AUDIT]["backend"] = "postgres"
    elif change == "changed reason":
        collection["inventory"]["nodes"][PURE]["reason"] = "changed"
    elif change == "worker ticket":
        report["ticket"] = "worker-" + "f" * 32
    elif change == "wrong worker":
        report["context"]["worker"] = "gw1"
    elif change == "worker process":
        session["worker_process_returncodes"]["gw0"] = -9
    elif change == "worker command":
        session["worker_returncodes"]["gw0"] = False
    elif change == "late session":
        session["final_sessions"]["gw0"] = 1
    elif change == "controller command":
        session["controller_command"] = 256
    elif change == "controller process":
        session["controller_returncode"] = 7
    elif change == "child ticket":
        verifier["report"]["ticket"] = "child-" + "c" * 32
    elif change == "child pid":
        verifier["pid"] += 1
    elif change == "child phase":
        context["phase"] = "call"
    elif change == "child node":
        context["node"] = AUDIT.replace("sqlite", "postgres")
    elif change == "child ordinal":
        context["ordinal"] = 99
    elif change == "child role":
        context["role"] = "worker"
    elif change == "child return":
        verifier["returned"] = False
    elif change == "child process":
        verifier["returncode"] = False
    elif change == "child omitted":
        steps.pop()
    elif change == "child reused":
        nodes[REGISTRY]["steps"][-1] = copy.deepcopy(steps[-1])
    elif change == "child verification":
        verifier["report"]["chain"]["ok"] = False
    elif change == "fixture skipped":
        nodes[PURE]["phases"][1][1] = "skipped"
    elif change == "fixture phase":
        steps[0]["phase"] = "call"
    elif change == "fixture unobserved":
        steps.pop(0)
    elif change == "duplicate open":
        steps.insert(0, copy.deepcopy(steps[0]))
    elif change == "unregistered operation":
        report["gaps"].append({"event": "subprocess.Popen", "node": PURE})
    elif change == "runner phase":
        session["reports"]["gw0"][PURE].pop()
    elif change == "wrong template":
        run["template"]["after"] = "0" * 64
    elif change == "changed warning":
        session["warnings"].append(["runtest", AUDIT, "Warning", "case.py", "5", "0" * 64])
    elif change == "fresh memory":
        nodes[MEMORY]["steps"][0]["before"] = nodes[EMPTY]["steps"][0]["before"]
    elif change == "raw open in no-db":
        nodes[PURE]["steps"].append(steps[0])
    else:
        pytest.fail("unknown mutation")
    with pytest.raises(ValueError):
        cli.compare(collection, ordinary, run)


def test_the_cli_rechecks_evidence_and_never_reuses_an_output_folder(pair: Path) -> None:
    with pytest.raises(FileExistsError):
        cli.capture(pair, sample=True)
    with pytest.raises(ValueError):
        cli.compare(*reversed(evidence(pair)))


def test_an_ordinary_template_cannot_stand_in_for_the_reviewed_addition(pair: Path) -> None:
    with pytest.raises(ValueError):
        cli.compare(*evidence(pair), revision=1)


def test_unreviewed_revisions_are_rejected_before_running_pytest(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        cli.capture(tmp_path / "unsupported", sample=True, revision=2)
    assert not list(tmp_path.iterdir())


def test_successful_runner_sessions_are_not_interchangeable_across_launches(pair: Path) -> None:
    reference, ordinary, prepared = evidence(pair)
    assert ordinary["session"]["reports"] == prepared["session"]["reports"]
    prepared["session"] = ordinary["session"]
    with pytest.raises(ValueError, match="witness"):
        cli.compare(reference, ordinary, prepared)


def test_same_fixture_name_with_a_new_setup_dependency_is_not_silently_accepted(pair: Path) -> None:
    reference, ordinary, prepared = evidence(pair)
    prepared["worker"]["report"]["nodes"][REGISTRY]["fixtures"].remove("registry")
    with pytest.raises(ValueError):
        cli.compare(reference, ordinary, prepared)


def test_the_same_registry_fixture_can_serve_an_ordinary_or_a_historical_test() -> None:
    reviewed = {row.node: row for row in inventory.REVIEW}
    base = (
        "tests/test_registry_migration.py::"
        "test_an_altered_source_never_becomes_a_public_statement[sqlite-wrong-kind-"
    )
    profile = {"registry": ["tests.conftest", "registry", "function"]}
    old, current = base + "migrate]", base + "approve]"
    assert inventory.classify(old, profile, reviewed.get(old)) == "historical"
    assert inventory.classify(current, profile, reviewed.get(current)) == "ordinary"
    assert base + "later]" not in reviewed


def test_check_refuses_extra_artifacts_and_duplicate_evidence_fields(
    pair: Path, tmp_path: Path
) -> None:
    for path in pair.iterdir():
        (tmp_path / path.name).write_bytes(path.read_bytes())
    extra = tmp_path / "another-worker.json"
    extra.write_text("{}")
    with pytest.raises(ValueError):
        cli.check(tmp_path)
    extra.unlink()
    (tmp_path / "summary.json").write_text('{"scope":"sample","scope":"sample"}')
    with pytest.raises(ValueError, match="duplicate"):
        cli.check(tmp_path)


def test_direct_references_are_review_leads_and_never_grant_coverage() -> None:
    def example() -> None:
        import sqlite3
        import subprocess

        assert sqlite3 and subprocess

    names = inventory.references(example)
    assert names == ["sqlite3", "subprocess"]
    assert inventory.classify("tests/test_future.py::test_future", {}, None) == "unclassified"
