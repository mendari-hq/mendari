# SPDX-License-Identifier: Apache-2.0
"""The profile of a qualifying scale run: what it may say, and whether it was there before."""

from __future__ import annotations

import copy
import json
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.support import bench_data as bench
from tests.support import bench_scale_profile as profiles
from tests.support.bench_scale_profile import Profile, Soak, commitment, moved, shortfalls

FOLDER = bench.ROOT / "tests/baselines/scale-profiles"
# The bytes the owner approved on 2026-12-19, before any run. A change of the profile is another
# one: it goes back to `approved: null` and `proposed` until the owner approves it.
APPROVED = "8b7b10bbf2b293788ea1cd6b8845e3852d75f0bff7b3eeadd2b10d51d0f6e2cb"
KEPT = {name: (FOLDER / f"{name}.json").read_bytes() for name in ("qualifying", "rehearsal")}


def read(data: Any) -> Profile:
    return Profile.read(json.dumps(data).encode())


def changed(kind: str, *edits: tuple[str, Any]) -> dict[str, Any]:
    data = json.loads(KEPT[kind])
    for path, value in edits:
        *above, last = path.split(".")
        place = data
        for name in above:
            place = place[name]
        place[last] = value
    return dict(data)


def test_the_committed_profile_says_the_plan_and_is_the_one_its_owner_approved() -> None:
    profile = Profile.read(KEPT["qualifying"])
    assert profile.kind == "qualifying"
    assert profile.sha256 == APPROVED if profile.approved else profile.sha256 != APPROVED
    assert "ADR-0041" in profile.data["ceilings"]["source"]
    assert profile.sha256 == bench.digest(KEPT["qualifying"])
    for tier, count in (("pilot", 0), ("first", 12), ("last", 13)):
        runs = profile.soaks(tier)
        assert len(runs) == len({run.name for run in runs}) == count
    # 6 hours and a quarter's warm-up, on each path, with both seeds, with the jobs and without.
    first = {(r.path, r.seed, r.jobs) for r in profile.soaks("first")}
    assert first == {(p, s, j) for p in profiles.PATHS for s in (41, 4101) for j in (True, False)}
    assert {profile.paced_s(r) for r in profile.soaks("first")} == {6.25 * 3600}
    final = profile.soaks("last")[-1]
    assert final.final and final.jobs and profile.paced_s(final) == 24.25 * 3600
    plan = profile.plan(final, 1)
    assert plan.control_minutes is None and plan.total_minutes == 24 * 60 + 15


def test_a_rehearsal_is_short_and_can_never_be_approved() -> None:
    profile = Profile.read(KEPT["rehearsal"])
    assert profile.kind == "rehearsal" and profile.speed > 1
    assert profile.events("last") < 100_000
    approval = {"by": "the owner", "on": "2026-12-19"}
    with pytest.raises(ValueError, match="approval"):
        read(changed("rehearsal", ("approved", approval), ("ceilings.status", "approved")))


def test_an_approval_covers_the_ceilings_and_names_who_and_when() -> None:
    approval = {"by": "the owner", "on": "2026-12-19"}
    both = (("approved", approval), ("ceilings.status", "approved"))
    neither = (("approved", None), ("ceilings.status", "proposed"))
    assert read(changed("qualifying", *both)).approved
    assert not read(changed("qualifying", *neither)).approved
    for edits in ((both[0], neither[1]), (neither[0], both[1])):
        with pytest.raises(ValueError, match="proposed until"):
            read(changed("qualifying", *edits))
    for wrong in ({"by": " ", "on": "2026-12-19"}, {"by": "x", "on": "soon"}, {"by": "x"}):
        with pytest.raises(ValueError):
            read(changed("qualifying", ("approved", wrong), both[1]))


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("soak.hours", 1),
        ("soak.final.hours", 6),
        ("soak.control_minutes", 5),
        ("soak.speed", 2),
        ("soak.paths", ["sqlite", "direct"]),
        ("soak.seeds", [41]),
        ("soak.jobs", [True]),
        ("soak.processes", 1),
        ("soak.capacity_seconds", 5),
        ("seeds", [41]),
        ("backends", ["postgres"]),
        ("sizes.last", 1_000_001),
        ("sizes.first", 100_000),
        ("machine.system", "any"),
        ("postgres.settings", ["shared_buffers=4GB", "fsync=off"]),
        ("postgres.settings", ["synchronous_commit=off"]),
        ("postgres.settings", ["track_counts=off"]),  # autovacuum off by another name
        ("postgres.settings", ["autovacuum_naptime=2147483"]),
        ("machine.swap_mib", 1),
        ("ceilings.first.engine_verify_s", 301),
        ("ceilings.last.retention_s", 1201),
        ("ceilings.growth_times", 13),
        ("ceilings.queue_p99_ms", 501),
        ("ceilings.decision_p99_ms", 751),
        ("ceilings.peak_mib.export_node", 2049),
    ],
)
def test_a_qualifying_profile_shortens_nothing_of_the_plan(path: str, value: Any) -> None:
    with pytest.raises(ValueError):
        read(changed("qualifying", (path, value)))


def test_a_qualifying_profile_may_be_stricter_than_the_budgets() -> None:
    profile = Profile.read(KEPT["qualifying"])
    given = {k: v for k, v in profile.data["ceilings"].items() if k in profiles.BUDGETS}
    assert given == profiles.BUDGETS  # the proposal is ADR-0041's own
    stricter = (("ceilings.growth_times", 11), ("ceilings.peak_mib.server", 256))
    assert read(changed("qualifying", *stricter, ("postgres.settings", ["work_mem=64MB"])))


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("format", "mendari-scale-profile/2"),
        ("name", "../x"),
        ("kind", "trial"),
        ("extra", 1),
        ("machine.cpus", 0),
        ("machine.swap_mib", -1),
        ("limits.first.rss_mib", 0),
        ("limits.first.more", 1),
        ("postgres.settings", ["max_connections=200 -c fsync=off"]),
        ("ceilings.growth_times", 1.5),
        ("ceilings.peak_mib.server", True),
        ("ceilings.first.retention_s", None),
        ("ceilings.source", ""),
        ("soak.paths", ["pooled", "direct"]),
        ("soak.jobs", []),
        ("soak.final.path", "file"),
        ("stop.last_hours", 0),
    ],
)
def test_an_invalid_profile_is_refused(path: str, value: Any) -> None:
    with pytest.raises(ValueError):
        read(changed("rehearsal", (path, value)))


def test_a_repeated_field_or_an_endless_file_is_refused() -> None:
    twice = KEPT["rehearsal"].replace(b'"name": ', b'"name": "other", "name": ', 1)
    with pytest.raises(ValueError, match="duplicate"):
        Profile.read(twice)
    with pytest.raises(ValueError, match="oversized"):
        Profile.read(KEPT["rehearsal"] + b" " * profiles.MAX_BYTES)


def test_a_soaks_name_says_all_that_sets_it_apart() -> None:
    assert Soak("first", "pooled", 41, False, 6).name == "pooled-41-jobs-off"
    assert Soak("last", "direct", 41, True, 24, final=True).name == "direct-final-41"
    assert Soak("first", "sqlite", 41, True, 6).backend == "sqlite"


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    """A checkout of its own, with one commit."""
    root = tmp_path / "checkout"
    root.mkdir()
    monkeypatch.setattr(profiles, "ROOT", root.resolve())

    def git(*args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.org"]
        found = subprocess.run(
            ["git", *identity, *args], cwd=root, capture_output=True, text=True, timeout=30
        )
        if found.returncode:
            pytest.skip("git does not run here")
        return found.stdout.strip()

    git("init", "-q")
    (root / "profile.json").write_bytes(KEPT["rehearsal"])
    git("add", "-A")
    git("commit", "-q", "--no-gpg-sign", "--no-verify", "-m", "start")
    return git


def test_a_profile_counts_only_as_the_commits_own_file(
    repository: Callable[..., str],
) -> None:
    path = profiles.ROOT / "profile.json"
    profile = Profile.read(path.read_bytes())
    found = commitment(profile, path)
    assert found["commit"] == repository("rev-parse", "HEAD")
    assert found["profile_committed"] and found["clean"]
    assert found["committed_at"] <= found["started_at"] <= time.time()
    # One byte more is another profile, and a file beside the commit is not a clean checkout.
    path.write_bytes(KEPT["rehearsal"] + b"\n")
    other = commitment(Profile.read(path.read_bytes()), path)
    assert not other["profile_committed"] and not other["clean"]
    outside = profiles.ROOT.parent / "elsewhere.json"
    outside.write_bytes(KEPT["rehearsal"])
    assert not commitment(profile, outside)["profile_committed"]


def test_a_smaller_machine_is_named_for_what_it_lacks(tmp_path: Path) -> None:
    profile = Profile.read(KEPT["qualifying"])
    gib = 1024**3
    fits = {
        "system": "Linux",
        "cpus": 8,
        "memory_bytes": int(31.2 * gib),
        "swap_bytes": 0,
        "disk_free_bytes": 700 * gib,
    }
    assert shortfalls(profile, fits) == []
    for key, value, name in (
        ("system", "Darwin", "system"),
        ("cpus", 7, "cpus"),
        ("memory_bytes", 29 * gib, "memory"),
        ("swap_bytes", 1, "swap"),
        ("disk_free_bytes", 699 * gib, "disk"),
    ):
        assert shortfalls(profile, {**fits, key: value}) == [name]
    here = profiles.machine(tmp_path)
    assert profiles.host(tmp_path).keys() == here.keys() - {"fsync_ms"}
    assert here["cpus"] >= 1 and here["memory_bytes"] > gib and here["fsync_ms"] > 0
    assert list(tmp_path.iterdir()) == []


def test_a_run_goes_on_only_on_the_machine_it_began_on() -> None:
    profile = Profile.read(KEPT["qualifying"])
    gib = 1024**3
    first = {
        "system": "Linux",
        "arch": "x86_64",
        "cpus": 16,
        "memory_bytes": 64 * gib,
        "swap_bytes": 0,
        "disk_bytes": 900 * gib,
        "disk_free_bytes": 800 * gib,
    }
    # The run fills the disk itself, and a kernel keeps a little more of the memory.
    later = {**first, "disk_free_bytes": 200 * gib, "memory_bytes": 63 * gib}
    assert moved(profile, first, later) == []
    for change, names in (
        ({"cpus": 8}, ["cpus"]),  # still the profile's, and not the same
        ({"cpus": 32}, ["cpus"]),
        ({"memory_bytes": 32 * gib}, ["memory"]),
        ({"swap_bytes": 1}, ["swap"]),
        ({"disk_bytes": 1000 * gib}, ["disk"]),
        ({"arch": "aarch64"}, ["system"]),
        ({"cpus": 2, "memory_bytes": gib, "swap_bytes": gib}, ["cpus", "memory", "swap"]),
    ):
        assert moved(profile, first, {**later, **change}) == names


def test_the_profile_given_is_not_changed_by_reading_it() -> None:
    data = changed("qualifying")
    before = copy.deepcopy(data)
    read(data).soaks("last")
    assert data == before
