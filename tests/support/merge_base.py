# SPDX-License-Identifier: Apache-2.0
"""What a file held where this change began: the merge base of HEAD and the branch the change is
to merge into. A floor that only rises is compared with it, so that a change cannot lower one
(`tests/test_coverage_floors.py`, `tests/test_mutation_score.py`).

On CI, for a pull request, that branch is the pull request's own base (`GITHUB_BASE_REF`): one
stacked on another pull request is compared with that one, which may already have raised a
floor main has not, and not with main. Anywhere else it is main. CI's job `test` checks out the
whole history (`fetch-depth: 0`), every branch included, so there a merge base is always found;
elsewhere (no git, no main, a shallow clone) the comparison is skipped.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MAIN = ("origin/main", "main")


def bases() -> tuple[str, ...]:
    """The refs this change is to merge into, the first found used: a pull request's base
    branch on CI (`GITHUB_BASE_REF`, set only for a pull request), or main."""
    branch = os.environ.get("GITHUB_BASE_REF", "").strip()
    return (f"origin/{branch}",) if branch else MAIN


def merge_base() -> str | None:
    """The merge base of HEAD and the branch this change is to merge into (`bases`), or None
    where it cannot be read."""
    for ref in bases():
        found = subprocess.run(
            ["git", "merge-base", "HEAD", ref], cwd=ROOT, capture_output=True, text=True
        )
        if found.returncode == 0:
            return found.stdout.strip()
    return None


def text_at(base: str, path: str) -> str | None:
    """A file as commit `base` holds it, by its path relative to the repository; None where it
    holds no such file."""
    shown = subprocess.run(
        ["git", "show", f"{base}:{path}"], cwd=ROOT, capture_output=True, text=True
    )
    return shown.stdout if shown.returncode == 0 else None


def found_merge_base() -> str:
    """The merge base (`merge_base`). Fails a run in CI where none can be read, and skips it
    elsewhere."""
    base = merge_base()
    if base is None:
        if os.environ.get("CI"):
            pytest.fail(f"no merge base with {bases()[0]}: CI's checkout must fetch the history")
        pytest.skip(
            f"no merge base with {bases()[0]} here (no git, no such branch, or a shallow clone)"
        )
    return base


def text_at_merge_base(path: Path) -> str | None:
    """`path` as the merge base holds it; None where the merge base has no such file (it is
    new). Fails a run in CI where no merge base can be read, and skips it elsewhere."""
    return text_at(found_merge_base(), path.relative_to(ROOT).as_posix())
