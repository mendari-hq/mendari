# SPDX-License-Identifier: Apache-2.0
"""The review and action state machine on SQLite (`tests/sim/review_machine.py`)."""

from pathlib import Path

from tests.sim.review_machine import run_review_machine


def test_review_machine_sqlite(tmp_path: Path) -> None:
    run_review_machine(tmp_path)
