# SPDX-License-Identifier: Apache-2.0
"""What a file held where this change began: the merge base of HEAD and the branch the change is
to merge into. A floor that only rises is compared with it, so that a change cannot lower one
(`tests/test_coverage_floors.py`, `tests/test_mutation_score.py`).

On CI, for a pull request, that branch is the pull request's own base (`GITHUB_BASE_REF`): one
stacked on another pull request is compared with that one, which may already have raised a
floor main has not, and not with main. Anywhere else it is main. CI's job `test` checks out the
whole history (`fetch-depth: 0`), every branch included, so there a merge base is always found;
elsewhere (no git, no main, a shallow clone) the comparison is skipped.

A base branch can be gone by the time a run reads it: the repository deletes a pull request's
branch once it merges, and "Re-run jobs" runs a stacked pull request's checks with the event
they first ran for, whose `GITHUB_BASE_REF` still names it. The base is then the commit that
event names (`pull_request.base.sha`): it outlives its branch, and the checkout holds it, as the
first parent of the merge commit CI tests. Only where neither is there is the pull request
compared with main, as it is once GitHub retargets it there. What that loses: a floor its base
raised that main does not hold (a base closed without merging) is not held against it, which is
right for a pull request now to merge into main.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MAIN = ("origin/main", "main")


def event_base() -> str | None:
    """The base commit of the pull request this CI run is for (`pull_request.base.sha` in the
    event GitHub gives the run, `GITHUB_EVENT_PATH`); None for any other run, or where the event
    cannot be read."""
    path = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    if not path:
        return None
    try:
        event = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    base = event.get("pull_request", {}).get("base", {}) if isinstance(event, dict) else {}
    sha = base.get("sha") if isinstance(base, dict) else None
    return sha if isinstance(sha, str) and sha.strip() else None


def bases() -> tuple[str, ...]:
    """The refs this change is to merge into, in order, the first with a merge base used: on CI
    for a pull request, its base branch (`GITHUB_BASE_REF`, set only for a pull request), then
    the base commit its event names, which outlives the branch; then main."""
    branch = os.environ.get("GITHUB_BASE_REF", "").strip()
    pull = (f"origin/{branch}", event_base()) if branch else ()
    found: list[str] = []
    for ref in (*pull, *MAIN):
        if ref and ref not in found:
            found.append(ref)
    return tuple(found)


def merge_base() -> str | None:
    """The merge base of HEAD and the branch this change is to merge into (`bases`, the first
    there), or None where none can be read."""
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
        tried = ", ".join(bases())
        if os.environ.get("CI"):
            pytest.fail(f"no merge base with any of {tried}: CI's checkout must fetch the history")
        pytest.skip(f"no merge base with any of {tried} here (no git, or a shallow clone)")
    return base


def text_at_merge_base(path: Path) -> str | None:
    """`path` as the merge base holds it; None where the merge base has no such file (it is
    new). Fails a run in CI where no merge base can be read, and skips it elsewhere."""
    return text_at(found_merge_base(), path.relative_to(ROOT).as_posix())
