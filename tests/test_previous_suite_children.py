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
from types import SimpleNamespace
from typing import Any

import pytest
from scripts import previous_suite as suite

from mendari import AuditStore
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
    owner: str, at: int, process: Sequence[int | None] | None, options: str | None = None
) -> Document:
    """A launch as the observer's ledger keeps it."""
    started = None if process is None else list(process)
    return {"owner": owner, "at": at, "how": "x", "process": started, "options": options}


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
    shutil.copyfile(child.__file__, tmp_path / f"{child.NAME}.py")
    return folder


def boot(reports: Path) -> str:
    return child.line(str(reports.parent / f"{child.NAME}.py"), str(reports))


def started(command: list[str], owner: str = NODE, **options: Any) -> Document:
    """Runs a command to its end, and the launch as the ledger keeps it: the instant before,
    and the process it started."""
    at = time.monotonic_ns()
    with subprocess.Popen(command, **options) as process:
        found = child._stat(process.pid)
        _, errors = process.communicate(timeout=120)
    assert process.returncode == 0, errors
    return entry(owner, at, [process.pid, found[1] if found else None])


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
    """The queue layout 0.5.2's suite runs on (the `/5` catalog at its revision 1), the same
    with a column no release knows, and this tree's own layout (`/6`, its only revision). Made
    for each test that uses them: a layout run leaves alone the stores a test named in
    `exact-schema` makes, and a fixture shared between tests would be made in only one of them."""
    folder = tmp_path_factory.mktemp("templates")
    made = {}
    for name, revision, column in (("queue", 1, ""), ("unknown", 1, "nullable"), ("own", 0, "")):
        place = folder / name
        place.mkdir()
        made[name] = hook.Template.read(
            hook.write(place / "t.json", hook.build(place, revision=revision, column=column))
        )
    return made


@pytest.fixture
def this_release(monkeypatch: pytest.MonkeyPatch, templates: dict[str, hook.Template]) -> Document:
    """The stand-in children are this tree, which makes `/6` stores, where 0.5.2's make `/5`
    ones: the release's own layout is this tree's, whatever the template's marks."""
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
    assert added <= {child.NAME, "time"}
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
    """0.5.2's children write the `/5` template's stores; this tree's open one to read only and
    write nothing to it (`NotMigrated`), and what they read is the template still."""
    target = tmp_path / "audit.db"
    prepared(templates["queue"], target)
    at = launch(reports, REFUSED.format(path=str(target)))
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    wanted = templates["queue"].summary()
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
        suite.check_children(run, templates["queue"].summary())
    # In a cohort the tag names for making its own catalogs, the same read is that cohort's.
    run["layout"] = layout({NODE: 1}, cohort="broken-catalog")
    assert suite.check_children(run, templates["queue"].summary())["classes"] == {"own-catalog": 1}


def test_a_store_a_child_makes_is_its_own_and_one_no_child_made_is_not(
    reports: Path, tmp_path: Path, templates: dict[str, hook.Template], this_release: Document
) -> None:
    target = tmp_path / "own.db"
    first = launch(reports, OPEN.format(path=str(target)))
    # Another child of the test reopens what the first made, and writes to it.
    second = launch(reports, WRITE.format(path=str(target)))
    wanted = templates["queue"].summary()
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
    assert suite.check_children(run, templates["queue"].summary())["classes"] == {"nothing": 1}


def test_a_child_that_connects_outside_a_store_is_not_one_that_opened_nothing(
    reports: Path, tmp_path: Path, templates: dict[str, hook.Template]
) -> None:
    """SQLite's own connection to the prepared store, as the release's CLI probes a target, and
    psycopg's to a database that is not there: no store's backend opened either, and no catalog
    was checked, yet the report names both, the second without who connected or how."""
    target = tmp_path / "audit.db"
    prepared(templates["queue"], target)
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
    seen = suite.check_children(run, templates["queue"].summary())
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
    suite.check_children(run, templates["queue"].summary())
    assert measured.exists()
    (process,) = [p for p in run["children"]["processes"] if not p["session"]]
    assert process["connects"] == [
        {"backend": "sqlite", "location": os.path.realpath(named), "in_open": False}
    ]


def test_a_launch_without_a_report_fails_whatever_its_reason(
    reports: Path, templates: dict[str, hook.Template]
) -> None:
    """The hook counted a launch, and no process of it reported: nothing proves what it read."""
    at = started([sys.executable, "-I", "-c", "pass"], env={})  # without the line
    run = {"layout": layout({NODE: 1}), "children": evidence(reports, [at])}
    run["layout"]["declared"][NODE][1] = "A process of its own opens no store."
    with pytest.raises(ValueError, match=f"no report from a launch of {NODE}"):
        suite.check_children(run, templates["queue"].summary())


def test_a_grandchild_and_a_fork_are_their_launchs(
    reports: Path, tmp_path: Path, templates: dict[str, hook.Template]
) -> None:
    """Below the launched process: a Python it starts with no environment, and a fork of it,
    which opens the prepared store. Both are the launch's, and what they read decides it."""
    target = tmp_path / "audit.db"
    prepared(templates["queue"], target)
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
    seen = suite.check_children(run, templates["queue"].summary())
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
    assert suite.check_children(run, templates["queue"].summary())["classes"] == {"nothing": 1}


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
        assert (site / f"{child.NAME}.pth").is_file()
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
recorder = sys.modules[observe.CHILD]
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
    wanted = templates["queue"].summary()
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


def test_the_ledger_reads_an_interpreters_options_before_its_program() -> None:
    assert observe.interpreter_options(["/x/python3.12", "-I", "-S", "a.py", "-S"]) == "IS"
    assert observe.interpreter_options([b"python", "-ISB", "-c", "pass"]) == "BIS"
    assert observe.interpreter_options(["python", "-X", "dev", "-S"]) == ""
    assert observe.interpreter_options(["python", "-c", "-S"]) == ""
    assert observe.interpreter_options(["/bin/sh", "-c", "python -I -S"]) is None
    assert observe.interpreter_options([]) is None
    assert observe.interpreter_options("python") == ""


def test_the_observer_keeps_no_ledger_without_the_recorder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, observe.CHILD, raising=False)
    config: Any = SimpleNamespace()  # no plugin manager: never asked for
    assert observe.ledger(config) is None
