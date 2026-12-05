# SPDX-License-Identifier: Apache-2.0
"""The review and action state machine on Postgres (`tests/sim/review_machine.py`)."""

from pathlib import Path

from tests.conftest import postgres_target
from tests.sim.review_machine import run_review_machine


def test_review_machine_postgres(tmp_path: Path) -> None:
    with postgres_target() as target:
        run_review_machine(tmp_path, target)
