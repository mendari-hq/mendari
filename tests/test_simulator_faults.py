# SPDX-License-Identifier: Apache-2.0
"""Seven planted faults, each caught by the simulator (ADR-0031, wave E2; PF-9, ADR-0037).

Each fault is planted from this file's side (`tests/sim/planted.py`: a patch of the engine a
test makes and undoes), never by a branch of the engine. For each, on a committed seed
(`tests/sim/seeds.json`, `planted`): the run of unchanged code finds nothing at all, and the
same run with the fault planted finds it, in the words that name it. On SQLite and on
Postgres; the first, a chain with no lock, on Postgres, where the lock is one the engine takes
(SQLite's is the database's own write lock, which no patch of the engine removes).

What catches each is the simulator's standing oracle, not a check made for the fault: the
reference model told of each operation at its commit, the answer held to it, the chain
verified, and the store held to what was committed. Every message is synthetic."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import ROOT
from tests.sim.planted import PLANTED
from tests.sim.review_machine import versions
from tests.sim.simulator import Run, run_on

BACKENDS = ["sqlite", "postgres"]
SEEDS = json.loads((ROOT / "tests" / "sim" / "seeds.json").read_text())["planted"]
# How each fault is found: the kinds of finding, and words one of them says.
FOUND_AS: dict[str, tuple[tuple[str, ...], str]] = {
    # Two writers chain after the same head: the chain's own index refuses the second, or the
    # chain no longer verifies.
    "PF-1": (("error", "verify"), "audit_events_prev_hash"),
    "PF-2": (("model",), "the model refuses it, the decision is not awaiting review"),
    "PF-3": (("model",), "the model refuses it, texts gives each held text a verdict"),
    "PF-4": (("model",), "('denied', 'reviewer_denied')"),
    "PF-5": (("model",), "the model says HUMAN_REVIEW"),
    "PF-6": (("kept",), "that no commit kept"),
    # A decision's write no longer held to its stops under the lock: a hold set while it was
    # made is passed, as the chain and the model both show.
    "PF-9": (("hold passed", "hold order"), "automated with a hold in force"),
}
# The runs of unchanged code, kept for the faults that share a seed: (database, plan, seed).
UNCHANGED: dict[tuple[str, str, int], Run] = {}


@pytest.fixture(scope="module")
def folders(tmp_path_factory: pytest.TempPathFactory) -> list[Path]:
    """The fixture agent in its two versions, made once for the module's runs."""
    return [made.agent.root for made in versions(tmp_path_factory.mktemp("agents"))]


def unchanged(kind: str, base: Path, agents: list[Path], entry: dict[str, Any]) -> Run:
    key = (kind, entry["plan"], entry["seed"])
    if key not in UNCHANGED:
        UNCHANGED[key] = run_on(kind, base, agents, entry["seed"], entry["plan"])
    return UNCHANGED[key]


def caught(
    fault: str, kind: str, base: Path, agents: list[Path], monkeypatch: pytest.MonkeyPatch
) -> Run:
    """Unchanged code leaves the seed's run nothing to find; with the fault planted, the same
    run finds it."""
    entry = SEEDS[fault]
    assert unchanged(kind, base, agents, entry).findings == []
    PLANTED[fault](monkeypatch)
    planted = run_on(kind, base, agents, entry["seed"], entry["plan"])
    kinds, words = FOUND_AS[fault]
    found = planted.found(*kinds)
    assert found, (fault, planted.findings)
    assert any(words in finding.what or finding.kind == "verify" for finding in found), found
    return planted


def test_a_chain_with_no_lock_is_caught_on_postgres(
    folders: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The simulator asks the database whether the chain's lock is held, and keeps no book of
    its own: with the engine taking none, nothing makes a writer wait, two of them read the
    same head, and the second to chain after it is refused by the chain's own index."""
    planted = caught("PF-1", "postgres", tmp_path, folders, monkeypatch)
    assert planted.found("stuck") == []


@pytest.mark.parametrize("kind", BACKENDS)
@pytest.mark.parametrize("fault", ["PF-2", "PF-3", "PF-4", "PF-5", "PF-6", "PF-9"])
def test_a_planted_fault_is_caught(
    fault: str, kind: str, folders: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caught(fault, kind, tmp_path, folders, monkeypatch)


def test_every_planted_fault_has_a_seed_and_is_run() -> None:
    assert set(PLANTED) == set(SEEDS) == set(FOUND_AS) == {f"PF-{n}" for n in (*range(1, 7), 9)}


def test_no_fault_is_planted_from_the_package() -> None:
    """A planted fault is a test's patch: nothing under `src/mendari/` imports the tests, and
    the module that plants them patches through `monkeypatch` alone, so each is undone with
    its test."""
    package = ROOT / "src" / "mendari"
    importing = [
        path.relative_to(package).as_posix()
        for path in sorted(package.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Import | ast.ImportFrom)
        and any(
            name.split(".")[0] == "tests"
            for name in (
                [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else [alias.name for alias in node.names]
            )
        )
    ]
    assert importing == []
    planted = ast.parse((ROOT / "tests" / "sim" / "planted.py").read_text())
    assigned = [
        node
        for node in ast.walk(planted)
        if isinstance(node, ast.Assign | ast.AugAssign | ast.Delete)
        and any(isinstance(target, ast.Attribute) for target in _targets(node))
    ]
    assert assigned == []  # no attribute of the engine is set but through monkeypatch
    patches = [
        node
        for node in ast.walk(planted)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "setattr"
    ]
    assert len(patches) >= len(PLANTED)
    assert all(
        isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "monkeypatch"
        for call in patches
    )


def _targets(node: ast.Assign | ast.AugAssign | ast.Delete) -> list[ast.expr]:
    if isinstance(node, ast.Assign | ast.Delete):
        return list(node.targets)
    return [node.target]
