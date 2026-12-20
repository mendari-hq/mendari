# SPDX-License-Identifier: Apache-2.0
"""The soak of a qualifying run: one worker process for each piece of it.

`mount` adds a registry's history beside an engine's, in one database. `drill` tries each fault
once on real servers, before hours are spent on a schedule that needs them. `soak` measures what
the servers complete flat out, then offers 60% of it for the profile's whole schedule
(`e7_soak_plan.Plan`), and ends by checking every row, both chains and the export. `job` is one
maintenance job beside the servers.
"""

from __future__ import annotations

import base64
import json
import math
import os
import signal
import sys
import threading
import time
from collections import Counter
from contextlib import closing
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mendari import AuditStore
from mendari.core import failpoints, tenancy
from mendari.core.phi import PhiPolicy, key_id
from mendari.hub.registry import RegistryStore
from mendari.providers.base import Metered
from tests.support import bench_data as bench
from tests.support import bench_data_fixture as base
from tests.support.bench_data import JSON, elapsed, encoded, peak_bytes
from tests.support.bench_data_fixture import Scenario, require
from tests.support.bench_mounted_fixture import BUCKET, NOW_MS, _seed, settings_for
from tests.support.bench_scale_limits import follow_parent
from tests.support.bench_scale_service import FAULTS_ARE, Paced, Service, _Fault, agreed
from tests.support.e7_soak_driver import drive
from tests.support.e7_soak_plan import FAULTS, NS, Offer, Plan

MAX_BYTES = 64 * 1024 * 1024  # a day of minutes, each an aggregate; no record of a request
REGISTRY_SEED = 4101
CALLERS = 16  # flat out, to find what the servers complete
HEADROOM = Fraction(5, 4)  # the plan's, on the disk a soak is expected to fill
DRILL_S = len(FAULTS) * 2 * 60  # each fault's own minute of the plan and the one before it


class Unfit(ValueError):
    """A soak that its machine cannot hold to the end, known before its hours are spent."""

    def __init__(self, detail: JSON) -> None:
        super().__init__("the soak would not fit")
        self.detail = detail


def preflight(plan: Plan, requests: int, grown: int, room: int) -> JSON:
    """What the whole schedule will store, at the bytes each request stored flat out. Raises
    where that, with its headroom, is more than the room there is."""
    due = sum(plan.minute(i).count for i in range(plan.total_minutes))
    found = {
        "requests": due,
        "bytes_each": round(grown / requests),
        "needed_bytes": math.ceil(Fraction(max(0, grown) * due, requests) * HEADROOM),
        "room_bytes": room,
    }
    if found["needed_bytes"] > room:
        raise Unfit(found)
    return found


def _scenarios(request: JSON) -> tuple[Scenario, Scenario]:
    kind = bench.RECIPES[request["kind"]]
    made = []
    for profile, cut in zip(bench.PROFILES, request["cuts"], strict=True):
        scenario = Scenario(kind(profile, *request[profile]))
        if cut is not None:
            scenario.now = datetime.fromisoformat(cut)
        made.append(scenario)
    return made[0], made[1]


# -- mount -------------------------------------------------------------------------------------


def _mount(request: JSON, folder: Path) -> JSON:
    """The registry's own history in the engine's database, as one installation keeps both."""
    engine, registry = _scenarios(request)
    target = request["target"]
    start = time.perf_counter_ns()
    with patch.dict(os.environ, settings_for(engine, registry, initial=True)):
        with engine.open(target) as store:
            store.rate_take(BUCKET, 1, 1, NOW_MS)
        manifest, stats = _seed(registry, target, folder, first=False)
    with engine.open(target, read_only=True) as store:
        storage = base._storage(store, target)
    return {
        "registry": {k: manifest[k] for k in ("events", "head", "checkpoint", "cut_utc")},
        "storage": storage,
        "elapsed_ms": elapsed(start),
        **stats,
    }


# -- one job beside the servers ----------------------------------------------------------------


def _dying(commits: int) -> Any:
    """Kill this process as it makes this commit, so that part of the work is done and kept."""
    seen = 0

    def hit(name: str, context: Any) -> None:
        nonlocal seen
        seen += 1
        if seen == commits:
            os.kill(os.getpid(), signal.SIGKILL)

    # On Postgres a write goes with its commit in one round trip, on SQLite in two steps.
    return failpoints.install({"db.commit.sent": hit, "db.commit.after": hit})


def _stopping() -> Any:
    """Stop this process (`SIGSTOP`) once, where its write of the usage row has left: with its
    `COMMIT` on Postgres, in process on SQLite. A statement sent alone would stop there too,
    its row held, which is what the score would then see."""
    writing = stopped = False

    def about(name: str, context: Any) -> None:
        nonlocal writing
        writing = writing or "usage_ledger" in context["sql"]

    def left(name: str, context: Any) -> None:
        nonlocal stopped
        if writing and not stopped:
            stopped = True
            os.kill(os.getpid(), signal.SIGSTOP)

    sent = ("db.statement.after", "db.commit.sent", "db.commit.after")
    return failpoints.install({"db.statement.before": about, **dict.fromkeys(sent, left)})


def _usage(store: AuditStore) -> JSON:
    """Add one call to the row each of the hot owner's decisions adds to, and stop there."""
    rows = [row for row in store.usage_ledger("e7-00") if row["purpose"] == "decision"]
    require(rows, "no row to stall")
    with tenancy.acting_for("e7-00"), _stopping():
        store.add_usage("decision", {rows[-1]["provider_type"]: Metered(calls=1)})
    return {"calls": 1}


def _job(request: JSON) -> JSON:
    engine, _ = _scenarios(request)
    new = base64.b64decode(request["new_key"])
    phi = PhiPolicy(
        mode="encrypt", key=new, hash_key=engine.phi.hash_key, read_keys=(engine.phi.key,)
    )
    target, name = request["target"], request["job"]
    start = time.perf_counter_ns()
    result: JSON
    if name == "verification":
        with AuditStore(target, phi=phi, read_only=True) as store:
            checked = store.verify(notes=True)
        with RegistryStore(target, read_only=True) as peer:
            other = peer.verify()
        ok = checked["ok"] and not checked.get("order") and other["ok"]
        ok = bool(ok and checked["notes"]["unchecked"] == 0)
        result = {"events": checked["events"], "registry_events": other["events"]}
    elif name == "retention":
        with AuditStore(target, phi=phi) as store:
            swept = store.purge(request["days"], source="schedule")
        ok, result = True, {"inputs": int(swept.get("inputs", 0))}
    elif name == "usage":
        with AuditStore(target, phi=phi) as store:
            ok, result = True, _usage(store)
    elif name == "rotation":
        with AuditStore(target, phi=phi) as store:
            if request["dies"]:
                with _dying(4):  # the first is the rotation's own start, the rest re-sealed values
                    moved = store.rotate_phi(to=key_id(new))
            else:
                moved = store.rotate_phi(to=key_id(new))
        ok = not moved.get("unopenable")
        result = {k: v for k, v in moved.items() if type(v) is int}
    else:
        with AuditStore(target, phi=phi) as store:
            made = store.record_checkpoint(signer=engine.signer("checkpoint"))
        with RegistryStore(target) as peer:
            statement = peer.checkpoint()
        ok, result = bool(made["ok"] and statement["head"]), {"events": made["events"]}
    return {
        "ok": ok,
        "elapsed_ms": round(elapsed(start), 1),
        "peak_rss_bytes": peak_bytes(),
        **result,
    }


# -- the servers -------------------------------------------------------------------------------


def _service(request: JSON, folder: Path) -> Service:
    engine, registry = _scenarios(request)
    return Service(
        request["target"],
        request["pooled"] or request["target"],
        engine,
        registry,
        folder,
        processes=request["processes"],
        jobs=request["jobs"],
        reserve_bytes=request["reserve_bytes"],
    )


def flat_out(service: Service, seconds: float, seed: int) -> tuple[Fraction, JSON]:
    """What the servers complete a second of the plan's own mix, with callers that wait for
    each answer. Only a verified answer counts."""
    plan = Plan(1, seed=seed, control_minutes=5)
    counts: Counter[str] = Counter()
    guard, number = threading.Lock(), iter(range(10**9))
    start = time.perf_counter_ns()
    until = time.monotonic() + seconds

    def work() -> None:
        while time.monotonic() < until:
            with guard:
                n = next(number)
            op, owner = plan.cycle[n % 100]
            owner = 3 + n // 100 % 60 if owner == 3 else owner
            useful = service.dispatch(Offer(-2, n, 0, op, owner)).useful
            with guard:
                counts["useful" if useful else "refused"] += 1

    threads = [threading.Thread(target=work) for _ in range(CALLERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    took = time.perf_counter_ns() - start
    require(counts["useful"] > 0, "nothing completed")
    rate = Fraction(counts["useful"] * NS, took)
    return rate, {
        "callers": CALLERS,
        "elapsed_ms": took / 1e6,
        "per_second": float(rate),
        **{key: counts[key] for key in ("useful", "refused")},
    }


def _finished(service: Service, request: JSON, folder: Path) -> JSON:
    """With every server and job stopped: the store reopened, its log brought up to date, both
    chains verified in full, every row compared with the witness, and the export checked."""
    engine, registry = service.engine, service.registry
    with patch.dict(os.environ, settings_for(engine, registry)):
        with (
            AuditStore(service.target, phi=service.phi) as store,
            RegistryStore(service.target) as peer,
        ):
            integrated = base.integrate(store, engine)
            base.integrate(peer, registry)
        with (
            AuditStore(service.target, phi=service.phi, read_only=True) as store,
            RegistryStore(service.target, read_only=True) as peer,
        ):
            compared = service.reconcile(store)
            checked = base._checked(store, engine, request["fixture"])
            other = base._checked(peer, registry, request["registry_fixture"])
            exported = folder / "final"
            exported.mkdir()
            export = base._export(
                store, engine, exported, integrated["leaves"], request["verifier_seconds"]
            )
    return {
        "witness": compared,
        "reconciled": agreed(compared),
        "engine": {k: checked[k] for k in ("verified_events", "elapsed_ms", "notes")},
        "registry": {k: other[k] for k in ("verified_events", "elapsed_ms")},
        "export": export,
        "leaves": integrated["leaves"],
    }


def _unsettled(faults: list[JSON], final: JSON) -> set[str]:
    """What the end itself shows: a witness that disagrees, a fault nobody saw happen or end."""
    failures = set()
    if not final["reconciled"]:
        failures.add("unreconciled")
    if any(not f["confirmed"] or f["pending"] for f in faults):
        failures.add("unconfirmed_fault")
    return failures


def _soak(request: JSON, folder: Path) -> JSON:
    service = _service(request, folder)
    speed = request["speed"]
    with closing(service.ledger):
        with service.serving(request["processes"]):
            rate, capacity, grown = _sustained(service, request)
            clock = service.clock = Paced(speed)
            plan = Plan(
                rate / speed,
                start_ns=clock.now() + NS,
                hours=request["hours"],
                seed=request["seed"],
                jobs=request["jobs"],
                control_minutes=request["control_minutes"],
            )
            fits = preflight(plan, capacity["useful"], grown, request["room_bytes"])
            service.dropping(plan)
            driven = drive(
                plan,
                service.dispatch,
                service,
                clock=clock,
                workers=request["workers"],
                processes=request["processes"],
            )
            service.drain(request["drain_seconds"])
            left = sorted(service.violations)
        # The hours are spent: what they showed outlives whatever stops the last checks.
        (folder / "driven.json").write_bytes(encoded({"capacity": capacity, "score": driven.score}))
        final = _finished(service, request, folder)
    faults = [
        {"fault": f.name, "confirmed": f.confirmed, "pending": f.pending, **f.detail}
        for f in service.faults
    ]
    failures = {*driven.score["failures"], *left, *_unsettled(faults, final)}
    if not driven.complete:
        failures.add("incomplete")
    return {
        "capacity": capacity,
        "preflight": fits,
        "wal_peak_bytes": service.wal_peak,
        "offered": driven.offered,
        "answered": driven.answered,
        "complete": driven.complete,
        # The plan's whole schedule on the real clock is a soak. Anything else is a rehearsal.
        "observed_soak": driven.complete and plan.control_minutes is None and speed == 1,
        "clock": clock.name,
        "answers": dict(sorted(service.answers.items())),
        "jobs": dict(sorted(service.ran.items())),
        "overlapped": dict(service.overlapped),
        "faults": faults,
        "faults_are": FAULTS_ARE,
        "final": final,
        "failures": sorted(failures),
        "score": driven.score,
    }


def _sustained(service: Service, request: JSON) -> tuple[Fraction, JSON, int]:
    """What the servers complete flat out, and the bytes that stored."""
    before = service.stored()
    rate, capacity = flat_out(service, request["capacity_seconds"], request["seed"])
    service.drain(60)
    # A caller that gave up flat out is asked for again later. Another's row is never forgiven.
    service.violations &= {"foreign"}
    return rate, capacity, service.stored() - before


def _tried(service: Service, rate: Fraction, hour: int, request: JSON) -> JSON:
    """One fault's own minute of the plan and the one before it, on the real clock, at the soak's
    load and held to the soak's score. Then how long until nothing of the fault is left."""
    plan = Plan(rate, seed=request["seed"])
    at = plan.warmup + 60 * hour + 15
    clock = service.clock = Paced(at=plan.minute(at - 1).start_ns - NS)
    service.dropping(plan)
    driven = drive(
        plan,
        service.dispatch,
        service,
        clock=clock,
        workers=request["workers"],
        processes=request["processes"],
        only=range(at - 1, at + 1),
    )
    start = time.perf_counter_ns()
    service.drain(request["drain_seconds"])
    fault = next((f for f in service.faults[hour:] if f.name == FAULTS[hour]), _Fault("none"))
    pair = [p for p in driven.score["isolation"]["pairs"] if p["minute"] == at]
    return {
        "fault": FAULTS[hour],
        "confirmed": fault.confirmed,
        "pending": fault.pending,
        "recovered_ms": round(elapsed(start), 1),
        **fault.detail,
        "minutes": driven.score["minutes"][at - 1 : at + 1],
        **({"isolation": pair[0]} if pair else {}),
    }


def _drill(request: JSON, folder: Path) -> JSON:
    """Every fault once, as a soak will meet it: what this finds costs minutes, not six hours."""
    service = _service({**request, "jobs": True}, folder)
    with closing(service.ledger):
        with service.serving(request["processes"]):
            rate, capacity, _ = _sustained(service, request)
            faults = [_tried(service, rate, hour, request) for hour in range(len(FAULTS))]
            left = sorted(service.violations)
        final = _finished(service, request, folder)
    failures = set(left).union(*(m["failures"] for f in faults for m in f["minutes"]))
    if any(f.get("isolation", {}).get("over") for f in faults):
        failures.add("stalled")
    return {
        "capacity": capacity,
        "faults": faults,
        "faults_are": FAULTS_ARE,
        "answers": dict(sorted(service.answers.items())),
        "jobs": dict(sorted(service.ran.items())),
        "final": final,
        "failures": sorted(failures | _unsettled(faults, final)),
    }


def _worker() -> None:
    sys.addaudithook(bench.local_only)
    pipe = os.dup(sys.stdout.fileno())
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), sys.stdout.fileno())
    request = json.load(sys.stdin)
    work = request["work"]
    follow_parent()
    try:
        if work == "job":
            result = _job(request)
        else:
            folder = Path(request["folder"])
            result = {"mount": _mount, "drill": _drill, "soak": _soak}[work](request, folder)
            result["peak_rss_bytes"] = peak_bytes()
        record = encoded(result)
        if len(record) > MAX_BYTES:
            raise ValueError("oversized measurement")
    except Exception as error:
        told = error.detail if isinstance(error, Unfit) else {}
        record = encoded({"worker_failed": {**location(error), **told}})
    with os.fdopen(pipe, "wb") as output:
        output.write(record)


def location(error: BaseException) -> JSON:
    """The innermost line of this harness, and the error's type. Never its words: they could
    hold an address or a value."""
    found: JSON = {"module": "unknown", "line": 0}
    site = error.__traceback__
    while site is not None:
        path = Path(site.tb_frame.f_code.co_filename)
        own = path.is_relative_to(bench.ROOT / "tests")
        if own and site.tb_frame.f_code.co_name != "require":
            found = {"module": path.stem, "line": site.tb_lineno}
        site = site.tb_next
    return {**found, "kind": type(error).__name__}


__all__ = ["MAX_BYTES", "REGISTRY_SEED", "flat_out", "location", "preflight"]
