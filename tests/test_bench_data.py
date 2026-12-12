# SPDX-License-Identifier: Apache-2.0
"""Development harness. Two small real runs, never a configured database or a scale job."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.support import bench_data as bench
from tests.support.child_env import measured
from tests.support.timing import time_bound

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "bench_data.py"


def cli(tmp_path: Path, *args: str, **settings: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        env=measured({"TMPDIR": str(tmp_path), **settings}),
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=time_bound(120),
        check=False,
    )


@pytest.mark.parametrize(
    "setting",
    [
        "MENDARI_DATABASE_URL",
        "MENDARI_TEST_DATABASE_URL",
        "MENDARI_AGENT_TOKEN",
        "MENDARI_PHI_KEY",
        "DATABASE_URL",
        "PGHOST",
        "PGSERVICE",
        "PGPASSWORD",
        "POSTGRES_URL",
    ],
)
def test_deployment_settings_are_refused_before_any_work(tmp_path: Path, setting: str) -> None:
    result = cli(tmp_path, "--profile", "engine", **{setting: "DO-NOT-REPEAT"})
    assert result.returncode and "inherited" in result.stderr
    assert "DO-NOT-REPEAT" not in result.stdout + result.stderr
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "flag", ["--db", "--database-url", "--scratch", "--reset", "--json", "--target"]
)
def test_no_way_to_name_or_reset_a_database_or_overwrite_a_file(tmp_path: Path, flag: str) -> None:
    existing = tmp_path / "existing.db"
    existing.write_bytes(b"sentinel")
    result = cli(tmp_path, "--profile", "engine", flag, str(existing))
    assert result.returncode and existing.read_bytes() == b"sentinel"
    assert "existing.db" not in result.stderr
    assert list(tmp_path.iterdir()) == [existing]


@pytest.mark.parametrize("size", [-1, 0, 199, 201, 10_001, 1_000_000, 10_000_000])
def test_only_the_two_development_cuts_are_available(size: int) -> None:
    with pytest.raises(ValueError):
        bench.Recipe("engine", size, 41)


def test_postgres_must_be_our_exact_local_container() -> None:
    identity = "5" * 64
    mapping = {"HostIp": "127.0.0.1", "HostPort": "50102"}
    shown = {"5432/tcp": [mapping]}
    assert bench.postgres_port(identity, [identity], shown) == 50102
    for owners, ports in (
        ([], shown),
        (["another"], shown),
        ([identity, "another"], shown),
        ([identity], {}),
        ([identity], {"5432/tcp": [mapping, mapping]}),
        ([identity], {"5432/tcp": [{**mapping, "HostIp": "0.0.0.0"}]}),
        ([identity], {"5432/tcp": [{**mapping, "HostIp": "10.0.1.1"}]}),
    ):
        with pytest.raises(ValueError):
            bench.postgres_port(identity, owners, ports)


def test_peak_residency_units_and_nearest_ranks() -> None:
    assert bench.rss_bytes(1234, "darwin") == 1234
    assert bench.rss_bytes(1234, "linux") == 1234 * 1024
    with pytest.raises(ValueError):
        bench.rss_bytes(0, "darwin")
    with pytest.raises(ValueError):
        bench.rss_bytes(100, "unknown")
    with pytest.raises(ValueError):
        bench.latencies([])
    assert bench.latencies(list(range(20, 0, -1))) == {
        "samples": 20,
        "p50_ms": 10,
        "p95_ms": 19,
        "p99_ms": 20,
        "max_ms": 20,
    }


@pytest.fixture(scope="module", params=("engine", "registry"))
def report(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Any]:
    tmp = tmp_path_factory.mktemp("bench-data")
    result = cli(tmp, "--profile", request.param, "--events", "200", "--seed", "41")
    assert result.returncode == 0, result.stderr
    assert len(result.stdout.encode()) <= 64 * 1024
    assert all(
        marker not in result.stdout + result.stderr
        for marker in (
            "E7-SYNTHETIC",
            "ohk_",
            "ohr_",
            "postgresql://",
            str(tmp),
        )
    )
    assert not list(tmp.iterdir())
    data = json.loads(result.stdout)
    assert data["recipe"]["profile"] == request.param
    return data


def test_count_commits_rebuild_and_check_each_independent_copy(report: dict[str, Any]) -> None:
    assert report["format"] == "mendari-bench-data/1"
    assert report["scope"] == "development" and report["backend"] == "sqlite"
    fixture = report["fixture"]
    assert fixture["events"] == sum(fixture["by_event"].values()) == 200
    assert fixture["sha256"] == report["rebuild_sha256"]
    assert len(fixture["head"]) == len(fixture["sha256"]) == 64
    assert fixture["leaves"] == 202  # bridge and introduction do not count as events
    jobs = report["measurements"]
    for name, job in jobs.items():
        assert job["peak_rss_bytes"] > 0 and job["wall_ms"] >= job["elapsed_ms"] > 0
        if name not in ("seed", "rebuild"):
            assert job["starting_events"] == 200
            assert job["starting_head"] == fixture["head"]
    assert jobs["verify"]["verified_events"] == 200
    assert jobs["purge"]["verified_events"] >= 200
    if report["recipe"]["profile"] == "engine":
        assert fixture["by_event"]["decision.created"] == 100
        assert fixture["outcomes"].keys() == {"AUTO", "BLOCK", "ABSTAIN", "HUMAN_REVIEW"}
        assert fixture["reviews"] == {"pending": 20, "resolved": 20, "not_required": 60}
        assert fixture["linked"] == 10
        assert fixture["expired"]["inputs"] == jobs["purge"]["removed"]["inputs"] == 20
        assert jobs["purge"]["removed"]["notes"] > 0
        assert jobs["purge"]["remaining_inputs"] == 80
        assert jobs["verify"]["order_findings"] == 0
        assert 0 < jobs["tail"]["verified_events"] < 200
        assert jobs["export"]["verified_leaves"] == 202
        assert jobs["queue"]["audited_reads"] > 0
        assert jobs["queue"]["cells"]["empty/reviewer/all"]["returned"] == 0
        assert jobs["queue"]["cells"]["hot/viewer/all"]["returned"] > 0
        assert jobs["benchmark"]["replies"] > jobs["benchmark"]["created"] > 0
        assert jobs["benchmark"]["refused"] == 0
    else:
        assert not {"queue", "benchmark"} & jobs.keys()
        assert fixture["namespaces"] == 2 and fixture["listed"] == 1
        assert fixture["sites"] == 4 and fixture["archives"] == 8
        assert fixture["deleted"] and fixture["withdrawals"]
        assert fixture["tickets"] and fixture["evaluations"]
        assert jobs["purge"]["removed"]["orphan_archives"] == 1


def test_incomplete_reports_are_not_results(report: dict[str, Any]) -> None:
    bench.validate_report(report)
    for field in ("peak_rss_bytes", "elapsed_ms", "verified_events", "starting_head"):
        broken = {**report, "measurements": {**report["measurements"]}}
        failed = broken["measurements"]["verify"] = dict(report["measurements"]["verify"])
        del failed[field]
        with pytest.raises(ValueError):
            bench.validate_report(broken)
    with pytest.raises(ValueError):
        bench.validate_report({**report, "rebuild_sha256": "0" * 64})
    with pytest.raises(ValueError):
        bench.validate_report({**report, "measurements": {}})
