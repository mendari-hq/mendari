# SPDX-License-Identifier: Apache-2.0
"""Statement 8: a child process of the predecessor's suite is accepted by what it reported
reading, from inside itself, and never by the reason given for it alone.

The children here are stand-ins: real interpreters that load `previous_suite_child.py` by the
collector's own line, and open real stores of this tree. One case builds a real environment with
the line in a `.pth` file, as the collector installs it in the tag's, and runs the observer's own
ledger over a stand-in of the tag's hook."""

from __future__ import annotations

import copy
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import venv
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest
from scripts import previous_suite as suite
from scripts import previous_suite_execs as execs
from scripts.check_coverage import git_environment

from mendari import AuditStore
from tests.conftest import POSTGRES_URL
from tests.support import layout_hook as hook
from tests.support import previous_suite as observe
from tests.support import previous_suite_child as child

ROOT = Path(__file__).resolve().parents[1]
NODE = "tests/test_example.py::test_one"
OTHER = "tests/test_example.py::test_two"
FIXTURE = "fixture tests::server"
Document = dict[str, Any]


# -- a stand-in of the run ------------------------------------------------------------------------


def record(children: int = 0, fixtures: list[str] | None = None) -> Document:
    return {
        "opens": {},
        "catalogs": {},
        "reads": [],
        "prepared": 0,
        "children": children,
        "observed_children": 0,
        "fixtures": fixtures or [],
        "outcome": "passed",
    }


def layout(counts: dict[str, int], cohort: str = "subprocess") -> Document:
    """The parts of the tag's layout report the check reads: who launched how many."""
    nodes = {
        owner: record(n, [FIXTURE] if FIXTURE in counts else None)
        for owner, n in counts.items()
        if not owner.startswith("fixture ")
    }
    return {
        "nodes": nodes,
        "fixtures": {o: record(n) for o, n in counts.items() if o.startswith("fixture ")},
        "assignments": dict.fromkeys(nodes, cohort),
        "declared": {node: [cohort, f"Why {node} starts a process."] for node in nodes},
    }


def me() -> list[int | None]:
    return child._ancestry(os.getpid())[0]


def session_process(process: Sequence[int | None]) -> Document:
    return {
        "process": list(process),
        "ancestry": [],
        "at": 0,
        "how": ["exec"],
        "session": True,
        "lost": 0,
        "opens": [],
        "outside": [],
        "wrote_outside": 0,
        "connects": [],
    }


def entry(
    owner: str,
    at: int,
    process: Sequence[int | None] | None,
    options: str | None = None,
    program: str | None = None,
) -> Document:
    """A launch as the observer's ledger keeps it."""
    started = None if process is None else list(process)
    return {
        "owner": owner,
        "at": at,
        "how": "x",
        "process": started,
        "options": options,
        "program": program,
    }


def evidence(
    reports: Path, launches: list[Document], unledgered: Document | None = None
) -> Document:
    """What the children reported, and this test process as the pytest process that launched
    them, with its ledger."""
    found = suite.gather_children(reports)
    found["processes"].append(session_process(me()))
    found["ledgers"] = [{"process": me(), "launches": launches, "unledgered": unledgered or {}}]
    return found


@pytest.fixture
def reports(tmp_path: Path) -> Path:
    folder = tmp_path / "children"
    folder.mkdir()
    shutil.copyfile(child.__file__, tmp_path / observe.RECORDER)
    return folder


def boot(reports: Path) -> str:
    return child.line(str(reports.parent / observe.RECORDER), str(reports))


def started(command: list[str], owner: str = NODE, **options: Any) -> Document:
    """Runs a command to its end, and the launch as the ledger keeps it: the instant before,
    and the process it started."""
    at = time.monotonic_ns()
    program = observe.program_of(None, command, options.get("env"), options.get("cwd"))
    with subprocess.Popen(command, **options) as process:
        found = child._stat(process.pid)
        _, errors = process.communicate(timeout=120)
    assert process.returncode == 0, errors
    return entry(owner, at, [process.pid, found[1] if found else None], program=program)


def launch(
    reports: Path, code: str, *python: str, env: dict[str, str] | None = None, owner: str = NODE
) -> Document:
    """A child as the collector's line starts it, as the ledger keeps its launch."""
    environment = {k: v for k, v in os.environ.items() if not k.startswith("MENDARI_TEST_")}
    return started(
        [sys.executable, *python, "-c", boot(reports) + code],
        owner,
        cwd=ROOT,
        env=environment if env is None else env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@pytest.fixture
def templates(tmp_path_factory: pytest.TempPathFactory) -> dict[str, hook.Template]:
    """A layout that is not the release's own, as the one proposed to it can be (here the `/5`
    catalog at its revision 1, the nearest one there is: `/6` has one layout), the same with a
    column no release knows, and the own layout of the release and of this tree (`/6`). Made
    for each test that uses them: a layout run leaves alone the stores a test named in
    `exact-schema` makes, and a fixture shared between tests would be made in only one of them."""
    folder = tmp_path_factory.mktemp("templates")
    made = {}
    for name, revision, column in (("later", 1, ""), ("unknown", 1, "nullable"), ("own", 0, "")):
        place = folder / name
        place.mkdir()
        made[name] = hook.Template.read(
            hook.write(place / "t.json", hook.build(place, revision=revision, column=column))
        )
    return made


@pytest.fixture
def this_release(monkeypatch: pytest.MonkeyPatch, templates: dict[str, hook.Template]) -> Document:
    """The stand-in children are this tree, which makes `/6` stores, beside a template at `/5`:
    the release's own layout is this tree's, whatever the template's marks."""
    own = suite.release_catalogs(templates["own"].summary())
    monkeypatch.setattr(suite, "release_catalogs", lambda wanted: own)
    return own


def prepared(template: hook.Template, path: Path, *, refused: bool = False) -> None:
    """A store the parent opened on the template, as the tag's hook makes it. On a template
    with a column this release does not know, the store is made and its open refused."""
    stand_in = hook.Hook(template, {})
    stand_in.owner = NODE
    with stand_in.installed():
        if refused:
            with pytest.raises(Exception, match=r"column|layout"):
                AuditStore(path)
        else:
            AuditStore(path).close()


OPEN = "from mendari import AuditStore\nAuditStore({path!r}).close()\n"
# An open, then a session that commits a write (a row no chain holds).
WRITE = (
    "from mendari import AuditStore\n"
    "store = AuditStore({path!r})\n"
    "with store._db.session(exclusive=True) as db:\n"
    "    db.all(\"INSERT INTO settings (name, value) VALUES ('child', 'x')\")\n"
    "store.close()\n"
)
# The same write on a store at an older mark: this tree opens it to read only, and refuses it.
REFUSED = (
    "from mendari import AuditStore\n"
    "from mendari.errors import NotMigrated\n"
    "store = AuditStore({path!r})\n"
    "try:\n"
    "    with store._db.session(exclusive=True) as db:\n"
    "        db.all(\"INSERT INTO settings (name, value) VALUES ('child', 'x')\")\n"
    "except NotMigrated:\n"
    "    pass\n"
    "else:\n"
    "    raise SystemExit('a store at an older mark was written')\n"
    "store.close()\n"
)


# -- the child's own report -----------------------------------------------------------------------


def test_the_line_loads_the_recorder_with_no_environment_and_adds_nothing_else(
    reports: Path,
) -> None:
    """With no environment and -I, the child still reports; a fresh interpreter's modules are
    those of one without it, but for the recorder and `time`, and nothing of the store's."""
    probe = "import sys\nprint(sorted(sys.modules))\n"
    plain = subprocess.run(
        [sys.executable, "-I", "-c", probe], env={}, capture_output=True, text=True, check=True
    )
    seen = subprocess.run(
        [sys.executable, "-I", "-c", boot(reports) + probe],
        env={},
        capture_output=True,
        text=True,
        check=True,
    )
    added = set(eval(seen.stdout)) - set(eval(plain.stdout))  # our own output
    assert added <= {child.name(str(reports)), "time"}
    (process,) = suite.gather_children(reports)["processes"]
    assert process["process"][0] != os.getpid() and process["how"] == ["exec"]
    assert process["ancestry"][0][0] == os.getpid()
    assert (process["opens"], process["outside"], process["session"]) == ([], [], False)


def test_a_store_the_child_opens_is_named_with_its_catalog_and_without_credentials() -> None:
    url = "postgresql://someone:s3cret@127.0.0.1:5432/mendari_test?password=x&options=-csearch_path%3Dt"
    found = child._where("postgres", url)
    assert "s3cret" not in found and "someone" not in found and "password" not in found
    assert found.startswith("postgresql://127.0.0.1:5432/mendari_test?options=")
    # A libpq string and keywords are read as psycopg reads them, and keep only where it is.
    dsn = child._where("postgres", "host=db port=5433 dbname=x user=me password=s3cret")
    assert dsn == "postgresql://db:5433/x"
    assert child._where("postgres", "", {"host": "h", "dbname": "y"}) == "postgresql://h/y"
    assert child._where("sqlite", Path("a.db")) == os.path.realpath("a.db")
    assert child._where("sqlite", ":memory:") == ":memory:"


def test_a_child_on_the_prepared_store_reads_the_template(
    reports: Path, tmp_path: Path, templates: dict[str, hook.Template], this_release: Document
) -> None:
    """This tree's children open the `/5` template's store to read only and write nothing to it
    (`NotMigrated`), and what they read is the template still."""
    target = tmp_path / "audit.db"
    prepared(templates["later"], target)
    at = launch(reports, REFUSED.format(path=str(target)))
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    wanted = templates["later"].summary()
    seen = suite.check_children(run, wanted)
    assert (seen["launches"], seen["classes"], seen["wrote"], seen["connected"]) == (
        1,
        {"template": 1},
        {},
        0,
    )
    (process,) = [p for p in run["children"]["processes"] if not p["session"]]
    (opened,) = process["opens"]
    assert opened["location"] == str(target) and opened["raised"] is False
    assert not opened["wrote"] and not opened["migrated"]
    states = {suite.child_state(r, wanted, suite.release_catalogs(wanted)) for r in opened["reads"]}
    assert states == {"template"}
    # The same open, held to a template of another layout, is not accepted.
    with pytest.raises(ValueError, match="read another layout"):
        suite.check_children(run, templates["unknown"].summary())
    # Nor is it in a test that says it opens no store: what it read decides, not the reason.
    other = copy.deepcopy(run)
    other["layout"]["declared"][NODE][1] = "A process of its own opens no store."
    assert suite.check_children(other, wanted)["classes"] == {"template": 1}


def test_a_template_that_is_the_releases_own_layout_is_what_every_child_reads(
    reports: Path, tmp_path: Path, templates: dict[str, hook.Template]
) -> None:
    """0.6.0 and this tree make one layout, so the proposed one is the release's own: a store a
    child made is read afterwards as the template's, like the one the parent prepared."""
    wanted = templates["own"].summary()
    assert suite.release_catalogs(wanted)["stores"] == wanted["stores"]
    target = tmp_path / "audit.db"
    prepared(templates["own"], target)
    made = str(tmp_path / "own.db")
    codes = (WRITE.format(path=str(target)), OPEN.format(path=made), WRITE.format(path=made))
    launches = [launch(reports, code) for code in codes]
    run = {"layout": layout({NODE: 3}), "children": evidence(reports, launches)}
    seen = suite.check_children(run, wanted)
    assert seen["classes"] == {"own": 1, "template": 2}
    assert seen["wrote"] == {"own": 1, "template": 2}
    with pytest.raises(ValueError, match="read another layout"):
        suite.check_children(run, templates["later"].summary())


def test_a_store_nobody_was_seen_to_make_is_refused_only_beside_another_layout(
    reports: Path, tmp_path: Path, templates: dict[str, hook.Template], this_release: Document
) -> None:
    """The limit of the check, as docs/engineering-standard.md states it (row 8). On a template
    at another layout, a store at the release's own layout that nothing shows anyone made is
    refused. On one at the release's own, as 0.6.0's is, the same evidence is the template's."""
    stray = tmp_path / "stray.db"
    AuditStore(stray).close()  # by this process, with no ledger nor report that says so
    at = launch(reports, WRITE.format(path=str(stray)))
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    with pytest.raises(ValueError, match="no child of the test made, nor a parent"):
        suite.check_children(run, templates["later"].summary())
    same = templates["own"].summary()
    assert all(this_release[kind] == same[kind] for kind in ("stores", "combined"))
    assert suite.check_children(run, same)["classes"] == {"template": 1}


def test_a_child_on_another_layout_fails_the_run(
    reports: Path, tmp_path: Path, templates: dict[str, hook.Template]
) -> None:
    """The store the parent made has a column the release does not know: the child's open
    reads it, and is refused; what it read fails the launch."""
    target = tmp_path / "audit.db"
    prepared(templates["unknown"], target, refused=True)
    code = (
        "from mendari import AuditStore\n"
        f"try:\n    AuditStore({str(target)!r}).close()\nexcept Exception:\n    pass\n"
    )
    at = launch(reports, code)
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    with pytest.raises(ValueError, match=f"a launch of {NODE} read another layout"):
        suite.check_children(run, templates["later"].summary())
    # In a cohort the tag names for making its own catalogs, the same read is that cohort's.
    run["layout"] = layout({NODE: 1}, cohort="broken-catalog")
    assert suite.check_children(run, templates["later"].summary())["classes"] == {"own-catalog": 1}


def test_a_store_a_child_makes_is_its_own_and_one_no_child_made_is_not(
    reports: Path, tmp_path: Path, templates: dict[str, hook.Template], this_release: Document
) -> None:
    target = tmp_path / "own.db"
    first = launch(reports, OPEN.format(path=str(target)))
    # Another child of the test reopens what the first made, and writes to it.
    second = launch(reports, WRITE.format(path=str(target)))
    wanted = templates["later"].summary()
    run = {"layout": layout({NODE: 2}), "children": evidence(reports, [first, second])}
    seen = suite.check_children(run, wanted)
    assert seen["classes"] == {"own": 2} and seen["wrote"] == {"own": 2}
    (writer,) = [
        p for p in run["children"]["processes"] if not p["session"] and p["at"] > second["at"]
    ]
    (opened,) = writer["opens"]
    assert opened["location"] == str(target) and opened["wrote"] and not opened["migrated"]
    states = [
        suite.child_state(read, wanted, suite.release_catalogs(wanted))
        for p in run["children"]["processes"]
        for opened in p["opens"]
        for read in opened["reads"]
    ]
    assert "absent" in states and "release" in states
    # Without the first child's report, the second read a store at the release's own layout
    # that no child of the test made: the parent's, not on the template.
    alone = copy.deepcopy(run)
    alone["children"]["processes"] = [
        p for p in alone["children"]["processes"] if p["session"] or p["at"] > second["at"]
    ]
    alone["layout"] = layout({NODE: 1})
    alone["children"]["ledgers"][0]["launches"] = [second]
    with pytest.raises(ValueError, match="no child of the test made"):
        suite.check_children(alone, wanted)


def test_a_child_that_opens_nothing_is_accepted_by_its_report(
    reports: Path, templates: dict[str, hook.Template]
) -> None:
    at = launch(reports, "print('no store')\n", "-I", env={})
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    assert suite.check_children(run, templates["later"].summary())["classes"] == {"nothing": 1}


def test_a_child_that_connects_outside_a_store_is_not_one_that_opened_nothing(
    reports: Path, tmp_path: Path, templates: dict[str, hook.Template]
) -> None:
    """SQLite's own connection to the prepared store, as the release's CLI probes a target, and
    psycopg's to a database that is not there: no store's backend opened either, and no catalog
    was checked, yet the report names both, the second without who connected or how."""
    target = tmp_path / "audit.db"
    prepared(templates["later"], target)
    code = (
        "import sqlite3, psycopg\n"
        f"sqlite3.connect({target.as_uri() + '?mode=ro'!r}, uri=True).close()\n"
        "sqlite3.connect(':memory:').close()\n"
        "try:\n"
        "    psycopg.connect('postgresql://me:s3cret@127.0.0.1:1/x', connect_timeout=2)\n"
        "except psycopg.OperationalError:\n"
        "    pass\n"
    )
    at = launch(reports, code)
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    seen = suite.check_children(run, templates["later"].summary())
    assert (seen["classes"], seen["connected"]) == ({"connected": 1}, 1)
    (process,) = [p for p in run["children"]["processes"] if not p["session"]]
    assert process["connects"] == [
        {"backend": "postgres", "location": "postgresql://127.0.0.1:1/x", "in_open": False},
        {"backend": "sqlite", "location": os.path.realpath(target), "in_open": False},
    ]


def test_coverage_measuring_a_child_is_no_connection_of_the_child(
    reports: Path, tmp_path: Path, templates: dict[str, hook.Template]
) -> None:
    """coverage.py's data file is SQLite: when it measures a child (as CI's coverage jobs do,
    through COVERAGE_PROCESS_START), its own connection is not the child's. Known by where the
    calling code lives, so code that merely names itself coverage is still recorded."""
    measured = tmp_path / ".coverage.child"
    named = tmp_path / "named.db"
    code = (
        "import sqlite3, coverage\n"
        f"data = coverage.CoverageData({str(measured)!r})\n"
        "data.add_lines({'x.py': [1]})\n"
        "data.write()\n"
        f"exec({f'sqlite3.connect({str(named)!r}).close()'!r}, "
        "{'__name__': 'coverage.taken', 'sqlite3': sqlite3})\n"
    )
    at = launch(reports, code)
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    suite.check_children(run, templates["later"].summary())
    assert measured.exists()
    (process,) = [p for p in run["children"]["processes"] if not p["session"]]
    assert process["connects"] == [
        {"backend": "sqlite", "location": os.path.realpath(named), "in_open": False}
    ]


def test_a_program_under_coverage_run_still_reports_its_own_connection(
    reports: Path, tmp_path: Path, templates: dict[str, hook.Template]
) -> None:
    """`coverage run` runs the program below its own code: what the program connects to is the
    program's, and only the data file coverage's."""
    program, reached = tmp_path / "program.py", tmp_path / "reached.db"
    program.write_text(f"import sqlite3\nsqlite3.connect({str(reached)!r}).close()\n")
    measured = tmp_path / ".coverage.child"
    command = ["run", "--rcfile=/dev/null", f"--data-file={measured}", str(program)]
    at = launch(reports, f"from coverage.cmdline import main\nassert not main({command!r})\n")
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    seen = suite.check_children(run, templates["later"].summary())
    assert measured.exists() and seen["classes"] == {"connected": 1}
    (process,) = [p for p in run["children"]["processes"] if not p["session"]]
    assert process["connects"] == [
        {"backend": "sqlite", "location": os.path.realpath(reached), "in_open": False}
    ]


def test_a_launch_without_a_report_fails_whatever_its_reason(
    reports: Path, templates: dict[str, hook.Template]
) -> None:
    """The hook counted a launch, and no process of it reported: nothing proves what it read."""
    at = started([sys.executable, "-I", "-c", "pass"], env={})  # without the line
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    run["layout"]["declared"][NODE][1] = "A process of its own opens no store."
    ran = os.path.basename(sys.executable)
    with pytest.raises(ValueError, match=rf"no report from a launch of {NODE} \({ran} ran"):
        suite.check_children(run, templates["later"].summary())


def test_a_grandchild_and_a_fork_are_their_launchs(
    reports: Path, tmp_path: Path, templates: dict[str, hook.Template]
) -> None:
    """Below the launched process: a Python it starts with no environment, and a fork of it,
    which opens the prepared store. Both are the launch's, and what they read decides it."""
    target = tmp_path / "audit.db"
    prepared(templates["later"], target)
    grandchild = boot(reports) + "print('below')\n"
    code = (
        "import os, subprocess, sys\n"
        f"subprocess.run([sys.executable, '-I', '-c', {grandchild!r}], env={{}}, check=True)\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        f"    from mendari import AuditStore\n    AuditStore({str(target)!r}).close()\n"
        "    os._exit(0)\n"
        "os.waitpid(pid, 0)\n"
    )
    at = launch(reports, code)
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    seen = suite.check_children(run, templates["later"].summary())
    assert (seen["launches"], seen["below"], seen["classes"]) == (1, 2, {"template": 1})
    hows = sorted(p["how"][0] for p in run["children"]["processes"] if not p["session"])
    assert hows == ["exec", "exec", "fork"]


def test_a_python_behind_a_shell_is_the_shells_launch(
    reports: Path, templates: dict[str, hook.Template]
) -> None:
    """The ledger holds the shell, which reports nothing; the Python it starts names it as its
    parent."""
    inner = boot(reports) + "print('behind a shell')\n"
    at = started(
        ["/bin/sh", "-c", f'{shlex.quote(sys.executable)} -I -c "$CODE"; true'],
        env={"CODE": inner},
        stdout=subprocess.DEVNULL,
    )
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    assert suite.check_children(run, templates["later"].summary())["classes"] == {"nothing": 1}


# -- matching launches with reports ---------------------------------------------------------------


def synthetic(
    launches: list[tuple[str, int, int]], children: list[tuple[int, list[Any]]]
) -> Document:
    """A ledger of launches (an owner, an instant, the pid it started) and reports of processes
    that opened nothing: process 100 + n is the n-th child, by its start instant and ancestry."""
    worker = [10, 1]
    processes = [session_process(worker)]
    for n, (at, ancestry) in enumerate(children):
        processes.append(
            {**session_process([100 + n, 1]), "session": False, "at": at, "ancestry": ancestry}
        )
    return {
        "format": suite.CHILDREN,
        "processes": processes,
        "ledgers": [
            {
                "process": worker,
                "launches": [entry(o, at, [pid, 1]) for o, at, pid in launches],
                "unledgered": {},
            }
        ],
    }


# A read of a catalog that is neither the template nor the release's own layout.
ELSEWHERE = {
    "backend": "sqlite",
    "store": "mendari-engine",
    "present": ["engine"],
    "objects": 5,
    "catalog_sha256": "0" * 64,
    "triggers": [],
    "marks": {},
}


WANTED = {"sha256": "e" * 64, "stores": {}, "combined": {}}


@pytest.fixture
def no_manifests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(suite, "release_catalogs", lambda wanted: {"stores": {}, "combined": {}})


@pytest.mark.usefixtures("no_manifests")
def test_launches_are_matched_in_order_and_a_fixtures_go_to_the_fixture() -> None:
    worker = [[10, 1]]
    found = synthetic(
        [(FIXTURE, 5, 100), (NODE, 7, 101)],
        [(6, worker), (9, worker), (12, [[100, 1], *worker])],  # a server, a command, below it
    )
    run = {"layout": layout({NODE: 1, FIXTURE: 1}), "children": found}
    seen = suite.check_children(run, WANTED)
    assert (seen["launches"], seen["below"], seen["spare"]) == (2, 1, 0)
    # A process that began before its launch is not that launch's: it and what is below it
    # are spare, and the launch has no report.
    found["processes"][1]["at"] = 4
    with pytest.raises(ValueError, match=f"no report from a launch of {FIXTURE}"):
        suite.check_children(run, WANTED)


@pytest.mark.usefixtures("no_manifests")
def test_a_launch_is_its_own_process_whatever_order_the_children_start_in() -> None:
    """Two owners launch, the second's child starts first and reads another layout: it is the
    second launch's, by its pid, and fails the run, though the first owner's cohort makes its
    own catalogs. By start order alone the reads would swap, and the run pass."""
    worker = [[10, 1]]
    historical = "tests/test_example.py::test_historical"
    found = synthetic([(historical, 5, 101), (NODE, 7, 100)], [(8, worker), (9, worker)])
    found["processes"][1]["opens"] = [
        {
            "backend": "sqlite",
            "store": "mendari-engine",
            "location": "/elsewhere.db",
            "read_only": True,
            "reads": [ELSEWHERE],
            "raised": True,
            "migrated": None,
            "wrote": False,
            "at": 9,
            "ended": 9,
            "count": 1,
        }
    ]
    run = {"layout": layout({NODE: 1, historical: 1}), "children": found}
    run["layout"]["assignments"][historical] = "historical-mark"
    with pytest.raises(ValueError, match=f"a launch of {NODE} read another layout"):
        suite.check_children(run, WANTED)
    run["layout"]["assignments"][NODE] = "historical-mark"
    assert suite.check_children(run, WANTED)["classes"] == {"nothing": 1, "own-catalog": 1}


@pytest.mark.usefixtures("no_manifests")
def test_a_pytest_processs_own_helpers_take_no_launch() -> None:
    """multiprocessing's resource tracker starts before the child a spawn launches, below the
    same pytest process, with no launch of its own: the child is the launch's by its pid, and
    the tracker is spare."""
    worker = [[10, 1]]
    found = synthetic([(NODE, 5, 101)], [(6, worker), (7, worker)])  # the tracker, the child
    found["processes"][2]["outside"] = [ELSEWHERE]
    run = {"layout": layout({NODE: 1}), "children": found}
    with pytest.raises(ValueError, match=f"a launch of {NODE} read another layout"):
        suite.check_children(run, WANTED)
    found["processes"][2]["outside"] = []
    seen = suite.check_children(run, WANTED)
    assert (seen["spare"], seen["classes"]) == (1, {"nothing": 1})
    # A helper that opened a store fails the run: it belongs to no launch.
    found["processes"][1]["connects"] = [
        {"backend": "sqlite", "location": "/a.db", "in_open": False}
    ]
    with pytest.raises(ValueError, match="belongs to no launch"):
        suite.check_children(run, WANTED)


@pytest.mark.usefixtures("no_manifests")
@pytest.mark.parametrize(
    "damage", ["unledgered", "count", "lost", "no ledger", "stray store", "missing format"]
)
def test_what_the_ledgers_and_reports_cannot_show_fails(damage: str) -> None:
    worker = [[10, 1]]
    found = synthetic([(NODE, 5, 100)], [(6, worker)])
    run = {"layout": layout({NODE: 1}), "children": found}
    suite.check_children(copy.deepcopy(run), WANTED)
    if damage == "unledgered":
        found["ledgers"][0]["unledgered"] = {NODE: 1}
    elif damage == "count":
        run["layout"]["nodes"][NODE]["children"] = 2
    elif damage == "lost":
        found["processes"][1]["lost"] = 1
    elif damage == "no ledger":
        found["ledgers"] = []
    elif damage == "stray store":
        stray = {"backend": "sqlite", "store": "mendari-engine", "location": "x", "read_only": True}
        found["processes"].append(
            {
                **session_process([300, 1]),
                "session": False,
                "at": 9,
                "ancestry": [[1, 1]],
                "opens": [{**stray, "reads": [], "raised": True, "migrated": None, "wrote": False}],
            }
        )
    elif damage == "missing format":
        del found["format"]
    with pytest.raises(ValueError):
        suite.check_children(run, WANTED)


def test_a_report_is_its_lines_and_a_torn_or_unknown_line_is_refused(reports: Path) -> None:
    launch(reports, "pass\n", "-I", env={})
    (path,) = reports.iterdir()
    assert suite.gather_children(reports)["processes"][0]["how"] == ["exec"]
    path.write_bytes(path.read_bytes() + b'{"open":1')
    with pytest.raises(ValueError, match="part way"):
        suite.gather_children(reports)
    path.write_bytes(path.read_bytes()[: -len(b'{"open":1')] + b'{"else":1}\n')
    with pytest.raises(ValueError, match="unknown line"):
        suite.gather_children(reports)
    path.unlink()
    (reports / "notes.txt").write_text("x")
    with pytest.raises(ValueError, match="unexpected file"):
        suite.gather_children(reports)


# -- the collector's line in a real environment ---------------------------------------------------


def environment(root: Path) -> Path:
    """A real environment at `root/.venv` that reads this tree's installed packages, as the
    tag's environment reads its own."""
    venv.EnvBuilder(with_pip=False, symlinks=True).create(root / ".venv")
    (site,) = (root / ".venv/lib").glob("python*/site-packages")
    ours = next(p for p in sys.path if p.endswith("site-packages") and Path(p).is_dir())
    (site / "zz_this_tree.pth").write_text(f"import site; site.addsitedir({ours!r})\n")
    return site


def test_the_hook_is_one_per_environment_and_is_removed_after_its_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tag"
    site = root / ".venv/lib/python3.12/site-packages"
    site.mkdir(parents=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    installed = suite.install_child_hook(root, scratch)
    assert installed.parent == site and installed.read_text().startswith("import sys;")
    with pytest.raises(FileExistsError):
        suite.install_child_hook(root, tmp_path)
    installed.unlink()

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        assert (site / f"{child.PREFIX}.pth").is_file()
        raise subprocess.TimeoutExpired("python", 1)

    monkeypatch.setattr(subprocess, "run", interrupted)
    with pytest.raises(subprocess.TimeoutExpired):
        suite.observe_session(root, tmp_path / "out.json", 0, lambda folder: {}, children=True)
    assert list(site.iterdir()) == []
    (root / ".venv/lib/python3.11/site-packages").mkdir(parents=True)
    with pytest.raises(ValueError, match="single site-packages"):
        suite.install_child_hook(root, tmp_path / "scratch2")


SPAWNED = "tests/test_example.py::test_spawned"
PARENT = """
import json, multiprocessing, os, subprocess, sys, time
from multiprocessing.process import BaseProcess
from types import SimpleNamespace
sys.path.insert(0, {root!r})
from tests.support import previous_suite as observe
recorder = observe.recorder({observer!r})
recorder.session()  # as the observer's pytest_configure does in the collector's pytest
hook = SimpleNamespace(owner="collection", nodes={{}}, spawning=False)
def count():
    hook.nodes.setdefault(hook.owner, {{"children": 0}})["children"] += 1
def counted(event, args):  # as the tag's hook counts a Python it starts
    if event == "subprocess.Popen" and args[1][0] == sys.executable and not hook.spawning:
        count()
start = BaseProcess.start
def spawned(process):  # and as it counts a multiprocessing start, after it
    hook.spawning = True
    try:
        start(process)
    finally:
        hook.spawning = False
    count()
BaseProcess.start = spawned
sys.addaudithook(counted)
ledger = observe.Ledger(recorder, hook)
ledger.install()
hook.owner = {node!r}
inner = "import subprocess, sys; subprocess.run([sys.executable, '-c', 'pass'], env={{}})"
subprocess.run([sys.executable, "-c", inner], env={{}}, check=True)
hook.owner = {other!r}
subprocess.run([sys.executable, *{flags!r}, "-c", "pass"], env={{}}, check=True)
hook.owner = {spawn!r}
# A spawn starts multiprocessing's resource tracker first, below this process and no launch,
# then the child, which makes a store of its own.
code = "from mendari import AuditStore; AuditStore({store!r}).close()"
process = multiprocessing.get_context("spawn").Process(target=exec, args=(code,))
process.start()
process.join(120)
assert process.exitcode == 0, process.exitcode
hook.owner = "collection"
with open(os.path.join(recorder.FOLDER, f"ledger-{{recorder.STEM}}.json"), "x") as out:
    json.dump(ledger.report(), out)
print(json.dumps(hook.nodes))
"""


@pytest.mark.parametrize("flags", [["-I"], ["-I", "-S"], ["-IS"], ["-S"]])
def test_every_python_of_the_environment_reports_through_its_pth_file(
    tmp_path: Path, flags: list[str], templates: dict[str, hook.Template]
) -> None:
    """The collector's hook in a real environment's site-packages, the observer's own ledger
    over a stand-in of the tag's hook, children given no environment at all, and a spawn. A
    Python started isolated and without `site` (`-I -S`, as the tag's
    test_the_local_candidate_is_a_separate_producer starts one) reads no site-packages: it
    cannot report, and its launch is accepted by the options the ledger saw, as `site-less`.
    `-S` alone is not isolated: its launch has no report, and fails."""
    root = tmp_path / "tag"
    environment(root)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    installed = suite.install_child_hook(root, scratch)
    parent = PARENT.format(
        root=str(ROOT),
        observer=str(scratch / "observer.py"),
        node=NODE,
        other=OTHER,
        flags=flags,
        spawn=SPAWNED,
        store=str(tmp_path / "spawned.db"),
    )
    try:
        done = subprocess.run(
            [str(root / ".venv/bin/python"), "-I", "-c", parent],
            env={},
            capture_output=True,
            text=True,
            timeout=180,
        )
    finally:
        installed.unlink()
    assert done.returncode == 0, done.stderr
    found = suite.gather_children(scratch / "children")
    # One report a process: `site` reads this environment's site-packages twice, the line once.
    assert len(list((scratch / "children").glob("*.jsonl"))) == len(found["processes"])
    counts = {owner: n["children"] for owner, n in json.loads(done.stdout).items()}
    assert counts == {NODE: 1, OTHER: 1, SPAWNED: 1}
    run = {"layout": layout(counts), "children": found}
    wanted = templates["later"].summary()
    if flags == ["-S"]:
        with pytest.raises(ValueError, match=f"no report from a launch of {OTHER}"):
            suite.check_children(run, wanted)
        return
    seen = suite.check_children(run, wanted)
    classes = Counter({"nothing": 1, "own": 1})
    classes["nothing" if flags == ["-I"] else "site-less"] += 1
    assert (seen["launches"], seen["below"], seen["classes"]) == (3, 1, dict(classes))
    assert seen["spare"] == 1  # the resource tracker
    assert [p["session"] for p in found["processes"]].count(True) == 1
    (ledger,) = found["ledgers"]
    assert all(entry["process"] for entry in ledger["launches"])


def test_the_observers_own_pytest_processes_declare_themselves_the_collectors(
    tmp_path: Path,
) -> None:
    """A real session of the observer, a controller and a worker, on a stand-in of a tag whose
    environment holds the recorder: each reports itself one of the collector's, with its ledger,
    and a child its test starts is the test's launch."""
    root = tmp_path / "tag"
    environment(root)
    (root / "pytest.ini").write_text("[pytest]\naddopts = -q\n")
    (root / "test_example.py").write_text(
        "import subprocess, sys\n"
        "def test_one():\n"
        "    subprocess.run([sys.executable, '-c', 'pass'], env={}, check=True)\n"
    )
    (root / "conftest.py").write_text(
        "from types import SimpleNamespace\n"
        "import pytest\n"
        "import _previous_suite_observer as observer\n"
        "observer.source = lambda config: {}\n"
        "@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_configure(config):\n"
        "    hook = SimpleNamespace(owner='collection', nodes={}, spawning=False)\n"
        "    config.pluginmanager.register(hook, 'layout-hook')\n"
    )
    out = tmp_path / "run.json"
    suite.observe_session(root, out, 1, lambda folder: {}, children=True)
    found = json.loads(out.read_bytes())["children"]
    sessions = [p["process"] for p in found["processes"] if p["session"]]
    assert len(sessions) == 2 and len(found["processes"]) > 2
    assert sorted(sessions) == sorted(ledger["process"] for ledger in found["ledgers"])


def test_the_ledger_reads_an_interpreters_options_before_its_program() -> None:
    assert observe.interpreter_options(["/x/python3.12", "-I", "-S", "a.py", "-S"]) == "IS"
    assert observe.interpreter_options([b"python", "-ISB", "-c", "pass"]) == "BIS"
    assert observe.interpreter_options(["python", "-X", "dev", "-S"]) == ""
    assert observe.interpreter_options(["python", "-c", "-S"]) == ""
    assert observe.interpreter_options(["/bin/sh", "-c", "python -I -S"]) is None
    assert observe.interpreter_options([]) is None
    assert observe.interpreter_options("python") == ""


def test_the_observer_finds_only_the_recorder_installed_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This suite runs under the tool too, as the latest release's: the observer these tests
    import keeps no ledger over the recorder that watches them, whatever its module's name."""
    config: Any = SimpleNamespace()  # no plugin manager: never asked for
    for module, name in ((child.PREFIX, "one"), (child.name(str(tmp_path)), observe.RECORDER)):
        found = ModuleType(module)
        found.__file__ = str(tmp_path / name)
        monkeypatch.setattr(found, "FOLDER", str(tmp_path), raising=False)
        monkeypatch.setitem(sys.modules, module, found)
    assert observe.recorder() is None and observe.ledger(config) is None
    assert observe.recorder(str(tmp_path / "observer.py")) is found


# -- a recorder beside another --------------------------------------------------------------------

# What a process and those below it do, seen by a recorder: an open before anything is imported, a
# fork that imports the stores itself, then in the process an open of a store, a write to it, and
# SQLite's and psycopg's own connections; a fork made while that process is importing psycopg, by a
# finder asked for it, which imports it too; a fork that does the same with the stores its parent
# wrapped; and a grandchild started with no environment.
WATCHED = """
import os, subprocess, sys
folder, boot = sys.argv[1:]
def use(name):
    import sqlite3, psycopg
    from mendari import AuditStore
    open(os.path.join(folder, name + ".txt"), "w").close()
    store = AuditStore(os.path.join(folder, name + ".db"))
    with store._db.session(exclusive=True) as db:
        db.all("INSERT INTO settings (name, value) VALUES ('child', 'x')")
    store.close()
    sqlite3.connect(os.path.join(folder, name + "-raw.db")).close()
    for connect in (psycopg.connect, psycopg.Connection.connect):
        try:
            connect("postgresql://127.0.0.1:1/" + name, connect_timeout=2)
        except psycopg.OperationalError:
            pass
def forked(name):
    pid = os.fork()
    if pid == 0:
        try:
            use(name)
        finally:
            os._exit(0)
    os.waitpid(pid, 0)
class Importing:
    asked = False  # once: two recorders can ask twice
    @classmethod
    def find_spec(cls, name, path=None, target=None):
        if name == "psycopg" and not cls.asked:
            cls.asked = True
            forked("importing")
open(os.path.join(folder, "first.txt"), "w").close()
forked("early")
names = [getattr(finder, "__name__", "") for finder in sys.meta_path]
sys.meta_path.insert(names.index("PathFinder"), Importing)
use("here")
forked("late")
below = boot + "import sys; open(sys.argv[1], 'w').close()"
subprocess.run([sys.executable, "-c", below, folder + "/below.txt"], env={}, check=True)
"""


def recorder_of(folder: Path, source: str) -> tuple[Path, str]:
    """A recorder of its own session, from `source`: its reports, and the line that loads it."""
    folder.mkdir()
    reports = folder / "children"
    reports.mkdir()
    module = folder / "recorder.py"
    module.write_text(source, encoding="utf-8")
    loaded = ModuleType("loaded")
    exec(compile(source, str(module), "exec"), loaded.__dict__)
    return reports, loaded.line(str(module), str(reports))


def watched(folder: Path, boot: str) -> None:
    folder.mkdir()
    subprocess.run(
        [sys.executable, "-c", boot + WATCHED, str(folder), boot],
        cwd=ROOT,
        # No bytecode: which run writes an import's first is not a recorder's doing.
        env={"PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
        check=True,
        timeout=120,
    )


def told(reports: Path, folder: Path) -> list[tuple[str, list[str]]]:
    """Every line of each report, by how its process began, without what differs between two
    runs (instants, pids, the folder) or is another recorder's own (its reports, and the /proc
    it reads)."""
    found = []
    for path in reports.iterdir():
        first, *lines = [json.loads(line) for line in path.read_text().splitlines()]
        kept = []
        for line in lines:
            where = line.get("created", line.get("file_read", ""))
            if where.startswith("/proc/") or f"{os.sep}children{os.sep}" in where:
                continue
            line.pop("at", None)
            kept.append(json.dumps(line, sort_keys=True).replace(str(folder), "FOLDER"))
        found.append((first["how"], kept))
    return sorted(found)


@pytest.mark.parametrize("order", ["installed first", "installed last"])
@pytest.mark.parametrize("other", ["this tree's", "0.6.0's"])
def test_two_recorders_in_one_process_each_record_the_whole(
    tmp_path: Path, other: str, order: str
) -> None:
    """The suite of a release that holds this tool runs under it: a process its tests start can
    load the installed recorder first and then the one under test (a command that loads it), or
    last (an environment of the test's, whose own `.pth` file comes first). Each tells, line for
    line, what it tells alone, 0.6.0's as published too: nothing twice, nothing as another
    process's."""
    ours = Path(child.__file__).read_text(encoding="utf-8")
    theirs = ours if other == "this tree's" else released_recorder()
    alone = {}
    for name, source in (("installed", ours), ("tested", theirs)):
        reports, line = recorder_of(tmp_path / f"{name}-alone", source)
        work = tmp_path / f"work-{name}"
        watched(work, line)
        alone[name] = told(reports, work)
    for_session, line = recorder_of(tmp_path / "installed", ours)
    for_test, tested = recorder_of(tmp_path / "tested", theirs)
    work = tmp_path / "work"
    watched(work, line + tested if order == "installed first" else tested + line)
    assert told(for_session, work) == alone["installed"]
    assert told(for_test, work) == alone["tested"]
    # The other's report, named by its process, is made in that process: a fork's own opens are
    # never written as its parent's, whichever recorder the fork begins first.
    for path in for_session.iterdir():
        made = [json.loads(line).get("created", "") for line in path.read_text().splitlines()]
        theirs_made = {Path(m).name.split("-")[0] for m in made if m.startswith(str(for_test))}
        assert theirs_made <= {path.name.split("-")[0]}
    # And alone, a recorder tells what was done: each open, write and connection of each process.
    hows = [how for how, _ in alone["installed"]]
    assert hows == ["exec", "exec", "fork", "fork", "fork"]
    for how, lines in alone["installed"]:
        kinds = Counter(kind for line in lines for kind in json.loads(line))
        if how == "fork" or kinds["open"]:
            assert (kinds["open"], kinds["opened"]) == (1, 1)
            assert kinds["wrote"] and kinds["read"] and '{"wrote": null}' not in lines
            assert sum('"location": "postgresql://127.0.0.1:1/' in line for line in lines) == 2


def released_recorder() -> str:
    """0.6.0's recorder, as its tag holds it, or a skip in a clone without the tag."""
    shown = subprocess.run(
        ["git", "show", "v0.6.0:tests/support/previous_suite_child.py"],
        cwd=ROOT,
        env=git_environment(),
        capture_output=True,
        text=True,
    )
    if shown.returncode:
        pytest.skip("v0.6.0 is not in this clone")
    return shown.stdout


# -- a store a parent made for its child to read --------------------------------------------------

THIRD = "tests/test_example.py::test_three"
COPYING = """
import json, os, shutil, subprocess, sys
from types import SimpleNamespace
sys.path.insert(0, {root!r})
from tests.support import previous_suite as observe
recorder = observe.recorder({observer!r})
recorder.session()  # as the observer's pytest_configure does in the collector's pytest
hook = SimpleNamespace(owner="collection", nodes={{}}, spawning=False)
def counted(event, args):  # as the tag's hook counts a Python it starts
    if event == "subprocess.Popen" and args[1][0] == sys.executable:
        hook.nodes.setdefault(hook.owner, {{"children": 0}})["children"] += 1
sys.addaudithook(counted)
ledger = observe.Ledger(recorder, hook)
ledger.install()
def child(path):  # a child of the test opens a store, as the tag's benchmarks do
    code = f"from mendari import AuditStore; AuditStore({{path!r}}).close()"
    subprocess.run([sys.executable, "-c", code], env={{}}, check=True)
folder = {folder!r}
seed, copied = os.path.join(folder, "seed.db"), os.path.join(folder, "verify.db")
# Before any launch of its owner: what the session makes then is not for a child.
hook.owner = {third!r}
shutil.copyfile({stray!r}, os.path.join(folder, "early.db"))
child(os.path.join(folder, "third.db"))
child(os.path.join(folder, "early.db"))
child({stray!r})  # made before this session, by nobody it observed
hook.owner = {node!r}
child(seed)  # the child makes the store: the release's own layout
shutil.copyfile(seed, copied)  # the test's own process copies it, as bench_data's targets do
child(copied)  # and a later child reads the copy
hook.owner = {other!r}
child(os.path.join(folder, "other.db"))
child(copied)  # the same copy, made during another test
hook.owner = "collection"
with open(os.path.join(recorder.FOLDER, f"ledger-{{recorder.STEM}}.json"), "x") as out:
    json.dump(ledger.report(), out)
print(json.dumps(hook.nodes))
"""


def alone(run: Document, owner: str) -> Document:
    """The run as if `owner` were its only test: its launches, and the processes that were
    theirs."""
    found = copy.deepcopy(run)
    launches, _ = suite._attribute(found["children"], [])
    others = {
        suite._key(p["process"]) for e in launches if e["owner"] != owner for p in e["processes"]
    }
    found["children"]["processes"] = [
        p for p in found["children"]["processes"] if suite._key(p["process"]) not in others
    ]
    for ledger in found["children"]["ledgers"]:
        ledger["launches"] = [e for e in ledger["launches"] if e["owner"] == owner]
    counts = {owner: run["layout"]["nodes"][owner]["children"]}
    found["layout"] = layout(counts)
    return found


@pytest.mark.usefixtures("this_release")
def test_a_store_the_tests_own_process_made_for_its_child_is_the_parents(
    tmp_path: Path, templates: dict[str, hook.Template]
) -> None:
    """The tag's benchmarks: a child makes a store, the test's own process copies it, and a
    later child reads the copy, at the release's own layout. Accepted as `parent` by what the
    session's ledger saw it create, during the same test and before the launch; a copy made
    during another test, one made before the test's first launch and one nobody was seen to
    make are refused, though each is at the release's own layout."""
    root = tmp_path / "tag"
    environment(root)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    folder = tmp_path / "stores"
    folder.mkdir()
    stray = tmp_path / "stray.db"
    AuditStore(stray).close()  # this tree's own layout, made outside the session
    installed = suite.install_child_hook(root, scratch)
    script = COPYING.format(
        root=str(ROOT),
        observer=str(scratch / "observer.py"),
        folder=str(folder),
        stray=str(stray),
        node=NODE,
        other=OTHER,
        third=THIRD,
    )
    try:
        done = subprocess.run(
            [str(root / ".venv/bin/python"), "-I", "-c", script],
            env={},
            capture_output=True,
            text=True,
            timeout=180,
        )
    finally:
        installed.unlink()
    assert done.returncode == 0, done.stderr
    counts = {owner: n["children"] for owner, n in json.loads(done.stdout).items()}
    assert counts == {NODE: 2, OTHER: 2, THIRD: 3}
    run = {"layout": layout(counts), "children": suite.gather_children(scratch / "children")}
    wanted = templates["later"].summary()
    (ledger,) = run["children"]["ledgers"]
    made = {(c["owner"], Path(c["location"]).name) for c in ledger["created"]}
    assert (NODE, "verify.db") in made and (THIRD, "early.db") not in made
    seen = suite.check_children(alone(run, NODE), wanted)
    assert seen["classes"] == {"own": 1, "parent": 1}
    for owner in (OTHER, THIRD):
        with pytest.raises(ValueError, match=f"a launch of {owner} read the release's own"):
            suite.check_children(alone(run, owner), wanted)
    # The session read the seed a child made, for the copy: without that read, it is a copy of
    # nothing seen.
    assert (NODE, "seed.db") in {
        (r["owner"], Path(r["location"]).name) for r in ledger["file_reads"]
    }
    taken, ledger["file_reads"] = ledger["file_reads"], []
    with pytest.raises(ValueError, match=f"a launch of {NODE} read the release's own"):
        suite.check_children(alone(run, NODE), wanted)
    ledger["file_reads"] = taken
    # Without what the ledger saw made, the copy is no parent's.
    ledger["created"] = []
    with pytest.raises(ValueError, match=f"a launch of {NODE} read the release's own"):
        suite.check_children(alone(run, NODE), wanted)


@pytest.mark.usefixtures("this_release")
def test_a_store_a_launched_process_made_for_its_own_child_is_the_parents(
    reports: Path, tmp_path: Path, templates: dict[str, hook.Template]
) -> None:
    """The tag's bench scripts: the launched Python starts a child that makes a store, copies
    it and starts another child that reads the copy. The copy is the parent's, by the launched
    process's own report of creating it before the reader began."""
    seed, copied = tmp_path / "seed.db", tmp_path / "verify.db"
    opening = boot(reports) + "from mendari import AuditStore\nimport sys\n"
    opening += "AuditStore(sys.argv[1]).close()\n"
    code = (
        "import shutil, subprocess, sys\n"
        "def child(path):\n"
        f"    subprocess.run([sys.executable, '-c', {opening!r}, path], env={{}}, check=True)\n"
        f"child({str(seed)!r})\n"
        f"shutil.copyfile({str(seed)!r}, {str(copied)!r})\n"
        f"child({str(copied)!r})\n"
    )
    at = launch(reports, code)
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    wanted = templates["later"].summary()
    assert suite.check_children(run, wanted)["classes"] == {"parent": 1}
    # Without the launched process's read of the seed, the copy is of nothing seen.
    without = copy.deepcopy(run)
    for found in without["children"]["processes"]:
        found["file_reads"] = [
            r for r in found.get("file_reads", []) if Path(r["location"]) != seed
        ]
    with pytest.raises(ValueError, match="no child of the test made, nor a parent"):
        suite.check_children(without, wanted)
    # Without the launched process's report of the copy, nothing shows who made it.
    for found in run["children"]["processes"]:
        found["created"] = [c for c in found.get("created", []) if Path(c["location"]) != copied]
    with pytest.raises(ValueError, match="no child of the test made, nor a parent"):
        suite.check_children(run, wanted)


def test_a_child_records_each_file_it_creates_once_and_a_sqlite_file_it_makes(
    reports: Path, tmp_path: Path
) -> None:
    made, empty, existing = tmp_path / "made.txt", tmp_path / "made.db", tmp_path / "there.db"
    existing.write_bytes(b"")
    code = (
        "import os, sqlite3\n"
        f"open({str(made)!r}, 'w').close()\nopen({str(made)!r}, 'w').close()\n"
        f"open({str(made)!r}).close()\n"
        f"sqlite3.connect({str(empty)!r}).close()\n"
        f"sqlite3.connect({str(existing)!r}).close()\n"
    )
    launch(reports, code, "-I", env={})
    (process,) = suite.gather_children(reports)["processes"]
    assert [Path(c["location"]).name for c in process["created"]] == ["made.txt", "made.db"]
    assert child.sqlite_made("file:/x/ro.db?mode=ro") is None
    assert child.sqlite_made(":memory:") is None and child.sqlite_made(existing) is None
    assert child.made_file(3, os.O_CREAT) is None and child.made_file("a", os.O_RDONLY) is None


@pytest.mark.parametrize(
    ("statement", "found"),
    [
        ('CREATE DATABASE "e7_ab_bench" TEMPLATE "e7_ab_seed"', ("e7_ab_bench", "e7_ab_seed")),
        (b"create database x template = Y", ("x", "y")),
        ('  CREATE DATABASE "a""b"', ('a"b', None)),
        ("SELECT 'CREATE DATABASE x'", None),
        ("DROP DATABASE x", None),
        (None, None),
    ],
)
def test_the_ledger_reads_the_database_a_statement_makes(statement: Any, found: Any) -> None:
    assert observe.database_made(statement) == found


def opened_store(
    location: str, state: str, *, at: int, ended: int, backend: str = "postgres"
) -> Document:
    """An open as a child's report gives it: where, what its one read found, and when it began
    and ended."""
    return {
        "backend": backend,
        "store": "mendari-engine",
        "location": location,
        "read_only": False,
        "reads": [{**ELSEWHERE, "backend": backend, "state": state}],
        "raised": False,
        "migrated": None,
        "wrote": False,
        "at": at,
        "ended": ended,
        "count": 1,
    }


def postgres_run(*, source: str | None, at: int, reader: str, seeded: int = 8) -> Document:
    """A launch's child that makes the seed database (its open ends at `seeded`), then the
    test's own process makes the benchmark database from it (the ledger's record, at `at`),
    then a later launch's child reads it through `reader`, a pooler or a proxy, at the
    release's own layout."""
    found = synthetic([(NODE, 5, 100), (NODE, 20, 101)], [(6, [[10, 1]]), (21, [[10, 1]])])
    server = "postgresql://127.0.0.1:5432"
    found["processes"][1]["opens"] = [
        opened_store(f"{server}/e7_ab_seed", "absent", at=7, ended=seeded)
    ]
    found["processes"][2]["opens"] = [
        opened_store(f"{reader}/e7_ab_bench", "release", at=25, ended=26)
    ]
    found["ledgers"][0]["created"] = [
        {
            "owner": NODE,
            "location": f"{server}/e7_ab_bench",
            "at": at,
            "how": "database",
            "source": source,
        }
    ]
    return {"layout": layout({NODE: 2}), "children": found}


@pytest.fixture
def stated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reads that say which catalog they are, for the rule alone."""
    monkeypatch.setattr(suite, "release_catalogs", lambda wanted: {})
    monkeypatch.setattr(suite, "child_state", lambda read, wanted, release: read["state"])


@pytest.mark.usefixtures("stated")
def test_a_database_the_tests_own_process_copied_for_its_child_is_the_parents() -> None:
    """test_bench_data_grid: `CREATE DATABASE ... TEMPLATE` the seed a child made, then the
    child reads the copy through PgBouncer or a proxy of its own, on another port."""
    good = postgres_run(source="e7_ab_seed", at=10, reader="postgresql://127.0.0.1:6432")
    assert suite.check_children(good, WANTED)["classes"] == {"own": 1, "parent": 1}
    for damaged in (
        postgres_run(source="e7_other", at=10, reader="postgresql://127.0.0.1:6432"),
        postgres_run(source="e7_ab_seed", at=30, reader="postgresql://127.0.0.1:6432"),
        postgres_run(source="e7_ab_seed", at=10, reader="postgresql://10.0.0.9:5432"),
        # The seed a child made, but only after the copy was taken: the copy holds another.
        postgres_run(source="e7_ab_seed", at=10, reader="postgresql://127.0.0.1:6432", seeded=15),
        # No TEMPLATE: Postgres copies template1, which no child made.
        postgres_run(source=None, at=10, reader="postgresql://127.0.0.1:6432"),
    ):
        with pytest.raises(ValueError, match="nor a parent of the reader"):
            suite.check_children(damaged, WANTED)


SEED, COPY = "/run/node/seed.db", "/run/node/copy.db"


def file_run(
    *, session: Document | None = None, reader: Document | None = None, seeded: int = 8
) -> Document:
    """A launch's child makes the seed file (its open ends at `seeded`); a later launch's child,
    started at 21, opens a copy at 25 and finds the release's own layout. `session` and `reader`
    are what the test's own process and the reader each made (`created`) and read
    (`file_reads`)."""
    found = synthetic([(NODE, 5, 100), (NODE, 20, 101)], [(6, [[10, 1]]), (21, [[10, 1]])])
    found["processes"][1]["opens"] = [
        opened_store(SEED, "absent", at=7, ended=seeded, backend="sqlite")
    ]
    found["processes"][2]["opens"] = [
        opened_store(COPY, "release", at=25, ended=26, backend="sqlite")
    ]
    for place, made in ((found["ledgers"][0], session), (found["processes"][2], reader)):
        made = made or {}
        place["created"] = [
            {"owner": NODE, "location": where, "at": at, "how": "file", "source": None}
            for where, at in made.get("created", [])
        ]
        place["file_reads"] = [
            {"owner": NODE, "location": where, "at": at} for where, at in made.get("read", [])
        ]
    return {"layout": layout({NODE: 2}), "children": found}


@pytest.mark.usefixtures("stated")
def test_a_copy_is_the_parents_only_where_its_maker_read_a_store_a_child_made_first() -> None:
    """A file at the release's own layout is a parent's copy only where the process that made it
    also read a store a child of the same test had made, both before the reader read it: the
    tag's `path.open("xb")` before the seed's `open("rb")`, and SQLite's backup from the seed
    into a file the reader made itself before it opened it."""
    copied = {"created": [(COPY, 10)], "read": [(SEED, 12)]}
    assert suite.check_children(file_run(session=copied), WANTED)["classes"] == {
        "own": 1,
        "parent": 1,
    }
    own = {"created": [(COPY, 22)], "read": [(SEED, 23)]}
    assert suite.check_children(file_run(reader=own), WANTED)["classes"] == {
        "own": 1,
        "parent": 1,
    }
    for damaged in (
        file_run(session={"created": [(COPY, 10)]}),  # a copy of nothing anyone was seen to read
        file_run(session={"created": [(COPY, 10)], "read": [("/elsewhere/stray.db", 12)]}),
        file_run(session=copied, seeded=13),  # read before a child had made the seed
        file_run(session={"created": [(COPY, 10)], "read": [(SEED, 22)]}),  # after the launch
        file_run(reader={"created": [(COPY, 30)], "read": [(SEED, 23)]}),  # after its read
        file_run(reader={"created": [(COPY, 22)], "read": [(SEED, 27)]}),
    ):
        with pytest.raises(ValueError, match="nor a parent of the reader"):
            suite.check_children(damaged, WANTED)


def test_a_process_is_told_by_its_true_pid_whatever_os_getpid_says(
    reports: Path, tmp_path: Path
) -> None:
    """Code under test may replace `os.getpid`: with any other number, one process stays one
    report; with its parent's, a fork still has its own."""
    code = (
        "import os\n"
        "real = os.getpid\n"
        "def make(name):\n"
        f"    open(os.path.join({str(tmp_path)!r}, name), 'w').close()\n"
        "os.getpid = lambda: 4242\n"
        "make('replaced')\n"
        "os.getpid = real\n"
        "make('restored')\n"
        "os.getpid = lambda pid=real(): pid\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    make('forked')\n"
        "    os._exit(0)\n"
        "os.waitpid(pid, 0)\n"
    )
    launch(reports, code, "-I", env={})
    processes = suite.gather_children(reports)["processes"]
    # Its own files alone: a recorder that watches this test too makes a report in each process.
    told = {
        p["how"][0]: [
            Path(c["location"]).name
            for c in p["created"]
            if Path(c["location"]).parent == tmp_path.resolve()
        ]
        for p in processes
    }
    assert len(processes) == 2
    assert told == {"exec": ["replaced", "restored"], "fork": ["forked"]}


def test_an_open_of_a_file_already_there_creates_nothing(reports: Path, tmp_path: Path) -> None:
    """`O_CREAT` makes a file only where none was: appending to one, or opening it for a lock,
    makes nothing; emptying it (`O_TRUNC`) does. And a SQLite file it reads is kept, once."""
    there, emptied, new = tmp_path / "there.db", tmp_path / "emptied.db", tmp_path / "new.txt"
    there.write_bytes(b"SQLite format 3\x00")
    emptied.write_bytes(b"x")
    code = (
        "import os\n"
        f"open({str(there)!r}, 'ab').close()\n"
        f"os.close(os.open({str(there)!r}, os.O_RDWR | os.O_CREAT))\n"
        f"open({str(there)!r}, 'rb').close()\nopen({str(there)!r}, 'rb').close()\n"
        f"open({str(emptied)!r}, 'wb').close()\n"
        f"open({str(new)!r}, 'ab').close()\n"
    )
    launch(reports, code, "-I", env={})
    (process,) = suite.gather_children(reports)["processes"]
    assert [Path(c["location"]).name for c in process["created"]] == ["emptied.db", "new.txt"]
    assert [Path(c["location"]).name for c in process["file_reads"]] == ["there.db"]
    assert child.made_file(str(there), os.O_RDWR | os.O_CREAT) is None
    assert child.made_file(str(there), os.O_WRONLY | os.O_TRUNC) == str(there.resolve())


@pytest.mark.usefixtures("stated")
def test_an_in_memory_database_is_the_reading_processs_own() -> None:
    found = synthetic([(NODE, 5, 100)], [(6, [[10, 1]])])
    found["processes"][1]["opens"] = [
        opened_store(":memory:", "release", at=7, ended=8, backend="sqlite")
    ]
    run = {"layout": layout({NODE: 1}), "children": found}
    assert suite.check_children(run, WANTED)["classes"] == {"own": 1}
    found["processes"][1]["opens"][0]["location"] = "/elsewhere.db"
    with pytest.raises(ValueError, match="no child of the test made"):
        suite.check_children(run, WANTED)


# -- a launch of another environment's Python -----------------------------------------------------


def test_another_environments_python_reports_only_with_the_line_in_its_site_packages(
    tmp_path: Path, templates: dict[str, hook.Template]
) -> None:
    """A test that starts a Python of an environment other than the tag's: with the collector's
    line installed in that environment too, it reports and is accepted; without it nothing
    reports, and the refusal names the program the launch ran."""
    root = tmp_path / "second"
    environment(root)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    reports = scratch / "children"
    python = str(root / ".venv/bin/python")
    wanted = templates["later"].summary()
    installed = suite.install_child_hook(root, scratch)
    try:
        at = started([python, "-I", "-c", "pass"], env={})
    finally:
        installed.unlink()
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    assert suite.check_children(run, wanted)["classes"] == {"nothing": 1}
    assert at["program"] == python
    for found in reports.iterdir():
        found.unlink()
    at = started([python, "-I", "-c", "pass"], env={})
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    name = Path(at["program"]).name
    with pytest.raises(ValueError, match=rf"no report from a launch of {NODE} \({name} ran"):
        suite.check_children(run, wanted)


def test_the_ledger_names_the_program_a_launch_runs(tmp_path: Path) -> None:
    tool = tmp_path / "bin" / "tool"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    path = {"PATH": str(tool.parent)}
    linked = tmp_path / "bin" / "sh"
    linked.symlink_to(tool)
    assert observe.program_of(None, ["tool", "-x"], path, None) == str(tool)
    assert observe.program_of(None, ["./tool"], {}, tool.parent) == str(tool)
    assert observe.program_of(str(tool), ["anything"], {}, None) == str(tool)
    assert observe.program_of(None, ["sh", "-c", "true"], path, None) == str(linked)
    assert observe.program_of(None, "absent-program", path, None) == "absent-program"
    assert observe.program_of(None, [], path, None) is None
    assert observe.program_of(None, [object()], path, None) is None  # never raises


@pytest.mark.skipif(not POSTGRES_URL, reason="a database made on the test server")
def test_the_ledger_records_a_database_its_process_makes_after_a_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """psycopg's own cursor, wrapped once psycopg is imported: a database made before its
    owner's first launch is no parent's; one made after it is, by host and name; a statement
    that fails makes nothing."""
    import psycopg

    monkeypatch.setattr(psycopg.Cursor, "execute", psycopg.Cursor.execute)  # restored after
    hook = SimpleNamespace(owner=NODE, nodes={NODE: {"children": 0}})
    ledger = observe.Ledger(child, hook)
    ledger.watch_postgres()
    names = [f"ledger_{os.getpid()}_{n}_{time.monotonic_ns()}" for n in range(2)]
    try:
        with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
            connection.execute(f'CREATE DATABASE "{names[0]}"')
            hook.nodes[NODE]["children"] = 1
            ledger.sync(time.monotonic_ns(), "subprocess.Popen")
            connection.execute(f'CREATE DATABASE "{names[1]}" TEMPLATE "{names[0]}"'.encode())
            with pytest.raises(psycopg.Error):
                connection.execute(f'CREATE DATABASE "{names[1]}"')
    finally:
        with psycopg.connect(POSTGRES_URL, autocommit=True) as connection:
            for name in names:
                connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    (made,) = ledger.report()["created"]
    host = urlsplit(POSTGRES_URL).hostname
    assert suite._place(made["location"]) == ("postgres", host, names[1])
    assert (made["owner"], made["how"], made["source"]) == (NODE, "database", names[0])


# -- a launch with no report, by what the kernel saw it execute ------------------------------------

T = execs.TICK
ROOT_PROCESS = (10, 0)  # the collector's own process: pid 10, started in tick 0 (at 5 ns)
EXEC_PROOF = ROOT / "notes/plans/e6-trials/exec-observer"


def shell(below: tuple[str, str] = ("true", "/usr/bin/true"), *extra: str) -> list[str]:
    """bpftrace's lines for a launch of `bash` (pid 100, its start in tick 1) that starts `sh`,
    which executes `below`."""
    return [
        f"fork\t6\t10\t5\t100\t{T + 5}",
        f"exec\t7\t100\t{T + 5}\tbash\t/usr/bin/bash",
        f"fork\t8\t100\t{T + 5}\t101\t{T + 8}",
        f"exec\t9\t101\t{T + 8}\tdash\t/usr/bin/sh",
        f"fork\t10\t101\t{T + 8}\t102\t{T + 10}",
        f"exec\t11\t102\t{T + 10}\t{below[0]}\t{below[1]}",
        *extra,
        f"exit\t12\t102\t{T + 10}",
        f"exit\t13\t101\t{T + 8}",
        f"exit\t14\t100\t{T + 5}",
    ]


# The marker `start` runs once the observer began, by a process the collector did not make here:
# its fork, exec and exit show every probe attached by instant 4, before the launch (at 5).
MARKER = ["fork\t2\t9\t1\t50\t2", "exec\t3\t50\t2\ttrue\t/usr/bin/true", "exit\t4\t50\t2"]


def printed(events: list[str], *, end: bool = True, lost: str = "", marker: bool = True) -> str:
    """The record as bpftrace prints it: its begin, the events, its end and its counts."""
    events = (MARKER if marker else []) + events
    kinds = Counter(line.split("\t")[0] for line in events)
    lines = ["begin\t1", *events]
    if end:
        lines.append("end\t99")
        lines += [f"@{k}: {kinds[k] + (k == lost)}" for k in execs.EVENTS] + [""]
    return "\n".join(lines) + "\n"


def unreported(events: list[str], *, process: int = 100, **options: Any) -> Document:
    """A run in which the hook counted one launch of `process` (its start in tick 1) and nothing
    of it reported, with the record of what was executed."""
    found = synthetic([(NODE, 5, process)], [])
    return {
        "layout": layout({NODE: 1}),
        "children": found,
        "execs": execs.read(printed(events, **options), ROOT_PROCESS),
    }


@pytest.mark.usefixtures("no_manifests")
def test_a_shell_that_ran_no_python_is_accepted_by_what_it_executed() -> None:
    """bash runs sh, which runs true: no Python ran under the launch, and the record is whole."""
    run = unreported(shell())
    seen = suite.check_children(run, WANTED)
    assert (seen["launches"], seen["classes"]) == (1, {execs.NO_PYTHON: 1})
    assert [p["process"][0] for p in run["execs"]["processes"]] == [100, 101, 102]


@pytest.mark.usefixtures("no_manifests")
@pytest.mark.parametrize(
    "below",
    [
        ("python3.12", "/usr/bin/python3"),  # the interpreter, by the kernel's executable
        ("python3.12", "/tmp/x/run-it"),  # a `#!` script: the kernel maps its interpreter
        ("pytest", "/w/.venv/bin/pytest"),  # an entry point of an environment
        ("pypy3", "/opt/pypy3"),
        ("", "/usr/bin/odd"),  # an executable the record does not name
        ("x" * (execs.STRLEN - 1), "/usr/bin/long"),  # a name cut at bpftrace's length
        # The dynamic loader runs any program it is given, which is then never executed.
        ("ld-linux-x86-64.so.2", "/lib64/ld-linux-x86-64.so.2"),
        ("ld-musl-x86_64.so.1", "/lib/ld-musl-x86_64.so.1"),
        ("ld.so", "/usr/bin/ld.so"),
        # A program from no named file: a memfd, or a descriptor executed (fexecve).
        ("memfd:x", "/dev/fd/3"),
        ("true", "/proc/self/fd/3"),
        # A program that has another process start one, outside what the launch made.
        ("docker", "/usr/bin/docker"),
        ("podman", "/usr/bin/podman"),
        ("systemd-run", "/usr/bin/systemd-run"),
        ("ssh", "/usr/bin/ssh"),
    ],
)
def test_a_shell_whose_grandchild_ran_a_python_and_reported_nothing_is_refused(
    below: tuple[str, str],
) -> None:
    run = unreported(shell(below))
    with pytest.raises(ValueError, match=rf"no report from a launch of {NODE} \(.* ran under it"):
        suite.check_children(run, WANTED)


@pytest.mark.usefixtures("no_manifests")
def test_a_launch_with_no_report_and_no_record_of_what_it_executed_is_refused() -> None:
    run = unreported(shell())
    del run["execs"]
    with pytest.raises(ValueError, match="nothing of it reported: no record of what it executed"):
        suite.check_children(run, WANTED)


@pytest.mark.usefixtures("no_manifests")
def test_a_reused_pid_is_told_apart_by_its_start_time() -> None:
    """Pid 100 was a Python earlier, in tick 0, and ended; the launch is pid 100 again, in tick
    1, and ran none. The ledger's start time picks the launch's process; with the earlier one's,
    the launch is refused; with one tick holding two processes of that pid, it is refused too."""
    earlier = [
        "fork\t2\t10\t5\t100\t3",
        "exec\t3\t100\t3\tpython3.12\t/usr/bin/python3",
        "exit\t4\t100\t3",
    ]
    run = unreported(earlier + shell())
    assert suite.check_children(run, WANTED)["classes"] == {execs.NO_PYTHON: 1}
    run["children"]["ledgers"][0]["launches"][0]["process"] = [100, 0]
    with pytest.raises(ValueError, match=r"python3\.12 ran under it"):
        suite.check_children(run, WANTED)
    twin = [f"fork\t6\t10\t5\t100\t{T + 6}", f"exec\t7\t100\t{T + 6}\tbash\t/usr/bin/bash"]
    with pytest.raises(ValueError, match="two processes match it"):
        suite.check_children(unreported(shell() + twin), WANTED)


@pytest.mark.usefixtures("no_manifests")
@pytest.mark.parametrize(
    ("damage", "why"),
    [
        ("cut short", "cut short: the observer stopped before its end"),
        ("lost", "lost exec events"),
        ("torn", "ends part way through a line"),
        ("unreadable", "an unreadable line"),
        ("not its", "its process is not in the record"),
        ("no exec", "its process execute nothing"),
        ("began after", "the record began after it"),
        ("probes late", "the record shows its observer watching only after it"),
        ("no exit seen", "never shows every probe attached"),
        ("did not end", "did not end before the record did"),
        ("no start time", "no process with a start time"),
    ],
)
def test_a_record_that_cannot_show_the_whole_launch_refuses_it(damage: str, why: str) -> None:
    events, options = shell(), dict[str, Any]()
    if damage == "cut short":  # the observer died: no end, no counts
        options = {"end": False}
    elif damage == "lost":
        options = {"lost": "exec"}
    elif damage == "unreadable":
        events.append("exec\t15\tnot a number")
    elif damage == "not its":
        events = [line.replace("\t100\t", "\t200\t") for line in events]
    elif damage == "no exec":
        events = [line for line in events if not line.startswith("exec\t7\t")]
    elif damage == "did not end":
        events = [line for line in events if not line.startswith("exit\t12\t")]
    elif damage == "probes late":  # bpftrace's BEGIN runs before its probes are attached
        options = {"marker": False}
    elif damage == "no exit seen":
        options = {"marker": False}
        events = [line for line in events if not line.startswith("exit\t")]
    run = unreported(events, **options)
    if damage == "torn":
        run["execs"] = execs.read(printed(events, end=False)[:-1], ROOT_PROCESS)
    elif damage == "began after":
        run["execs"]["begin"] = 5
    elif damage == "no start time":
        run["children"]["ledgers"][0]["launches"][0]["process"] = [100, None]
    with pytest.raises(ValueError, match=why):
        suite.check_children(run, WANTED)


def test_the_record_keeps_what_the_collector_made_by_who_made_it() -> None:
    """A process handed to another parent when its own ended is still its maker's; a process the
    collector did not make is not kept."""
    elsewhere = [f"fork\t6\t30\t5\t300\t{T}", f"exec\t7\t300\t{T}\tpython3.12\t/usr/bin/python3"]
    record = execs.read(printed(shell() + elsewhere), ROOT_PROCESS)
    assert record["faults"] == []
    assert (record["begin"], record["watching"]) == (1, 4)  # each kind first seen: 2, 3 and 4
    assert {p["process"][0]: p["maker"][0] for p in record["processes"]} == {
        100: 10,
        101: 100,
        102: 101,
    }


def test_the_observer_s_own_record_of_a_shell_and_a_python_decides_each() -> None:
    """bpftrace 0.27.1 in a privileged Linux container (notes/plans/e6-previous-suite.md),
    started and stopped by `start` and `stop`: the marker, then bash ran sh, which ran /bin/true,
    then bash ran sh, which ran python3; then the same shell with the observer killed before its
    end. What `stop` kept gives the record again."""
    whole = json.loads((EXEC_PROOF / "whole.json").read_text())
    record = execs.read((EXEC_PROOF / "whole.txt").read_text(), tuple(whole["root"]))
    assert record["faults"] == []
    execs.kept(EXEC_PROOF / "whole", record)
    assert record["begin"] < record["watching"] < min(a["at"] for a in whole["launches"].values())
    decided = {name: execs.account(record, at) for name, at in whole["launches"].items()}
    assert decided == {
        "bash -c 'sh -c /bin/true'": None,
        "bash -c 'sh -c python3'": "python3.12 ran under it (/usr/local/bin/python3)",
    }
    killed = json.loads((EXEC_PROOF / "killed.json").read_text())
    record = execs.read((EXEC_PROOF / "killed.txt").read_text(), tuple(killed["root"]))
    (at,) = killed["launches"].values()
    assert "cut short" in (execs.account(record, at) or "")


def test_the_observer_s_program_prints_what_the_reader_reads() -> None:
    """Each probe prints one kind of line and counts it, and the end prints every count."""
    for kind in execs.EVENTS:
        assert execs.PROGRAM.count(f'printf("{kind}\\t') == 1
        assert f"@{kind} = count();" in execs.PROGRAM and f"print(@{kind});" in execs.PROGRAM
    assert f"max_strlen = {execs.STRLEN}" in execs.PROGRAM


def test_the_exec_observer_runs_around_a_session_on_a_template_and_stops_whatever_ends_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Started with the recorder, before the session, and stopped after it, a session cut short
    too; never for a session without the recorder."""
    root = tmp_path / "tag"
    (root / ".venv/lib/python3.12/site-packages").mkdir(parents=True)
    seen: list[str] = []

    def begun(binary: str, folder: Path) -> str:
        seen.append(f"start {binary}")
        return "watching"

    def ended(watcher: str, process: Any, kept: Path) -> Document:
        seen.append(f"stop {watcher} into {kept.name}")
        return {"format": execs.FORMAT}

    def cut(*args: Any, **kwargs: Any) -> Any:
        seen.append("session")
        raise subprocess.TimeoutExpired("python", 1)

    monkeypatch.setattr(execs, "start", begun)
    monkeypatch.setattr(execs, "stop", ended)
    monkeypatch.setattr(execs, "own_process", lambda: (1, 1))
    monkeypatch.setattr(subprocess, "run", cut)
    with pytest.raises(subprocess.TimeoutExpired):
        suite.observe_session(
            root, tmp_path / "a.json", 0, lambda folder: {}, children=True, execs="/bpftrace"
        )
    assert seen == ["start /bpftrace", "session", "stop watching into a"]
    seen.clear()
    with pytest.raises(subprocess.TimeoutExpired):
        suite.observe_session(root, tmp_path / "b.json", 0, lambda folder: {}, execs="/bpftrace")
    assert seen == ["session"]


def test_the_observer_waits_until_its_marker_shows_every_probe_attached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`begin` is printed before bpftrace attaches its probes: `start` returns only once a fork,
    an exec and an exit were printed, running its marker until they are."""
    out = tmp_path / "execs.txt"
    marked: list[list[str]] = []

    class Printing:
        def __init__(self, command: list[str], **kwargs: Any) -> None:
            assert command[:2] == ["sudo", "-n"]
            kwargs["stdout"].write(b"begin\t1\n")
            kwargs["stdout"].flush()
            self.stdout = kwargs["stdout"]

        def poll(self) -> None:
            return None

    def marker(command: list[str], **kwargs: Any) -> Any:
        marked.append(command)
        lines = {1: "fork\t2\t1\t1\t50\t2\n", 2: "exec\t3\t50\t2\ttrue\t/usr/bin/true\n"}
        with out.open("a") as handle:
            handle.write(lines.get(len(marked), "exit\t4\t50\t2\n"))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "Popen", Printing)
    monkeypatch.setattr(subprocess, "run", marker)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    observer = execs.start("/bpftrace", tmp_path)
    for stream in observer.streams:
        stream.close()
    assert marked == [[execs.MARKER]] * 3
    assert execs.read(out.read_text() + "end\t5\n", (1, 0))["watching"] == 4


@pytest.mark.parametrize(
    ("early", "begun", "launched"),
    [(0, False, 1), (2, False, 3), (execs.LAUNCHES, False, execs.LAUNCHES), (1, True, 1)],
)
def test_an_observer_that_ended_before_it_printed_is_launched_again_and_one_that_began_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, early: int, begun: bool, launched: int
) -> None:
    """bpftrace's file fails at times to mount itself: nothing was watched, and none is lost."""
    launches: list[int] = []

    class Launched:
        def __init__(self, command: list[str], **kwargs: Any) -> None:
            launches.append(1)
            self.ended = len(launches) <= early
            if self.ended:
                kwargs["stderr"].write(b"open dir error: No such file or directory\n")
                kwargs["stderr"].flush()
            if begun or not self.ended:
                kwargs["stdout"].write(b"begin\t1\n")
            if not self.ended:
                kwargs["stdout"].write(b"fork\t2\t1\t1\t50\t2\nexec\t3\t50\t2\ttrue\t/true\n")
                kwargs["stdout"].write(b"exit\t4\t50\t2\n")
            kwargs["stdout"].flush()

        def poll(self) -> int | None:
            return 1 if self.ended else None

        def wait(self, timeout: float) -> int:
            return 1

    monkeypatch.setattr(subprocess, "Popen", Launched)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    if early == launched:
        with pytest.raises(ValueError, match="did not begin"):
            execs.start("/bpftrace", tmp_path)
    else:
        for stream in execs.start("/bpftrace", tmp_path).streams:
            stream.close()
        assert (tmp_path / "execs.txt").read_text().count("begin") == 1
    assert len(launches) == launched
    assert (tmp_path / "execs.err").read_text().count("open dir error") == early  # each is kept


def test_the_observers_own_output_is_kept_and_the_record_is_read_again_from_it(
    tmp_path: Path,
) -> None:
    """What bpftrace printed and said is kept beside the run's report, and reading the run
    derives its record again from it: a record changed after, or a missing or changed output, is
    refused."""
    text = printed(shell())
    folder = tmp_path / "evidence"
    folder.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    (work / "execs.txt").write_text(text)
    (work / "execs.err").write_text("WARNING: something bpftrace said\n")
    observer = execs.Observer(
        subprocess.Popen(["true"]),
        work / "execs.txt",
        ((work / "a").open("xb"), (work / "b").open("xb")),
    )
    record = execs.stop(observer, ROOT_PROCESS, folder / "run-1")
    assert record == execs.read(text, ROOT_PROCESS)
    assert sorted(p.name for p in folder.iterdir()) == ["run-1.execs.err", "run-1.execs.txt.gz"]
    assert (folder / "run-1.execs.err").read_text() == "WARNING: something bpftrace said\n"
    run = {"execs": record, "layout": {}}
    (folder / "run-1.json").write_bytes(json.dumps(run).encode())
    assert suite.read_run(folder, 1, 1 << 20)["execs"] == record
    changed = copy.deepcopy(run)
    changed["execs"]["processes"][-1]["execs"][0]["exe"] = "dash"
    (folder / "run-1.json").write_bytes(json.dumps(changed).encode())
    with pytest.raises(ValueError, match="not the one its observer's output gives"):
        suite.read_run(folder, 1, 1 << 20)
    (folder / "run-1.json").write_bytes(json.dumps(run).encode())
    (folder / "run-1.execs.txt.gz").unlink()
    with pytest.raises(ValueError, match="its observer's output is not kept"):
        suite.read_run(folder, 1, 1 << 20)
