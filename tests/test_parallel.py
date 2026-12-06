# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import base64
import contextvars
import json
import time

import pytest

from mendari.parallel import parallel_map
from mendari.providers.credentials import vercel_oidc_token


def test_workers_keep_the_callers_context() -> None:
    request = contextvars.ContextVar("request", default="none")

    def run() -> list[str]:
        request.set("request-1")
        return parallel_map(lambda _: request.get(), range(20), workers=4)

    assert contextvars.copy_context().run(run) == ["request-1"] * 20


def test_workers_see_the_requests_vercel_oidc_token(monkeypatch: object) -> None:
    # On Vercel the token arrives in the request's headers (a context variable); evaluations
    # ran decisions in bare worker threads, so on a cold instance every remote call failed with
    # credential_unavailable.
    from vercel.headers import set_headers

    def part(data: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    token = ".".join([part({"alg": "none"}), part({"exp": int(time.time()) + 3600}), "sig"])

    def run() -> list[str]:
        set_headers({"x-vercel-oidc-token": token})
        return parallel_map(lambda _: vercel_oidc_token(), range(8), workers=4)

    assert contextvars.copy_context().run(run) == [token] * 8


def test_results_keep_input_order() -> None:
    assert parallel_map(lambda n: n * n, range(50), workers=8) == [n * n for n in range(50)]
    assert parallel_map(lambda n: n, [3, 1, 2], workers=1) == [3, 1, 2]


def test_an_interrupt_cancels_what_has_not_started() -> None:
    """Ctrl-C (or any error) while waiting stops the rest of a dataset: a remote provider is not
    called for every case left in the queue."""
    import threading
    import time

    started: list[int] = []
    lock = threading.Lock()

    def slow(item: int) -> int:
        with lock:
            started.append(item)
        if item == 0:
            raise KeyboardInterrupt  # the first result waited on is an interrupt
        time.sleep(0.05)
        return item

    with pytest.raises(KeyboardInterrupt):
        parallel_map(slow, range(200), workers=4)
    time.sleep(0.2)  # what was running finishes; nothing queued starts
    assert len(started) < 20


def test_an_error_after_a_slow_item_cancels_at_once() -> None:
    """The futures were waited on in input order: an error in item 1 was not seen, and nothing
    was cancelled, until item 0 finished, while the pool kept starting the rest (each a paid
    call in a real run). The first error now cancels at once: `cancelled` is called while item
    0 still runs (here it is what ends item 0), and nothing queued starts."""
    import threading

    started: list[int] = []
    lock = threading.Lock()
    told = threading.Event()

    def fn(item: int) -> int:
        with lock:
            started.append(item)
        if item == 0:
            told.wait(timeout=5)  # a slow case: ends when the map is told to stop
            return item
        if item == 1:
            raise RuntimeError("case 1 failed")
        time.sleep(0.01)  # a quick remote call: 2 s for the 198 on one thread
        return item

    with pytest.raises(RuntimeError, match="case 1 failed"):
        parallel_map(fn, range(200), 2, cancelled=told.set)
    assert told.is_set()
    assert len(started) < 100, len(started)  # without the fix: all 200, after a 5 s wait
