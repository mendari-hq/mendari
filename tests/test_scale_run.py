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
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.support import bench_data as bench
from tests.support import bench_scale_run as scale
from tests.support.bench_scale_judge import HOURS, STOP, Stage, stages
from tests.support.bench_scale_limits import MIB, Guard, Limits, Stopped
from tests.support.bench_scale_profile import Profile
from tests.support.bench_scale_run import Runner, Work, check, main
from tests.support.bench_scale_store import Files
from tests.support.child_env import measured
from tests.test_scale_judge import approved, passing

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
        self.found: dict[str, list[str]] = {}  # what a soak that ran to its end found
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
        if stage.name in self.found:
            return {**result, "failures": self.found[stage.name]}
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


SOAK = "first/postgres/soak/direct-41-jobs-on"


@pytest.fixture
def real(profile: Profile, monkeypatch: pytest.MonkeyPatch) -> Profile:
    """A qualifying profile, approved, on a machine and in a checkout that are what it asks."""
    ready = {
        "commit": "a" * 40,
        "profile_committed": True,
        "clean": True,
        "committed_at": 1,
        "started_at": 2,
    }
    monkeypatch.setattr(scale, "commitment", lambda *_: dict(ready))
    monkeypatch.setattr(scale, "shortfalls", lambda *_: [])
    monkeypatch.setattr(scale, "moved", lambda *_: [])
    roomy = SimpleNamespace(total=2**50, free=2**50)
    monkeypatch.setattr(scale.shutil, "disk_usage", lambda _: roomy)
    return approved()


def verdict_of(folder: Path) -> list[str]:
    found: list[str] = check(folder)["not_qualifying_because"]
    return found


@pytest.fixture
def judged_by_its_own_profile(real: Profile, monkeypatch: pytest.MonkeyPatch) -> Profile:
    """`check` reads the committed file, which is not approved. Here it is given this one."""
    monkeypatch.setattr(scale.Profile, "read", classmethod(lambda cls, raw: real))
    return real


def test_a_qualifying_run_that_holds_everything_qualifies(
    judged_by_its_own_profile: Profile, tmp_path: Path
) -> None:
    assert Trial(judged_by_its_own_profile, tmp_path / "run").run() == "done"
    assert verdict_of(tmp_path / "run") == []


def test_a_failure_tried_again_until_it_passes_never_qualifies(
    judged_by_its_own_profile: Profile, tmp_path: Path
) -> None:
    profile, folder = judged_by_its_own_profile, tmp_path / "run"
    first = Trial(profile, folder)
    first.does[SOAK] = ValueError("chain broken")
    assert first.run() == "stopped"
    second = Trial(profile, folder, retry=True)
    # It passes now, and days of the last size are not spent on a run that cannot qualify.
    assert second.run() == "stopped" and second.asked[SOAK] == 1
    assert not any(name.startswith("last/") for name in second.asked)
    assert "a stage failed and was tried again" in verdict_of(folder)
    report = json.loads((folder / "report.json").read_bytes())
    said = scale._verdict_of(report)["tried_again"][SOAK]
    assert [a["state"] for a in said] == ["failed"] and said[0]["reason"]["code"] == "stage-failed"


def test_a_failure_of_the_last_size_tried_again_never_qualifies(
    judged_by_its_own_profile: Profile, tmp_path: Path
) -> None:
    profile, folder = judged_by_its_own_profile, tmp_path / "run"
    last = "last/postgres/soak/direct-final-41"
    for found in (["lost"], ["unreconciled"], []):
        run = Trial(profile, folder, retry=True)
        run.found[last] = found
        assert run.run() == ("failed" if found else "done")
    assert verdict_of(folder) == ["a stage failed and was tried again"]


def test_what_the_machine_stopped_may_be_tried_again(
    judged_by_its_own_profile: Profile, tmp_path: Path
) -> None:
    profile, folder = judged_by_its_own_profile, tmp_path / "run"
    first = Trial(profile, folder)
    first.does[SOAK] = Stopped("disk-reserve")
    assert first.run() == "stopped"
    assert Trial(profile, folder, retry=True).run() == "done"
    assert verdict_of(folder) == []
    assert SOAK in check(folder)["tried_again"]


@pytest.mark.parametrize("kind", ["real", "profile"])
def test_a_soak_that_lost_a_decision_stops_the_run_before_the_last_size(
    kind: str, request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    profile: Profile = request.getfixturevalue(kind)
    run = Trial(profile, tmp_path / "run")
    run.found[SOAK] = ["lost"]
    assert run.run() == "stopped"
    assert not any(name.startswith("last/") for name in run.asked)
    record = json.loads(run.work.record_path(SOAK).read_bytes())
    assert record["state"] == "failed" and record["result"]["failures"] == ["lost"]
    assert record["reason"] == {"code": "failures-found", "at": {"failures": ["lost"]}}
    again = Trial(profile, tmp_path / "run", retry=True)
    again.run()
    assert again.asked[SOAK] == 1


def test_a_drill_that_found_something_holds_back_the_soaks(
    profile: Profile, tmp_path: Path
) -> None:
    run = Trial(profile, tmp_path / "run")
    run.found["first/postgres/drill"] = ["duplicate_effect"]
    assert run.run() == "stopped"
    soaks = {name for name in run.asked if "/soak/" in name}
    assert soaks and all(name.startswith("first/sqlite/") for name in soaks)


def test_a_rehearsals_late_answers_do_not_stop_it(
    profile: Profile, real: Profile, tmp_path: Path
) -> None:
    for given, state in ((profile, "done"), (real, "stopped")):
        run = Trial(given, tmp_path / state)
        run.found[SOAK] = ["decision_p99", "lag"]
        assert run.run() == state


def test_the_stated_hours_hold_while_the_last_size_runs(
    profile: Profile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reckoned once, the hours were a forecast and no more: 828 were spent where 220 were
    stated. Two are stated here, and each stage of the last size takes half of one."""
    at = [datetime(2026, 12, 19, tzinfo=UTC)]
    monkeypatch.setattr(scale, "_now", lambda: at[0].isoformat())

    class Slow(Trial):
        def _work(self, stage: Stage, guard: Guard) -> dict[str, Any]:
            if stage.tier == "last" and stage.name != STOP:
                left = 2 * 3600 - (at[0] - began).total_seconds()
                assert guard.limits.worker_seconds <= left  # no worker outlasts them either
                at[0] += timedelta(minutes=30)
            return super()._work(stage, guard)

    began = at[0]
    run = Slow(profile, tmp_path / "run")
    assert run.run() == "stopped"
    assert sum(name.startswith("last/") for name in run.asked) <= 4
    refused = [r for r in run.records.values() if r.get("reason", {}).get("code") == HOURS]
    assert len(refused) == 1 and refused[0]["reason"]["at"]["stated_hours"] == 2
    # A later start, plain or not, finds the hours gone: the clock ran on meanwhile.
    for retry in (False, True):
        later = Slow(profile, tmp_path / "run", retry=retry)
        assert later.run() == "stopped" and not later.asked


def test_a_run_goes_on_only_on_its_own_machine_and_checkout(
    real: Profile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "run"
    Trial(real, folder).run("pilot")
    ready = scale.commitment(real, QUALIFYING)
    monkeypatch.setattr(scale, "moved", lambda *_: ["cpus", "swap"])
    refused = Trial(real, folder)
    with pytest.raises(ValueError, match=r"not the machine this run began on \(cpus, swap\)"):
        refused.run()
    assert not refused.asked
    monkeypatch.setattr(scale, "moved", lambda *_: [])
    for change in ({"commit": "b" * 40}, {"clean": False}, {"profile_committed": False}):
        monkeypatch.setattr(scale, "commitment", lambda *_, c=change: {**ready, **c})
        with pytest.raises(ValueError, match="not the clean checkout"):
            Trial(real, folder).run()
    # Put right, it goes on, and the record says that it was started again.
    monkeypatch.setattr(scale, "commitment", lambda *_: ready)
    assert Trial(real, folder).run() == "done"
    assert len(json.loads((folder / "run.json").read_bytes())["resumed"]) == 1


def test_a_machine_or_a_code_that_changes_under_a_stage_fails_it(
    profile: Profile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = "pilot/sqlite/engine-41/verify"

    def stage_of(folder: str, name: str, change: Any) -> dict[str, Any]:
        class Changed(Trial):
            def _work(self, stage: Stage, guard: Guard) -> dict[str, Any]:
                if stage.name == at:
                    monkeypatch.setattr(scale, name, change)
                return super()._work(stage, guard)

        run = Changed(profile, tmp_path / folder)
        assert run.run("pilot") == "failed"
        # Nothing after it is measured either.
        assert list(run.asked)[-1] == at
        found: dict[str, Any] = json.loads(run.work.record_path(at).read_bytes())
        assert "result" not in found
        return found

    given = scale.moved
    swapped = stage_of("machine", "moved", lambda *_: ["swap"])
    assert swapped["reason"] == {"code": "machine-changed"}
    monkeypatch.setattr(scale, "moved", given)
    edited = stage_of("code", "sources", lambda: {"engine_sha256": "2"})
    assert edited["reason"] == {"code": "sources-changed"}


def test_a_machine_that_changed_does_not_excuse_what_a_soak_found(
    profile: Profile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Changed(Trial):
        def _work(self, stage: Stage, guard: Guard) -> dict[str, Any]:
            if stage.name == SOAK:
                monkeypatch.setattr(scale, "moved", lambda *_: ["swap"])
            return super()._work(stage, guard)

    run = Changed(profile, tmp_path / "run")
    run.found[SOAK] = ["lost"]
    assert run.run("first") == "failed"
    assert run.records[SOAK]["reason"]["code"] == "failures-found"
    assert run.records[SOAK]["result"]["failures"] == ["lost"]


def test_the_databases_of_a_failed_stage_are_kept_for_it(profile: Profile, tmp_path: Path) -> None:
    run = Runner(profile, REHEARSAL, Work(tmp_path / "run"))
    stage = next(s for s in stages(profile) if s.name == "pilot/sqlite/cleanup")
    kept = run.work.stores / "pilot-sqlite-engine-41"
    kept.mkdir(parents=True)
    run.records = {"pilot/sqlite/engine-41/queue": {"state": "failed"}}
    with pytest.raises(Stopped, match="kept-for-a-failed-stage"):
        run._cleanup(stage)
    assert kept.exists()
    run.records = {"first/sqlite/engine-41/queue": {"state": "failed"}}  # another size's
    run._cleanup(stage)
    assert not kept.exists()


def test_a_soaks_worker_may_take_its_schedule_beside_its_limit(
    profile: Profile, tmp_path: Path
) -> None:
    run = Runner(profile, REHEARSAL, Work(tmp_path / "run"))
    listed = {s.name: s for s in stages(profile)}
    most = profile.limits("first").worker_seconds
    soak = listed[SOAK]
    assert soak.soak is not None
    assert run._limits(listed["first/postgres/engine-41/verify"]).worker_seconds == most
    drill = run._limits(listed["first/postgres/drill"]).worker_seconds
    assert drill == most + 12 * 60  # six faults, each with the minute before it
    assert run._limits(soak).worker_seconds == most + int(profile.paced_s(soak.soak))


def test_no_worker_of_the_last_size_outlasts_the_stated_hours(
    profile: Profile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Runner(profile, REHEARSAL, Work(tmp_path / "run"))
    began = datetime(2026, 12, 19, tzinfo=UTC)
    run.records = {STOP: {"ended_utc": began.isoformat()}}
    build = next(s for s in stages(profile) if s.name == "last/postgres/engine-41/seed")
    for minutes, seconds in ((0, 900), (110, 600), (121, 1)):  # of two hours, and 900 s a worker
        now = began + timedelta(minutes=minutes)
        monkeypatch.setattr(scale, "_now", lambda now=now: now.isoformat())
        assert run._limits(build).worker_seconds == seconds


def test_the_command_fails_where_a_qualifying_run_does_not_qualify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in list(os.environ):
        if name.startswith(bench.SETTINGS):
            monkeypatch.delenv(name)
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    report: dict[str, Any] = {"checks": [], "stages": {}, "tried_again": {}}

    def run(self: Runner, until: str | None) -> str:
        scale._keep(self.work.folder / "report.json", report)
        return "done"

    monkeypatch.setattr(Runner, "run", run)
    for path, qualifying, code in (
        (QUALIFYING, False, 1),
        (QUALIFYING, True, 0),
        (REHEARSAL, False, 0),  # it never qualifies, and went through
    ):
        report.update(qualifying=qualifying, not_qualifying_because=[])
        assert main(["run", "--profile", str(path), "--work", str(tmp_path / "run")]) == code
    capsys.readouterr()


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
    data = json.loads(QUALIFYING.read_bytes())
    data["approved"], data["ceilings"]["status"] = None, "proposed"
    (proposed := tmp_path / "proposed.json").write_text(json.dumps(data))
    asked = ["run", "--profile", str(proposed), "--work", str(work)]
    assert main(asked) == scale.MACHINE_CODES["refused"]
    said = capsys.readouterr().err
    assert "could never qualify" in said and "the profile is not approved" in said
    assert {p.name for p in work.iterdir()} == {"lock"}  # nothing is left of it
    # With the approval and the machine, the same start is taken: here its profile is another's.
    profile = Profile.read(QUALIFYING.read_bytes())
    assert profile.approved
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
