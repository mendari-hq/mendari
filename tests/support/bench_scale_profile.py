# SPDX-License-Identifier: Apache-2.0
"""The profile of a qualifying scale run: the machine, the ceilings and the durations, written
down and committed before the run (notes/plans/e7-qualifying-run.md).

A report carries its profile's SHA-256 and qualifies only against those exact bytes, taken from
a commit made before the run started. A profile of the kind `rehearsal` never qualifies.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from tests.support.bench_data import (
    BACKENDS,
    ROOT,
    QualifyingRecipe,
    Recipe,
    RehearsalRecipe,
    digest,
)
from tests.support.bench_scale_limits import MIB, Limits
from tests.support.e7_soak_plan import MINUTE, NS, Plan

JSON = dict[str, Any]
FORMAT = "mendari-scale-profile/1"
KINDS: dict[str, type[Recipe]] = {"qualifying": QualifyingRecipe, "rehearsal": RehearsalRecipe}
TIERS = ("pilot", "first", "last")
PATHS = ("sqlite", "direct", "pooled")
TIMED = ("engine_verify_s", "registry_verify_s", "export_verify_s", "retention_s")
PEAKS = (
    "engine_verify",
    "registry_verify",
    "export_python",
    "export_node",
    "queue",
    "retention",
    "server",
)
# The sizes a qualifying Postgres may be given. Any other setting is refused: more than one of
# them makes a commit, or the upkeep a service pays for, worth less (`fsync`, `track_counts`).
SIZED = {
    *("shared_buffers", "effective_cache_size", "work_mem", "maintenance_work_mem"),
    *("max_wal_size", "max_connections"),
}
# ADR-0041's acceptance budgets. A qualifying profile may be stricter and never looser: other
# budgets are another decision, written there and here.
BUDGETS: JSON = {
    "first": {
        "engine_verify_s": 300,
        "registry_verify_s": 300,
        "export_verify_s": 90,
        "retention_s": 120,
    },
    "last": {
        "engine_verify_s": 3000,
        "registry_verify_s": 3000,
        "export_verify_s": 900,
        "retention_s": 1200,
    },
    "growth_times": 12,
    "queue_p99_ms": 500,
    "decision_p99_ms": 750,
    "peak_mib": {
        "engine_verify": 1024,
        "registry_verify": 1024,
        "export_python": 512,
        "export_node": 2048,
        "queue": 512,
        "retention": 512,
        "server": 512,
    },
}
# The plan's, which a qualifying profile may not shorten.
HOURS, FINAL_HOURS, SEEDS = 6, 24, (41, 4101)
MAX_BYTES = 64 * 1024


def _whole(value: Any, least: int = 1) -> bool:
    return type(value) is int and least <= value < 2**40


def _keys(data: Any, *names: str) -> None:
    if not isinstance(data, dict) or set(data) != set(names):
        raise ValueError("invalid profile fields")


def _looser(given: JSON, most: JSON) -> bool:
    return any(
        _looser(given[key], value) if isinstance(value, dict) else given[key] > value
        for key, value in most.items()
    )


@dataclass(frozen=True)
class Soak:
    """One paced run. `final`: the 24-hour one, at the last size."""

    tier: str
    path: str
    seed: int
    jobs: bool
    hours: int
    final: bool = False

    @property
    def backend(self) -> str:
        return "sqlite" if self.path == "sqlite" else "postgres"

    @property
    def name(self) -> str:
        if self.final:
            return f"{self.path}-final-{self.seed}"
        return f"{self.path}-{self.seed}-jobs-{'on' if self.jobs else 'off'}"


@dataclass(frozen=True)
class Profile:
    data: JSON
    sha256: str

    @classmethod
    def read(cls, raw: bytes) -> Profile:
        if len(raw) > MAX_BYTES:
            raise ValueError("oversized profile")

        def once(pairs: list[tuple[str, Any]]) -> JSON:
            found = dict(pairs)
            if len(found) != len(pairs):
                raise ValueError("duplicate profile field")
            return found

        data = json.loads(raw, object_pairs_hook=once)
        profile = cls(data, digest(raw))
        try:
            profile._check()
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError("invalid profile") from error
        return profile

    # -- what it says --------------------------------------------------------------------------

    @property
    def kind(self) -> str:
        return str(self.data["kind"])

    @property
    def recipe(self) -> type[Recipe]:
        return KINDS[self.kind]

    @property
    def approved(self) -> bool:
        return self.data["approved"] is not None

    def events(self, tier: str) -> int:
        return int(self.data["sizes"][tier])

    def limits(self, tier: str) -> Limits:
        return Limits(**self.data["limits"][tier])

    def seeds(self, tier: str) -> list[int]:
        """The pilot only measures growth: one seed is enough for that."""
        seeds: list[int] = self.data["seeds"]
        return seeds[:1] if tier == "pilot" else seeds

    @property
    def speed(self) -> int:
        return int(self.data["soak"]["speed"])

    def soaks(self, tier: str) -> tuple[Soak, ...]:
        if tier == "pilot":
            return ()
        soak = self.data["soak"]
        runs = [
            Soak(tier, path, seed, jobs, soak["hours"])
            for path in soak["paths"]
            for seed in soak["seeds"]
            for jobs in soak["jobs"]
        ]
        if tier == "last":
            final = soak["final"]
            runs.append(Soak(tier, final["path"], final["seed"], True, final["hours"], final=True))
        return tuple(runs)

    def plan(self, soak: Soak, capacity: Any, start_ns: int = 0) -> Plan:
        """The plan's whole schedule, or the rehearsal's part of one."""
        return Plan(
            capacity,
            start_ns=start_ns,
            hours=soak.hours,
            seed=soak.seed,
            jobs=soak.jobs,
            control_minutes=self.data["soak"]["control_minutes"],
        )

    def paced_s(self, soak: Soak) -> float:
        """How long its schedule takes on the wall, without its setup and its last checks."""
        return self.plan(soak, 1).total_minutes * (MINUTE / NS) / self.speed

    # -- what it must say ----------------------------------------------------------------------

    def _check(self) -> None:
        data = self.data
        _keys(
            data,
            *("format", "name", "kind", "approved", "machine", "sizes", "backends", "seeds"),
            *("limits", "postgres", "ceilings", "soak", "stop"),
        )
        qualifying = data["kind"] == "qualifying"
        if (
            data["format"] != FORMAT
            or data["kind"] not in KINDS
            or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,63}", data["name"])
        ):
            raise ValueError("invalid profile identity")
        if data["approved"] is not None:
            _keys(data["approved"], "by", "on")
            if not qualifying or not data["approved"]["by"].strip():
                raise ValueError("invalid approval")
            date.fromisoformat(data["approved"]["on"])
        _keys(data["machine"], "system", "cpus", "memory_gib", "swap_mib", "disk_free_gib")
        if data["machine"]["system"] not in (("Linux",) if qualifying else ("Linux", "any")):
            raise ValueError("a qualifying machine runs Linux")
        if not all(_whole(data["machine"][k]) for k in ("cpus", "memory_gib", "disk_free_gib")):
            raise ValueError("invalid machine")
        if not _whole(data["machine"]["swap_mib"], 0):
            raise ValueError("invalid machine")
        _keys(data["sizes"], *TIERS)
        _keys(data["limits"], *TIERS)
        for tier in TIERS:
            self.limits(tier)
            self.recipe("engine", self.events(tier), 41)
        if not self.events("pilot") < self.events("first") < self.events("last"):
            raise ValueError("sizes must grow")
        if not (
            data["backends"] == [b for b in BACKENDS if b in data["backends"]]
            and data["backends"]
            and data["seeds"]
            and len(set(data["seeds"])) == len(data["seeds"])
        ):
            raise ValueError("invalid builds")
        for seed in data["seeds"]:
            self.recipe("engine", self.events("pilot"), seed)
        _keys(data["postgres"], "memory_mib", "settings")
        if not _whole(data["postgres"]["memory_mib"]) or not all(
            re.fullmatch(r"[a-z_]+=[A-Za-z0-9.]+", s) for s in data["postgres"]["settings"]
        ):
            raise ValueError("invalid Postgres settings")
        self._check_ceilings()
        self._check_soak()
        _keys(data["stop"], "last_hours", "headroom_percent")
        if not all(map(_whole, data["stop"].values())):
            raise ValueError("invalid stop rule")
        if qualifying and (
            [self.events(t) for t in TIERS] != list(QualifyingRecipe.sizes)
            or data["backends"] != list(BACKENDS)
            or data["seeds"] != list(SEEDS)
        ):
            raise ValueError("a qualifying profile keeps the plan's sizes, stores and seeds")
        if qualifying and {s.partition("=")[0] for s in data["postgres"]["settings"]} - SIZED:
            raise ValueError("a qualifying Postgres is given sizes alone")
        if qualifying and data["machine"]["swap_mib"]:
            raise ValueError("a qualifying machine has no swap")

    def _check_ceilings(self) -> None:
        ceilings = self.data["ceilings"]
        _keys(
            ceilings,
            *("status", "source", "first", "last", "growth_times"),
            *("queue_p99_ms", "decision_p99_ms", "peak_mib"),
        )
        if ceilings["status"] not in ("proposed", "approved") or not ceilings["source"]:
            raise ValueError("invalid ceilings")
        if (ceilings["status"] == "approved") != self.approved:
            raise ValueError("ceilings are proposed until the profile is approved")
        for tier in ("first", "last"):
            _keys(ceilings[tier], *TIMED)
        _keys(ceilings["peak_mib"], *PEAKS)
        numbers = [ceilings[k] for k in ("growth_times", "queue_p99_ms", "decision_p99_ms")]
        for group in ("first", "last", "peak_mib"):
            numbers += ceilings[group].values()
        if not all(map(_whole, numbers)):
            raise ValueError("invalid ceilings")
        if self.kind == "qualifying" and _looser(ceilings, BUDGETS):
            raise ValueError("a ceiling is looser than ADR-0041's")

    def _check_soak(self) -> None:
        soak = self.data["soak"]
        _keys(
            soak,
            *("hours", "control_minutes", "speed", "processes", "workers", "capacity_seconds"),
            *("paths", "seeds", "jobs", "final"),
        )
        _keys(soak["final"], "hours", "path", "seed")
        counted = ("hours", "speed", "processes", "workers", "capacity_seconds")
        if not all(_whole(soak[k]) for k in counted) or soak["processes"] > 64:
            raise ValueError("invalid soak")
        served = [p for p in PATHS if p in soak["paths"]]
        if (
            soak["paths"] != served
            or not served
            or not soak["seeds"]
            or any(type(j) is not bool for j in soak["jobs"])
            or len(set(soak["jobs"])) != len(soak["jobs"])
            or not soak["jobs"]
            or {*served, soak["final"]["path"]} - set(PATHS)
            or {r.backend for t in TIERS for r in self.soaks(t)} - set(self.data["backends"])
        ):
            raise ValueError("invalid soak")
        for tier in TIERS:
            for run in self.soaks(tier):
                self.plan(run, 1)
        if self.kind == "qualifying" and not (
            soak["hours"] == HOURS
            and soak["final"]["hours"] == FINAL_HOURS
            and soak["control_minutes"] is None
            and soak["speed"] == 1
            and soak["paths"] == list(PATHS)
            and soak["seeds"] == list(SEEDS)
            and soak["jobs"] == [True, False]
            and soak["processes"] >= 2
            and soak["capacity_seconds"] >= 60
        ):
            raise ValueError("a qualifying soak keeps the plan's whole schedule")


# -- whether it was there before the run -------------------------------------------------------


def _git(*args: str) -> bytes:
    return subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=ROOT,
        env={"PATH": os.environ.get("PATH", os.defpath), "HOME": os.environ.get("HOME", "/")},
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout


def commitment(profile: Profile, path: Path, *, now: float | None = None) -> JSON:
    """The checkout's commit, whether the profile's bytes are that commit's own file, and
    whether the commit was made before now. Never raises for an uncommitted profile: the
    report says so and cannot qualify."""
    now = time.time() if now is None else now
    commit = _git("rev-parse", "HEAD").decode().strip()
    when = int(_git("show", "--no-patch", "--format=%ct", commit))
    try:
        kept = _git("show", f"{commit}:{path.resolve().relative_to(ROOT).as_posix()}")
    except (subprocess.CalledProcessError, ValueError):
        kept = b""
    dirty = bool(_git("status", "--porcelain", "--untracked-files=normal").strip())
    return {
        "commit": commit,
        "committed_at": when,
        "started_at": int(now),
        "profile_committed": bool(kept) and digest(kept) == profile.sha256,
        "clean": not dirty,
    }


def host(folder: Path) -> JSON:
    """This machine as the profile names one, read again around every stage."""
    memory = swap = 0
    info = Path("/proc/meminfo")
    if info.exists():
        rows = dict(line.split(":", 1) for line in info.read_text().splitlines())
        memory, swap = (int(rows[k].split()[0]) * 1024 for k in ("MemTotal", "SwapTotal"))
    else:
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    affinity = getattr(os, "sched_getaffinity", None)
    cpus = len(affinity(0)) if affinity else os.cpu_count() or 1
    return {
        "system": platform.system(),
        "release": platform.release(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "cpus": cpus,
        "memory_bytes": memory,
        "swap_bytes": swap,
        "disk_bytes": shutil.disk_usage(folder).total,
        "disk_free_bytes": shutil.disk_usage(folder).free,
    }


def machine(folder: Path) -> JSON:
    """The same, with what one small durable write costs (`fsync_ms`)."""
    took = []
    probe = folder / "fsync.probe"
    with probe.open("wb") as file:
        for _ in range(50):
            start = time.perf_counter_ns()
            file.write(bytes(4096))
            file.flush()
            os.fsync(file.fileno())
            took.append((time.perf_counter_ns() - start) / 1e6)
    probe.unlink()
    return {**host(folder), "fsync_ms": sorted(took)[len(took) // 2]}


def shortfalls(profile: Profile, found: JSON) -> list[str]:
    """What this host lacks of the machine the profile names."""
    wanted = profile.data["machine"]
    gib = 1024 * MIB
    return [
        name
        for name, short in (
            ("system", wanted["system"] not in ("any", found["system"])),
            ("cpus", found["cpus"] < wanted["cpus"]),
            # A 32 GiB machine shows a little less than that to its programs.
            ("memory", found["memory_bytes"] < wanted["memory_gib"] * gib * 15 // 16),
            ("swap", found["swap_bytes"] > wanted["swap_mib"] * MIB),
            ("disk", found["disk_free_bytes"] < wanted["disk_free_gib"] * gib),
        )
        if short
    ]


def moved(profile: Profile, first: JSON, now: JSON) -> list[str]:
    """What sets this machine apart from the one the run began on. A figure is compared with one
    of another size, so a larger machine is no better than a smaller. The disk's free part is the
    run's own to fill, and each stage asks for it (`Guard.preflight`)."""
    lacks = [name for name in shortfalls(profile, now) if name != "disk"]
    other = {
        "system": first["system"] != now["system"] or first["arch"] != now["arch"],
        "cpus": first["cpus"] != now["cpus"],
        # A kernel keeps a little more or less for itself from one start to the next.
        "memory": abs(first["memory_bytes"] - now["memory_bytes"]) > first["memory_bytes"] // 16,
        "disk": first["disk_bytes"] != now["disk_bytes"],
    }
    return sorted({*lacks, *(name for name, differs in other.items() if differs)})
