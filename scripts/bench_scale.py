# SPDX-License-Identifier: Apache-2.0
"""Non-qualifying local E7 engineering trials on disposable synthetic stores only."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.support.bench_scale import main

if __name__ == "__main__":
    raise SystemExit(main())
