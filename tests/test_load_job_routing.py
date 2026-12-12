# SPDX-License-Identifier: Apache-2.0
"""The opt-in two-worker driver, using only local in-memory fakes."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
from contextlib import contextmanager, nullcontext
from dataclasses import astuple
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.support import load_job as job
from tests.support import load_observer as spy
from tests.support.e3_latency_routing import ROUTE_HEADER, Trial

A, B, X = job.ORG_A, job.ORG_B, job.STRANGERS


def test_route_observe_and_score_are_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[Trial | None] = []

    def measured(args: argparse.Namespace, *_: Any) -> dict[str, Any]:
        received.append(args.trial)
        return {"failures": []}

    monkeypatch.setattr(job, "orgs", measured)
    monkeypatch.setattr(job, "_commit", lambda _: "unit")
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    for shape in ("two", "two-5ms"):
        for flags, expected in [
            ([], None),
            (["--diagnostics", "balanced"], None),
            (["--routing", "skewed"], Trial("skewed")),
            (["--observe"], Trial("natural", observe=True)),
            (["--score"], Trial("natural", score=True)),
            (
                ["--routing", "same-skew", "--mirror", "--score"],
                Trial("same-skew", mirror=True, score=True),
            ),
            (
                ["--routing", "balanced", "--observe", "--score"],
                Trial("balanced", observe=True, score=True),
            ),
        ]:
            assert job.main(["--shape", shape, "--part", "orgs", *flags]) == 0
            assert received.pop() == expected


@pytest.mark.parametrize(
    "flags",
    [
        ["--shape", "install", "--part", "orgs", "--routing", "skewed"],
        ["--shape", "two", "--part", "overload", "--routing", "skewed"],
        ["--shape", "two", "--part", "orgs", "--diagnostics", "--score"],
        ["--shape", "two", "--part", "orgs", "--mirror"],
        ["--shape", "two", "--part", "orgs", "--observe", "--seconds", "nan"],
    ],
)
def test_invalid_combinations_stop_before_setup(flags: list[str]) -> None:
    with pytest.raises(SystemExit) as error:
        job.main(flags)
    assert error.value.code == 2


class FakeConnection:
    calls: list[tuple[int, bool, bool]] = []
    status = 200

    def __init__(self, host: str, port: int, timeout: int):
        self.port = port
        self.keyed = False
        self.prime = False
        self.read_to_end = True

    def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
        assert self.read_to_end and method == "POST" and path == job.DECIDE
        self.read_to_end = False
        self.keyed = "idempotency-key" in headers
        self.prime = "x-load-prime" in headers
        self.calls.append((self.port, self.keyed, self.prime))

    def getresponse(self) -> FakeConnection:
        return self

    def read(self) -> bytes:
        self.read_to_end = True
        return json.dumps({"id": f"private-{len(self.calls)}"}).encode()

    def getheader(self, key: str) -> str | None:
        if key == ROUTE_HEADER:
            return f"{self.port - 10}{'K' if self.keyed else 'U'}1"
        if key == spy.HEADER:
            return "fake-timing"
        return None

    def close(self) -> None:
        assert self.read_to_end


def test_inline_caller_keeps_port_client_and_verified_placement_with_meter_off_and_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(job.http.client, "HTTPConnection", FakeConnection)
    monkeypatch.setattr(job.time, "perf_counter", lambda: 42.0)
    monkeypatch.setattr(job.secrets, "token_urlsafe", lambda _: "synthetic")
    for meter in (False, True):
        FakeConnection.calls.clear()
        trial = Trial("same-skew", mirror=True, observe=meter)
        stream = job._Stream([10, 11], "", B, b"{}", trial=trial, client=1)
        for i in range(8):
            stream._due.put((i / 2, i))
        stream._due.put(None)
        stream._caller(0)
        assert FakeConnection.calls == [(11 if i < 6 else 10, i % 2 == 0, False) for i in range(8)]
        for n, answer in enumerate(stream.answers):
            a = job.Answer(*astuple(answer))
            assert (a.client, a.ordinal, a.intended) == (1, n, n / 2)
            assert a.worker == a.confirmed_worker == int(n < 6)
            assert a.confirmed_keyed == a.keyed == (n % 2 == 0)
            assert a.mixed and a.timing == ("fake-timing" if meter else None)


def test_fixture_echoes_what_the_process_saw_and_snapshots_real_share_only_on_prime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mendari.server import security_log
    from tests.support import e3_latency_server as server

    work = SimpleNamespace(total=12, kept=3, per_org=6, _several=False, held=lambda: 0)
    scope = {
        "type": "http",
        "app": SimpleNamespace(state=SimpleNamespace(model_work=work)),
        "method": "POST",
        "path": job.DECIDE,
        "headers": [],
    }
    replies = []

    async def request(_: Any, scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 503})

    async def capture(message: dict[str, Any]) -> None:
        replies.append(message.get("headers", []))

    monkeypatch.setattr(security_log.RequestLog, "__call__", request)
    limits = server.install(job.DECIDE, 1, "off", patch=monkeypatch.setattr)

    async def exercise() -> None:
        call: Any = security_log.RequestLog.__call__
        await call(None, scope, None, capture)
        work._several = True
        scope["headers"] = [(b"idempotency-key", b"ignored"), (b"x-load-prime", b"1")]
        await call(None, scope, None, capture)
        await call(None, {**scope, "path": job.LIVE}, None, capture)

    asyncio.run(exercise())
    assert replies == [[(ROUTE_HEADER.encode(), b"1U0")], [(ROUTE_HEADER.encode(), b"1K1")], []]
    assert limits["total"] == 12 and limits["per_org"] == limits["effective_share"] == 6
    assert limits["mixed"] and limits["held"] == 0


@pytest.mark.parametrize("resumed", [False, True])
def test_kernel_must_confirm_the_whole_stop_even_with_no_meter(
    resumed: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events = [(0, ""), (1, "stop"), (int(resumed), "")]
    child = SimpleNamespace(
        stdout=io.StringIO("stopping\n"), pid=1, poll=lambda: 0, wait=lambda _: 0
    )
    fake_os = SimpleNamespace(
        environ={},
        WNOHANG=1,
        WUNTRACED=2,
        WCONTINUED=4,
        waitpid=lambda *_: events.pop(0),
        WIFSTOPPED=lambda val: val == "stop",
        WSTOPSIG=lambda _: job.signal.SIGSTOP,
    )
    monkeypatch.setattr(job, "subprocess", SimpleNamespace(Popen=lambda *a, **kw: child, PIPE=-1))
    monkeypatch.setattr(job, "os", fake_os)
    monkeypatch.setattr(
        job, "time", SimpleNamespace(perf_counter=lambda: 1.0, sleep=lambda _: None)
    )
    run = job.Run(tmp_path, "", "", "trial", {}, tmp_path, trial=Trial("balanced"))
    with (
        pytest.raises(RuntimeError, match="writer") if resumed else nullcontext(),
        job.stopped_writer(run),
    ):
        assert len(events) == 1 and not run.stop_confirmed
    assert not events and run.stop_confirmed == (not resumed)


@pytest.mark.parametrize("case", ["ok", "wrong-port", "no-share", "in-flight", "refused", "reused"])
def test_one_drained_success_per_tenant_and_worker_or_no_trial(
    case: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Priming(FakeConnection):
        status = 503 if case == "refused" else 200

        def getheader(self, key: str) -> str | None:
            return "0U1" if case == "wrong-port" else super().getheader(key)

        def read(self) -> bytes:
            data = super().read()
            return b'{"id":"private-reused"}' if case == "reused" else data

    Priming.calls.clear()
    monkeypatch.setattr(job.http.client, "HTTPConnection", Priming)
    monkeypatch.setattr(job.bench, "_routine_message", lambda: b"{}")
    limits = {
        "threads": 40,
        "total": 32,
        "per_org": 16,
        "effective_share": 16,
        "mixed": case != "no-share",
        "held": int(case == "in-flight"),
    }
    run = job.Run(
        tmp_path, "", "", "trial", {}, tmp_path, ports=[10, 11], trial=Trial("segregated")
    )
    monkeypatch.setattr(run, "take", lambda: [{"limits": limits}, {"limits": limits}])
    if case != "ok":
        with pytest.raises(RuntimeError, match="priming"):
            job.prime(run, {A: "unused", B: "unused"})
        return
    ids, snapshots = job.prime(run, {A: "unused", B: "unused"})
    assert snapshots == [limits, limits] and len(ids) == 4
    assert sorted(Priming.calls) == [(port, False, True) for port in (10, 11) for _ in range(2)]


@pytest.mark.parametrize(
    ("shape", "target", "meter", "scored", "arm"),
    [
        ("two", "direct", False, True, "skewed"),
        ("two", "pooler", True, False, "same-skew"),
        ("two-5ms", "direct", True, True, "segregated"),
        ("two-5ms", "pooler", False, False, "balanced"),
        ("two", "direct", False, True, "natural"),
    ],
)
def test_driver_with_synthetic_interleaved_offers(
    shape: str,
    target: str,
    meter: bool,
    scored: bool,
    arm: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from tests.support.load_diagnostics import worker_for

    tick = 0.0
    phase = 3  # enough whole offers even at the 5 ms pooled B rate
    trial = Trial(arm, mirror=arm != "natural", observe=meter, score=scored)
    limits: dict[str, Any] = {"threads": 40, "total": 32, "per_org": 16}
    if trial.controlled:
        limits.update(effective_share=16, mixed=True, held=0)
    taken = {
        "limits": limits,
        "sessions": {"queued": [], "held": []},
        "connections": {"most_total": 0, "most": {}, "pools": {}},
    }
    run = job.Run(tmp_path, "", "", "trial", {}, tmp_path, ports=[10, 11])
    monkeypatch.setattr(run, "take", lambda: [taken, taken])
    ids = set()
    primed: list[float] = []
    began: list[float] = []

    def priming(world: job.Run, keys: dict[str, str]) -> tuple[set[str], list[dict[str, Any]]]:
        nonlocal tick
        assert world is run and run.trial == trial and not began
        primed.append(tick)
        tick += 0.5
        ids.update({"p0", "p1", "p2", "p3"})
        return set(ids), [limits, limits]

    def setup(_: Any, command: str, *args: Any) -> dict[str, Any]:
        if command == "check":
            return {"ok": True}
        return {"keys": dict.fromkeys([A, B], "unused")}

    def until(end: float) -> None:
        nonlocal tick
        tick = end

    @contextmanager
    def stopped(world: job.Run) -> Any:
        nonlocal tick
        assert world.trial == trial and world.diagnostics is None
        tick += 0.2
        yield 0.2
        world.stop_confirmed = True

    class Offer(job.Offer):
        def __init__(
            self,
            ports: list[int],
            key: str,
            org: str,
            schedule: job.Schedule,
            ends: float,
            **kwargs: Any,
        ) -> None:
            assert kwargs["trial"] == trial and kwargs["diagnostics"] is None
            assert not trial.controlled or primed
            began.append(schedule[0][0])
            self.answers = []
            clients = kwargs.get("processes", 1)
            for client in range(clients):
                share = [(t, rate / clients) for t, rate in schedule]
                schedule_c = job.interleaved(share, client, clients)
                for n, due in enumerate(job.due_times(schedule_c, ends)):
                    w = worker_for(arm, org, n, True) if trial.controlled else client % 2
                    decision = None if org == X else f"private-{org}-{client}-{n}"
                    if decision:
                        ids.add(decision)
                    # Isolate the experiment gate from delivery checks and the ordinary job.
                    took = 0.05 if org == B and due >= began[0] + job.WARM_S + 2 * phase else 0.04
                    timing = (
                        json.dumps(
                            [
                                "auth" if org == X else "admitted",
                                "other",
                                0,
                                0,
                                *[0 for _ in spy.PARTS],
                            ]
                        )
                        if meter
                        else None
                    )
                    self.answers.append(
                        job.Answer(
                            org,
                            due,
                            due,
                            took,
                            401 if org == X else 200,
                            decision=decision,
                            client=client,
                            ordinal=n,
                            keyed=n % 2 == 0,
                            worker=w,
                            confirmed_worker=w,
                            confirmed_keyed=n % 2 == 0,
                            mixed=trial.controlled,
                            timing=timing,
                        )
                    )

        def collect(self) -> list[job.Answer]:
            return self.answers

    watch = SimpleNamespace(start=lambda: None, stop=lambda: {"reads": 1, "most_clients": 0})
    monkeypatch.setattr(job, "world", lambda *_: nullcontext(run))
    monkeypatch.setattr(job, "servers", lambda *_: nullcontext(run))
    monkeypatch.setattr(job, "run_in_tree", setup)
    monkeypatch.setattr(job, "pooler_watch", lambda *_: watch if target == "pooler" else None)
    monkeypatch.setattr(job, "recorded_ids", lambda _: ids)
    monkeypatch.setattr(job, "prime", priming)
    monkeypatch.setattr(job, "Offer", Offer)
    monkeypatch.setattr(job, "time", SimpleNamespace(perf_counter=lambda: tick))
    monkeypatch.setattr(job, "sleep_until", until)
    monkeypatch.setattr(job, "stopped_writer", stopped)
    args = argparse.Namespace(
        tree=job.ROOT,
        database_url="unused",
        seconds=4 * phase,
        factor=1.0,
        shape=shape,
        diagnostics=None,
        trial=trial,
    )
    result = job.orgs(args, json.loads(job.BASELINE.read_text()), target, "unused", tmp_path)
    info = result["diagnostics"]
    assert "private-" not in json.dumps(result, allow_nan=False)
    assert primed == ([0.0] if trial.controlled else [])
    assert began == [job.STARTING_S + (0.5 if trial.controlled else 0)] * 3
    assert info["priming"]["recorded"] == (4 if trial.controlled else 0)
    assert info["stop_confirmed"] and info["limits_by_worker"] == [limits, limits]
    assert info["routing"] == arm and info["mirrored"] == trial.mirror
    assert info["observed"] == meter and info["scored"] == scored
    assert info["phases"]["beside"][A]["offered_per_s"] == pytest.approx(
        2 * result["capacity"] * 16 / 28
    )
    assert info["phases"]["alone"][B]["offered_per_s"] == result["capacity"] / 10
    assert info["phases"]["stopped"][A]["completed_in_phase"] > 0
    assert info["isolation"]["limit_ms"] == 48.0
    assert info["isolation"]["beside_p99_ms"] == 50.0
    assert len(info["failures"]) == 2 and all("1.20" in f for f in info["failures"])
    assert len(result["failures"]) == (2 if scored else 0)
    assert result["delay_ms"] == job.SHAPES[shape].delay_ms
    assert set(result["lock_share"]) == set(job.PHASES)
    assert all(len(shares) == phase for shares in result["lock_share"].values())
