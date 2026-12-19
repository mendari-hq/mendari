# SPDX-License-Identifier: Apache-2.0
"""The runner of a qualifying scale run: stopped, started again, refused and judged. Each stage's
own work is a stand-in here, which counts how often it was asked for. The rehearsal profile runs
the real ones (notes/plans/e7-qualifying-run.md)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.support import bench_data as bench
from tests.support import bench_scale_run as scale
from tests.support.bench_scale_judge import STOP, Stage, stages
from tests.support.bench_scale_limits import MIB, Guard, Limits, Stopped
from tests.support.bench_scale_profile import Profile
from tests.support.bench_scale_run import Runner, Work, check, main
from tests.support.bench_scale_store import Files
from tests.support.child_env import measured
from tests.test_scale_judge import passing

PROFILES = bench.ROOT / "tests/baselines/scale-profiles"
QUALIFYING, REHEARSAL = PROFILES / "qualifying.json", PROFILES / "rehearsal.json"


def ticking(monkeypatch: pytest.MonkeyPatch, seconds: int) -> None:
    """The runner's clock: each stage takes this long."""
    ticks = count(1, seconds)
    monkeypatch.setattr(
        scale, "time", SimpleNamespace(monotonic=lambda: float(next(ticks)), sleep=time.sleep)
    )


@pytest.fixture
def profile(monkeypatch: pytest.MonkeyPatch) -> Profile:
    """The rehearsal. The disk is another test's business, and nothing here starts Docker."""
    monkeypatch.setattr(Guard, "check", lambda self, **_: None)
    monkeypatch.setattr(scale, "sources", lambda: {"engine_sha256": "1"})
    ticking(monkeypatch, 1)
    return Profile.read(REHEARSAL.read_bytes())


class Trial(Runner):
    """Every stage answers what a good one would, or what `does` says of it."""

    def __init__(self, profile: Profile, folder: Path, **asked: Any) -> None:
        super().__init__(profile, REHEARSAL, Work(folder), **asked)
        self.asked: Counter[str] = Counter()
        self.does: dict[str, BaseException] = {}
        self.good = passing(profile)

    def _work(self, stage: Stage, guard: Guard) -> dict[str, Any]:
        self.asked[stage.name] += 1
        guard.peak_scratch = MIB
        if stage.name in self.does:
            raise self.does[stage.name]
        if stage.name == STOP:
            return self._stop_rule()
        result: dict[str, Any] = self.good[stage.name]["result"]
        return result


def names(profile: Profile) -> list[str]:
    return [stage.name for stage in stages(profile)]


def test_a_run_goes_through_every_stage_once_and_a_second_start_does_nothing(
    profile: Profile, tmp_path: Path
) -> None:
    first = Trial(profile, tmp_path / "run")
    assert first.run() == "done"
    assert list(first.asked) == names(profile) and set(first.asked.values()) == {1}
    again = Trial(profile, tmp_path / "run")
    assert again.run() == "done" and not again.asked
    report = check(tmp_path / "run")
    assert report["qualifying"] is False
    assert report["not_qualifying_because"][0] == "a rehearsal never qualifies"
    assert report["profile_sha256"] == bench.digest(REHEARSAL.read_bytes())


def test_a_stop_keeps_what_is_done_and_does_the_cut_stage_again(
    profile: Profile, tmp_path: Path
) -> None:
    cut = "first/sqlite/engine-41/verify"
    stopped = Trial(profile, tmp_path / "run")
    stopped.does[cut] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        stopped.run()
    record = json.loads(stopped.work.record_path(cut).read_bytes())
    assert record["state"] == "started"  # neither done nor failed
    kept = {p.name: p.read_bytes() for p in (tmp_path / "run/stages").iterdir()}
    resumed = Trial(profile, tmp_path / "run")
    assert resumed.run() == "done"
    listed = names(profile)
    assert list(resumed.asked) == listed[listed.index(cut) :]
    for name in listed[: listed.index(cut)]:
        path = resumed.work.record_path(name)
        assert path.read_bytes() == kept[path.name]
    record = json.loads(resumed.work.record_path(cut).read_bytes())
    assert record["state"] == "done" and [a["state"] for a in record["attempts"]] == ["started"]


def test_a_failed_stage_stays_failed_until_it_is_asked_for_again(
    profile: Profile, tmp_path: Path
) -> None:
    broken = "pilot/sqlite/engine-41/queue"
    first = Trial(profile, tmp_path / "run")
    first.does[broken] = Stopped("worker-timeout")
    # What does not rest on it goes on, and the last size is refused without its measurement.
    assert first.run() == "stopped"
    assert first.asked["pilot/sqlite/engine-41/benchmark"] == 1
    assert not any(name.startswith("last/") for name in first.asked)
    report = json.loads((tmp_path / "run/report.json").read_bytes())
    assert report["stages"][broken]["reason"] == {"code": "worker-timeout"}
    second = Trial(profile, tmp_path / "run")
    assert second.run() == "stopped" and broken not in second.asked
    third = Trial(profile, tmp_path / "run", retry=True)
    assert third.run() == "done" and third.asked[broken] == 1
    assert third.asked["pilot/sqlite/engine-41/benchmark"] == 0
    record = json.loads(third.work.record_path(broken).read_bytes())
    assert record["attempts"][0]["reason"] == {"code": "worker-timeout"}


def test_what_a_failed_seed_would_have_fed_is_skipped(profile: Profile, tmp_path: Path) -> None:
    run = Trial(profile, tmp_path / "run")
    run.does["pilot/sqlite/engine-41/seed"] = RuntimeError("an address: 10.0.0.1")
    assert run.run("pilot") == "failed"
    assert "pilot/sqlite/engine-41/verify" not in run.asked
    assert run.asked["pilot/sqlite/registry-41/verify"] == 1
    assert "first/sqlite/engine-41/seed" not in run.asked  # one size was asked for
    assert "10.0.0.1" not in (tmp_path / "run/report.json").read_text()


def test_the_last_size_does_not_start_past_the_profiles_hours(
    tmp_path: Path, profile: Profile, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert profile.data["stop"]["last_hours"] == 2
    run = Trial(profile, tmp_path / "run")
    ticking(monkeypatch, 300)
    assert run.run() == "stopped"
    assert not any(name.startswith("last/") for name in run.asked)
    record = json.loads(run.work.record_path(STOP).read_bytes())
    assert record["reason"]["code"] == "stop-rule"
    said = record["reason"]["at"]
    assert said["refused"] == ["past the stated hours"] and said["forecast"]["hours"] > 2
    # A plain start reckons again and refuses again. It never slips past.
    assert Trial(profile, tmp_path / "run").run() == "stopped"


def test_a_folder_holds_one_run_of_one_profile_and_one_code(
    profile: Profile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "run"
    monkeypatch.setattr(scale, "LOCK_SECONDS", 0)
    Trial(profile, folder).run("pilot")
    data = json.loads(REHEARSAL.read_bytes())
    data["stop"]["last_hours"] = 3
    with pytest.raises(ValueError, match="another profile"):
        Trial(Profile.read(json.dumps(data).encode()), folder).run()
    with Work(folder).locked(), pytest.raises(ValueError, match="another run"):
        Trial(profile, folder).run()
    monkeypatch.setattr(scale, "sources", lambda: {"engine_sha256": "2"})
    with pytest.raises(ValueError, match="code changed"):
        Trial(profile, folder).run()
    other = tmp_path / "other"
    other.mkdir()
    (other / "mine.txt").write_text("kept")
    with pytest.raises(ValueError, match="not empty"):
        Trial(profile, other).run()
    assert (other / "mine.txt").read_text() == "kept"


def test_a_report_that_is_not_its_records_is_refused(profile: Profile, tmp_path: Path) -> None:
    folder = tmp_path / "run"
    Trial(profile, folder).run("pilot")
    check(folder)
    path = folder / "report.json"
    told = json.loads(path.read_bytes())
    told["qualifying"] = True
    path.write_text(json.dumps(told))
    with pytest.raises(ValueError, match="not its records"):
        check(folder)


def test_a_run_that_could_never_qualify_is_refused_before_any_work(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in list(scale.os.environ):
        if name.startswith(bench.SETTINGS):
            monkeypatch.delenv(name)
    work = tmp_path / "run"
    asked = ["run", "--profile", str(QUALIFYING), "--work", str(work)]
    assert main(asked) == scale.MACHINE_CODES["refused"]
    said = capsys.readouterr().err
    assert "could never qualify" in said and "the profile is not approved" in said
    assert {p.name for p in work.iterdir()} == {"lock"}  # nothing is left of it
    # With the approval and the machine, the same start is taken: here its profile is another's.
    data = json.loads(QUALIFYING.read_bytes())
    data["approved"] = {"by": "the owner", "on": "2026-12-19"}
    data["ceilings"]["status"] = "approved"
    profile = Profile.read(json.dumps(data).encode())
    monkeypatch.setattr(scale, "shortfalls", lambda *_: [])
    ready = {"profile_committed": True, "clean": True, "committed_at": 1, "started_at": 2}
    monkeypatch.setattr(scale, "commitment", lambda *_: ready)
    assert Work(work).identity(profile, QUALIFYING)["shortfalls"] == []


def test_an_inherited_setting_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MENDARI_DATABASE_URL", "postgresql://example.invalid/x")
    with pytest.raises(SystemExit) as refused:
        main(["run", "--profile", str(REHEARSAL), "--work", str(tmp_path / "run")])
    assert refused.value.code == 2 and "example.invalid" not in capsys.readouterr().err
    assert not (tmp_path / "run").exists()


def test_what_a_run_already_keeps_is_not_asked_of_the_disk_twice(tmp_path: Path) -> None:
    guard = Guard(tmp_path, Limits(64, 100, 10, 60))
    server = {"used": 0, "free": 110 * MIB}
    guard.postgres = lambda: (server["used"], server["free"])
    guard.preflight()
    # 60 MiB of the 100 are written: 50 MiB free cover the other 40 and the reserve.
    later = Guard(tmp_path, guard.limits)
    server.update(used=60 * MIB, free=50 * MIB)
    later.postgres = guard.postgres
    later.preflight()
    short = Guard(tmp_path, guard.limits)
    server["free"] -= MIB
    short.postgres = guard.postgres
    with pytest.raises(Stopped, match="disk-reserve"):
        short.preflight()


WORKER = """
import subprocess, sys, time
from tests.support.bench_scale_limits import follow_parent
follow_parent()
child = subprocess.Popen(["sleep", "60"])
print(child.pid, file=open(sys.argv[1], "w"), flush=True)
time.sleep(60)
"""
KILLED = """
import os, sys
from pathlib import Path
from tests.support.bench_scale_limits import Guard, Limits
from tests.support.bench_scale_run import Work
work = Work(Path(sys.argv[1]))
with work.locked():
    guard = Guard(work.folder, Limits(1024, 1024, 1, 60), work.held)
    worker = [sys.executable, "-c", sys.argv[2], sys.argv[3]]
    guard.run(worker, cwd=Path.cwd(), env=dict(os.environ), request=b"")
"""


def test_a_worker_ends_with_a_runner_that_was_killed_and_holds_the_folder_until_then(
    tmp_path: Path,
) -> None:
    said = tmp_path / "pid"
    runner = subprocess.Popen(
        [sys.executable, "-c", KILLED, str(tmp_path / "run"), WORKER, str(said)],
        cwd=bench.ROOT,
        env=measured({**os.environ, "PYTHONPATH": str(bench.ROOT)}),
    )
    until = time.monotonic() + 60
    while not (said.exists() and said.read_text().strip()):
        assert time.monotonic() < until and runner.poll() is None
        time.sleep(0.05)
    runner.send_signal(signal.SIGKILL)
    runner.wait()
    # The folder is free only once the worker is gone, and what the worker started with it.
    with Work(tmp_path / "run").locked():
        for _ in range(100):
            found = subprocess.run(
                ["/bin/ps", "-o", "stat=", "-p", said.read_text().strip()],
                capture_output=True,
                text=True,
            ).stdout.strip()
            if not found or found.startswith("Z"):
                return
            time.sleep(0.05)
    raise AssertionError("the worker's own child outlived it")


def test_a_copy_is_made_of_a_closed_file_alone(tmp_path: Path) -> None:
    store = Files(tmp_path / "stores")
    Path(store.create("seed", None)).write_bytes(b"whole")
    assert Path(store.create("verify", "seed")).read_bytes() == b"whole"
    with pytest.raises(FileExistsError):
        store.create("verify", "seed")  # a stopped stage's copy is dropped first
    store.drop("verify")
    assert not store.holds("verify") and store.holds("seed")
    Path(store.url("seed") + "-wal").write_bytes(b"more")
    with pytest.raises(ValueError, match="journal"):
        store.create("verify", "seed")
