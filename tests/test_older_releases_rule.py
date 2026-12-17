# SPDX-License-Identifier: Apache-2.0
"""This tree is tested against the latest published release alone (ADR-0028, the note of
2026-12-15): `tests/support/older.py` names one release, the newest published one the changelog
can tell of, and a release published after it replaces it there and is never added beside it.
What it names is a release: no newer than this version, with its section in CHANGELOG.md, its
wheel pinned by sha256 and its upload time stated. These read no network: they run in the default
suite, so a release that shipped and was not taken up fails where every change is tested."""

from __future__ import annotations

import importlib.util
import re
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

import mendari
from mendari.core.audit import ENGINE_SCHEMA
from mendari.hub.registry import REGISTRY_SCHEMA
from tests import test_older_registry, test_older_releases
from tests.support.older import LATEST, LATEST_REGISTRY_MARK, RELEASES, is_fenced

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


def has_unreleased(text: str) -> bool:
    """Whether CHANGELOG.md lists a change under `## Unreleased`."""
    found = re.search(r"^## Unreleased\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    return found is not None and bool(found[1].strip())


def latest_published(current: str, sections: list[str], unreleased: bool) -> set[str]:
    """What the latest published release can be, for a tree that says it is `current`. Before its
    release, that is the newest of the changelog's `sections` older than it. Once a change is
    listed as unreleased over `current`'s own section, `current` is out, and it is that one. In
    between (the release's own commit, and those up to the next change) it is either."""
    before = [version for version in sections if order(version) < order(current)]
    found = {max(before, key=order)} if before else set()
    if current not in sections:
        return found
    return {current} if unreleased else {*found, current}


def wrong_releases(
    current: str, sections: list[str], runs: list[str], *, unreleased: bool
) -> str | None:
    """What to change when the releases the job `runs` are not the latest published one, alone;
    None when they are."""
    latest = latest_published(current, sections, unreleased)
    if not latest:
        return f"CHANGELOG.md names no release before {current}"
    if len(runs) == 1 and runs[0] in latest:
        return None
    named = " or ".join(sorted(latest, key=order))
    return (
        f"This is Mendari {current}. It is tested against the latest published release alone, "
        f"{named}, and not against {', '.join(runs) or 'none'}. Make LATEST in "
        "tests/support/older.py that release: its wheel's file name, address and sha256, and its "
        f"upload time, from https://pypi.org/pypi/mendari/{max(latest, key=order)}/json, and the "
        "mark it writes. It replaces the one before it (ADR-0028, the note of 2026-12-15)."
    )


def test_the_job_runs_the_latest_published_release_and_no_other() -> None:
    unreleased = has_unreleased(CHANGELOG.read_text())
    wrong = wrong_releases(mendari.__version__, released(), list(RELEASES), unreleased=unreleased)
    assert wrong is None, wrong
    assert {LATEST.version: LATEST} == RELEASES


@pytest.mark.parametrize("name", ["older-releases", "postgres-hosted"])
def test_the_release_job_exercises_the_transaction_pooler(name: str) -> None:
    """A missing pooler URL would silently skip the release's pooled retry trials."""
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_bytes())["jobs"]
    job = jobs[name]
    direct = urlsplit(job["env"]["MENDARI_TEST_DATABASE_URL"])
    pool = urlsplit(job["env"].get("MENDARI_TEST_POOLER_URL", ""))
    assert pool.hostname == "127.0.0.1" and pool.port != direct.port
    assert pool.path == direct.path == "/mendari_test"
    steps = job["steps"]
    (suite,) = [i for i, step in enumerate(steps) if "pytest -m older" in step.get("run", "")]
    (start,) = [step for step in steps[:suite] if "edoburu/pgbouncer:" in step.get("run", "")]
    script = start["run"]
    assert f"127.0.0.1:{pool.port}:5432" in script and "POOL_MODE=transaction" in script
    assert "MENDARI_TEST_POOLER_URL" in script and "SELECT 1" in script
    assert not start.get("continue-on-error") and not start.get("if")
    image = re.search(r"edoburu/pgbouncer:[^\s]+@sha256:[0-9a-f]{64}", script)
    assert image and any(image[0] in step.get("run", "") for step in jobs["round-trips"]["steps"])


def test_release_databases_start_after_the_guarded_registry_login() -> None:
    """A job service is pulled before the login action can run, even on our own branches."""
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_bytes())["jobs"]
    for name in ("older-releases", "postgres-hosted"):
        job = jobs[name]
        assert "postgres" not in job.get("services", {})
        steps = job["steps"]
        (login,) = [s for s in steps if s.get("uses", "").startswith("docker/login-action@")]
        assert "github.event.pull_request.head.repo.full_name == github.repository" in login["if"]
        assert "github.actor != 'dependabot[bot]'" in login["if"]
        assert login.get("continue-on-error") is True  # anonymous fallback
        (start,) = [s for s in steps if "--name mendari-pg " in s.get("run", "")]
        (pool,) = [s for s in steps if "edoburu/pgbouncer:" in s.get("run", "")]
        assert steps.index(login) < steps.index(start) < steps.index(pool)
        assert "127.0.0.1:5432:5432" in start["run"] and "pg_isready" in start["run"]
        assert not start.get("continue-on-error") and not start.get("if")
        assert pool["env"]["POSTGRES_CONTAINER"] == "mendari-pg"


def test_a_release_added_beside_the_latest_is_refused() -> None:
    sections = ["0.5.1", "0.5.0", "0.4.2"]
    for runs in (["0.5.1", "0.5.0"], ["0.5.0", "0.5.1"], ["0.5.1", "0.5.2"], ["0.5.0"], []):
        told = wrong_releases("0.5.1", sections, runs, unreleased=True)
        assert told is not None and "alone, 0.5.1, and not against" in told, runs
    assert wrong_releases("0.5.1", sections, ["0.5.1"], unreleased=True) is None


def test_the_next_release_replaces_this_one_once_it_is_published() -> None:
    sections = ["0.2.1", "0.2.0", "0.1.2", "0.1.1", "0.1.0"]

    def wrong(current: str, at: int, runs: str, *, unreleased: bool) -> str | None:
        return wrong_releases(current, sections[at:], [runs], unreleased=unreleased)

    # The version is bumped, its section not written yet or a candidate's: the one before it.
    for unreleased in (False, True):
        assert wrong("0.2.1", 1, "0.2.0", unreleased=unreleased) is None
        assert wrong("0.2.1rc1", 0, "0.2.0", unreleased=unreleased) is None
        told = wrong("0.2.1", 1, "0.1.2", unreleased=unreleased)
        assert told is not None and "/pypi/mendari/0.2.0/json" in told
    # The release's own commit: its wheel is not on PyPI yet, and is a moment later.
    for runs in ("0.2.0", "0.2.1"):
        assert wrong("0.2.1", 0, runs, unreleased=False) is None
    assert wrong("0.2.1", 0, "0.1.2", unreleased=False) is not None
    # The first change after it: the release before it is no longer the one tested against.
    assert wrong("0.2.1", 0, "0.2.1", unreleased=True) is None
    assert wrong("0.2.1", 0, "0.2.0", unreleased=True) is not None
    assert (
        wrong("0.1.0", 4, "0.1.0", unreleased=False) is None
        and wrong("0.1.0rc1", 4, "0.1.0", unreleased=False)
        == "CHANGELOG.md names no release before 0.1.0rc1"
    )


def test_an_unreleased_change_is_read_from_the_changelog() -> None:
    assert has_unreleased("# C\n\n## Unreleased\n\n- **One.**\n\n## 0.2.0\n\n- Two.\n")
    assert not has_unreleased("# C\n\n## Unreleased\n\n## 0.2.0\n\n- Two.\n")
    assert not has_unreleased("# C\n\n## 0.2.0\n\n- `## Unreleased` is above.\n")


def skipped(module: ModuleType, word: str) -> list[bool]:
    """Whether each test of `module` whose skip's reason says `word` is skipped."""
    return [
        mark.args[0]
        for name, test in vars(module).items()
        if name.startswith("test_")
        for mark in getattr(test, "pytestmark", [])
        if mark.name == "skipif" and word in mark.kwargs["reason"]
    ]


@pytest.mark.parametrize(
    ("released", "current", "module", "fences", "shares", "always"),
    [
        (LATEST.mark, ENGINE_SCHEMA.mark, test_older_releases, 4, 2, 0),
        (LATEST_REGISTRY_MARK, REGISTRY_SCHEMA.mark, test_older_registry, 1, 1, 1),
    ],
    ids=["engine", "registry"],
)
def test_the_release_meets_either_the_fence_or_this_trees_own_mark(
    released: str, current: str, module: ModuleType, fences: int, shares: int, always: int
) -> None:
    """Each store's module runs its fence scenarios against a release at an older mark of that
    store, and its sharing ones against a release at this tree's. One set always runs; which one
    is said here, so that a raise of either mark, alone, is seen to turn its own fence's on."""
    store = current.partition("/")[0]
    assert not is_fenced(f"{store}/5", f"{store}/5")
    assert is_fenced(f"{store}/5", f"{store}/6") and is_fenced(f"{store}/9", f"{store}/10")
    with pytest.raises(ValueError, match=f"newer than {store}/5"):
        is_fenced(f"{store}/10", f"{store}/5")
    with pytest.raises(ValueError, match="two stores"):
        is_fenced("mendari-other/5", f"{store}/6")
    now = is_fenced(released, current)
    assert skipped(module, "to fence yet") == [not now] * fences
    assert skipped(module, "cannot share") == [now] * shares
    # A scenario of neither kind is counted too: it must hold on both sides of a raise.
    tests = [name for name in vars(module) if name.startswith("test_")]
    assert len(tests) == fences + shares + always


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
