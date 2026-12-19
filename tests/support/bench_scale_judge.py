# SPDX-License-Identifier: Apache-2.0
"""The arithmetic of a qualifying scale run: its stages, its forecast, its ceilings and its
verdict. No I/O: each function reads the profile and the stages' records, so that a test can
hand it a failing one."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from tests.support.bench_data import COMMON_JOBS, ENGINE_JOBS, PROFILES
from tests.support.bench_scale_limits import MIB
from tests.support.bench_scale_profile import TIERS, Profile, Soak

JSON = dict[str, Any]
Records = Mapping[str, JSON]  # a stage's name and its last record
STOP = "stop"
TYPESCRIPT = "typescript"
HOURS = "past-the-stated-hours"
# What a sped-up clock or a busy machine does to a soak's score by itself. Never said of a
# decision lost, doubled or shown to another, of a job, of a fault, or of a process.
PACE = {
    *("lag", "spill", "deadline", "missing", "steady_success", "no_hot_decision"),
    *("no_sparse_decision", "refusal_limit", "slow_refusal", "sparse_refusal", "probe_refusal"),
    *("decision_p99", "queue_p99", "live_p99", "queue_probe_p99", "hold_p99", "lift_p99"),
    *("stalled", "sample_clock", "missing_sample", "recovery", "rss_continuity"),
}
# Why a stage may be tried again and the run still qualify: the machine or the run itself stopped
# it, and nothing it measured did. Any other reason may be the product's, so it stands.
EXCUSED = {
    "disk-reserve",
    "sources-changed",
    "machine-changed",
    "kept-for-a-failed-stage",
}


@dataclass(frozen=True)
class Stage:
    name: str
    work: str  # typescript, job, mount, drill, soak, stop or cleanup
    tier: str = ""
    backend: str = ""
    seed: int = 0
    store: str = ""  # engine or registry
    job: str = ""
    soak: Soak | None = None
    needs: tuple[str, ...] = ()


def _builds(profile: Profile, tier: str, backend: str) -> Iterator[Stage]:
    for seed in profile.seeds(tier):
        for store in PROFILES:
            stem = f"{tier}/{backend}/{store}-{seed}"
            for job in ENGINE_JOBS if store == "engine" else COMMON_JOBS:
                needs = () if job == "seed" else (f"{stem}/seed",)
                if job == "export":
                    needs = (*needs, TYPESCRIPT)
                yield Stage(f"{stem}/{job}", "job", tier, backend, seed, store, job, needs=needs)


def stages(profile: Profile) -> tuple[Stage, ...]:
    """Everything the profile asks, in order. Nothing is chosen while it runs but to stop."""
    found = [Stage(TYPESCRIPT, "typescript")]
    for tier in TIERS:
        if tier == "last":
            found.append(Stage(STOP, "stop", tier))
        for backend in profile.data["backends"]:
            found += _builds(profile, tier, backend)
            runs = [run for run in profile.soaks(tier) if run.backend == backend]
            if runs:
                mount = f"{tier}/{backend}/mount"
                first = profile.seeds(tier)[0]
                seed = f"{tier}/{backend}/engine-{first}/seed"
                found.append(Stage(mount, "mount", tier, backend, first, needs=(seed,)))
                drill = f"{tier}/{backend}/drill"
                if tier == "first":
                    found.append(
                        Stage(drill, "drill", tier, backend, first, needs=(mount, TYPESCRIPT))
                    )
                for run in runs:
                    name = f"{tier}/{backend}/soak/{run.name}"
                    needs = (mount, TYPESCRIPT, *((drill,) if tier == "first" else ()))
                    found.append(
                        Stage(name, "soak", tier, backend, run.seed, soak=run, needs=needs)
                    )
            found.append(Stage(f"{tier}/{backend}/cleanup", "cleanup", tier, backend))
    return tuple(found)


def done(records: Records, name: str) -> JSON | None:
    """A stage's result, only where it finished well."""
    record = records.get(name)
    return record["result"] if record and record["state"] == "done" else None


def broken(profile: Profile, stage: Stage, result: JSON) -> list[str]:
    """What a soak or a drill that ended found wrong. In a qualifying run that is everything. A
    rehearsal is answered late by design, and goes on past that alone."""
    if stage.work not in ("soak", "drill"):
        return []
    found = set(result["failures"])
    if profile.kind != "qualifying":
        return sorted(found - PACE)
    if stage.work == "soak" and result["observed_soak"] is not True:
        found.add("not_observed")
    return sorted(found)


def spoiled(records: Records) -> list[str]:
    """The stages that failed at any attempt, the last or an earlier one, for a reason that a
    better attempt does not undo: a failure tried again until it passes is still a failure."""
    return sorted(
        name
        for name, record in records.items()
        if name != STOP  # it measures nothing, and reckons again at every start
        and any(
            attempt["state"] == "failed" and attempt.get("reason", {}).get("code") not in EXCUSED
            for attempt in (*record.get("attempts", ()), record)
        )
    )


def tried_again(records: Records) -> dict[str, list[JSON]]:
    """Every attempt before the one that counts. One cut short says only when it began."""
    return {
        name: [
            {k: attempt[k] for k in ("state", "began_utc", "seconds", "reason") if k in attempt}
            for attempt in record["attempts"]
        ]
        for name, record in records.items()
        if record.get("attempts")
    }


# -- the stop rule -----------------------------------------------------------------------------


def growth(small: float, large: float, sizes: tuple[int, int], ratio: float) -> float:
    """How many times longer the next size takes: the growth just measured between two sizes,
    carried on, and never less than the data itself grows."""
    if not (small > 0 and large > 0 and 0 < sizes[0] < sizes[1] and ratio >= 1):
        raise ValueError("invalid growth")
    power = math.log(large / small) / math.log(sizes[1] / sizes[0])
    return float(ratio ** max(1.0, power))


def _scaled_s(stage: Stage, record: JSON) -> tuple[float, float]:
    """The seconds that grow with the data, and those that do not: a latency cell is a fixed
    number of requests whatever the store holds."""
    seconds = float(record["seconds"])
    if stage.job not in ("queue", "benchmark"):
        return seconds, 0.0
    result = record["result"]["stats"]
    grows = sum(result[k] for k in ("verify_ms", "integrate_ms", "prepare_database_ms")) / 1000
    return min(grows, seconds), max(0.0, seconds - grows)


def forecast(profile: Profile, records: Records) -> JSON:
    """Hours and disk the last size needs, from the first size's own measurements. Raises where
    a stage it rests on is missing or failed: nothing is guessed."""
    by_name = {stage.name: stage for stage in stages(profile)}
    sizes = profile.events("pilot"), profile.events("first")
    ratio = profile.events("last") / profile.events("first")
    parts: dict[str, float] = {}
    factors: dict[str, float] = {}

    def record(name: str) -> JSON:
        if done(records, name) is None:
            raise ValueError(f"no measurement of {name}")
        return records[name]

    pilot_seed = profile.seeds("pilot")[0]
    for name, stage in by_name.items():
        if stage.tier != "last" or stage.work != "job":
            continue
        measured = record(name.replace("last/", "first/", 1))
        pilot = record(f"pilot/{stage.backend}/{stage.store}-{pilot_seed}/{stage.job}")
        grows, fixed = _scaled_s(stage, measured)
        factor = growth(_scaled_s(stage, pilot)[0], grows, sizes, ratio)
        key = f"{stage.backend}/{stage.store}/{stage.job}"
        factors[key] = max(factors.get(key, 0.0), factor)
        parts[name] = grows * factor + fixed
    for name, stage in by_name.items():
        if stage.tier != "last" or stage.work not in ("mount", "soak"):
            continue
        # These were measured at one size only, so they take their store's own worst growth.
        heaviest = max(v for k, v in factors.items() if k.startswith(f"{stage.backend}/"))
        if stage.work == "mount":
            parts[name] = record(f"first/{stage.backend}/mount")["seconds"] * heaviest
            continue
        assert stage.soak is not None
        like = [
            s
            for s in by_name.values()
            if s.tier == "first" and s.soak is not None and s.soak.path == stage.soak.path
        ]
        around = max(record(s.name)["seconds"] - profile.paced_s(s.soak) for s in like if s.soak)
        parts[name] = profile.paced_s(stage.soak) + max(0.0, around) * heaviest
    margin = 1 + profile.data["stop"]["headroom_percent"] / 100
    return {
        "hours": sum(parts.values()) / 3600,
        "stated_hours": profile.data["stop"]["last_hours"],
        "growth": {key: round(value, 2) for key, value in sorted(factors.items())},
        "parts_hours": {key: round(value / 3600, 3) for key, value in sorted(parts.items())},
        "disk_bytes": math.ceil(_disk(profile, records) * margin),
        "peak_bytes": _peaks(profile, records),
    }


def _disk(profile: Profile, records: Records) -> float:
    """The most the last size keeps at once. What a stage keeps of the data grows with it. What
    a soak adds to its clone is its requests', and grows with its schedule alone."""
    ratio = profile.events("last") / profile.events("first")
    soaks = {s.name: s.soak for s in stages(profile) if s.tier == "first" and s.soak}
    longest = max((profile.paced_s(s) for s in profile.soaks("last")), default=0)
    most = 0.0
    for name, record in records.items():
        if not name.startswith("first/"):
            continue
        used = record.get("observed", {}).get("peak_scratch_bytes", 0)
        run, added, times = soaks.get(name), 0.0, 1.0
        if run is not None:
            mounted = records[f"first/{run.backend}/mount"]
            kept = mounted["observed"]["peak_scratch_bytes"]
            kept += mounted["result"]["storage"]["database_bytes"]  # its own clone
            added = max(0, used - kept)
            times = longest / profile.paced_s(run)
        most = max(most, (used - added) * ratio + added * times)
    return most


def _peaks(profile: Profile, records: Records) -> dict[str, JSON]:
    """The memory each offline job would take at the last size, on the line through the two
    measured: a warning before the hours are spent. The ceiling itself decides, once measured."""
    small, large, last = (profile.events(tier) for tier in TIERS)
    ceilings = profile.data["ceilings"]["peak_mib"]
    seed = profile.seeds("pilot")[0]
    found: dict[str, JSON] = {}
    for backend in profile.data["backends"]:
        for name, store, job, at in (
            ("engine_verify", "engine", "verify", ()),
            ("registry_verify", "registry", "verify", ()),
            ("export_python", "engine", "export", ()),
            ("export_node", "engine", "export", ("typescript",)),
        ):
            got = []
            for tier in ("pilot", "first"):
                stats = (done(records, f"{tier}/{backend}/{store}-{seed}/{job}") or {})["stats"]
                for key in at:
                    stats = stats[key]
                got.append(stats["peak_rss_bytes"])
            slope = max(0.0, (got[1] - got[0]) / (large - small))
            most = ceilings[name] * MIB
            likely = math.ceil(got[1] + slope * (last - large))
            found[f"{backend}/{name}"] = {"bytes": likely, "ceiling": most, "ok": likely <= most}
    return found


def refusals(profile: Profile, records: Records, guess: JSON, free_bytes: int) -> list[str]:
    """Why the last size must not start. Empty: go on."""
    limits = profile.limits("last")
    reasons = []
    if any(r["state"] != "done" for n, r in records.items() if n.startswith("first/")):
        reasons.append("a stage of the first size failed")
    if profile.kind == "qualifying" and spoiled(records):
        reasons.append("a failure that was tried again: the run can no longer qualify")
    if guess["hours"] > guess["stated_hours"]:
        reasons.append("past the stated hours")
    if guess["disk_bytes"] > limits.scratch_mib * MIB:
        reasons.append("past the scratch limit")
    if guess["disk_bytes"] > free_bytes - limits.reserve_mib * MIB:
        reasons.append("not enough disk")
    return reasons


def overrun(profile: Profile, records: Records, spent: float) -> JSON | None:
    """The same rule while the last size runs. `spent`: the hours since it was let start, stops
    and all, since the machine is rented through those too. What is left is the forecast of each
    stage not yet done. None: go on."""
    parts = records[STOP]["result"]["parts_hours"]
    left = sum(hours for name, hours in parts.items() if done(records, name) is None)
    stated = profile.data["stop"]["last_hours"]
    if spent < stated and spent + left <= stated:
        return None
    return {"spent_hours": round(spent, 3), "left_hours": round(left, 3), "stated_hours": stated}


# -- the ceilings ------------------------------------------------------------------------------


def checks(profile: Profile, records: Records) -> list[JSON]:
    """Every ceiling of every measured size, each with what was measured. One whose stage is
    missing has no value and fails."""
    ceilings = profile.data["ceilings"]
    peaks = {key: value * MIB for key, value in ceilings["peak_mib"].items()}
    found: list[JSON] = []

    def hold(name: str, value: Callable[[], float], most: float) -> None:
        try:
            got: float | None = value()
        except (KeyError, TypeError, ValueError):
            got = None
        ok = got is not None and 0 < got <= most
        found.append({"check": name, "value": got, "ceiling": most, "ok": ok})

    def stats(name: str) -> JSON:
        result = done(records, name)
        if result is None:
            raise ValueError("missing")
        stats: JSON = result["stats"]
        return stats

    def offline(tier: str, backend: str, seed: int) -> dict[str, tuple[Callable[[], float], str]]:
        stem = f"{tier}/{backend}"
        engine, registry = f"{stem}/engine-{seed}", f"{stem}/registry-{seed}"
        return {
            "engine_verify": (lambda: stats(f"{engine}/verify")["elapsed_ms"], "engine_verify_s"),
            "registry_verify": (
                lambda: stats(f"{registry}/verify")["elapsed_ms"],
                "registry_verify_s",
            ),
            "export_python": (lambda: stats(f"{engine}/export")["elapsed_ms"], "export_verify_s"),
            "export_node": (
                lambda: stats(f"{engine}/export")["typescript"]["elapsed_ms"],
                "export_verify_s",
            ),
            "retention": (lambda: stats(f"{engine}/purge")["elapsed_ms"], "retention_s"),
        }

    for tier in ("first", "last"):
        for backend in profile.data["backends"]:
            for seed in profile.seeds(tier):
                stem = f"{tier}/{backend}/{seed}"
                engine = f"{tier}/{backend}/engine-{seed}"
                for name, (value, ceiling) in offline(tier, backend, seed).items():
                    hold(f"{stem}/{name}/ms", value, 1000 * ceilings[tier][ceiling])
                for name, job, key in (
                    ("engine_verify", f"{engine}/verify", "peak_rss_bytes"),
                    (
                        "registry_verify",
                        f"{tier}/{backend}/registry-{seed}/verify",
                        "peak_rss_bytes",
                    ),
                    ("export_python", f"{engine}/export", "peak_rss_bytes"),
                    ("queue", f"{engine}/queue", "peak_at_requests_bytes"),
                    ("retention", f"{engine}/purge", "peak_at_sweep_bytes"),
                ):
                    hold(f"{stem}/{name}/bytes", lambda j=job, k=key: stats(j)[k], peaks[name])  # type: ignore[misc]
                hold(
                    f"{stem}/export_node/bytes",
                    lambda e=engine: stats(f"{e}/export")["typescript"]["peak_rss_bytes"],  # type: ignore[misc]
                    peaks["export_node"],
                )
                found += _cells(profile, records, engine, stem)
                if tier == "last":
                    for name, (value, _) in offline(tier, backend, seed).items():
                        before = offline("first", backend, seed)[name][0]
                        hold(
                            f"growth/{backend}/{seed}/{name}",
                            lambda a=before, b=value: b() / a(),  # type: ignore[misc]
                            ceilings["growth_times"],
                        )
    return found


def _cells(profile: Profile, records: Records, engine: str, stem: str) -> Iterator[JSON]:
    """Every cell of the queue, and the grid's with eight callers: nearest-rank p99 from a
    thousand replies or more, with nothing refused."""
    ceilings = profile.data["ceilings"]
    for job, most in (("queue", ceilings["queue_p99_ms"]), ("grid", ceilings["decision_p99_ms"])):
        result = done(records, f"{engine}/{'queue' if job == 'queue' else 'benchmark'}")
        cells = result["stats"]["cells" if job == "queue" else "grid"] if result else {}
        if not cells:
            yield {"check": f"{stem}/{job}", "value": None, "ceiling": most, "ok": False}
        for label, cell in sorted(cells.items()):
            if job == "grid":
                held = max(cell["server_peak_bytes"])
                limit = ceilings["peak_mib"]["server"] * MIB
                name = f"{stem}/grid/{label}/bytes"
                yield {"check": name, "value": held, "ceiling": limit, "ok": held <= limit}
                if cell["callers"] != 8:
                    continue
            enough = (
                cell["samples"] >= profile.recipe("engine", profile.events("first"), 41).offered
            )
            whole = cell.get("refused", 0) == 0
            yield {
                "check": f"{stem}/{job}/{label}/p99_ms",
                "value": cell["p99_ms"],
                "ceiling": most,
                "ok": bool(enough and whole and 0 < cell["p99_ms"] <= most),
            }


# -- the verdict -------------------------------------------------------------------------------


def standing(profile: Profile, identity: JSON) -> list[str]:
    """The reasons that are known before any work, and that no work can mend."""
    commitment = identity["commitment"]
    reasons = (
        ("a rehearsal never qualifies", profile.kind != "qualifying"),
        ("the profile is not approved", not profile.approved),
        ("the profile's bytes changed", identity["profile_sha256"] != profile.sha256),
        ("the profile was not committed", commitment["profile_committed"] is not True),
        (
            "the commit is not older than the run",
            not commitment["committed_at"] < commitment["started_at"],
        ),
        ("the checkout was not clean", commitment["clean"] is not True),
        ("the machine is not the profile's", bool(identity["shortfalls"])),
    )
    return [reason for reason, holds in reasons if holds]


def verdict(profile: Profile, identity: JSON, records: Records, held: list[JSON]) -> list[str]:
    """Every reason this run does not qualify. Empty: it does."""
    failed = {n for n, r in records.items() if r["state"] != "done"}
    missing = [s.name for s in stages(profile) if s.name not in records]
    soaks = [
        s.name
        for s in stages(profile)
        if s.work in ("soak", "drill")
        and (
            (result := done(records, s.name)) is None
            or result["failures"]
            or broken(profile, s, result)
        )
    ]
    builds: dict[tuple[str, str, int], set[str]] = {}
    for stage in stages(profile):
        if stage.job == "seed" and (result := done(records, stage.name)):
            key = (stage.tier, stage.store, stage.seed)
            builds.setdefault(key, set()).add(result["fixture"]["sha256"])
    reasons = (
        ("a stage is missing", bool(missing)),
        ("a stage failed", bool(failed)),
        ("a stage failed and was tried again", bool(set(spoiled(records)) - failed)),
        ("a soak failed", bool(soaks)),
        ("the stores disagree on a build", any(len(found) != 1 for found in builds.values())),
        ("a ceiling was missed", not held or any(check["ok"] is not True for check in held)),
    )
    return standing(profile, identity) + [reason for reason, holds in reasons if holds]
