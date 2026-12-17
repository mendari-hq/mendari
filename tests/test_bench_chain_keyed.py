# SPDX-License-Identifier: Apache-2.0
"""The benchmark's keyed scenario (`scripts/bench_chain.py --keyed`), run for real and small: one
process, two callers, a fraction of a second, on a SQLite file and, where
`MENDARI_TEST_DATABASE_URL` names one, on Postgres. Nothing here reads a rate or a latency: the
tests hold what a run must say of itself. How its figures are held to a baseline is in
`tests/test_bench_chain.py`."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.support.child_env import measured

ROOT = Path(__file__).resolve().parents[1]
POSTGRES = os.environ.get("MENDARI_TEST_DATABASE_URL", "")
# The command itself, on the smallest grid: its servers and its agent service are processes.
SMALL = (
    "import sys; sys.path.insert(0, 'scripts'); import bench_chain as bench; "
    "bench.PROCESSES = (1,); bench.CALLERS = (2,); bench.callers_of = lambda *_: (2,); "
    "raise SystemExit(bench.main())"
)


def bench(tmp_path: Path, *arguments: str) -> dict[str, Any]:
    """The command's report. No time limit: making and dropping a database on a busy server has
    taken minutes, and the command's own waits (a process coming up, an answer) have theirs."""
    out = tmp_path / "bench.json"
    done = subprocess.run(
        [sys.executable, "-c", SMALL, *arguments, "--seconds", "0.2", "--json", str(out)],
        cwd=ROOT,
        env=measured({"PATH": os.environ["PATH"], "HOME": str(tmp_path), "TMPDIR": str(tmp_path)}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    assert "postgresql://" not in done.stdout and "ohk_" not in done.stdout
    written: dict[str, Any] = json.loads(out.read_text(encoding="utf-8"))
    return written


def check_keyed(row: dict[str, Any], replays: int) -> dict[str, Any]:
    """What every keyed setting says: the command itself fails where a decision was not a new one
    answered 200, a replay was not marked one, or the ledger gained another number of calls."""
    from mendari.core.idempotency import PURGE_BATCH

    keyed: dict[str, Any] = row["keyed"]
    got = keyed["callers"]["2"]
    assert got["decisions"] >= 2 and 0 < got["p50_ms"] <= got["p95_ms"]
    # One priced call a decision (the warm-up's and the counted ones too), none a replay.
    assert keyed["metered"] == keyed["storage"]["requests"] >= got["decisions"] + 6
    assert keyed["replay"]["replays"] == replays and keyed["replay"]["provider_calls"] == 0
    assert 0 < keyed["replay"]["p50_ms"] <= keyed["replay"]["p95_ms"]
    assert keyed["storage"]["rows_per_request"] == 1
    assert keyed["storage"]["row_bytes"] > 100
    assert keyed["purge"]["rows"] == PURGE_BATCH and keyed["purge"]["ms"] > 0
    return keyed


def test_a_keyed_run_on_sqlite_is_one_decision_a_key_and_none_a_replay(tmp_path: Path) -> None:
    written = bench(tmp_path, "--sqlite", "--keyed", "--replays", "4")
    [row] = written["rows"]
    assert (row["target"], row["delay_ms"], row["processes"]) == ("sqlite", 0.0, 1)
    keyed = check_keyed(row, 4)
    stored = keyed["storage"]["bytes_per_request"]
    assert stored is None or stored >= 0  # a SQLite built without `dbstat` cannot say
    # Each key table and index starts with one page of SQLite's 4,096 bytes, nearly all free: a
    # slow run's dozen keys fit in it and add no page (12 of 306 bytes: 0.0 on CI). Past one
    # page of key rows, the table must take another.
    if stored is not None and keyed["storage"]["requests"] * keyed["storage"]["row_bytes"] > 4096:
        assert stored > 0
    # What the counter around Postgres reads is in no figure of a file.
    assert "round_trips" not in row and "round_trips" not in keyed
    for figures in (row["callers"]["2"], keyed["callers"]["2"]):
        assert not any("lock" in name or "pool" in name for name in figures)


@pytest.mark.skipif(not POSTGRES, reason="set MENDARI_TEST_DATABASE_URL to run on Postgres")
def test_a_keyed_run_on_postgres_keeps_the_lock_s_one_statement(tmp_path: Path) -> None:
    written = bench(
        tmp_path, "--database-url", POSTGRES, "--delays", "0", "--keyed", "--replays", "4"
    )
    [row] = written["rows"]
    keyed = check_keyed(row, 4)
    held = json.loads((ROOT / "tests/baselines/round_trips.json").read_bytes())["scenarios"]
    limit = held["decide-keyed/signed-in/encrypt/AUTO"]["statements_under_lock"]
    assert keyed["round_trips"]["under_lock"] == limit == 1
    assert keyed["round_trips"]["decision"] > row["round_trips"]["decision"]  # its reservation's
    assert keyed["replay"]["round_trips"]["under_lock"] == 0  # a replay takes no lock
    assert 0 < keyed["replay"]["round_trips"]["decision"] < keyed["round_trips"]["decision"]
    assert keyed["storage"]["bytes_per_request"] > 0
    got = keyed["callers"]["2"]
    assert got["lock_held_ms"]["p50"] > 0 and got["lock_wait_ms"]["p50"] > 0
    # The kept baseline holds this run's counts, whatever its keyed figures say.
    from tests.test_bench_chain import BASELINE
    from tests.test_bench_chain import bench as script

    kept = json.loads(BASELINE.read_bytes())
    kept["rows"] = [r for r in kept["rows"] if script._key(r) == script._key(row)]
    assert len(kept["rows"]) == 1 and script.check(kept, written) == []
