# SPDX-License-Identifier: Apache-2.0
"""What a file held where this change began: the merge base of HEAD with each branch the change
is to merge into. A floor that only rises, the threshold for the lines a change touches, and a
record new only for code a change made, are compared with each (`tests/test_coverage_floors.py`,
`tests/test_mutation_score.py`), and must hold against each. There is no comparison with one of
them alone: what this module gives is every merge base, or none.

On CI, for a pull request, those are its own base (`GITHUB_BASE_REF`) and main. One stacked on
another pull request is compared with that one, which may already have raised a floor main has
not; and with main, since GitHub runs no check again when a pull request is retargeted (the
workflow's trigger leaves `edited` out; GitHub's documented behaviour, not tried: #397 was not
to be retargeted): one opened against a branch that had lowered a floor, and then retargeted to
main, kept the checks that passed against that branch (the second re-check of the tests'
measures). Anywhere else, main alone. The scripts the jobs `coverage` and `mutation` run are
given the same two (`--base`, once for each). CI's checkouts hold the whole history
(`fetch-depth: 0`), every branch included, so there each merge base is found, and one that is
not fails the run; elsewhere (no git, no main, a shallow clone) a comparison that cannot be made
is skipped.

A base branch can be gone by the time a run reads it: the repository deletes a pull request's
branch once it merges (its setting `delete_branch_on_merge`, read 2026-12-03), and "Re-run jobs"
runs a stacked pull request's checks with the event they first ran for, whose `GITHUB_BASE_REF`
still names it (GitHub's documented behaviour, not tried). Its base is then the commit that
event names (`pull_request.base.sha`): it outlives its branch, and the checkout holds it, as the
first parent of the merge commit CI tests (documented, and so for #397's run 47201670173).

What this does not do: a pull request retargeted to a branch other than main is held to its
first base and to main, not to the new one, until a push runs its checks again; merged there, it
reaches main only through that branch's own pull request, whose checks hold it to main.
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


def targets() -> list[tuple[str, ...]]:
    """The branches this change is to merge into, each as the refs that can name it, the first
    that resolves to be used: on CI for a pull request, its base (its branch, `GITHUB_BASE_REF`,
    set only for a pull request; or, where that is gone, the commit its event names), then
    main; anywhere else main."""
    branch = os.environ.get("GITHUB_BASE_REF", "").strip()
    found: list[tuple[str, ...]] = []
    if branch:
        found.append(tuple(ref for ref in (f"origin/{branch}", event_base()) if ref))
    found.append(MAIN)
    return found


def bases() -> tuple[str, ...]:
    """Every ref `targets` names, in order, each once."""
    found: list[str] = []
    for refs in targets():
        for ref in refs:
            if ref not in found:
                found.append(ref)
    return tuple(found)


def resolved() -> list[tuple[tuple[str, ...], str | None]]:
    """Each branch this change is to merge into (`targets`), with the merge base of HEAD and the
    first of its refs that resolves; None where none does."""
    found: list[tuple[tuple[str, ...], str | None]] = []
    for refs in targets():
        commit = None
        for ref in refs:
            done = subprocess.run(
                ["git", "merge-base", "HEAD", ref], cwd=ROOT, capture_output=True, text=True
            )
            if done.returncode == 0:
                commit = done.stdout.strip()
                break
        found.append((refs, commit))
    return found


def merge_bases() -> list[str]:
    """The merge base of HEAD with each branch this change is to merge into (`resolved`), each
    commit once, in order. Fails a run on CI where one of them cannot be read (CI's checkout
    holds the whole history), and skips it elsewhere where none can be."""
    found: list[str] = []
    for refs, commit in resolved():
        if commit is None:
            if os.environ.get("CI"):
                pytest.fail(
                    f"no merge base with any of {', '.join(refs)}: CI's checkout must fetch "
                    "the history"
                )
            continue
        if commit not in found:
            found.append(commit)
    if not found:
        tried = ", ".join(bases())
        pytest.skip(f"no merge base with any of {tried} here (no git, or a shallow clone)")
    return found


def text_at(base: str, path: str) -> str | None:
    """A file as commit `base` holds it, by its path relative to the repository; None where it
    holds no such file."""
    shown = subprocess.run(
        ["git", "show", f"{base}:{path}"], cwd=ROOT, capture_output=True, text=True
    )
    return shown.stdout if shown.returncode == 0 else None


def texts_at_merge_bases(path: Path) -> list[str | None]:
    """`path` as each merge base holds it (`merge_bases`), in order; None for one that has no
    such file (it is new there)."""
    relative = path.relative_to(ROOT).as_posix()
    return [text_at(base, relative) for base in merge_bases()]
