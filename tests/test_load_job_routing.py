# SPDX-License-Identifier: Apache-2.0
"""The opt-in two-worker driver, using only local in-memory fakes."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import socket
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


def test_lightweight_is_independent_of_meter_and_placement(monkeypatch: pytest.MonkeyPatch) -> None:
    received = []

    def measured(args: argparse.Namespace, *_: Any) -> dict[str, Any]:
        received.append((args.trial, args.lightweight))
        return {"failures": []}

    monkeypatch.setattr(job, "orgs", measured)
    monkeypatch.setattr(job, "_commit", lambda _: "unit")
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    for shape, arm in (("install", "natural"), ("two", "skewed"), ("two-5ms", "natural")):
        base = ["--part", "orgs", "--shape", shape]
        assert job.main(base) == 0
        assert received.pop() == (None, False)
        for flag in ("--wire", "--observe", ""):
            trial = Trial(arm, observe=bool(flag), score=True, wire=flag == "--wire")
            for light in (False, True):
                flags = [arg for arg in (flag, "--lightweight" if light else "") if arg]
                assert job.main([*base, "--routing", arm, "--score", *flags]) == 0
                assert received.pop() == (trial, light)


@pytest.mark.parametrize(
    "flags",
    [
        ["--shape", "install", "--part", "orgs", "--routing", "skewed"],
        ["--shape", "install", "--part", "orgs", "--routing", "natural", "--mirror"],
        ["--part", "overload", "--lightweight"],
        ["--part", "orgs", "--diagnostics", "--lightweight"],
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


def test_a_long_uptime_cannot_change_the_measured_full_read_by_one_nanosecond(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = 87_654_321_012_345_678
    instant = iter([start, start + 14_400_001])
    monkeypatch.setattr(job.http.client, "HTTPConnection", FakeConnection)
    monkeypatch.setattr(job, "time", SimpleNamespace(perf_counter_ns=lambda: next(instant)))
    stream = job._Stream([10, 11], "", B, b"{}", trial=Trial("same-skew"), client=1)
    stream._due.put((start / 1e9, 0))
    stream._due.put(None)
    stream._caller(0)
    (a,) = stream.answers
    assert a.sent == start / 1e9 and round(a.took * 1e9) == 14_400_001


def test_a_closed_idle_connection_is_replaced_before_the_only_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support import load_diagnostics as diag

    # Real socket EOF, no wall-clock sleep. The third offer reuses a live connection.
    # The fourth loses its reply after sending and must never be tried again.
    sent: list[tuple[int, int]] = []
    peers: list[socket.socket] = []
    connects_ns = 0
    ticks_ms = iter([0, 10, 5010, 5020, 5030, 5040, 5050, 5060])

    class Connection(FakeConnection):
        sock: socket.socket | None = None

        def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
            nonlocal connects_ns
            if self.sock is None:
                self.sock, peer = socket.socketpair()
                peers.append(peer)
                connects_ns += 13_000_000
            sent.append((self.port, len(peers)))
            self.sock.sendall(b"x")
            assert peers[-1].recv(1) == b"x"
            super().request(method, path, body, headers)

        def read(self) -> bytes:
            data = super().read()
            if len(sent) == 1:
                peers[-1].close()
            if len(sent) == 4:
                raise job.http.client.RemoteDisconnected("private-message")
            return data

        def close(self) -> None:
            if self.sock is not None:
                self.sock.close()
                self.sock = None

    def tick() -> int:
        return next(ticks_ms) * 1_000_000 + connects_ns

    monkeypatch.setattr(job, "time", SimpleNamespace(perf_counter_ns=tick))
    monkeypatch.setattr(job.http.client, "HTTPConnection", Connection)
    stream = job._Stream([10], "synthetic", B, b"{}", trial=Trial("natural"))
    for i in range(4):
        stream._due.put((float(i), i))
    stream._due.put(None)
    try:
        stream._caller(0)
    finally:
        for peer in peers:
            peer.close()
    rows = [job.Answer(*astuple(a)) for a in stream.answers]
    assert sent == [(10, 1), (10, 2), (10, 2), (10, 2)]
    assert [a.status for a in rows] == [200, 200, 200, 0]
    assert [a.opened for a in rows] == [True, True, False, False]
    assert rows[1].took == 0.023  # includes opening the replacement
    assert [a.idle_band for a in rows] == ["new", "new", "lt_100ms", "lt_100ms"]
    counts = diag._transport(rows)
    assert counts["retired_by_idle"] == {"ge_5s": 1}
    assert counts["errors_by_idle"] == {"lt_100ms": {"remote_disconnected": 1}}


def test_transport_errors_keep_every_offer_once_and_age_each_callers_own_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support import load_diagnostics as diag

    class Connection(FakeConnection):
        sock = object()

        def read(self) -> bytes:
            data = super().read()
            if len(self.calls) == 5:
                raise job.http.client.RemoteDisconnected("private-message")
            if len(self.calls) == 7:
                raise BrokenPipeError("private-message")
            return data

    Connection.calls.clear()
    starts_ms = [0, 110, 200, 211, 5120, 5140, 5220, 5232, 6150]
    times = iter((t + offset) * 1_000_000 for t in starts_ms for offset in (0, 10))
    monkeypatch.setattr(job, "time", SimpleNamespace(perf_counter_ns=lambda: next(times)))
    monkeypatch.setattr(job.http.client, "HTTPConnection", Connection)
    stream = job._Stream([10, 11], "private-key", B, b"{}", trial=Trial("balanced"))
    for n, start in enumerate(starts_ms):
        stream._due.put((start / 1000, n))
    stream._due.put(None)
    stream._caller(0)
    rows = [job.Answer(*astuple(a)) for a in stream.answers]
    assert [a.ordinal for a in rows] == list(range(len(starts_ms)))
    assert [w for w, _, _ in Connection.calls] == [10, 10, 11, 11, 10, 10, 11, 11, 10]
    assert [a.error for a in rows if a.status == 0] == ["remote_disconnected", "broken_pipe"]
    assert all(a.took == 0.01 for a in rows)
    assert [a.idle_band for a in rows] == [
        "new",
        "100ms_to_1s",
        "new",
        "lt_100ms",
        "ge_5s",
        "new",
        "4s_to_5s",
        "new",
        "1s_to_4s",
    ]
    counts = diag._transport(rows)
    assert counts["errors_by_idle"] == {
        "ge_5s": {"remote_disconnected": 1},
        "4s_to_5s": {"broken_pipe": 1},
    }
    assert counts["idle_bands"]["new"] == 4
    assert "private" not in json.dumps(counts)


def test_a_malformed_success_does_not_drop_the_next_offer(monkeypatch: pytest.MonkeyPatch) -> None:
    class Malformed(FakeConnection):
        def read(self) -> bytes:
            data = super().read()
            return b"[]" if len(self.calls) == 1 else data

    Malformed.calls.clear()
    monkeypatch.setattr(job.http.client, "HTTPConnection", Malformed)
    stream = job._Stream([10], "", B, b"{}", trial=Trial("natural"))
    stream._due.put((0, 0))
    stream._due.put((1, 1))
    stream._due.put(None)
    stream._caller(0)
    first, second = stream.answers
    assert first.status == 200 and first.decision is None
    assert first.error == "invalid_response" and second.decision == "private-2"
    assert len(Malformed.calls) == 2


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
        ("install", "direct", True, True, "natural"),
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
    workers = job.SHAPES[shape].processes
    run = job.Run(tmp_path, "", "", "trial", {}, tmp_path, ports=[10, 11][:workers])
    reads = 0

    def snapshots() -> list[dict[str, Any]]:
        nonlocal reads
        reads += 1
        held = []
        if reads == 1:  # a hold that ended while collecting the warm counter
            held = [(tick - 0.1, tick + 0.002, "private-site")]
        if reads == 4:  # a hold crossing the stop boundary, reported only after drain
            held = [(tick - 0.010, tick + 0.003, "private-site")]
        return [{**taken, "sessions": {"queued": [], "held": held}}, taken][:workers]

    monkeypatch.setattr(run, "take", snapshots)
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
                    w = worker_for(arm, org, n, True) if trial.controlled else client % workers
                    decision = None if org == X else f"private-{org}-{client}-{n}"
                    if decision:
                        ids.add(decision)
                    # Isolate the experiment gate from delivery checks and the ordinary job.
                    took = (
                        0.050001 if org == B and due >= began[0] + job.WARM_S + 2 * phase else 0.04
                    )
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
        lightweight=shape == "install",
    )
    result = job.orgs(args, json.loads(job.BASELINE.read_text()), target, "unused", tmp_path)
    info = result["diagnostics"]
    assert "private-" not in json.dumps(result, allow_nan=False)
    assert primed == ([0.0] if trial.controlled else [])
    assert began == [job.STARTING_S + (0.5 if trial.controlled else 0)] * 3
    assert info["priming"]["recorded"] == (4 if trial.controlled else 0)
    assert info["stop_confirmed"] and info["limits_by_worker"] == [limits] * workers
    assert info["lightweight"] == args.lightweight
    assert info["check_idle_socket"] is True
    assert result["connections"]["budget"]["total"] == 11 * workers
    for org, schedule in info["schedule"].items():
        assert set(schedule["observed_by_worker"]) == {str(w) for w in range(workers)}
        assert schedule["planned"] == schedule["confirmed"] > 0
        for name, groups in info["phases"].items():
            if org in groups:
                assert len(groups[org]["by_worker"]) == workers
                assert all(c[name]["timely"] > 0 for c in schedule["clients"].values())
    assert info["routing"] == arm and info["mirrored"] == trial.mirror
    assert info["observed"] == meter and info["scored"] == scored
    assert info["phases"]["beside"][A]["offered_per_s"] == pytest.approx(
        2 * result["capacity"] * 16 / 28
    )
    assert info["phases"]["alone"][B]["offered_per_s"] == result["capacity"] / 10
    assert info["phases"]["stopped"][A]["completed_in_phase"] > 0
    assert info["isolation"]["limit_ms"] == 48.0
    assert info["isolation"]["beside_p99_ms"] == pytest.approx(50.001)
    assert result["b_p99_s"]["beside"] == 0.050001
    assert len(info["failures"]) == 2 and all("1.20" in f for f in info["failures"])
    assert len(result["failures"]) == (2 if scored else 0)
    assert result["delay_ms"] == job.SHAPES[shape].delay_ms
    assert set(result["lock_share"]) == set(job.PHASES)
    assert all(len(shares) == phase for shares in result["lock_share"].values())
    assert reads == 4 and result["lock_share"]["stopped"][-1] == 0.01
    assert result["lock_share"]["alone"][0] == 0.002
    assert result["longest_hold_stopped_s"] == pytest.approx(0.013)


def test_only_the_new_driver_installs_the_worker_label_at_the_fixture_seam(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from tests.support import e3_latency_server, load_server

    captured: list[list[str]] = []
    observed: list[tuple[str, int, str]] = []
    modes: list[bool] = []

    def fake_install(path: str, worker: int, meter: str) -> dict[str, Any]:
        observed.append((path, worker, meter))
        return {}

    def fake_serve(
        port: str,
        db: str,
        control: str,
        key: str,
        log: str,
        observe: str,
        *,
        lightweight: bool = False,
    ) -> None:
        modes.append(lightweight)
        load_server._observe(observe)

    class Inline:
        def __init__(self, target: Any):
            self.start = target

        def join(self, _: int) -> None: ...

    class Process:
        def __init__(self, args: list[str], **_: Any):
            captured.append(args)

        def poll(self) -> int:
            return 0

        def wait(self, _: int) -> int:
            return 0

    stub = SimpleNamespace(close=lambda: None)
    listener = SimpleNamespace(accept=lambda: stub, address=("", 1), close=lambda: None)
    monkeypatch.setattr(job, "Listener", lambda *args, **kwargs: listener)
    monkeypatch.setattr(job, "threading", SimpleNamespace(Thread=Inline))
    monkeypatch.setattr(job, "subprocess", SimpleNamespace(Popen=Process))
    monkeypatch.setattr(job, "_wait_up", lambda *_: None)
    monkeypatch.setattr(job.bench, "_free_port", lambda: 10 + len(captured))
    monkeypatch.setattr(job.secrets, "token_bytes", lambda _: b"fake")
    monkeypatch.setattr(job.sys, "path", job.sys.path.copy())
    monkeypatch.setattr(e3_latency_server, "install", fake_install)
    monkeypatch.setattr(load_server, "serve", fake_serve)
    for trial, meter, light in (
        (None, None, False),
        (Trial("skewed"), "off", False),
        (Trial("skewed", observe=True), "on", True),
        (Trial("skewed", observe=True, wire=True), "wire", False),
        (Trial("natural", observe=True, wire=True), "wire", True),
    ):
        captured.clear()
        observed.clear()
        modes.clear()
        run = job.Run(job.ROOT, "", "", "trial", {}, tmp_path, trial=trial, lightweight=light)
        with job.servers(run, 2):
            assert run.ports == [10, 11]
        for command in captured:
            if trial:
                assert command[2].endswith("e3_latency_server.py")
                e3_latency_server.main(*command[3:])
            else:
                assert command[2] == str(job.SERVER) and command[4] == "serve"
        assert observed == ([(job.DECIDE, w, meter) for w in (0, 1)] if meter else [])
        assert modes == ([light, light] if trial else [])


def test_aborted_experiments_leave_a_failed_record_without_exposing_raw_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def aborted(*_: Any) -> None:
        raise job.TrialError("priming") from ValueError("private-details")

    monkeypatch.setattr(job, "orgs", aborted)
    monkeypatch.setattr(job, "_commit", lambda _: "unit")
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    path = tmp_path / "failed.json"
    summary = tmp_path / "failed.md"
    tree = tmp_path / "private" / "checkout"
    result = job.main(
        [
            "--tree",
            str(tree),
            "--part",
            "orgs",
            "--shape",
            "two-5ms",
            "--routing",
            "balanced",
            "--lightweight",
            "--mirror",
            "--json",
            str(path),
            "--summary",
            str(summary),
        ]
    )
    body = json.loads(path.read_text())
    assert result == 1
    # The report names the checkout, which can live under /private on macOS.
    # Exclude only its exact, expected occurrence in each output.
    location = str(tree.resolve())
    assert body.pop("tree") == location
    heading = f"tree `{location}`, capacity from"
    text = summary.read_text()
    assert text.count(heading) == 1
    assert "private" not in json.dumps(body) + text.replace(heading, "", 1)
    assert "priming" in body["failures"][0] and "FAILED" in summary.read_text()
    assert body["parts"]["orgs"]["diagnostics"]["aborted"] == "priming"
    assert body["parts"]["orgs"]["diagnostics"]["mirrored"]
    assert body["parts"]["orgs"]["diagnostics"]["lightweight"]
    assert body["parts"]["orgs"]["diagnostics"]["check_idle_socket"] is True


def test_no_recorded_prime_can_earn_progress_again_or_hide_a_missing_stop() -> None:
    from tests.support.e3_latency_routing import Plan

    phases = {"alone": (0.0, 1.0), X: (1.0, 2.0), "beside": (2.0, 3.0), "stopped": (3.0, 4.0)}
    offers = {A: Plan(2, 4, 2, 1), B: Plan(0, 4, 2, 1), X: Plan(1, 2, 2, 1)}
    recorded = {"p0", "p1", "p2"}  # p3 missing
    rows: dict[str, tuple[float, list[job.Answer]]] = {}
    for org, plan in offers.items():
        answers = []
        for n, due in enumerate(plan.due(0)):
            decision = None if org == X else f"{org}-{n}"
            if decision:
                recorded.add(decision)
            answers.append(
                job.Answer(
                    org,
                    due,
                    due,
                    0.010,
                    401 if org == X else 200,
                    decision=decision,
                    ordinal=n,
                    keyed=n % 2 == 0,
                    worker=int(org == B),
                    confirmed_worker=int(org == B),
                    confirmed_keyed=n % 2 == 0,
                    mixed=True,
                )
            )
        rows[org] = (plan.rate, answers)
    rows[A][1][0].decision = "p0"
    found: dict[str, Any] = {"failures": []}
    job._diagnose(
        found,
        "segregated",
        [{"limits": {}}] * 2,
        phases,
        rows,
        recorded,
        experiment=Trial("segregated"),
        plans=offers,
        priming=({"p0", "p1", "p2", "p3"}, [{}, {}]),
        stop_confirmed=False,
    )
    assert found["diagnostics"]["phases"]["beside"][A]["successes"] == 1
    assert any("priming harness" in f for f in found["failures"])
    assert any("stopped harness" in f for f in found["failures"])
