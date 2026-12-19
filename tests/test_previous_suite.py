# SPDX-License-Identifier: Apache-2.0
"""E6. A repeatable subset is not the previous release's default suite."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import time
from dataclasses import replace
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest
from scripts import contract_snapshot
from scripts import previous_suite as suite

from tests.support import layout_hook
from tests.support import previous_suite as observe
from tests.support.older import LATEST
from tests.support.timing import time_bound

MODULE = "tests/test_example.py"
FIRST, SECOND, OTHER = [f"{MODULE}::test_{name}" for name in ("one", "two", "browser")]
SOURCE = {
    "version": LATEST.version,
    "writers": {"engine": "mendari-engine/5", "registry": "mendari-registry/4"},
    "module": "src/mendari/__init__.py",
    "python": "3.12.12",
    "interpreter": ".venv/bin/python",
    "pytest": "9.1.1",
    "xdist": "3.8.0",
    "environment_sha256": "0" * 64,
    "postgres_configured": False,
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
                workers[name] = observe.witness(name, copy.deepcopy(SOURCE), COLLECTION, cases, 0)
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
            "controller_returncode": 0,
            "controller_command": 0,
            "final_sessions": dict.fromkeys(["controller", *workers], 0),
            "worker_returncodes": dict.fromkeys(workers, 0),
            "worker_process_returncodes": dict.fromkeys(workers, 0),
        }
    )


def compare(*runs: Document, workers: int = 0) -> Document:
    return suite.compare(session(collect=True), list(runs), workers=workers)


def test_serial_and_rebalanced_workers_check_every_phase_and_keep_skips_separate() -> None:
    report = compare(session(), session())
    assert (report["passed"], report["skipped"], report["warnings"]) == (1, 1, 1)
    assert report["deselected"] == 1
    assert report["layout_hook"] is suite.release()["layout_hook"]
    assert "layout" not in report
    assert report["fixtures"] == "ordinary"
    before, after = session(distributed=True), session(distributed=True)
    after["reports"] = {"gw1": {FIRST: PASSED}, "gw0": {SECOND: SKIPPED}}
    for name, cases in after["reports"].items():
        after["workers"][name] = observe.witness(name, SOURCE, COLLECTION, cases, 0)
    assert compare(before, after, workers=2)["passed"] == 1


@pytest.mark.parametrize(
    "codes",
    [
        {},
        {"gw0": 0},
        {"gw0": 0, "gw1": 1},
        {"gw0": 0, "gw1": False},
        {"gw0": 0, "gw1": 0, "gw2": 0},
    ],
)
def test_all_final_worker_statuses_must_confirm_the_session_witnesses(codes: Document) -> None:
    run = session(distributed=True)
    run["worker_returncodes"] = codes
    with pytest.raises(ValueError):
        compare(run, copy.deepcopy(run), workers=2)


@pytest.mark.parametrize("code", [None, False, 17, -9])
def test_a_successful_pytest_worker_still_needs_a_successful_process_exit(code: Any) -> None:
    run = session(distributed=True)
    run["worker_process_returncodes"]["gw0"] = code
    with pytest.raises(ValueError):
        compare(run, copy.deepcopy(run), workers=2)


@pytest.mark.parametrize("code", [None, False, 1, -1])
def test_worker_success_cannot_substitute_for_an_unknown_controller_return(code: Any) -> None:
    run = session()
    run["controller_returncode"] = code
    with pytest.raises(ValueError):
        compare(run, copy.deepcopy(run))


@pytest.mark.parametrize("field", ["controller", "gw0", "gw1"])
@pytest.mark.parametrize("code", [None, False, 1, 256])
def test_a_successful_command_cannot_mask_a_failed_final_session(field: str, code: Any) -> None:
    run = session(distributed=True)
    run["final_sessions"][field] = code
    with pytest.raises(ValueError):
        compare(run, copy.deepcopy(run), workers=2)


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
        worker["source"]["writers"]["registry"] = "mendari-registry/5"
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
    reference["source"]["writers"]["registry"] = "mendari-registry/5"
    wrong = session()
    wrong["source"] = reference["source"]
    with pytest.raises(ValueError):
        suite.compare(reference, [wrong, copy.deepcopy(wrong)], workers=0)


@pytest.mark.parametrize("problem", ["interpreter", "environment", "warning", "reason"])
def test_repeating_incomplete_identity_or_warning_evidence_is_not_enough(problem: str) -> None:
    reference, run = session(collect=True), session()
    if problem == "interpreter":
        reference["source"]["interpreter"] = "other/bin/python"
    elif problem == "environment":
        reference["source"]["environment_sha256"] = ""
    elif problem == "warning":
        run["warnings"] = [[]]
    else:
        run["reports"]["local"][SECOND][0].pop()
    run["source"] = reference["source"]
    with pytest.raises(ValueError):
        suite.compare(reference, [run, copy.deepcopy(run)], workers=0)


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


@pytest.mark.parametrize("appears_empty", [False, True])
def test_a_hidden_module_cannot_hide_in_both_the_reference_and_the_runs(
    appears_empty: bool,
) -> None:
    reference = session(collect=True)
    modules = [MODULE, "tests/test_hidden.py"]
    if appears_empty:
        reference["collection"]["modules"] = modules
    with pytest.raises(ValueError, match="module"):
        suite.check_inventory(reference, modules)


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
        "[pytest]\ntestpaths = tests\nmarkers = browser\nfilterwarnings = always::UserWarning\n"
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
    monkeypatch.setattr(sys, "path", sys.path.copy())
    try:
        assert pytest.main(["-q", "-p", "no:cacheprovider"], plugins=[observer]) == 0
    finally:
        sys.modules.pop(path.stem, None)
    seen = observer.report()
    assert seen["collection"]["selected"] == [FIRST, SECOND, f"{MODULE}::test_three"]
    assert seen["collection"]["deselected"] == {OTHER: ["browser"]}
    assert seen["collection"]["modules"] == [MODULE]
    assert seen["reports"]["local"][FIRST] == PASSED
    assert seen["reports"]["local"][SECOND][1][:2] == ["call", "skipped"]
    assert seen["reports"]["local"][f"{MODULE}::test_three"][0][:2] == ["setup", "skipped"]
    assert len(seen["warnings"]) == 1
    assert "private-sentinel" not in json.dumps(seen)


SENTINELS = (
    "postgresql://owner:hunter2@db.invalid:5432/mendari_test?sslmode=require",
    "password=hunter3",
    "Authorization: Bearer abcdefghijklmnop",
    "aB3dE5gH7jK9mN1pQ3sT5vW7",
    "0123456789abcdef0123456789abcdef",
)


def test_a_failed_phase_keeps_its_exception_and_a_bounded_redacted_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real failures at setup, call and teardown. The phases that are compared do not change."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    monkeypatch.setenv(
        "MENDARI_TEST_DATABASE_URL", "postgresql://postgres:plain-word@127.0.0.1:5432/mendari_test"
    )
    monkeypatch.setattr(observe, "source", lambda config: SOURCE)
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n")
    path = tmp_path / "tests/test_failing_example.py"
    path.parent.mkdir()
    (path.parent / "secrets.json").write_text(json.dumps([*SENTINELS, "plain-word"]))
    path.write_text(
        "import json, pathlib, pytest\n"
        "TEXT = ' '.join(json.loads(pathlib.Path('tests/secrets.json').read_text()))\n"
        "class StoreBusy(Exception): pass\n"
        "@pytest.fixture\n"
        "def broken(): raise StoreBusy('setup ' + TEXT)\n"
        "@pytest.fixture\n"
        "def late():\n"
        "    yield\n"
        "    raise LookupError('teardown ' + TEXT)\n"
        "def test_setup(broken): pass\n"
        "def test_call(): raise StoreBusy('x ' * 50_000 + 'a transaction left idle ' + TEXT)\n"
        "def test_teardown(late): pass\n"
        "def test_assertion(): assert 1 == 2\n"
        "def test_passes(): print(TEXT)\n"
    )
    observer = observe.Observer()
    monkeypatch.setattr(sys, "path", sys.path.copy())
    try:
        assert pytest.main(["-q", "-p", "no:cacheprovider"], plugins=[observer]) == 1
    finally:
        sys.modules.pop(path.stem, None)
    seen = observer.report()
    name = "tests/test_failing_example.py::test_"
    assert [(f["node"], f["phase"], f["type"].rpartition(".")[2]) for f in seen["failures"]] == [
        (f"{name}setup", "setup", "StoreBusy"),
        (f"{name}call", "call", "StoreBusy"),
        (f"{name}teardown", "teardown", "LookupError"),
        (f"{name}assertion", "call", "AssertionError"),
    ]
    assert seen["failures_omitted"] == 0
    assert "a transaction left idle" in seen["failures"][1]["text"]
    assert "assert 1 == 2" in seen["failures"][3]["text"]
    assert all(0 < len(f["text"]) <= observe.FAILURE_TEXT for f in seen["failures"])
    kept = json.dumps(seen)
    for secret in (*SENTINELS, "hunter", "db.invalid", "abcdefghijklmnop", "plain-word"):
        assert secret not in kept, secret
    assert seen["reports"]["local"][f"{name}call"] == [
        ["setup", "passed"],
        ["call", "failed"],
        ["teardown", "passed"],
    ]
    assert seen["reports"]["local"][f"{name}passes"] == PASSED


def test_redaction_keeps_names_and_drops_what_could_open_something() -> None:
    kept = (
        "tests/test_log_scheduled.py::test_the_scheduled_integration_is_bounded_in_time[postgres] "
        "mendari.errors.StoreBusy: the database is busy at src/mendari/core/db.py:3774"
    )
    assert observe.redact(kept) == kept
    key = "-----BEGIN PRIVATE KEY-----\nMIIabc\n-----END PRIVATE KEY-----"
    for secret, gone in (
        (key, "MIIabc"),
        ("{'api_key': 'abc123'}", "abc123"),
        ('{"client_secret": "two words"}', "two words"),
        ("host=10.0.0.1 password='a b' user=x", "a b"),
        ("redis://:pw@cache", "pw"),
        ("('password', 'hunter2')", "hunter2"),
        ("[('x-api-key', 'sk_live_abc'), ('accept', 'json')]", "sk_live"),
        ("(b'authorization', b'Bearer shorty')", "shorty"),
        ("{b'x-token': b'abc'}", "abc"),
        ("sent Bearer shorty", "shorty"),
        ("Authorization: Digest abcdef", "abcdef"),
        ('Authorization: Digest username="u", response="abcdef"', "abcdef"),
        ("\x1b[31mred\x00", "\x1b"),
    ):
        assert gone not in observe.redact(f"before {secret} after"), secret
    assert observe.redact(f"before {key} after").startswith("before ")
    # A header's neighbours, and the line after an Authorization value, stay readable.
    assert "'accept', 'json'" in observe.redact("[('x-api-key', 'sk'), ('accept', 'json')]")
    assert observe.redact("Authorization: Digest abc\nE  StoreBusy").endswith("\nE  StoreBusy")
    started = time.perf_counter()
    observe.redact("aB3" * 400_000)  # one long word costs no more than its length
    assert time.perf_counter() - started < time_bound(5)


def test_failures_are_counted_past_the_limit_and_a_crashed_worker_is_named() -> None:
    observer = observe.Observer()
    observer.source = SOURCE
    for number in range(observe.FAILURES + 2):
        report = pytest.TestReport(
            nodeid=f"{MODULE}::test_{number}",
            location=(MODULE, 1, "example"),
            keywords={},
            outcome="failed",
            when="call",
            longrepr="worker 'gw0' crashed while running the test",
        )
        observer.pytest_runtest_logreport(report)
    seen = observer.report()
    assert len(seen["failures"]) == observe.FAILURES and seen["failures_omitted"] == 2
    assert seen["failures"][0]["type"] == "unknown"
    assert seen["failures"][0]["text"] == "worker 'gw0' crashed while running the test"
    assert len(seen["reports"]["local"]) == observe.FAILURES + 2


def test_the_failure_text_stays_in_the_private_run_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It enters no summary, and decides only whether a reviewed rerun rule names a failure. The
    reports of a passing pair are unchanged."""
    ordinary = compare(session(), session())
    noted = session()
    noted.update(failures=[], failures_omitted=0)
    assert compare(noted, session()) == ordinary
    assert "failures" not in ordinary
    broken = session()
    broken["reports"]["local"][FIRST][1][1] = "failed"
    broken["failures"] = [{"node": FIRST, "phase": "call", "type": "X", "text": "private text"}]
    with pytest.raises(ValueError) as refused:
        compare(broken, copy.deepcopy(broken))
    assert "private" not in str(refused.value)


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
    # The tag's quickstart test requires a first-run shell without Python
    # configuration. Isolation and bytecode suppression are interpreter flags.
    assert not any(key.startswith("PYTHON") for key in env)


def test_no_candidate_or_missing_checkout_can_start_a_suite(tmp_path: Path) -> None:
    for root in (suite.ROOT, tmp_path):
        with pytest.raises(ValueError):
            suite.checkout(root)


@pytest.mark.parametrize("with_hook", [False, True])
def test_checkout_checks_real_git_bytes_even_when_the_index_hides_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_hook: bool
) -> None:
    from tests.support.git_repo import git_in

    # A tiny local history stands in for the pin. No interpreter is launched.
    git = git_in(tmp_path)
    git("init", "-q", "-b", "main")
    test = tmp_path / MODULE
    test.parent.mkdir()
    test.write_text("def test_example(): pass\n")
    if with_hook:
        hook = tmp_path / contract_snapshot.LAYOUT_HOOK
        hook.parent.mkdir()
        hook.write_text("# Synthetic checkout with a layout hook.\n")
    (tmp_path / "uv.lock").write_text("")
    (tmp_path / ".gitignore").write_text(".venv/\n")
    git("add", ".")
    git("commit", "-qs", "-m", "synthetic release")
    pinned = suite.release()
    git("tag", "-a", pinned["tag"], "-m", "synthetic")
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.touch()
    made = {
        key: git("rev-parse", rev)
        for key, rev in (
            ("commit", "HEAD"),
            ("tree", "HEAD^{tree}"),
            ("tag_object", f"refs/tags/{pinned['tag']}"),
        )
    }
    pinned.update(made)
    known = contract_snapshot.PREDECESSORS[LATEST.version]
    monkeypatch.setitem(contract_snapshot.PREDECESSORS, LATEST.version, replace(known, **made))
    pinned["lock_sha256"] = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    monkeypatch.setattr(suite, "release", lambda: pinned)
    monkeypatch.setattr(suite, "version_problems", lambda tag, root: [])
    pinned["layout_hook"] = not with_hook
    with pytest.raises(ValueError, match="layout hook"):
        suite.checkout(tmp_path)
    pinned["layout_hook"] = with_hook
    assert suite.checkout(tmp_path) == [MODULE]
    test.write_text("")
    with pytest.raises(ValueError, match="dirty"):
        suite.checkout(tmp_path)
    git("update-index", "--assume-unchanged", MODULE)
    with pytest.raises(ValueError, match="bytes"):
        suite.checkout(tmp_path)
    test.write_text("def test_example(): pass\n")
    (tmp_path / ".git/shallow").write_text(pinned["commit"] + "\n")
    with pytest.raises(ValueError, match="full checkout"):
        suite.checkout(tmp_path)


@pytest.mark.parametrize("change", ["complete", "postgres", "lost", "failed", "different"])
def test_driver_invokes_only_the_tagged_python_and_never_confirms_partial_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    root, out = tmp_path / "tag", tmp_path / "evidence"
    monkeypatch.setattr(suite, "checkout", lambda root: [MODULE])
    postgres = change == "postgres"
    url = "postgresql://127.0.0.1:56432/mendari_test"
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", url)
    monkeypatch.setitem(SOURCE, "postgres_configured", postgres)
    calls: list[Path] = []

    def simulate(command: list[str], **options: Any) -> Any:
        assert options["cwd"] == root
        assert ("MENDARI_TEST_DATABASE_URL" in options["env"]) == postgres
        assert command[:3] == [str(root / ".venv/bin/python"), "-I", "-B"]
        observer = Path(command[3])
        assert observer.read_bytes() == Path(observe.__file__).read_bytes()
        assert not observer.is_relative_to(suite.ROOT)
        collect = not calls
        assert command[4:] == (["--collect-only", "-n0"] if collect else ["-n2"])
        calls.append(observer)
        report = observer.with_name("report.json")
        result = session(collect=collect, distributed=not collect)
        result.pop("controller_returncode")
        observer.with_name("return-controller.json").write_text(
            str(result.pop("controller_command"))
        )
        for name, code in result.pop("final_sessions").items():
            observer.with_name(f"session-{name}.json").write_text(json.dumps(code))
        for name, code in result.pop("worker_returncodes").items():
            observer.with_name(f"return-{name}.json").write_text(json.dumps(code))
        if change == "different" and len(calls) == 3:
            result["warnings"].clear()
        if change != "lost" or collect:
            report.write_text(json.dumps(result))
        return SimpleNamespace(returncode=int(change == "failed" and not collect))

    monkeypatch.setattr(subprocess, "run", simulate)
    if change in {"complete", "postgres"}:
        summary = suite.capture(root, out, 2, postgres=postgres)
        assert len(set(calls)) == 3
        assert json.loads((out / "summary.json").read_text()) == summary
        assert summary["passed"] == summary["skipped"] == 1
        assert summary["postgres_configured"] == postgres
        assert all(url not in path.read_text() for path in out.iterdir())
        assert (out / "run-2.json").is_file()
    else:
        with pytest.raises(ValueError):
            suite.capture(root, out, 2)
        assert not (out / "summary.json").exists()
        if change == "failed":
            assert json.loads((out / "run-1.json").read_text())["controller_returncode"] == 1
    with pytest.raises(FileExistsError):
        suite.capture(root, out, 2)


def test_postgres_is_explicit_local_test_only_and_never_in_the_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "MENDARI_TEST_DATABASE_URL"
    monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError):
        suite.environment(tmp_path, tmp_path, postgres=True)
    local = "postgresql://127.0.0.1:56432/mendari_test"
    for bad in (
        local + "?host=elsewhere",
        local.replace("127.0.0.1", "remote.invalid"),
        local + "2",
    ):
        monkeypatch.setenv(name, bad)
        with pytest.raises(ValueError):
            suite.environment(tmp_path, tmp_path, postgres=True)
    monkeypatch.setenv(name, local)
    assert name not in suite.environment(tmp_path, tmp_path)
    direct = suite.environment(tmp_path, tmp_path, postgres=True)
    assert direct[name] == local
    pool = "MENDARI_TEST_POOLER_URL"
    assert pool not in direct and "MENDARI_LOCK_RATCHET" not in direct
    # Asked for, the pooler is held to the same rule, and is not the server itself.
    for bad in ("", local, "postgresql://remote.invalid:6432/mendari_test"):
        monkeypatch.setenv(pool, bad)
        with pytest.raises(ValueError, match="pooler"):
            suite.environment(tmp_path, tmp_path, postgres=True, pooler=True)
    beside = "postgresql://127.0.0.1:56433/mendari_test"
    monkeypatch.setenv(pool, beside)
    assert suite.environment(tmp_path, tmp_path, postgres=True, pooler=True) == {
        **direct,
        pool: beside,
        "MENDARI_LOCK_RATCHET": "check",
    }


def test_worker_commands_share_a_deadline_before_xdist_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = observe.Observer()
    controller.source = SOURCE
    seen: list[float] = []
    ticks = iter([100.0, 100.0, 123.0, 163.0])
    monkeypatch.setattr(observe, "time", SimpleNamespace(monotonic=lambda: next(ticks)))

    def wait(*, timeout: float) -> None:
        seen.append(timeout)
        if len(seen) == 2:
            raise TimeoutError("private data")

    controller.channels = {f"gw{i}": SimpleNamespace(waitclose=wait) for i in range(3)}
    controller.pytest_wait_for_worker_commands()
    assert seen == [60.0, 37.0, 0.0]
    observed = session(distributed=True)
    observed["worker_channel_errors"] = controller.report()["worker_channel_errors"]
    assert observed["worker_channel_errors"] == ["gw1"]
    diagnostics = suite.worker_status(observed, 2).splitlines()
    assert diagnostics[0].endswith("channel_error=False")
    assert diagnostics[1].endswith("channel_error=True")
    with pytest.raises(ValueError, match="channel") as error:
        suite._check_session(observed)
    assert "private" not in str(error.value)


def test_worker_exit_diagnostics_show_missing_and_killed_workers_without_raw_values() -> None:
    run = session(distributed=True)
    run["worker_process_returncodes"]["gw1"] = -9
    run["worker_returncodes"]["gw0"] = "private result"
    del run["final_sessions"]["gw1"]
    run["workers"]["private name"] = {"exitstatus": 0}
    message = suite.worker_status(run, 2)
    assert "gw0 session=0 command=invalid process=0" in message
    assert "gw1 session=missing command=0 process=-9" in message
    assert "private" not in message
    with pytest.raises(ValueError):
        suite._check_session(run)


def test_malformed_worker_status_cannot_mask_the_validation_failure() -> None:
    run = session(distributed=True)
    run["worker_channel_errors"] = None
    run["workers"]["gw0"] = 0
    assert "witness=invalid channel_error=invalid" in suite.worker_status(run, 2)
    with pytest.raises(ValueError, match="channel"):
        suite._check_session(run)


def test_pytest_reports_survive_the_worker_handoff_without_a_second_process(
    monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config
) -> None:
    """Exercise both sides of the xdist hooks with pytest's own report serialization."""
    monkeypatch.setattr(observe, "source", lambda config: SOURCE)
    worker, controller = observe.Observer(), observe.Observer()
    remote: Any = SimpleNamespace(
        config=SimpleNamespace(
            workerinput={"workerid": "gw0"},
            workeroutput={},
            channel=SimpleNamespace(waitclose=lambda **kwargs: None),
        ),
        exitstatus=0,
    )
    local: Any = SimpleNamespace(config=SimpleNamespace(), exitstatus=0)
    worker.pytest_sessionstart(remote)
    controller.pytest_sessionstart(local)
    worker.collection = COLLECTION
    steps: list[tuple[str, Literal["setup", "call", "teardown"], Literal["passed", "skipped"]]] = [
        (FIRST, "setup", "passed"),
        (FIRST, "call", "passed"),
        (FIRST, "teardown", "passed"),
        (SECOND, "setup", "skipped"),
        (SECOND, "teardown", "passed"),
    ]
    for nodeid, phase, outcome in steps:
        report = pytest.TestReport(
            nodeid=nodeid,
            location=(MODULE, 1, "example"),
            keywords={},
            outcome=outcome,
            when=phase,
            longrepr=(MODULE, 1, "Skipped: example") if outcome == "skipped" else None,
        )
        worker.pytest_runtest_logreport(report)
        data = pytestconfig.hook.pytest_report_to_serializable(config=pytestconfig, report=report)
        data["worker_id"] = "gw0"
        restored = pytestconfig.hook.pytest_report_from_serializable(config=pytestconfig, data=data)
        controller.pytest_runtest_logreport(restored)
    worker.pytest_sessionfinish(remote)
    controller.pytest_testnodedown(remote.config, None)
    controller.pytest_sessionfinish(local)
    run = controller.report()
    run.update(
        controller_returncode=0,
        controller_command=0,
        final_sessions={"controller": 0, "gw0": 0},
        worker_returncodes={"gw0": 0},
        worker_process_returncodes={"gw0": 0},
    )
    assert compare(run, copy.deepcopy(run), workers=1)["passed"] == 1
    with pytest.raises(ValueError):
        controller.pytest_testnodedown(remote.config, None)


@pytest.mark.parametrize(
    "late",
    [
        "worker",
        "controller",
        "neither",
        "command",
        "exception",
        "shutdown",
        "masked-worker",
        "masked-controller",
        "no-code",
        "truncated",
        "failed-command",
    ],
)
def test_final_command_status_includes_late_session_finish_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late: str
) -> None:
    """One real local xdist worker. The initial end-of-session witness always says zero."""
    root = tmp_path / "example"
    root.mkdir()
    (root / "pytest.ini").write_text("[pytest]\naddopts = -q\n")
    (root / "test_example.py").write_text("def test_one(): pass\n")
    (root / "conftest.py").write_text(
        "import pytest\n"
        "import _previous_suite_observer as observer\n"
        f"observer.source = lambda config: {SOURCE!r}\n"
        "@pytest.hookimpl(trylast=True)\n"
        "def pytest_configure_node(node):\n"
        "    from pathlib import Path\n"
        "    Path('exit-grace').write_text(str(node.nodemanager.EXIT_TIMEOUT))\n"
        "    close = node.gateway.exit\n"
        "    def exit_gateway():\n"
        "        marker = Path(observer.__file__).with_name('return-gw0.json')\n"
        "        Path('command-before-exit').write_text(str(marker.is_file()))\n"
        "        return close()\n"
        "    node.gateway.exit = exit_gateway\n"
        "@pytest.hookimpl(wrapper=True, tryfirst=True)\n"
        "def pytest_sessionfinish(session):\n"
        "    yield\n"
        "    role = 'worker' if hasattr(session.config, 'workerinput') else 'controller'\n"
        f"    if {late!r} in (role, 'masked-' + role):\n"
        "        session.exitstatus = pytest.ExitCode.TESTS_FAILED\n"
        "@pytest.hookimpl(wrapper=True, tryfirst=True)\n"
        "def pytest_cmdline_main(config):\n"
        "    code = yield\n"
        f"    late = {late!r}\n"
        "    if late.startswith('masked-'): return pytest.ExitCode.OK\n"
        "    if not hasattr(config, 'workerinput'):\n"
        "        if late == 'no-code': return None\n"
        "        if late == 'truncated': return 256\n"
        "        if late == 'failed-command':\n"
        "            import atexit, os\n"
        "            atexit.register(os._exit, 0)\n"
        "            return pytest.ExitCode.TESTS_FAILED\n"
        "    else:\n"
        "        if late == 'command': return pytest.ExitCode.TESTS_FAILED\n"
        "        if late == 'exception': raise RuntimeError('late worker error')\n"
        "        if late == 'shutdown':\n"
        "            import atexit, os\n"
        "            atexit.register(os._exit, 17)\n"
        "    return code\n"
    )
    run = subprocess.run

    def local(command: list[str], **options: Any) -> Any:
        return run([sys.executable, *command[1:]], **options)

    monkeypatch.setattr(subprocess, "run", local)
    output = tmp_path / "test-results.json"
    if late == "neither":
        suite._run(root, output, 1, postgres=False)
        assert (root / "exit-grace").read_text() == "60"
        assert (root / "command-before-exit").read_text() == "True"
    else:
        with pytest.raises(ValueError):
            suite._run(root, output, 1, postgres=False)
    observed = json.loads(output.read_bytes())
    assert observed["exitstatus"] == observed["workers"]["gw0"]["exitstatus"] == 0
    if late == "exception":
        assert observed["worker_returncodes"].get("gw0") is None
        return
    assert observed["worker_returncodes"] == {"gw0": int(late in ("worker", "command"))}
    assert observed["controller_returncode"] == int(late == "controller")
    assert observed["worker_process_returncodes"] == {"gw0": 17 if late == "shutdown" else 0}
    assert observed["controller_command"] == {
        "controller": 1,
        "no-code": None,
        "truncated": 256,
        "failed-command": 1,
    }.get(late, 0)
    assert observed["final_sessions"] == {
        "controller": int(late in ("controller", "masked-controller")),
        "gw0": int(late in ("worker", "masked-worker")),
    }


def test_a_failure_on_a_worker_reaches_the_run_report_the_refused_run_leaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "example"
    root.mkdir()
    (root / "pytest.ini").write_text("[pytest]\naddopts = -q\n")
    (root / "test_example.py").write_text(
        "class StoreBusy(Exception): pass\n"
        "def test_one():\n"
        "    raise StoreBusy('a transaction left idle past its bound, password=hunter2')\n"
    )
    (root / "conftest.py").write_text(
        "import _previous_suite_observer as observer\n"
        f"observer.source = lambda config: {SOURCE!r}\n"
    )
    run = subprocess.run

    def local(command: list[str], **options: Any) -> Any:
        return run([sys.executable, *command[1:]], **options)

    monkeypatch.setattr(subprocess, "run", local)
    output = tmp_path / "run-2.json"
    with pytest.raises(ValueError, match="failed or unfinished") as refused:
        suite._run(root, output, 1, postgres=False)
    assert "idle" not in str(refused.value)
    (failure,) = json.loads(output.read_bytes())["failures"]
    assert (failure["worker"], failure["node"], failure["phase"], failure["type"]) == (
        "gw0",
        "test_example.py::test_one",
        "call",
        "test_example.StoreBusy",
    )
    assert "a transaction left idle past its bound" in failure["text"]
    assert "hunter2" not in failure["text"]


def test_the_observer_checks_the_default_options_interpreter_and_locked_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use this tree's own modules and a simulated prefix. No other Python runs here."""
    from tests.support import writer_pin

    root = suite.ROOT
    monkeypatch.chdir(root)
    config: Any = SimpleNamespace(
        rootpath=root,
        inipath=root / "pyproject.toml",
        args=["tests"],
        option=SimpleNamespace(markexpr=writer_pin.DEFAULT_MARKS, keyword="example"),
    )
    with pytest.raises(ValueError, match="default"):
        observe.source(config)
    config.option.keyword = ""
    simulated = SimpleNamespace(
        prefix=str(root / ".venv"),
        executable=str(root / "other/bin/python"),
        modules={name: sys.modules[name] for name in ("mendari", "tests.support.writer_pin")},
        version=sys.version,
    )
    monkeypatch.setattr(observe, "sys", simulated)
    with pytest.raises(ValueError, match="interpreter"):
        observe.source(config)
    simulated.executable = str(root / ".venv/bin/python")
    observed = observe.source(config)
    assert observed["module"] == "src/mendari/__init__.py"
    assert observed["writers"] == writer_pin.marks()
    monkeypatch.setattr(metadata, "version", lambda name: "0.0.0")
    with pytest.raises(ValueError, match="lock"):
        observe.source(config)


ENGINE = {
    "mark": "mendari-engine/5",
    "layout": None,
    "objects": 2,
    "catalog_sha256": "a" * 64,
    "triggers": {"trigger decisions_writer": "b" * 64},
}
LAYOUT = {"sha256": "e" * 64, "stores": {"engine-sqlite": ENGINE}}
CATALOG = "sqlite engine template"


def no_children() -> Document:
    """The child reports of a session that launched no child: its own pytest process alone,
    and that process's empty ledger."""
    process = [4242, 7]
    return {
        "format": suite.CHILDREN,
        "processes": [
            {
                "process": process,
                "ancestry": [],
                "at": 1,
                "how": ["exec"],
                "session": True,
                "lost": 0,
                "opens": [],
                "outside": [],
                "wrote_outside": 0,
            }
        ],
        "ledgers": [{"process": process, "launches": [], "unledgered": {}}],
    }


def on_the_template() -> Document:
    """What a release that ships the hook would report of the same small session."""
    run = session()
    run["children"] = no_children()
    empty: Document = {
        "opens": {},
        "reads": [],
        "children": 0,
        "fixtures": [],
        "prepared": 0,
        "outcome": "skipped",
        "catalogs": {},
    }
    run["layout"] = {
        "format": "mendari.layout-run/1",
        "template": copy.deepcopy(LAYOUT),
        "whole": True,
        "problems": [],
        "cohorts": {"ordinary-store": 1, "not-run": 1},
        "assignments": {FIRST: "ordinary-store", SECOND: "not-run"},
        "declared": {},
        "fixtures": {},
        "catalogs": {
            CATALOG: {
                "reads": 2,
                "marks": {"settings": ["mendari-engine/5"]},
                "triggers": ["b" * 64],
                "objects": 2,
                "catalog_sha256": "a" * 64,
            }
        },
        "prepared": 2,
        "opens": {CATALOG: 2},
        "nodes": {
            FIRST: {
                **empty,
                "opens": {CATALOG: 2},
                "prepared": 2,
                "outcome": "passed",
                "catalogs": {CATALOG: 2},
            },
            SECOND: empty,
        },
    }
    return run


def test_a_template_requires_the_releases_own_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid template is usable only if the tagged suite shipped the hook."""
    pinned = suite.release()
    monkeypatch.setattr(suite, "release", lambda: pinned)
    path = tmp_path / "template.json"
    named = layout_hook.write(path, layout_hook.build(tmp_path, revision=1))
    pinned["layout_hook"] = False
    out = tmp_path / "evidence"
    with pytest.raises(ValueError, match="ships no layout hook"):
        suite.capture(tmp_path / "tag", out, 0, layout=named, ordinary=tmp_path / "s.json")
    pinned["layout_hook"] = True
    with pytest.raises(ValueError, match="go together"):
        suite.capture(tmp_path / "tag", out, 0, layout=named)
    assert not out.exists()
    assert suite.template(named) == layout_hook.Template.read(named).summary()
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="digest"):
        suite.template(named)


def test_a_run_on_a_template_is_whole_classified_and_the_same_as_the_ordinary_one() -> None:
    reference = session(collect=True)
    runs = [on_the_template(), on_the_template()]
    summary = suite.compare(reference, runs, workers=0, layout=LAYOUT)
    assert summary["fixtures"] == "template"
    assert summary["layout"]["template_sha256"] == LAYOUT["sha256"]
    assert summary["layout"]["cohorts"] == {"ordinary-store": 1, "not-run": 1}
    ordinary = compare(session(), session())
    assert "layout" not in ordinary
    suite.check_ordinary(summary, ordinary)
    changes: list[Document] = [
        {"results_sha256": "0" * 64},
        {"fixtures": "template"},
        {"release": {}},
        {"warnings_sha256": "0" * 64},
        {"repetitions": 1},
        {"format": "another-report"},
    ]
    for change in changes:
        with pytest.raises(ValueError):
            suite.check_ordinary(summary, {**ordinary, **change})
    with pytest.raises(ValueError, match="given no template"):
        compare(*runs)


@pytest.mark.parametrize(
    "change",
    [
        {"template": {"sha256": "f" * 64}},
        {"whole": False},
        {"problems": ["tests/test_example.py::test_one: opens on other"]},
        {"cohorts": {"ordinary-store": 1, "unclassified": 1}},
        {"cohorts": {"ordinary-store": 1}},
        {"cohorts": {"no-database": 2}},
        {"prepared": 0},
        {"prepared": -1},
        {"prepared": 3},
        {"opens": {}},
        {"cohorts": {"ordinary-store": True, "not-run": 1}},
        {"assignments": {FIRST: "not-run", SECOND: "ordinary-store"}},
        {"catalogs": {}},
        {"declared": {FIRST: ["exact-schema", ""]}},
        {"nodes": {FIRST: {}}},
        {"nodes": {FIRST: {}, SECOND: None}},
        {"format": "mendari.layout-run/0"},
        None,
    ],
)
def test_a_vacuous_or_partial_layout_report_is_refused(change: Document | None) -> None:
    runs = [on_the_template(), on_the_template()]
    for run in runs:
        if change is None:
            del run["layout"]
        else:
            run["layout"].update(change)
    with pytest.raises(ValueError):
        suite.compare(session(collect=True), runs, workers=0, layout=LAYOUT)


def test_an_open_that_reached_no_catalog_owes_no_catalog_evidence() -> None:
    record = on_the_template()["layout"]["nodes"][SECOND]
    for state in ("unreached", "unreadable"):
        suite._check_readings({**record, "opens": {f"sqlite engine {state}": 1}})
    for state in ("template", "absent", "other", "unobserved"):
        with pytest.raises(ValueError, match="no matching catalog evidence"):
            suite._check_readings({**record, "opens": {f"sqlite engine {state}": 1}})


@pytest.mark.parametrize(
    "damage",
    [
        "result",
        "missing fixture",
        "off-template",
        "hidden child",
        "lost reads",
        "fence",
        "digest",
        "moved reads",
        "wrong backend",
        "unobserved catalog",
        "child count",
    ],
)
def test_aggregate_totals_do_not_prove_which_nodes_read_the_layout(damage: str) -> None:
    run = on_the_template()
    report = run["layout"]
    first = report["nodes"][FIRST]
    if damage == "result":
        first["outcome"] = "skipped"
    elif damage == "missing fixture":
        first["fixtures"] = ["fixture ::gone"]
    elif damage == "off-template":
        first["reads"] = ["other"]
    elif damage == "hidden child":
        first["children"] = 1
    elif damage == "lost reads":
        first["catalogs"] = {}
    elif damage == "fence":
        report["catalogs"][CATALOG]["triggers"] = []
    elif damage == "digest":
        report["catalogs"][CATALOG]["catalog_sha256"] = "f" * 64
    elif damage == "moved reads":
        report["nodes"][SECOND]["catalogs"] = first.pop("catalogs")
        first["catalogs"] = {}
    elif damage == "wrong backend":
        first["opens"] = report["opens"] = {"postgres engine template": 2}
    elif damage == "unobserved catalog":
        other = "sqlite engine other x"
        report["catalogs"][other] = report["catalogs"].pop(CATALOG)
        first["catalogs"] = {other: 2}
    elif damage == "child count":
        first["observed_children"] = 1
    with pytest.raises(ValueError):
        suite.compare(session(collect=True), [run, copy.deepcopy(run)], workers=0, layout=LAYOUT)


# -- the reviewed rerun --------------------------------------------------------------------------

FAILED = [["setup", "passed"], ["call", "failed"], ["teardown", "passed"]]
STALLS = (
    "tests/test_load_stalls.py::"
    "test_each_processs_stalls_reach_the_driver_and_each_answer_says_when_it_was_seen"
)
DRAIN = (
    "tests/test_read_back_after_the_drain.py::"
    "test_reads_back_past_the_drain_answer_as_while_serving[postgres]"
)
JOBS = tuple(
    "tests/test_job_steps.py::"
    f"test_callers_at_once_and_a_busy_store_still_leave_one_report_a_job[{backend}]"
    for backend in ("sqlite", "postgres")
)
REFUSALS = "Counter({'answered': 151, 'StoreBusy(connection)': 7, 'StoreBusy(statement)': 2})"


def late(whose: str = "server", seen: str = "[]", line: int = 344) -> str:
    """The end of pytest's text, as 0.5.2's race leaves it (CI runs 49977847984 and 50004311106)."""
    return (
        '        for whose, stalled in (("server", server), ("client", told)):\n'
        '            late = [each["woke"] - each["due"] for each in stalled["late"]]\n'
        ">           assert max(late, default=0.0) >= 0.1, (whose, late, len(answers))\n"
        f"E           AssertionError: ('{whose}', {seen}, 80)\n"
        "E           assert 0.0 >= 0.1\n"
        "E            +  where 0.0 = max([], default=0.0)\n"
        "\n"
        f"tests/test_load_stalls.py:{line}: AssertionError"
    )


def refused(said: str = REFUSALS, line: int = 89) -> str:
    """The end of pytest's text when a Postgres stalls past a read back's two seconds, as 0.5.2's
    test reports it (CI run 50068400391, paired-expanded-1)."""
    return (
        "            deadline._STOP = None\n"
        '>       assert said == {"answered": 160}, said\n'
        f"E       AssertionError: {said}\n"
        "E       assert Counter({'ans...atement)': 2}) == {'answered': 160}\n"
        "E         \n"
        "E         Differing items:\n"
        "E         {'answered': 151} != {'answered': 160}\n"
        "E         Use -v to get more diff\n"
        "\n"
        f"tests/test_read_back_after_the_drain.py:{line}: AssertionError"
    )


def paused(said: str = "The previous step ended without confirmation", line: int = 830) -> str:
    """The end of pytest's text when a slice's read and its claim's release were both refused, as
    0.5.2's test reports it (CI run 50438698989, paired-ordinary-2)."""
    return (
        "                if paused is not None:\n"
        "                    if step is None:\n"
        ">                       raise paused\n"
        f"E                       mendari.errors.JobPaused: {said}. Advancing may repeat paid "
        "calls. Check the job and confirm before trying again.\n"
        "\n"
        f"src/mendari/evals/store_jobs.py:{line}: JobPaused"
    )


def reviewed(node: str) -> suite.Rerun:
    """The reviewed rule that names `node`."""
    (found,) = [rule for rule in suite.RERUNS if rule.node == node]
    return found


def failing(run: Document, node: str = FIRST, worker: str = "local", text: str = "") -> Document:
    """The run as the race leaves it: that test alone failed, at its call."""
    run["reports"][worker][node] = copy.deepcopy(FAILED)
    run["failures"] = [
        {
            "worker": worker,
            "node": node,
            "phase": "call",
            "type": "AssertionError",
            "text": text or late(),
        }
    ]
    run["failures_omitted"] = 0
    run.update(exitstatus=1, controller_returncode=1, controller_command=1)
    run["final_sessions"]["controller"] = 1
    if worker != "local":
        run["final_sessions"][worker] = run["worker_returncodes"][worker] = 1
        cases = run["reports"][worker]
        run["workers"][worker] = observe.witness(worker, SOURCE, COLLECTION, cases, 1)
    return run


def attempt(passed: bool, node: str = FIRST) -> Document:
    """One run of that test alone, serially, in the same checkout and settings."""
    run: Document = {
        "source": copy.deepcopy(SOURCE),
        "collection": {"modules": [node.partition("::")[0]], "selected": [node], "deselected": {}},
        "reports": {"local": {node: copy.deepcopy(PASSED)}},
        "workers": {},
        "warnings": [],
        "exitstatus": 0,
        "controller_returncode": 0,
        "controller_command": 0,
        "final_sessions": {"controller": 0},
        "worker_returncodes": {},
        "worker_process_returncodes": {},
        "worker_channel_errors": [],
        "failures": [],
        "failures_omitted": 0,
    }
    return run if passed else failing(run, node)


def move_rule(monkeypatch: pytest.MonkeyPatch) -> suite.Rerun:
    """The reviewed rule, moved onto the small session's first test."""
    moved = replace(reviewed(STALLS), node=FIRST)
    monkeypatch.setattr(suite, "RERUNS", (moved,))
    return moved


@pytest.fixture
def rule(monkeypatch: pytest.MonkeyPatch) -> suite.Rerun:
    return move_rule(monkeypatch)


def test_the_rule_names_one_test_of_the_pinned_release_its_reason_and_its_signature() -> None:
    rule = reviewed(STALLS)
    assert rule.release == LATEST.version == "0.5.2"
    assert rule.attempts == 3
    assert "#509" in rule.reason and "3619ad69" in rule.reason
    # The test is in the release's subprocess cohort: it runs on a fresh store of its own.
    cohorts = json.loads(
        subprocess.run(
            ["git", "show", f"{suite.release()['tag']}:tests/support/layout_cohorts.json"],
            cwd=suite.ROOT,
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    )
    assert STALLS in json.dumps(cohorts)


@pytest.mark.parametrize(
    "change",
    [
        "server",
        "client",
        "a late tick",
        "another line",
        "another file",
        "another type",
        "at setup",
        "another test",
        "a second failure",
        "an omitted failure",
        "no text",
        "setup failed too",
        "another worker",
        "another test failed unrecorded",
    ],
)
def test_the_signature_is_the_empty_late_list_at_line_344_of_that_test_alone(change: str) -> None:
    text = {
        "client": late("client"),
        "a late tick": late(seen="[0.25]"),
        "another line": late(line=345),
        "another file": late().replace("test_load_stalls.py:344", "test_load_stall.py:344"),
    }.get(change, late())
    run = session()
    run["reports"]["local"][STALLS] = []
    failing(run, STALLS, text=text)
    (failure,) = run["failures"]
    if change == "another type":
        failure["type"] = "ValueError"
    elif change == "at setup":
        failure["phase"] = "setup"
    elif change == "another test":
        del run["reports"]["local"][STALLS]
        failing(run, FIRST, text=text)
    elif change == "a second failure":
        run["reports"]["local"][SECOND] = copy.deepcopy(FAILED)
        run["failures"].append({**failure, "node": SECOND})
    elif change == "an omitted failure":
        run["failures_omitted"] = 1
    elif change == "no text":
        del failure["text"]
    elif change == "setup failed too":
        run["reports"]["local"][STALLS][0][1] = "failed"
    elif change == "another worker":
        failure["worker"] = "gw0"
    elif change == "another test failed unrecorded":
        # One failure record still, should the observer ever miss another test's failure.
        run["reports"]["local"][SECOND] = copy.deepcopy(FAILED)
    found = suite.rerun_rule(run)
    assert (found is not None) == (change in ("server", "client")), change
    if found is not None:
        assert found.node == STALLS


def tagged_line(node: str, line: int) -> str:
    """The line of the release's own test that a rule's signature names."""
    shown = subprocess.run(
        ["git", "show", f"{suite.release()['tag']}:{node.partition('::')[0]}"],
        cwd=suite.ROOT,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return shown.stdout.decode().splitlines()[line - 1].strip()


def test_three_races_are_reviewed_each_for_its_own_test() -> None:
    assert [rule.node for rule in suite.RERUNS] == [STALLS, DRAIN, *JOBS]
    assert tagged_line(STALLS, 344).startswith("assert max(late, default=0.0) >= 0.1")


def test_the_drain_rule_names_the_refused_read_backs_of_the_pinned_release() -> None:
    rule = reviewed(DRAIN)
    assert rule.release == LATEST.version == "0.5.2"
    assert rule.attempts == 3
    assert "d21e9ce5" in rule.reason and "ADR-0029" in rule.reason
    assert tagged_line(DRAIN, 89) == 'assert said == {"answered": 160}, said'


@pytest.mark.parametrize(
    ("said", "matches"),
    [
        (REFUSALS, True),
        ("Counter({'answered': 158, 'StoreBusy(connection)': 2})", True),
        ("Counter({'answered': 159, 'StoreBusy(statement)': 1})", True),
        ("Counter({'StoreBusy(connection)': 120, 'answered': 40})", True),
        (
            "Counter({'StoreBusy(statement)': 90, 'answered': 60, 'StoreBusy(connection)': 10})",
            True,
        ),
        ("Counter({'answered': 150, 'none': 10})", False),
        ("Counter({'answered': 150, 'StoreBusy(connection)': 9, 'none': 1})", False),
        ("Counter({'answered': 150, 'StoreBusy(lock)': 10})", False),
        ("Counter({'answered': 150, 'StoreBusy(connection)': 9, 'StoreBusy(lock)': 1})", False),
        ("Counter({'answered': 150, 'ProviderError': 10})", False),
        ("Counter({'StoreBusy(connection)': 160})", False),
        ("Counter({'StoreBusy(connection)': 100, 'StoreBusy(statement)': 60})", False),
        ("Counter({'answered': 159})", False),
        ("Counter()", False),
        # A Counter orders its keys by count, so another key can come first.
        ("Counter({'none': 100, 'answered': 50, 'StoreBusy(connection)': 10})", False),
        ("Counter({'StoreBusy(lock)': 100, 'answered': 50, 'StoreBusy(connection)': 10})", False),
        ("Counter({'ProviderError': 100, 'StoreBusy(statement)': 50, 'answered': 10})", False),
    ],
)
def test_the_drain_signature_is_answers_and_store_busy_refusals_alone(
    said: str, matches: bool
) -> None:
    run = session()
    run["reports"]["local"][DRAIN] = []
    failing(run, DRAIN, text=refused(said))
    found = suite.rerun_rule(run)
    assert (found is not None) == matches, said
    if found is not None:
        assert found is reviewed(DRAIN)


@pytest.mark.parametrize(
    "change",
    ["another line", "another file", "another type", "at setup", "sqlite", "the stall watch's"],
)
def test_the_drain_signature_is_that_assertion_of_that_test_alone(change: str) -> None:
    text = {
        "another line": refused(line=90),
        "another file": refused().replace("drain.py:89", "drains.py:89"),
        "the stall watch's": late(),
    }.get(change, refused())
    node = DRAIN.replace("[postgres]", "[sqlite]") if change == "sqlite" else DRAIN
    run = session()
    run["reports"]["local"][node] = []
    failing(run, node, text=text)
    (failure,) = run["failures"]
    if change == "another type":
        failure["type"] = "ValueError"
    elif change == "at setup":
        failure["phase"] = "setup"
    assert suite.rerun_rule(run) is None
    # Nor does the stall watch's rule take the read back's text, or the read back's rule its own.
    stalls = session()
    stalls["reports"]["local"][STALLS] = []
    failing(stalls, STALLS, text=refused())
    assert suite.rerun_rule(stalls) is None


@pytest.mark.parametrize("node", JOBS)
def test_the_paused_job_rule_names_the_unconfirmed_step_of_the_pinned_release(node: str) -> None:
    rule = reviewed(node)
    assert rule.release == LATEST.version == "0.5.2" and rule.attempts == 3
    assert "839477cc" in rule.reason and "50438698989" in rule.reason
    assert tagged_line("src/mendari/evals/store_jobs.py", 830) == "raise paused"
    run = session()
    run["reports"]["local"][node] = []
    failing(run, node, text=paused())
    run["failures"][0]["type"] = "mendari.errors.JobPaused"
    assert suite.rerun_rule(run) is rule


@pytest.mark.parametrize(
    "change",
    ["another pause", "another line", "more after it", "another type", "at setup", "another test"],
)
def test_the_paused_job_signature_is_that_pause_of_that_test_alone(change: str) -> None:
    text = {
        "another pause": paused("The provider refused the previous step"),
        "another line": paused(line=831),
        "more after it": paused() + "\nmore",
    }.get(change, paused())
    node = DRAIN if change == "another test" else JOBS[0]
    run = session()
    run["reports"]["local"][node] = []
    failing(run, node, text=text)
    (failure,) = run["failures"]
    if change != "another type":
        failure["type"] = "mendari.errors.JobPaused"
    if change == "at setup":
        failure["phase"] = "setup"
    assert suite.rerun_rule(run) is None


def two_rules(monkeypatch: pytest.MonkeyPatch) -> tuple[suite.Rerun, suite.Rerun]:
    """Both reviewed rules, moved onto the small session's two tests."""
    first = replace(reviewed(STALLS), node=FIRST)
    second = replace(reviewed(DRAIN), node=SECOND)
    monkeypatch.setattr(suite, "RERUNS", (first, second))
    return first, second


@pytest.mark.parametrize("which", [0, 1])
def test_either_rule_reruns_its_own_test_when_it_is_the_runs_only_failure(
    monkeypatch: pytest.MonkeyPatch, which: int
) -> None:
    rules = two_rules(monkeypatch)
    rule = rules[which]
    run = failing(session(), rule.node, text=(late(), refused())[which])
    assert suite.rerun_rule(run) is rule
    failed = failing(attempt(True, rule.node), rule.node, text=(late(), refused())[which])
    run["reruns"] = [failed, attempt(True, rule.node)]
    clean = session()
    clean["reports"]["local"][rule.node] = copy.deepcopy(PASSED)
    summary = compare(run, clean)
    assert summary["reruns"] == [
        {
            "node": rule.node,
            "release": rule.release,
            "reason": rule.reason,
            "attempts": ["failed", "passed"],
        },
        None,
    ]
    # One rule's attempts do not stand for the other's test.
    other = rules[1 - which]
    run["reruns"] = [attempt(True, other.node)]
    with pytest.raises(ValueError):
        compare(run, clean)


def test_both_rules_failing_in_one_run_fail_the_cell(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each rule allows its test to be the run's only failure: two reviewed races in one run
    are two failures, and the cell fails, whatever attempts it brings."""
    first, second = two_rules(monkeypatch)
    run = failing(session(), FIRST, text=late())
    assert suite.rerun_rule(run) is first
    alone = failing(session(), SECOND, text=refused())
    assert suite.rerun_rule(alone) is second
    run["reports"]["local"][SECOND] = copy.deepcopy(FAILED)
    run["failures"] += alone["failures"]
    assert suite.rerun_rule(run) is None
    with pytest.raises(ValueError):
        compare(run, session())
    for attempts in (
        [attempt(True, FIRST)],
        [attempt(True, SECOND)],
        [attempt(True, FIRST), attempt(True, SECOND)],
    ):
        run["reruns"] = attempts
        with pytest.raises(ValueError, match="no reviewed rule allows"):
            compare(run, session())


@pytest.mark.parametrize("passes", [1, 2, 3])
@pytest.mark.parametrize("distributed", [False, True])
def test_a_rerun_that_passes_within_three_attempts_counts_once_and_says_so(
    rule: suite.Rerun, passes: int, distributed: bool
) -> None:
    worker = "gw0" if distributed else "local"
    run = failing(session(distributed=distributed), worker=worker)
    run["reruns"] = [attempt(False)] * (passes - 1) + [attempt(True)]
    clean = compare(
        session(distributed=distributed), session(distributed=distributed), workers=2 * distributed
    )
    summary = compare(run, session(distributed=distributed), workers=2 * distributed)
    # Node by node the same results: the test passed, and only the record says it was run again.
    # The statuses are the run's own: its controller said the tests failed.
    statuses = {
        "controller_returncodes",
        "controller_commands",
        "final_sessions",
        "worker_returncodes",
    }
    assert {k: v for k, v in summary.items() if k not in {"reruns", *statuses}} == {
        k: v for k, v in clean.items() if k not in statuses
    }
    assert "reruns" not in clean
    assert summary["reruns"] == [
        {
            "node": FIRST,
            "release": rule.release,
            "reason": rule.reason,
            "attempts": ["failed"] * (passes - 1) + ["passed"],
        },
        None,
    ]


@pytest.mark.parametrize(
    "problem",
    [
        "none",
        "three failed",
        "four",
        "pass then more",
        "failed another way",
        "another test",
        "another source",
        "a warning",
        "on a worker",
        "failed session",
        "a failed attempt's session",
        "a failed attempt's channel",
    ],
)
def test_a_rerun_without_one_full_pass_of_that_test_fails_the_cell(
    rule: suite.Rerun, problem: str
) -> None:
    run = failing(session())
    attempts = [attempt(True)]
    if problem == "none":
        attempts = []
    elif problem == "three failed":
        attempts = [attempt(False) for _ in range(3)]
    elif problem == "four":
        attempts = [attempt(False) for _ in range(3)] + [attempt(True)]
    elif problem == "pass then more":
        attempts = [attempt(True), attempt(True)]
    elif problem == "failed another way":
        attempts = [failing(attempt(True), text=late(line=345)), attempt(True)]
    elif problem == "another test":
        attempts = [attempt(True, SECOND)]
    elif problem == "another source":
        attempts[0]["source"]["python"] = "3.11.14"
    elif problem == "a warning":
        attempts[0]["warnings"] = [WARNING]
    elif problem == "on a worker":
        attempts[0]["reports"] = {"gw0": attempts[0]["reports"]["local"]}
    elif problem == "a failed attempt's session":
        attempts = [attempt(False), attempt(True)]
        attempts[0]["controller_returncode"] = 2
    elif problem == "a failed attempt's channel":
        attempts = [attempt(False), attempt(True)]
        attempts[0]["worker_channel_errors"] = ["local"]
    else:
        attempts[0]["controller_returncode"] = 1
    run["reruns"] = attempts
    with pytest.raises(ValueError) as refused:
        compare(run, session())
    if problem == "three failed":
        assert "each of its 3 attempts" in str(refused.value)


@pytest.mark.parametrize("beside", ["another test", "another way", "teardown"])
def test_any_other_failure_fails_the_cell_however_many_passing_reruns(
    rule: suite.Rerun, beside: str
) -> None:
    run = failing(session())
    if beside == "another test":
        run["reports"]["local"][SECOND] = copy.deepcopy(FAILED)
        run["failures"].append({**run["failures"][0], "node": SECOND})
    elif beside == "another way":
        run["failures"][0]["text"] = late(seen="[0.25]")
    else:
        run["reports"]["local"][FIRST][2][1] = "failed"
    assert suite.rerun_rule(run) is None
    run["reruns"] = [attempt(True)]
    with pytest.raises(ValueError):
        compare(run, session())
    del run["reruns"]
    with pytest.raises(ValueError):
        compare(run, session())


def test_a_failed_run_without_its_attempts_is_refused_as_before(rule: suite.Rerun) -> None:
    run = failing(session())
    assert suite.rerun_rule(run) is rule
    with pytest.raises(ValueError):
        compare(run, session())
    # Nor can a passing run carry attempts.
    passing = session()
    passing["reruns"] = [attempt(True)]
    with pytest.raises(ValueError):
        compare(passing, session())


def test_the_rule_lapses_with_its_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whoever moves the pin removes the rule: the proof will not run with it."""
    from tests.support import older

    compare(session(), session())
    monkeypatch.setattr(older, "LATEST", replace(older.LATEST, version="0.5.3"))
    with pytest.raises(ValueError, match="lapsed"):
        compare(session(), session())
    out = tmp_path / "evidence"
    with pytest.raises(ValueError, match="lapsed"):
        suite.capture(tmp_path / "tag", out, 0)
    assert not out.exists()
    monkeypatch.setattr(suite, "RERUNS", ())
    compare(session(), session())


def test_a_rerun_on_the_template_keeps_the_same_template_and_cohort(rule: suite.Rerun) -> None:
    def on_layout(passed: bool) -> Document:
        found = attempt(passed)
        found["layout"] = {
            "format": "mendari.layout-run/1",
            "template": copy.deepcopy(LAYOUT),
            "whole": False,
            "problems": [],
            "assignments": {FIRST: "ordinary-store"},
            "nodes": {FIRST: on_the_template()["layout"]["nodes"][FIRST]},
            "fixtures": {},
            "declared": {},
        }
        found["children"] = no_children()
        return found

    run = failing(on_the_template())
    run["layout"]["nodes"][FIRST]["outcome"] = "failed"
    run["reruns"] = [on_layout(False), on_layout(True)]
    reference = session(collect=True)
    summary = suite.compare(reference, [run, on_the_template()], workers=0, layout=LAYOUT)
    assert summary["reruns"][0]["attempts"] == ["failed", "passed"]
    for change in (
        {"template": {"sha256": "f" * 64}},
        {"problems": ["a problem"]},
        {"assignments": {FIRST: "subprocess"}},
        {"whole": True},
    ):
        broken = copy.deepcopy(run)
        broken["reruns"][1]["layout"].update(change)
        with pytest.raises(ValueError):
            suite.compare(reference, [broken, on_the_template()], workers=0, layout=LAYOUT)
    for key in ("layout", "children"):
        broken = copy.deepcopy(run)
        del broken["reruns"][1][key]
        with pytest.raises(ValueError):
            suite.compare(reference, [broken, on_the_template()], workers=0, layout=LAYOUT)
    # The run on the stores it makes itself has no layout to keep.
    plain = failing(session())
    plain["reruns"] = [on_layout(True)]
    with pytest.raises(ValueError):
        compare(plain, session())


def test_the_observer_runs_the_named_test_alone_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support import writer_pin

    root = suite.ROOT
    monkeypatch.chdir(root)
    config: Any = SimpleNamespace(
        rootpath=root,
        inipath=root / "pyproject.toml",
        args=[STALLS],
        option=SimpleNamespace(markexpr=writer_pin.DEFAULT_MARKS, keyword=""),
    )
    simulated = SimpleNamespace(
        prefix=str(root / ".venv"),
        executable=str(root / ".venv/bin/python"),
        modules={name: sys.modules[name] for name in ("mendari", "tests.support.writer_pin")},
        version=sys.version,
    )
    monkeypatch.setattr(observe, "sys", simulated)
    with pytest.raises(ValueError, match="default"):
        observe.source(config)
    config.option.previous_suite_rerun = STALLS
    assert observe.source(config)["module"] == "src/mendari/__init__.py"
    config.args = [STALLS, FIRST]
    with pytest.raises(ValueError, match="default"):
        observe.source(config)


def test_a_real_failure_is_run_again_alone_until_it_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One real xdist worker, then the observer's serial runs of the one test. The test fails
    twice in the way the moved rule names, then passes."""
    root = tmp_path / "example"
    root.mkdir()
    (root / "pytest.ini").write_text("[pytest]\naddopts = -q\n")
    (root / "test_example.py").write_text(
        "from pathlib import Path\n"
        "def test_one():\n"
        "    seen = Path(__file__).with_name('seen')\n"
        "    late = [0.2] if seen.exists() and len(seen.read_text()) >= 2 else []\n"
        "    seen.write_text(seen.read_text() + '.' if seen.exists() else '.')\n"
        "    assert max(late, default=0.0) >= 0.1, ('server', late, 80)\n"
        "def test_two(): pass\n"
    )
    # The source is simulated; what pytest itself was asked to run is kept, to be read below.
    (root / "conftest.py").write_text(
        "import json\n"
        "from pathlib import Path\n"
        "import _previous_suite_observer as observer\n"
        "def source(config):\n"
        "    alone = getattr(config.option, 'previous_suite_rerun', '')\n"
        "    with Path(__file__).with_name('asked.jsonl').open('a') as stream:\n"
        "        stream.write(json.dumps([alone, config.args]) + '\\n')\n"
        f"    return {SOURCE!r}\n"
        "observer.source = source\n"
    )
    node = "test_example.py::test_one"
    stalls = reviewed(STALLS)
    signature = stalls.signature.replace(r"tests/test_load_stalls\.py:344", r"test_example\.py:6")
    rule = replace(stalls, node=node, signature=signature)
    monkeypatch.setattr(suite, "RERUNS", (rule,))
    run = subprocess.run

    def local(command: list[str], **options: Any) -> Any:
        return run([sys.executable, *command[1:]], **options)

    monkeypatch.setattr(subprocess, "run", local)
    reference = suite._run(root, tmp_path / "collection.json", 0, postgres=False, collect=True)
    with pytest.raises(ValueError, match="failed or unfinished"):
        suite._run(root, tmp_path / "refused.json", 1, postgres=False)
    (root / "seen").unlink()
    found = suite._run(root, tmp_path / "run-1.json", 1, postgres=False, rerun=True)
    assert suite.rerun_rule(found) is rule
    found["reruns"] = [
        suite._run(
            root, tmp_path / f"run-1.rerun-{n}.json", 0, postgres=False, rerun=True, alone=node
        )
        for n in (1, 2)
    ]
    assert [a["collection"]["selected"] for a in found["reruns"]] == [[node], [node]]
    # Each attempt's pytest was given that test alone, the one shape the observer accepts.
    asked = [json.loads(line) for line in (root / "asked.jsonl").read_text().splitlines()]
    alone = [entry for entry in asked if entry[0]]
    assert alone and all(entry == [node, [node]] for entry in alone)
    results = suite._results(reference, found, 1)
    assert results == {node: PASSED, "test_example.py::test_two": PASSED}
    record = suite.rerun_record(found)
    assert record is not None and record["attempts"] == ["failed", "passed"]
    assert (root / "seen").read_text() == "..."
