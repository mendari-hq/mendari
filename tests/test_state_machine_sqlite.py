# SPDX-License-Identifier: Apache-2.0
from contextlib import nullcontext
from pathlib import Path

from tests.sim.review_machine import run_review_machine


def test_review_machine_sqlite(tmp_path: Path) -> None:
    run_review_machine(tmp_path, lambda: nullcontext(":memory:"))
