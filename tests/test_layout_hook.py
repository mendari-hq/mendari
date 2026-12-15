# SPDX-License-Identifier: Apache-2.0
"""The hook that runs this suite on another release's catalog (`tests/support/layout_hook.py`):
off it is not even loaded, on it every store a test opens starts from the template, and a node
whose opens nobody accounts for fails the run."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core import db
from mendari.errors import MendariError
from mendari.hub.registry import RegistryStore
from tests import conftest
from tests.support import layout_hook as hook
from tests.support import queue_layout

ROOT = Path(__file__).resolve().parents[1]
NODE = "tests/test_example.py::test_one"


def template(folder: Path, **options: Any) -> hook.Template:
    return hook.Template.read(hook.write(folder / "template.json", hook.build(folder, **options)))


@pytest.fixture(params=[0, 1], ids=["zero", "queue"])
def on(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[hook.Hook]:
    """The hook, on for this test alone, with this tree's layout and then the queue's."""
    made = hook.Hook(template(tmp_path, revision=request.param, postgres=conftest.POSTGRES_URL), {})
    made.owner = NODE
    with made.installed():
        yield made


# -- off ------------------------------------------------------------------------------------------


def _python(code: str, **more: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MENDARI_TEST_")}
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env={**env, **more},
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_without_its_variable_the_suite_never_loads_it_and_importing_it_changes_nothing() -> None:
    done = _python(
        "import os, sqlite3, subprocess, sys\n"
        "from tests import conftest\n"
        "assert 'tests.support.layout_hook' not in sys.modules\n"
        "assert 'tests.support.layout_hook' not in conftest.pytest_plugins\n"
        "from mendari.core import db\n"
        "def found():\n"
        "    return ([db.SqliteBackend.__init__, db.SqliteBackend._open,\n"
        "             db.PostgresBackend.__init__, db._checked_layout, db._open_schema,\n"
        "             sqlite3.connect, subprocess.Popen.__init__], dict(os.environ), sys.path[:])\n"
        "before = found()\n"
        "from tests.support import layout_hook\n"
        "assert found() == before and not layout_hook._installed\n"
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("damage", ["digest", "none", "link", "format", "store", "objects"])
def test_a_template_is_the_one_its_digest_names_and_whole(tmp_path: Path, damage: str) -> None:
    document = hook.build(tmp_path)
    if damage == "format":
        document["format"] = "mendari.test-layout/2"
    elif damage == "store":
        del document["stores"]["registry"]
    elif damage == "objects":
        del document["stores"]["engine"]["sqlite"]["objects"][hook.HELD["engine"]]
    named = hook.write(tmp_path / "template.json", document)
    if damage == "digest":
        named = named[:-1] + ("0" if named[-1] != "0" else "1")
    elif damage == "none":
        named = named.partition("#")[0]
    elif damage == "link":
        (tmp_path / "link.json").symlink_to(tmp_path / "template.json")
        named = f"{tmp_path / 'link.json'}#{named.partition('#')[2]}"
    with pytest.raises(ValueError, match="template"):
        hook.Template.read(named)


def test_the_same_tree_writes_the_same_template(tmp_path: Path) -> None:
    for revision in (0, 1):
        assert hook.build(tmp_path, revision=revision) == hook.build(tmp_path, revision=revision)
    zero, queue = (hook.build(tmp_path, revision=n)["stores"] for n in (0, 1))
    assert zero["registry"] == queue["registry"]
    assert (zero["engine"]["layout"], queue["engine"]["layout"]) == (None, "1")
    added = queue["engine"]["sqlite"]["objects"].keys() - zero["engine"]["sqlite"]["objects"]
    assert {key.rsplit(".")[1] for key in added} == {queue_layout.OWNER, queue_layout.AGENT}


# -- on -------------------------------------------------------------------------------------------


def _layout(target: str) -> int | None:
    with AuditStore(target, read_only=True) as store:
        return store._db.layout_revision


@pytest.mark.parametrize("first", ["engine", "registry"])
def test_both_stores_start_on_the_template_in_either_order(
    on: hook.Hook, db_target: str, first: str
) -> None:
    opened = [AuditStore, RegistryStore]
    for store in opened if first == "engine" else reversed(opened):
        with store(db_target) as made:
            assert made.verify()["ok"]
    wanted = on.template.stores["engine"]["layout"]
    assert _layout(db_target) == int(wanted or 0)
    backend = "postgres" if db_target.startswith("postgres") else "sqlite"
    seen = on.nodes[NODE]
    assert seen["prepared"] == 2
    assert seen["opens"] == {
        f"{backend} engine template": 2,
        f"{backend} registry template": 1,
    }
    # What each open read is kept by its catalog, with the writers' marks and the fences.
    both = on.catalogs[f"{backend} engine+registry template"]
    assert both["objects"] == len(on.template.expected(backend, hook.HELD))
    assert [len(kept) for kept in both["marks"].values()] and len(both["triggers"]) >= 2
    assert hook.cohort(seen, None) == ("ordinary-store", None)


def test_a_store_in_memory_is_seeded_on_its_own_connection(on: hook.Hook) -> None:
    with AuditStore(":memory:") as store, AuditStore(":memory:") as other:
        assert store._db.layout_revision == int(on.template.stores["engine"]["layout"] or 0)
        assert store.verify()["ok"] and other.verify()["ok"]
    assert on.nodes[NODE]["opens"] == {"sqlite engine template": 2}
    assert on.nodes[NODE]["prepared"] == 2


def test_a_test_that_needs_its_own_catalog_is_left_alone_and_still_seen(
    on: hook.Hook, tmp_path: Path
) -> None:
    on.names = {NODE: ("absent-database", "Makes the store itself.")}
    with AuditStore(tmp_path / "audit.db") as store:
        assert store._db.layout_revision == 0
    seen = on.nodes[NODE]
    assert (seen["prepared"], seen["opens"]) == (0, {"sqlite engine absent": 1})
    assert hook.cohort(seen, "absent-database") == ("absent-database", None)
    assert hook.cohort(seen, None)[0] == "unclassified"


def test_a_refusal_is_still_the_stores_own(on: hook.Hook, tmp_path: Path) -> None:
    """A database of something else, and a first open the store refuses for its settings."""
    target = tmp_path / "other.db"
    with closing(sqlite3.connect(target)) as other, other:
        other.execute("CREATE TABLE someone (n INTEGER)")
    before = target.read_bytes()
    with pytest.raises(MendariError, match="unexpected objects"):
        AuditStore(target)
    assert target.read_bytes() == before and not on.nodes[NODE]["prepared"]
    assert set(on.nodes[NODE]["opens"]) == {"sqlite engine other"}
    with pytest.raises(MendariError):
        AuditStore("mysql://nowhere/db")
    with pytest.raises(MendariError):
        AuditStore(tmp_path / "missing.db", read_only=True)
    assert not (tmp_path / "missing.db").exists()


def test_a_rows_value_is_no_parameter_and_a_read_of_a_missing_peer_is_no_exception(
    on: hook.Hook, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first rows hold a deployment's own text, run as the store runs them. A command that
    only looks for a registry beside the engine finds the template and no registry."""
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "o'brien.example/a;b--%s/?")
    AuditStore(db_target).close()
    with pytest.raises(MendariError):
        RegistryStore(db_target, read_only=True)
    seen = on.nodes[NODE]
    assert seen["prepared"] == 1 and {key.rsplit(" ")[2] for key in seen["opens"]} == {
        "template",
        "peer",
    }
    assert hook.cohort(seen, None) == ("ordinary-store", None)


def test_a_template_that_does_not_make_what_it_declares_stops_the_test(tmp_path: Path) -> None:
    document = hook.build(tmp_path)
    document["stores"]["engine"]["sqlite"]["statements"].pop()  # the writer's fence
    made, before = hook.Hook(hook.Template(document, "0" * 64), {}), db.SqliteBackend.__init__
    with made.installed(), pytest.raises(ValueError, match="did not make the catalog"):
        AuditStore(tmp_path / "audit.db")
    assert db.SqliteBackend.__init__ is before  # put back


# -- the verdict ----------------------------------------------------------------------------------


def _node(*opens: str, **more: Any) -> dict[str, Any]:
    found = {f"sqlite engine {state}": 1 for state in opens}
    base = {"opens": found, "reads": [], "children": 0, "shared": False, "outcome": "passed"}
    return {**base, **more}


@pytest.mark.parametrize(
    ("node", "named", "cohort"),
    [
        (_node("template"), None, "ordinary-store"),
        (_node(shared=True), None, "ordinary-store"),
        (_node(), None, "no-database"),
        (_node("unreached"), None, "no-database"),
        (_node("template", "other"), None, "unclassified"),
        (_node("mark"), None, "unclassified"),
        (_node("absent"), None, "unclassified"),
        (_node("template", children=1), None, "unclassified"),
        (_node(children=1), None, "unclassified"),
        (_node("absent", "mark"), "historical-mark", "historical-mark"),
        (_node(reads=["mark"]), "historical-mark", "historical-mark"),
        (_node("absent"), "historical-mark", "historical-mark"),  # made, then taken back
        (_node("template"), "historical-mark", "unclassified"),
        (_node("template", "peer"), None, "ordinary-store"),
        (_node("other"), "broken-catalog", "broken-catalog"),
        (_node("template"), "broken-catalog", "unclassified"),
        (_node("absent"), "absent-database", "absent-database"),
        (_node(), "absent-database", "absent-database"),  # refused before any catalog was read
        (_node("template"), "absent-database", "unclassified"),
        (_node("absent"), "exact-schema", "exact-schema"),
        (_node(), "exact-schema", "unclassified"),
        (_node("template", children=2), "subprocess", "subprocess"),
        (_node("template"), "subprocess", "unclassified"),
        (_node(), "no-database", "no-database"),
        (_node("template"), "no-database", "unclassified"),
    ],
)
def test_each_node_is_in_the_one_cohort_its_opens_show(
    node: dict[str, Any], named: str | None, cohort: str
) -> None:
    found, problem = hook.cohort(node, named)
    assert found == cohort
    assert bool(problem) == (cohort == "unclassified")


def test_a_run_accounts_for_every_collected_node_and_every_name() -> None:
    nodes = {"a": _node("template"), "b": _node(outcome="skipped"), "c": _node("absent")}
    names = {"c": ("absent-database", "Makes the store.")}
    verdict = hook.conclude(nodes, ["a", "b", "c"], names, whole=True)
    assert verdict == {
        "cohorts": {"absent-database": 1, "not-run": 1, "ordinary-store": 1},
        "problems": [],
    }
    for selected, named, said in (
        (["a", "b", "c", "d"], names, "no worker reported"),
        (["a", "b", "c", "c"], names, "collected twice"),
        (["a", "b", "c"], {}, "opens on absent"),
        (["a", "b", "c"], {**names, "gone": ("subprocess", "x")}, "named, and not collected"),
        (["a", "b"], {}, "opens outside a collected test"),
    ):
        (problem,) = hook.conclude(nodes, selected, named, whole=True)["problems"]
        assert said in problem
    partial = hook.conclude(
        nodes, ["a", "b", "c"], {**names, "gone": ("subprocess", "x")}, whole=False
    )
    assert not partial["problems"]


def test_the_named_nodes_are_unique_explained_and_include_the_reviewed_inventory(
    tmp_path: Path,
) -> None:
    from tests.support.e6_fixture_inventory import REVIEW

    names = hook.declared()
    assert {row.node for row in REVIEW} <= names.keys()
    group = {"cohort": "subprocess", "reason": "Starts a process.", "nodes": [NODE]}
    path = tmp_path / "cohorts.json"
    for groups in (
        [group, group],
        [{**group, "nodes": [REVIEW[0].node]}],
        [{**group, "reason": " "}],
        [{**group, "cohort": "ordinary-store"}],
        [{**group, "nodes": []}],
        [{**group, "note": "also"}],
    ):
        path.write_text(json.dumps(groups))
        with pytest.raises(ValueError, match="cohort"):
            hook.declared(path)
    path.write_text(json.dumps([group]))
    assert hook.declared(path)[NODE] == ("subprocess", "Starts a process.")


def test_a_python_child_is_told_from_any_other() -> None:
    for command in ([sys.executable, "-c", ""], ["/x/bin/mendari", "log"], "python3.12 -m x"):
        assert hook.starts_python(command), command
    for command in (["git", "status"], ["bash", "python.sh"], ["docker", "run", "python"], [], ""):
        assert not hook.starts_python(command), command


# -- a run of pytest ------------------------------------------------------------------------------

AUDIT = "tests/test_audit.py::test_confirming_is_not_an_override[sqlite]"
REGISTRY = "tests/test_registry.py::test_a_signed_agent_is_published_once_and_read_back[sqlite]"


@pytest.mark.parametrize("workers", ["-n0", "-n1"])
def test_ordinary_tests_pass_on_a_template_and_fail_on_one_that_breaks_a_writer(
    tmp_path: Path, workers: str
) -> None:
    """The negative control: with a required column no writer fills, an ordinary test fails."""
    for broken in (False, True):
        folder = tmp_path / str(broken)
        folder.mkdir()
        report = folder / "report.json"
        named = hook.write(folder / "template.json", hook.build(folder, revision=1, broken=broken))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MENDARI_", "PYTEST_"))}
        done = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                workers,
                "-p",
                "no:cacheprovider",
                "--basetemp",
                str(folder / "run"),
                AUDIT,
                REGISTRY,
            ],
            cwd=ROOT,
            env={**env, hook.ENV: named, hook.REPORT: str(report)},
            capture_output=True,
            text=True,
            timeout=180,
        )
        found = json.loads(report.read_bytes())
        assert found["template"]["sha256"] == named.rpartition("#")[2]
        assert found["nodes"].keys() == {AUDIT, REGISTRY}
        assert not found["whole"]
        if broken:
            # The store refuses the catalog. The registry's, which nothing broke, still passes.
            assert done.returncode == pytest.ExitCode.TESTS_FAILED
            assert "layout mismatch" in done.stdout and "1 passed" in done.stdout
            assert found["nodes"][AUDIT]["outcome"] == "failed"
        else:
            assert done.returncode == 0, done.stdout
            assert found["cohorts"] == {"ordinary-store": 2} and not found["problems"]
            assert found["prepared"] == 2


def test_a_wrong_template_stops_the_run_before_any_test(tmp_path: Path) -> None:
    done = _python(
        "import pytest; raise SystemExit(pytest.main(['-q', '-n0', '-p', 'no:cacheprovider', "
        f"{AUDIT!r}]))",
        **{hook.ENV: f"{tmp_path / 'none.json'}#{'0' * 64}"},
    )
    assert done.returncode == pytest.ExitCode.USAGE_ERROR
    assert "layout template" in done.stdout + done.stderr
