# SPDX-License-Identifier: Apache-2.0
"""One tiny, private pytest session and explicitly launched synthetic children only."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

import mendari
from mendari import AuditStore
from mendari.core import layout
from mendari.hub.registry import RegistryStore
from tests.support import e6_fixture_observer as proof
from tests.support.e6_fixture_observer import Child, Open

MEMORY, FILE, PURE, PROBE = [
    f"test_sample.py::test_{name}" for name in ("memory", "file", "pure", "probe")
]
ENGINE, REGISTRY = "mendari-engine/5", "mendari-registry/4"
BOTH = ("engine", "registry")
# This side of the comparison stands in for a future bridge's frozen inventory.
# Nothing in a worker or child report gets to choose these cases or exclusions.
EXPECTED: dict[str, tuple[Open | Child, ...]] = {
    MEMORY: (Open("engine", ":memory:1", memory=True), Open("registry", ":memory:2", memory=True)),
    FILE: (
        Open("engine", "shared.db", phase="setup"),
        Open("registry", "shared.db", ("engine",)),
        Open("engine", "shared.db", BOTH),
        Child(
            (
                Open("registry", "shared.db", BOTH, read_only=True),
                Open("engine", ":memory:1", memory=True),
            )
        ),
        Open("registry", "shared.db", BOTH, phase="teardown"),
    ),
    PURE: (),
}
EXCEPTIONS = ((MEMORY, "absent"), (FILE, "absent"))
SAMPLE = """
import pytest
from mendari import AuditStore
from mendari.hub.registry import RegistryStore

def test_memory():
    AuditStore(":memory:").close()
    RegistryStore(":memory:").close()

@pytest.fixture
def shared():
    AuditStore("shared.db").close()
    yield "shared.db"
    RegistryStore("shared.db").close()

def test_file(shared, e6_child):
    RegistryStore(shared).close()
    AuditStore(shared).close()
    assert e6_child() == 0

def test_pure():
    assert 2 + 2 == 4
"""
CHILD = """
from tests.support.e6_fixture_observer import observe_child
with observe_child():
    from mendari import AuditStore
    from mendari.hub.registry import RegistryStore
    RegistryStore("shared.db", read_only=True).close()
    AuditStore(":memory:").close()
"""
PROBE_CHILD = """
def test_probe(e6_child):
    assert e6_child() == 0
"""
Document = dict[str, Any]


@pytest.fixture(scope="module")
def observed(tmp_path_factory: pytest.TempPathFactory) -> Document:
    return proof.capture(tmp_path_factory.mktemp("example"), SAMPLE, child=CHILD)


def checked(run: Document) -> Document:
    return proof.reconcile(run, EXPECTED, no_db=(PURE,), exceptions=EXCEPTIONS)


def test_real_open_census_includes_the_catalog_seen_before_ddl(observed: Document) -> None:
    assert checked(observed) == {
        "opens": 8,
        "child_reports": 1,
        "no_db": [PURE],
        "exceptions": {MEMORY: "absent", FILE: "absent"},
    }
    worker = observed["report"]
    assert worker["nodes"][FILE]["fixtures"] == ["shared", "e6_child"]
    assert worker["nodes"][PURE]["fixtures"] == []
    memory, file = (worker["nodes"][node]["steps"] for node in (MEMORY, FILE))
    for event, writer in zip(memory, (ENGINE, REGISTRY), strict=True):
        manifest = layout.manifests()["sqlite", writer, 0]
        assert event["before"]["objects"] == 0
        assert event["after"]["catalog_sha256"] == manifest.digest
        assert event["after"]["marks"] == {writer: None}  # no layout row
        assert list(event["after"]["triggers"].values()) == [
            value for key, value in manifest.objects.items() if key.startswith("trigger ")
        ]
    assert file[0]["after"] == file[1]["before"] == memory[0]["after"]
    assert file[1]["after"]["marks"] == {ENGINE: None, REGISTRY: None}
    assert file[1]["after"] == file[2]["before"] == file[2]["after"] == file[4]["after"]
    child = file[3]["child"]["report"]
    assert child["pid"] != worker["pid"]
    assert file[0]["file_id"] == child["steps"][0]["file_id"] == file[4]["file_id"]
    assert file[0]["file_id"] and memory[0]["file_id"] is None
    assert child["steps"][0]["before"] == child["steps"][0]["after"] == file[2]["after"]
    assert child["steps"][1]["after"] == memory[0]["after"]
    for process in (worker, child):
        assert process["version"] == mendari.__version__
        assert process["imports"]["mendari.core.db"] == "src/mendari/core/db.py"
        assert process["imports"]["mendari.hub.registry"] == "src/mendari/hub/registry.py"
    assert str(Path.cwd()) not in json.dumps(observed)


@pytest.mark.parametrize(
    "change",
    [
        "omitted node",
        "incomplete phases",
        "extra open",
        "missing reopen",
        "wrong before",
        "trigger",
        "layout",
        "reordered",
        "no-db opened",
        "child missing",
        "child swapped",
        "child status",
        "worker status",
        "completed child missing imports",
        "wrong submodule",
        "unattributed",
    ],
)
def test_matching_totals_or_passed_phases_do_not_prove_coverage(
    observed: Document, change: str
) -> None:
    run = copy.deepcopy(observed)
    report = run["report"]
    nodes = report["nodes"]
    steps = nodes[FILE]["steps"]
    child = steps[3]["child"]
    match change:
        case "omitted node":
            del nodes[PURE]
        case "incomplete phases":
            nodes[PURE]["phases"].pop()
        case "extra open":
            steps.append(steps[-1])
        case "missing reopen":
            steps.pop(2)
        case "wrong before":
            steps[2]["before"] = steps[0]["before"]
        case "trigger":
            steps[1]["after"]["triggers"].clear()
        case "layout":
            steps[2]["before"]["marks"][ENGINE] = "1"
        case "reordered":
            steps[1], steps[2] = steps[2], steps[1]
        case "no-db opened":
            nodes[PURE]["steps"].append(steps[2])
        case "child missing":
            steps.pop(3)
        case "child swapped":
            child["report"]["pid"] = report["pid"]
        case "child status":
            child["returncode"] = 1
        case "worker status":
            run["returncode"] = False
        case "completed child missing imports":
            del child["report"]["imports"]["mendari.hub.registry"]
        case "wrong submodule":
            child["report"]["imports"]["mendari.core.db"] = "src/other/db.py"
        case "unattributed":
            report["steps"].append(steps[2])
    with pytest.raises(ValueError):
        checked(run)


@pytest.mark.parametrize(
    "exceptions",
    [
        (),
        EXCEPTIONS[:1],
        EXCEPTIONS * 2,
        (*EXCEPTIONS, (PURE, "absent")),
        (*EXCEPTIONS, (PROBE, "absent")),
        (("*", "absent"),),
        ((MEMORY, "historical"), (FILE, "")),
    ],
)
def test_only_exact_predeclared_absent_store_exceptions_are_understood(
    observed: Document, exceptions: tuple[tuple[str, str], ...]
) -> None:
    with pytest.raises(ValueError):
        proof.reconcile(observed, EXPECTED, no_db=(PURE,), exceptions=exceptions)


def test_silence_is_not_a_no_database_declaration(observed: Document) -> None:
    with pytest.raises(ValueError):
        proof.reconcile(observed, EXPECTED, no_db=(), exceptions=EXCEPTIONS)


def test_an_ordinary_private_copy_must_already_contain_the_expected_catalog(tmp_path: Path) -> None:
    # Prepare the current baseline in the opposite mounting order outside the trial.
    for store in (RegistryStore, AuditStore):
        store(tmp_path / "prepared.db").close()
    sample = """
import shutil
from mendari import AuditStore
def test_probe():
    shutil.copyfile("../prepared.db", "copy.db")
    AuditStore("copy.db").close()
"""
    plan = {PROBE: (Open("engine", "copy.db", BOTH),)}
    ready = proof.capture(tmp_path, sample)
    assert proof.reconcile(ready, plan, no_db=(), exceptions=())["opens"] == 1
    another = tmp_path / "fresh"
    another.mkdir()
    fresh = proof.capture(
        another, sample.replace('shutil.copyfile("../prepared.db", "copy.db")', "pass")
    )
    assert fresh["returncode"] == 0
    with pytest.raises(ValueError):
        proof.reconcile(fresh, plan, no_db=(), exceptions=())


def test_a_caught_open_failure_is_still_an_attempt(tmp_path: Path) -> None:
    run = proof.capture(
        tmp_path,
        """
import pytest
from mendari import AuditStore
from mendari.errors import MendariError
def test_probe():
    with pytest.raises(MendariError):
        AuditStore("missing.db", read_only=True)
    with pytest.raises(ValueError):
        AuditStore("../outside-trial.db", read_only=True)
""",
    )
    assert run["returncode"] == 0
    attempts = run["report"]["nodes"][PROBE]["steps"]
    assert [step["opened"] for step in attempts] == [False, False]
    assert "outside-trial.db" not in json.dumps(attempts)
    with pytest.raises(ValueError):
        proof.reconcile(run, {PROBE: ()}, no_db=(PROBE,), exceptions=())


def test_a_different_file_at_the_same_path_with_an_identical_catalog_is_not_a_reopen(
    tmp_path: Path,
) -> None:
    run = proof.capture(
        tmp_path,
        """
from pathlib import Path
import shutil
from mendari import AuditStore
def test_probe(e6_child):
    AuditStore("original.db").close()
    shutil.copyfile("original.db", "other.db")
    Path("other.db").replace("original.db")
    assert e6_child() == 0
""",
        child="""
from tests.support.e6_fixture_observer import observe_child
with observe_child():
    from mendari import AuditStore
    AuditStore("original.db").close()
""",
    )
    assert run["returncode"] == 0
    first, launch = run["report"]["nodes"][PROBE]["steps"]
    second = launch["child"]["report"]["steps"][0]
    assert first["after"] == second["before"] == second["after"]
    plan = {
        PROBE: (Open("engine", "original.db"), Child((Open("engine", "original.db", ("engine",)),)))
    }
    with pytest.raises(ValueError, match="file identity"):
        proof.reconcile(run, plan, no_db=(), exceptions=((PROBE, "absent"),))


def test_an_existing_empty_file_is_not_proof_of_a_missing_file(tmp_path: Path) -> None:
    run = proof.capture(
        tmp_path,
        """
from pathlib import Path
from mendari import AuditStore
def test_probe():
    Path("present.db").touch()
    AuditStore("present.db").close()
""",
    )
    assert run["returncode"] == 0
    assert run["report"]["nodes"][PROBE]["steps"][0]["before"]["objects"] == 0
    with pytest.raises(ValueError):
        proof.reconcile(
            run, {PROBE: (Open("engine", "present.db"),)}, no_db=(), exceptions=((PROBE, "absent"),)
        )


def test_hard_links_are_not_independent_sqlite_fixtures(tmp_path: Path) -> None:
    AuditStore(tmp_path / "seed.db").close()
    run = proof.capture(
        tmp_path,
        """
import os
from mendari import AuditStore
def test_probe():
    for path in ("one.db", "two.db"):
        os.link("../seed.db", path)
        AuditStore(path, read_only=True).close()
""",
    )
    expected = tuple(
        Open("engine", name, ("engine",), read_only=True) for name in ("one.db", "two.db")
    )
    with pytest.raises(ValueError):
        proof.reconcile(run, {PROBE: expected}, no_db=(), exceptions=())


def test_a_memory_like_file_name_remains_a_file(tmp_path: Path) -> None:
    run = proof.capture(
        tmp_path,
        """
from mendari import AuditStore
def test_probe():
    AuditStore(":memory:1").close()
""",
    )
    assert (tmp_path / "trial" / ":memory:1").is_file()
    expected = {PROBE: (Open("engine", ":memory:1"),)}
    result = proof.reconcile(run, expected, no_db=(), exceptions=((PROBE, "absent"),))
    assert result["opens"] == 1


def test_a_raw_driver_open_is_outside_this_census(tmp_path: Path) -> None:
    run = proof.capture(
        tmp_path,
        """
import sqlite3
def test_probe():
    sqlite3.connect("raw.db").close()
""",
    )
    assert run["returncode"] == 0 and (tmp_path / "trial" / "raw.db").is_file()
    assert run["report"]["nodes"][PROBE]["steps"] == []
    # The owner knows this is not a no-DB test. Silence cannot classify it.
    with pytest.raises(ValueError):
        proof.reconcile(run, {PROBE: ()}, no_db=(), exceptions=())


def test_successful_uninstrumented_child_leaves_a_gap_even_if_it_used_the_file(
    tmp_path: Path,
) -> None:
    child = 'from mendari import AuditStore\nAuditStore("child.db").close()\n'
    run = proof.capture(tmp_path, PROBE_CHILD, child=child)
    assert run["returncode"] == 0
    assert (tmp_path / "trial" / "child.db").is_file()
    with pytest.raises(ValueError, match="missing child"):
        proof.reconcile(
            run,
            {PROBE: (Child((Open("engine", "child.db"),)),)},
            no_db=(),
            exceptions=((PROBE, "absent"),),
        )


def test_real_child_import_of_identical_version_from_another_source(tmp_path: Path) -> None:
    # Only a copy of __init__.py. Submodules still come from the correct local tree.
    other = tmp_path / "other" / "mendari"
    other.mkdir(parents=True)
    shutil.copyfile(mendari.__file__, other / "__init__.py")
    child = """
import sys
from pathlib import Path
from tests.support.e6_fixture_observer import ROOT, observe_child
sys.path.insert(0, str(Path.cwd().parent / "other"))
import mendari
mendari.__path__.append(str(ROOT / "src/mendari"))
with observe_child():
    from mendari import AuditStore
    AuditStore(":memory:").close()
"""
    run = proof.capture(tmp_path, PROBE_CHILD, child=child)
    report = run["report"]["nodes"][PROBE]["steps"][0]["child"]["report"]
    assert report["version"] == mendari.__version__
    assert report["imports"]["mendari"] != "src/mendari/__init__.py"
    assert report["imports"]["mendari.core.db"] == "src/mendari/core/db.py"
    with pytest.raises(ValueError, match="source"):
        proof.reconcile(
            run,
            {PROBE: (Child((Open("engine", ":memory:1", memory=True),)),)},
            no_db=(),
            exceptions=((PROBE, "absent"),),
        )


@pytest.mark.parametrize("role", ["worker", "child"])
def test_failed_fixture_reports_the_process_node_phase_and_status_only(
    tmp_path: Path, role: str
) -> None:
    fail = "raise AssertionError('private details must stay local')"
    if role == "child":
        sample = PROBE_CHILD
        child = (
            "from tests.support.e6_fixture_observer import observe_child\n"
            f"with observe_child():\n    {fail}"
        )
    else:
        sample = "def test_probe():\n    " + fail
        child = ""
    run = proof.capture(tmp_path, sample, child=child)
    with pytest.raises(ValueError) as refused:
        proof.reconcile(run, {PROBE: ()}, no_db=(PROBE,), exceptions=())
    message = str(refused.value)
    assert all(item in message for item in (role, PROBE, "call", "returncode=1"))
    assert "private details" not in message


def test_successful_child_scope_followed_by_an_abrupt_zero_exit_is_incomplete(
    tmp_path: Path,
) -> None:
    run = proof.capture(
        tmp_path,
        PROBE_CHILD,
        child="""
import os
from tests.support.e6_fixture_observer import observe_child
with observe_child():
    pass
os._exit(0)
""",
    )
    child = run["report"]["nodes"][PROBE]["steps"][0]["child"]
    assert run["returncode"] == child["returncode"] == 0 and child["report"]["complete"]
    with pytest.raises(ValueError, match="incomplete"):
        proof.reconcile(run, {PROBE: (Child(()),)}, no_db=(PROBE,), exceptions=())


@pytest.mark.parametrize("exit_code", [0, 17])
def test_abrupt_test_exit_never_reports_a_completed_no_db_case(
    tmp_path: Path, exit_code: int
) -> None:
    run = proof.capture(tmp_path, f"import os\ndef test_probe(): os._exit({exit_code})\n")
    assert run["returncode"] == exit_code
    with pytest.raises(ValueError):
        proof.reconcile(run, {PROBE: ()}, no_db=(PROBE,), exceptions=())
