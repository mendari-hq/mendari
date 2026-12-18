# SPDX-License-Identifier: Apache-2.0
"""The hook that runs this suite on another release's catalog (`tests/support/layout_hook.py`):
off it is not even loaded, on it every store a test opens starts from the template, and a node
whose opens nobody accounts for fails the run."""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core import db, preflight
from mendari.core.audit import ENGINE_SCHEMA
from mendari.errors import MendariError
from mendari.hub.registry import RegistryStore
from tests import conftest
from tests.support import layout_hook as hook
from tests.support import queue_layout
from tests.support.released import execute, postgres

ROOT = Path(__file__).resolve().parents[1]
NODE = "tests/test_example.py::test_one"


def template(folder: Path, **options: Any) -> hook.Template:
    return hook.Template.read(hook.write(folder / "template.json", hook.build(folder, **options)))


@pytest.fixture(params=[0], ids=["zero"])
def on(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[hook.Hook]:
    """The hook, on for this test alone, with this tree's layout: `/6` has only revision 0, which
    holds the queue's two indexes (revision 1 is the `/5` catalog this release migrates from)."""
    made = hook.Hook(template(tmp_path, revision=request.param, postgres=conftest.POSTGRES_URL), {})
    made.owner = NODE
    with made.installed():
        yield made


# -- off ------------------------------------------------------------------------------------------


def _python(code: str, *args: str, **more: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MENDARI_TEST_")}
    return subprocess.run(
        [sys.executable, "-c", code, *args],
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
    """Revision 0 is what this release makes, the queue's two indexes included (`/6`). Revision 1
    is the `/5` catalog at its layout revision 1, which this release migrates from: the same
    objects, the writer's fence at 5, and the store's own marks for it."""
    from mendari.core.layout import manifests

    for revision in (0, 1):
        assert hook.build(tmp_path, revision=revision) == hook.build(tmp_path, revision=revision)
    zero, queue = (hook.build(tmp_path, revision=n)["stores"] for n in (0, 1))
    assert zero["registry"] == queue["registry"]
    assert zero["engine"]["mark"] == ENGINE_SCHEMA.mark == "mendari-engine/6"
    assert (zero["engine"]["layout"], queue["engine"]["layout"]) == (None, "1")
    assert queue["engine"]["mark"] == "mendari-engine/5"
    own = zero["engine"]["sqlite"]["objects"]
    assert {queue_layout.OWNER, queue_layout.AGENT} <= {key.rsplit(".")[-1] for key in own}
    for backend in ("sqlite",):
        before = queue["engine"][backend]["objects"]
        assert before == dict(manifests()[backend, "mendari-engine/5", 1].objects)
        assert before.keys() == own.keys()
        changed = {key for key in own if own[key] != before[key]}
        assert changed == {"trigger audit_events.audit_events_writer"}
    with pytest.raises(ValueError, match="revision"):
        hook.build(tmp_path, revision=2)


# -- on -------------------------------------------------------------------------------------------


def _layout(target: str) -> int | None:
    with AuditStore(target, read_only=True) as store:
        return store._db.layout_revision


@pytest.mark.parametrize("first", ["engine", "registry"])
def test_both_stores_start_on_the_template_in_either_order(
    on: hook.Hook, db_target: str, first: str
) -> None:
    from collections import Counter

    from scripts import previous_suite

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
    both = next(
        v for k, v in on.catalogs.items() if k.startswith(f"{backend} engine+registry template ")
    )
    assert both["objects"] == len(on.template.expected(backend, hook.HELD))
    assert [len(kept) for kept in both["marks"].values()] and len(both["triggers"]) >= 2
    assert hook.cohort(seen, None) == ("ordinary-store", None)
    # The two stores share rate_limits. Reconcile the union, including both sets of fences.
    previous_suite._catalogs(on.catalogs, on.template.summary(), Counter(seen["catalogs"]))


def test_a_store_in_memory_is_seeded_on_its_own_connection(on: hook.Hook) -> None:
    with AuditStore(":memory:") as store, AuditStore(":memory:") as other:
        assert store._db.layout_revision == int(on.template.stores["engine"]["layout"] or 0)
        assert store.verify()["ok"] and other.verify()["ok"]
    assert on.nodes[NODE]["opens"] == {"sqlite engine template": 2}
    assert on.nodes[NODE]["prepared"] == 2


def test_mounted_child_evidence_belongs_to_both_stores_and_one_launch(tmp_path: Path) -> None:
    parent = hook.Hook(template(tmp_path), {})
    parent.owner = NODE
    request = parent.child_request()
    target = tmp_path / "child.db"
    with hook.mounted_child(request) as evidence:
        AuditStore(target).close()
        RegistryStore(target).close()
    record = evidence["record"]
    assert record["prepared"] == 2
    assert record["opens"] == {"sqlite engine template": 1, "sqlite registry template": 1}
    changes: list[dict[str, Any]] = [
        {"ticket": "wrong"},
        {"template": "0" * 64},
        {"catalogs": {}},
        {"record": {**record, "opens": {"sqlite engine template": 1}}},
        {"record": {**record, "reads": ["own"]}},
    ]
    for changed in changes:
        with pytest.raises(ValueError, match="child"):
            parent.accept_child(request, {**evidence, **changed})
    parent.accept_child(request, evidence)
    assert parent.nodes[NODE]["opens"] == record["opens"]
    assert parent.nodes[NODE]["prepared"] == 2
    assert parent.nodes[NODE]["observed_children"] == 1
    with pytest.raises(ValueError, match="child"):
        parent.accept_child(request, evidence)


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


def test_a_repeated_exception_does_not_leave_the_observer_walking_in_circles() -> None:
    class Repeated(Exception):
        seen = False

        @property
        def sqlite_errorcode(self) -> None:
            assert not self.seen, "the classifier revisited an exception"
            self.seen = True

    error = Repeated()
    error.__cause__ = error
    assert not hook._unreadable(error)


def test_a_file_that_is_no_database_is_not_taken_for_one_nothing_read(
    on: hook.Hook, tmp_path: Path
) -> None:
    """The store reads it and SQLite says what it is, before any catalog is checked. A missing
    file, or one another connection holds, says nothing of a catalog."""
    nothing, torn, held = (tmp_path / name for name in ("nothing.db", "torn.db", "held.db"))
    nothing.write_bytes(b"not a db" * 1000)
    for path in (torn, held):
        AuditStore(path).close()
    raw = torn.read_bytes()
    torn.write_bytes(raw[:100] + b"x" * 4000 + raw[4100:])  # its header, then no page of one
    for path in (nothing, torn):
        for read_only in (False, True):
            on.owner = f"{path.name} {read_only}"
            with pytest.raises((sqlite3.DatabaseError, MendariError)):
                AuditStore(path, read_only=read_only)
            seen = on.nodes[on.owner]
            assert seen["opens"] == {"sqlite engine unreadable": 1}
            assert hook.cohort(seen, None) == ("unclassified", "opens on unreadable")
            assert hook.cohort(seen, "broken-catalog") == ("broken-catalog", None)
    on.owner = "neither"
    with pytest.raises(MendariError):
        AuditStore(tmp_path / "missing.db", read_only=True)
    with closing(sqlite3.connect(held, isolation_level=None)) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        # Exercise a genuine refusal without spending the full minute allowed for migrations.
        with db.within(time.monotonic() + 2), pytest.raises(MendariError):
            AuditStore(held)
        holder.execute("ROLLBACK")
    assert on.nodes["neither"]["opens"] == {"sqlite engine unreached": 2}
    assert hook.cohort(on.nodes["neither"], None) == ("no-database", None)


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


def test_a_preflight_s_reading_is_judged_as_an_open_is(on: hook.Hook, db_target: str) -> None:
    """The preflight holds the store's check by name. It is read through the hook like the rest."""
    AuditStore(db_target).close()
    on.owner = reader = "tests/test_example.py::test_two"
    preflight.inspect_database(db_target, expected=preflight.SETS["engine"])
    assert set(on.nodes[reader]["reads"]) <= hook.ON_TEMPLATE and on.nodes[reader]["reads"]
    assert hook.cohort(on.nodes[reader], None) == ("ordinary-store", None)
    execute(db_target, "CREATE INDEX e6_more ON decisions (id)")
    preflight.inspect_database(db_target, expected=preflight.SETS["engine"])
    seen = on.nodes[reader]
    assert "other" in seen["reads"] and not seen["opens"]
    assert hook.cohort(seen, None) == ("unclassified", "reads other")


def test_a_valid_migration_catalog_cannot_hide_an_empty_serving_one(on: hook.Hook) -> None:
    """One open checks two URLs. Only the direct URL gets the template."""
    with (
        conftest.postgres_target() as serving,
        conftest.postgres_target() as direct,
        pytest.raises(MendariError, match="direct and serving layouts"),
    ):
        AuditStore(serving, migrate_url=direct)
    seen = on.nodes[NODE]
    assert seen["opens"] == {"postgres engine template": 1}
    assert hook.cohort(seen, None) == ("unclassified", "reads absent")


def test_the_product_open_is_still_measured_apart_from_fixture_preparation(tmp_path: Path) -> None:
    from mendari.core import failpoints
    from tests.support import round_trips
    from tests.test_record_write import at_the_lock

    with conftest.postgres_target() as target:
        layout = template(tmp_path, postgres=conftest.POSTGRES_URL)
        observer = hook.Hook(layout, {})
        counter = round_trips.install()
        try:
            with observer.installed(), counter.measure() as measured, AuditStore(target) as store:
                # A second store opens before a writer has taken the lock. Its fixture
                # uses a third connection while the outer session is still opening.
                other = at_the_lock(lambda: AuditStore(target).close())
                with (
                    failpoints.install({"db.session.open": other}),
                    counter.measure() as nested,
                    store._db.session(exclusive=True, reads="SELECT 1 AS one") as session,
                ):
                    assert session.opened and session.opened["one"] == 1
                    assert len(session.all("SELECT 2 AS two")) == 1
        finally:
            round_trips.uninstall()
    opened, reopened = [s for s in measured.sessions if s.kind == round_trips.OPEN]
    objects = len(layout.expected("postgres", ["engine"]))
    for actual in (opened, reopened):
        assert actual.key == "mendari.core.audit._base:_Base.__init__ [open]"
        assert actual.exclusive and actual.entered and actual.statements == 0
        assert objects <= actual.rows_under_lock < objects * 2
    (outer,) = [s for s in nested.sessions if s.kind == round_trips.EXCLUSIVE]
    assert (outer.opening_rows, outer.rows, outer.statements) == (1, 1, 1)
    assert nested.outside > 0
    assert nested.round_trips == nested.outside + sum(s.round_trips for s in nested.sessions)
    assert measured.outside > nested.outside


def test_every_module_that_holds_the_stores_check_by_name_is_wrapped() -> None:
    """One that imports it and is not in `hook.READERS` would read catalogs unseen."""
    holders = {
        "mendari." + ".".join(path.relative_to(ROOT / "src/mendari").with_suffix("").parts)
        for path in (ROOT / "src/mendari").rglob("*.py")
        if "_checked_layout" in path.read_text(encoding="utf-8")
    }
    assert holders == set(hook.READERS)


@pytest.fixture(params=["", "nullable"], ids=["zero", "column"])
def own(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[hook.Hook]:
    """The hook on this tree's layout, and on a template of this mark with one column more: there
    what this release makes itself is not the template."""
    layout = template(tmp_path, column=request.param, postgres=conftest.POSTGRES_URL)
    made = hook.Hook(layout, {})
    made.owner = NODE
    with made.installed():
        yield made


def test_a_catalog_this_release_makes_itself_is_told_from_any_other(
    own: hook.Hook, db_target: str
) -> None:
    """What a Python child leaves: this release's own layout, not the template and not damage."""
    on = own
    on.names = {NODE: ("absent-database", "Makes the store itself, as a child would.")}
    AuditStore(db_target).close()
    on.owner = reader = "tests/test_example.py::test_two"
    AuditStore(db_target).close()
    backend = "postgres" if postgres(db_target) else "sqlite"
    mine = dict(on.template.own[backend, "engine"])
    made = "template" if mine == on.template.stores["engine"][backend]["objects"] else "own"
    assert made == ("own" if "e6_nullable" in json.dumps(on.template.stores) else "template")
    assert on.nodes[reader]["opens"] == {f"{backend} engine {made}": 1}
    # With its peer there too, whose marks an open does not read.
    on.owner = NODE
    RegistryStore(db_target).close()
    on.owner = reader
    AuditStore(db_target).close()
    assert on.nodes[reader]["opens"] == {f"{backend} engine {made}": 2}
    execute(db_target, "CREATE INDEX e6_more ON decisions (id)")
    with pytest.raises(MendariError):
        AuditStore(db_target)
    assert on.nodes[reader]["opens"][f"{backend} engine other"] == 1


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
    base = {"opens": found, "reads": [], "prepared": 0, "children": 0, "fixtures": []}
    return {**base, "outcome": "passed", **more}


@pytest.mark.parametrize(
    ("node", "named", "cohort"),
    [
        (_node("template"), None, "ordinary-store"),
        (_node(reads=["template", "peer"]), None, "ordinary-store"),
        (_node(), None, "no-database"),
        (_node("unreached"), None, "no-database"),
        (_node("unreadable"), None, "unclassified"),
        (_node("unreadable"), "broken-catalog", "broken-catalog"),
        (_node("unreadable", children=1), "subprocess", "unclassified"),
        (_node("template", "other"), None, "unclassified"),
        (_node("mark"), None, "unclassified"),
        (_node("absent"), None, "unclassified"),
        (_node("own"), None, "unclassified"),
        (_node("template", reads=["other"]), None, "unclassified"),
        (_node(reads=["mark"]), None, "unclassified"),
        (_node(reads=["absent"]), None, "unclassified"),
        (_node("template", children=1), None, "unclassified"),
        (_node(children=1), None, "unclassified"),
        (_node("absent", "mark"), "historical-mark", "historical-mark"),
        (_node(reads=["mark"]), "historical-mark", "historical-mark"),
        (_node("absent"), "historical-mark", "historical-mark"),  # made, then taken back
        (_node("template"), "historical-mark", "unclassified"),
        (_node("template", "peer"), None, "ordinary-store"),
        (_node("other"), "broken-catalog", "broken-catalog"),
        (_node("template"), "broken-catalog", "unclassified"),
        (_node("absent", "own"), "broken-catalog", "unclassified"),
        (_node("absent"), "absent-database", "absent-database"),
        (_node(), "absent-database", "absent-database"),  # refused before any catalog was read
        (_node("template"), "absent-database", "unclassified"),
        (_node("absent"), "exact-schema", "exact-schema"),
        (_node(), "exact-schema", "unclassified"),
        (_node("template", children=2), "subprocess", "subprocess"),
        (_node("template"), "subprocess", "unclassified"),
        (_node("own", children=1), "subprocess", "unclassified"),
        (_node("other", children=1), "subprocess", "unclassified"),
        (_node("absent", children=1), "subprocess", "unclassified"),
        (_node("mark", children=1), "subprocess", "unclassified"),
        (_node("template", reads=["other"], children=1), "subprocess", "unclassified"),
        (_node(reads=["own"], children=1), "subprocess", "unclassified"),
        (_node("own", "template", children=1), "subprocess", "unclassified"),
        (_node(), "no-database", "no-database"),
        (_node("template"), "no-database", "unclassified"),
        (_node(reads=["template"]), "no-database", "unclassified"),
        (_node(children=1), "no-database", "unclassified"),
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
        "assignments": {"a": "ordinary-store", "b": "not-run", "c": "absent-database"},
        "problems": [],
    }
    for selected, named, said in (
        (["a", "b", "c", "d"], names, "no worker reported"),
        (["a", "b", "c", "c"], names, "collected twice"),
        (["a", "b", "c"], {}, "opens on absent"),
        (["a", "b", "c"], {**names, "gone": ("subprocess", "x")}, "named, and not collected"),
        (["a", "b"], {}, "outside a collected test"),
    ):
        (problem,) = hook.conclude(nodes, selected, named, whole=True)["problems"]
        assert said in problem
    partial = hook.conclude(
        nodes, ["a", "b", "c"], {**names, "gone": ("subprocess", "x")}, whole=False
    )
    assert not partial["problems"]


def test_two_workers_cannot_both_claim_the_same_test() -> None:
    worker = {"selected": ["a"], "catalogs": {}, "nodes": {"a": _node("template")}}
    with pytest.raises(ValueError, match="two workers"):
        hook.merge([worker, worker])


def test_a_successful_open_must_leave_a_catalog_read() -> None:
    from mendari.core.audit import ENGINE_SCHEMA

    observer = hook.Hook(hook.Template({"stores": {}}, "0" * 64), {})
    observer.owner = NODE
    with observer._open("sqlite", ENGINE_SCHEMA, False):
        pass
    for reason in [None, "exact-schema", "no-database"]:
        assert hook.cohort(observer.record(), reason)[0] == "unclassified"
    observer.owner = "refused"
    with pytest.raises(OSError), observer._open("sqlite", ENGINE_SCHEMA, False):
        raise OSError("refused before the catalog")
    assert observer.record()["opens"] == {"sqlite engine unreached": 1}


def test_a_shared_open_counts_even_if_the_test_later_skips() -> None:
    fixture = "fixture x::shared"
    nodes = {
        "a": _node(fixtures=[fixture], outcome="skipped"),
        "b": _node(fixtures=[fixture]),
        fixture: _node("other"),
    }
    found = hook.conclude(nodes, ["a", "b"], {"b": ("broken-catalog", "Damage.")}, whole=True)
    assert found["problems"] == ["a: opens on other"]


SHARED = "fixture tests/test_example.py::shared"


@pytest.mark.parametrize(
    ("fixture", "cohort", "said"),
    [
        (_node("template"), "ordinary-store", None),
        (_node("other"), "unclassified", "opens on other"),
        (_node(reads=["other"]), "unclassified", "reads other"),
        (_node(children=1), "unclassified", "starts a Python process"),
    ],
)
def test_what_a_shared_fixture_did_is_judged_in_each_test_that_used_it(
    fixture: dict[str, Any], cohort: str, said: str | None
) -> None:
    """And in no other, whichever worker's copy of the fixture did it, and through another."""
    outer = "fixture tests/test_example.py::outer"
    first = {
        "selected": ["a", "b", "c"],
        "catalogs": {},
        "nodes": {"a": _node(fixtures=[SHARED]), SHARED: _node(prepared=1), "b": _node()},
    }
    second = {
        "selected": ["a", "b", "c"],
        "catalogs": {},
        "nodes": {
            "c": _node(fixtures=[outer]),
            outer: _node(fixtures=[SHARED]),
            SHARED: {**fixture, "prepared": 2},
        },
    }
    seen = hook.merge([first, second])
    for key in ("opens", "reads", "children"):
        assert seen["nodes"][SHARED][key] == fixture[key]
    assert seen["nodes"][SHARED]["prepared"] == 3
    found = hook.conclude(seen["nodes"], seen["selected"], {}, whole=True)
    expected = {cohort: 2, "no-database": 1}
    assert found["cohorts"] == expected
    assert found["problems"] == ([f"a: {said}", f"c: {said}"] if said else [])


@pytest.mark.parametrize("record", [_node("other"), _node(reads=["other"]), _node(children=1)])
def test_what_nothing_collected_accounts_for_is_a_problem(record: dict[str, Any]) -> None:
    """A fixture no test reported using, or the collection itself."""
    for owner in (SHARED, "collection"):
        (problem,) = hook.conclude({"a": _node(), owner: record}, ["a"], {}, whole=True)["problems"]
        assert problem.startswith(f"{owner}: opens or children outside a collected test")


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
        [{**group, "cohort": "child-catalog"}],
        [{**group, "nodes": []}],
        [{**group, "note": "also"}],
    ):
        path.write_text(json.dumps(groups))
        with pytest.raises(ValueError, match="cohort"):
            hook.declared(path)
    path.write_text(json.dumps([group]))
    assert hook.declared(path)[NODE] == ("subprocess", "Starts a process.")


def test_every_name_is_a_test_of_the_default_suite(tmp_path: Path) -> None:
    """A renamed or re-parametrized test leaves a name nobody runs. Collecting the files that
    hold named tests finds it here, in any run, without the hook. No test's name depends on the
    database's address, so one collection says it for both."""
    named = set(hook.declared())
    files = sorted({node.partition("::")[0] for node in named})
    done = _python(
        "import sys, pytest\n"
        "class Seen:\n"
        "    def pytest_collection_finish(self, session):\n"
        "        with open(sys.argv[1], 'w', encoding='utf-8') as out:\n"
        "            out.writelines(ascii(item.nodeid) + '\\n' for item in session.items)\n"
        "raise SystemExit(pytest.main(['--collect-only', '-qq', '-n0', '-p', 'no:cacheprovider',\n"
        "                              *sys.argv[2:]], plugins=[Seen()]))\n",
        str(listed := tmp_path / "nodes"),
        *files,
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    found = {ast.literal_eval(line) for line in listed.read_text(encoding="utf-8").splitlines()}
    assert not named - found


def test_a_python_child_is_told_from_any_other(tmp_path: Path) -> None:
    script = tmp_path / "step.sh"
    script.write_text('# python here\nset -e\nif true; then\n  mendari check "$1"\nfi\n')
    quiet = tmp_path / "quiet.sh"
    quiet.write_text("# python\ndocker run python mendari migrate\necho python\n")
    tool = tmp_path / "tool"
    tool.write_text(f"#!{sys.executable}\nprint()\n")
    for command in (
        [sys.executable, "-c", ""],
        ["/x/bin/mendari", "log"],
        "python3.12 -m x",
        ["sh", "-c", f"{sys.executable} -c 'main()' | head -c 1"],
        ["/bin/bash", "-ec", "cd /x && A=1 'python' x.py"],
        ["bash", "--norc", "-o", "pipefail", str(script), "x"],
        ["sh", "-c", 'run=("$MENDARI" eval)'],
        ["uv", "run", "--offline", "python", "x.py"],
        ["env", "-i", "A=1", "mendari", "log"],
        ["timeout", "5", "nice", "pytest"],
        ["bash", "-c", "/usr/bin/env A=1 python -m mendari"],
        ["sh", "-c", "cd /tmp && uv run --offline --frozen python test.py"],
        ["sh", "-c", "nohup timeout 5 python3 -m pytest"],
        ["sh", "-c", "xargs python"],
        # An option's value is no command, whatever the option is.
        ["uv", "--directory", "/x", "run", "python", "a.py"],
        ["uv", "run", "--project", "/x", "python", "a.py"],
        ["uv", "run", "--with", "foo", "--extra=x", "python", "a.py"],
        ["uv", "run", "--extra", "x", "pytest"],
        ["uv", "run", "--frozen", "a.py"],
        ["uv", "run", "-m", "a"],
        ["uv", "tool", "run", "pytest"],
        ["stdbuf", "-o", "L", "python", "a"],
        ["env", "-C", "/x", "python"],
        ["env", "-u", "A", "B=1", "--", "python"],
        ["env", "-S", "python a.py"],
        ["env", "-iS", "A='b c' python a.py"],
        ["env", "--split-string=python a.py"],
        ["xargs", "-I", "{}", "python", "{}"],
        ["timeout", "--foreground", "5", "python"],
        ["timeout", "-k", "5", "--signal", "KILL", "9", "python"],
        ["nice", "-n", "5", "python"],
        ["sh", "-c", "uv run --extra x python a.py"],
        ["sh", "-c", "env -S 'python a.py'"],
        ["sh", "-c", "timeout 5 \\\n  python a.py"],
        [str(tool)],
        ["env", str(tool)],
    ):
        assert hook.starts_python(command), command
    for command in (
        ["git", "status"],
        ["bash", "python.sh"],
        ["bash", str(quiet)],
        ["sh", "-c", "docker run python; echo mendari"],
        ["sh", "-c", "env A=1 docker run python; echo pytest"],
        ["sh", "-c", 'docker run "$MENDARI"; "$MENDARI_IMAGE" x'],
        ["sh", "-c", "# in the image (`python -m mendari`)\necho"],
        ["docker", "run", "python"],
        ["git", "log", "python"],
        ["uv", "lock"],
        ["uv", "pip", "install", "pytest"],
        ["uv", "--offline", "add", "pytest"],
        ["uv", "run", "docker", "run", "python"],
        ["uv", "run", "--extra", "x", "docker", "run", "python"],
        ["env", "-u", "A", "docker", "run", "python"],
        ["env", "-S", "docker run python"],
        ["env", "-S"],
        ["timeout", "-k", "5", "9", "docker", "run", "python"],
        ["xargs", "-I", "{}", "docker", "run", "python"],
        ["xargs"],
        [str(quiet)],
        [],
        "",
    ):
        assert not hook.starts_python(command), command
    # A stub in Python's place is what it is, where the child would look for it.
    tools = tmp_path / "tools"
    tools.mkdir()
    for named, text in (("mendari", "#!/bin/sh\necho\n"), ("pytest", f"#!{sys.executable}\n")):
        (tools / named).write_text(text)
        (tools / named).chmod(0o755)
    assert not hook.starts_python(["bash", str(script)], path=str(tools))
    assert not hook.starts_python([str(tools / "mendari"), "log"])
    assert hook.starts_python(["sh", "-c", "pytest -q"], path=str(tools))


def test_other_process_apis_are_observed_only_during_the_run() -> None:
    # Simulated audit events. No command is executed.
    observer = hook.Hook(hook.Template({"stores": {}}, "0" * 64), {})
    for running in (False, True):
        observer.running = running
        observer.audit("os.system", (b"env A=1 python3 script.py",))
        observer.audit("os.posix_spawn", (sys.executable, [sys.executable, "-c", ""], {}))
        observer.audit("os.posix_spawn", ("/bin/echo", ["echo", "python"], {}))
        assert observer.record()["children"] == (2 if running else 0)


# -- a run of pytest ------------------------------------------------------------------------------

AUDIT = "tests/test_audit.py::test_confirming_is_not_an_override[sqlite]"
REGISTRY = "tests/test_registry.py::test_a_signed_agent_is_published_once_and_read_back[sqlite]"


def _run(
    folder: Path, named: str, *options: str, database: str = ""
) -> tuple[subprocess.CompletedProcess[str], Any]:
    report = folder / "report.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MENDARI_", "PYTEST_"))}
    if database:
        env["MENDARI_TEST_DATABASE_URL"] = database
        env["MENDARI_TEST_POSTGRES"] = os.environ.get("MENDARI_TEST_POSTGRES", "")
    path = {"PYTHONPATH": os.pathsep.join([str(folder), env.get("PYTHONPATH", "")])}
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "--basetemp",
            str(folder / "run"),
            *options,
        ],
        cwd=ROOT,
        env={**env, **path, hook.ENV: named, hook.REPORT: str(report)},
        capture_output=True,
        text=True,
        timeout=180,
    )
    found = json.loads(report.read_bytes())
    assert found["template"]["sha256"] == named.rpartition("#")[2]
    assert not found["whole"]
    return done, found


@pytest.mark.parametrize("workers", ["-n0", "-n1"])
def test_ordinary_tests_pass_on_a_template(tmp_path: Path, workers: str) -> None:
    named = hook.write(tmp_path / "template.json", hook.build(tmp_path))
    done, found = _run(tmp_path, named, workers, AUDIT, REGISTRY)
    assert done.returncode == 0, done.stdout
    assert found["nodes"].keys() == {AUDIT, REGISTRY}
    assert found["cohorts"] == {"ordinary-store": 2} and not found["problems"]
    assert found["prepared"] == 2


# Cases of tests whose other cases make a catalog of their own. These open the queue's as it is.
QUEUE = [
    "tests/test_queue_pages.py::"
    "test_pending_pages_keep_the_original_order_feedback_and_filters[None-queue-a-six]",
    "tests/test_workflow_run_decisions.py::"
    "test_a_read_only_store_refuses_before_workflow_run_rows_or_providers[sqlite-3]",
]
COLD = (
    "tests/test_client_bounds.py::test_a_cold_start_with_one_bound_off_keeps_the_other_on_the_client"
    "[server-statement_s-pg_advisory_xact_lock-1.0]"
)


def test_a_case_that_makes_no_catalog_of_its_own_runs_on_the_template(tmp_path: Path) -> None:
    """Their exemption covered every case of the test, and hid these from the queue's layout."""
    url = conftest.POSTGRES_URL
    nodes = [*QUEUE, *([COLD] if url else [])]
    named = hook.write(tmp_path / "template.json", hook.build(tmp_path, postgres=url))
    done, found = _run(tmp_path, named, "-n0", *nodes, database=url)
    assert done.returncode == 0, done.stdout
    assert found["assignments"] == dict.fromkeys(nodes, "ordinary-store")
    assert all(found["nodes"][node]["prepared"] for node in nodes)


# A reader that knows the template's layout, as a careless release's reviewed manifest might: this
# release's own catalog check then lets the added column by, and only a writer can notice it.
ACCEPTS = """
import json, os
from dataclasses import replace
from types import MappingProxyType
from mendari.core import layout

path = os.environ["MENDARI_TEST_LAYOUT"].rpartition("#")[0]
with open(path, encoding="utf-8") as source:
    stores = json.load(source)["stores"]
known = dict(layout.manifests())
for store in stores.values():
    for backend in ("sqlite", "postgres"):
        if backend in store:
            key = (backend, store["mark"], 0)
            known[key] = replace(known[key], objects=MappingProxyType(store[backend]["objects"]))
layout.manifests = lambda: known
"""


@pytest.mark.parametrize("column", ["required", "nullable"])
@pytest.mark.parametrize("accepted", [False, True], ids=["refused", "accepted"])
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_only_a_column_a_writer_must_fill_breaks_an_insert(
    tmp_path: Path, column: str, accepted: bool, backend: str
) -> None:
    """The negative control, and what each half of it shows. A column the reader does not know is
    refused at the open whatever it is: that is the layout check, and says nothing of a writer.
    Where the reader accepts the layout, a nullable column changes nothing and a required one
    with no default fails the writer's own INSERT."""
    database = conftest.POSTGRES_URL if backend == "postgres" else ""
    if backend == "postgres" and not database:
        pytest.skip("set MENDARI_TEST_DATABASE_URL for the Postgres insert control")
    (tmp_path / "accepts.py").write_text(ACCEPTS, encoding="utf-8")
    named = hook.write(
        tmp_path / "template.json", hook.build(tmp_path, column=column, postgres=database)
    )
    plugin = ["-p", "accepts"] if accepted else []
    audit, registry = (node.replace("[sqlite]", f"[{backend}]") for node in (AUDIT, REGISTRY))
    done, found = _run(tmp_path, named, "-n0", *plugin, audit, registry, database=database)
    if accepted and column == "nullable":
        assert done.returncode == 0, done.stdout
        assert found["cohorts"] == {"ordinary-store": 2} and not found["problems"]
        return
    # The registry's store, whose tables nothing changed, still passes.
    assert done.returncode == pytest.ExitCode.TESTS_FAILED and "1 passed" in done.stdout
    assert found["nodes"][audit]["outcome"] == "failed"
    refused = "layout mismatch" in done.stdout
    inserted = (
        "NOT NULL constraint failed: decisions.e6_required"
        if backend == "sqlite"
        else 'null value in column "e6_required"'
    ) in done.stdout
    assert (refused, inserted) == (not accepted, accepted), done.stdout


def test_a_shared_fixture_s_children_reads_and_opens_reach_the_tests_that_use_it(
    tmp_path: Path,
) -> None:
    """A real run, on two workers: a module's fixture and one it needs start a Python child and
    read a damaged store, in its setup and in its teardown. A test beside them used neither."""
    (tmp_path / "test_shared.py").write_text(
        """
import subprocess, sys
import pytest
from mendari import AuditStore
from mendari.core import db
from mendari.core.audit import ENGINE_SCHEMA
from mendari.errors import MendariError
from tests.support.released import execute

@pytest.fixture(scope="module")
def child():
    subprocess.run([sys.executable, "-c", ""], check=True)

@pytest.fixture(scope="module")
def served(child):
    return 1

@pytest.fixture(scope="module", params=["whole", "damaged"])
def stored(request, tmp_path_factory):
    path = str(tmp_path_factory.mktemp("stored") / "audit.db")
    AuditStore(path).close()
    if request.param == "damaged":
        execute(path, "CREATE INDEX e6_more ON decisions (id)")
    yield path
    if request.param == "damaged":
        with pytest.raises(MendariError):
            db.found_version(path, ENGINE_SCHEMA)

@pytest.mark.parametrize("n", [0, 1])
def test_child(served, n): pass

def test_stored(stored): pass

def test_alone(): pass
"""
    )
    named = hook.write(tmp_path / "template.json", hook.build(tmp_path))
    done, found = _run(
        tmp_path,
        named,
        "-n2",
        "-p",
        "tests.conftest",
        "--dist=load",
        f"--rootdir={tmp_path}",
        str(tmp_path / "test_shared.py"),
    )
    assert "5 passed" in done.stdout, done.stdout
    assert done.returncode == pytest.ExitCode.TESTS_FAILED
    assert found["cohorts"] == {"no-database": 1, "ordinary-store": 1, "unclassified": 3}
    assert found["problems"] == [
        "test_shared.py::test_child[0]: starts a Python process",
        "test_shared.py::test_child[1]: starts a Python process",
        "test_shared.py::test_stored[damaged]: reads other",
    ]


def test_a_cached_dynamic_fixture_is_still_a_dependency_of_every_user(tmp_path: Path) -> None:
    (tmp_path / "test_dynamic.py").write_text(
        """
import os, subprocess, sys
import multiprocessing
import pytest

@pytest.fixture(scope="session")
def command():
    subprocess.run([sys.executable, "-c", ""], check=True)

@pytest.fixture(scope="module")
def lookup(request):
    return request.getfixturevalue("command")

def test_first(command): pass
def test_second(lookup): pass
def test_third(lookup): pass
def test_alone(): pass
def test_process():
    process = multiprocessing.get_context("spawn").Process(target=os.getcwd)
    process.start()
    process.join(timeout=10)
    assert process.exitcode == 0
"""
    )
    named = hook.write(tmp_path / "template.json", hook.build(tmp_path))
    done, found = _run(
        tmp_path,
        named,
        "-n0",
        "-p",
        "tests.conftest",
        f"--rootdir={tmp_path}",
        str(tmp_path / "test_dynamic.py"),
    )
    assert "5 passed" in done.stdout, done.stdout
    assert done.returncode == pytest.ExitCode.TESTS_FAILED
    assert found["problems"] == [
        f"test_dynamic.py::test_{case}: starts a Python process"
        for case in ("first", "process", "second", "third")
    ]


def test_a_wrong_template_stops_the_run_before_any_test(tmp_path: Path) -> None:
    done = _python(
        "import pytest; raise SystemExit(pytest.main(['-q', '-n0', '-p', 'no:cacheprovider', "
        f"{AUDIT!r}]))",
        **{hook.ENV: f"{tmp_path / 'none.json'}#{'0' * 64}"},
    )
    assert done.returncode == pytest.ExitCode.USAGE_ERROR
    assert "layout template" in done.stdout + done.stderr
