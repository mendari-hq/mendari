# SPDX-License-Identifier: Apache-2.0
"""What the writer of `mendari-engine/6` costs, its replay member's capture and the reads and
locks of records of both shapes, on disposable synthetic stores only (notes/plans/e6-engine-6.md,
batch 0 and batch 5): the limits, the order and the one command are there."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.support.engine_six_bench import main

if __name__ == "__main__":
    raise SystemExit(main())
