# SPDX-License-Identifier: Apache-2.0
"""Development harness. Two small real runs, never a configured database or a scale job."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from tests.support import bench_data as bench
from tests.support.child_env import measured
from tests.support.timing import measured as under_coverage

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "bench_data.py"


def cli(tmp_path: Path, *args: str, **settings: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        env=measured({"TMPDIR": str(tmp_path), **settings}),
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=None if under_coverage() else 600,  # a stop, not a bound on what it measures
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


def test_peak_residency_units_and_nearest_ranks(monkeypatch: pytest.MonkeyPatch) -> None:
    assert bench.rss_bytes(1234, "darwin") == 1234
    assert bench.rss_bytes(1234, "linux") == 1234 * 1024
    with pytest.raises(ValueError):
        bench.rss_bytes(0, "darwin")
    with pytest.raises(ValueError):
        bench.rss_bytes(100, "unknown")
    status = "Name:\tpython\nVmHWM:\t   12345 kB\nVmRSS:\t   10000 kB\n"
    assert bench._linux_peak_kib(status) == 12345
    for malformed in ("Name:\tpython\n", "VmHWM:\t12345 MB\n", "VmHWM:\t12345\n"):
        with pytest.raises(ValueError):
            bench._linux_peak_kib(malformed)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "read_text", lambda self: "VmHWM:\t   2048 kB\n")
    assert bench.peak_bytes() == 2048 * 1024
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
    data: dict[str, Any] = json.loads(result.stdout)
    assert data["recipe"]["profile"] == request.param
    return data


def test_count_commits_rebuild_and_check_each_independent_copy(report: dict[str, Any]) -> None:
    assert report["format"] == "mendari-bench-data/1"
    assert report["failed"] == []
    assert len(report["engine_sha256"]) == len(report["harness_sha256"]) == 64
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
    assert jobs["seed"]["storage"]["database_bytes"] > 0
    assert jobs["verify"]["verified_events"] == 200
    assert jobs["purge"]["verified_events"] >= 200
    if report["recipe"]["profile"] == "engine":
        assert fixture["by_event"]["decision.created"] == 100
        assert fixture["outcomes"].keys() == {"AUTO", "BLOCK", "ABSTAIN", "HUMAN_REVIEW"}
        assert fixture["reviews"] == {"pending": 20, "resolved": 20, "not_required": 60}
        assert fixture["linked"] == 10
        assert fixture["rotated"]["inputs"] == 100
        assert fixture["rotated"]["datasets"] == 1
        assert jobs["purge"]["remaining_copies"] == fixture["expired_copies"] == 2
        assert jobs["resume"]["remaining_copies"] == fixture["expired_copies"]
        assert jobs["purge"]["application_readable"] == jobs["resume"]["application_readable"] == 0
        assert jobs["purge"]["removed_parts"] == 6
        assert jobs["purge"]["batches"]["inputs"][0]["rows"] == 20
        assert jobs["resume"]["interrupted_after_inputs"] == 20
        assert jobs["resume"]["remaining_inputs"] == jobs["purge"]["remaining_inputs"]
        assert jobs["resume"]["removed"] == jobs["purge"]["removed"]
        assert jobs["queue"]["verified_events"] == 200 + jobs["queue"]["audited_reads"]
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
        assert jobs["benchmark"]["replies"] == jobs["benchmark"]["offered"]
        grid = jobs["benchmark"]["grid"]
        assert report["paths"] == ["direct"]
        assert set(grid) == {f"direct/0ms/{p}p/{c}c" for p in (1, 2) for c in (1, 8)}
        made = sum(cell["warmup"] + cell["created"] for cell in grid.values())
        assert jobs["benchmark"]["verified_events"] == 202 + 2 * (
            jobs["benchmark"]["created"] + jobs["benchmark"]["warmup"] + made
        )
        for name in ("queue", "benchmark"):
            for cell in jobs[name]["cells"].values():
                assert cell["samples"] == len(cell["values_ms"])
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
    forged = copy.deepcopy(report)
    forged["fixture"]["rows_sha256"] = "0" * 64
    with pytest.raises(ValueError):
        bench.validate_report(forged)
    if report["recipe"]["profile"] == "engine":
        for job, cell in (("queue", "empty/viewer/all"), ("benchmark", "linked")):
            bad = copy.deepcopy(report)
            bad["measurements"][job]["cells"][cell]["samples"] = 0
            with pytest.raises(ValueError):
                bench.validate_report(bad)
        missing = copy.deepcopy(report)
        del missing["measurements"]["queue"]["cells"]["small/reviewer/missing"]
        with pytest.raises(ValueError):
            bench.validate_report(missing)
        incorrect = copy.deepcopy(report)
        incorrect["measurements"]["benchmark"]["cells"]["heavy"]["values_ms"][0] = -1
        with pytest.raises(ValueError):
            bench.validate_report(incorrect)
        for field, value in (
            ("values_ms", []),
            ("samples", 7),
            ("offered", 7),
            ("completed", 7),
            ("refused", 1),
            ("created", 9),
            ("callers", 1),
            ("warmup", 0),
            ("p95_ms", 0.001),
            ("postgres", {}),
            ("metered", 0),
            ("observed_path", "direct"),  # a file has no path to observe
        ):
            bad = copy.deepcopy(report)
            bad["measurements"]["benchmark"]["grid"]["direct/0ms/2p/8c"][field] = value
            with pytest.raises(ValueError):
                bench.validate_report(bad)
        wrong = copy.deepcopy(report)
        wrong["measurements"]["purge"]["remaining_inputs"] += 1
        with pytest.raises(ValueError):
            bench.validate_report(wrong)


def test_a_report_without_a_build_digest_or_a_grid_cell_is_not_complete(
    report: dict[str, Any],
) -> None:
    for key in bench.DIGESTS:
        for value in (None, "", "0" * 63):
            with pytest.raises(ValueError):
                bench.validate_report({**report, key: value})
        with pytest.raises(ValueError):
            bench.validate_report({k: v for k, v in report.items() if k != key})
    if report["recipe"]["profile"] != "engine":
        return
    for label in report["measurements"]["benchmark"]["grid"]:
        bad = copy.deepcopy(report)
        bad["measurements"]["benchmark"]["grid"]["extra"] = bad["measurements"]["benchmark"][
            "grid"
        ].pop(label)
        with pytest.raises(ValueError, match="grid cell"):
            bench.validate_report(bad)
    for paths in ([], ["pooled"], ["direct", "pooled"]):  # a path claimed and not run
        with pytest.raises(ValueError):
            bench.validate_report({**report, "paths": paths})


def test_early_introduction_is_still_counted_when_the_last_turn_only_signs() -> None:
    from mendari.core.log.integrator import Turn
    from tests.support.bench_data_fixture import drain

    class Signer:
        def __init__(self, first: Turn) -> None:
            self.turns = iter((first, Turn(leaves=2, signed=True)))

        def turn(self, *, introduce: bool) -> Turn:
            return next(self.turns)

    assert drain(Signer(Turn(more=True, introduced=True, signed=True)), rotate=True) == 2
    with pytest.raises(ValueError, match="introduction"):
        drain(Signer(Turn(more=True, signed=True)), rotate=True)
    with pytest.raises(ValueError, match="turn"):
        drain(Signer(Turn(alert="log.untrusted")), rotate=True)


def test_recipe_allocates_all_owners_and_sizes_at_the_development_cut() -> None:
    from collections import Counter

    from tests.support.bench_data_engine import EMPTY, HOT, SECOND, message, owner

    orgs = Counter(owner(g, i) for g in range(500) for i in range(10))
    assert set(orgs) == {f"e7-{n:02d}" for n in range(63)}
    assert (orgs[HOT], orgs[SECOND], orgs["e7-62"], orgs[EMPTY]) == (4000, 500, 2, 0)
    assert all(owner(g, 0) == owner(g, 1) for g in range(500))
    for n, size in ((1, 1024), (19, 1024), (20, 8192), (1000, 65536), (1001, 1024)):
        assert len(bench.encoded(message(n, "auto", False))) == size


def test_a_fault_in_a_child_cleans_only_its_own_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in list(os.environ):
        if name.startswith(bench.SETTINGS):
            monkeypatch.delenv(name)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    existing = tmp_path / "seed.db"
    existing.write_bytes(b"untouched")

    def failed(recipe: Any, job: str, target: str, folder: Path, fixture: Any) -> None:
        assert job == "seed" and Path(target) != existing and Path(target).is_file()
        raise RuntimeError("DO-NOT-REPEAT")

    monkeypatch.setattr(bench, "_child", failed)
    with pytest.raises(RuntimeError, match=r"^seed$"):
        bench.run(bench.Recipe("engine", 200, 41), "sqlite")
    assert list(tmp_path.iterdir()) == [existing]
    assert existing.read_bytes() == b"untouched"


def test_tail_keeps_a_late_returning_stream_across_page_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A returning organization can be absent from the entire first page after a checkpoint."""
    from mendari import AuditStore
    from mendari.core.log import tiles
    from mendari.core.log.integrator import Integrator
    from tests.support.bench_data_fixture import Scenario, _checked

    scenario = Scenario(bench.Recipe("engine", 200, 41))
    with AuditStore(tmp_path / "late-stream.db") as store:
        for n, org in enumerate(("first", "second", "first")):
            store.hold_automation(
                org=org, agent_id=None, agent_digest=None, reason="test", set_by="operator"
            )
            if n == 0:
                checkpoint = store.record_checkpoint(signer=scenario.signer("checkpoint"))
        assert Integrator(store, scenario.key("log")).turn().signed
        fixture = {"checkpoint": checkpoint["signed"], "checkpoint_events": 1}
        assert _checked(store, scenario, fixture, tail=True)["verified_events"] == 2
        monkeypatch.setattr(tiles, "PAGE", 1)
        assert _checked(store, scenario, fixture)["verified_events"] == 3
        tail = _checked(store, scenario, fixture, tail=True)
        assert tail["ok"] and tail["verified_events"] == 2 and "failure" not in tail


def test_only_engine_exports_use_the_optional_verifier(tmp_path: Path) -> None:
    result = cli(tmp_path, "--profile", "registry", "--typescript", "--events", "200")
    assert result.returncode == 2 and not list(tmp_path.iterdir())


def test_typescript_build_is_offline_and_uses_a_private_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda name: str(tmp_path / name))

    def command(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        assert kw["cwd"] == tmp_path / "build"
        assert kw["env"]["HOME"] == str(tmp_path / "build")
        assert "MENDARI_AGENT_TOKEN" not in kw["env"]
        return subprocess.CompletedProcess(args, 0, "v24.0.0\n", "")

    monkeypatch.setenv("MENDARI_AGENT_TOKEN", "unset-in-child")
    monkeypatch.setattr(subprocess, "run", command)
    result = bench.build_typescript(tmp_path / "build")
    assert result["node"] == "v24.0.0"
    install = next(args for args in calls if "ci" in args)
    assert "--offline" in install and "--ignore-scripts" in install
    assert (tmp_path / "build/src/cli.ts").is_file()


def test_a_wrong_or_misdirected_queue_page_is_refused() -> None:
    from tests.support.bench_data_http import _check_page

    expected = {
        "id": "a",
        "org": "owner",
        "priority": "urgent",
        "agent": "owner/agent",
        "up": 1,
        "followers": 1,
        "actions": [],
        "outputs": [],
        "input": "miss",
    }
    item = {
        "id": "a",
        "org": "owner",
        "priority": "urgent",
        "agent_id": "owner/agent",
        "feedback_up": 1,
        "feedback_down": 0,
        "followed_by": 1,
        "record": {"input": None},
    }
    _check_page([item], [expected], False)
    for change in (
        {"org": "other"},
        {"id": "b"},
        {"feedback_up": 0},
        {"followed_by": 2},
        {"record": {"input": {"body": "private"}}},
        {"input_read": True},
    ):
        with pytest.raises(ValueError):
            _check_page([{**item, **change}], [expected], False)
    with pytest.raises(ValueError):
        _check_page([], [expected], False)


def test_postgres_stops_only_its_own_container_on_a_port_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = "2" * 64
    ran: list[list[str]] = []

    def command(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        ran.append(argv)
        assert "MENDARI_DATABASE_URL" not in kwargs["env"]
        assert kwargs["env"]["POSTGRES_PASSWORD"] not in argv
        if "context" in argv:
            output = "unix:///test/docker.sock"
        elif "run" in argv:
            assert "--pull=never" in argv and "--rm" in argv and "127.0.0.1::5432" in argv
            assert (
                argv[-1]
                == json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())["image"]
            )
            output = identity
        elif "inspect" in argv:
            output = json.dumps({"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "56432"}]})
        elif "ps" in argv:
            output = "different 127.0.0.1:56432->5432/tcp"
        else:
            assert "stop" in argv and argv[-1] == identity
            output = ""
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(subprocess, "run", command)
    with pytest.raises(ValueError, match="ambiguous"), bench._postgres():
        pytest.fail("another container's port was accepted")
    assert "stop" in ran[-1] and len(ran) == 5


def test_no_nonlocal_socket_or_dns_lookup_in_a_measurement() -> None:
    for event, args in (
        ("socket.connect", (None, ("198.51.100.1", 443))),
        ("socket.sendto", (None, ("192.0.2.1", 443))),
        ("socket.getaddrinfo", ("service.invalid", 443)),
    ):
        with pytest.raises(PermissionError):
            bench.local_only(event, args)
    bench.local_only("socket.connect", (None, ("127.0.0.1", 3000)))


def test_existing_private_path_is_never_reopened_for_seeding(tmp_path: Path) -> None:
    with bench._databases(tmp_path, "sqlite") as create:
        path = Path(create("seed"))
        path.write_bytes(b"unchanged")
        with pytest.raises(FileExistsError):
            create("seed")
        assert path.read_bytes() == b"unchanged"


def test_full_checks_account_for_every_note_even_after_an_interruption(
    report: dict[str, Any],
) -> None:
    if report["recipe"]["profile"] != "engine":
        return
    jobs = report["measurements"]
    assert report["fixture"]["rows"]["notes"] == 60
    for name in ("seed", "rebuild", "verify", "queue", "benchmark", "purge", "resume"):
        erased = 12 if name in ("purge", "resume") else 0
        added = jobs[name]["created"] + jobs[name]["warmup"] if name == "benchmark" else 0
        added += bench.grid_decisions(jobs[name])
        assert jobs[name]["notes"] == {
            "checked": 60 + added - erased,
            "erased": erased,
            "unchecked": 0,
        }
        assert jobs[name]["verified_events"] >= 200
        for field in ("checked", "erased", "unchecked", None):
            bad = copy.deepcopy(report)
            job = bad["measurements"][name]
            if field is None:
                del job["notes"]
            else:
                job["notes"][field] += 1
            with pytest.raises(ValueError):
                bench.validate_report(bad)
    assert "notes" not in jobs["tail"]


def test_measurements_cannot_omit_or_contradict_the_cold_work(report: dict[str, Any]) -> None:
    for stage, field in (
        ("seed", "validation_ms"),
        ("rebuild", "write_ms"),
        ("verify", "prepare_database_ms"),
        ("purge", "verify_ms"),
    ):
        broken = copy.deepcopy(report)
        del broken["measurements"][stage][field]
        with pytest.raises(ValueError):
            bench.validate_report(broken)
    failed = copy.deepcopy(report)
    failed["measurements"]["purge"]["ok"] = False
    with pytest.raises(ValueError):
        bench.validate_report(failed)
    if report["recipe"]["profile"] == "engine":
        for stage in ("purge", "resume", "queue", "benchmark"):
            wrong = copy.deepcopy(report)
            wrong["measurements"][stage]["leaves"] -= 1
            with pytest.raises(ValueError):
                bench.validate_report(wrong)


def test_engineering_report_requires_both_verifiers_bounds_and_compact_recovery(
    report: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.bench_data_engine import Batches

    if report["recipe"]["profile"] != "engine":
        return
    # Exercise the reader on development observations and a synthetic second-verifier
    # response. Never require Node or start a large trial in the Python test suite.
    monkeypatch.setattr(bench.ScaleRecipe, "sizes", (200,))
    sample = copy.deepcopy(report)
    sample.update(
        format=bench.SCALE_FORMAT,
        scope="engineering",
        recipe_version="e7-engineering/1",
        limits={"rss_mib": 8192, "scratch_mib": 10, "reserve_mib": 1, "worker_seconds": 7200},
        observed={
            "minimum_free_bytes": 20 * 1024**2,
            "sampled_group_rss_bytes": 1,
            "peak_scratch_bytes": 2 * 1024**2,
        },
        typescript={"node": "v24.0.0", "build_ms": 1.0, "lock_sha256": "1" * 64},
    )
    jobs = sample["measurements"]
    jobs["export"]["typescript"] = {"verified_leaves": 202, "elapsed_ms": 1.0, "peak_rss_bytes": 1}
    for stage in ("purge", "resume"):
        for kind, rows in jobs[stage]["batches"].items():
            series = Batches(jobs[stage]["removed"][kind], compact=True)
            for row in rows:
                series.add(row["rows"], row["elapsed_ms"])
            jobs[stage]["batches"][kind] = series.result()
    bench.validate_report(sample)
    for path in (
        ("limits", "rss_mib"),
        ("observed", "peak_scratch_bytes"),
        ("typescript", "build_ms"),
        ("measurements", "export", "typescript"),
        ("measurements", "resume", "batches", "inputs", "middle"),
        ("measurements", "purge", "batches", "notes", "rows"),
        ("measurements", "benchmark", "grid"),
        ("measurements", "benchmark", "grid", "direct/0ms/1p/8c"),
        ("measurements", "benchmark", "grid", "direct/0ms/1p/8c", "values_ms"),
        ("harness_sha256",),
        ("paths",),
    ):
        bad = copy.deepcopy(sample)
        node = bad
        for key in path[:-1]:
            node = node[key]
        del node[path[-1]]
        with pytest.raises(ValueError):
            bench.validate_report(bad)
    # A report from before the grid says nothing of it, and cannot be made from one with it.
    before = copy.deepcopy(sample)
    before["format"] = bench.SCALE_BEFORE_GRID
    with pytest.raises(ValueError):
        bench.validate_report(before)
    for name in ("rss_mib", "scratch_mib"):
        over = copy.deepcopy(sample)
        over["limits"][name] = 1
        with pytest.raises(ValueError):
            bench.validate_report(over)
