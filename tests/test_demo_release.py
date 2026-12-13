# SPDX-License-Identifier: Apache-2.0
"""Exact, offline per-case comparison with the published compatible writer."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mendari import __version__
from tests.support.older import RELEASES, child_environment, install


@pytest.mark.older
def test_every_synthetic_demo_decision_matches_the_released_wheel(tmp_path: Path) -> None:
    observer = Path(__file__).parent / "support/demo_cases.py"
    previous = install(RELEASES["0.5.0"])

    def run(python: Path, version: str) -> dict[str, Any]:
        home = tmp_path / version
        home.mkdir()
        observed = subprocess.run(
            [str(python), "-I", "-B", str(observer)],
            env=child_environment(home),
            cwd=home,
            timeout=120,
            text=True,
            capture_output=True,
            check=True,
        )
        report: dict[str, Any] = json.loads(observed.stdout)
        assert report["version"] == version
        assert len(report["cases"]) == len(set(report["cases"])) == 600
        assert report["automated"] == 326 and report["wrong"] == 9
        return report

    earlier = run(previous.python, previous.version)
    current = run(Path(sys.executable), __version__)
    assert earlier["cases"] == current["cases"]
