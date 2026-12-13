# SPDX-License-Identifier: Apache-2.0
"""Build, reproduce and discard an E7 synthetic engine and registry on one database."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.support.bench_mounted import main

if __name__ == "__main__":
    raise SystemExit(main())
