# SPDX-License-Identifier: Apache-2.0
"""E7 development only. Measure a new synthetic store, then discard it."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.support.bench_data import main

if __name__ == "__main__":
    raise SystemExit(main())
