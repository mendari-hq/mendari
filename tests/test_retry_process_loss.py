# SPDX-License-Identifier: Apache-2.0
"""Kill a SQLite worker at the selected COMMIT. MENDARI_RETRY_PROCESS_LOSS=all runs both sides."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from mendari.client import OPERATIONS
from mendari.server.idempotency import ROUTES
from tests.support.retry_effects import AFTER, BEFORE, CASES, Result, inventory, problems
from tests.support.retry_process_loss import exercise, read_boundary
from tests.support.retry_process_loss_worker import EXIT

INDEX = inventory(CASES)
MODE = os.environ.get("MENDARI_RETRY_PROCESS_LOSS", "smoke")
SMOKE = (("decide", AFTER), ("advance_job", BEFORE), ("claim_namespace", AFTER))
if MODE not in ("all", "smoke"):
    raise ValueError("MENDARI_RETRY_PROCESS_LOSS must be smoke or all")
TRIALS = (
    tuple((name, point) for name in INDEX for point in (BEFORE, AFTER)) if MODE == "all" else SMOKE
)


@pytest.fixture(scope="module")
def workspace(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    # Children share only cached bytecode. Drop each database as soon as its trial finishes.
    with TemporaryDirectory(dir=tmp_path_factory.getbasetemp()) as directory:
        yield Path(directory)


@pytest.fixture(scope="module", autouse=True)
def recorded(request: pytest.FixtureRequest) -> Iterator[list[Result]]:
    results: list[Result] = []
    if MODE == "all" and hasattr(request.config, "workerinput"):
        pytest.fail("run the complete process-loss inventory with -n0")
    yield results
    if MODE == "all":
        gaps = problems(results)
        assert not gaps, "Missing process-loss evidence\n" + "\n".join(
            f"{name} {point} {why}" for (name, point), why in sorted(gaps.items())
        )
        terminal = request.config.pluginmanager.get_plugin("terminalreporter")
        if terminal:
            terminal.write_line(
                f"Verified {len(results)} SQLite worker exits over {len(INDEX)} methods"
            )


def test_process_loss_inventory() -> None:
    assert len(INDEX) == len(OPERATIONS) == 68
    assert {case.call.route: case.call.status for case in INDEX.values()} == {
        route: rule.status
        for route, rule in ROUTES.items()
        if rule.policy in {"keyed", "derived", "in_write"}
    }
    assert len(SMOKE) == len(set(SMOKE))
    assert all(name in INDEX and point in EXIT for name, point in SMOKE)


def test_exit_alone_or_an_unrelated_commit_is_not_evidence() -> None:
    case = INDEX["decide"]
    pid = os.getpid() + 1
    proof = {
        "pid": pid,
        "route": list(case.call.route),
        "request": "1" * 64,
        "point": AFTER,
        "started": True,
        "in_transaction": False,
        "committed": True,
        "fenced": False,
        "guard": 0,
        "tables": [case.keys, "decisions", case.chain],
        "business_count": 1,
        "counts": [1, 1, 2],
        "expected": [1, 1, 2],
        "events": list(case.events),
        "hashes": ["2" * 64, "3" * 64],
        "owner": "4" * 64,
        "row": "5" * 64,
    }

    def read(code: int, data: bytes) -> None:
        read_boundary(case, AFTER, pid, code, data, "1" * 64)

    raw = json.dumps(proof).encode()
    read(EXIT[AFTER], raw)
    for code in (0, 1, -9, EXIT[BEFORE]):
        with pytest.raises(AssertionError):
            read(code, raw)
    for invalid in (b"", raw[:-1], raw + raw):
        with pytest.raises(AssertionError):
            read(EXIT[AFTER], invalid)
    changed: Mapping[str, object]
    for changed in (
        {"pid": os.getpid()},
        {"request": "6" * 64},
        {"point": BEFORE},
        {"started": False},
        {"in_transaction": True},
        {"committed": False},
        {"fenced": True},
        {"guard": 1},
        {"tables": [case.keys, "store_jobs", case.chain]},
        {"business_count": None},
        {"counts": [1, 1, 1], "expected": [1, 1, 1]},
        {"route": INDEX["evaluate"].call.route},
        {"events": ["deployment.recorded", "decision.created"]},
        {"hashes": []},
        {"counts": None},
        {"counts": [1, 0, 2]},
        {"counts": [0], "expected": [0]},
    ):
        with pytest.raises(AssertionError):
            read(EXIT[AFTER], json.dumps({**proof, **changed}).encode())


@pytest.mark.parametrize(("name", "point"), TRIALS)
def test_recover_after_worker_exit(
    name: str, point: str, workspace: Path, monkeypatch: pytest.MonkeyPatch, recorded: list[Result]
) -> None:
    case = INDEX[name]
    recorded.append(Result(name, case.call.route, point, None))
    with TemporaryDirectory(dir=workspace) as trial:
        recorded[-1] = exercise(case, point, Path(trial), monkeypatch)
