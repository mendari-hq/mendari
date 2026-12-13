# SPDX-License-Identifier: Apache-2.0
"""ADR-0032 offline timing evidence. The caller's existing errors stay unchanged."""

from __future__ import annotations

import socket
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpcore
import httpx
import pytest

from mendari.core import clock
from mendari.errors import ProviderError
from mendari.providers import availability, deadline, http
from mendari.providers.base import measuring


@dataclass
class Time:
    now: float = 100.0

    def wait(self, duration: float) -> None:
        self.now += duration


@pytest.fixture
def tick(monkeypatch: pytest.MonkeyPatch) -> Iterator[Time]:
    time = Time()
    monkeypatch.setattr(deadline, "_STOP", None)
    with clock.override(
        utc=lambda: datetime(2026, 12, 12, tzinfo=UTC),
        monotonic=lambda: time.now,
        sleep=time.wait,
    ):
        yield time


class Body(httpx.SyncByteStream):
    def __init__(self, tick: Time, length: float, *, fail: bool = True, drain: float | None = None):
        self.tick, self.length, self.fail, self.drain = tick, length, fail, drain

    def __iter__(self) -> Iterator[bytes]:
        if self.drain is not None:
            deadline.stop_by(self.tick.now + self.drain)
        self.tick.wait(self.length)
        if self.fail:
            raise httpx.ReadTimeout("synthetic timeout")
        yield b'{"answer":42}'


def send(response: httpx.Response, *, timeout: float = 1) -> object:
    with httpx.Client(transport=httpx.MockTransport(lambda _: response)) as client:
        return http.post_json(
            client, "https://trial.invalid/agent", {}, headers={}, timeout_s=timeout, allowed=True
        )


@pytest.mark.parametrize(
    ("duration", "timeout", "budget", "drain", "expected"),
    [
        (0.999, 1, 10, None, False),
        (1, 1, 10, None, True),
        (2, 1, 10, None, True),
        (2, 30, 40, None, False),
        (2, 1, 1, None, False),
        (2, 1, 0.25, None, False),
        (2, 1, 3, 1, False),
        (2, 1, 3, 0.25, False),
        (1, 1, 3, 1.001, True),
        (1, 1, None, None, True),
    ],
)
def test_only_a_started_full_attempt_that_ends_before_both_limits_qualifies(
    tick: Time,
    duration: float,
    timeout: float,
    budget: float | None,
    drain: float | None,
    expected: bool,
) -> None:
    with (
        deadline.decision_deadline(budget),
        availability.observe() as seen,
        pytest.raises(ProviderError) as failed,
    ):
        send(httpx.Response(200, stream=Body(tick, duration, drain=drain)), timeout=timeout)
    assert failed.value.code == "timeout"
    assert seen.attempts == 1 and seen.started and seen.full_timeout is expected
    assert not availability.observing()


def test_late_body_without_transport_exception_and_decision_cut_have_distinct_causes(
    tick: Time,
) -> None:
    for limit, eligible in ((5, True), (0.5, False)):
        with (
            deadline.decision_deadline(limit),
            availability.observe() as seen,
            pytest.raises(ProviderError) as failed,
        ):
            send(httpx.Response(200, stream=Body(tick, 1.1, fail=False)))
        assert failed.value.code == "timeout" and seen.full_timeout is eligible


@pytest.mark.parametrize("waits", [False, True])
def test_a_measured_run_cannot_update_or_inherit_live_timing(tick: Time, waits: bool) -> None:
    with availability.observe() as outer:
        with measuring(waits=waits):
            with pytest.raises(ProviderError):
                send(httpx.Response(200, stream=Body(tick, 2)))
            with availability.observe() as inner, pytest.raises(ProviderError):
                send(httpx.Response(200, stream=Body(tick, 2)))
        assert outer.attempts == inner.attempts == 0
        with availability.observe() as active, pytest.raises(ProviderError):
            send(httpx.Response(200, stream=Body(tick, 2)))
        assert active.full_timeout and outer.attempts == 0
        assert send(httpx.Response(200, json={"answer": 42})) == {"answer": 42}
    assert outer.attempts == 1 and outer.started and not outer.full_timeout


@pytest.mark.parametrize("code", [401, 403, 404, 429, 500, 529])
def test_status_is_not_a_timeout_even_after_a_full_wait(tick: Time, code: int) -> None:
    def status(request: httpx.Request) -> httpx.Response:
        tick.wait(2)
        return httpx.Response(code)

    with (
        httpx.Client(transport=httpx.MockTransport(status)) as client,
        availability.observe() as seen,
        pytest.raises(ProviderError) as error,
    ):
        http.post_json(client, "https://trial.invalid/", {}, headers={}, timeout_s=1, allowed=True)
    assert error.value.code != "timeout" and not seen.full_timeout
    assert seen.attempts == 1 and seen.started
    assert "trial.invalid" not in repr(seen)


@pytest.mark.parametrize("started", [False, True])
def test_timeout_before_response_requires_evidence_of_a_started_attempt(
    tick: Time, started: bool
) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        if started:
            # This custom transport starts an attempt without a Budgeted stream.
            attempt = http._ATTEMPT.get()
            assert attempt is not None
            attempt.ends()
        tick.wait(2)
        raise httpx.ReadTimeout("synthetic early error")

    with (
        httpx.Client(transport=httpx.MockTransport(fail)) as client,
        availability.observe() as seen,
        pytest.raises(ProviderError) as failed,
    ):
        http.post_json(client, "https://trial.invalid/", {}, headers={}, timeout_s=1, allowed=True)
    assert failed.value.code == "timeout" and seen.full_timeout is started
    assert seen.started is started


@pytest.mark.parametrize("last", ["ok", "timeout", "malformed", "truncated"])
def test_retries_preserve_only_the_final_attempt_timeout(tick: Time, last: str) -> None:
    attempted = []

    def answer(request: httpx.Request) -> httpx.Response:
        attempted.append(tick.now)
        if len(attempted) == 1:
            tick.wait(1)
            return httpx.Response(429, headers={"retry-after": "0"})
        if last == "malformed":
            return httpx.Response(200, content=b"missing")
        return httpx.Response(200, stream=Body(tick, 0.1 if last == "ok" else 1, fail=last != "ok"))

    with (
        httpx.Client(transport=httpx.MockTransport(answer)) as client,
        availability.observe() as seen,
        deadline.decision_deadline(1.5 if last == "truncated" else 5),
    ):
        try:
            got = http.post_json(
                client,
                "https://trial.invalid/",
                {},
                headers={},
                timeout_s=1,
                retries=1,
                allowed=True,
            )
        except ProviderError as failed:
            assert failed.code == ("invalid_response" if last == "malformed" else "timeout")
            assert last != "ok"
        else:
            assert last == "ok" and got == {"answer": 42}
    assert seen.attempts == len(attempted) == 2
    assert seen.full_timeout is (last == "timeout")


def test_no_implicit_observation_or_preflight_sample(tick: Time) -> None:
    assert not availability.observing()
    assert send(httpx.Response(200, json={"a": 1})) == {"a": 1}
    with (
        availability.observe() as seen,
        deadline.deadline_until(tick.now),
        pytest.raises(ProviderError) as failed,
    ):
        send(httpx.Response(200, json={"a": 1}))
    assert failed.value.code == "timeout"
    assert seen.attempts == 0 and not seen.started and not seen.full_timeout


@pytest.mark.parametrize("cause", ["pool", "lookup", "proxy", "reset"])
def test_deployment_refusals_and_unrelated_failures_do_not_count_as_full_timeouts(
    tick: Time, cause: str
) -> None:
    def unavailable(request: httpx.Request) -> httpx.Response:
        http._within(1, httpx.ReadTimeout)
        tick.wait(2)
        if cause == "pool":
            raise httpx.PoolTimeout("unused")
        if cause == "lookup":
            raise httpx.ConnectTimeout("unused") from http.NoLookup()
        if cause == "proxy":
            raise httpx.ConnectTimeout("unused") from http.ProxyUnreachable("unused")
        raise httpx.ReadError("unused")

    with (
        httpx.Client(transport=httpx.MockTransport(unavailable)) as client,
        availability.observe() as seen,
        pytest.raises(ProviderError) as error,
    ):
        http.post_json(client, "https://trial.invalid/", {}, headers={}, timeout_s=1, allowed=True)
    assert error.value.code != "timeout" and not seen.full_timeout


def test_time_waiting_before_an_attempt_begins_is_not_provider_time(tick: Time) -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        tick.wait(10)
        http._within(1, httpx.ReadTimeout)
        tick.wait(0.1)
        raise httpx.ReadTimeout("unused")

    with (
        httpx.Client(transport=httpx.MockTransport(refused)) as client,
        availability.observe() as seen,
        pytest.raises(ProviderError) as failure,
    ):
        http.post_json(client, "https://trial.invalid/", {}, headers={}, timeout_s=1, allowed=True)
    assert failure.value.code == "timeout" and seen.started and not seen.full_timeout


@pytest.mark.parametrize("cleanup", [0.249, 0.25, 1.5])
def test_cleanup_after_an_early_timeout_does_not_count_as_a_provider_wait(
    tick: Time, cleanup: float
) -> None:
    class Closing(Body):
        def close(self) -> None:
            tick.wait(cleanup)

    with availability.observe() as seen, pytest.raises(ProviderError) as failed:
        send(httpx.Response(200, stream=Closing(tick, 0.75)))
    assert failed.value.code == "timeout"
    assert seen.started and not seen.full_timeout


@pytest.mark.parametrize("code", [200, 529])
@pytest.mark.parametrize("delay", [0.1, 1.25])
@pytest.mark.parametrize("error", [httpx.ReadError, httpx.ReadTimeout])
def test_a_superseding_close_failure_is_neutral(
    tick: Time, code: int, delay: float, error: type[httpx.HTTPError]
) -> None:
    class Closing(Body):
        def close(self) -> None:
            tick.wait(1.5)
            raise error("synthetic cleanup")

    with availability.observe() as seen, pytest.raises(ProviderError) as failed:
        send(httpx.Response(code, stream=Closing(tick, delay, fail=False)))
    assert failed.value.code == (
        "timeout" if error is httpx.ReadTimeout else "provider_unavailable"
    )
    assert seen.attempts == 1 and not seen.full_timeout


@pytest.mark.parametrize("retry", [True, False])
def test_a_connection_reset_after_a_full_read_timeout_replaces_the_observation(
    tick: Time, retry: bool
) -> None:
    class Closing(Body):
        def close(self) -> None:
            raise httpx.ReadError("synthetic reset")

    statuses = [429, 200] if retry else [200]

    def send_next(request: httpx.Request) -> httpx.Response:
        status = statuses.pop(0)
        if status == 429:
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(200, stream=Closing(tick, 2))

    with (
        httpx.Client(transport=httpx.MockTransport(send_next)) as client,
        availability.observe() as seen,
        pytest.raises(ProviderError) as failure,
    ):
        http.post_json(
            client,
            "https://trial.invalid/",
            {},
            headers={},
            timeout_s=1,
            retries=1,
            allowed=True,
        )
    assert not statuses and failure.value.code == "provider_unavailable"
    assert seen.attempts == 1 + int(retry) and not seen.full_timeout


@pytest.mark.parametrize(
    ("stage", "close_timeout"),
    [("write", False), ("headers", False), ("body", False), ("headers", True), ("body", True)],
)
@pytest.mark.parametrize("first_status", [None, 429, 529])
@pytest.mark.parametrize("duration", [0.75, 1.0])
def test_real_http11_teardown_never_supplies_the_last_quarter_second_of_a_timeout(
    tick: Time, stage: str, first_status: int | None, duration: float, close_timeout: bool
) -> None:
    """Real protocol and exception mapping over a synthetic stream, no socket."""
    attempts = []
    closed: list[float] = []

    class Stream(httpcore.NetworkStream):
        def __init__(self, status: int | None):
            self.status = status
            self.first = True

        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            if self.status is not None:
                return (
                    f"HTTP/1.1 {self.status} Retry\r\nContent-Length: 0\r\n"
                    "Connection: close\r\nRetry-After: 0\r\n\r\n"
                ).encode()
            if stage == "body" and self.first:
                self.first = False
                return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n"
            tick.wait(duration)
            if close_timeout:
                raise httpcore.ReadError("synthetic interrupted read")
            raise httpcore.ReadTimeout("synthetic read")

        def write(self, buffer: bytes, timeout: float | None = None) -> None:
            if self.status is None and stage == "write":
                tick.wait(duration)
                raise httpcore.WriteTimeout("synthetic write")

        def close(self) -> None:
            if self.status is None:
                closed.append(tick.now)
                tick.wait(0.25)
                if close_timeout:
                    raise httpcore.ReadTimeout("synthetic close")

    class Backend(httpcore.NetworkBackend):
        def connect_tcp(self, *a: Any, **kw: Any) -> httpcore.NetworkStream:
            attempts.append(tick.now)
            return http._BudgetedStream(Stream(first_status if len(attempts) == 1 else None))

    class Transport(httpx.HTTPTransport):
        def __init__(self) -> None:
            self._pool = httpcore.ConnectionPool(
                network_backend=Backend(), max_keepalive_connections=0
            )

    with (
        httpx.Client(transport=Transport()) as client,
        availability.observe() as seen,
        deadline.decision_deadline(10),
        pytest.raises(ProviderError) as failure,
    ):
        http.post_json(
            client, "http://trial.invalid/", {}, headers={}, timeout_s=1, retries=1, allowed=True
        )
    assert failure.value.code == "timeout" and seen.started
    assert seen.attempts == len(attempts) == 1 + int(first_status is not None)
    assert closed and closed[0] == attempts[-1] + duration
    assert tick.now >= attempts[-1] + 1
    assert seen.full_timeout is (duration == 1 and not close_timeout)


@pytest.mark.parametrize("operation", ["connect", "tls", "addresses"])
@pytest.mark.parametrize("duration", [0.75, 1.0])
def test_only_the_failed_connect_or_tls_operation_owns_its_time(
    tick: Time, monkeypatch: pytest.MonkeyPatch, operation: str, duration: float
) -> None:
    addresses: list[str] = []
    closed: list[float] = []

    class MemorySocket:
        def setsockopt(self, *args: Any) -> None:
            pass

        def settimeout(self, seconds: float) -> None:
            assert seconds == 1

        def close(self) -> None:
            closed.append(tick.now)
            tick.wait(0.25)

    def connect(address: tuple[str, int], *a: Any, **kw: Any) -> MemorySocket:
        addresses.append(address[0])
        if operation == "addresses" and len(addresses) > 1:
            tick.wait(0.25)
            raise OSError("second address")
        if operation != "tls":
            tick.wait(duration)
            raise TimeoutError("synthetic connect")
        return MemorySocket()

    def handshake(sock: MemorySocket, **kwargs: Any) -> None:
        tick.wait(duration)
        raise TimeoutError("synthetic TLS")

    tls = httpx.create_ssl_context()
    monkeypatch.setattr(tls, "wrap_socket", handshake)
    began = tick.now

    def request(_: httpx.Request) -> httpx.Response:
        try:
            stream = http.Budgeted().connect_tcp("trial.invalid", 443, timeout=1)
            stream.start_tls(tls, "trial.invalid", 1)
        except httpcore.ConnectTimeout as error:
            tick.wait(0.5)
            raise httpx.ConnectTimeout("translated") from error
        raise AssertionError("the trial should not connect")

    candidates = ["192.0.2.1", "192.0.2.2"] if operation == "addresses" else ["192.0.2.1"]
    monkeypatch.setattr(http, "looked_up", lambda *args: candidates)
    monkeypatch.setattr(socket, "create_connection", connect)
    with (
        httpx.Client(transport=httpx.MockTransport(request)) as client,
        availability.observe() as seen,
        pytest.raises(ProviderError) as failure,
    ):
        http.post_json(client, "https://trial.invalid", {}, headers={}, timeout_s=1, allowed=True)
    assert failure.value.code == "timeout" and seen.started
    assert addresses == (candidates if duration < 1 else candidates[:1])
    assert closed == ([began + duration] if operation == "tls" else [])
    assert seen.full_timeout is (operation != "tls" and duration == 1)


def test_a_cleanup_timeout_with_a_different_cause_cannot_reuse_the_original_clock(
    tick: Time,
) -> None:
    class Wire(httpcore.NetworkStream):
        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            tick.wait(1)
            raise httpcore.ReadTimeout("original")

    def request(_: httpx.Request) -> httpx.Response:
        try:
            http._BudgetedStream(Wire()).read(1, 1)
        except httpcore.ReadTimeout:
            raise httpx.ReadTimeout("superseding") from httpcore.ReadTimeout("cleanup")
        raise AssertionError("expected a timeout")

    with (
        httpx.Client(transport=httpx.MockTransport(request)) as client,
        availability.observe() as seen,
        pytest.raises(ProviderError) as failed,
    ):
        http.post_json(client, "https://trial.invalid", {}, headers={}, timeout_s=1, allowed=True)
    assert failed.value.code == "timeout" and seen.started and not seen.full_timeout
