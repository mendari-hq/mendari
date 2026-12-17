# SPDX-License-Identifier: Apache-2.0
"""The diagnostic trial on made-up times, without a socket, database or service."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import astuple
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.support import load_job as job
from tests.support import load_observer as spy

A, B, X = job.ORG_A, job.ORG_B, job.STRANGERS
PHASES = {
    "alone": (0.0, 1.0),
    "strangers": (1.0, 2.0),
    "beside": (2.0, 3.0),
    # An unmeasured gap while the child stops.
    "stopped": (4.0, 5.0),
}


def timing(stage: str = "admitted", reason: str = "other", **ms: float) -> str:
    return json.dumps([stage, reason, 0, 0, *(round(ms.get(p, 0) * 1e6) for p in spy.PARTS)])


def streams(n: int = 20) -> dict[str, list[job.Answer]]:
    found: dict[str, list[job.Answer]] = {A: [], B: [], X: []}
    for name, (start, _) in PHASES.items():
        for org in [B] + ([A] if name in job.PHASES_OF_A else [X] if name == X else []):
            for i in range(n):
                at = start + i / n
                row = job.Answer(
                    org,
                    at,
                    at,
                    0.040,
                    401 if org == X else 200,
                    decision=None if org == X else f"synthetic-{org}-{at}",
                    keyed=i % 2 == 0,
                    worker=i // 2 % 2,
                    timing=timing("auth" if org == X else "admitted", readers=1, transaction=3),
                )
                found[org].append(row)
    return found


def score(
    rows: dict[str, list[job.Answer]], n: int = 20, missing: str | None = None
) -> dict[str, Any]:
    from tests.support import load_diagnostics as diagnostics

    recorded = {
        a.decision for group in rows.values() for a in group if a.decision and a.decision != missing
    }
    return diagnostics.assess(
        PHASES, {org: (float(n), group) for org, group in rows.items()}, recorded, 2, "natural"
    )


def test_trial_checks_b_without_changing_the_jobs_isolation_policy() -> None:
    rows = streams()
    beside = rows[B][40]
    beside.took = 0.048
    report = score(rows)
    assert report["failures"] == []
    assert report["isolation"]["limit_ms"] == pytest.approx(48.0)
    assert report["isolation"]["p99_held"] and report["isolation"]["first_held"]
    assert "isolation" in job.NOT_YET_HELD
    beside.took = 0.0481
    report = score(rows)
    assert not report["isolation"]["p99_held"] and not report["isolation"]["first_held"]
    assert any("1.20" in failure for failure in report["failures"])


def test_the_optimistic_checkout_bound_preserves_each_responses_other_costs() -> None:
    rows = streams()
    first, second = rows[B][40:42]
    first.took = 0.100
    first.timing = timing(readers=14, counters=51, later_thread=2, writers=18, check=5)
    second.took = 0.081
    second.timing = timing(readers=1, counters=1, guard_thread=35, writers=29)
    report = score(rows)
    result = report["phases"]["beside"][B]
    # The tail changes hands. Neither dispatch nor connection checks disappear.
    assert result["checkout_floor_ns"] == {"first": 35_000_000, "p99": 79_000_000}
    assert result["scored_p99_ns"] == 100_000_000
    assert not report["isolation"]["p99_held"]


@pytest.mark.parametrize("missing", ["record", "timing", "answer"])
def test_incomplete_checkout_bounds_never_count_as_isolation_evidence(missing: str) -> None:
    rows = streams()
    first = rows[B][40]
    if missing == "timing":
        first.timing = None
    if missing == "answer":
        first.status = 503
    report = score(rows, missing=first.decision if missing == "record" else None)
    assert report["phases"]["beside"][B]["checkout_floor_ns"] is None


@pytest.mark.parametrize(
    ("phase", "org"),
    [
        ("alone", B),
        (X, B),
        (X, X),
        ("beside", A),
        ("beside", B),
        ("stopped", A),
        ("stopped", B),
    ],
)
def test_each_interval_requires_its_own_timely_stream(phase: str, org: str) -> None:
    start, end = PHASES[phase]
    for count, lag in ((0, 0), (18, 0), (20, 0.0501)):
        rows = streams()
        chosen = [r for r in rows[org] if start <= r.intended < end]
        for r in chosen[:count]:
            r.sent += lag
        rows[org] = [r for r in rows[org] if r not in chosen[count:]]
        report = score(rows)
        assert any(f"{phase} {org}" in f and "harness" in f for f in report["failures"])
        json.dumps(report, allow_nan=False)


def test_first_arrival_and_successive_refusals_survive_out_of_order_completion() -> None:
    rows = streams(200)
    beside = rows[B][400:600]
    beside[0].status, beside[0].decision = 503, None
    rows[B].reverse()
    report = score(rows, 200)
    b = report["phases"]["beside"][B]
    assert b["first"]["status"] == 503 and b["first"]["refused"]
    assert b["longest_refusal_run"] == 1
    assert b["by_key"]["keyed"]["successes"] == 99
    assert b["by_key"]["unkeyed"]["successes"] == 100
    assert report["isolation"]["p99_held"] and not report["isolation"]["first_held"]
    assert any("beside org-b refused" in f for f in report["failures"])
    for i in (1, 2, 4):
        beside[i].status, beside[i].decision = 503, None
    report = score(rows, 200)
    assert report["phases"]["beside"][B]["longest_refusal_run"] == 3
    assert report["isolation"]["beside_p99_ms"] is None
    assert not report["isolation"]["p99_held"]
    json.dumps(report, allow_nan=False)


def test_a_must_finish_distinct_recorded_work_while_the_writer_is_stopped() -> None:
    rows = streams()
    stopped = rows[A][20:]
    for r in stopped:
        r.took = 5.0 - r.sent  # all twenty 200s finish just as the writer resumes
    report = score(rows)
    a = report["phases"]["stopped"][A]
    assert a["successes"] == 20 and a["completed_in_phase"] == 0
    assert any("stopped org-a no completion" in f for f in report["failures"])
    stopped[0].took = 0.010
    assert score(rows)["phases"]["stopped"][A]["completed_in_phase"] == 1
    assert (
        score(rows, missing=stopped[0].decision)["phases"]["stopped"][A]["completed_in_phase"] == 0
    )
    stopped[0].decision = rows[A][0].decision  # replay of a decision in an earlier interval
    report = score(rows)
    assert report["phases"]["stopped"][A]["completed_in_phase"] == 0
    assert any("duplicate" in f for f in report["failures"])
    assert "synthetic-" not in json.dumps(report)


def test_cli_diagnostics_are_opt_in(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Only the branch being tested runs. The world's database and servers are never started."""

    def fake(args: Any, *_: Any) -> dict[str, Any]:
        return {"failures": [], "diagnostics": getattr(args, "diagnostics", None)}

    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    monkeypatch.setattr(job, "orgs", fake)
    path = tmp_path / "trial.json"
    for flags, wanted in [([], None), (["--diagnostics"], "natural")]:
        assert job.main(["--part", "orgs", "--json", str(path), *flags]) == 0
        assert json.loads(path.read_text())["parts"]["orgs"]["diagnostics"] == wanted


def test_nested_timing_charges_each_nanosecond_once_and_rejects_overlap() -> None:
    tick = 0
    meter = spy.Meter(lambda: tick)
    tick = 1_000_000
    with meter.section("auth"):
        tick += 2_000_000
        with meter.section("transaction"):
            tick += 3_000_000
            with meter.section("readers"):
                tick += 4_000_000
                with meter.section("check"):
                    tick += 5_000_000
    with meter.section("transaction"):
        tick += 13_000_000
        meter.lock(0.006, 0.007)
    measured = spy.decode(meter.header(), 0.030)
    assert measured is not None
    assert measured["ms"] == {
        "server_other": 1,
        "guard_thread": 0,
        "later_thread": 0,
        "auth": 2,
        "readers": 4,
        "writers": 0,
        "counters": 0,
        "unchained": 0,
        "check": 5,
        "transaction": 3,
        "chain_wait": 6,
        "chain_held": 7,
        "outside": 2,
    }
    assert sum(measured["ms"].values()) == 30
    assert spy.decode(meter.header(), 0.027) is None  # impossible client time
    meter.lock(0.006, 0.007)  # repeated outside its transaction
    assert spy.decode(meter.header(), 0.060) is None
    for value in (None, "body", "[]", "[" * 5000, '["unknown", "private"]'):
        assert spy.decode(value, 1.0) is None


def test_worker_regimes_split_pairs_and_do_not_follow_answer_order() -> None:
    from tests.support.load_diagnostics import worker_for

    def routes(regime: str, org: str) -> list[int]:
        return [worker_for(regime, org, i) for i in range(8)]

    assert routes("balanced", A) == [0, 0, 1, 1] * 2
    assert routes("balanced", B) == routes("balanced", A)
    assert routes("segregated", A) == routes("segregated", X) == [0] * 8
    assert routes("segregated", B) == [1] * 8
    assert routes("skewed", A).count(0) == 6
    assert routes("skewed", B).count(0) == 2
    for org in (A, B):
        assert routes("skewed", org)[::2] == routes("skewed", org)[1::2]


def test_response_header_tracks_the_request_across_anyio_without_an_exporter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the hooks with real thread dispatch, fake time and no app, SQL or I/O."""
    import anyio.to_thread
    import psycopg_pool

    from mendari.core import db
    from mendari.server import auth, capacity, guard, security_log

    tick = 0
    dispatched = anyio.to_thread.run_sync
    counted: list[str] = []
    seen: list[dict[str, Any]] = []
    pool = SimpleNamespace(name="mendari-engine-readers")

    def advance(ms: int) -> None:
        nonlocal tick
        tick += ms * 1_000_000

    async def queued(*args: Any, **kwargs: Any) -> Any:
        advance(2)
        return await dispatched(*args, **kwargs)

    def checkout(*_: Any) -> None:
        advance(3)
        db._checked(None)

    @contextmanager
    def transaction(*_: Any) -> Iterator[None]:
        psycopg_pool.ConnectionPool.getconn(pool)  # type: ignore[arg-type]
        advance(7)
        yield

    def sign_in(*_: Any) -> None:
        advance(1)
        with db.PostgresBackend._transaction(None, pool, "unused"):  # type: ignore[arg-type]
            pass

    def decide() -> None:
        pool.name = "mendari-engine-writers"
        with db.PostgresBackend._transaction(None, pool, "unused"):  # type: ignore[arg-type]
            db._lock_timed("postgres", 0.002, 0.004)

    async def request(self: Any, scope: Any, receive: Any, send: Any) -> None:
        if scope["path"] != job.DECIDE:
            await send({"type": "http.response.start", "status": 200})
            return
        if self == "early":
            capacity.count_shed("slots")
        else:

            def admit() -> bool | None:
                auth.Auth.check(None, None)  # type: ignore[arg-type]
                if self == "late":
                    capacity.count_shed("org_share")
                    return True
                return None

            if await guard.run_in_threadpool(admit) is None:
                await anyio.to_thread.run_sync(decide)
        await send({"type": "http.response.start", "status": 200 if self == "ok" else 503})

    async def answered(message: dict[str, Any]) -> None:
        seen.append(message)

    monkeypatch.setattr(security_log.RequestLog, "__call__", request)
    monkeypatch.setattr(anyio.to_thread, "run_sync", queued)
    monkeypatch.setattr(auth.Auth, "check", sign_in)
    monkeypatch.setattr(psycopg_pool.ConnectionPool, "getconn", checkout)
    monkeypatch.setattr(db, "_checked", lambda _: advance(4))
    monkeypatch.setattr(db.PostgresBackend, "_transaction", transaction)
    monkeypatch.setattr(capacity, "count_shed", counted.append)
    spy.install(job.DECIDE, monkeypatch.setattr, lambda: tick)

    async def exercise() -> None:
        call: Any = security_log.RequestLog.__call__
        for scenario in ("early", "ok", "late", "probe"):
            path = job.LIVE if scenario == "probe" else job.DECIDE
            await call(scenario, {"type": "http", "path": path, "method": "POST"}, None, answered)

    asyncio.run(exercise())
    assert counted == ["slots", "org_share"]
    assert "headers" not in seen[-1]
    samples = []
    for message in seen[:-1]:
        [(name, raw)] = message["headers"]
        assert name == spy.HEADER.encode() and len(raw) <= spy.MAX_HEADER
        sample = spy.decode(raw.decode(), 0.040)
        assert sample is not None
        samples.append(sample)
    early, ok, late = samples
    assert (early["stage"], early["reason"]) == ("pre_auth", "slots")
    assert (late["stage"], late["reason"]) == ("post_auth", "org_share")
    assert ok["stage"] == "admitted" and ok["reason"] == "other"
    assert ok["auth_ms"] == 15 and ok["guard_ms"] == 17
    assert ok["ms"] == {
        "guard_thread": 2,
        "later_thread": 2,
        "auth": 1,
        "readers": 3,
        "writers": 3,
        "counters": 0,
        "unchained": 0,
        "check": 8,
        "transaction": 8,
        "chain_wait": 2,
        "chain_held": 4,
        "server_other": 0,
        "outside": 7,
    }


def test_marginal_percentiles_are_never_added_to_explain_the_tail() -> None:
    rows = streams()
    ok, slow = rows[B][40:42]
    ok.timing = timing(readers=20, auth=10)
    slow.timing = timing(writers=25, chain_wait=19)
    slow.took = 0.047
    report = score(rows)
    assert report["failures"] == []
    b = report["phases"]["beside"][B]
    times = b["timing"]
    assert times["count"] == 20 and times["tail_count"] == 1
    assert sum(times["p99_ms"].values()) > 47.0
    assert sum(times["tail_mean_ms"].values()) == 47.0
    assert times["tail_mean_ms"]["readers"] == 0
    assert times["tail_mean_ms"]["chain_wait"] == 19
    assert sum(w["successes"] for w in b["by_worker"].values()) == 20
    slow.timing = "untrusted-field"
    report = score(rows)
    assert any("invalid diagnostic" in f for f in report["failures"])
    assert "untrusted-field" not in json.dumps(report)


def test_refusals_are_separated_by_stage_and_cause_and_counted_once() -> None:
    rows = streams()
    for i, (stage, reason) in enumerate(
        [("pre_auth", "slots"), ("post_auth", "org_share"), ("admitted", "connection")]
    ):
        a = rows[A][i]
        a.timing, a.status, a.decision = timing(stage, reason), 503, None
    report = score(rows)
    a_group = report["phases"]["beside"][A]
    assert set(a_group["refusals"]) == {
        "pre_auth.slots",
        "post_auth.org_share",
        "admitted.connection",
    }
    assert a_group["admitted"] == 18 and a_group["successes"] == 17
    assert sum(v["latency"]["count"] for v in a_group["refusals"].values()) == 3
    assert report["failures"] == []


def test_stream_uses_the_same_offers_and_keys_with_new_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use the actual queue and caller with a single inline consumer and stub connection."""
    sent: list[tuple[int, bool]] = []
    header = timing(auth=2)

    class Fake:
        status = 200

        def __init__(self, host: str, port: int, timeout: int):
            self.port = port

        def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
            sent.append((self.port, "idempotency-key" in headers))

        def getresponse(self) -> Fake:
            return self

        def read(self) -> bytes:
            return b'{"id":"synthetic"}'

        def getheader(self, key: str) -> str | None:
            return header if key == spy.HEADER else None

        def close(self) -> None: ...

    monkeypatch.setattr(job.http.client, "HTTPConnection", Fake)
    for mode, workers in [
        (None, [1] * 4),
        ("natural", [1] * 4),
        ("balanced", [0, 0, 1, 1]),
        ("segregated", [0] * 4),
    ]:
        stream = job._Stream([10, 11], "fake", A, b"{}", diagnostics=mode)
        for i in range(4):
            stream._due.put((i / 2, i))
        stream._due.put(None)
        stream._caller(1)
        assert sent == [(10 + w, i % 2 == 0) for i, w in enumerate(workers)]
        sent.clear()
        restored = [job.Answer(*astuple(a)) for a in stream.answers]
        assert [a.intended for a in restored] == [0, 0.5, 1, 1.5]
        assert [a.worker for a in restored] == workers
        assert all(a.timing == (header if mode else None) for a in restored)


@pytest.mark.parametrize("target", ["direct", "pooler"])
@pytest.mark.parametrize("part", ["orgs", "overload"])
def test_both_driver_parts_on_each_target_preserve_offers_and_the_original_verdict(
    target: str, part: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Run the real driver logic on a virtual timeline. No service, database or process."""
    tick = 0.0
    planned: list[tuple[str, job.Schedule]] = []
    ids: set[str] = set()
    limits = {"threads": 40, "total": 12, "per_org": 6}
    quiet: dict[str, Any] = {"pauses": [], "late": [], "collections": {}}
    taken = {
        "cursor_analysis": part == "orgs",
        "sessions": {"queued": [0.0], "held": [(0.3, 0.301, "unit")]},
        "connections": {"most_total": 0, "most": {}, "pools": {}},
        "limits": limits,
        "stalls": quiet,
    }
    run = SimpleNamespace(
        ports=[1],
        admin="unused",
        env={"MENDARI_MAX_DECISIONS": "12"},
        take=lambda: [taken],
    )

    def until(end: float) -> None:
        nonlocal tick
        tick = end

    def setup(_: Any, command: str, *args: Any) -> dict[str, Any]:
        if command == "check":
            return {"ok": True}
        return {"keys": dict.fromkeys((job.LOAD_ORG, A, B), "synthetic"), "people": {}}

    class Offer(job.Offer):
        def __init__(
            self,
            ports: list[int],
            key: str,
            org: str,
            schedule: job.Schedule,
            ends: float,
            **kwargs: Any,
        ):
            assert kwargs["diagnostics"] == run.diagnostics
            planned.append((org, schedule))
            self.answers = []
            self.stalls = [quiet]
            for i, due in enumerate(job.due_times(schedule, ends)):
                decision = None if org == X else f"{org}-{i}"
                if decision:
                    ids.add(decision)
                # 40 -> 49 ms: the job reports isolation, only the opt-in trial fails it.
                took = 0.049 if org == B and due >= 10 else 0.040
                self.answers.append(
                    job.Answer(
                        org,
                        due,
                        due,
                        took,
                        401 if org == X else 200,
                        decision=decision,
                        keyed=i % 2 == 0,
                        timing=timing("auth" if org == X else "admitted")
                        if run.diagnostics
                        else None,
                    )
                )

        def collect(self) -> list[job.Answer]:
            return self.answers

    pooler = {"reads": 1, "most_clients": 0, "error": None}
    watch = SimpleNamespace(start=lambda: None, stop=lambda: pooler)
    monkeypatch.setattr(job, "world", lambda *_: nullcontext(run))
    monkeypatch.setattr(job, "servers", lambda *_: nullcontext(run))
    monkeypatch.setattr(job, "run_in_tree", setup)
    monkeypatch.setattr(job, "pooler_watch", lambda t, *_: watch if t == "pooler" else None)
    monkeypatch.setattr(job, "recorded_ids", lambda _: ids)
    monkeypatch.setattr(job, "Probes", lambda *_: SimpleNamespace(summary=dict))
    monkeypatch.setattr(job, "Offer", Offer)
    monkeypatch.setattr(job, "time", SimpleNamespace(perf_counter=lambda: tick))
    monkeypatch.setattr(job, "sleep_until", until)
    monkeypatch.setattr(job, "stopped_writer", lambda _: nullcontext(0.0))
    args = argparse.Namespace(
        tree=job.ROOT,
        shape="install",
        database_url="unused",
        seconds=4.0,
        factor=1.0,
        diagnostics=None,
    )
    baseline = json.loads(job.BASELINE.read_text())
    measure = job.orgs if part == "orgs" else job.overload
    ordinary = measure(args, baseline, target, "unused", tmp_path)
    assert "diagnostics" not in ordinary and ordinary["failures"] == []
    previous, planned, tick = planned, [], 0.0
    args.diagnostics = "natural"
    taken["cursor_analysis"] = True
    diagnostic = measure(args, baseline, target, "unused", tmp_path)
    assert planned == previous
    trial = diagnostic.pop("diagnostics")
    assert trial["limits_by_worker"] == [limits]
    assert diagnostic["connections"]["pooler"] == (pooler if target == "pooler" else None)
    if part == "orgs":
        assert all("1.20" in line for line in trial["failures"]) and trial["failures"]
        assert trial["phases"]["beside"][A]["offered_per_s"] == pytest.approx(
            2 * ordinary["capacity"] * 16 / 28
        )
        assert diagnostic["failures"] == [f"diagnostics: {f}" for f in trial["failures"]]
        diagnostic["failures"] = []
    else:
        assert trial["failures"] == [] and "isolation" not in trial
        assert (
            trial["phases"]["overload"][job.LOAD_ORG]["offered_per_s"] == 2 * ordinary["capacity"]
        )
    if part == "overload":  # a trial times its own requests, the ordinary run its stalls
        assert diagnostic["counter"].pop("cursor_analysis") is True
        assert ordinary["counter"].pop("cursor_analysis") is False
        assert diagnostic.pop("stalls") is None
        assert ordinary.pop("stalls")["late_refusals"] == {
            "causes": {},
            "latest": [],
            "by_second": {},
            "opened_a_connection": {"late": 0, "refused": 0},
        }
    assert diagnostic == ordinary


def test_chain_time_cannot_borrow_from_an_earlier_transaction() -> None:
    tick = 0
    meter = spy.Meter(lambda: tick)
    with meter.section("transaction"):
        tick += 10_000_000
    with meter.section("transaction"):
        tick += 1_000_000
        meter.lock(0.002, 0.001)
    assert spy.decode(meter.header(), 0.020) is None


def test_no_changing_the_window_or_spending_the_stopped_floor_on_isolation() -> None:
    rows = streams()
    rows[B][60].took = 0.290
    assert score(rows)["failures"] == []
    rows[B][60].took = 0.290001
    assert score(rows)["failures"] == ["stopped B p99 outside stopped allowance"]
    rows = streams()
    for r in rows[A][:20]:
        r.timing, r.status, r.decision = timing("pre_auth", "slots"), 503, None
    assert score(rows)["failures"] == ["beside org-a no distinct recorded success"]
    rows = streams()
    rows[X][0].intended = rows[X][1].intended
    assert any("harness" in f for f in score(rows)["failures"])


def test_a_slow_first_success_is_a_separate_failure_even_below_one_percent() -> None:
    rows = streams(200)
    rows[B][400].took = 0.0481
    result = score(rows)
    assert result["isolation"]["p99_held"] and not result["isolation"]["first_held"]
    assert len(result["failures"]) == 1 and "first" in result["failures"][0]


@pytest.mark.parametrize(
    "option",
    [
        ["--diagnostics", "skewed"],
        ["--diagnostics", "segregated", "--shape", "two", "--part", "overload"],
        ["--diagnostics", "--seconds", "0"],
    ],
)
def test_invalid_regimes_stop_before_setup(option: list[str]) -> None:
    with pytest.raises(SystemExit) as error:
        job.main(option)
    assert error.value.code == 2


@pytest.mark.parametrize("case", ["held", "exited", "resumed", "ordinary"])
def test_the_childs_print_alone_never_certifies_the_stopped_interval(
    case: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Synthetic wait statuses only. Never send a signal or spawn a child here."""
    import io

    child = SimpleNamespace(
        stdout=io.StringIO("stopping\n"),
        pid=1,
        poll=lambda: 0,
        wait=lambda _: 0,
    )
    monkeypatch.setattr(job, "subprocess", SimpleNamespace(Popen=lambda *a, **kw: child, PIPE=-1))
    events = [] if case == "ordinary" else [(0, ""), (1, "exited" if case == "exited" else "stop")]
    if case in ("held", "resumed"):
        events.append((1 if case == "resumed" else 0, ""))
    fake_os = SimpleNamespace(
        environ={},
        WNOHANG=1,
        WUNTRACED=2,
        WCONTINUED=4,
        waitpid=lambda *_: events.pop(0),
        WIFSTOPPED=lambda value: value == "stop",
        WSTOPSIG=lambda _: job.signal.SIGSTOP,
    )
    monkeypatch.setattr(job, "os", fake_os)
    monkeypatch.setattr(
        job, "time", SimpleNamespace(perf_counter=lambda: 1.0, sleep=lambda _: None)
    )
    run = job.Run(tmp_path, "", "", "trial", {}, tmp_path)
    run.diagnostics = None if case == "ordinary" else "natural"
    entered = False
    with (
        (
            pytest.raises(RuntimeError, match="writer")
            if case in ("exited", "resumed")
            else nullcontext()
        ),
        job.stopped_writer(run),
    ):
        entered = True
    assert entered == (case != "exited") and not events and child.stdout.closed


def test_warmup_stragglers_do_not_disappear_from_the_send_lag_check() -> None:
    rows = streams()
    rows[B].append(job.Answer(B, -0.2, 0.001, 0.040, 200, decision="early", timing=timing()))
    report = score(rows)
    assert any("alone org-b harness" in f for f in report["failures"])


def test_diagnostic_errors_keep_every_failure_without_quoting_response_text() -> None:
    found: dict[str, Any] = {
        "misanswered": {"count": 2, "examples": ["private-header"]},
        "probes": {"lift": {"failed": 1, "count": 0, "why": ["private-body"]}},
        "counter": {"sessions_by_process": [1], "holds_by_process": [1]},
        "connections": {
            "budget": {},
            "most_by_process": [],
            "pooler": {"error": "private-url", "reads": 0},
        },
        "unrecorded": 0,
        "verified": True,
        "successes": 1,
        "sent_per_s": 10.0,
        "offered_per_s": 10.0,
        "client_lag_p99_ms": 0.0,
    }
    before = job.judge_overload(found)
    job._aggregate_errors(found)
    found["failures"] = job.judge_overload(found)
    assert len(found["failures"]) == len(before) == 4
    assert "private-" not in json.dumps(found)


def test_load_server_can_install_the_fixture_on_a_clean_interpreter() -> None:
    """Use the server's real import order, stopping before it opens a control socket."""
    import subprocess
    import sys

    check = """
from pathlib import Path
import runpy

root = Path.cwd()
support = root / "tests" / "support"
server = runpy.run_path(str(support / "load_server.py"))
server["_tree"](str(root))
server["install_tally"]()
from tests.support import round_trips
server["Sessions"](round_trips.install())
assert server["_observe"]("/synthetic") == {"threads": 40, "total": 12, "per_org": 6}
from mendari.server import security_log
import platform
assert security_log.RequestLog.__call__.__module__ == "load_observer"
assert Path(platform.__file__).parent != support
"""
    subprocess.run(
        [sys.executable, "-P", "-c", check],
        cwd=job.ROOT,
        env=job.child_env({"MENDARI_MAX_DECISIONS": "12"}),
        timeout=30,
        check=True,
    )
