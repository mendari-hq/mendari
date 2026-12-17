# SPDX-License-Identifier: Apache-2.0
"""A mounted synthetic control. One 200-event cut per store, only local SQLite."""

from __future__ import annotations

import base64
import copy
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.support import bench_data as bench
from tests.support import data_inventory
from tests.support.bench_scale_limits import Guard, Limits, Stopped
from tests.support.child_env import measured
from tests.support.timing import measured as under_coverage

LIMITS = Limits(rss_mib=1024, scratch_mib=256, reserve_mib=128, worker_seconds=120)
ARGS = [
    "--backend", "sqlite",
    "--events", "200",
    "--engine-seed", "41",
    "--registry-seed", "4101",
    *(s for k, v in asdict(LIMITS).items() for s in ("--" + k.replace("_", "-"), str(v))),
]  # fmt: skip


@pytest.fixture
def clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in list(os.environ):
        if name.startswith(bench.SETTINGS):
            monkeypatch.delenv(name)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


@pytest.fixture(scope="module")
def report(tmp_path_factory: pytest.TempPathFactory) -> bench.JSON:
    folder = tmp_path_factory.mktemp("mounted")
    # The report checks Git before and after the run. The default system path
    # can select a different Git (or a toolchain stub) from the one running CI.
    git = shutil.which("git")
    assert git is not None
    path = os.pathsep.join((str(Path(git).resolve().parent), os.defpath))
    run = subprocess.run(
        [sys.executable, "scripts/bench_mounted.py", *ARGS],
        cwd=bench.ROOT,
        env=measured({"TMPDIR": str(folder), "PATH": path}),
        capture_output=True,
        text=True,
        timeout=None if under_coverage() else 300,
    )
    assert run.returncode == 0, run.stderr + run.stdout
    assert len(run.stdout.encode()) <= bench.MAX_BYTES
    for marker in (str(folder), "postgresql://", "E7-SYNTHETIC", "ohk_", "ohr_", "PRIVATE KEY"):
        assert marker not in run.stdout + run.stderr
    assert not list(folder.iterdir())
    data: bench.JSON = json.loads(run.stdout)
    return data


def test_cross_backend_summary_requires_two_matching_complete_cuts(
    report: bench.JSON, tmp_path: Path
) -> None:
    from tests.support.mounted_pair import compare, read

    # Arithmetic control only. The runner, separately, must provide two genuine reports.
    sqlite = copy.deepcopy(report)
    sqlite["machine"]["dirty"] = False
    pg = copy.deepcopy(sqlite)
    pg["backend"] = "postgres"
    pg["image"] = json.loads((bench.ROOT / "tests/baselines/postgres.json").read_bytes())["image"]
    for stage in pg["measurements"].values():
        stage["backend"] = "postgres"
    good = compare(sqlite, pg)
    assert good["qualifying"] is False
    assert good["fixture_sha256"] == report["fixture"]["sha256"]
    assert good["observations"]["sqlite"]["engine"]["events"] == 200
    assert good["observations"]["postgres"]["registry"]["leaves"] == 202
    assert "checkpoint" not in good and "head" not in good
    for left, right in ((sqlite, sqlite), (pg, pg), (pg, sqlite)):
        with pytest.raises(ValueError):
            compare(left, right)
    for key, replacement in (("dirty", True), ("commit", "3" * 40)):
        with pytest.raises(ValueError):
            compare(sqlite, {**pg, "machine": {**pg["machine"], key: replacement}})
    with pytest.raises(ValueError):
        compare(sqlite, {**pg, "failed": ["verify"]})
    with pytest.raises(ValueError):
        compare(sqlite, {**pg, "measurements": {}})
    file = tmp_path / "record.json"
    for wrong in (b'{"recipe":1,"recipe":2}', b"[]", b"{}" + b" " * bench.MAX_BYTES):
        file.write_bytes(wrong)
        with pytest.raises(ValueError):
            read(file)
    file.write_bytes(bench.encoded(sqlite))
    assert read(file) == sqlite


def test_real_mounted_cut_is_reproducible_in_both_opening_orders(report: bench.JSON) -> None:
    from tests.support import bench_mounted as mounted
    from tests.support.bench_data_fixture import Scenario

    mounted.validate_report(report)
    assert report["format"] == "mendari-bench-mounted/1"
    assert report["qualifying"] is False and report["failed"] == []
    assert report["backend"] == "sqlite" and report["machine"]["workers"] == 1
    assert (
        report["machine"]["commit"]
        == subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=bench.ROOT, text=True).strip()
    )
    assert type(report["machine"]["dirty"]) is bool
    assert report["recipe"] == {"engine_seed": 41, "registry_seed": 4101, "events": 200}
    assert report["sources"] == mounted.sources()
    assert report["limits"] == asdict(LIMITS)
    assert report["observed"]["peak_scratch_bytes"] > 0
    fixture = report["fixture"]
    assert (fixture["tables"], fixture["columns"]) == (79, 592)
    assert fixture["shared"]["rows"] == {"rate_limits": 1}
    engine, registry = fixture["engine"], fixture["registry"]
    assert engine["rows"]["decisions"] == 100 and engine["expired"]["inputs"] == 20
    assert engine["rows"]["notes"] > 0 and engine["reviews"]["pending"] == 20
    assert registry["namespaces"] == 2 and registry["sites"] == 4
    assert registry["archives"] == 8 and registry["retained"] == 6
    assert engine["head"] != registry["head"] and engine["sha256"] != registry["sha256"]
    assert engine["rows_sha256"] != registry["rows_sha256"]
    assert len({key for p in bench.PROFILES for key in fixture[p]["signers"].values()}) == 6
    for profile, seed, anchor, leaves in (
        ("engine", 41, "audit_events", "log_leaves"),
        ("registry", 4101, "hub_events", "hub_log_leaves"),
    ):
        store = fixture[profile]
        assert set(store["rows"]) == set(data_inventory.expected((profile,))) - {"rate_limits"}
        assert store["events"] == store["rows"][anchor] == sum(store["by_event"].values()) == 200
        assert store["leaves"] == store["rows"][leaves] == 202
        assert (
            store["seed"] == seed
            and store["checkpoint"]["key_id"] == store["signers"]["checkpoint"]
        )
        scenario = Scenario(bench.Recipe(profile, 200, seed))
        for name in ("log", "log-next", "registry", "checkpoint", "hash", "sealed"):
            assert base64.b64encode(scenario.key(name)) not in bench.encoded(report)

    jobs = report["measurements"]
    assert set(jobs) == {"seed", "rebuild", "reverse", "reverse_rebuild", "verify"}
    for name, job in jobs.items():
        order = ["engine", "registry"]
        assert job["order"] == (order[::-1] if name.startswith("reverse") else order)
        assert job["peak_rss_bytes"] > 0 and job["wall_ms"] >= job["elapsed_ms"] > 0
        assert job["storage"]["database_bytes"] > 0
        assert job["source_sha256"] == bench.digest(bench.encoded(report["sources"]))
        assert job["backend"] == "sqlite"
        assert job["fixture_sha256"] == fixture["sha256"]
        assert job["shared_sha256"] == fixture["shared"]["sha256"]
        for profile in bench.PROFILES:
            checked = job[profile]
            assert checked["starting_events"] == checked["verified_events"] == 200
            assert checked["starting_head"] == fixture[profile]["head"]
            assert checked["sha256"] == fixture[profile]["sha256"]
            assert checked["signed_leaves"] == 202 and checked["order_findings"] == 0
        assert job["engine"]["notes"] == {
            "checked": engine["rows"]["notes"],
            "erased": 0,
            "unchecked": 0,
        }


def test_missing_or_mixed_evidence_never_passes(report: bench.JSON) -> None:
    from tests.support import bench_mounted as mounted

    for path, value in (
        ("qualifying", True),
        ("machine.workers", True),
        ("machine.commit", "short"),
        ("machine.dirty", 1),
        ("recipe.engine_seed", None),
        ("recipe.registry_seed", None),
        ("measurements.reverse_rebuild", None),
        ("measurements.reverse.order", ["engine", "registry"]),
        ("measurements.seed.backend", "postgres"),
        ("measurements.rebuild.source_sha256", "0" * 64),
        ("measurements.verify.registry.verified_events", 400),
        ("measurements.verify.engine.starting_events", 202),
        ("measurements.rebuild.engine.starting_head", report["fixture"]["registry"]["head"]),
        ("measurements.seed.registry.signed_leaves", 200),
        ("measurements.reverse.registry.sha256", "0" * 64),
        ("measurements.reverse.shared_sha256", "0" * 64),
        ("measurements.verify.engine.notes.unchecked", 1),
        ("measurements.verify.engine.order_findings", False),
        ("measurements.seed.peak_rss_bytes", 0),
        ("measurements.verify.wall_ms", float("inf")),
        ("measurements.verify.registry.validation_ms", True),
        ("measurements.rebuild.engine.verified_events", 200.0),
        ("fixture.shared.rows.rate_limits", 0),
        ("fixture.engine.rows_sha256", "a" * 64),
        ("fixture.registry.rows.hub_events", 201),
        ("fixture.registry.signers.log", report["fixture"]["engine"]["signers"]["log"]),
        ("recipe.registry_seed", 42),
        ("sources.mounted_sha256", "0" * 64),
        ("observed.peak_scratch_bytes", 0),
        ("observed.peak_scratch_bytes", True),
    ):
        broken = copy.deepcopy(report)
        keys = path.split(".")
        data = broken
        for key in keys[:-1]:
            data = data[key]
        assert keys[-1] in data
        if value is None:
            del data[keys[-1]]
        else:
            data[keys[-1]] = value
        with pytest.raises(ValueError):
            mounted.validate_report(broken)


@pytest.mark.parametrize(("profile", "seed"), [("engine", 41), ("registry", 4101)])
def test_private_image_matches_an_independent_standalone_writer(
    clean: Path, report: bench.JSON, profile: str, seed: int
) -> None:
    """A mounted rebuild alone cannot detect the same accidental coupling in every arm."""
    from tests.support.bench_data_fixture import _row_digest

    guard = Guard(clean, LIMITS)
    guard.preflight()
    with bench._databases(clean, "sqlite", guard) as targets:
        target = targets("seed")
        reference = bench._child(
            bench.Recipe(profile, 200, seed), "seed", target, clean / "seed", {}, guard=guard
        )["fixture"]
        mounted = report["fixture"][profile]
        assert reference["rows"].pop("rate_limits") == 0
        for field, value in reference.items():
            if field not in ("sha256", "rows_sha256"):
                assert mounted[field] == value, field
        # At 200 rows the simple in-memory reference can independently check the
        # bounded sort and exact table projection, including binary and empty rows.
        hashes = {}
        with closing(sqlite3.connect(Path(target).as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            for table in reference["rows"]:
                rows = db.execute(f'SELECT * FROM "{table}"')
                hashes[table] = bench.digest(
                    bench.encoded(sorted(_row_digest(dict(r)) for r in rows))
                )
        assert mounted["rows_sha256"] == bench.digest(bench.encoded(hashes))


def test_only_disposable_copies_escape_and_a_failed_consumer_is_cleaned(
    clean: Path, request: pytest.FixtureRequest
) -> None:
    from mendari import settings
    from mendari.core.phi import phi_policy
    from mendari.hub import yank
    from tests.support import bench_mounted as mounted
    from tests.support.bench_data_http import _ExpectedQueue

    sentinel = clean / "seed.db"
    sentinel.write_bytes(b"untouched")
    layout = request.config.pluginmanager.get_plugin("layout-hook")
    with mounted.prepare(mounted.Recipe(200), "sqlite", limits=LIMITS, layout=layout) as trial:
        with pytest.raises(RuntimeError, match="worker stopped"), trial.copy() as first:
            path = Path(first.target)
            assert path.is_file() and path.name != "seed.db" and first.queue.is_file()
            assert str(path) not in repr(first)
            assert _ExpectedQueue(first.queue, first.fixture["engine"]).total == 20
            assert first.engine.recipe == bench.Recipe("engine", 200, 41)
            assert first.registry.recipe == bench.Recipe("registry", 200, 4101)
            assert first.engine.now.isoformat() == first.fixture["engine"]["cut_utc"]
            assert first.registry.now.isoformat() == first.fixture["registry"]["cut_utc"]
            with patch.dict(os.environ, first.settings()):
                assert phi_policy() == first.engine.phi
                assert settings.log_settings().key == first.engine.key("log-next")
                assert settings.registry_log_settings().key == first.registry.key("log-next")
                assert settings.registry_log_settings().next_key is None
                signer = yank.registry_key()
                assert (
                    signer and signer.public_key() == first.registry.signer("registry").public_key()
                )
            with closing(sqlite3.connect(path)) as db:
                assert db.execute(
                    "SELECT (SELECT count(*) FROM audit_events), (SELECT count(*) FROM hub_events)"
                ).fetchone() == (200, 200)
                db.execute("DELETE FROM hub_events")
                db.execute("DELETE FROM rate_limits")
                db.commit()
            first.queue.unlink()
            first.fixture["engine"].clear()
            with pytest.raises(RuntimeError), trial.copy():
                pytest.fail("nested clone")
            raise RuntimeError("worker stopped")
        assert not path.exists() and not first.folder.exists()
        with trial.copy() as second:
            assert second.queue.is_file() and second.fixture["engine"]["events"] == 200
            with closing(sqlite3.connect(second.target)) as db:
                assert db.execute("SELECT count(*) FROM hub_events").fetchone() == (200,)
                assert db.execute("SELECT count(*) FROM rate_limits").fetchone() == (1,)
        assert not Path(second.target).exists() and not second.folder.exists()
    with pytest.raises(RuntimeError), trial.copy():
        pytest.fail("expired trial")
    assert list(clean.iterdir()) == [sentinel] and sentinel.read_bytes() == b"untouched"


def test_refuse_targets_inheritance_and_bad_recipes_before_provision(
    clean: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.support import bench_mounted as mounted

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("provisioned a database")

    monkeypatch.setattr(bench, "_databases", unexpected)
    for events, a, b in (
        (199, 41, 4101),
        (201, 41, 4101),
        (200, 41, 41),
        (200, -1, 0),
        (200, True, 1),
        (200, 41, 2**32),
    ):
        with pytest.raises(ValueError):
            mounted.Recipe(events, a, b)
    for option in ("--target", "--source", "--url", "--database-url", "--scratch", "--db"):
        with pytest.raises(SystemExit) as stop:
            mounted.main([*ARGS, option, "DO-NOT-REPEAT"])
        assert stop.value.code == 2
    for name in (
        "MENDARI_TEST_DATABASE_URL",
        "PGSERVICE",
        "DATABASE_URL",
        "OPENAI_API_KEY",
        "MENDARI_PHI_KEY",
        "DOCKER_HOST",
    ):
        monkeypatch.setenv(name, "DO-NOT-REPEAT")
        with pytest.raises(SystemExit) as stop:
            mounted.main(ARGS)
        assert stop.value.code == 2
        with (
            pytest.raises(ValueError),
            mounted.prepare(mounted.Recipe(200), "sqlite", limits=LIMITS),
        ):
            pytest.fail("inherited settings")
        monkeypatch.delenv(name)
    output = capsys.readouterr()
    assert not output.out and "DO-NOT-REPEAT" not in output.err and not list(clean.iterdir())


def test_refuse_bad_copies_before_use_and_reclaim_each_failed_worker(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support import bench_mounted as mounted

    original = Guard.run
    changed: list[Path] = []

    def damage(
        self: Guard, args: Sequence[str], *, cwd: Path, env: dict[str, str], request: bytes
    ) -> bytes:
        target = Path(json.loads(request)["target"])
        assert target.name == "verify.db"
        changed.append(target)
        with closing(sqlite3.connect(target)) as db:
            db.execute(sql)
            db.commit()
        return original(self, args, cwd=cwd, env=env, request=request)

    with mounted.prepare(mounted.Recipe(200), "sqlite", limits=LIMITS) as trial:
        monkeypatch.setattr(Guard, "run", damage)
        for sql in (
            "UPDATE audit_events SET payload = '{}' WHERE seq = 1",
            "UPDATE hub_events SET payload = '{}' WHERE seq = 1",
            "DELETE FROM hub_archives",
            "UPDATE rate_limits SET tat = tat + 1",
            "UPDATE idempotency_keys SET expires_at = 0",
            "DELETE FROM hub_log_heads",
        ):
            with pytest.raises((Stopped, ValueError)), trial.copy():
                pytest.fail("uncorroborated starting copy")
            assert not changed[-1].exists(), sql
        assert len(changed) == 6
    assert not list(clean.iterdir())


def test_changing_just_the_registry_stream_stops_before_handoff(
    clean: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    from tests.support import bench_mounted as mounted

    original = Guard.run
    fixtures: list[bench.JSON] = []

    def different_seed(
        self: Guard, args: Sequence[str], *, cwd: Path, env: dict[str, str], request: bytes
    ) -> bytes:
        inputs = json.loads(request)
        if fixtures:
            inputs["recipe"]["registry_seed"] += 1
        result = original(self, args, cwd=cwd, env=env, request=bench.encoded(inputs))
        fixtures.append(json.loads(result)["fixture"])
        return result

    monkeypatch.setattr(Guard, "run", different_seed)
    layout = request.config.pluginmanager.get_plugin("layout-hook")
    result = mounted.run(mounted.Recipe(200), "sqlite", limits=LIMITS, layout=layout)
    assert result["completed"] == ["seed"] and result["failed"] == ["rebuild"]
    assert result["reason"] == "non-reproducible-fixture" and "fixture" not in result
    first, second = fixtures
    assert first["engine"] == second["engine"] and first["shared"] == second["shared"]
    for field in ("head", "signers", "sha256", "rows_sha256"):
        assert first["registry"][field] != second["registry"][field]
    assert not list(clean.iterdir())


def test_worker_failure_is_bounded_and_cleans_only_its_own_files(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support import bench_mounted as mounted

    sentinel = clean / "verify.db"
    sentinel.write_bytes(b"keep")

    def fail(
        self: Guard, args: list[str], *, cwd: Path, env: dict[str, str], request: bytes
    ) -> bytes:
        assert cwd == bench.ROOT
        assert not any(k.startswith(bench.SETTINGS) for k in env)
        target = Path(json.loads(request)["target"])
        assert target.parent == self.root and target.exists()
        assert str(target) not in str(args)
        assert Path(env["TMPDIR"]).is_relative_to(self.root)
        raise RuntimeError("DO-NOT-REPEAT")

    monkeypatch.setattr(Guard, "run", fail)
    result = mounted.run(mounted.Recipe(200), "sqlite", limits=LIMITS)
    assert result["failed"] == ["seed"] and result["qualifying"] is False
    assert b"DO-NOT-REPEAT" not in bench.encoded(result)
    assert list(clean.iterdir()) == [sentinel] and sentinel.read_bytes() == b"keep"


def test_expired_worker_is_reaped_before_its_files_are_released(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support import bench_mounted as mounted

    worker = "import time; time.sleep(30)"
    original = subprocess.Popen
    started: list[subprocess.Popen[bytes]] = []

    def observe(args: Sequence[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        process = original(args, **kwargs)
        if args[-1] == worker:
            assert kwargs["start_new_session"] is True
            started.append(process)
        return process

    monkeypatch.setattr(mounted, "WORKER", worker)
    monkeypatch.setattr(subprocess, "Popen", observe)
    limits = Limits(1024, 256, 128, 1)
    result = mounted.run(mounted.Recipe(200), "sqlite", limits=limits)
    assert result["failed"] == ["seed"] and result["reason"] == "worker-timeout"
    assert len(started) == 1 and started[0].returncode is not None
    assert not list(clean.iterdir())


def test_guard_and_source_change_stop_before_handoff(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support import bench_mounted as mounted

    with monkeypatch.context() as patch:

        def full(guard: Guard) -> None:
            raise Stopped("disk-reserve")

        patch.setattr(Guard, "preflight", full)
        failed = mounted.run(mounted.Recipe(200), "sqlite", limits=LIMITS)
        assert failed["failed"] == ["preflight"] and failed["reason"] == "disk-reserve"
    actual = mounted.sources()
    first = True

    def drift() -> bench.JSON:
        nonlocal first
        if first:
            first = False
            return actual
        return {**actual, "mounted_sha256": "0" * 64}

    monkeypatch.setattr(mounted, "sources", drift)
    failed = mounted.run(mounted.Recipe(200), "sqlite", limits=LIMITS)
    assert failed["failed"] and failed["reason"] == "sources-changed"
    assert not list(clean.iterdir())
