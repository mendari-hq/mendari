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
and the hook prepares nothing there. Each time a store's code checks a catalog (`READERS`), in
an open or out of one (a preflight, `migrate --check`), what it read is compared with the
template, whichever the test. What a fixture wider than a test did counts in each test that used
it. At the end of the run each collected node is in one cohort:

- `ordinary-store`: it read catalogs, each on the template;
- `no-database`: it read none;
- `historical-mark`, `broken-catalog`, `absent-database`, `exact-schema`: it is named, and it
  read the kind of catalog its cohort says;
- `subprocess`: it is named, it started a Python process, and every observed read must still be
  on the template. There is no exception for a store a child made.

Any other catalog read, a name that is not collected, is there twice or no longer does what its
cohort says, fails the run.

The mounted fixture workers return their reads over the same pipe as their results. Standalone
commands tested with a shared store get the prepared database itself. For other children the
hook records only the launch. `starts_python` sees the command line the test runs: Python or
one of this project's commands, behind a known wrapper (`env`, `uv run`), in a shell's `-c` text
or script, or a program whose first line names Python. It does not see what a program started in
turn runs (a script's script, a stub that stands for `docker`), or a command a shell takes from a
variable. The hook also observes Python's process API directly for multiprocessing spawns.

Write a template with `uv run python -m tests.support.layout_hook --out FILE` (`--revision 1`:
the `/5` catalog at its layout revision 1, the one this release migrates from).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import sys
import threading
import uuid
from collections import Counter
from collections.abc import Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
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
# open only reads (a command that looks whether a registry is there), or nothing read at all: no
# such file, a server or a lock that did not answer, a refused setting. A file SQLite says is
# damaged, or no database, is `unreadable`, which is none of these.
ON_TEMPLATE = {"template", "peer", "unreached"}
# The modules that hold the stores' check of a catalog (`_checked_layout`) by name.
READERS = ("mendari.core.db", "mendari.core.preflight")
Document = dict[str, Any]
# Taken before a test can replace them.
_sqlite_connect = sqlite3.connect
_open = open


# -- the template ---------------------------------------------------------------------------------


class Template:
    """A template, checked whole before any store is made from it."""

    def __init__(self, document: Document, sha256: str, reference: str = "") -> None:
        self.document = document
        self.sha256 = sha256
        self.reference = reference
        self.stores: dict[str, Document] = document["stores"]
        self.own = _own(self.stores)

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
        return cls(document, sha256, f"{source.resolve()}#{sha256}")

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
            "combined": {
                backend: _catalog_summary(self.expected(backend, HELD))
                for backend in ("sqlite", "postgres")
                if all(backend in store for store in self.stores.values())
            },
            "stores": {
                f"{name}-{backend}": {
                    "mark": store["mark"],
                    "layout": store["layout"],
                    **_catalog_summary(store[backend]["objects"]),
                }
                for name, store in self.stores.items()
                for backend in ("sqlite", "postgres")
                if backend in store
            },
        }


def _own(stores: Mapping[str, Document]) -> dict[tuple[str, str], Mapping[str, str]]:
    """What this release makes itself at the template's marks, by backend and store."""
    from mendari.core.layout import manifests

    known = manifests()
    return {
        (backend, name): known[backend, store["mark"], 0].objects
        for name, store in stores.items()
        for backend in ("sqlite", "postgres")
        if (backend, store["mark"], 0) in known
    }


def _triggers(objects: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in objects.items() if key.startswith("trigger ")}


def _catalog_summary(objects: Mapping[str, str]) -> Document:
    return {
        "objects": len(objects),
        "catalog_sha256": digest(dict(objects)),
        "triggers": _triggers(objects),
    }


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
    from tests.support.round_trips import layout_connection

    with (
        psycopg.connect(
            url, autocommit=True, row_factory=dict_row, prepare_threshold=None, connect_timeout=10
        ) as connection,
        layout_connection(connection),
    ):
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
    store alone is there, on the template. `own`: every store there is as this release makes it
    itself, which is not how the template has it."""
    store = _store(baseline)
    here = present(read.objects)
    marks = read.metadata.get(baseline.table, {})
    wanted = template.stores[store]
    if store in here and marks.get("schema") not in (None, wanted["mark"]):
        return "mark"
    if read.objects != template.expected(backend, here):
        mine = store in here and marks.get("schema") == wanted["mark"]
        return "own" if mine and _is_own(template, backend, here, read) else "other"
    for peer in here:
        # A read may include both sets of marks. A valid catalog does not repair a wrong mark.
        seen = read.metadata.get(HELD[peer].partition(" ")[2])
        if seen is not None:
            expected = template.stores[peer]
            if seen.get("schema") != expected["mark"] or seen.get("layout") != expected["layout"]:
                return "other"
    if store not in here:
        return "peer" if here else "absent"
    same = marks.get("schema") == wanted["mark"] and marks.get("layout") == wanted["layout"]
    return "template" if same else "other"


def _is_own(template: Template, backend: str, here: Sequence[str], read: SchemaRead) -> bool:
    """An open reads its own store's marks and not its peer's, whose objects say enough."""
    objects: dict[str, str] = {}
    for store in here:
        marks = read.metadata.get(HELD[store].partition(" ")[2])
        if marks and (marks.get("schema") != template.stores[store]["mark"] or "layout" in marks):
            return False
        objects.update(template.own.get((backend, store), {}))
    return dict(read.objects) == objects


def _states(record: Document) -> set[str]:
    return {key.rsplit(" ", 1)[1] for key in record["opens"]}


def _off(record: Document, allowed: set[str]) -> str:
    """The catalogs a node read that are none of `allowed`."""
    opens, reads = sorted(_states(record) - allowed), sorted(set(record["reads"]) - allowed)
    said = [f"opens on {', '.join(opens)}"] if opens else []
    return "; ".join([*said, *([f"reads {', '.join(reads)}"] if reads else [])])


def cohort(node: Document, named: str | None) -> tuple[str, str | None]:
    """A node's one cohort, and why it cannot be in it. `node` holds what its shared fixtures
    did too (`with_fixtures`)."""
    seen = _states(node) | set(node["reads"])
    if "unobserved" in seen:
        return "unclassified", "a successful open did not report a catalog"
    stores = bool(seen - {"unreached"})
    if named is None:
        if odd := _off(node, ON_TEMPLATE):
            return "unclassified", odd
        if node["children"]:
            return "unclassified", "starts a Python process"
        return ("ordinary-store" if stores else "no-database"), None
    wrong = {
        # Its store is made on no template: it opens the older mark, or only makes the store it
        # then takes back.
        "historical-mark": not seen & {"mark", "absent"},
        "broken-catalog": not seen & {"other", "mark", "unreadable"},
        # A command may refuse a file that is not there before it reads any catalog.
        "absent-database": bool(seen) and not seen & {"absent", "peer"},
        "exact-schema": not stores,
        "subprocess": not node["children"] or bool(_off(node, ON_TEMPLATE)),
        "no-database": stores or bool(node["children"]),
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


def with_fixtures(node: Document, nodes: Mapping[str, Document]) -> Document:
    """A node's record with what each shared fixture it used did, and each fixture those used."""
    records, waiting = [node], list(node["fixtures"])
    found = set(waiting)
    while waiting:
        if (record := nodes.get(waiting.pop())) is not None:
            records.append(record)
            waiting += set(record["fixtures"]) - found
            found |= set(record["fixtures"])
    return {**node, **_added(records)}


def _added(records: Sequence[Document]) -> Document:
    opens: Counter[str] = Counter()
    catalogs: Counter[str] = Counter()
    for record in records:
        opens.update(record["opens"])
        catalogs.update(record.get("catalogs", {}))
    return {
        "opens": dict(opens),
        "catalogs": dict(catalogs),
        "reads": sorted({state for record in records for state in record["reads"]}),
        "prepared": sum(record["prepared"] for record in records),
        "children": sum(record["children"] for record in records),
        "observed_children": sum(record.get("observed_children", 0) for record in records),
        "fixtures": sorted({name for record in records for name in record["fixtures"]}),
    }


def merge(workers: Sequence[Document]) -> Document:
    """The processes of one run as one. A shared fixture, or the collection, is in several, and
    each did its own part."""
    owners: dict[str, list[Document]] = {}
    merged: Document = {"selected": workers[0]["selected"], "nodes": {}, "catalogs": {}}
    selected = set(merged["selected"])
    for seen in workers:
        if seen["selected"] != merged["selected"]:
            raise ValueError("the workers collected different tests")
        for owner, record in seen["nodes"].items():
            if owner in selected and owner in owners:
                raise ValueError(f"{owner}: two workers reported the same test")
            owners.setdefault(owner, []).append(record)
        _merge_catalogs(merged["catalogs"], seen["catalogs"])
    for owner, records in owners.items():
        outcomes = {record["outcome"] for record in records} - {"passed"}
        merged["nodes"][owner] = {
            **_added(records),
            "outcome": min(outcomes, default="passed"),  # failed before skipped
        }
    return merged


def _merge_catalogs(target: Document, observed: Document) -> None:
    for key, catalog in observed.items():
        held = target.setdefault(key, {**catalog, "reads": 0})
        if held != {**catalog, "reads": held["reads"]}:
            raise ValueError("workers disagree about a catalog")
        held["reads"] += catalog["reads"]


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
    used: set[str] = set()
    for node in selected:
        name, _ = names.get(node, (None, ""))
        record = nodes.get(node)
        if record is None:
            problems.append(f"{node}: no worker reported it")
            continue
        record = with_fixtures(record, nodes)
        used.update(record["fixtures"])
        if record["outcome"] == "skipped" and not any(
            record[key] for key in ("opens", "reads", "children")
        ):
            # Nothing of it ran, so nothing is claimed of it, not even that it needs no database.
            cohorts.setdefault("not-run", []).append(node)
            continue
        found, problem = cohort(record, name)
        cohorts.setdefault(found, []).append(node)
        if problem:
            problems.append(f"{node}: {problem}")
    if whole:
        problems += [f"{node}: named, and not collected" for node in names.keys() - set(selected)]
    # What the collection itself did, or a fixture that no test says it used.
    for owner in nodes.keys() - set(selected) - used:
        record = nodes[owner]
        if _off(record, ON_TEMPLATE) or record["children"]:
            problems.append(f"{owner}: opens or children outside a collected test")
    return {
        "cohorts": {name: len(found) for name, found in sorted(cohorts.items())},
        "assignments": {node: name for name, group in cohorts.items() for node in group},
        "problems": sorted(problems),
    }


# -- the plugin -----------------------------------------------------------------------------------

_NAMES = r"(?:python|pypy|mendari|uvicorn|pytest)[0-9.]*"
_CHILD = re.compile(_NAMES)
_SHELLS = {"sh", "bash", "dash", "ksh", "zsh"}
_WRAPPERS = {"env", "nice", "nohup", "stdbuf", "time", "timeout", "uv", "uvx", "xargs"}
# One of those names, or the variable this repository's action keeps its command in, where a shell
# reads a command, not where it reads an argument.
_IN_SHELL = re.compile(
    r"(?:^|[;&|({`!]|\b(?:then|do|else|if|elif|while|until|exec|command|time)\s)\s*"
    r"(?:\w+=\S*\s+)*"
    rf"[\"']?(?P<program>(?:[^\s\"';&|(){{}}`#]*/)?(?:{_NAMES}|{'|'.join(sorted(_WRAPPERS))})"
    r"|\$\{?MENDARI\b\}?)"
    r"(?=[\"'\s;&|)`]|$)",
    re.MULTILINE,
)


def starts_python(command: Any, cwd: Any = None, path: str | None = None) -> bool:
    """Whether a command line a test runs starts a Python of this project: it may open a store.
    `path`: where the child looks for its programs. The module's docstring says what this cannot
    tell."""
    if isinstance(command, str):  # a whole line
        command = command.split()
    elif isinstance(command, (bytes, os.PathLike)):
        command = [command]
    words = [os.fsdecode(word) for word in command]
    return _starts(words, Path(os.fsdecode(cwd or ".")), path)


def _starts(words: Sequence[str], cwd: Path, path: str | None) -> bool:
    if not words:
        return False
    name = os.path.basename(words[0])
    if _CHILD.fullmatch(name):
        return _is_python(words[0], cwd, path)
    if name in _SHELLS:
        return _shell_starts(words[1:], cwd, path)
    if name in _WRAPPERS:
        return _wrapped(name, words[1:], cwd, path)
    first = _text(cwd / words[0], 256).partition("\n")[0] if "/" in words[0] else ""
    return first.startswith("#!") and (
        sys.executable in first or _starts([*first[2:].split(), words[0]], cwd, path)
    )


def _wrapped(name: str, words: Sequence[str], cwd: Path, path: str | None) -> bool:
    """What a wrapper runs. Which of its options take a value is not listed here: a word after an
    option may be its value or the command, so it is tried as the command, then passed over."""
    before = name in {"timeout", "uv"}  # a duration, or uv's own command, comes first
    valued = False
    for n, word in enumerate(words):
        split = re.fullmatch(r"(?:-[0iv]*S|--split-string=?)(.*)", word, re.DOTALL)
        if name == "env" and split:  # its value is more of env's own command line
            text, *rest = [word for word in (split[1], *words[n + 1 :]) if word] or [""]
            return _wrapped(name, [*_words(text), *rest], cwd, path)
        if name == "uv" and not before and word in ("-m", "--module"):
            return True
        if word.startswith("-"):
            valued = word != "--" and "=" not in word
        elif name == "env" and "=" in word:
            valued = False
        elif name == "uv" and before:
            if word not in ("run", "tool") and not valued:
                return False  # `uv lock`, `uv pip install pytest`
            before, valued = word != "run", False
        elif _starts(words[n:], cwd, path) or (name == "uv" and word.endswith(".py")):
            return True
        elif valued:
            valued = False
        elif before:
            before = False
        else:
            return False
    return False


def _words(text: str) -> list[str]:
    try:
        return shlex.split(text, comments=True)
    except ValueError:  # an open quote
        return text.split()


def _is_python(word: str, cwd: Path, path: str | None) -> bool:
    """A program with one of those names, unless what is there is a shell script a test put in
    its place. The script an installer writes names its Python on a line of its own."""
    found = word if "/" in word else shutil.which(word, path=path)
    head = _text(cwd / found, 1024) if found else ""
    return not head.startswith("#!") or sys.executable in head or "python" in head


def _shell_starts(words: Sequence[str], cwd: Path, path: str | None) -> bool:
    """A shell's `-c` text, or the script it is given."""
    rest, text = iter(words), ""
    for word in rest:
        if word in ("-o", "+o", "-O", "+O"):
            next(rest, None)
        elif word.startswith("-") and not word.startswith("--") and "c" in word:
            text = next((more for more in rest if not more.startswith("-")), "")
            break
        elif not word.startswith(("-", "+")):
            text = _text(cwd / word)
            break
    text = re.sub(r"^\s*#.*", "", text, flags=re.MULTILINE)  # a comment runs nothing
    text = text.replace("\\\n", " ")  # a line that goes on
    if sys.executable in text:
        return True
    for found in _IN_SHELL.finditer(text):
        program = found["program"]
        if os.path.basename(program) not in _WRAPPERS:
            if _is_python(program, cwd, path):
                return True
            continue
        # Parse only this command, never a later pipeline stage or the argument of an echo.
        tail = re.split(r"[\n;&|)]", text[found.end() :], maxsplit=1)[0]
        if _starts([program, *_words(tail.lstrip("\"'"))], cwd, path):
            return True
    return False


def _text(path: Path, size: int = 1 << 20) -> str:
    """The start of a file the command names, or nothing where there is no such file."""
    try:
        if not path.is_file():
            return ""
        with _open(path, "rb") as source:
            return source.read(size).decode("utf-8", "replace")
    except (OSError, ValueError):
        return ""


def _unreadable(error: BaseException | None) -> bool:
    """Whether SQLite read the file and said it is damaged, or no database."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        code = getattr(error, "sqlite_errorcode", None)
        if isinstance(code, int) and code & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            return True
        error = error.__cause__ or error.__context__
    return False


class Hook:
    """One process of a run: prepares its stores and keeps what each open found."""

    def __init__(self, template: Template, names: Mapping[str, tuple[str, str]]) -> None:
        self.template = template
        self.names = names
        self.owner = "collection"  # a node, or a fixture wider than a test
        self.nodes: dict[str, Document] = {}
        self.catalogs: dict[str, Document] = {}
        self.selected: list[str] = []
        self.instances: dict[Any, str] = {}  # each shared fixture as it was last set up
        self.opening = threading.local()
        self.guard = threading.Lock()
        self.running = False
        self.pending: dict[str, str] = {}

    def record(self, owner: str | None = None) -> Document:
        return self.nodes.setdefault(
            owner or self.owner,
            {
                "opens": {},
                "catalogs": {},
                "reads": [],
                "prepared": 0,
                "children": 0,
                "observed_children": 0,
                "fixtures": [],
                "outcome": "passed",
            },
        )

    def prepares(self) -> bool:
        return self.names.get(self.owner, ("", ""))[0] not in OWN_CATALOG

    def child_request(self) -> dict[str, str]:
        """Bind a mounted fixture worker to its caller and the same verified file."""
        ticket = uuid.uuid4().hex
        self.pending[ticket] = self.owner
        return {"ticket": ticket, "reference": self.template.reference}

    def accept_child(self, request: dict[str, str], evidence: Document) -> None:
        ticket = request["ticket"]
        record = evidence["record"]
        catalogs = evidence["catalogs"]
        if (
            self.pending.get(ticket) != self.owner
            or evidence["ticket"] != ticket
            or evidence["template"] != self.template.sha256
            or not catalogs
            or {key: value["reads"] for key, value in catalogs.items()} != record["catalogs"]
            or {key.split()[1] for key in record["opens"] if key.endswith(" template")} != set(HELD)
            or cohort(record, None)[0] != "ordinary-store"
        ):
            raise ValueError("incomplete or mismatched mounted child evidence")
        del self.pending[ticket]
        _merge_catalogs(self.catalogs, catalogs)
        parent = self.record()
        parent.update(_added([parent, record]))
        parent["observed_children"] += 1

    # What the stores do, seen from around their own methods.

    def _read(self, backend: str, baseline: Baseline, read: SchemaRead) -> None:
        found = state(self.template, backend, baseline, read)
        here = present(read.objects)
        key = f"{backend} {'+'.join(here) or 'nothing'} {found}"
        if found in ("mark", "other"):
            # The same objects can be read with different writer marks.
            key += " " + digest(
                [dict(read.objects), {k: dict(v) for k, v in read.metadata.items()}]
            )
        elif len(here) > 1:
            key += " " + "+".join(sorted(read.metadata))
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
            counts = self.record()["catalogs"]
            counts[key] = counts.get(key, 0) + 1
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
            if not self.opening.found:
                self.opening.found.append("unobserved")
        except Exception as error:
            if not self.opening.found and _unreadable(error):
                self.opening.found.append("unreadable")
            raise
        finally:
            found = self.opening.found or ["unreached"]
            self.opening.found = outer
            # The reading the open rested on: the last, under its schema lock. One that writes
            # would have made its store there, so a peer alone is no template to it.
            last = "absent" if found[-1] == "peer" and not read_only else found[-1]
            key = f"{backend} {_store(baseline)} {last}"
            with self.guard:
                record = self.record()
                # A distinct serving URL was read before the locked migration URL. Preserve
                # that evidence without counting a single constructor as two opens.
                for earlier in found[:-1]:
                    if earlier not in record["reads"]:
                        record["reads"].append(earlier)
                opens = record["opens"]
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
        from multiprocessing.process import BaseProcess

        from mendari.core import db

        hook = self
        get_fixture = pytest.FixtureRequest.getfixturevalue
        start = BaseProcess.start

        def getfixturevalue(request: Any, argname: str) -> Any:
            value = get_fixture(request, argname)
            # Dynamic dependencies need not appear in the next test's request. Capture the
            # edge even if the requested fixture was already cached before this setup.
            if hook.owner.startswith("fixture "):
                used = hook.instances.get(request._fixture_defs.get(argname))
                if used is not None and used != hook.owner:
                    hook._uses(hook.owner, used)
            return value

        def start_process(process: BaseProcess) -> None:
            # A spawn may bypass both Popen and the os.fork audit event.
            hook.opening.spawning = True
            try:
                start(process)
            finally:
                hook.opening.spawning = False
            if hook.running:
                hook.record()["children"] += 1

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

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(pytest.FixtureRequest, "getfixturevalue", getfixturevalue)
            )
            stack.enter_context(patch.object(BaseProcess, "start", start_process))
            for name in READERS:
                module = importlib.import_module(name)
                stack.enter_context(patch.object(module, "_checked_layout", checked_layout))
            stack.enter_context(patch.object(db.SqliteBackend, "__init__", opened_sqlite))
            stack.enter_context(patch.object(db.SqliteBackend, "_open", opening_sqlite))
            stack.enter_context(patch.object(db.PostgresBackend, "__init__", opened_postgres))
            yield

    def audit(self, event: str, args: tuple[Any, ...]) -> None:
        if not self.running or getattr(self.opening, "spawning", False):
            return
        if event in ("subprocess.Popen", "os.posix_spawn"):
            if event == "subprocess.Popen":
                program, words, cwd, env = args
            else:
                program, words, env = args
                cwd = None
            path = os.fsdecode((os.environ if env is None else env).get("PATH") or "") or None
            started = starts_python(words or (), cwd, path) or starts_python([program], cwd, path)
        elif event == "os.system":
            started = starts_python(["sh", "-c", args[0]])
        else:
            started = event == "os.fork"
        if started:
            self.record()["children"] += 1

    # What pytest does.

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_collection(self, session: pytest.Session) -> Generator[None, Any, Any]:
        # The controller of workers collects nothing, and starts Python itself: the workers.
        self.running = not session.config.pluginmanager.has_plugin("dsession")
        return (yield)

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.selected = [item.nodeid for item in session.items]
        # A pytest a test starts is its own run, on its own catalogs.
        os.environ.pop(ENV, None)
        os.environ.pop(REPORT, None)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> Generator[None, Any, Any]:
        previous, self.owner = self.owner, item.nodeid
        self.record()
        try:
            return (yield)
        finally:
            self.owner = previous

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self, item: pytest.Item) -> Generator[None, Any, Any]:
        """Each shared fixture the test used, made for it or for a test before it."""
        request = getattr(item, "_request", None)
        if request:
            chains = item._fixtureinfo.name2fixturedefs  # type: ignore[attr-defined]
            for name, definition in request._fixture_defs.items():
                for used in (definition, *chains.get(name, ())):  # one that overrides another
                    if used in self.instances:
                        self._uses(item.nodeid, self.instances[used])
        return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(
        self, fixturedef: pytest.FixtureDef[Any], request: Any
    ) -> Generator[None, Any, Any]:
        if fixturedef.scope == "function":
            return (yield)
        name = f"fixture {fixturedef.baseid}::{fixturedef.argname}"
        if hasattr(request, "param"):
            name += f"[{request.param_index}]"
        self.instances[fixturedef] = name
        self.record(name)
        self._uses(self.owner, name)
        held: list[str] = []

        def enter() -> None:
            held.append(self.owner)
            self.owner = name

        def leave() -> None:
            self.owner = held.pop()

        # Its teardown is its own too, not the test's it happens to run after: the last finalizer
        # added runs first, and this fixture's own are between the two.
        fixturedef.addfinalizer(leave)
        enter()
        try:
            return (yield)
        finally:
            leave()
            fixturedef.addfinalizer(enter)

    def _uses(self, owner: str, fixture: str) -> None:
        used = self.record(owner)["fixtures"]
        if fixture not in used:
            used.append(fixture)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.outcome != "passed" and report.nodeid in self.nodes:
            self.nodes[report.nodeid]["outcome"] = report.outcome

    def seen(self) -> Document:
        if self.pending:
            raise ValueError("a mounted child did not report")
        return {"selected": self.selected, "nodes": self.nodes, "catalogs": self.catalogs}


@contextmanager
def mounted_child(request: dict[str, str]) -> Iterator[Document]:
    """The test worker runs its normal workload and reports only catalog evidence."""
    hook = Hook(Template.read(request["reference"]), {})
    evidence: Document = {"ticket": request["ticket"], "template": hook.template.sha256}
    with hook.installed():
        yield evidence
    evidence.update(record=hook.record(), catalogs=hook.catalogs)


class Run:
    """The whole run: every process's hook, and the verdict at its end."""

    def __init__(self, hook: Hook, report: str) -> None:
        self.hook = hook
        self.report = report
        self.workers: dict[str, Document] = {}
        self.expected: set[str] = set()
        self.errors: list[str] = []

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node: Any) -> None:
        self.expected.add(node.workerinput["workerid"])

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: Any) -> None:
        worker = node.workerinput["workerid"]
        seen = getattr(node, "workeroutput", {}).get("layout_hook")
        if error is not None or seen is None or worker in self.workers:
            self.errors.append(f"{worker}: missing, repeated or failed layout worker")
        else:
            self.workers[worker] = json.loads(seen)

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        from tests.support import writer_pin

        config = session.config
        if hasattr(config, "workerinput"):
            config.workeroutput["layout_hook"] = json.dumps(self.hook.seen())  # type: ignore[attr-defined]
            return
        if config.option.collectonly:
            return
        seen = merge([*self.workers.values()] or [self.hook.seen()])
        whole, selected = writer_pin.whole_run(config), set(seen["selected"])
        found = conclude(seen["nodes"], seen["selected"], self.hook.names, whole=whole)
        found["problems"].extend(self.errors)
        if self.expected != self.workers.keys():
            found["problems"].append("the layout workers did not all report")
        opens: Counter[str] = Counter()
        for record in seen["nodes"].values():
            opens.update(record["opens"])
        document = {
            "format": "mendari.layout-run/1",
            "template": self.hook.template.summary(),
            "declared": {n: v for n, v in self.hook.names.items() if n in selected},
            "whole": whole,
            "opens": dict(sorted(opens.items())),
            "prepared": sum(record["prepared"] for record in seen["nodes"].values()),
            **found,
            "catalogs": dict(sorted(seen["catalogs"].items())),
            "nodes": {node: seen["nodes"].get(node) for node in seen["selected"]},
            "fixtures": {
                owner: record for owner, record in seen["nodes"].items() if owner not in selected
            },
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


_installed: dict[pytest.Config, tuple[Hook, Any]] = {}


@pytest.hookimpl(trylast=True)
def pytest_configure(config: pytest.Config) -> None:
    """Wrap the instrumented store so the fixture finishes before a measured open begins.
    The ratchet must still see every row the product reads under its own lock."""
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
    _installed[config] = hook, context


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    # Unwind in reverse order, before the ratchet removes its counter.
    _uninstall(session.config)


def pytest_unconfigure(config: pytest.Config) -> None:
    _uninstall(config)  # also when the session did not reach its finish hook


def _uninstall(config: pytest.Config) -> None:
    if config in _installed:
        hook, context = _installed.pop(config)
        hook.running = False
        context.__exit__(None, None, None)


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


# The negative control and its contrast. A reader that does not know the layout refuses both.
# Only the first, where the reader accepts it, fails a writer that does not fill it.
COLUMNS = {
    "required": "ALTER TABLE decisions ADD COLUMN e6_required TEXT NOT NULL",
    "nullable": "ALTER TABLE decisions ADD COLUMN e6_nullable TEXT",
}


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


def build(folder: Path, *, revision: int = 0, column: str = "", postgres: str = "") -> Document:
    """This tree's stores as a template. Revision 0 is what it makes: at `mendari-engine/6` the
    queue's two indexes are part of it, and `/6` has no other revision. Revision 1 is the `/5`
    catalog at its layout revision 1, which this release migrates from and its predecessor
    recognises: the same objects with the writer's fence at 5, and the marks `/5` and `1`.
    `column`: with a column (`COLUMNS`) that this release neither knows nor fills."""
    from mendari import AuditStore
    from mendari.core import db
    from mendari.hub.registry import RegistryStore

    if revision not in (0, 1):
        raise ValueError("unknown layout revision")
    stores: Document = {}
    for backend, url in (("sqlite", ""), *([("postgres", postgres)] if postgres else [])):
        for name, open_store in (("engine", AuditStore), ("registry", RegistryStore)):
            with _scratch(url, folder) as target:
                baseline, statements = _recorded(target, open_store)
                added = []
                if name == "engine" and revision:
                    # The `/5` writer's fence in place of this release's (`_open_schema` runs the
                    # fence last); every other object is `/6`'s, which is `/5` revision 1's.
                    fence = [line.strip() for line in db._fence_statements(backend, baseline)]
                    if statements[-len(fence) :] != fence:
                        raise ValueError("this release's fence is not where the template wants it")
                    del statements[-len(fence) :]
                    baseline = replace(baseline, version=5)
                    added += [line.strip() for line in db._fence_statements(backend, baseline)]
                if name == "engine" and column:
                    added.append(COLUMNS[column])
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
    parser.add_argument(
        "--column", default="", choices=sorted(COLUMNS), help="a control: a column nobody knows"
    )
    parser.add_argument("--out", type=Path, required=True, help="a new file")
    args = parser.parse_args()
    # The Postgres catalog too, where the suite's test database is configured.
    url = os.environ.get("MENDARI_TEST_DATABASE_URL", "").strip()
    with tempfile.TemporaryDirectory() as folder:
        document = build(Path(folder), revision=args.revision, column=args.column, postgres=url)
    print(write(args.out.resolve(), document))


if __name__ == "__main__":
    main()
