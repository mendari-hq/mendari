# SPDX-License-Identifier: Apache-2.0
"""E6. A repeatable subset is not the previous release's default suite."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from scripts import previous_suite as suite

from tests.support import previous_suite as observe

MODULE = "tests/test_example.py"
FIRST, SECOND, OTHER = [f"{MODULE}::test_{name}" for name in ("one", "two", "browser")]
SOURCE = {
    "version": "0.5.0",
    "writers": {"engine": "mendari-engine/5", "registry": "mendari-registry/3"},
    "module": "src/mendari/__init__.py",
    "python": "3.12.12",
}
COLLECTION = {"modules": [MODULE], "selected": [FIRST, SECOND], "deselected": {OTHER: ["browser"]}}
PASSED = [["setup", "passed"], ["call", "passed"], ["teardown", "passed"]]
SKIPPED = [["setup", "skipped", "a" * 64], ["teardown", "passed"]]
WARNING = ["runtest", SECOND, "builtins.UserWarning", "test_example.py", "4", "b" * 64]
Document = dict[str, Any]


def session(*, collect: bool = False, distributed: bool = False) -> Document:
    reports: Document = {}
    workers: Document = {}
    if not collect:
        if distributed:
            reports = {"gw0": {FIRST: PASSED}, "gw1": {SECOND: SKIPPED}}
            for name, cases in reports.items():
                workers[name] = observe.witness(name, SOURCE, COLLECTION, cases, 0)
        else:
            reports = {"local": {FIRST: PASSED, SECOND: SKIPPED}}
    return copy.deepcopy(
        {
            "source": SOURCE,
            "collection": None if distributed else COLLECTION,
            "reports": reports,
            "workers": workers,
            "warnings": [] if collect else [WARNING],
            "exitstatus": 0,
        }
    )


def compare(*runs: Document, workers: int = 0) -> Document:
    return suite.compare(session(collect=True), list(runs), workers=workers)


def test_serial_and_rebalanced_workers_check_every_phase_and_keep_skips_separate() -> None:
    report = compare(session(), session())
    assert (report["passed"], report["skipped"], report["warnings"]) == (1, 1, 1)
    assert report["deselected"] == 1
    assert report["layout_hook"] is False
    assert report["fixtures"] == "ordinary"
    before, after = session(distributed=True), session(distributed=True)
    after["reports"] = {"gw1": {FIRST: PASSED}, "gw0": {SECOND: SKIPPED}}
    for name, cases in after["reports"].items():
        after["workers"][name] = observe.witness(name, SOURCE, COLLECTION, cases, 0)
    assert compare(before, after, workers=2)["passed"] == 1


@pytest.mark.parametrize(
    "problem",
    [
        "unscheduled",
        "duplicate",
        "uncollected",
        "unknown",
        "setup",
        "teardown",
        "setup skip",
        "failed call",
        "failed teardown",
        "xfail",
        "all skipped",
        "exit",
        "empty",
        "wrong mode",
    ],
)
def test_even_two_identical_incomplete_or_failed_runs_are_refused(problem: str) -> None:
    run = session()
    cases = run["reports"]["local"]
    if problem == "unscheduled":
        del cases[SECOND]
    elif problem == "duplicate":
        cases[FIRST].extend(PASSED)
    elif problem == "uncollected":
        run["collection"]["selected"].pop()
        del cases[SECOND]
    elif problem == "unknown":
        cases[OTHER] = PASSED
    elif problem == "setup":
        cases[FIRST].pop(0)
    elif problem == "teardown":
        cases[FIRST].pop()
    elif problem == "setup skip":
        cases[SECOND].insert(1, ["call", "passed"])
    elif problem == "failed call":
        cases[FIRST][1][1] = "failed"
    elif problem == "failed teardown":
        cases[FIRST][-1][1] = "failed"
    elif problem == "xfail":
        cases[FIRST][1][1] = "xpassed"
    elif problem == "all skipped":
        cases[FIRST] = SKIPPED
    elif problem == "exit":
        run["exitstatus"] = 1
    elif problem == "empty":
        run["reports"].clear()
    else:
        run = session(collect=True)
    with pytest.raises(ValueError):
        compare(run, copy.deepcopy(run))


@pytest.mark.parametrize(
    "problem", ["skip", "swap", "reason", "phase", "warning", "extra warning", "source", "order"]
)
def test_a_changed_observation_never_matches_even_with_the_same_counts(problem: str) -> None:
    run = session()
    cases = run["reports"]["local"]
    if problem == "skip":
        cases[SECOND] = PASSED
    elif problem == "swap":
        cases[FIRST], cases[SECOND] = cases[SECOND], cases[FIRST]
    elif problem == "reason":
        cases[SECOND][0][2] = "c" * 64
    elif problem == "phase":
        cases[SECOND] = [["setup", "passed"], ["call", "skipped", "a" * 64], ["teardown", "passed"]]
    elif problem == "warning":
        run["warnings"][0][-1] = "c" * 64
    elif problem == "extra warning":
        run["warnings"].append(WARNING)
    elif problem == "source":
        run["source"]["python"] = "3.11.14"
    else:
        run["collection"]["selected"].reverse()
    with pytest.raises(ValueError):
        compare(session(), run)


@pytest.mark.parametrize(
    "problem", ["missing", "source", "writer", "collection", "reports", "crash", "duplicate"]
)
def test_every_worker_must_confirm_the_same_source_collection_and_its_results(problem: str) -> None:
    run = session(distributed=True)
    worker = run["workers"]["gw1"]
    if problem == "missing":
        del run["workers"]["gw1"]
    elif problem == "source":
        worker["source"]["module"] = "candidate/src/mendari/__init__.py"
    elif problem == "writer":
        worker["source"]["writers"]["registry"] = "mendari-registry/4"
    elif problem == "collection":
        worker["collection_sha256"] = "0" * 64
    elif problem == "reports":
        run["reports"]["gw1"][SECOND] = PASSED
    elif problem == "crash":
        worker["exitstatus"] = 1
    else:
        cases = run["reports"]["gw1"]
        cases[FIRST] = PASSED
        run["workers"]["gw1"] = observe.witness("gw1", SOURCE, COLLECTION, cases, 0)
    with pytest.raises(ValueError):
        compare(run, copy.deepcopy(run), workers=2)


def test_no_empty_reference_no_unrepeated_or_self_baselined_candidate() -> None:
    with pytest.raises(ValueError):
        compare(session())
    for key in ("selected", "modules"):
        reference = session(collect=True)
        reference["collection"][key].clear()
        with pytest.raises(ValueError):
            suite.compare(reference, [session(), session()], workers=0)
    reference = session(collect=True)
    reference["source"]["writers"]["registry"] = "mendari-registry/4"
    wrong = session()
    wrong["source"] = reference["source"]
    with pytest.raises(ValueError):
        suite.compare(reference, [wrong, copy.deepcopy(wrong)], workers=0)


@pytest.mark.parametrize("problem", ["hidden", "extra", "duplicate", "selected", "missing"])
def test_only_the_tags_own_marker_exclusions_count(problem: str) -> None:
    observed = observe.Observer()
    observed.pytest_collectreport(SimpleNamespace(passed=True, nodeid=MODULE))
    for node in (FIRST, SECOND, OTHER):
        markers = [SimpleNamespace(name="browser")] if node == OTHER else []
        observed.pytest_itemcollected(
            SimpleNamespace(nodeid=node, iter_markers=lambda m=markers: m)
        )
    selected = [FIRST, SECOND]
    excluded = [OTHER]
    if problem == "hidden":
        selected.pop()
    elif problem == "extra":
        excluded.append(selected.pop())
    elif problem == "duplicate":
        selected.append(FIRST)
    elif problem == "selected":
        selected.append(excluded.pop())
    else:
        excluded.clear()
    observed.pytest_deselected([SimpleNamespace(nodeid=node) for node in excluded])
    with pytest.raises(ValueError):
        observed.pytest_collection_finish(
            SimpleNamespace(items=[SimpleNamespace(nodeid=node) for node in selected])
        )


def test_a_hidden_module_cannot_hide_in_both_the_reference_and_the_runs() -> None:
    with pytest.raises(ValueError, match="module"):
        suite.check_inventory(session(collect=True), [MODULE, "tests/test_hidden.py"])


def test_observer_sees_real_pytest_skips_exclusions_and_warning_without_free_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An in-process synthetic session. No predecessor environment or database."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    monkeypatch.setattr(observe, "source", lambda config: SOURCE)
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\ntestpaths = tests\nmarkers = browser\n"
        "addopts = -m 'not browser and not slow and not older'\n"
    )
    path = tmp_path / MODULE
    path.parent.mkdir()
    path.write_text(
        "import pytest, warnings\n"
        "def test_one(): warnings.warn('private-sentinel', stacklevel=1)\n"
        "def test_two(): pytest.skip('private-sentinel')\n"
        "@pytest.mark.skip(reason='private-sentinel')\n"
        "def test_three(): assert False\n"
        "@pytest.mark.browser\n"
        "def test_browser(): assert False\n"
    )
    observer = observe.Observer()
    assert pytest.main(["-q", "-p", "no:cacheprovider"], plugins=[observer]) == 0
    seen = observer.report()
    assert seen["collection"]["selected"] == [FIRST, SECOND, f"{MODULE}::test_three"]
    assert seen["collection"]["deselected"] == {OTHER: ["browser"]}
    assert seen["collection"]["modules"] == [MODULE]
    assert seen["reports"]["local"][FIRST] == PASSED
    assert seen["reports"]["local"][SECOND][1][:2] == ["call", "skipped"]
    assert seen["reports"]["local"][f"{MODULE}::test_three"][0][:2] == ["setup", "skipped"]
    assert len(seen["warnings"]) == 1
    assert "private-sentinel" not in json.dumps(seen)


def test_a_collection_skip_is_not_a_node_skip() -> None:
    with pytest.raises(ValueError):
        observe.Observer().pytest_collectreport(SimpleNamespace(passed=False, nodeid=MODULE))


def test_same_version_from_another_checkout_is_not_the_tag(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="source"):
        observe.check_imports(tmp_path, {"mendari": sys.modules["mendari"]})
    with pytest.raises(ValueError, match="source"):
        observe.check_imports(
            tmp_path,
            {
                "mendari": SimpleNamespace(__file__=str(tmp_path / "src/mendari/__init__.py")),
                "mendari.core.db": sys.modules["mendari.core.db"],
            },
        )


def test_no_inherited_selection_database_or_candidate_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("PYTHONPATH", "PYTEST_ADDOPTS", "MENDARI_TEST_DATABASE_URL", "MENDARI_WRITE_PIN"):
        monkeypatch.setenv(key, "private-sentinel")
    env = suite.environment(tmp_path, tmp_path / "home")
    assert env["UV_OFFLINE"] == "1" and env["HOME"] == str(tmp_path / "home")
    assert env["PATH"].split(":")[0] == str(tmp_path / ".venv/bin")
    assert "private-sentinel" not in json.dumps(env)


def test_no_candidate_or_missing_checkout_can_start_a_suite(tmp_path: Path) -> None:
    for root in (suite.ROOT, tmp_path):
        with pytest.raises(ValueError):
            suite.checkout(root)
