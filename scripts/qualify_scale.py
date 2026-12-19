# SPDX-License-Identifier: Apache-2.0
"""Run a committed scale profile's whole schedule (notes/plans/e7-qualifying-run.md)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.support.bench_scale_run import main

if __name__ == "__main__":
    raise SystemExit(main())
