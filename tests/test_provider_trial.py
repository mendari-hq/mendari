# SPDX-License-Identifier: Apache-2.0
"""ADR-0032 section 7. Four serving configurations, one synthetic allowance."""

from __future__ import annotations

import json
import socket
from dataclasses import asdict, replace
from typing import Any

import httpx
import pytest

from tests.support import provider_trial as trial

# One warmup and ten labelled decisions in each arm. Even the timeout and recovery
# draws must fit, with one possible retry for every draw.
ATTEMPT = trial.Attempt(input_tokens=10, output_tokens=5, microusd=1_000)
LIMITS = trial.Limits(
    charges=132, attempts=264, input_tokens=2_640, output_tokens=1_320, microusd=264_000
)


def forbidden(*args: Any, **kwargs: Any) -> None:
    pytest.fail("unexpected transport")


@pytest.mark.parametrize(
    "field", ["charges", "attempts", "input_tokens", "output_tokens", "microusd"]
)
def test_one_short_across_arms_refuses_before_the_first_attempt(
    field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(httpx.MockTransport, "handle_request", forbidden)
    with pytest.raises(ValueError, match=field):
        trial.run(replace(LIMITS, **{field: getattr(LIMITS, field) - 1}), attempt=ATTEMPT)


@pytest.mark.parametrize("value", [None, -1, 0, True, 1_000.0, "1000"])
def test_missing_or_inexact_amounts_never_reach_a_provider(
    value: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(httpx.MockTransport, "handle_request", forbidden)
    with pytest.raises(ValueError):
        trial.run(LIMITS, attempt=replace(ATTEMPT, microusd=value))
    with pytest.raises(ValueError):
        trial.run(replace(LIMITS, microusd=value), attempt=ATTEMPT)


def test_no_defaults_for_money_or_permission(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx.MockTransport, "handle_request", forbidden)
    with pytest.raises(ValueError):
        trial.run(None, attempt=ATTEMPT)
    with pytest.raises(ValueError):
        trial.run(LIMITS, attempt=None)
    for shapes in ((), ("3", "3"), ("3", "unknown"), ("3", "1+1")):
        with pytest.raises(ValueError):
            trial.run(LIMITS, attempt=ATTEMPT, shapes=shapes)
    # One microdollar under this ceiling is invisible to float arithmetic.
    large = 2**53 + 1
    with pytest.raises(ValueError, match="microusd"):
        trial.run(
            replace(LIMITS, microusd=264 * large - 1), attempt=replace(ATTEMPT, microusd=large)
        )


@pytest.mark.parametrize(
    "change",
    [
        {"cost_usd": None},
        {"cost_usd": 0.0010001},
        {"input_tokens": 11},
        {"output_tokens": 6},
    ],
)
def test_even_a_late_bad_quote_stops_the_whole_plan(
    change: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = trial.answer
    count = 0

    def unbounded(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal count
        count += 1
        body = original(*args, **kwargs)
        if count == 4:
            body["usage"].update(change)
        return body

    monkeypatch.setattr(trial, "answer", unbounded)
    monkeypatch.setattr(httpx.MockTransport, "handle_request", forbidden)
    with pytest.raises(ValueError):
        trial.run(LIMITS, attempt=ATTEMPT)
    assert count >= 4


@pytest.mark.parametrize("field", ["service_version", "model"])
def test_a_changed_version_on_the_wire_aborts_even_on_a_nonwinning_draw(
    field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = httpx.MockTransport.handle_request
    seen = 0

    def changed(self: httpx.MockTransport, request: httpx.Request) -> httpx.Response:
        nonlocal seen
        response = original(self, request)
        seen += 1
        if seen == 2:
            return httpx.Response(200, json={**response.json(), field: "different"})
        return response

    monkeypatch.setattr(httpx.MockTransport, "handle_request", changed)
    with pytest.raises(ValueError, match="version"):
        trial.run(LIMITS, attempt=ATTEMPT)
    assert seen == 2


def test_a_retry_consumes_another_full_reservation_but_no_second_charge() -> None:
    budget = trial.Envelope(trial.Limits(1, 2, 20, 10, 2_000), ATTEMPT)
    budget.admit("a")
    budget.admit("a")
    assert budget.used == trial.Limits(1, 2, 20, 10, 2_000)
    with pytest.raises(ValueError):
        budget.admit("a")
    with pytest.raises(ValueError):
        budget.admit("b")
    assert budget.used == trial.Limits(1, 2, 20, 10, 2_000)


@pytest.mark.parametrize(
    "field", ["charges", "attempts", "input_tokens", "output_tokens", "microusd"]
)
def test_admission_also_checks_each_remaining_limit(field: str) -> None:
    two = trial.Limits(2, 2, 20, 10, 2_000)
    envelope = trial.Envelope(replace(two, **{field: getattr(two, field) - 1}), ATTEMPT)
    envelope.admit("first")
    with pytest.raises(ValueError, match=field):
        envelope.admit("second")
    assert envelope.used == trial.Limits(1, 1, 10, 5, 1_000)


def test_a_wire_price_just_above_the_limit_must_not_round_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = httpx.MockTransport.handle_request
    first = True

    def over(self: httpx.MockTransport, request: httpx.Request) -> httpx.Response:
        nonlocal first
        response = original(self, request)
        if not first:
            return response
        first = False
        value = response.content.replace(b"0.001", b"0.001000000000000000001")
        assert value != response.content
        return httpx.Response(200, content=value)

    monkeypatch.setattr(httpx.MockTransport, "handle_request", over)
    with pytest.raises(ValueError, match="price"):
        trial.run(LIMITS, attempt=ATTEMPT)


def test_a_duplicate_identity_is_not_a_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trial.upstream, "derive", lambda *args: "same-draw")
    with pytest.raises(ValueError, match="identity"):
        trial.run(LIMITS, attempt=ATTEMPT)


def test_matched_decisions_retry_outage_probe_and_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket.socket, "__init__", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    observed: list[str] = []
    keys: set[str] = set()
    original = trial.TestClient.post

    def watch(client: Any, path: str, **kwargs: Any) -> Any:
        assert path == "/api/agents/clinic/repeat-trial/decide"
        assert kwargs["headers"]["Idempotency-Key"] not in keys
        keys.add(kwargs["headers"]["Idempotency-Key"])
        response = original(client, path, **kwargs)
        observed.append(response.json()["id"])
        return response

    monkeypatch.setattr(trial.TestClient, "post", watch)
    report = trial.run(LIMITS, attempt=ATTEMPT)
    assert not report["external"] and not report["qualifying"]
    assert report["required"] == report["limits"] == asdict(LIMITS)
    assert report["reserved"] == asdict(trial.Limits(122, 134, 1_340, 670, 134_000))
    assert len(set(observed)) == len(observed) == 44
    encoded = json.dumps(report, allow_nan=False)
    for private in (*observed, *keys, "mendari-up1-", "agent.test", "metformin", "message"):
        assert private not in encoded

    shape = report["shapes"]["3"]
    assert shape["warmups_per_arm"] == 1 and shape["agent_digest"]
    assert tuple(shape["arms"]) == ("serial", "width2", "circuit", "both")
    for name, arm in shape["arms"].items():
        breaker = name in {"circuit", "both"}
        assert arm["breaker"] == breaker
        assert arm["width"] == (2 if name in {"width2", "both"} else 1)
        assert arm["verified"] and arm["service_versions"] == {"2.1.0": 19 if breaker else 24}
        assert arm["charges"] == (28 if breaker else 33)
        assert arm["attempts"] == arm["charges"] + 3 and arm["retries"] == 3
        assert arm["paid_calls"] == (19 if breaker else 24)
        assert arm["unknown_calls"] == arm["full_timeouts"] == 9
        assert arm["clipped_timeouts"] == 0 and arm["cost_microusd"] is None
        assert arm["priced_microusd"] == arm["paid_calls"] * 1_000
        assert arm["input_tokens"] == 10 * arm["paid_calls"]
        assert arm["output_tokens"] == 5 * arm["paid_calls"]
        assert arm["events"] == (
            {"open": 1, "refused": 1, "probe": 1, "close": 1} if breaker else {}
        )
        assert arm["refused_draws"] == (5 if breaker else 0)
        assert arm["recovery_simulated_s"] == (10 if breaker else None)
        assert arm["labelled"] == arm["endpoint_ms"]["n"] == 10
        latency = arm["endpoint_ms"]
        assert 0 < latency["p50"] <= latency["p95"] == latency["p99"]
        assert arm["wrong_automated"] == (1 if breaker else 2)
        assert arm["automated"] == (4 if breaker else 6)
        assert arm["wrong_per_labelled"] == arm["wrong_automated"] / 10
        assert arm["wrong_per_automated"] == arm["wrong_automated"] / arm["automated"]
        assert arm["critical_automated"] == (0 if breaker else 1)
        assert arm["critical_labelled"] == 2
        assert arm["review"] == (2 if breaker else 1)
        assert arm["abstain"] == (4 if breaker else 3)
        assert arm["provider_errors"] == 2 * arm["abstain"]

    paired = shape["paired_vs_serial"]
    assert set(paired) == {"width2", "circuit", "both"}
    assert not paired["width2"]["changes"]
    for name in ("circuit", "both"):
        pair = paired[name]
        assert pair["n"] == pair["endpoint_delta_ms"]["n"] == 10
        assert pair["lost_correct"] == pair["avoided_wrong"] == 1
        assert pair["newly_automated"] == pair["newly_wrong"] == 0
        assert pair["cost_per_extra_correct_microusd"] is None
        assert [(row["id"], row["cause"]) for row in pair["changes"]] == [
            ("ex-06", "refused"),
            ("ex-11", "probe"),
        ]
