# SPDX-License-Identifier: Apache-2.0
"""Engineering controls on tiny synthetic jobs. No scale cut, Docker or download."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from tests.support import bench_data as bench
from tests.support.child_env import measured


def test_saved_engine_trials_reconcile_across_backends() -> None:
    folder = Path(__file__).resolve().parents[1] / "notes/plans/e7-trials"
    reports = []
    for backend in ("sqlite", "postgres"):
        report = json.loads((folder / f"engine-100k-41-{backend}.json").read_bytes())
        bench.validate_report(report)
        assert report["scope"] == "engineering" and report["backend"] == backend
        # Kept from before the populated grid, and no evidence of it under the new format.
        assert report["format"] == bench.SCALE_BEFORE_GRID
        with pytest.raises(ValueError):
            bench.validate_report({**report, "format": bench.SCALE_FORMAT, "paths": ["direct"]})
        assert report["recipe"] == {"profile": "engine", "events": 100_000, "seed": 41}
        assert report["fixture"]["checkpoint_events"] == 42_996
        assert report["measurements"]["tail"]["verified_events"] == 57_004
        assert report["measurements"]["verify"]["notes"] == {
            "checked": 39_542,
            "erased": 0,
            "unchecked": 0,
        }
        reports.append(report)
    left, right = reports
    for name in (
        "fixture",
        "rebuild_sha256",
        "engine_sha256",
        "harness_sha256",
        "typescript_sha256",
    ):
        assert left[name] == right[name]
    for name in ("sha256", "bytes", "streams", "verified_leaves"):
        assert left["measurements"]["export"][name] == right["measurements"]["export"][name]


def test_saved_plan_comparison_uses_the_same_sample_and_coverage() -> None:
    path = Path(__file__).resolve().parents[1] / "notes/plans/e7-trials/plans-10000.json"
    plans = json.loads(path.read_bytes())
    assert set(plans) == {"postgres-first", "postgres-indexed", "sqlite-first"}
    assert len({capture["fixture_sha256"] for capture in plans.values()}) == 1
    for key, capture in plans.items():
        assert capture["full"]["checked"] == 10_000 and capture["tail"]["checked"] == 5_629
        assert set(capture["plans"]) == {"settlement", "ancestors"}
        for query in capture["plans"].values():
            assert query["subjects"] == 500 and not query["spill"]
            assert query["scan_history"] == (key == "postgres-first")
            assert query["index"] == (key != "postgres-first")
            if key == "postgres-indexed":
                assert query["rows_touched"] == 1_000


def test_queue_comparison_keeps_the_same_fixture_and_all_page_checks() -> None:
    folder = Path(__file__).resolve().parents[1] / "notes/plans/e7-trials"
    before, after = (
        json.loads((folder / f"engine-100k-41-sqlite{suffix}.json").read_bytes())
        for suffix in ("", "-queue")
    )
    for report in (before, after):
        bench.validate_report(report)
    assert before["fixture"] == after["fixture"]
    left, right = before["measurements"], after["measurements"]
    assert left["export"]["sha256"] == right["export"]["sha256"]
    assert left["queue"]["audited_reads"] == right["queue"]["audited_reads"] == 680
    assert left["queue"]["deep_offset"] == right["queue"]["deep_offset"]
    for label, previous in left["queue"]["cells"].items():
        current = right["queue"]["cells"][label]
        assert previous["samples"] == current["samples"] == 5
        assert previous["returned"] == current["returned"]


@pytest.fixture
def clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in list(os.environ):
        if key.startswith(bench.SETTINGS):
            monkeypatch.delenv(key)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


def test_engineering_is_separate_from_both_development_cuts() -> None:
    from tests.support.bench_scale_limits import Limits

    for profile in bench.PROFILES:
        for size in (100_000, 1_000_000, 10_000_000):
            scale = bench.ScaleRecipe(profile, size, 41)
            assert scale.engineering and scale.jobs == bench.Recipe(profile, 200, 41).jobs
            with pytest.raises(ValueError):
                bench.Recipe(profile, size, 41)
            with pytest.raises(ValueError):
                bench.run(scale, "sqlite")  # no explicit resource budget
        for size in (0, 200, 10_000, 99_999, 100_001, 10_000_001):
            with pytest.raises(ValueError):
                bench.ScaleRecipe(profile, size, 41)
    limits = Limits(rss_mib=1024, scratch_mib=512, reserve_mib=128, worker_seconds=7200)
    for key in asdict(limits):
        for invalid in (0, -1, True, 0.5):
            with pytest.raises(ValueError):
                Limits(**{**asdict(limits), key: invalid})
    with pytest.raises(ValueError):
        bench.run(bench.Recipe("engine", 200, 41), "sqlite", limits=limits)
    with pytest.raises(ValueError):
        bench.run(bench.ScaleRecipe("engine", 100_000, 41), "sqlite", limits=limits)


def test_scale_cli_refuses_inheritance_targets_and_missing_or_invalid_limits(
    clean: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.support import bench_scale

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("started a trial")

    monkeypatch.setattr(bench, "run", unexpected)
    args = ["--profile", "engine", "--events", "100000", "--backend", "sqlite"]
    limits = [
        "--rss-mib",
        "512",
        "--scratch-mib",
        "512",
        "--reserve-mib",
        "128",
        "--worker-seconds",
        "7200",
    ]
    existing = clean / "DO-NOT-REPEAT.db"
    existing.write_bytes(b"untouched")
    for extra in (
        [],
        limits[:-2],
        [*limits, "--db", str(existing)],
        [*limits, "--target", str(existing)],
        [*limits, "--scratch", str(existing)],
        [*limits, "--reserve-mib", "0"],
        [*limits, "--events", "10000"],
        [*limits, "--events", "123456"],
        [*limits, "--profile", "registry", "--typescript"],
    ):
        with pytest.raises(SystemExit) as stop:
            bench_scale.main([*args, *extra])
        assert stop.value.code == 2
    for setting in ("MENDARI_DATABASE_URL", "PGSERVICE", "OPENAI_API_KEY", "DOCKER_HOST"):
        monkeypatch.setenv(setting, "DO-NOT-REPEAT")
        with pytest.raises(SystemExit) as stop:
            bench_scale.main([*args, *limits])
        assert stop.value.code == 2
        monkeypatch.delenv(setting)
    output = capsys.readouterr()
    assert not output.out and "DO-NOT-REPEAT" not in output.err
    assert list(clean.iterdir()) == [existing] and existing.read_bytes() == b"untouched"


LIMITS = [
    *("--events", "100000", "--rss-mib", "512", "--scratch-mib", "512"),
    *("--reserve-mib", "128", "--worker-seconds", "7200"),
]


def test_the_pooled_grid_takes_only_the_two_local_test_containers(
    clean: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Asked for by name (`--pooled`), the two test containers' settings are read. Without the
    flag they are refused as ever, and with it every other inherited setting still is."""
    from tests.support import bench_scale

    asked: list[Any] = []

    def recorded(recipe: Any, backend: str, **settings: Any) -> bench.JSON:
        assert not any(name.startswith(bench.SETTINGS) for name in os.environ)
        asked.append(settings["borrowed"])
        return {"failed": []}

    monkeypatch.setattr(bench, "run", recorded)
    direct = "postgresql://someone:DO-NOT-REPEAT@127.0.0.1:56432/x?options=-csearch_path%3Dy"
    pooler = "postgresql://someone:DO-NOT-REPEAT@localhost:56433/x"
    engine = ["--profile", "engine", "--backend", "postgres", *LIMITS]
    pooled = [*engine, "--pooled"]
    remote = "postgresql://someone:DO-NOT-REPEAT@db.example.org:5432/x"
    for args, given in (
        (engine, {"MENDARI_TEST_DATABASE_URL": direct, "MENDARI_TEST_POOLER_URL": pooler}),
        (pooled, {}),
        (pooled, {"MENDARI_TEST_DATABASE_URL": direct}),
        (pooled, {"MENDARI_TEST_POOLER_URL": pooler}),
        (pooled, {"MENDARI_TEST_DATABASE_URL": remote, "MENDARI_TEST_POOLER_URL": pooler}),
        (pooled, {"MENDARI_TEST_DATABASE_URL": direct, "MENDARI_TEST_POOLER_URL": remote}),
        (
            pooled,
            {
                "MENDARI_TEST_DATABASE_URL": direct,
                "MENDARI_TEST_POOLER_URL": pooler,
                "MENDARI_DATABASE_URL": direct,
            },
        ),
        (["--profile", "engine", "--backend", "sqlite", *LIMITS, "--pooled"], {}),
        (["--profile", "registry", "--backend", "postgres", *LIMITS, "--pooled"], {}),
    ):
        with monkeypatch.context() as patched:
            for name, value in given.items():
                patched.setenv(name, value)
            with pytest.raises(SystemExit) as stop:
                bench_scale.main(args)
            assert stop.value.code == 2
    assert asked == [] and "DO-NOT-REPEAT" not in "".join(capsys.readouterr())

    with monkeypatch.context() as patched:
        patched.setenv("MENDARI_TEST_DATABASE_URL", direct)
        patched.setenv("MENDARI_TEST_POOLER_URL", pooler)
        assert bench_scale.main(pooled) == 0
    [borrowed] = asked
    assert borrowed.paths == ("direct", "pooled") and "DO-NOT-REPEAT" not in repr(borrowed)
    target = borrowed.direct("e7_one")
    assert target == "postgresql://someone:DO-NOT-REPEAT@127.0.0.1:56432/e7_one?sslmode=disable"
    assert borrowed.pooled(target) == target.replace(":56432", ":56433")


def test_scale_entry_point_has_no_implicit_large_run(clean: Path) -> None:
    result = subprocess.run(
        [sys.executable, "scripts/bench_scale.py", "--profile", "engine"],
        cwd=bench.ROOT,
        capture_output=True,
        text=True,
        check=False,
        env=measured({"TMPDIR": str(clean)}),
    )
    assert result.returncode == 2 and "usage:" in result.stderr
    assert not result.stdout and not list(clean.iterdir())


def test_storage_reserve_fails_before_the_first_worker(
    clean: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.support import bench_scale

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("started a worker")

    monkeypatch.setattr(bench, "_child", unexpected)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: type("Space", (), {"free": 1024}))
    status = bench_scale.main(
        [
            "--profile",
            "registry",
            "--backend",
            "sqlite",
            "--events",
            "100000",
            "--rss-mib",
            "512",
            "--scratch-mib",
            "512",
            "--reserve-mib",
            "128",
            "--worker-seconds",
            "7200",
        ]
    )
    output = capsys.readouterr()
    failure = json.loads(output.out)
    assert status == 1 and failure["qualifying"] is False
    assert failure["scope"] == "engineering" and failure["failed"] == ["preflight"]
    assert failure["reason"] == "disk-reserve" and not failure["completed"]
    assert "Traceback" not in output.err and str(clean) not in output.out + output.err
    assert not list(clean.iterdir())


def test_quiescent_source_and_eager_clone_reclamation(clean: Path) -> None:
    with bench._databases(clean, "sqlite") as targets:
        seed = Path(targets("seed"))
        seed.write_bytes(b"closed")
        for ending in ("-wal", "-journal", "-shm"):
            sidecar = Path(f"{seed}{ending}")
            sidecar.touch()
            with pytest.raises(ValueError):
                targets("verify")
            assert not (clean / "verify.db").exists()
            sidecar.unlink()
        for job in ("rebuild", "verify", "purge", "resume"):
            clone = Path(targets(job))
            assert clone.read_bytes() == (b"" if job == "rebuild" else b"closed")
            wal = Path(f"{clone}-wal")
            wal.touch()
            targets.release(job)
            assert not clone.exists() and not wal.exists() and seed.read_bytes() == b"closed"


def test_engineering_reserves_the_live_key_after_long_simulated_traffic(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.bench_data_fixture import START, Scenario, _seed

    class LongGap(Scenario):
        def step(self, **delta: int) -> None:
            super().step(**delta)
            if delta == {"seconds": 1} and (self.now - START).days == 31:
                super().step(seconds=400_000)

    monkeypatch.setattr(bench.ScaleRecipe, "sizes", (200,))
    scenario = LongGap(bench.ScaleRecipe("engine", 200, 41))
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", scenario.origin)
    run = _seed(scenario, str(clean / "tiny.db"), clean)
    fixture = run["fixture"]
    assert (scenario.now - START).total_seconds() == 31 * 86400 + 400_000 + 10
    assert fixture["controls"]["parts"] == 9
    assert fixture["expired"]["idempotency_keys"] == 2
    assert fixture["expired"]["inputs"] == 20 and run["notes"]["checked"] == 60


def test_failure_keeps_only_completed_cold_evidence_and_reclaims_every_copy(
    clean: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.support.bench_scale_limits import Limits

    # Override the allow-list in this test and in its isolated child only. The installed
    # command and worker never accept a development size in engineering mode.
    monkeypatch.setattr(bench.ScaleRecipe, "sizes", (200,))
    monkeypatch.setattr(
        bench,
        "WORKER",
        "from tests.support.bench_data import ScaleRecipe; ScaleRecipe.sizes=(200,); "
        + bench.WORKER,
    )
    original = bench._child
    seen: list[str] = []

    def measured_job(
        recipe: bench.Recipe, job: str, target: str, folder: Path, fixture: bench.JSON, **kw: Any
    ) -> bench.JSON:
        seen.append(job)
        assert (folder.parent / "seed.db").is_file()
        assert set(folder.parent.glob("*.db")) == {Path(target), folder.parent / "seed.db"}
        if job == "purge":
            raise RuntimeError("DO-NOT-REPEAT " + target)
        return original(recipe, job, target, folder, fixture, **kw)

    monkeypatch.setattr(bench, "_child", measured_job)
    limits = Limits(rss_mib=1024, scratch_mib=512, reserve_mib=128, worker_seconds=7200)
    report = bench.run(bench.ScaleRecipe("registry", 200, 41), "sqlite", limits=limits)
    captured = capsys.readouterr()
    progress = [json.loads(line) for line in captured.err.splitlines()]
    assert [p["stage"] for p in progress if p["state"] == "started"] == seen
    assert [p["stage"] for p in progress if p["state"] == "completed"] == seen[:-1]
    assert seen == ["seed", "rebuild", "verify", "purge"], report
    assert report["failed"] == ["purge"] and report["qualifying"] is False
    assert report["limits"]["worker_seconds"] == 7200
    assert list(report["completed"]) == seen[:-1]
    for data in report["completed"].values():
        assert data["verified_events"] == 200 and data["wall_ms"] > 0
    whole = captured.out + captured.err + json.dumps(report)
    for private in ("Traceback", "DO-NOT-REPEAT", str(clean), "postgresql://"):
        assert private not in whole
    assert not list(clean.iterdir()) and len(bench.encoded(report)) < bench.MAX_BYTES
    with pytest.raises(ValueError):
        bench.validate_report(report)


@pytest.mark.parametrize("reason", ["worker-timeout", "rss-limit", "scratch-limit"])
def test_monitor_stops_a_private_worker_without_a_large_allocation(
    reason: str, clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support import bench_scale_limits as resources

    limits = resources.Limits(rss_mib=512, scratch_mib=1, reserve_mib=1, worker_seconds=1)
    guard = resources.Guard(clean, limits)
    guard.preflight()
    if reason == "rss-limit":
        monkeypatch.setattr(resources, "group_rss_bytes", lambda pid: 513 * 1024**2)
    if reason == "scratch-limit":
        with (clean / "sparse").open("xb") as output:
            output.truncate(1024**2 + 1)
    with pytest.raises(resources.Stopped, match=reason):
        guard.run(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            cwd=clean,
            env=measured({}),
            request=b"{}",
        )


def test_cold_verifier_reads_the_starting_cut_once_and_never_rebuilds_the_image(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import patch

    from tests.support import bench_data_fixture as fixture

    recipe = bench.Recipe("engine", 200, 41)
    with patch.dict(os.environ), bench._databases(clean, "sqlite") as targets:
        seed = clean / "seed"
        seed.mkdir()
        manifest = fixture.exercise(recipe, "seed", targets("seed"), seed, {})["fixture"]
        original = fixture.cut
        reads = 0

        def count(store: fixture.Store) -> tuple[int, str]:
            nonlocal reads
            reads += 1
            return original(store)

        def unexpected(*args: Any) -> None:
            pytest.fail("fingerprinting in a measured verifier")

        monkeypatch.setattr(fixture, "cut", count)
        monkeypatch.setattr(fixture, "_image", unexpected)
        for name in ("verify", "tail"):
            reads = 0
            checked = fixture.exercise(recipe, name, targets(name), clean / name, manifest)
            assert checked["ok"] and reads == 1
            targets.release(name)


def test_postgres_budget_and_clone_lifetime_with_a_simulated_local_server(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.bench_scale_limits import Guard, Limits

    identity = "3" * 64
    calls: list[list[str]] = []
    pin = json.loads((bench.ROOT / "tests/baselines/postgres.json").read_bytes())
    limits = Limits(rss_mib=512, scratch_mib=256, reserve_mib=128, worker_seconds=7200)

    def command(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert kw["env"]["POSTGRES_PASSWORD"] not in argv
        if "context" in argv:
            output = "unix:///test/docker.sock"
        elif "run" in argv:
            assert "--pull=never" in argv and "--rm" in argv
            assert argv[argv.index("--memory") + 1] == "512m" and argv[-1] == pin["image"]
            output = identity
        elif "inspect" in argv:
            output = json.dumps({"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "50102"}]})
        elif "ps" in argv:
            output = f"{identity} 127.0.0.1:50102->5432/tcp"
        elif "psql" in argv:
            output = f"PostgreSQL {pin['server_version']} test-{pin['platform']}"
        elif "du -sk" in argv[-1]:
            output = (
                "2048 data\nFilesystem 1024-blocks Used Available Capacity Mounted\n"
                "test 2000000 2048 1997952 1% data"
            )
        else:
            if "createdb" in argv or "dropdb" in argv:
                assert kw["timeout"] == 7200
            output = ""
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(subprocess, "run", command)
    guard = Guard(clean, limits)
    with bench._databases(clean, "postgres", guard) as targets:
        assert guard.peak_scratch == 2048 * 1024
        targets("seed")
        targets("rebuild")
        targets.release("rebuild")
        targets("verify")
        targets.release("verify")
        with pytest.raises(ValueError):
            targets.release("seed")
    assert [a[-2:] for a in calls if "createdb" in a] == [
        ["template0", "e7_seed"],
        ["template0", "e7_rebuild"],
        ["e7_seed", "e7_verify"],
    ]
    assert [a[-1] for a in calls if "dropdb" in a] == ["e7_rebuild", "e7_verify"]
    assert "stop" in calls[-1] and calls[-1][-1] == identity and guard.postgres is None


def test_accepted_evidence_requires_the_export_identity_and_a_real_tail() -> None:
    recipe = bench.ScaleRecipe("engine", 100_000, 41)
    fixture = {
        "events": 100000,
        "leaves": 100002,
        "checkpoint_events": 50000,
        "decisions_per_owner": {"one": 50000},
    }
    complete: bench.JSON = {
        "verified_leaves": 100002,
        "streams": 2,
        "bytes": 256,
        "sha256": "a" * 64,
        "write_ms": 1.0,
        "elapsed_ms": 1.0,
        "wall_ms": 15.0,
        "typescript": {"verified_leaves": 100002, "elapsed_ms": 1.0, "peak_rss_bytes": 3000},
    }
    bench._engine_job(recipe, "export", fixture, complete, True)
    for missing in ("bytes", "sha256", "streams"):
        value = complete.copy()
        value.pop(missing)
        with pytest.raises((ValueError, KeyError)):
            bench._engine_job(recipe, "export", fixture, value, True)
    wrong = {**complete, "typescript": {**complete["typescript"], "elapsed_ms": 21.0}}
    with pytest.raises(ValueError):
        bench._engine_job(recipe, "export", fixture, wrong, True)
    for cutoff in (0, 100000):
        with pytest.raises(ValueError):
            bench._engine_job(
                recipe,
                "tail",
                {**fixture, "checkpoint_events": cutoff},
                {"ok": True, "verified_events": 100000 - cutoff},
                True,
            )


def test_export_phases_are_positive_sequential_durations_within_one_worker() -> None:
    recipe = bench.ScaleRecipe("engine", 100_000, 41)
    fixture = {"events": 100000, "leaves": 100002, "decisions_per_owner": {"a": 1}}
    node = {"verified_leaves": 100002, "elapsed_ms": 4.0, "peak_rss_bytes": 3000}
    complete = {
        "verified_leaves": 100002,
        "streams": 2,
        "bytes": 256,
        "sha256": "a" * 64,
        "write_ms": 4,
        "elapsed_ms": 4.0,
        "wall_ms": 12,
        "typescript": node,
    }
    bench._engine_job(recipe, "export", fixture, complete, True)
    for change in (
        {"wall_ms": 10},
        {"wall_ms": float("inf")},
        {"elapsed_ms": True},
        {"write_ms": False},
        {"write_ms": -1},
        {"typescript": dict(node, elapsed_ms=True)},
        {"typescript": dict(node, peak_rss_bytes=True)},
        {"typescript": dict(node, verified_leaves=100002.0)},
        {"verified_leaves": 100002.0},
        {"streams": 2.0},
    ):
        with pytest.raises(ValueError):
            bench._engine_job(recipe, "export", fixture, {**complete, **change}, True)
    without_node = {k: v for k, v in complete.items() if k != "typescript"}
    bench._engine_job(recipe, "export", fixture, {**without_node, "wall_ms": 8}, False)
    with pytest.raises(ValueError):
        bench._engine_job(recipe, "export", fixture, {**without_node, "wall_ms": 7}, False)


def test_a_tail_has_one_integer_population_and_no_full_walk_claims() -> None:
    recipe = bench.Recipe("engine", 200, 41)
    fixture = {"events": 200, "checkpoint_events": 199}
    complete = {"ok": True, "verified_events": 1}
    bench._engine_job(recipe, "tail", fixture, complete, False)
    for prefix, suffix in ((True, 199), (199, True), (199.75, 0.25), (199.0, 1), (199, 1.0)):
        with pytest.raises(ValueError):
            bench._engine_job(
                recipe,
                "tail",
                {**fixture, "checkpoint_events": prefix},
                {"ok": True, "verified_events": suffix},
                False,
            )
    for extra in (
        {"notes": {"checked": 3, "unchecked": 0, "erased": 0}},
        {"attempted_events": 1},
        {"failure": {"code": "org_walk"}},
    ):
        with pytest.raises(ValueError):
            bench._engine_job(recipe, "tail", fixture, {**complete, **extra}, False)


def test_only_the_complete_historical_org_walk_diagnostic_can_be_classified() -> None:
    recipe = bench.Recipe("engine", 10_000, 41)
    fixture = {"events": 10000, "leaves": 10002, "checkpoint_events": 4371}
    historical = {
        "reason": "log",
        "code": "org_walk",
        "sequence": 8646,
        "leaf": 8647,
        "previous_leaf": 63,
        "first_tail_leaf": 4373,
        "page_size": 4096,
    }
    job = {"ok": False, "attempted_events": 5629, "failure": historical}
    bench._engine_job(recipe, "tail", fixture, job, False)
    for field in historical:
        damaged = {k: v for k, v in historical.items() if k != field}
        with pytest.raises(ValueError):
            bench._engine_job(recipe, "tail", fixture, {**job, "failure": damaged}, False)
    for change in (
        {"previous_leaf": 4373},
        {"leaf": 4374, "sequence": 4373},
        {"sequence": 10001},
        {"sequence": 8647},
        {"first_tail_leaf": 4374},
        {"page_size": True},
        {"page_size": 0},
        {"reason": "order"},
    ):
        with pytest.raises(ValueError):
            bench._engine_job(
                recipe, "tail", fixture, {**job, "failure": {**historical, **change}}, False
            )


def test_an_incomplete_million_event_screen_cannot_count_as_a_pass() -> None:
    path = Path(__file__).resolve().parents[1] / "notes/plans/e7-trials"
    report = json.loads((path / "engine-1m-41-sqlite-queue-failure.json").read_bytes())
    assert report["failed"] == ["queue"] and report["reason"] == "worker-failed"
    assert not report["qualifying"]
    completed = report["completed"]
    assert set(completed) == {"seed", "rebuild", "verify", "purge", "tail", "export"}
    assert completed["verify"]["verified_events"] == 1_000_000
    assert (
        completed["export"]["verified_leaves"]
        == completed["export"]["typescript_leaves"]
        == 1_000_002
    )
    assert completed["purge"]["application_readable"] == 0
    assert completed["purge"]["remaining_copies"] == 2
    with pytest.raises(ValueError):
        bench.validate_report(report)


def test_recovered_queue_validates_one_million_event_cut_only() -> None:
    path = Path(__file__).resolve().parents[1] / "notes/plans/e7-trials"
    result = json.loads((path / "engine-1m-41-sqlite-queue.json").read_bytes())
    recipe = bench.ScaleRecipe(**result["recipe"])
    assert recipe == bench.ScaleRecipe("engine", 1_000_000, 41)
    assert result["scope"] == "recovered SQLite queue only" and result["qualifying"] is False
    assert result["pending"] == 100_000 and result["checkpoint_events"] == 429_246
    assert result["initial_leaves"] == 1_000_002
    assert sum(result["starting_cut"]["by_event"].values()) == recipe.events
    assert result["starting_cut"]["rows"]["notes"] == result["initial_notes"] == 396_130
    job = result["queue"]
    bench._check_job(recipe, "queue", result["starting_cut"], job, False)
    assert job["audited_reads"] == 1_000 and job["verified_events"] == 1_001_000
    assert job["deep_offset"] == 79_950
    assert sum(c["samples"] for c in job["cells"].values()) == 90
    assert sum(sum(c["values_ms"]) for c in job["cells"].values()) == pytest.approx(
        job["elapsed_ms"]
    )
    with pytest.raises(ValueError):
        bench.validate_report(result)


def test_private_queue_plans_cover_the_same_pages_as_the_http_fixture() -> None:
    path = Path(__file__).resolve().parents[1] / "notes/plans/e7-trials"
    http = json.loads((path / "engine-1m-41-sqlite-queue.json").read_bytes())
    plans = json.loads((path / "queue-index-diagnostic.json").read_bytes())
    assert plans["source"] == http["source"] and plans["queue_sha256"] == http["queue_sha256"]
    assert plans["completed"] and not plans["qualifying"]
    assert plans["matched_pages"] == 12
    expected = {
        label.replace("/viewer/", "/"): cell["returned"]
        for label, cell in http["queue"]["cells"].items()
        if "/viewer/" in label
    }
    expected.update({"hot/default": 100, "hot/cap": 500, "hot/deep": 50})
    assert set(plans["arms"]) == {"existing", "owner", "owner_and_agent"}
    for name, group in plans["arms"].items():
        assert {key: row["returned"] for key, row in group.items()} == expected
        for key, row in group.items():
            assert row["ms"] > 0 and row["statements"] > 0
            if name == "existing":
                continue
            filtered = key.endswith(("/many", "/missing"))
            index = "trial_owner_agent" if name == "owner_and_agent" and filtered else "trial_owner"
            assert any(f"USING INDEX {index} (" in text for text in row["plan"])
            assert not row["sort"]
            assert plans["indexes"][index]["live_bytes_added"] > 0


def test_a_failed_worker_reports_only_a_closed_location_and_class(clean: Path) -> None:
    from tests.support.bench_scale_limits import Guard, Limits

    # No database exists at this path. The worker must name the location
    # in the harness that failed, never its file name or the exception text.
    name = "synthetic-failure-must-stay-local"
    request = bench.ScaleRecipe("engine", 100_000, 41)
    guard = Guard(clean, Limits(rss_mib=1024, scratch_mib=256, reserve_mib=1, worker_seconds=90))
    with pytest.raises(bench.WorkerFailure) as failed:
        bench._child(
            request, "queue", str(clean / name / "absent.db"), clean / "job", {}, guard=guard
        )
    report = bench._failure("queue", {"measurements": {}}, guard, failed.value)
    assert report["failed"] == ["queue"] and report["reason"] == "worker-failed"
    assert set(report["diagnostic"]) == {"module", "line", "kind"}
    assert report["diagnostic"]["module"] == "bench_data_fixture"
    assert type(report["diagnostic"]["line"]) is int and report["diagnostic"]["line"] > 0
    assert name not in json.dumps(report) and str(clean) not in json.dumps(report)


@pytest.mark.parametrize(
    ("key", "replacement"),
    [
        ("module", "not-a-harness-file"),
        ("kind", "message"),
        ("line", True),
        ("line", 0),
        ("extra", 1),
    ],
)
def test_invalid_failure_details_never_escape(key: str, replacement: object) -> None:
    fields = {"module": "bench_data_http", "kind": "timeout", "line": 21}
    with pytest.raises(ValueError, match="diagnostic"):
        bench.WorkerFailure({**fields, key: replacement})
