# SPDX-License-Identifier: Apache-2.0
"""The records of one release read by another (ADR-0040, docs/spec/replay.md), from the published
wheel of the latest release (`tests/support/older.py`), on SQLite and Postgres.

The release decides the demo agent's cases and the corpus's fixtures into a store of its own, and
this tree's scan replays each and judges it by this tree's policy besides (`--candidate`): the same
decisions, and no change. This tree decides the same cases under a version no release has, and the
release's own scan reads every record.

Two fixtures are left out: `omitted-bounds` and `omitted-no-basis` are the two reasons a record
keeps nothing to replay, so a scan says `unavailable` of them whoever wrote them. The replay corpus
holds them (tests/test_replay_corpus.py). Every input is synthetic."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from mendari import AuditStore, cli
from mendari.core import replay, replay_capture
from tests.conftest import DEMO_AGENT_DIR
from tests.support.older import (
    GRACE_SECONDS,
    LATEST,
    STEP_SECONDS,
    Installed,
    child_environment,
    current_command,
    install,
    older_command,
)

pytestmark = pytest.mark.older

WRITER = Path(__file__).parents[1] / "scripts" / "replay_corpus_writer.py"
LEFT_OUT = ("omitted-bounds", "omitted-no-basis")
LATER = "999.0.0"
# Run by the release's own Python, isolated: the engine, the agent and its cases are the wheel's.
# The writer is a script of this repository that imports nothing else of it.
DECIDE = """
import importlib.util, json, sys
from mendari import AuditStore, __version__
writer, target, left_out = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
spec = importlib.util.spec_from_file_location("corpus_writer", writer)
module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.CASES = {name: case for name, case in module.CASES.items() if name not in left_out}
with AuditStore(target, phi=module.PHI) as store:
    made = list(module._decided(store))
print(json.dumps({"engine": __version__, "file": sys.modules["mendari"].__file__, "made": made}))
"""


@pytest.fixture(scope="module")
def release() -> Installed:
    return install(LATEST)


def _writer() -> ModuleType:
    spec = importlib.util.spec_from_file_location("older_replay_corpus_writer", WRITER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _decided_by_the_release(release: Installed, target: str, home: Path) -> dict[str, str]:
    """Every case decided by the release into a new store at `target`: each id, and its case."""
    home.mkdir()
    ran = subprocess.run(
        [str(release.python), "-I", "-B", "-c", DECIDE, str(WRITER), target, json.dumps(LEFT_OUT)],
        capture_output=True,
        text=True,
        cwd=home,
        env=child_environment(home),
        timeout=STEP_SECONDS + GRACE_SECONDS,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr
    said = json.loads(ran.stdout)
    assert said["engine"] == release.version
    assert Path(said["file"]).is_relative_to(release.folder), "not the release's own engine"
    return _cases(said["made"])


def _cases(made: list[Any]) -> dict[str, str]:
    found = {str(id): f"{file} {case}" for file, case, id in made}
    files = {name.split(" ", 1)[0] for name in found.values()}
    assert len(found) == len(made) and files == {"demo", "seed", "fixtures"}
    return found


def _written_by(target: str) -> set[str]:
    """The version each record in the store says wrote it."""
    with AuditStore(target, read_only=True) as store, store._db.snapshot() as db:
        records = [json.loads(str(row["record"])) for row in db.all("SELECT record FROM decisions")]
    return {record["policy_replay"]["engine"] for record in records}


def _scan(out: str) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """A scan's line for each decision, by its id, and its summary."""
    *rows, summary = (json.loads(line) for line in out.splitlines())
    found = {row["decision"]: row for row in rows}
    assert len(found) == len(rows) == summary["rows"]
    return found, summary


def test_this_tree_replays_each_decision_the_release_made_and_its_policy_changes_none(
    release: Installed, db_target: str, tmp_path: Path
) -> None:
    made = _decided_by_the_release(release, db_target, tmp_path / "release")
    assert _written_by(db_target) == {release.version}

    scan = current_command("audit", "replay", "--db", db_target, "--all-orgs", "--candidate")
    rows, summary = _scan(scan.stdout)

    assert rows.keys() == made.keys()
    odd = {
        made[id]: row
        for id, row in rows.items()
        if row["status"] not in ("same", "no_policy")
        or row["candidate"] != row["status"]
        or row["differences"]
        or row["candidate_differences"]
        or row["runtime_differences"]
        or not row["authenticated"]
    }
    assert (scan.returncode, odd) == (0, {}), scan.stderr
    assert summary["counts"].keys() == {"same", "no_policy"}
    assert (summary["policy_changes"], summary["runtime_changes"]) == (0, 0)


def test_the_release_reads_each_record_this_tree_writes_under_a_later_version(
    release: Installed, db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = _writer()
    kept = {name: case for name, case in writer.CASES.items() if name not in LEFT_OUT}
    monkeypatch.setattr(writer, "CASES", kept)
    # The tests serve the fixture agents as the bundled ones: the corpus decides with the demo's.
    monkeypatch.setattr(writer, "bundled_dir", lambda: DEMO_AGENT_DIR.parent)
    monkeypatch.setattr(replay_capture, "__version__", LATER)
    with AuditStore(db_target, phi=writer.PHI) as store:
        made = _cases(list(writer._decided(store)))
    assert _written_by(db_target) == {LATER}

    home = tmp_path / "release"
    scan = older_command(release, home, "audit", "replay", "--db", db_target, "--all-orgs")
    rows, summary = _scan(scan.stdout)

    assert rows.keys() == made.keys()
    unread = {made[id]: row for id, row in rows.items() if row["status"] == "unsupported"}
    assert unread == {}
    # No other status either: what the release reads, it reproduces.
    assert scan.returncode == 0, scan.stderr
    assert summary["counts"].keys() == {"same", "no_policy"}


def test_a_policy_that_automates_nothing_names_each_decision_the_release_automated(
    release: Installed,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The first test's control: this tree's policy altered, and the same scan of the same cases.
    Which decisions it must name is read from the store, not from the scan."""
    made = _decided_by_the_release(release, db_target, tmp_path / "release")
    with AuditStore(db_target, read_only=True) as store, store._db.snapshot() as db:
        outcomes = {
            str(row["id"]): json.loads(str(row["record"]))["outcome"]
            for row in db.all("SELECT id, record FROM decisions")
        }
    automated = {id for id, outcome in outcomes.items() if outcome == "AUTO"}
    assert automated and outcomes.keys() - automated
    evaluate = replay._candidate

    def automates_nothing(facts: Any, profile: str) -> dict[str, Any]:
        decided = evaluate(facts, profile)
        if decided["outcome"] == "AUTO":
            decided = {**decided, "outcome": "HUMAN_REVIEW"}
        return decided

    monkeypatch.setattr(replay, "_candidate", automates_nothing)
    code = cli.main(["audit", "replay", "--db", db_target, "--all-orgs", "--candidate"])
    rows, summary = _scan(capsys.readouterr().out)

    assert rows.keys() == made.keys()
    named = {
        id: row["candidate_differences"] for id, row in rows.items() if row["candidate_differences"]
    }
    assert named == {id: ["outcome"] for id in automated}
    assert code == 1
    assert (summary["policy_changes"], summary["runtime_changes"]) == (len(automated), 0)
