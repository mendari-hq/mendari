# SPDX-License-Identifier: Apache-2.0
"""Run a scale profile's whole schedule, unattended, in a work folder it can be stopped in.

Every stage's record is written once, whole, as it ends. A run started again on the same folder
keeps what is done, cleans what the stop cut short and does that stage again, on the same
machine only. A stage that failed stays failed, with every attempt kept, until it is asked for
again by name of `--retry-failed`, and a failure that may be the product's keeps the run from
qualifying whatever a later attempt shows. Before the last size the stop rule reckons, from what
was measured, how long that size will take, and refuses to go on past the profile's hours, then
and before each of its stages.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Any

from tests.support import bench_data as bench
from tests.support import bench_scale_soak as soak
from tests.support.bench_data import ROOT, digest, encoded
from tests.support.bench_scale_judge import (
    HOURS,
    STOP,
    TYPESCRIPT,
    Stage,
    broken,
    checks,
    done,
    forecast,
    overrun,
    refusals,
    stages,
    standing,
    tried_again,
    verdict,
)
from tests.support.bench_scale_limits import MIB, Guard, Stopped
from tests.support.bench_scale_profile import Profile, commitment, host, machine, moved, shortfalls
from tests.support.bench_scale_store import (
    Databases,
    Files,
    Server,
    Store,
    borrowed,
    clear,
    summary,
    targets,
    watched,
)
from tests.support.child_env import measured

JSON = dict[str, Any]
FORMAT = "mendari-scale-run/1"
LOCK_SECONDS = 10
MACHINE_CODES = {"done": 0, "failed": 1, "refused": 2, "stopped": 3, "interrupted": 75}


def sources() -> JSON:
    """The engine, the fixtures, and every helper a stage or its judge runs."""
    helpers = {
        path.relative_to(ROOT).as_posix(): digest(path.read_bytes())
        for folder in ("tests/support", "scripts")
        for path in sorted((ROOT / folder).glob("*.py"))
    }
    return {**bench.sources(), "support_sha256": digest(encoded(helpers))}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _keep(path: Path, data: JSON) -> None:
    """Whole or not at all, whatever stops this process or the machine."""
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f".{path.name}.draft")
    with draft.open("wb") as file:
        file.write(encoded(data) + b"\n")
        file.flush()
        os.fsync(file.fileno())
    draft.replace(path)
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


class Work:
    """One run's folder: what it is, each stage's record, and its databases."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder.resolve()
        self.stores = self.folder / "stores"
        self.identity_path = self.folder / "run.json"
        self.held: tuple[int, ...] = ()

    def record_path(self, name: str) -> Path:
        return self.folder / "stages" / f"{name.replace('/', '.')}.json"

    def records(self, profile: Profile) -> dict[str, JSON]:
        found = {}
        for stage in stages(profile):
            path = self.record_path(stage.name)
            if path.exists():
                record = json.loads(path.read_bytes())
                if record["stage"] != stage.name:
                    raise ValueError("a record of another stage")
                if record["state"] != "started":
                    found[stage.name] = record
        return found

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Two runners in one folder would each clean the other's work. Each worker holds the lock
        too, so one whose runner was killed outright is waited for until it has ended."""
        self.folder.mkdir(parents=True, exist_ok=True)
        with (self.folder / "lock").open("w") as file:
            for left in range(10 * LOCK_SECONDS, -1, -1):
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not left:
                        raise ValueError("another run holds this folder") from None
                    time.sleep(0.1)
            self.held = (file.fileno(),)
            yield

    def identity(self, profile: Profile, path: Path) -> JSON:
        """What this folder's run is. Written at its first start, and the same ever after."""
        if not self.identity_path.exists():
            if any(p.name != "lock" for p in self.folder.iterdir()):
                raise ValueError("the work folder is not empty and holds no run")
            found = machine(self.folder)
            made: JSON = {
                "format": FORMAT,
                "run": secrets.token_hex(6),
                "profile_path": path.resolve().relative_to(ROOT).as_posix()
                if path.resolve().is_relative_to(ROOT)
                else path.name,
                "profile_sha256": profile.sha256,
                "profile": profile.data,
                "commitment": commitment(profile, path),
                "sources": sources(),
                "machine": found,
                "shortfalls": shortfalls(profile, found),
                "started_utc": _now(),
                "resumed": [],
            }
            # Days of a rented machine are not spent on a run that cannot qualify. A rehearsal
            # makes no such claim.
            never = standing(profile, made) if profile.kind == "qualifying" else []
            if never:
                lacks = f" ({', '.join(made['shortfalls'])})" if made["shortfalls"] else ""
                raise ValueError(f"it could never qualify: {'; '.join(never)}{lacks}")
            self.stores.mkdir()
            _keep(self.identity_path, made)
            return made
        kept: JSON = json.loads(self.identity_path.read_bytes())
        if kept["format"] != FORMAT or kept["profile_sha256"] != profile.sha256:
            raise ValueError("this folder's run has another profile")
        if kept["sources"] != sources():
            raise ValueError("the code changed since this run began")
        # What was measured on one machine is not carried on with on another. Nothing has been
        # measured here yet, so a run refused for this goes on once it is put right.
        now = machine(self.folder)
        other = moved(profile, kept["machine"], now)
        if other:
            raise ValueError(f"not the machine this run began on ({', '.join(other)})")
        found = commitment(profile, path)
        if profile.kind == "qualifying" and not (
            found["commit"] == kept["commitment"]["commit"]
            and found["profile_committed"]
            and found["clean"]
        ):
            raise ValueError("not the clean checkout this run began with")
        kept["resumed"].append({"at_utc": _now(), "machine": now, "commitment": found})
        _keep(self.identity_path, kept)
        return kept


def _say(**event: Any) -> None:
    print(encoded({"at": _now(), **event}).decode(), file=sys.stderr, flush=True)


class Runner:
    def __init__(self, profile: Profile, path: Path, work: Work, *, retry: bool = False) -> None:
        self.profile, self.path, self.work, self.retry = profile, path, work, retry
        self.identity: JSON = {}
        self.records: dict[str, JSON] = {}
        self.server: Server | None = None

    # -- the schedule --------------------------------------------------------------------------

    def run(self, until: str | None = None) -> str:
        """`done`, `failed` or `stopped`. `until`: the last size to run, for one at a time."""
        with self.work.locked():
            self.identity = self.work.identity(self.profile, self.path)
            self.records = self.work.records(self.profile)
            try:
                return self._all(until)
            finally:
                if self.server is not None:
                    self.server.stop()
                self.report()

    def _all(self, until: str | None) -> str:
        state = "done"
        for stage in stages(self.profile):
            if until and stage.tier not in ("", *("pilot", "first", "last")[: 1 + _order(until)]):
                break
            record = self.records.get(stage.name)
            again = record is not None and record["state"] != "done" and self.retry
            if record is not None and not again and stage.name != STOP:
                if self._refused(stage.name):
                    return "stopped"
                state = state if record["state"] == "done" else "failed"
                continue
            if stage.name == STOP and record is not None and record["state"] == "done":
                continue
            unmet = [n for n in stage.needs if done(self.records, n) is None]
            if unmet:
                _say(stage=stage.name, state="skipped", needs=unmet)
                state = "failed"
                continue
            if self._attempt(stage):
                continue
            state = "failed"
            if self._refused(stage.name):
                return "stopped"
        return state

    def _refused(self, name: str) -> bool:
        """Whether this stage's record is the stop rule's own refusal, before or within a size."""
        record = self.records[name]
        failed = record["state"] == "failed"
        return failed and (name == STOP or record["reason"]["code"] == HOURS)

    def _spent(self) -> float:
        """Hours on the wall since the last size was let start, however often it stopped since."""
        began = datetime.fromisoformat(self.records[STOP]["ended_utc"])
        return (datetime.fromisoformat(_now()) - began).total_seconds() / 3600

    def _unchanged(self) -> None:
        """Before a stage and after it: the code, and the machine, are the run's own."""
        if sources() != self.identity["sources"]:
            raise Stopped("sources-changed")
        if moved(self.profile, self.identity["machine"], host(self.work.folder)):
            raise Stopped("machine-changed")

    def _attempt(self, stage: Stage) -> bool:
        path = self.work.record_path(stage.name)
        earlier: list[JSON] = []
        if path.exists():
            before = json.loads(path.read_bytes())
            earlier = [*before.pop("attempts", []), {k: v for k, v in before.items()}]
            for attempt in earlier:
                attempt.pop("result", None)
        record: JSON = {"stage": stage.name, "state": "started", "began_utc": _now()}
        _keep(path, {**record, "attempts": earlier})
        _say(stage=stage.name, state="started", attempt=len(earlier) + 1)
        guard = Guard(self.work.folder, self._limits(stage), self.work.held)
        start = time.monotonic()
        try:
            self._unchanged()
            if stage.tier == "last" and stage.name != STOP:
                past = overrun(self.profile, self.records, self._spent())
                if past:
                    raise Past(past)
            result = self._work(stage, guard)
            wrong = broken(self.profile, stage, result)
            if wrong:
                # First: a machine that changed as well does not excuse what was found.
                record["result"] = result
                raise Broken(wrong)
            self._unchanged()
            record["result"] = result
            record["state"] = "done"
        except (KeyboardInterrupt, SystemExit):
            # Left as started: the next start cleans what it made and does it again.
            raise
        except Exception as error:
            record.update(state="failed", reason=_reason(error))
        record.update(
            seconds=round(time.monotonic() - start, 3),
            ended_utc=_now(),
            observed=guard.observations(),
            attempts=earlier,
        )
        _keep(path, record)
        self.records[stage.name] = record
        _say(
            stage=stage.name,
            state=record["state"],
            seconds=record["seconds"],
            **({"reason": record["reason"]} if "reason" in record else {}),
        )
        return record["state"] == "done"

    def _limits(self, stage: Stage) -> Any:
        limits = self.profile.limits(stage.tier or "pilot")
        if stage.soak is not None:
            paced = int(self.profile.paced_s(stage.soak))
            limits = replace(limits, worker_seconds=limits.worker_seconds + paced)
        if stage.work == "drill":
            limits = replace(limits, worker_seconds=limits.worker_seconds + soak.DRILL_S)
        if stage.tier == "last" and stage.name != STOP:
            # No worker outlasts the hours that are left of the last size's.
            left = int(3600 * (self.profile.data["stop"]["last_hours"] - self._spent()))
            limits = replace(limits, worker_seconds=max(1, min(limits.worker_seconds, left)))
        return limits

    # -- a stage -------------------------------------------------------------------------------

    def _work(self, stage: Stage, guard: Guard) -> JSON:
        if stage.work == "stop":
            return self._stop_rule()
        if stage.work == "typescript":
            folder = self.work.folder / TYPESCRIPT
            clear(folder)
            return bench.build_typescript(folder, guard)
        if stage.work == "cleanup":
            return self._cleanup(stage)
        store = self._store(stage, guard)
        with watched(guard, store):
            guard.preflight()
            if stage.work == "job":
                return self._job(stage, store, guard)
            return self._service(stage, store, guard)

    def _postgres(self) -> Server:
        if self.server is None:
            wanted = self.profile.data["postgres"]
            server = Server(
                self.identity["run"], self.work.folder, wanted["memory_mib"], wanted["settings"]
            )
            server.start()
            self.server = server
        return self.server

    def _root(self, stage: Stage) -> Path:
        store = stage.store or "engine"
        return self.work.stores / f"{stage.tier}-{stage.backend}-{store}-{stage.seed}"

    def _store(self, stage: Stage, guard: Guard) -> Store:
        """An engine's or a registry's build, or the mounted pair's clones."""
        root = self._root(stage) if stage.work == "job" else self._pair(stage)
        root.mkdir(parents=True, exist_ok=True)
        if stage.backend == "sqlite":
            return Files(root)
        prefix = root.name.replace("-", "_").replace("postgres_", "")
        return Databases(self._postgres(), prefix, guard.limits.worker_seconds)

    def _pair(self, stage: Stage) -> Path:
        return self.work.stores / f"{stage.tier}-{stage.backend}-mounted"

    def _job(self, stage: Stage, store: Store, guard: Guard) -> JSON:
        """One job of `bench_data`, exactly as the engineering harness runs it."""
        root = self._root(stage)
        recipe = self.profile.recipe(stage.store, self.profile.events(stage.tier), stage.seed)
        stem = stage.name.rpartition("/")[0]
        report: JSON = {
            "backend": stage.backend,
            "paths": list(bench.PATHS if stage.backend == "postgres" else bench.PATHS[:1]),
            "measurements": {},
        }
        store.drop(stage.job)
        clear(root / stage.job)
        if stage.store == "engine":
            report["typescript"] = done(self.records, TYPESCRIPT)
            link = root / TYPESCRIPT
            if not link.is_symlink():
                link.symlink_to(self.work.folder / TYPESCRIPT)
        if stage.job != "seed":
            seed = done(self.records, f"{stem}/seed")
            assert seed is not None  # the schedule holds what a stage needs
            report["fixture"], report["measurements"]["seed"] = seed["fixture"], seed["stats"]
        stats = bench._measure(
            recipe, report, stage.job, root, targets(store, guard), guard, borrowed(store)
        )
        result: JSON = {"stats": stats}
        if stage.job == "seed":
            result["fixture"] = report["fixture"]
        return result

    def _service(self, stage: Stage, store: Store, guard: Guard) -> JSON:
        """The mounted pair, or a clone of it under real servers, in one worker process."""
        seed = done(self.records, f"{stage.tier}/{stage.backend}/engine-{stage.seed}/seed")
        engine_seed = stage.seed
        if stage.work == "soak":
            engine_seed = self.profile.seeds(stage.tier)[0]
            seed = done(self.records, f"{stage.tier}/{stage.backend}/engine-{engine_seed}/seed")
        assert seed is not None
        name = {"mount": "mounted", "drill": "drill", "soak": "soak"}[stage.work]
        folder = self._pair(stage) / name
        store.drop(name)
        clear(folder)
        folder.mkdir(parents=True)
        events = self.profile.events(stage.tier)
        request: JSON = {
            "work": stage.work,
            "kind": self.profile.recipe.__name__,
            "engine": [events, engine_seed],
            "registry": [events, soak.REGISTRY_SEED],
            "folder": str(folder),
            "cuts": [seed["fixture"]["cut_utc"], None],
        }
        if stage.work == "mount":
            self._borrow_seed(stage, store, engine_seed, guard)
            request["target"] = store.url(name)
        else:
            mounted = done(self.records, f"{stage.tier}/{stage.backend}/mount")
            assert mounted is not None
            (folder / TYPESCRIPT).symlink_to(self.work.folder / TYPESCRIPT)
            request["target"] = store.create(name, "mounted", guard)
            request["cuts"][1] = mounted["registry"]["cut_utc"]
            request.update(self._asked(stage, store, guard))
            request["fixture"] = seed["fixture"]
            request["registry_fixture"] = mounted["registry"]
        try:
            result = self._child(request, folder, guard)
            if stage.work == "mount":
                store.settle(name)
            return result
        finally:
            if stage.work == "mount":
                clear(folder)
            else:
                store.drop(name)
                self._keep_logs(stage, folder)

    def _asked(self, stage: Stage, store: Store, guard: Guard) -> JSON:
        given = self.profile.data["soak"]
        run = stage.soak
        guard.check()  # with the clone in place: what is left is the soak's
        limits = guard.limits
        left = limits.scratch_mib * MIB - guard.peak_scratch
        free = (guard.min_free or 0) - limits.reserve_mib * MIB
        pooled = store.pooled("soak") if run is not None and run.path == "pooled" else None
        return {
            "pooled": pooled,
            "processes": given["processes"],
            "jobs": run.jobs if run else True,
            "hours": run.hours if run else given["hours"],
            "seed": run.seed if run else stage.seed,
            "workers": given["workers"],
            "capacity_seconds": given["capacity_seconds"],
            "speed": given["speed"],
            "control_minutes": given["control_minutes"],
            "reserve_bytes": limits.reserve_mib * MIB,
            "room_bytes": max(0, min(left, free)),
            "verifier_seconds": limits.worker_seconds,
            "drain_seconds": min(3600, limits.worker_seconds // 4),
        }

    def _borrow_seed(self, stage: Stage, store: Store, seed: int, guard: Guard) -> None:
        """The mounted pair starts as a copy of the engine's kept seed, from another store."""
        root = self.work.stores / f"{stage.tier}-{stage.backend}-engine-{seed}"
        if isinstance(store, Files):
            linked = Files(root)
            made = Path(linked.create("mounted", "seed", guard))
            made.replace(store.url("mounted"))
            return
        source = f"{root.name.replace('-', '_').replace('postgres_', '')}_seed"
        store.create("mounted", source, guard, own=False)

    def _child(self, request: JSON, folder: Path, guard: Guard) -> JSON:
        environment = {
            "HOME": str(folder),
            "TMPDIR": str(folder),
            "TZ": "UTC",
            "PYTHONHASHSEED": "0",
            "PYTHONUTF8": "1",
            "PYTHONPATH": str(ROOT / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        output = guard.run(
            [sys.executable, "-c", "from tests.support.bench_scale_soak import _worker; _worker()"],
            cwd=ROOT,
            env=measured(environment),
            request=encoded(request),
        )
        if len(output) > soak.MAX_BYTES:
            raise Stopped("oversized-measurement")
        result: JSON = json.loads(output)
        if "worker_failed" in result:
            raise ServiceFailure(result["worker_failed"])
        return result

    def _keep_logs(self, stage: Stage, folder: Path) -> None:
        """The servers' own words stay on this machine, beside the run and out of the report."""
        kept = self.work.folder / "logs" / stage.name.replace("/", ".")
        clear(kept)
        kept.mkdir(parents=True)
        for name in (
            *folder.glob("*.log"),
            *folder.glob("progress.jsonl"),
            *folder.glob("driven.*"),
        ):
            shutil.copyfile(name, kept / name.name)
        clear(folder)

    def _cleanup(self, stage: Stage) -> JSON:
        """One size and store done: its databases go, its records stay."""
        failed = [
            name
            for name, record in self.records.items()
            if name.startswith(f"{stage.tier}/{stage.backend}/") and record["state"] == "failed"
        ]
        if failed:
            # Kept for `--retry-failed`, and for whoever looks into it.
            raise Stopped("kept-for-a-failed-stage")
        before = shutil.disk_usage(self.work.folder).free
        if stage.backend == "postgres":
            server = self._postgres()
            listed = server._psql("SELECT datname FROM pg_database").splitlines()
            for name in listed:
                if name.startswith(f"{stage.tier}_"):
                    server._psql(f'DROP DATABASE "{name}" WITH (FORCE)', timeout=3600)
        for folder in self.work.stores.glob(f"{stage.tier}-{stage.backend}-*"):
            clear(folder)
        return {"freed_bytes": max(0, shutil.disk_usage(self.work.folder).free - before)}

    def _stop_rule(self) -> JSON:
        guess = forecast(self.profile, self.records)
        free = shutil.disk_usage(self.work.folder).free
        reasons = refusals(self.profile, self.records, guess, free)
        if reasons:
            raise Refused(reasons, guess)
        return guess

    # -- the report ----------------------------------------------------------------------------

    def report(self) -> JSON:
        data = assemble(self.profile, self.identity, self.records, self.work)
        data["containers"] = summary(self.server)
        _keep(self.work.folder / "report.json", data)
        return data


class Refused(Stopped):
    def __init__(self, reasons: list[str], guess: JSON) -> None:
        super().__init__("stop-rule")
        self.detail = {"refused": reasons, "forecast": guess}


class Past(Stopped):
    def __init__(self, detail: JSON) -> None:
        super().__init__(HOURS)
        self.detail = detail


class Broken(Stopped):
    """A soak or a drill that ran to its end and found something wrong. Its result is kept."""

    def __init__(self, failures: list[str]) -> None:
        super().__init__("failures-found")
        self.detail = {"failures": failures}


class ServiceFailure(Stopped):
    def __init__(self, detail: JSON) -> None:
        super().__init__("worker-failed")
        self.detail = detail


def _reason(error: Exception) -> JSON:
    """Fixed words and places. Never an error's own text, which could hold an address."""
    if isinstance(error, bench.WorkerFailure):
        return {"code": str(error), "at": error.diagnostic}
    if isinstance(error, Refused | Past | Broken | ServiceFailure):
        return {"code": str(error), "at": error.detail}
    if isinstance(error, Stopped):
        return {"code": str(error)}
    return {"code": "stage-failed", "at": soak.location(error)}


def _order(tier: str) -> int:
    return ("pilot", "first", "last").index(tier)


def _brief(result: JSON) -> JSON:
    """A stage's result without its raw timings and its minutes, which its own record keeps."""

    def short(value: Any, key: str = "") -> Any:
        if key in ("values_ms", "minutes", "windows"):
            return len(value)
        if isinstance(value, dict):
            return {k: short(v, k) for k, v in value.items() if k not in ("totals", "modes")}
        return value

    brief: JSON = short(result)
    return brief


def assemble(profile: Profile, identity: JSON, records: dict[str, JSON], work: Work) -> JSON:
    held = checks(profile, records)
    reasons = verdict(profile, identity, records, held)
    return {
        **identity,
        "ended_utc": _now(),
        "qualifying": not reasons,
        "not_qualifying_because": reasons,
        "ceilings_status": profile.data["ceilings"]["status"],
        "tried_again": tried_again(records),
        "checks": held,
        "stages": {
            name: {
                **{k: v for k, v in record.items() if k not in ("result", "stage")},
                "record_sha256": digest(work.record_path(name).read_bytes()),
                **({"result": _brief(record["result"])} if "result" in record else {}),
            }
            for name, record in records.items()
        },
    }


def check(folder: Path) -> JSON:
    """The verdict again, from the kept records, against what the report says."""
    work = Work(folder)
    identity = json.loads(work.identity_path.read_bytes())
    report: JSON = json.loads((work.folder / "report.json").read_bytes())
    raw = (ROOT / identity["profile_path"]).read_bytes()
    profile = Profile.read(raw)
    made = assemble(profile, identity, work.records(profile), work)
    for data in (made, report):
        data.pop("ended_utc", None)
        data.pop("containers", None)
    if json.loads(encoded(made)) != report:
        raise ValueError("the report is not its records'")
    return report


def outline(profile: Profile) -> JSON:
    """What a run of this profile holds, and the hours its schedule alone takes."""
    listed = stages(profile)
    runs = [s for s in listed if s.soak is not None]
    paced = {
        tier: sum(profile.paced_s(s.soak) for s in runs if s.soak and s.tier == tier) / 3600
        for tier in ("first", "last")
    }
    return {
        "profile": profile.data["name"],
        "kind": profile.kind,
        "sha256": profile.sha256,
        "approved": profile.approved,
        "stages": len(listed),
        "soaks": len(runs),
        "paced_hours": paced,
        "last_hours_at_most": profile.data["stop"]["last_hours"],
    }


# -- the command -------------------------------------------------------------------------------


def _interrupt(number: int, frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    verbs = parser.add_subparsers(dest="verb", required=True)
    for verb, about in (
        ("run", "start the profile's schedule, or go on with it"),
        ("plan", "what a profile asks, without starting anything"),
        ("check", "judge a finished run's records again"),
        ("clean", "remove a run's containers and databases; its records stay"),
    ):
        sub = verbs.add_parser(verb, help=about, allow_abbrev=False)
        if verb in ("run", "plan"):
            sub.add_argument("--profile", type=Path, required=True)
        if verb != "plan":
            sub.add_argument("--work", type=Path, required=True)
        if verb == "run":
            sub.add_argument("--retry-failed", action="store_true")
            sub.add_argument("--until", choices=("pilot", "first", "last"))
    args = parser.parse_args(argv)
    if args.verb == "run" and any(key.startswith(bench.SETTINGS) for key in os.environ):
        parser.exit(2, "Refusing inherited deployment or database settings. Use a clean shell.\n")
    handlers: dict[str, Callable[[], int]] = {
        "run": lambda: _run(args),
        "plan": lambda: _print(outline(Profile.read(args.profile.read_bytes()))),
        "check": lambda: _print(_verdict_of(check(args.work))),
        "clean": lambda: _clean(args.work),
    }
    try:
        return handlers[args.verb]()
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        what = str(error) if isinstance(error, ValueError) else type(error).__name__
        print(f"refused: {what}", file=sys.stderr)
        return MACHINE_CODES["refused"]


def _print(data: JSON) -> int:
    print(json.dumps(data, indent=2, sort_keys=True))
    return int(data.get("qualifying") is False)


def _verdict_of(report: JSON) -> JSON:
    missed = [c for c in report["checks"] if not c["ok"]]
    return {
        "qualifying": report["qualifying"],
        "not_qualifying_because": report["not_qualifying_because"],
        "ceilings": f"{len(report['checks']) - len(missed)} of {len(report['checks'])} held",
        "missed": [c for c in missed if c["value"] is not None],
        "not_measured": sum(c["value"] is None for c in missed),
        "soaks_failed": {
            name: record["result"]["failures"]
            for name, record in report["stages"].items()
            if record.get("result", {}).get("failures")
        },
        "tried_again": report["tried_again"],
        "failed": {n: r["reason"] for n, r in report["stages"].items() if r["state"] == "failed"},
    }


def _run(args: argparse.Namespace) -> int:
    profile = Profile.read(args.profile.read_bytes())
    work = Work(args.work)
    signal.signal(signal.SIGTERM, _interrupt)
    signal.signal(signal.SIGHUP, _interrupt)
    runner = Runner(profile, args.profile, work, retry=args.retry_failed)
    try:
        state = runner.run(args.until)
    except KeyboardInterrupt:
        print("interrupted: the same command goes on from here", file=sys.stderr)
        return MACHINE_CODES["interrupted"]
    report = json.loads((work.folder / "report.json").read_bytes())
    print(json.dumps(_verdict_of(report), indent=2, sort_keys=True))
    if state == "done" and profile.kind == "qualifying" and not report["qualifying"]:
        state = "failed"
    return MACHINE_CODES[state]


def _clean(folder: Path) -> int:
    work = Work(folder)
    identity = json.loads(work.identity_path.read_bytes())
    with work.locked():
        if "postgres" in identity["profile"]["backends"]:
            Server(identity["run"], work.folder, 1, ()).remove()
        clear(work.stores)
        (work.folder / "postgres.secret").unlink(missing_ok=True)
    return 0
