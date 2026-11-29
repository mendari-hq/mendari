# SPDX-License-Identifier: Apache-2.0
"""What a file held where this change began: the merge base of HEAD and main. A floor that only
rises is compared with it, so that a change cannot lower one (`tests/test_coverage_floors.py`,
`tests/test_mutation_score.py`). CI's job `test` checks out the whole history
(`fetch-depth: 0`), so there a merge base is always found; elsewhere (no git, no main, a shallow
clone) the comparison is skipped."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MAIN = ("origin/main", "main")


def merge_base() -> str | None:
    """The merge base of HEAD and main, or None where it cannot be read."""
    for ref in MAIN:
        found = subprocess.run(
            ["git", "merge-base", "HEAD", ref], cwd=ROOT, capture_output=True, text=True
        )
        if found.returncode == 0:
            return found.stdout.strip()
    return None


def text_at_merge_base(path: Path) -> str | None:
    """`path` as the merge base holds it; None where the merge base has no such file (it is
    new). Fails a run in CI where no merge base can be read, and skips it elsewhere."""
    base = merge_base()
    if base is None:
        if os.environ.get("CI"):
            pytest.fail("no merge base with main: CI's checkout must fetch the history")
        pytest.skip("no merge base with main here (no git, no main or a shallow clone)")
    shown = subprocess.run(
        ["git", "show", f"{base}:{path.relative_to(ROOT).as_posix()}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    return shown.stdout if shown.returncode == 0 else None
