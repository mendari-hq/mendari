# SPDX-License-Identifier: Apache-2.0
"""The hook that runs this whole suite on a catalog the next release made (ADR-0040, "Proof
and rollback"). Off unless `MENDARI_TEST_LAYOUT` names a template and its digest
(`<file>#<sha256>`): `tests/conftest.py` does not import this module otherwise, and importing
it changes nothing.

A template is DDL and data about it, never code: each store's statements, its writer mark, its
layout revision and the hash of every object they make, by backend. With one, a store that is
opened for writing where there is none is first made from the template, by this hook, before
the store's own code reads the catalog: in the SQLite file, in the store's own in-memory
connection, or in the Postgres schema. The store then opens what it finds, as it would open a
database the next release had expanded. Its own code supplies the rows that depend on settings
(a log's origin), so nothing else of the store is replaced.

Some tests need an empty, an older, a damaged or an exact catalog. `tests/support/
layout_cohorts.json` and the reviewed list of `e6_fixture_inventory.py` name each with a reason,
and the hook prepares nothing there. Every catalog a store reads is compared with the template
whichever the test, so at the end of the run each collected node is in one cohort:

- `ordinary-store`: it opened stores, each on the template;
- `no-database`: it opened none;
- `historical-mark`, `broken-catalog`, `absent-database`, `exact-schema`, `subprocess`: it is
  named, and it did what its cohort says.

Any other open, a name that is not collected, is there twice or no longer does what its cohort
says, fails the run. A child process is outside: it runs on the catalog it makes itself.

Write a template with `uv run python -m tests.support.layout_hook --revision 1 --out FILE`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import uuid
from collections import Counter
from collections.abc import Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from tests.support.previous_suite import digest

if TYPE_CHECKING:
    from mendari.core.db import Baseline, SchemaRead, Session

ENV = "MENDARI_TEST_LAYOUT"
REPORT = "MENDARI_TEST_LAYOUT_REPORT"  # where the run's report is written, a new file
FORMAT = "mendari.test-layout/1"
LIMIT = 4 << 20
COHORTS_FILE = Path(__file__).with_name("layout_cohorts.json")
# The table that says a store is there, by the store's short name.
HELD = {"engine": "table settings", "registry": "table hub_meta"}
KINDS = {
    "historical": "historical-mark",
    "broken": "broken-catalog",
    "absent": "absent-database",
    "exact-schema": "exact-schema",
    "subprocess": "subprocess",
    "no-database": "no-database",
}
# The cohorts whose tests make the catalog they need: the hook leaves their stores alone.
OWN_CATALOG = {"historical-mark", "broken-catalog", "absent-database", "exact-schema"}
NAMED = OWN_CATALOG | {"subprocess", "no-database"}
# What an open with no exception may find: the template, the other store alone on it where the
# open only reads (a command that looks whether a registry is there), or nothing read at all.
ON_TEMPLATE = {"template", "peer", "unreached"}
Document = dict[str, Any]
# Taken before a test can replace them.
_sqlite_connect = sqlite3.connect


# -- the template ---------------------------------------------------------------------------------


class Template:
    """A template, checked whole before any store is made from it."""

    def __init__(self, document: Document, sha256: str) -> None:
        self.document = document
        self.sha256 = sha256
        self.stores: dict[str, Document] = document["stores"]

    @classmethod
    def read(cls, named: str) -> Template:
        path, _, sha256 = named.rpartition("#")
        if not path or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError(f"{ENV} is a template's file, # and its SHA-256")
        source = Path(path)
        if source.is_symlink() or not source.is_file() or source.stat().st_size > LIMIT:
            raise ValueError("missing, linked or oversized layout template")
        raw = source.read_bytes()
        if hashlib.sha256(raw).hexdigest() != sha256:
            raise ValueError("the layout template is not the one its digest names")
        document = json.loads(raw)
        if (
            set(document) != {"format", "stores"}
            or document["format"] != FORMAT
            or set(document["stores"]) != set(HELD)
        ):
            raise ValueError("not a layout template")
        for name, store in document["stores"].items():
            if set(store) - {"postgres"} != {"mark", "layout", "sqlite"} or not all(
                set(store[backend]) == {"statements", "objects"}
                and HELD[name] in store[backend]["objects"]
                and all(isinstance(line, str) for line in store[backend]["statements"])
                for backend in ("sqlite", "postgres")
                if backend in store
            ):
                raise ValueError("incomplete layout template")
        return cls(document, sha256)

    def expected(self, backend: str, stores: Iterable[str]) -> dict[str, str]:
        """The whole catalog of a database that holds these stores and nothing else."""
        objects: dict[str, str] = {}
        for store in stores:
            objects.update(self.stores[store][backend]["objects"])
        return objects

    def summary(self) -> Document:
        """What a report says of it: digests, never a statement."""
        return {
            "sha256": self.sha256,
            "stores": {
                f"{name}-{backend}": {
                    "mark": store["mark"],
                    "layout": store["layout"],
                    "objects": len(store[backend]["objects"]),
                    "catalog_sha256": digest(store[backend]["objects"]),
                    "triggers": _triggers(store[backend]["objects"]),
                }
                for name, store in self.stores.items()
                for backend in ("sqlite", "postgres")
                if backend in store
            },
        }


def _triggers(objects: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in objects.items() if key.startswith("trigger ")}


def _store(baseline: Baseline) -> str:
    return baseline.name.removeprefix("mendari-")


def present(objects: Iterable[str]) -> list[str]:
    held = set(objects)
    return [store for store, table in HELD.items() if table in held]


# -- making a store from it -----------------------------------------------------------------------


def _catalog(session: Session) -> dict[str, str]:
    from mendari.core.layout_catalog import POSTGRES_CATALOG, SQLITE_CATALOG, census

    sql = SQLITE_CATALOG if session.kind == "sqlite" else POSTGRES_CATALOG
    return census(session.kind, session.all(sql))


def make(template: Template, session: Any, baseline: Baseline, first_rows: Any) -> bool:
    """The store's schema from the template, in the caller's transaction, where the database is
    empty or holds only the other store as the template has it. Whether it was made."""
    store, backend = _store(baseline), session.kind
    found = _catalog(session)
    peers = present(found)
    if store in peers or found != template.expected(backend, peers):
        return False
    wanted = template.stores[store]
    # On the connection, as a store runs its DDL: a value that holds `?` or `%` is no parameter.
    for statement in [*wanted[backend]["statements"], *first_rows(session, None, None)]:
        session.connection.execute(statement)
    rows = {"schema": wanted["mark"]}
    if wanted["layout"] is not None:
        rows["layout"] = wanted["layout"]
    for key, value in rows.items():
        session.all(
            f"INSERT INTO {baseline.table} ({baseline.key}, value) VALUES (?, ?)", (key, value)
        )
    if _catalog(session) != template.expected(backend, [*peers, store]):
        raise ValueError("the layout template did not make the catalog it declares")
    return True


def _in_sqlite(
    template: Template, connection: sqlite3.Connection, baseline: Baseline, first_rows: Any
) -> bool:
    from mendari.core.db import SqliteSession

    previous = connection.row_factory
    connection.row_factory = sqlite3.Row
    connection.execute("BEGIN IMMEDIATE")
    made = False
    try:
        made = make(template, SqliteSession(connection, exclusive=True), baseline, first_rows)
    finally:
        connection.execute("COMMIT" if made else "ROLLBACK")
        connection.row_factory = previous
    return made


def _in_postgres(
    template: Template, url: str, lock_key: int, baseline: Baseline, first_rows: Any
) -> bool:
    import psycopg
    from psycopg.rows import dict_row

    from mendari.core.db import PostgresSession

    with psycopg.connect(
        url, autocommit=True, row_factory=dict_row, prepare_threshold=None, connect_timeout=10
    ) as connection:
        connection.execute("BEGIN")
        made = False
        try:
            # The store's own schema lock, so two first opens make it once. A test that holds
            # it on purpose is let through: the store then waits for it itself.
            held = connection.execute(
                "SELECT pg_try_advisory_xact_lock(%s) AS held", (lock_key,)
            ).fetchone()
            if held and held["held"]:
                session = PostgresSession(connection, exclusive=True)
                made = make(template, session, baseline, first_rows)
        finally:
            connection.execute("COMMIT" if made else "ROLLBACK")
    return made


# -- what each open found -------------------------------------------------------------------------


def state(template: Template, backend: str, baseline: Baseline, read: SchemaRead) -> str:
    """What a store's own reading of the catalog says, beside the template. `peer`: the other
    store alone is there, on the template."""
    store = _store(baseline)
    here = present(read.objects)
    marks = read.metadata.get(baseline.table, {})
    wanted = template.stores[store]
    if store in here and marks.get("schema") not in (None, wanted["mark"]):
        return "mark"
    if read.objects != template.expected(backend, here):
        return "other"
    if store not in here:
        return "peer" if here else "absent"
    same = marks.get("schema") == wanted["mark"] and marks.get("layout") == wanted["layout"]
    return "template" if same else "other"


def cohort(node: Document, named: str | None) -> tuple[str, str | None]:
    """A node's one cohort, and why it cannot be in it."""
    opens: dict[str, int] = node["opens"]
    states = {key.rsplit(" ", 1)[1] for key in node["opens"]}
    seen = states | set(node["reads"])
    stores = sum(count for key, count in opens.items() if not key.endswith(" unreached"))
    if named is None:
        if odd := sorted(states - ON_TEMPLATE):
            return "unclassified", "opens on " + ", ".join(odd)
        if node["children"]:
            return "unclassified", "starts a Python process"
        return ("ordinary-store" if stores or node["shared"] else "no-database"), None
    wrong = {
        # Its store is made on no template: it opens the older mark, or only makes the store it
        # then takes back.
        "historical-mark": not seen & {"mark", "absent"},
        "broken-catalog": not seen & {"other", "mark"},
        # A command may refuse a file that is not there before it reads any catalog.
        "absent-database": bool(seen) and not seen & {"absent", "peer"},
        "exact-schema": not stores and not node["reads"],
        "subprocess": not node["children"],
        "no-database": bool(stores),
    }[named]
    if wrong:
        saw = ", ".join(sorted(seen)) or "nothing"
        return "unclassified", f"named {named}, and saw {saw} and {node['children']} children"
    return named, None


def declared(path: Path = COHORTS_FILE) -> dict[str, tuple[str, str]]:
    """Every named node, its cohort and its reason. Twice, or with no reason, is an error."""
    from tests.support.e6_fixture_inventory import REVIEW

    rows = [(row.node, KINDS[row.kind], row.reason) for row in REVIEW]
    for group in json.loads(path.read_bytes()):
        if set(group) != {"cohort", "reason", "nodes"} or not group["nodes"]:
            raise ValueError("incomplete cohort")
        rows += [(node, group["cohort"], group["reason"]) for node in group["nodes"]]
    found: dict[str, tuple[str, str]] = {}
    for node, name, reason in rows:
        if node in found or name not in NAMED or not reason.strip():
            raise ValueError(f"duplicate, unknown or unexplained cohort: {node}")
        found[node] = (name, reason)
    return found


def conclude(
    nodes: Mapping[str, Document],
    selected: Sequence[str],
    names: Mapping[str, tuple[str, str]],
    *,
    whole: bool,
) -> Document:
    """Each collected node in one cohort. `whole`: the run collected the whole default suite,
    so a name it did not collect is stale."""
    problems = []
    if len(selected) != len(set(selected)):
        problems.append("a node was collected twice")
    cohorts: dict[str, list[str]] = {}
    for node in selected:
        name, _ = names.get(node, (None, ""))
        record = nodes.get(node)
        if record is None:
            problems.append(f"{node}: no worker reported it")
            continue
        if record["outcome"] == "skipped" and not record["opens"]:
            # Nothing of it ran, so nothing is claimed of it, not even that it needs no database.
            cohorts.setdefault("not-run", []).append(node)
            continue
        found, problem = cohort(record, name)
        cohorts.setdefault(found, []).append(node)
        if problem:
            problems.append(f"{node}: {problem}")
    if whole:
        problems += [f"{node}: named, and not collected" for node in names.keys() - set(selected)]
    strays = nodes.keys() - set(selected)
    problems += [
        f"{node}: opens outside a collected test" for node in strays if _astray(nodes[node])
    ]
    return {
        "cohorts": {name: len(found) for name, found in sorted(cohorts.items())},
        "problems": sorted(problems),
    }


def _astray(record: Document) -> bool:
    """A collection's, or a shared fixture's, opens count too: each on the template."""
    return any(key.rsplit(" ", 1)[1] not in ON_TEMPLATE for key in record["opens"])


# -- the plugin -----------------------------------------------------------------------------------

_CHILD = re.compile(r"(?:python|pypy|mendari|uvicorn|pytest)[0-9.]*")


def starts_python(command: Any) -> bool:
    """Whether a program a test starts is a Python of this project: it may open a store."""
    if isinstance(command, str):  # a shell's whole line
        command = command.split()
    first = command if isinstance(command, (bytes, os.PathLike)) else next(iter(command), "")
    return _CHILD.fullmatch(os.path.basename(os.fsdecode(first))) is not None


class Hook:
    """One process of a run: prepares its stores and keeps what each open found."""

    def __init__(self, template: Template, names: Mapping[str, tuple[str, str]]) -> None:
        self.template = template
        self.names = names
        self.owner = "collection"  # a node, or a fixture wider than a test
        self.nodes: dict[str, Document] = {}
        self.catalogs: dict[str, Document] = {}
        self.selected: list[str] = []
        self.opening = threading.local()
        self.guard = threading.Lock()
        self.running = False

    def record(self, owner: str | None = None) -> Document:
        return self.nodes.setdefault(
            owner or self.owner,
            {
                "opens": {},
                "reads": [],
                "prepared": 0,
                "children": 0,
                "shared": False,
                "outcome": "passed",
            },
        )

    def prepares(self) -> bool:
        return self.names.get(self.owner, ("", ""))[0] not in OWN_CATALOG

    # What the stores do, seen from around their own methods.

    def _read(self, backend: str, baseline: Baseline, read: SchemaRead) -> None:
        found = state(self.template, backend, baseline, read)
        here = present(read.objects)
        sha256 = digest(dict(read.objects)) if found in ("mark", "other") else found
        key = f"{backend} {'+'.join(here) or 'nothing'} {sha256}"
        with self.guard:
            if key not in self.catalogs:
                self.catalogs[key] = {
                    "catalog_sha256": digest(dict(read.objects)),
                    "objects": len(read.objects),
                    "marks": {
                        # A test may plant any words as a mark. Only a writer's own are kept.
                        table: [
                            value
                            if re.fullmatch(r"mendari-[a-z]+/[0-9]+|[0-9]{1,9}", value)
                            else "?"
                            for _, value in sorted(rows.items())
                        ]
                        for table, rows in sorted(read.metadata.items())
                    },
                    "triggers": sorted(_triggers(read.objects).values()),
                    "reads": 0,
                }
            self.catalogs[key]["reads"] += 1
            if getattr(self.opening, "found", None) is None:
                # Outside an open: a preflight or a command that only looks.
                record = self.record()
                if found not in record["reads"]:
                    record["reads"].append(found)
            else:
                self.opening.found.append(found)

    @contextmanager
    def _open(self, backend: str, baseline: Baseline, read_only: bool) -> Iterator[None]:
        outer = getattr(self.opening, "found", None)
        self.opening.found = []
        try:
            yield
        finally:
            found = self.opening.found or ["unreached"]
            self.opening.found = outer
            # The reading the open rested on: the last, under its schema lock. One that writes
            # would have made its store there, so a peer alone is no template to it.
            last = "absent" if found[-1] == "peer" and not read_only else found[-1]
            key = f"{backend} {_store(baseline)} {last}"
            with self.guard:
                opens = self.record()["opens"]
                opens[key] = opens.get(key, 0) + 1

    def _prepared(self, make: Any) -> None:
        """Made now or not at all: whatever the store itself would refuse, it still refuses."""
        from mendari.errors import MendariError

        try:
            made = make()
        except (MendariError, sqlite3.Error, OSError):
            return
        except Exception as error:
            if type(error).__module__.partition(".")[0] == "psycopg":
                return
            raise
        if made:
            with self.guard:
                self.record()["prepared"] += 1

    @contextmanager
    def installed(self) -> Iterator[None]:
        from mendari.core import db

        hook = self
        checked, sqlite_init = db._checked_layout, db.SqliteBackend.__init__
        sqlite_open, postgres_init = db.SqliteBackend._open, db.PostgresBackend.__init__

        def checked_layout(
            backend: str, baseline: Baseline, read: SchemaRead, **options: Any
        ) -> Any:
            hook._read(backend, baseline, read)
            return checked(backend, baseline, read, **options)

        def opened_sqlite(self: db.SqliteBackend, path: str, **options: Any) -> None:
            with hook._open("sqlite", options["baseline"], bool(options.get("read_only"))):
                sqlite_init(self, path, **options)

        def opening_sqlite(
            self: db.SqliteBackend,
            schema: str,
            migration: Any,
            baseline: Baseline,
            migrate: bool,
            first_rows: Any,
        ) -> None:
            def in_file() -> bool:
                with closing(_sqlite_connect(self.path, timeout=1, isolation_level=None)) as own:
                    return _in_sqlite(hook.template, own, baseline, first_rows)

            def in_memory() -> bool:
                assert self._memory is not None
                return _in_sqlite(hook.template, self._memory, baseline, first_rows)

            if hook.prepares():
                hook._prepared(in_file if self._memory is None else in_memory)
            sqlite_open(self, schema, migration, baseline, migrate, first_rows)

        def opened_postgres(
            self: db.PostgresBackend, url: str, migrate_url: str | None = None, **options: Any
        ) -> None:
            baseline = options["baseline"]

            def in_schema() -> bool:
                return _in_postgres(
                    hook.template,
                    migrate_url or url,
                    options["lock_key"],
                    baseline,
                    options.get("first_rows", lambda *_: ()),
                )

            read_only = bool(options.get("read_only"))
            with hook._open("postgres", baseline, read_only):
                if hook.prepares() and not read_only:
                    hook._prepared(in_schema)
                postgres_init(self, url, migrate_url, **options)

        with (
            patch.object(db, "_checked_layout", checked_layout),
            patch.object(db.SqliteBackend, "__init__", opened_sqlite),
            patch.object(db.SqliteBackend, "_open", opening_sqlite),
            patch.object(db.PostgresBackend, "__init__", opened_postgres),
        ):
            yield

    def audit(self, event: str, args: tuple[Any, ...]) -> None:
        if self.running and event == "subprocess.Popen" and starts_python(args[1] or args[0]):
            self.record()["children"] += 1

    # What pytest does.

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.selected = [item.nodeid for item in session.items]
        # A pytest a test starts is its own run, on its own catalogs.
        os.environ.pop(ENV, None)
        os.environ.pop(REPORT, None)
        self.running = True

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> Generator[None, Any, Any]:
        previous, self.owner = self.owner, item.nodeid
        record = self.record()
        try:
            return (yield)
        finally:
            self.owner = previous
            # A store a module's fixture opened serves each test that asks for the fixture.
            definitions = item._fixtureinfo.name2fixturedefs  # type: ignore[attr-defined]
            record["shared"] = any(
                self.nodes.get(_fixture(definition), {}).get("opens")
                for found in definitions.values()
                for definition in found
            )

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef: pytest.FixtureDef[Any]) -> Generator[None, Any, Any]:
        if fixturedef.scope == "function":
            return (yield)
        previous, self.owner = self.owner, _fixture(fixturedef)
        try:
            return (yield)
        finally:
            self.owner = previous

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.outcome != "passed" and report.nodeid in self.nodes:
            self.nodes[report.nodeid]["outcome"] = report.outcome

    def seen(self) -> Document:
        return {"selected": self.selected, "nodes": self.nodes, "catalogs": self.catalogs}


def _fixture(definition: Any) -> str:
    return f"fixture {definition.baseid}::{definition.argname}"


class Run:
    """The whole run: every process's hook, and the verdict at its end."""

    def __init__(self, hook: Hook, report: str) -> None:
        self.hook = hook
        self.report = report
        self.workers: dict[str, Document] = {}

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: Any) -> None:
        seen = getattr(node, "workeroutput", {}).get("layout_hook")
        if seen is not None:
            self.workers[node.workerinput["workerid"]] = json.loads(seen)

    def merged(self) -> Document:
        if not self.workers:
            return self.hook.seen()
        first, *others = self.workers.values()
        merged: Document = {"selected": first["selected"], "nodes": {}, "catalogs": {}}
        for seen in (first, *others):
            if seen["selected"] != first["selected"]:
                raise ValueError("the workers collected different tests")
            for owner, record in seen["nodes"].items():
                held = merged["nodes"].setdefault(owner, record)
                if held is not record:  # a shared fixture, or the collection, of two workers
                    for key, count in record["opens"].items():
                        held["opens"][key] = held["opens"].get(key, 0) + count
            for key, catalog in seen["catalogs"].items():
                held = merged["catalogs"].setdefault(key, catalog)
                if held is not catalog:
                    held["reads"] += catalog["reads"]
        return merged

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        from tests.support import writer_pin

        config = session.config
        if hasattr(config, "workerinput"):
            config.workeroutput["layout_hook"] = json.dumps(self.hook.seen())  # type: ignore[attr-defined]
            return
        if config.option.collectonly:
            return
        seen = self.merged()
        whole = writer_pin.whole_run(config)
        found = conclude(seen["nodes"], seen["selected"], self.hook.names, whole=whole)
        opens: Counter[str] = Counter()
        for record in seen["nodes"].values():
            opens.update(record["opens"])
        document = {
            "format": "mendari.layout-run/1",
            "template": self.hook.template.summary(),
            "whole": whole,
            "opens": dict(sorted(opens.items())),
            "prepared": sum(record["prepared"] for record in seen["nodes"].values()),
            **found,
            "catalogs": dict(sorted(seen["catalogs"].items())),
            "nodes": {node: seen["nodes"].get(node) for node in seen["selected"]},
        }
        if self.report:
            with Path(self.report).open("x") as out:
                json.dump(document, out, indent=1, sort_keys=True)
        problems = found["problems"]
        lines = [
            f"layout template {self.hook.template.sha256[:12]}: {document['prepared']} stores made "
            f"from it, {sum(opens.values())} opens, nodes {found['cohorts']}",
            *problems[:20],
        ]
        if len(problems) > 20:
            lines.append(f"and {len(problems) - 20} more")
        reporter = config.pluginmanager.get_plugin("terminalreporter")
        for line in lines:
            if reporter is not None:
                reporter.write_line(line, red=bool(problems))
            else:
                print(line, file=sys.stderr)
        if problems and session.exitstatus == 0:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


_installed: list[Any] = []


def pytest_configure(config: pytest.Config) -> None:
    """Only a session that named a template loads this plugin (`tests/conftest.py`)."""
    try:
        template = Template.read(os.environ[ENV])
    except (ValueError, KeyError) as error:
        raise pytest.UsageError(f"{ENV}: {error}") from None
    if os.environ.get("MENDARI_TEST_DATABASE_URL") and any(
        "postgres" not in store for store in template.stores.values()
    ):
        raise pytest.UsageError(f"{ENV}: the template has no Postgres catalog")
    hook = Hook(template, declared())
    config.pluginmanager.register(hook, "layout-hook")
    config.pluginmanager.register(Run(hook, os.environ.get(REPORT, "")), "layout-run")
    sys.addaudithook(hook.audit)
    context = hook.installed()
    context.__enter__()
    _installed.append(context)


def pytest_unconfigure() -> None:
    while _installed:
        _installed.pop().__exit__(None, None, None)


# -- writing a template ---------------------------------------------------------------------------


def _recorded(target: str, open_store: Any) -> tuple[Baseline, list[str]]:
    """The statements a store's own code makes its schema with, seen as it runs them."""
    from mendari.core import db

    original = db._open_schema
    seen: list[tuple[Baseline, list[str]]] = []

    def recording(
        session: Any, kind: str, baseline: Any, statements: Any, *a: Any, **k: Any
    ) -> Any:
        fence = db._fence_statements(kind, baseline)
        seen.append((baseline, [line.strip() for line in [*statements, *fence]]))
        return original(session, kind, baseline, statements, *a, **k)

    with patch.object(db, "_open_schema", recording):
        open_store(target).close()
    (made,) = seen
    return made


def _objects(target: str, statements: Sequence[str] = ()) -> dict[str, str]:
    """The catalog at `target`, after any statement more."""
    from mendari.core import db
    from tests.support.released import execute

    if statements:
        execute(target, *statements)
    with db.schema_snapshot(target) as session:
        return _catalog(session)


BROKEN = "ALTER TABLE decisions ADD COLUMN e6_required TEXT NOT NULL"


@contextmanager
def _scratch(url: str, folder: Path) -> Iterator[str]:
    """An empty database: a file, or a Postgres schema dropped afterwards."""
    if not url:
        yield str(folder / f"{uuid.uuid4().hex}.db")
        return
    import psycopg

    schema = f"layout_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
        try:
            yield f"{url}{'&' if '?' in url else '?'}options=-csearch_path%3D{schema}"
        finally:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


def build(folder: Path, *, revision: int = 0, broken: bool = False, postgres: str = "") -> Document:
    """This tree's stores as a template: revision 0 is what it makes, 1 adds the queue layout.
    `broken`: with a required column no writer fills, which every ordinary test must notice."""
    from mendari import AuditStore
    from mendari.hub.registry import RegistryStore
    from tests.support import queue_layout

    if revision not in (0, 1):
        raise ValueError("unknown layout revision")
    stores: Document = {}
    for backend, url in (("sqlite", ""), *([("postgres", postgres)] if postgres else [])):
        for name, open_store in (("engine", AuditStore), ("registry", RegistryStore)):
            with _scratch(url, folder) as target:
                baseline, statements = _recorded(target, open_store)
                added = []
                if name == "engine":
                    added += list(queue_layout.indexes(target)) if revision else []
                    added += [BROKEN] if broken else []
                stores.setdefault(
                    name,
                    {
                        "mark": baseline.mark,
                        "layout": "1" if revision and name == "engine" else None,
                    },
                )[backend] = {
                    "statements": [*statements, *added],
                    "objects": _objects(target, added),
                }
    return {"format": FORMAT, "stores": stores}


def write(path: Path, document: Document) -> str:
    """Write a new template, and the name `MENDARI_TEST_LAYOUT` takes."""
    raw = (json.dumps(document, indent=1, sort_keys=True) + "\n").encode()
    with path.open("xb") as out:
        out.write(raw)
    return f"{path}#{hashlib.sha256(raw).hexdigest()}"


def main() -> None:
    import tempfile

    parser = argparse.ArgumentParser(description="Write a layout template of this tree's stores.")
    parser.add_argument("--revision", type=int, default=0, choices=(0, 1))
    parser.add_argument("--broken", action="store_true", help="the negative control")
    parser.add_argument("--out", type=Path, required=True, help="a new file")
    args = parser.parse_args()
    # The Postgres catalog too, where the suite's test database is configured.
    url = os.environ.get("MENDARI_TEST_DATABASE_URL", "").strip()
    with tempfile.TemporaryDirectory() as folder:
        document = build(Path(folder), revision=args.revision, broken=args.broken, postgres=url)
    print(write(args.out.resolve(), document))


if __name__ == "__main__":
    main()
