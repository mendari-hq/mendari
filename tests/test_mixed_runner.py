# SPDX-License-Identifier: Apache-2.0
"""Only a fixed, private development fixture may enter the mixed worker."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.bench_data import ROOT
from tests.support.child_env import measured


@pytest.mark.parametrize("refused", ["inherit", "target", "larger", "incomplete", "reserve"])
def test_mixed_worker_refuses_before_creating_data(tmp_path: Path, refused: str) -> None:
    options = [
        "--rss-mib",
        "1024",
        "--scratch-mib",
        "128",
        "--reserve-mib",
        str(2**30 if refused == "reserve" else 256),
        "--worker-seconds",
        "120",
    ]
    env = measured({"TMPDIR": str(tmp_path)})
    if refused == "inherit":
        env["DATABASE_URL"] = "synthetic-private-setting"
    if refused in ("target", "larger"):
        options.extend(
            ["--target", "synthetic-private-setting"]
            if refused == "target"
            else ["--events", "1000000"]
        )
    if refused == "incomplete":
        options.pop()
    result = subprocess.run(
        [sys.executable, "scripts/bench_mixed.py", *options],
        cwd=ROOT,
        env=env,
        timeout=60,
        capture_output=True,
        text=True,
    )
    assert result.returncode and result.stdout == ""
    assert result.stderr.strip() in ("mixed trial refused", "mixed trial incomplete")
    assert not list(tmp_path.iterdir())
