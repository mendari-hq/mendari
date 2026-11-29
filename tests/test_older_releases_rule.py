# SPDX-License-Identifier: Apache-2.0
"""Each release adds the one before it (ADR-0028, point 5): the released versions CI runs against
this tree (`tests/support/older.py`'s `RELEASES`, the job `older-releases`) include the release
before this version, so that the release being made is tested against the one it replaces. And
each one named there is a release: no newer than this version, with its section in
CHANGELOG.md, its wheel pinned by sha256 and its upload time stated. These read no network:
they run in the default suite, so a version bumped without its predecessor fails where every
change is tested."""

from __future__ import annotations

import importlib.util
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import mendari
from tests.support.older import RELEASES

ROOT = Path(__file__).resolve().parents[1]
CHANGELOG = ROOT / "CHANGELOG.md"
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:(a|b|rc)(\d+))?")
_PRE = {"a": 0, "b": 1, "rc": 2}


def _check_release() -> Any:
    path = ROOT / "scripts" / "check_release.py"
    spec = importlib.util.spec_from_file_location("check_release", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def order(version: str) -> tuple[int, ...]:
    """A version as something to sort by: a pre-release (0.2.1rc1) before its release."""
    found = _VERSION.fullmatch(version)
    assert found, f"{version!r} is not a Mendari version"
    major, minor, patch, pre, number = found.groups()
    stage = (_PRE[pre], int(number)) if pre else (3, 0)
    return (int(major), int(minor), int(patch), *stage)


def released() -> list[str]:
    """The versions CHANGELOG.md has a section for: Mendari's releases, and this one's."""
    versions: list[str] = _check_release().changelog_versions(CHANGELOG.read_text())
    return versions


def missing_predecessor(current: str, sections: list[str], runs: list[str]) -> str | None:
    """What to add when the releases the job `runs` leave out the release before `current`
    (the newest of the changelog's `sections` older than it); None when they hold it."""
    older = [version for version in sections if order(version) < order(current)]
    if not older:
        return f"CHANGELOG.md names no release before {current}"
    before = max(older, key=order)
    if before in runs:
        return None
    return (
        f"This is Mendari {current}, and the release before it, {before}, is not among the "
        f"releases the older-releases job runs ({', '.join(runs)}). Add {before} to RELEASES "
        "in tests/support/older.py: its wheel's file name, address and sha256, and its upload "
        f"time, from https://pypi.org/pypi/mendari/{before}/json (ADR-0028, point 5: each "
        "release adds the one before it)."
    )


def test_the_job_runs_the_release_before_this_one() -> None:
    assert missing_predecessor(mendari.__version__, released(), list(RELEASES)) is None


def test_a_version_bumped_without_its_predecessor_is_caught_and_told_what_to_add() -> None:
    sections = ["0.2.1", "0.2.0", "0.1.2", "0.1.1", "0.1.0"]
    for current in ("0.2.1", "0.2.1rc1"):
        assert missing_predecessor(current, sections, ["0.2.0"]) is None
        told = missing_predecessor(current, sections, ["0.1.2"])
        assert told is not None and told.startswith(
            f"This is Mendari {current}, and the release before it, 0.2.0, is not among"
        )
        assert "Add 0.2.0 to RELEASES" in told and "/pypi/mendari/0.2.0/json" in told
    # A tree that still carries the last release's number is tested against the one before.
    assert missing_predecessor("0.2.0", sections[1:], ["0.1.2", "0.2.0"]) is None
    assert (
        missing_predecessor("0.1.0", ["0.1.0"], []) == "CHANGELOG.md names no release before 0.1.0"
    )


def test_each_release_the_job_runs_is_an_older_release_pinned_by_its_wheel() -> None:
    current = mendari.__version__
    sections = released()
    for version, release in RELEASES.items():
        assert release.version == version
        assert version in sections, f"{version} has no section in CHANGELOG.md: not a release"
        # Until the version is bumped, this tree still carries the number of the last release.
        assert order(version) <= order(current), f"{version} is newer than this tree, {current}"
        assert release.wheel == f"mendari-{version}-py3-none-any.whl", release.wheel
        assert release.url.startswith("https://files.pythonhosted.org/packages/"), release.url
        assert release.url.endswith(f"/{release.wheel}"), release.url
        assert re.fullmatch(r"[0-9a-f]{64}", release.sha256), release.sha256
        assert release.uploaded.endswith("Z"), "the upload time is UTC, as PyPI gives it"
        assert datetime.fromisoformat(release.uploaded).utcoffset() is not None


def test_the_order_of_versions() -> None:
    assert order("0.2.1rc1") < order("0.2.1") < order("0.10.0")
    assert order("0.1.2") < order("0.2.0") < order("0.2.1rc1")
    assert sorted(["0.2.0", "0.1.10", "0.1.2"], key=order) == ["0.1.2", "0.1.10", "0.2.0"]
