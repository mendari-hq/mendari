# SPDX-License-Identifier: Apache-2.0
"""What the first writer of `mendari-engine/6` would cost, on disposable synthetic stores only
(notes/plans/e6-engine-6.md, batch 0): the limits, the order and the one command are there."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.support.engine_six_bench import main

if __name__ == "__main__":
    raise SystemExit(main())
