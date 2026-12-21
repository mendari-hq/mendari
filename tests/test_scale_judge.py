# SPDX-License-Identifier: Apache-2.0
"""The arithmetic of a qualifying scale run, on records made up here: the one that passes
everything, and each way of not passing."""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Callable
from typing import Any

import pytest

from tests.support import bench_data as bench
from tests.support.bench_scale_judge import (
    EXCUSED,
    PACE,
    STOP,
    TYPESCRIPT,
    broken,
    checks,
    done,
    forecast,
    growth,
    overrun,
    refusals,
    spoiled,
    stages,
    tried_again,
    verdict,
)
from tests.support.bench_scale_limits import MIB
from tests.support.bench_scale_profile import Profile
from tests.support.e7_soak_health import VIOLATIONS

RAW = (bench.ROOT / "tests/baselines/scale-profiles/qualifying.json").read_bytes()
GIB = 1024 * MIB
Records = dict[str, Any]


def approved() -> Profile:
    data = json.loads(RAW)
    data["approved"] = {"by": "the owner", "on": "2026-12-19"}
    data["ceilings"]["status"] = "approved"
    return Profile.read(json.dumps(data).encode())


def stats(profile: Profile, job: str, times: float) -> dict[str, Any]:
    """One job's figures as `bench_data` gives them, all well inside every ceiling."""
    cell = {"samples": 1000, "p99_ms": 20.0}
    made: dict[str, Any] = {
        "elapsed_ms": 1000.0 * times,
        "peak_rss_bytes": 100 * MIB,
        "peak_at_requests_bytes": 100 * MIB,
        "peak_at_sweep_bytes": 100 * MIB,
        "verify_ms": 1000.0 * times,
        "integrate_ms": 0.0,
        "prepare_database_ms": 0.0,
        "typescript": {"elapsed_ms": 1000.0 * times, "peak_rss_bytes": 200 * MIB},
    }
    if job == "queue":
        made["cells"] = {"hot/first": dict(cell)}
    if job == "benchmark":
        made["grid"] = {
            f"direct/0ms/1p/{callers}c": {
                **cell,
                "callers": callers,
                "refused": 0,
                "server_peak_bytes": [100 * MIB],
            }
            for callers in (1, 8)
        }
    return made


def passing(profile: Profile) -> Records:
    """Every stage done, each size taking as much longer as it is larger."""
    records: Records = {}
    for stage in stages(profile):
        times = profile.events(stage.tier) / 100_000 if stage.tier else 1
        result: dict[str, Any] = {}
        if stage.work == "job":
            result = {"stats": stats(profile, stage.job, times)}
            if stage.job == "seed":
                built = f"{stage.tier}-{stage.store}-{stage.seed}"
                result["fixture"] = {"sha256": bench.digest(built.encode())}
        elif stage.work in ("soak", "drill"):
            result = {"failures": [], "observed_soak": True}
        elif stage.work == "mount":
            result = {"storage": {"database_bytes": 0}}
        seconds = 10.0 * times
        if stage.soak is not None:
            seconds += profile.paced_s(stage.soak)
        records[stage.name] = {
            "stage": stage.name,
            "state": "done",
            "seconds": seconds,
            "result": result,
            "observed": {"peak_scratch_bytes": int(GIB * times)},
        }
    return records


def identity(profile: Profile) -> dict[str, Any]:
    return {
        "profile_sha256": profile.sha256,
        "commitment": {
            "profile_committed": True,
            "committed_at": 100,
            "started_at": 101,
            "clean": True,
        },
        "shortfalls": [],
    }


PROFILE = approved()
FIRST = "first/sqlite/engine-41"


def judged(records: Records, held: list[Any] | None = None, **about: Any) -> list[str]:
    said = {**identity(PROFILE), **about}
    return verdict(PROFILE, said, records, checks(PROFILE, records) if held is None else held)


# -- the stages --------------------------------------------------------------------------------


def test_the_stages_are_the_whole_schedule_in_an_order_that_can_run() -> None:
    listed = stages(PROFILE)
    names = [s.name for s in listed]
    assert len(names) == len(set(names))
    for i, stage in enumerate(listed):
        assert set(stage.needs) <= set(names[:i]), stage.name
    assert sum(s.soak is not None for s in listed) == 25
    # Each size's two seeds in both stores on both databases, and the rule before the last size.
    seeds = [s for s in listed if s.job == "seed" and s.tier == "last"]
    assert len(seeds) == 8
    assert {s.tier for s in listed[: names.index(STOP)]} == {"", "pilot", "first"}
    assert {s.tier for s in listed[names.index(STOP) :]} == {"last"}
    assert names.index(STOP) < min(i for i, s in enumerate(listed) if s.tier == "last" and s.job)


# -- the stop rule -----------------------------------------------------------------------------


def test_growth_carries_on_what_was_measured_and_never_less_than_the_data() -> None:
    sizes = (100_000, 1_000_000)
    assert growth(1, 10, sizes, 10) == pytest.approx(10)
    assert growth(1, 30, sizes, 10) == pytest.approx(30)  # as the old SQLite builds did
    assert growth(1, 2, sizes, 10) == 10  # a fixed cost hid the growth: the data's own at least
    for wrong in ((0, 1, sizes, 10), (1, 0, sizes, 10), (1, 1, (5, 5), 10), (1, 1, sizes, 0.5)):
        with pytest.raises(ValueError, match="growth"):
            growth(*wrong)


def test_the_forecast_adds_the_schedule_to_what_grows() -> None:
    records = passing(PROFILE)
    guess = forecast(PROFILE, records)
    paced = sum(PROFILE.paced_s(run) for run in PROFILE.soaks("last")) / 3600
    grown = sum(v for k, v in guess["parts_hours"].items() if "/soak/" not in k)
    assert paced == 99.25
    assert paced + grown < guess["hours"] < 2 * paced + grown
    assert set(guess["growth"].values()) == {10.0}
    assert guess["disk_bytes"] == 10 * 10 * GIB * 125 // 100
    assert refusals(PROFILE, records, guess, 700 * GIB) == []
    # A queue's or a grid's requests are as many at any size: only what is around them grows.
    queue = f"{FIRST}/queue"
    records[queue]["seconds"] += 3600
    records["pilot/sqlite/engine-41/queue"]["seconds"] += 3600
    more = forecast(PROFILE, records)
    assert more["hours"] - guess["hours"] == pytest.approx(1, abs=0.01)


def test_the_last_size_is_refused_past_the_stated_hours_or_the_disk() -> None:
    records = passing(PROFILE)
    seed = records[f"{FIRST}/seed"]
    seed["seconds"] *= 33  # the growth the old trial showed, kept up
    guess = forecast(PROFILE, records)
    assert guess["growth"]["sqlite/engine/seed"] == pytest.approx(330)
    assert guess["hours"] > guess["stated_hours"] == 220
    assert refusals(PROFILE, records, guess, 700 * GIB) == ["past the stated hours"]
    records = passing(PROFILE)
    guess = forecast(PROFILE, records)
    assert refusals(PROFILE, records, guess, 200 * GIB) == ["not enough disk"]
    records[f"{FIRST}/seed"]["observed"]["peak_scratch_bytes"] = 60 * GIB
    wide = forecast(PROFILE, records)
    assert "past the scratch limit" in refusals(PROFILE, records, wide, 10_000 * GIB)


def test_a_soaks_own_growth_follows_its_hours_and_not_the_data() -> None:
    records = passing(PROFILE)
    records["first/sqlite/mount"]["result"]["storage"]["database_bytes"] = 2 * GIB
    soak = records["first/sqlite/soak/sqlite-41-jobs-off"]
    # 10 GiB kept, a clone of 2 GiB, and 20 GiB that six hours and their warmup wrote: the day's
    # run is 3.88 times as long, beside ten times the rest.
    soak["observed"]["peak_scratch_bytes"] = 32 * GIB
    wanted = math.ceil((12 * 10 + 20 * 24.25 / 6.25) * GIB * 1.25)
    assert forecast(PROFILE, records)["disk_bytes"] == wanted


def test_the_forecast_names_the_memory_that_will_not_fit() -> None:
    records = passing(PROFILE)
    assert all(p["ok"] for p in forecast(PROFILE, records)["peak_bytes"].values())
    for tier, mib in (("pilot", 290), ("first", 560)):
        node = records[f"{tier}/sqlite/engine-41/export"]["result"]["stats"]["typescript"]
        node["peak_rss_bytes"] = mib * MIB
    guess = forecast(PROFILE, records)
    assert guess["peak_bytes"]["sqlite/export_node"] == {
        "bytes": (560 + 270 * 10) * MIB,
        "ceiling": 2048 * MIB,
        "ok": False,
    }
    assert [name for name, p in guess["peak_bytes"].items() if not p["ok"]] == [
        "sqlite/export_node"
    ]
    assert refusals(PROFILE, records, guess, 700 * GIB) == []  # a warning: measured, it decides


def test_nothing_is_forecast_from_a_stage_that_failed_or_is_missing() -> None:
    for name in ("pilot/sqlite/engine-41/verify", f"{FIRST}/verify", "first/postgres/mount"):
        records = passing(PROFILE)
        records[name]["state"] = "failed"
        with pytest.raises(ValueError, match="no measurement"):
            forecast(PROFILE, records)
        del records[name]
        with pytest.raises(ValueError, match="no measurement"):
            forecast(PROFILE, records)
    records = passing(PROFILE)
    guess = forecast(PROFILE, records)
    records["first/sqlite/drill"].update(state="failed", reason={"code": "disk-reserve"})
    assert refusals(PROFILE, records, guess, 700 * GIB) == ["a stage of the first size failed"]


def test_a_failure_tried_again_stands_unless_the_machine_made_it() -> None:
    soak = "first/postgres/soak/direct-41-jobs-on"
    again = "a failure that was tried again: the run can no longer qualify"
    for reason in (
        "worker-failed",
        "failures-found",
        "rss-limit",
        "worker-timeout",
        "stage-failed",
    ):
        records = passing(PROFILE)
        records[soak]["attempts"] = [{"state": "failed", "reason": {"code": reason}}]
        assert spoiled(records) == [soak]
        assert judged(records) == ["a stage failed and was tried again"]
        assert refusals(PROFILE, records, forecast(PROFILE, records), 700 * GIB) == [again]
    for attempt in (
        {"state": "started", "began_utc": "2026-12-19T00:00:00+00:00"},  # a reboot cut it short
        *({"state": "failed", "reason": {"code": code}} for code in sorted(EXCUSED)),
    ):
        records = passing(PROFILE)
        records[soak]["attempts"] = [attempt]
        assert judged(records) == []
        assert refusals(PROFILE, records, forecast(PROFILE, records), 700 * GIB) == []
        assert tried_again(records) == {soak: [attempt]}  # said all the same
    assert tried_again(passing(PROFILE)) == {}


def test_what_a_soak_found_breaks_it_and_only_a_rehearsal_may_be_late() -> None:
    listed = {s.name: s for s in stages(PROFILE)}
    soak, drill = (listed[f"first/sqlite/{n}"] for n in ("soak/sqlite-41-jobs-on", "drill"))
    raw = (bench.ROOT / "tests/baselines/scale-profiles/rehearsal.json").read_bytes()
    rehearsal = Profile.read(raw)
    said = {"failures": ["lag", "lost"], "observed_soak": False}
    assert broken(PROFILE, soak, said) == ["lag", "lost", "not_observed"]
    assert broken(PROFILE, drill, {"failures": ["lag"]}) == ["lag"]
    assert broken(rehearsal, soak, said) == ["lost"]
    assert broken(rehearsal, soak, {**said, "failures": ["lag"]}) == []
    assert broken(PROFILE, listed[STOP], {}) == []
    # What a witness, a job or a process showed is no matter of time.
    proofs = {"unreconciled", "unconfirmed_fault", "incomplete", "outcome", "unverified"}
    assert not PACE & (VIOLATIONS | proofs)


def test_the_hours_left_are_held_to_while_the_last_size_runs() -> None:
    records = passing(PROFILE)
    guess = forecast(PROFILE, records)
    records[STOP]["result"] = guess
    for name in guess["parts_hours"]:
        records[name]["state"] = "started"
    spare = guess["stated_hours"] - sum(guess["parts_hours"].values())
    assert overrun(PROFILE, records, spare - 0.01) is None
    past = overrun(PROFILE, records, spare + 0.01)
    assert past is not None and past["stated_hours"] == 220
    for name in guess["parts_hours"]:
        records[name]["state"] = "done"  # what is done is no longer ahead
    assert overrun(PROFILE, records, 219.9) is None
    assert overrun(PROFILE, records, 220) is not None


# -- the ceilings and the verdict --------------------------------------------------------------


def test_a_run_inside_every_ceiling_under_an_approved_profile_qualifies() -> None:
    records = passing(PROFILE)
    held = checks(PROFILE, records)
    assert len({c["check"] for c in held}) == len(held)
    assert all(c["ok"] for c in held)
    for tier in ("first", "last"):
        for backend in bench.BACKENDS:
            for seed in (41, 4101):
                stem = f"{tier}/{backend}/{seed}/"
                assert sum(c["check"].startswith(stem) for c in held) == 15
    assert sum(c["check"].startswith("growth/") for c in held) == 20
    assert judged(records) == []


def one(records: Records, name: str) -> dict[str, Any]:
    return dict(next(c for c in checks(PROFILE, records) if c["check"] == name))


def test_each_figure_is_held_to_its_own_ceiling_and_at_its_edge() -> None:
    cases: list[tuple[str, str, Callable[[Any, float], None], float]] = [
        ("engine_verify/ms", "verify", lambda s, v: s.update(elapsed_ms=v), 300_000),
        ("export_python/ms", "export", lambda s, v: s.update(elapsed_ms=v), 90_000),
        ("export_node/ms", "export", lambda s, v: s["typescript"].update(elapsed_ms=v), 90_000),
        ("retention/ms", "purge", lambda s, v: s.update(elapsed_ms=v), 120_000),
        ("engine_verify/bytes", "verify", lambda s, v: s.update(peak_rss_bytes=v), 1024 * MIB),
        ("export_python/bytes", "export", lambda s, v: s.update(peak_rss_bytes=v), 512 * MIB),
        (
            "export_node/bytes",
            "export",
            lambda s, v: s["typescript"].update(peak_rss_bytes=v),
            2048 * MIB,
        ),
        ("queue/bytes", "queue", lambda s, v: s.update(peak_at_requests_bytes=v), 512 * MIB),
        ("retention/bytes", "purge", lambda s, v: s.update(peak_at_sweep_bytes=v), 512 * MIB),
        (
            "queue/hot/first/p99_ms",
            "queue",
            lambda s, v: s["cells"]["hot/first"].update(p99_ms=v),
            500,
        ),
        (
            "grid/direct/0ms/1p/8c/p99_ms",
            "benchmark",
            lambda s, v: s["grid"]["direct/0ms/1p/8c"].update(p99_ms=v),
            750,
        ),
        (
            "grid/direct/0ms/1p/1c/bytes",
            "benchmark",
            lambda s, v: s["grid"]["direct/0ms/1p/1c"].update(server_peak_bytes=[1, v]),
            512 * MIB,
        ),
    ]
    for name, job, put, most in cases:
        records = passing(PROFILE)
        put(records[f"{FIRST}/{job}"]["result"]["stats"], most)
        assert one(records, f"first/sqlite/41/{name}") == {
            "check": f"first/sqlite/41/{name}",
            "value": most,
            "ceiling": most,
            "ok": True,
        }
        put(records[f"{FIRST}/{job}"]["result"]["stats"], most + 1)
        assert one(records, f"first/sqlite/41/{name}")["ok"] is False, name
        assert judged(records) == ["a ceiling was missed"]


def test_a_cell_with_too_few_replies_or_a_refusal_holds_nothing() -> None:
    for job, cell, change in (
        ("queue", "hot/first", {"samples": 999}),
        ("benchmark", "direct/0ms/1p/8c", {"samples": 999}),
        ("benchmark", "direct/0ms/1p/8c", {"refused": 1}),
        ("queue", "hot/first", {"p99_ms": 0}),
    ):
        records = passing(PROFILE)
        kind = "cells" if job == "queue" else "grid"
        records[f"{FIRST}/{job}"]["result"]["stats"][kind][cell].update(change)
        assert judged(records) == ["a ceiling was missed"]
    records = passing(PROFILE)
    records[f"{FIRST}/queue"]["result"]["stats"]["cells"] = {}
    assert one(records, "first/sqlite/41/queue")["ok"] is False


def test_ten_times_the_data_may_take_twelve_times_as_long() -> None:
    records = passing(PROFILE)
    later = records["last/sqlite/engine-41/verify"]["result"]["stats"]
    for times, ok in ((12, True), (12.1, False)):
        later["elapsed_ms"] = 10_000 * times
        assert one(records, "growth/sqlite/41/engine_verify")["ok"] is ok


def test_a_missing_figure_is_a_failed_check_and_never_a_pass() -> None:
    records = passing(PROFILE)
    del records[f"{FIRST}/verify"]["result"]["stats"]["elapsed_ms"]
    found = one(records, "first/sqlite/41/engine_verify/ms")
    assert found["value"] is None and found["ok"] is False
    records = passing(PROFILE)
    del records[f"{FIRST}/verify"]
    assert done(records, f"{FIRST}/verify") is None
    assert "a ceiling was missed" in judged(records) and "a stage is missing" in judged(records)


def test_every_reason_alone_keeps_a_run_from_qualifying() -> None:
    records = passing(PROFILE)
    given = identity(PROFILE)["commitment"]
    for reason, about in (
        ("the profile's bytes changed", {"profile_sha256": "0" * 64}),
        ("the profile was not committed", {"commitment": {**given, "profile_committed": False}}),
        ("the commit is not older than the run", {"commitment": {**given, "committed_at": 101}}),
        ("the checkout was not clean", {"commitment": {**given, "clean": False}}),
        ("the machine is not the profile's", {"shortfalls": ["swap"]}),
    ):
        assert judged(records, **about) == [reason]
    assert judged(records, held=[]) == ["a ceiling was missed"]
    soak = "last/postgres/soak/direct-final-41"
    for change in ({"failures": ["lost"]}, {"observed_soak": False}):
        records = passing(PROFILE)
        records[soak]["result"].update(change)
        assert judged(records) == ["a soak failed"]
    records = passing(PROFILE)
    records["last/postgres/cleanup"]["state"] = "failed"
    assert judged(records) == ["a stage failed"]
    records = passing(PROFILE)
    del records[TYPESCRIPT]
    assert judged(records) == ["a stage is missing"]
    records = passing(PROFILE)
    records["first/postgres/engine-41/seed"]["result"]["fixture"]["sha256"] = "other"
    assert judged(records) == ["the stores disagree on a build"]


def test_an_unapproved_profile_and_a_rehearsal_never_qualify() -> None:
    data = json.loads(RAW)
    data["approved"], data["ceilings"]["status"] = None, "proposed"
    proposed = Profile.read(json.dumps(data).encode())
    records = passing(proposed)
    found = verdict(proposed, identity(proposed), records, checks(proposed, records))
    assert found == ["the profile is not approved"]
    raw = (bench.ROOT / "tests/baselines/scale-profiles/rehearsal.json").read_bytes()
    rehearsal = Profile.read(raw)
    records = passing(rehearsal)
    found = verdict(rehearsal, identity(rehearsal), records, checks(rehearsal, records))
    assert "a rehearsal never qualifies" in found


def test_judging_changes_no_record() -> None:
    records = passing(PROFILE)
    before = copy.deepcopy(records)
    judged(records)
    forecast(PROFILE, records)
    assert records == before
