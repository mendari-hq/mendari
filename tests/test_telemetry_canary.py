# SPDX-License-Identifier: Apache-2.0
"""Traces and metrics with nothing a patient wrote in them (ADR-0031, section 6;
`core/telemetry.py`).

Three things are held here.

**Every signal is there** (the first part): each span and each instrument the record names,
with each attribute it may carry, from the request down to the store, so that a signal that
stops being emitted fails a test.

**Nothing else is** (the second part): a span or a measurement carries only names on the two
allow-lists, pinned here as the record lists them; an exception that leaves a span leaves its
type and nothing of its message; nothing but `core/telemetry.py` speaks to OpenTelemetry; and a
caller's trace is passed upstream as its `traceparent` alone.

**The canary** (the third part). One string no engine would write is planted in everything the
product takes: a patient's text, a FHIR narrative, what an agent drafts, an action's arguments,
a reviewer's note, a query, a path, a header, a method, and the message of an exception that
leaves each span, under PHI modes `off`, `hash` and `encrypt`. It is then searched for in every
span, every measurement, every log line and every error's body, and in what was sent upstream
as trace context. The last tests plant a leak from test code and show the same search finds it.

The contract test's own marker, in each place a caller's value can go of every documented
operation of a deployment that holds something, is searched for the same way in
`tests/test_telemetry_contract.py`, a file of its own so that the two run side by side.

**What the canary is driven through** is HTTP (every route, documented or not), an agent's
service and an EHR's FHIR server. The command line and the MCP server reach the same hooks,
whose arguments are ids and enumerations (`core/telemetry.py`), and are not driven here.

The listener is `tests/support/otel_capture.py`. Everything is synthetic.
"""

from __future__ import annotations

import ast
import base64
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, get_type_hints

import httpx
import pytest
from fastapi import HTTPException
from fastapi.telemetry import TelemetryConfig
from fastapi.testclient import TestClient
from opentelemetry import context as otel_context
from opentelemetry import metrics, trace
from opentelemetry.trace import SpanKind, StatusCode

from mendari import AuditStore
from mendari import alerts as alerts_module
from mendari.core import clock, db, nesting, telemetry, tenancy
from mendari.core.decision import Decision
from mendari.errors import OutOfTime, StoreBusy, WriterFenced
from mendari.providers.agent import AgentProvider
from mendari.server.app import create_app, quota_alert
from mendari.server.capacity import ModelWork, Slot
from tests.conftest import (
    CALM_ANSWERS,
    CALM_URL,
    CALM_VERSION,
    DEMO_AGENT_DIR,
    HASH_KEY_B64,
    PHI_KEY_B64,
    TRIAGE_DIR,
    encrypt_mode,
    encrypted_store,
    member,
    message,
    releasing,
    security_lines,
    signed_in,
)
from tests.support import cds_messages, otel_capture
from tests.support.cds_messages import HOOK, message_ehr
from tests.support.chart_ehr import ChartEhr
from tests.support.otel_capture import Capture, SpanRecord
from tests.test_openapi_contract import MARKER, sample

ROOT = Path(__file__).resolve().parents[1]
CANARY = "zqcanary7f3k9d2mxw"  # letters and digits only: no encoding of it hides it
# A second one, for the two things of a request an error may name (ADR-0031, section 3: tracked
# apart, and never a body's or a query's value). A lookup that finds nothing names the id it was
# asked for in its 404, and a FHIR search asked to be strict names the search parameter it does
# not know. So this canary may be in such an answer, and nowhere else an input's may not be.
PATH_ID = "zqpathid5h8n3v7c1r"


# A body's key that is a caller's own words, not a field's name: a refusal that says where a
# body is wrong names the route's own fields, and leaves any other key out (`server/errors.py`
# `own_words`; a decision's reasons show such a key as `*`, `Decision.validate`).
KEY = f"what {CANARY} said"


def found(text: str, *canaries: str) -> bool:
    """Whether `text` holds a canary (either, unless told which), whatever its case."""
    return any(canary.lower() in text.lower() for canary in canaries or (CANARY, PATH_ID))


@pytest.fixture
def heard() -> Iterator[Capture]:
    """A listener in place for the test, in this context (`telemetry.override`): what the test
    and the requests it makes emit, and nothing of any other test's."""
    capture = Capture()
    with telemetry.override(
        tracer_provider=capture.tracer_provider, meter_provider=capture.meter_provider
    ):
        yield capture


# -- the module: what may be said, and to whom -----------------------------------------------

# The two allow-lists, as ADR-0031 lists them. A name added to either is added here, by hand.
SPAN_ATTRIBUTES = {
    "http.request.method",
    "http.route",
    "http.response.status_code",
    "mendari.org",
    "mendari.agent.id",
    "mendari.agent.version",
    "mendari.decision.outcome",
    "mendari.decision.priority",
    "mendari.decision.shadow",
    "mendari.decision.workflow_linked",
    "mendari.db.kind",
    "mendari.db.exclusive",
    "mendari.db.outcome",
    "mendari.provider.slot",
    "mendari.provider.variant",
    "mendari.provider.outcome",
    "mendari.error.type",
}
METRIC_ATTRIBUTES = {
    "http.request.method",
    "http.route",
    "http.response.status_class",
    "mendari.agent.id",
    "mendari.decision.outcome",
    "mendari.decision.priority",
    "mendari.decision.shadow",
    "mendari.decision.workflow_linked",
    "mendari.provider.slot",
    "mendari.provider.variant",
    "mendari.provider.outcome",
    "mendari.db.kind",
    "mendari.db.exclusive",
    "mendari.db.outcome",
    "mendari.store.wait",
    "mendari.shed.reason",
    "mendari.turn.at",
    "mendari.idempotency.state",
    "mendari.provider.event",
    "mendari.replay.cause",
    "mendari.wal.outcome",
    "mendari.wal.attempt",
}
# Each instrument the record names, with its kind.
INSTRUMENTS = {
    "mendari.http.requests": "counter",
    "mendari.http.duration_ms": "histogram",
    "mendari.decisions": "counter",
    "mendari.decision.duration_ms": "histogram",
    "mendari.provider.calls": "counter",
    "mendari.provider.draws": "counter",
    "mendari.provider.attempts": "counter",
    "mendari.provider.breaker": "counter",
    "mendari.db.sessions": "counter",
    "mendari.store.busy": "counter",
    "mendari.decide.shed": "counter",
    "mendari.turns.waited": "counter",
    "mendari.turns.forced": "counter",
    "mendari.turns.wait_ms": "histogram",
    "mendari.db.lock_held_ms": "histogram",
    "mendari.decision.rebuilt": "counter",
    "mendari.lock.bytes_over": "counter",
    "mendari.idempotency.requests": "counter",
    "mendari.replay.unavailable": "counter",
    "mendari.store.wal_truncations": "counter",
}


def test_the_allow_lists_are_the_records_and_each_signal_declares_only_names_on_them() -> None:
    assert set(telemetry.SPAN_ATTRIBUTES) == SPAN_ATTRIBUTES
    assert set(telemetry.METRIC_ATTRIBUTES) == METRIC_ATTRIBUTES
    # Aligned: every name on a list is one some signal carries, and no signal carries another.
    assert set().union(*telemetry.SPANS.values()) == SPAN_ATTRIBUTES
    assert set().union(*(metric.attributes for metric in telemetry.METRICS)) == METRIC_ATTRIBUTES
    assert {metric.name: metric.kind for metric in telemetry.METRICS} == INSTRUMENTS
    # What a metric carries of a span's is the same name: one vocabulary, a subset for metrics.
    only_metrics = {
        "http.response.status_class",
        "mendari.store.wait",
        "mendari.shed.reason",
        "mendari.turn.at",
        "mendari.idempotency.state",
        "mendari.provider.event",
        "mendari.replay.cause",
        "mendari.wal.outcome",
        "mendari.wal.attempt",
    }
    assert only_metrics == METRIC_ATTRIBUTES - SPAN_ATTRIBUTES
    # No organization on a metric: one a deployment would keep a series for each of.
    assert "mendari.org" not in METRIC_ATTRIBUTES
    assert telemetry.MAX_METRIC_AGENTS == 64


def test_nobody_listens_unless_a_provider_is_given(heard: Capture) -> None:
    """With no SDK the API hands out its own placeholders, which record nothing: Mendari then
    starts no span and makes no instrument. A listener given for a block is heard in it."""
    with telemetry.override():  # no listener of this block's own: the process's, which is none
        assert not telemetry.listening()
        assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)
        assert type(metrics.get_meter_provider()).__module__.startswith("opentelemetry.metrics")
        with telemetry.start_span("mendari.decision") as span:
            span.set({"mendari.decision.outcome": "AUTO"})
            assert not trace.get_current_span().get_span_context().is_valid
    assert telemetry.listening()
    assert heard.spans == [] and heard.measurements == []
    with telemetry.start_span("mendari.decision", attributes={"mendari.agent.id": "a/b"}):
        assert trace.get_current_span().get_span_context().is_valid
    (kept,) = heard.spans
    assert (kept.name, kept.scope, kept.ended) == ("mendari.decision", "mendari", True)
    assert kept.attributes == {"mendari.agent.id": "a/b"} and kept.kind is SpanKind.INTERNAL


def test_with_nobody_listening_the_api_is_asked_once_in_sixteen_observations(
    heard: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API's answer is the costly part of a hook while no provider is set, so the process's
    listener asks it on its first observation and on every sixteenth after. A provider a
    deployment sets later is heard by then, and kept from then on: the API lets it be set once."""
    asked = {"tracer": 0, "meter": 0}
    given: dict[str, Any] = {"tracer": trace.get_tracer_provider(), "meter": None}
    given["meter"] = metrics.get_meter_provider()

    def provider(kind: str) -> Callable[[], Any]:
        def get() -> Any:
            asked[kind] += 1
            return given[kind]

        return get

    monkeypatch.setattr(trace, "get_tracer_provider", provider("tracer"))
    monkeypatch.setattr(metrics, "get_meter_provider", provider("meter"))
    process = telemetry._Process()
    assert telemetry.ASK_EVERY == 16
    for _ in range(33):
        assert process.heard() == (None, None)
    assert asked == {"tracer": 3, "meter": 3}  # the first observation, the 17th and the 33rd
    given["tracer"] = heard.tracer_provider  # a deployment sets its tracer provider, late
    for _ in range(15):
        assert process.heard() == (None, None)  # not asked: nobody listens yet
    tracer, instruments = process.heard()  # the 49th asks, and hears it
    assert tracer is not None and instruments is None and asked == {"tracer": 4, "meter": 4}
    for _ in range(40):
        assert process.heard() == (tracer, None)
    # Found, the tracer is kept and asked for no more; the meter still is, once in sixteen.
    assert asked == {"tracer": 4, "meter": 6}
    given["meter"] = heard.meter_provider
    assert process.heard(now=True)[1] is not None  # asked now, whatever the count
    before = dict(asked)
    for _ in range(40):
        assert all(part is not None for part in process.heard())
    assert asked == before  # both found: the API is not asked again
    # The other way round, a meter first: it is kept, and only the tracer is asked for again.
    given["tracer"] = trace.ProxyTracerProvider()
    metered = telemetry._Process()
    assert metered.heard()[0] is None and metered.heard()[1] is not None
    before = dict(asked)
    assert metered.heard(now=True)[0] is None
    assert (asked["tracer"], asked["meter"]) == (before["tracer"] + 1, before["meter"])


def test_with_nobody_listening_a_hook_reads_no_clock_and_makes_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a deployment that does not listen pays for a decision: each hook is handed the one
    object that does nothing. No clock is read for it (a simulated clock is read only by the
    work itself), no span is started and no context is attached."""
    read: list[str] = []

    def clock_read() -> float:
        read.append("clock")
        return 0.0

    monkeypatch.setattr(telemetry.clock, "perf_counter", clock_read)
    monkeypatch.setattr(telemetry, "start_span", lambda *_, **__: read.append("span"))
    assert not telemetry.listening()
    org: Callable[[], str | None] = lambda: None  # noqa: E731
    hooks = (
        telemetry.server_request("GET", "/api/audit", traceparent=None, org=org),
        telemetry.deciding("a/b", "1.0.0", shadow=False, linked=False),
        telemetry.provider_call("a/b", "slot", "rules"),
    )
    assert all(hook is telemetry.UNOBSERVED for hook in hooks)
    assert telemetry.db_session("sqlite", True) is None
    telemetry.count_provider_draw("a/b", "slot", "remote", "ok", 1)
    telemetry.count_breaker("close")
    telemetry.turn_waited("start", 0.1, forced=True)
    with telemetry.UNOBSERVED as seen:
        seen.answered(200)
        seen.decided("AUTO", "routine")
    assert read == []


def test_a_listener_for_spans_alone_or_for_measurements_alone_is_given_only_those() -> None:
    """A deployment may set a tracer provider and no meter provider, or the reverse: each
    hook then emits what is listened for, and the rest of it does nothing."""

    def work() -> None:
        with (
            telemetry.server_request("GET", "/api/audit", traceparent=None, org=lambda: None),
            telemetry.deciding("a/b", "1.0.0", shadow=False, linked=False) as seen,
        ):
            with telemetry.provider_call("a/b", "slot", "rules"):
                watched = telemetry.db_session("sqlite", True)
                assert watched is not None
                with watched:
                    telemetry.lock_held("sqlite", 1.0)  # as an exclusive session ends
            seen.decided("AUTO", "routine")
        telemetry.count_shed("slots")
        telemetry.turn_waited("start", 0.1, forced=True)
        telemetry.count_rebuilt("sqlite")
        telemetry.count_bytes_over("sqlite")
        telemetry.count_replay("size")
        telemetry.count_provider_draw("a/b", "slot", "remote", "ok", 1)
        telemetry.count_breaker("close")
        telemetry.count_wal_truncation(False, "erasure")

    spans_only, measurements_only = Capture(), Capture()
    with telemetry.override(tracer_provider=spans_only.tracer_provider):
        work()
    with telemetry.override(meter_provider=measurements_only.meter_provider):
        work()
    assert [span.name for span in spans_only.spans] == [
        "GET /api/audit",
        "mendari.decision",
        "mendari.provider",
        "mendari.db.session",
    ]
    assert spans_only.measurements == [] and spans_only.instruments == []
    assert measurements_only.spans == []
    assert sorted({one.name for one in measurements_only.measurements}) == sorted(
        set(INSTRUMENTS) - {"mendari.store.busy", "mendari.idempotency.requests"}  # no key sent
    )


def test_a_decision_for_a_principal_of_no_organization_names_none(heard: Capture) -> None:
    """Asking which organization such a principal acts for is refused, by design
    (`core/tenancy.py`). Telemetry asks, and takes the refusal as no organization: it never
    raises into the work it observes."""
    with (
        tenancy.acting_for_nobody("someone"),
        telemetry.deciding("a/b", "1.0.0", shadow=False, linked=False) as seen,
    ):
        seen.decided("HUMAN_REVIEW", "routine")
    with (
        tenancy.acting_for("north-clinic"),
        telemetry.deciding("a/b", "1.0.0", shadow=False, linked=False) as seen,
    ):
        seen.decided("HUMAN_REVIEW", "routine")
    nobody, somebody = heard.named("mendari.decision")
    assert "mendari.org" not in nobody.attributes
    assert somebody.attributes["mendari.org"] == "north-clinic"


def test_two_threads_under_one_listener_share_its_tracer_and_its_instruments() -> None:
    """A listener's tracer and instruments are made once, whoever asks first: a second thread
    that asks while the first is making them waits, and is given the same."""
    capture = Capture()
    making, made = threading.Event(), threading.Event()
    get_tracer = capture.tracer_provider.get_tracer

    def slow(*asked: Any, **named: Any) -> Any:
        making.set()  # the first thread is inside, making the tracer
        assert made.wait(30)
        return get_tracer(*asked, **named)

    capture.tracer_provider.get_tracer = slow  # type: ignore[method-assign]
    listener = telemetry._Given(capture.tracer_provider, capture.meter_provider)
    waiting = threading.Event()

    class Watched:
        """The listener's own lock, which says when a thread comes for it while it is held."""

        def __init__(self, lock: Any):
            self.lock = lock

        def __enter__(self) -> None:
            if self.lock.locked():
                waiting.set()
            self.lock.acquire()

        def __exit__(self, *_: object) -> None:
            self.lock.release()

    listener._lock = Watched(listener._lock)  # type: ignore[assignment]
    heard_by: list[Any] = []
    threads = [threading.Thread(target=lambda: heard_by.append(listener.heard())) for _ in range(2)]
    threads[0].start()
    assert making.wait(30)
    threads[1].start()  # it finds nothing made yet, and comes for the lock the first holds
    assert waiting.wait(30)
    made.set()
    for thread in threads:
        thread.join(30)
    first, second = heard_by
    assert first[0] is second[0] is not None and first[1] is second[1] is not None
    assert len(capture.instruments) == len(INSTRUMENTS)  # made once


def test_a_span_carries_only_names_on_the_allow_list_and_short_printable_values(
    heard: Capture,
) -> None:
    said: dict[str, Any] = {
        "mendari.agent.id": "a/b",
        "mendari.decision.shadow": True,
        "http.response.status_code": 200,
        "url.query": f"patient={CANARY}",  # not on the list
        "mendari.patient": CANARY,  # nor this
        "mendari.provider.slot": "x" * 500,  # too long
        "mendari.provider.variant": "line\none\ttab\x00nul\u2028sep\x1b[0m",  # control characters
        "mendari.org": None,  # nothing to say
        "mendari.db.kind": ["sqlite"],  # not a text, a number or a truth value
        "mendari.db.outcome": 1.5,  # nor this
    }
    with telemetry.start_span("mendari.decision", attributes=said) as span:
        span.set({"mendari.decision.outcome": "AUTO", "note": CANARY})
    assert heard.spans[0].attributes == {
        "mendari.agent.id": "a/b",
        "mendari.decision.shadow": True,
        "http.response.status_code": 200,
        "mendari.provider.slot": "x" * 200,
        "mendari.provider.variant": "lineonetabnulsep[0m",
        "mendari.decision.outcome": "AUTO",
    }
    assert not found(heard.text())


def test_an_exception_leaves_a_span_as_its_type_alone(heard: Capture) -> None:
    """The API's own block would record an exception that leaves a span, its message and its
    stack, and set the status to its words: Mendari's spans are started so that it does
    neither, and say the type."""

    class Refused(ValueError):
        pass

    with (
        pytest.raises(Refused, match=CANARY),
        telemetry.start_span("mendari.decision"),
        telemetry.start_span("mendari.provider"),
    ):
        raise Refused(f"the patient wrote {CANARY}")
    assert [span.name for span in heard.spans] == ["mendari.decision", "mendari.provider"]
    for span in heard.spans:  # the span it left, and the one around it
        assert span.attributes == {"mendari.error.type": "Refused"}
        assert (span.status, span.description) == (StatusCode.ERROR, "Refused")
        assert span.events == [] and span.ended
    assert not found(heard.text())


def test_a_span_that_ends_well_has_no_status_and_a_cancelled_one_no_error(heard: Capture) -> None:
    with telemetry.start_span("mendari.decision"):
        pass
    with pytest.raises(KeyboardInterrupt), telemetry.start_span("mendari.provider"):
        raise KeyboardInterrupt  # not an error of the work's: as the API itself reads one
    assert [(span.status, span.attributes, span.ended) for span in heard.spans] == [
        (StatusCode.UNSET, {}, True),
        (StatusCode.UNSET, {}, True),
    ]


# -- every signal is there -------------------------------------------------------------------

TRIAGE = "mendari-test/triage"
DECIDE = f"/api/agents/{TRIAGE}/decide"
DECIDE_ROUTE = "/api/agents/{namespace}/{name}/decide"


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    """An open-mode server on the triage fixture, PHI mode `off`."""
    with TestClient(create_app(db_path=tmp_path / "audit.db", agents_paths=[TRIAGE_DIR])) as made:
        yield made


def children(heard: Capture, parent: SpanRecord, name: str) -> list[SpanRecord]:
    """The spans of one name started directly inside `parent`."""
    return [span for span in heard.named(name) if span.parent_id == parent.context.span_id]


def test_a_decision_is_seen_from_the_request_down_to_the_store(
    client: TestClient, heard: Capture
) -> None:
    """One decision over HTTP: a server span, the decision inside it, each slot asked inside
    that, and the exclusive session that recorded it; and every instrument but the two that
    count refusals."""
    answer = client.post(DECIDE, json=message("I need a refill on my lisinopril."))
    assert answer.status_code == 200, answer.text
    decided = answer.json()

    (request,) = heard.of(SpanKind.SERVER)
    assert request.name == f"POST {DECIDE_ROUTE}" and request.parent is None
    assert request.attributes == {
        "http.request.method": "POST",
        "http.route": DECIDE_ROUTE,
        "http.response.status_code": 200,
    }
    (decision,) = children(heard, request, "mendari.decision")
    assert decision.attributes == {
        "mendari.agent.id": TRIAGE,
        "mendari.agent.version": decided["agent"]["version"],
        "mendari.decision.shadow": False,
        "mendari.decision.workflow_linked": False,
        "mendari.decision.outcome": decided["outcome"],
        "mendari.decision.priority": decided["priority"],
    }
    asked = children(heard, decision, "mendari.provider")
    assert [span.attributes for span in asked] == [
        {
            "mendari.agent.id": TRIAGE,
            "mendari.provider.slot": slot,
            "mendari.provider.variant": "rules",
            "mendari.provider.outcome": "ok",
        }
        for slot in ("router", "screen")  # in the manifest's order
    ]
    recorded = children(heard, decision, "mendari.db.session")
    assert recorded and all(
        span.attributes
        == {"mendari.db.kind": "sqlite", "mendari.db.exclusive": True, "mendari.db.outcome": "ok"}
        for span in recorded
    )
    # One trace, every span ended, none in error, no event, no link, and all of them Mendari's.
    assert {span.trace_id for span in heard.spans} == {request.trace_id}
    for span in heard.spans:
        assert span.ended and span.status is StatusCode.UNSET and span.scope == "mendari"
        assert span.events == [] and span.links == [], span.name

    of_the_request = {
        "http.request.method": "POST",
        "http.route": DECIDE_ROUTE,
        "http.response.status_class": "2xx",
    }
    assert [one.attributes for one in heard.measured("mendari.http.requests")] == [of_the_request]
    (took,) = heard.measured("mendari.http.duration_ms")
    assert took.attributes == of_the_request and took.value > 0
    assert [one.attributes for one in heard.measured("mendari.decisions")] == [
        {
            "mendari.agent.id": TRIAGE,
            "mendari.decision.outcome": decided["outcome"],
            "mendari.decision.priority": decided["priority"],
            "mendari.decision.shadow": False,
            "mendari.decision.workflow_linked": False,
        }
    ]
    (deciding,) = heard.measured("mendari.decision.duration_ms")
    assert deciding.attributes == {
        "mendari.agent.id": TRIAGE,
        "mendari.decision.outcome": decided["outcome"],
    }
    assert 0 < deciding.value <= took.value
    assert heard.total("mendari.provider.calls", **{"mendari.provider.outcome": "ok"}) == 2
    sessions = heard.measured("mendari.db.sessions")
    assert {one.attributes["mendari.db.outcome"] for one in sessions} == {"ok"}
    assert heard.total("mendari.db.sessions", **{"mendari.db.exclusive": True}) == len(
        heard.named("mendari.db.session")
    )
    assert heard.total("mendari.db.sessions", **{"mendari.db.exclusive": False}) > 0
    assert heard.measured("mendari.store.busy") == heard.measured("mendari.decide.shed") == []
    # Every instrument the record names was made, once, with a unit and what it counts.
    assert {made.name: made.kind for made in heard.instruments} == INSTRUMENTS
    assert len(heard.instruments) == len(INSTRUMENTS)
    assert all(
        made.unit and made.description and made.scope == "mendari" for made in heard.instruments
    )


def test_a_request_that_matches_no_route_is_seen_without_its_path(
    client: TestClient, heard: Capture
) -> None:
    """A path is a caller's text until a route matches it: with none, the span is named by its
    method alone and has no route. A refusal of the caller's is no error of the server's."""
    assert client.get(f"/api/no/such/{CANARY}", params={"q": CANARY}).status_code == 404
    (request,) = heard.of(SpanKind.SERVER)
    assert request.name == "GET" and request.status is StatusCode.UNSET
    assert request.attributes == {"http.request.method": "GET", "http.response.status_code": 404}
    (counted,) = heard.measured("mendari.http.requests")
    assert counted.attributes == {
        "http.request.method": "GET",
        "http.response.status_class": "4xx",
    }
    assert not found(heard.text())


def test_a_method_no_server_knows_is_other(client: TestClient, heard: Capture) -> None:
    """A method is a caller's text too: one no server knows is `_OTHER`, never its own word."""
    assert client.request(CANARY.upper(), "/api/audit").status_code == 405
    (request,) = heard.of(SpanKind.SERVER)
    assert request.name == "HTTP /api/audit"
    assert request.attributes["http.request.method"] == "_OTHER"
    assert heard.measured("mendari.http.requests")[0].attributes["http.request.method"] == "_OTHER"
    assert not found(heard.text())


def test_a_health_probe_is_not_seen(client: TestClient, heard: Capture) -> None:
    for probe in ("/api/health", "/api/health/live", "/api/health/ready"):
        assert client.get(probe).status_code == 200
    assert heard.of(SpanKind.SERVER) == [] and heard.measured("mendari.http.requests") == []
    assert client.get("/static/style.css").status_code == 200  # any other request is
    assert [span.name for span in heard.of(SpanKind.SERVER)] == ["GET /static"]


def test_an_answer_of_500_is_an_error_with_no_words(
    client: TestClient, heard: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request the server failed without an exception leaving the app (a handler answered
    500): the span is in error, and says no more than its status."""

    def failing(*_: Any, **__: Any) -> Any:
        raise HTTPException(status_code=500, detail="it failed")

    monkeypatch.setattr(Decision, "decide", failing)
    assert client.post(DECIDE, json=message("hello")).status_code == 500
    (request,) = heard.of(SpanKind.SERVER)
    assert (request.status, request.description) == (StatusCode.ERROR, None)
    assert request.attributes["http.response.status_code"] == 500
    assert "mendari.error.type" not in request.attributes
    assert heard.total("mendari.http.requests", **{"http.response.status_class": "5xx"}) == 1


def test_a_shadow_decision_that_follows_another_says_so(client: TestClient, heard: Capture) -> None:
    first = client.post(DECIDE, params={"shadow": "true"}, json=message("a refill, please"))
    assert first.status_code == 200, first.text
    then = client.post(
        DECIDE, params={"shadow": "true", "after": first.json()["id"]}, json=message("and again")
    )
    assert then.status_code == 200, then.text
    spans = heard.named("mendari.decision")
    assert [span.attributes["mendari.decision.shadow"] for span in spans] == [True, True]
    assert [span.attributes["mendari.decision.workflow_linked"] for span in spans] == [False, True]
    assert heard.total("mendari.decisions", **{"mendari.decision.workflow_linked": True}) == 1
    assert heard.total("mendari.decisions", **{"mendari.decision.shadow": True}) == 2


def agent_service(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[httpx.Request], httpx.Response] | None = None
) -> tuple[dict[str, str], list[httpx.Request]]:
    """A live agent service for the triage fixture's two slots, answered in place of the
    network (`conftest.CALM_ANSWERS`, or by `answer`): the providers that use it, and every
    request it got, as it was sent."""
    monkeypatch.setenv("MENDARI_AGENT_URL", CALM_URL)
    monkeypatch.delenv("MENDARI_AGENT_TOKEN", raising=False)
    asked: list[httpx.Request] = []

    def calm(request: httpx.Request) -> httpx.Response:
        keys = [question["key"] for question in json.loads(request.content)["questions"]]
        answers = {key: CALM_ANSWERS[key] for key in keys}
        body = {"model": "calm-agent", "service_version": CALM_VERSION, "answers": answers}
        return httpx.Response(200, json=body)

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return (answer or calm)(request)

    original = AgentProvider.__init__

    def init(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = httpx.Client(transport=httpx.MockTransport(handler))
        original(self, *args, **kwargs)

    monkeypatch.setattr(AgentProvider, "__init__", init)
    return {"screen": "agent", "router": "agent"}, asked


def test_a_slot_that_fails_is_seen_by_its_code_and_the_decision_is_still_made(
    tmp_path: Path, heard: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent's service that answers 500: each slot's span is in error, by the code the
    decision records its failure under, with the type of the failure and none of its words."""
    providers, _ = agent_service(monkeypatch, lambda _: httpx.Response(500, text=CANARY))
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR], providers=providers)
    with TestClient(app) as served:
        answer = served.post(DECIDE, json=message("a refill, please"))
    assert answer.status_code == 200 and answer.json()["outcome"] != "AUTO"
    asked = heard.named("mendari.provider")
    assert len(asked) == 2
    for span in asked:
        assert span.attributes["mendari.provider.variant"] == "agent"
        assert span.attributes["mendari.provider.outcome"] == "provider_unavailable"
        assert span.attributes["mendari.error.type"] == "ProviderError"
        assert (span.status, span.description) == (StatusCode.ERROR, "ProviderError")
    assert (
        heard.total(
            "mendari.provider.calls", **{"mendari.provider.outcome": "provider_unavailable"}
        )
        == 2
    )
    (decision,) = heard.named("mendari.decision")  # the failure stayed in its slot
    assert decision.status is StatusCode.UNSET and "mendari.error.type" not in decision.attributes
    assert not found(heard.text())


def test_a_decision_that_raises_is_counted_as_an_error(
    client: TestClient, heard: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuses(*_: Any, **__: Any) -> None:
        raise OSError(f"disk full while keeping {CANARY}")

    monkeypatch.setattr(AuditStore, "record", refuses)
    with pytest.raises(OSError, match=CANARY):  # PHI mode `off`: the server sees it as raised
        client.post(DECIDE, json=message("hello"))
    (decision,) = heard.named("mendari.decision")
    assert decision.attributes["mendari.error.type"] == "OSError"
    assert "mendari.decision.outcome" not in decision.attributes
    (counted,) = heard.measured("mendari.decisions")
    assert counted.attributes == {
        "mendari.agent.id": TRIAGE,
        "mendari.decision.outcome": "error",
        "mendari.decision.shadow": False,
        "mendari.decision.workflow_linked": False,
    }
    (request,) = heard.of(SpanKind.SERVER)
    assert request.attributes["mendari.error.type"] == "OSError"
    assert request.attributes["http.response.status_code"] == 500
    assert not found(heard.text())


def test_an_evaluations_cases_are_not_the_deployments_decisions(
    client: TestClient, heard: Capture
) -> None:
    """A decision made without a store (an evaluation's case, a test's, a probe's) is recorded
    nowhere and decides nothing for anyone: it has no span of its own and is not counted among
    the deployment's decisions, which are the ones its audit trail holds. The slots it asks
    are counted, as any are, by what each came to."""
    evaluated = client.post(f"/api/agents/{TRIAGE}/evals", json={"dataset": "test", "limit": 5})
    assert evaluated.status_code == 200, evaluated.text
    assert heard.named("mendari.decision") == [] and heard.measured("mendari.decisions") == []
    assert heard.measured("mendari.decision.duration_ms") == []
    (request,) = heard.of(SpanKind.SERVER)
    asked = heard.named("mendari.provider")
    assert len(asked) == 5 * 2 and {span.trace_id for span in asked} == {request.trace_id}
    assert heard.total("mendari.provider.calls", **{"mendari.provider.outcome": "ok"}) == 10
    # A decision the deployment records is one, as before.
    assert client.post(DECIDE, json=message("a refill, please")).status_code == 200
    assert len(heard.named("mendari.decision")) == heard.total("mendari.decisions") == 1


def test_the_organization_is_on_the_spans_and_on_no_metric(
    tmp_path: Path, heard: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With sign-in on, the request's span and the decision's name the organization of the
    principal the guard let through, as the access line does. No measurement names one."""
    monkeypatch.setenv("MENDARI_ACCOUNTS", "claims")
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "telemetry")
    monkeypatch.setenv("MENDARI_PUBLIC_URL", "https://mendari.test")
    encrypt_mode(monkeypatch)
    with encrypted_store(tmp_path / "a.db") as store:
        headers = signed_in(store, role="admin", org="north-clinic")
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    with TestClient(app, base_url="https://mendari.test", headers=headers) as served:
        assert served.post(DECIDE, json=message("a refill, please")).status_code == 200
        assert served.get("/api/audit", headers={"cookie": "x=y"}).status_code == 401
    decided, refused = heard.of(SpanKind.SERVER)
    assert decided.attributes["mendari.org"] == "north-clinic"
    assert "mendari.org" not in refused.attributes  # nobody the guard let through
    (decision,) = heard.named("mendari.decision")
    assert decision.attributes["mendari.org"] == "north-clinic"
    for measurement in heard.measurements:
        assert "mendari.org" not in measurement.attributes
        assert "north-clinic" not in measurement.attributes.values()


# -- the store and the slots ------------------------------------------------------------------


def test_each_session_is_counted_by_how_it_ended(
    tmp_path: Path, heard: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every way a session ends, on a real store: committed, rolled back by its work, refused
    as busy (the wait that ran out counted), and refused because the store takes no writes."""
    target = str(tmp_path / "audit.db")

    def ended(name: str = "mendari.db.sessions") -> list[dict[str, Any]]:
        counted = [one.attributes for one in heard.measured(name)]
        heard.clear()
        return counted

    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0.05")  # a busy store is refused at once
    with AuditStore(target) as store:
        ended()  # its open's own sessions
        with store._db.session(exclusive=True) as db:
            db.all("SELECT 1")
        kind = {"mendari.db.kind": "sqlite"}
        assert [span.attributes for span in heard.named("mendari.db.session")] == [
            {**kind, "mendari.db.exclusive": True, "mendari.db.outcome": "ok"}
        ]
        assert ended() == [{**kind, "mendari.db.exclusive": True, "mendari.db.outcome": "ok"}]

        with store._db.session(exclusive=False) as db, store._db.snapshot() as read:
            db.all("SELECT 1")
            read.all("SELECT 1")
        with store._db.atomic() as db:
            db.all("SELECT 1")
        assert heard.named("mendari.db.session") == []  # a span for an exclusive one only
        assert ended() == [{**kind, "mendari.db.exclusive": False, "mendari.db.outcome": "ok"}] * 3

        with pytest.raises(LookupError), store._db.session(exclusive=True):
            raise LookupError(CANARY)
        (rolled,) = heard.named("mendari.db.session")
        assert rolled.attributes == {
            **kind,
            "mendari.db.exclusive": True,
            "mendari.db.outcome": "rolled_back",
            "mendari.error.type": "LookupError",
        }
        assert ended()[0]["mendari.db.outcome"] == "rolled_back"

        holder = sqlite3.connect(target, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")  # another instance's writer holds the lock
        try:
            with pytest.raises(StoreBusy), store._db.session(exclusive=True):
                pass
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        (busy,) = heard.named("mendari.db.session")
        assert busy.attributes["mendari.db.outcome"] == "busy"
        assert busy.attributes["mendari.error.type"] == "StoreBusy"
        assert [one.attributes for one in heard.measured("mendari.store.busy")] == [
            {"mendari.store.wait": "lock", **kind}
        ]
        assert ended()[0]["mendari.db.outcome"] == "busy"

        store._db.refusal = WriterFenced("mendari-engine")
        with pytest.raises(WriterFenced), store._db.session(exclusive=True):
            pass
        assert ended()[0]["mendari.db.outcome"] == "refused"
        store._db.refusal = None
    assert not found(heard.text())


def test_a_wait_that_ran_out_at_its_works_own_time_is_not_a_busy_store(heard: Capture) -> None:
    """`OutOfTime` is a busy store's error by its class and the work's own by its meaning: it
    is counted as its own outcome, and not among the waits that ran out on the store."""
    seen = telemetry.db_session("postgres", True)
    assert seen is not None
    with pytest.raises(OutOfTime), seen:
        raise OutOfTime("lock")
    (session,) = heard.measured("mendari.db.sessions")
    assert session.attributes == {
        "mendari.db.kind": "postgres",
        "mendari.db.exclusive": True,
        "mendari.db.outcome": "out_of_time",
    }
    assert heard.measured("mendari.store.busy") == []
    assert set(telemetry.DB_OUTCOMES) == {"ok", "busy", "out_of_time", "refused", "rolled_back"}


def test_work_refused_for_want_of_a_slot_is_counted_by_why(heard: Capture) -> None:
    work = ModelWork(1, per_org=None)
    assert isinstance(work.take("north", kind="work"), Slot)
    assert work.take("north", kind="work") == "slots"
    shared = ModelWork(8, per_org=1, several=True)
    assert isinstance(shared.take("north", kind="work"), Slot)
    assert shared.take("north", kind="work") == "org_share"
    assert [one.attributes for one in heard.measured("mendari.decide.shed")] == [
        {"mendari.shed.reason": "slots"},
        {"mendari.shed.reason": "org_share"},
    ]


def test_a_metric_names_sixty_four_agents_and_calls_the_rest_other(heard: Capture) -> None:
    """The series a deployment keeps are bounded whatever it is asked to decide with: past the
    cap an agent is `other` on every metric, its slots and variants with it. A span, which is
    one record and no series, keeps the agent's own id."""
    agents = [f"north/agent-{number}" for number in range(telemetry.MAX_METRIC_AGENTS + 6)]
    for agent in [*agents, *agents]:  # each twice: one already named keeps its name
        with telemetry.deciding(agent, "1.0.0", shadow=False, linked=False) as seen:
            with telemetry.provider_call(agent, f"slot-of-{agent}", f"variant-of-{agent}"):
                telemetry.count_provider_draw(
                    agent, f"slot-of-{agent}", f"variant-of-{agent}", "ok", 1
                )
            seen.decided("AUTO", "routine")
    cap = telemetry.MAX_METRIC_AGENTS
    providers = ("mendari.provider.calls", "mendari.provider.draws", "mendari.provider.attempts")
    for name in ("mendari.decisions", "mendari.decision.duration_ms", *providers):
        named = [one.attributes["mendari.agent.id"] for one in heard.measured(name)]
        assert set(named) == {*agents[:cap], "other"}, name
        assert named.count("other") == 12 and named.count(agents[0]) == 2, name
    for name in providers:
        calls = heard.measured(name)
        slots = {one.attributes["mendari.provider.slot"] for one in calls}
        variants = {one.attributes["mendari.provider.variant"] for one in calls}
        assert len(slots) == len(variants) == cap + 1 and "other" in slots and "other" in variants
    assert {span.attributes["mendari.agent.id"] for span in heard.spans} == set(agents)
    # Another listener starts its own count: the cap is each listener's.
    again = Capture()
    with (
        telemetry.override(meter_provider=again.meter_provider),
        telemetry.deciding(agents[-1], "1.0.0", shadow=False, linked=False) as seen,
    ):
        seen.decided("AUTO", "routine")
    assert again.measured("mendari.decisions")[0].attributes["mendari.agent.id"] == agents[-1]


# -- a caller's trace, and what goes upstream --------------------------------------------------

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
CALLER = "00f067aa0ba902b7"  # the caller's span
TRACEPARENT = f"00-{TRACE_ID}-{CALLER}-01"
# A `tracestate` a caller sends: well-formed, and text of its own choosing.
TRACESTATE = f"vendor={CANARY},other=1"


def trace_headers(request: httpx.Request) -> dict[str, str]:
    """What a request sent upstream carries of a trace."""
    return {
        name: value
        for name, value in request.headers.items()
        if name in ("traceparent", "tracestate", "baggage")
    }


def upstream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[TestClient, list[httpx.Request], ChartEhr, list[dict[str, str]]]:
    """A server whose three kinds of call upstream are answered here, and what each was sent:
    the triage fixture's slots on an agent's service, a CDS hook's reads from an EHR's FHIR
    server, and the alert webhook."""
    providers, asked = agent_service(monkeypatch)
    _, ehr = message_ehr()
    ehr.install(monkeypatch)
    alerted: list[dict[str, str]] = []

    def post(url: str, *, headers: dict[str, str], **_: Any) -> httpx.Response:
        alerted.append(dict(headers))
        return httpx.Response(204)

    monkeypatch.setattr(alerts_module, "post_within", post)
    monkeypatch.setenv("MENDARI_ALERT_WEBHOOK", "https://hooks.example.org/alerts")
    monkeypatch.setenv("MENDARI_ALERT_SECRET", "s" * 40)
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "decisions=1")  # reached at once: an alert
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR], providers=providers)
    return TestClient(app), asked, ehr, alerted


def call_upstream(served: TestClient, headers: dict[str, str]) -> None:
    """One decision that asks the agent's service and reaches its organization's quota (the
    alert), then one CDS hook that reads its record from the EHR."""
    assert served.post(DECIDE, json=message("a refill, please"), headers=headers).status_code == 200
    request, _ = message_ehr()
    assert served.post(HOOK, json=request, headers=headers).status_code == 200


def test_with_no_sdk_and_no_traceparent_nothing_is_added_upstream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    served, asked, ehr, alerted = upstream(tmp_path, monkeypatch)
    with served:
        call_upstream(served, {})
    assert asked and ehr.requests and alerted
    assert [trace_headers(request) for request in [*asked, *ehr.requests]] == [{}] * (
        len(asked) + len(ehr.requests)
    )
    assert all("traceparent" not in sent and "tracestate" not in sent for sent in alerted)


def test_with_no_sdk_a_callers_traceparent_is_passed_on_as_it_came(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No span of Mendari's own stands between the caller and the service it calls for it: the
    header goes upstream unchanged. The caller's `tracestate` does not."""
    served, asked, ehr, alerted = upstream(tmp_path, monkeypatch)
    with served:
        call_upstream(served, {"traceparent": TRACEPARENT, "tracestate": TRACESTATE})
    assert asked and ehr.requests and alerted
    for request in [*asked, *ehr.requests]:
        assert trace_headers(request) == {"traceparent": TRACEPARENT}
    for sent in alerted:
        assert sent["traceparent"] == TRACEPARENT and "tracestate" not in sent
    assert not found(json.dumps([dict(request.headers) for request in [*asked, *ehr.requests]]))
    assert not found(json.dumps(alerted))


def test_with_an_sdk_a_call_upstream_carries_the_span_it_was_made_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, heard: Capture
) -> None:
    """The request's span is the caller's child, and each call upstream names the span it was
    made in: a slot's for the agent's service, the request's for the EHR's reads."""
    served, asked, ehr, alerted = upstream(tmp_path, monkeypatch)
    with served:
        call_upstream(served, {"traceparent": TRACEPARENT, "tracestate": TRACESTATE})
    decide, hook = heard.of(SpanKind.SERVER)
    for request in (decide, hook):
        assert format(request.trace_id, "032x") == TRACE_ID
        assert request.parent is not None and format(request.parent.span_id, "016x") == CALLER
        assert request.parent.is_remote and not request.parent.trace_state
    assert {span.trace_id for span in heard.spans} == {decide.trace_id}

    def carried(sent: dict[str, str]) -> SpanRecord:
        """The span a call upstream names as its parent."""
        version, trace_id, span_id, flags = sent["traceparent"].split("-")
        assert (version, trace_id, flags) == ("00", TRACE_ID, "01") and "tracestate" not in sent
        (span,) = [one for one in heard.spans if format(one.context.span_id, "016x") == span_id]
        return span

    slots = [carried(trace_headers(request)) for request in asked]
    assert [span.name for span in slots] == ["mendari.provider"] * 2
    assert {span.attributes["mendari.provider.slot"] for span in slots} == {"screen", "router"}
    assert [carried(trace_headers(request)) for request in ehr.requests] == [hook, hook]
    assert alerted and all(carried(sent).trace_id == decide.trace_id for sent in alerted)
    assert not found(heard.text())


def test_a_quota_alert_posted_on_its_own_thread_carries_the_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inside a job's slice or a stop's drain (`db.time_left()` set) the quota alert posts from
    a thread of its own, which waits no longer than the slice has left: that thread carries the
    trace it was posted for, as the post made inline does."""
    sent: list[dict[str, str]] = []

    def post(url: str, *, headers: dict[str, str], **_: Any) -> httpx.Response:
        sent.append(dict(headers))
        return httpx.Response(204)

    monkeypatch.setattr(alerts_module, "post_within", post)
    settings = alerts_module.AlertSettings(
        webhook="https://hooks.example.org/alerts", secret="s" * 40
    )
    with AuditStore(tmp_path / "a.db") as store:
        alert = quota_alert(settings, store)
        caller = telemetry.extract_trace_context(TRACEPARENT)
        assert caller is not None
        token = otel_context.attach(caller)
        try:
            alert("default", "decisions", 1)  # outside a slice: posted inline
            with db.within(clock.monotonic() + 30, own=True):  # a job's slice: its own thread
                alert("default", "eval_decisions", 1)
        finally:
            otel_context.detach(token)
    assert [headers.get("traceparent") for headers in sent] == [TRACEPARENT, TRACEPARENT]


def test_with_an_sdk_and_no_traceparent_a_trace_starts_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, heard: Capture
) -> None:
    served, asked, _, _ = upstream(tmp_path, monkeypatch)
    with served:
        assert served.post(DECIDE, json=message("a refill, please")).status_code == 200
    (request,) = heard.of(SpanKind.SERVER)
    assert request.parent is None
    for sent in asked:
        assert sent.headers["traceparent"].split("-")[1] == format(request.trace_id, "032x")


@pytest.mark.parametrize(
    "sent",
    [
        "",
        "00",
        f"00-{TRACE_ID}-{CALLER}",  # no flags
        f"00-{'0' * 32}-{CALLER}-01",  # no trace
        f"00-{TRACE_ID}-{'0' * 16}-01",  # no span
        f"ff-{TRACE_ID}-{CALLER}-01",  # a version that is none
        f"00-{TRACE_ID}-{CALLER}-01-{CANARY}",  # more than version 00 has
        f"00-{TRACE_ID.upper()}-{CALLER}-01",  # not lower case
        f"00-{CANARY:0<32}-{CALLER}-01",  # not hexadecimal
        f"{TRACEPARENT}, {TRACEPARENT}",  # two folded into one line
        CANARY,
        "x" * 600,
    ],
)
def test_a_traceparent_that_is_not_valid_is_no_trace(sent: str, heard: Capture) -> None:
    assert telemetry.extract_trace_context(sent) is None
    assert telemetry.extract_trace_context(None) is None
    upstream: dict[str, str] = {}
    with telemetry.server_request("GET", "/api/audit", traceparent=sent, org=lambda: None):
        assert telemetry.inject_trace_headers(upstream)["traceparent"].split("-")[1] != TRACE_ID
    (request,) = heard.of(SpanKind.SERVER)
    assert request.parent is None and not found(heard.text())


def test_a_later_versions_traceparent_is_followed_as_far_as_the_first_versions_goes() -> None:
    """The standard has a later version read by its first four fields. What it holds after
    them is the caller's, and goes no further: upstream gets the ids and the flags."""
    later = f"01-{TRACE_ID}-{CALLER}-01-{CANARY}"
    with (
        telemetry.override(),
        telemetry.server_request("GET", None, traceparent=later, org=lambda: None),
    ):
        assert telemetry.inject_trace_headers({}) == {"traceparent": TRACEPARENT}


def test_two_traceparent_headers_are_no_trace(client: TestClient, heard: Capture) -> None:
    twice = [("traceparent", TRACEPARENT), ("traceparent", f"00-{'a' * 32}-{'b' * 16}-01")]
    assert client.get("/api/audit", headers=twice).status_code == 200
    (request,) = heard.of(SpanKind.SERVER)
    assert request.parent is None


def test_a_request_already_inside_a_span_is_that_spans_child(heard: Capture) -> None:
    """A host that instruments the app itself has read the caller's header already, and its
    span is the current one: Mendari's is its child, and the header is not read again."""
    with telemetry.start_span("mendari.decision") as _:  # stands for a host's own span
        (host,) = heard.spans
        with telemetry.server_request(
            "GET", "/api/audit", traceparent=TRACEPARENT, org=lambda: None
        ):
            pass
    (request,) = heard.of(SpanKind.SERVER)
    assert request.parent_id == host.context.span_id and request.trace_id == host.trace_id


def test_a_callers_trace_is_followed_only_inside_its_request(heard: Capture) -> None:
    with telemetry.override():  # nobody listening
        with telemetry.server_request("GET", None, traceparent=TRACEPARENT, org=lambda: None):
            assert telemetry.inject_trace_headers({}) == {"traceparent": TRACEPARENT}
        assert telemetry.inject_trace_headers({"accept": "x"}) == {"accept": "x"}
        quiet = telemetry.server_request("GET", None, traceparent=None, org=lambda: None)
        assert quiet is telemetry.UNOBSERVED  # nothing to observe, nothing to pass on
    assert heard.spans == []


def test_a_provider_named_in_the_environment_that_does_not_load_stops_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The API raises each time it is asked for a provider its environment names and it cannot
    load. Mendari's work goes on unobserved, and the API's own log says why."""
    monkeypatch.setenv("OTEL_PYTHON_TRACER_PROVIDER", "no_such_tracer_provider")
    monkeypatch.setenv("OTEL_PYTHON_METER_PROVIDER", "no_such_meter_provider")
    assert not telemetry.listening()
    assert client.post(DECIDE, json=message("a refill, please")).status_code == 200
    assert "Failed to load configured provider" in caplog.text


# -- nothing else speaks to OpenTelemetry ------------------------------------------------------

SRC = ROOT / "src" / "mendari"
MODULE = SRC / "core" / "telemetry.py"


def calls(tree: ast.AST, method: str) -> list[ast.Call]:
    """Every call of a method of that name in a module: `anything.<method>(...)`."""
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == method
    ]


def test_only_the_telemetry_module_names_opentelemetry() -> None:
    """A span started or an attribute set anywhere else would pass no allow-list. So no other
    module of the package so much as names the library: not to import it, not in a string."""
    naming = sorted(
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if "opentelemetry" in path.read_text(encoding="utf-8")
    )
    assert naming == ["core/telemetry.py"]
    imported = {
        (node.module if isinstance(node, ast.ImportFrom) else alias.name) or ""
        for node in ast.walk(ast.parse(MODULE.read_text(encoding="utf-8")))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    }
    # And it stands below the server: plain texts and numbers in, no request, no route.
    assert not [name for name in imported if name.startswith(("starlette", "fastapi"))]
    assert {name for name in imported if name.startswith("mendari")} == {
        "mendari",  # its version, read when a tracer is first made
        "mendari.core",  # the clock and the organization acted for
        "mendari.errors",
    }


def test_the_module_starts_every_span_one_way_and_says_nothing_past_the_allow_lists() -> None:
    """The shape of `core/telemetry.py`, read from its source: one place starts a span, and
    tells the API to record no exception; every attribute set goes through the filter, but the
    error's type, set by name; nothing adds an event or a link, or records an exception."""
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    (started,) = calls(tree, "start_as_current_span")
    told = {keyword.arg: ast.unparse(keyword.value) for keyword in started.keywords}
    assert told["record_exception"] == told["set_status_on_exception"] == "False"
    assert told["attributes"] == "_clean(attributes, SPAN_ATTRIBUTES)"
    assert ast.unparse(started.args[0]) == "_text(name)"
    for never in ("start_span", "record_exception", "add_event", "add_link", "update_name"):
        assert calls(tree, never) == [], never
    assert [ast.unparse(call) for call in calls(tree, "set_attributes")] == [
        "self._span.set_attributes(_clean(attributes, SPAN_ATTRIBUTES))"
    ]
    assert [ast.unparse(call) for call in calls(tree, "set_attribute")] == [
        "span.set_attribute(ERROR_TYPE, said)"
    ]
    # A status says an error and, of an exception, its type's name.
    assert sorted(ast.unparse(call.args[0]) for call in calls(tree, "set_status")) == [
        "Status(status_code=StatusCode.ERROR)",
        "Status(status_code=StatusCode.ERROR, description=said)",
    ]
    # A measurement's attributes are filtered by its own instrument's list: the two places an
    # instrument is given one, and the instruments are held nowhere else.
    measured = [
        ast.unparse(call)
        for call in [*calls(tree, "add"), *calls(tree, "record")]
        if isinstance(call.func, ast.Attribute)
        and ast.unparse(call.func.value).startswith(("self._counters", "self._histograms"))
    ]
    assert measured == [
        "self._counters[name].add(1, attributes=_clean(attributes, self._allowed[name]))",
        "self._histograms[name].record(value, attributes=_clean(attributes, self._allowed[name]))",
    ]
    made = [*calls(tree, "create_counter"), *calls(tree, "create_histogram")]
    assert sorted(ast.unparse(call.func) for call in made) == [
        "meter.create_counter",
        "meter.create_histogram",
    ]


def test_fastapis_own_telemetry_is_off_every_signal_of_it() -> None:
    """What Mendari's apps are made with turns off each thing FastAPI's own instrumentation
    does, by the names FastAPI gives them: one it adds is seen here."""
    off = telemetry.FASTAPI_ARGUMENTS["telemetry"]
    assert off == dict.fromkeys(
        ("tracing", "metrics", "logs", "operation_spans", "auto_configure"), False
    )
    switches = {name for name, kind in get_type_hints(TelemetryConfig).items() if kind is bool}
    assert switches == set(off)
    for made in (SRC / "server" / "app.py", SRC / "hub" / "registry.py"):
        (app,) = [
            call
            for call in ast.walk(ast.parse(made.read_text(encoding="utf-8")))
            if isinstance(call, ast.Call) and ast.unparse(call.func) == "FastAPI"
        ]
        unpacked = [ast.unparse(k.value) for k in app.keywords if k.arg is None]
        assert "FASTAPI_ARGUMENTS" in unpacked, made.name


# -- the canary -------------------------------------------------------------------------------

DEMO = "mendari/portal-message-agent"
DEMO_DECIDE = f"/api/agents/{DEMO}/decide"
DEMO_HOOK = "/cds-services/mendari.portal-message-agent"
# Every header a caller may plant its words in but two: `X-Request-Id`, which is the caller's
# own id for the request when it looks like one and is logged as that, by design; and a
# credential, which is refused where it is read.
PLANTED_HEADERS = {
    "user-agent": f"agent/{CANARY}",
    "referer": f"https://example.org/{CANARY}",
    "x-forwarded-for": CANARY,
    "x-custom": CANARY,
    "cookie": f"theme={CANARY}",
    "traceparent": CANARY,
    "tracestate": f"vendor={CANARY}",
    "baggage": f"patient={CANARY}",
    "accept-language": CANARY,
}
# The same, asking a FHIR search to be strict: it then names the parameter it does not know.
STRICT = {**PLANTED_HEADERS, "prefer": "handling=strict"}


def phi_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """Run under one PHI mode, with the test keys the mode needs."""
    monkeypatch.setenv("MENDARI_PHI_MODE", mode)
    if mode != "off":
        monkeypatch.setenv("MENDARI_INPUT_HASH_KEY", HASH_KEY_B64)
    if mode == "encrypt":
        monkeypatch.setenv("MENDARI_PHI_KEY", PHI_KEY_B64)


def drafting(request: httpx.Request) -> httpx.Response:
    """The demo agent's service, which writes the canary into all an agent writes: its reasons,
    its draft, the arguments of an action, its model's name and its own version."""
    keys = [question["key"] for question in json.loads(request.content)["questions"]]
    answers = {
        "request": {"value": "other", "confidence": 0.62, "rationale": f"It says {CANARY}."},
        "urgent_symptoms": {"value": "no", "confidence": 0.95, "rationale": CANARY},
    }
    body = {
        "model": CANARY,
        "service_version": CANARY,
        "answers": {key: answers[key] for key in keys},
        "actions": [
            {"name": "assign_queue", "arguments": {"queue": CANARY}},
            {"name": "send_acknowledgement", "arguments": {"template": "received"}},
        ],
        "outputs": {"acknowledgement": f"Thank you for your message, {CANARY}."},
    }
    return httpx.Response(200, json=body)


def record_of(body: str) -> dict[str, Any]:
    """A FHIR record of one message, the canary in its text, its narrative and its ids."""
    narrative = {"status": "generated", "div": f"<div>{CANARY}</div>"}
    sender = {
        "resourceType": "Patient",
        "id": "pat-1",
        "birthDate": "1970-01-01",
        "name": [{"family": CANARY, "given": [CANARY]}],
        "text": narrative,
    }
    sent = {
        "resourceType": "Communication",
        "id": "msg-1",
        "status": "completed",
        "subject": {"reference": "Patient/pat-1", "display": CANARY},
        "payload": [{"contentString": body}],
        "text": narrative,
    }
    return {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [{"resource": sent}, {"resource": sender}],
    }


def nothing_leaked(heard: Capture, *texts: str) -> None:
    """The canary is in nothing a listener was given and in none of `texts`, and nothing it
    was given is of a kind Mendari's telemetry never is (`Capture.problems`)."""
    assert heard.problems(telemetry.SPAN_ATTRIBUTES, telemetry.METRIC_ATTRIBUTES) == []
    assert not found(heard.text()), "the canary is in a span or a measurement"
    for text in texts:
        holding = [line[:400] for line in text.splitlines() if found(line)]
        assert not holding, "the canary is in:\n" + "\n".join(holding[:5])


# The security events that name what an administrator just made by the name they gave it, as
# the log's own description has them (`server/security_log.py`): a registry namespace's name is
# its id from then on, a slug of a few characters that holds no text. Their `ids` are read past.
NAMED_BY_ITS_MAKER = {"admin.registry_namespace.claimed"}


def logged(capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture) -> str:
    """Every line the process wrote and every record a logger made since the last read: the
    security log on stdout, anything on stderr, and each record's message and fields."""
    out = capsys.readouterr()
    lines = []
    for line in out.out.splitlines():
        if line.startswith('{"ts":'):
            said = json.loads(line)
            if said.get("event") in NAMED_BY_ITS_MAKER:
                said.pop("ids", None)
            line = json.dumps(said)
        lines.append(line)
    for record in caplog.records:
        fields = dict(getattr(record, "fields", {}))
        if fields.get("event") in NAMED_BY_ITS_MAKER:
            fields.pop("ids", None)
        lines.append(f"{record.name} {record.getMessage()} {fields} {record.exc_text}")
    caplog.clear()
    return "\n".join([*lines, out.err])


@pytest.fixture
def canary_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[tuple[TestClient, list[httpx.Request], ChartEhr]]:
    """A server under the PHI mode the test is run for, on the demo agent, whose service writes
    the canary into all it writes, and the triage fixture, whose hook reads its record from an
    EHR that holds the canary; what the service and the EHR were sent."""
    phi_mode(monkeypatch, request.param)
    # Release tokens on, with a key made for this test alone (ADR-0037, section 4): neither the
    # key nor a token it signs is ever said.
    monkeypatch.setenv("MENDARI_RELEASE_KEY", base64.b64encode(secrets.token_bytes(32)).decode())
    _, asked = agent_service(monkeypatch, drafting)
    sender = {**cds_messages.patient(), "name": [{"family": CANARY}]}
    said = cds_messages.communication(1, f"Please refill my lisinopril. {CANARY}")
    ehr = ChartEhr([sender, said], base=cds_messages.FHIR_BASE, token=cds_messages.TOKEN)
    ehr.install(monkeypatch)
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[DEMO_AGENT_DIR, TRIAGE_DIR])
    with TestClient(app, raise_server_exceptions=False) as served:
        yield served, asked, ehr


def refused(answers: list[Any]) -> str:
    """The body and the headers of every answer that is an error's, a line each. An id a
    lookup did not find is taken out of it: such an answer names the id it was asked for
    (`PATH_ID`)."""
    lines = []
    for answer in answers:
        if answer.status_code >= 400:
            said = f"{answer.status_code} {answer.text} {dict(answer.headers)}"
            lines.append(said.replace(PATH_ID, "").replace("\n", " "))
    return "\n".join(lines)


@pytest.mark.parametrize("canary_app", ["off", "hash", "encrypt"], indirect=True)
def test_the_canary_is_in_no_span_metric_log_line_or_error(
    canary_app: tuple[TestClient, list[httpx.Request], ChartEhr],
    heard: Capture,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A decision's whole life with the canary in every text it takes: what the patient wrote,
    the record's narrative, what the agent drafted and proposed, a reviewer's note, an outcome,
    feedback, a hold's reason, an approval's reference; then every way a caller's own words
    arrive: a path, a query, a header, a method, a body that is refused, one nested too deep to
    be read at all."""
    served, asked, ehr = canary_app
    caplog.set_level(logging.DEBUG)  # every logger's every line, as a host could show them
    answers: list[Any] = []  # a TestClient's responses

    def ask(method: str, url: str, **sent: Any) -> Any:
        sent.setdefault("headers", PLANTED_HEADERS)
        answer = served.request(method, url, **sent)
        answers.append(answer)
        return answer

    said = {"message": {"subject": CANARY, "body": f"I need more of my pills. {CANARY}"}}
    decided = ask("POST", DEMO_DECIDE, json=said)
    assert decided.status_code == 200, decided.text
    decision = decided.json()
    # The control: the canary is where a text is. A person is handed the draft with it.
    assert decision["outcome"] == "HUMAN_REVIEW" and found(decision["outputs"]["acknowledgement"])
    assert found(json.dumps(decision["actions"])) and asked and found(asked[0].content.decode())
    did = decision["id"]
    held = ask("GET", f"/api/audit/{did}").json()

    def noted(url: str, body: dict[str, Any]) -> None:
        """Send something with a note. PHI mode `hash` keeps no free text, so it refuses the
        note, and its words are then in what an error's body must not repeat; it is sent again
        without, so that the decision's life goes on."""
        answer = ask("POST", url, json=body)
        if os.environ["MENDARI_PHI_MODE"] == "hash":
            assert answer.status_code == 422, answer.text
            answer = ask("POST", url, json={k: v for k, v in body.items() if k != "note"})
        assert answer.status_code == 200, answer.text

    review = {
        "final_label": "other",
        "reviewer": CANARY,
        "note": f"Read and released. {CANARY}",
        "texts": releasing(held),
    }
    noted(f"/api/review/{did}", review)
    outcome = {"final_label": "refill", "source": CANARY}
    assert ask("POST", f"/api/audit/{did}/outcome", json=outcome).status_code == 200
    noted(f"/api/audit/{did}/feedback", {"rating": "down", "reporter": CANARY, "note": CANARY})
    # The reviewer released the contact: asked for again, it carries its release token, which
    # starts it (an online action), and its runner reports it done.
    contact = {
        "decision_id": did,
        "name": "send_acknowledgement",
        "arguments": {"template": "received"},
    }
    released = ask("POST", f"/api/agents/{DEMO}/actions", json=contact).json()
    assert (released["disposition"], released["check"]) == ("released", "online"), released
    token = released["release"]
    begun = ask("POST", f"/api/actions/{released['id']}/start", json={"token": token})
    assert begun.status_code == 200, begun.text
    report = {"decision_id": did, "start_id": begun.json()["start_id"], "outcome": "done"}
    reported = ask("POST", f"/api/actions/{released['id']}/receipt", json=report)
    assert reported.status_code == 200, reported.text
    for name, arguments in (("assign_queue", {"queue": CANARY}), (CANARY, {"note": CANARY})):
        asked_for = {"decision_id": did, "name": name, "arguments": arguments}
        assert ask("POST", f"/api/agents/{DEMO}/actions", json=asked_for).status_code == 200
    hold = ask("POST", "/api/holds", json={"agent_id": DEMO, "reason": f"Paused: {CANARY}"})
    assert hold.status_code == 201, hold.text
    # An approval, which an agent of this risk level is refused: its words are sent all the same.
    approval = {"agent_id": DEMO, "reference": f"Minutes of {CANARY}", "approver": CANARY}
    assert ask("POST", "/api/governance", json=approval).status_code == 409

    record = record_of(f"Did my results come back? {CANARY}")
    assert ask("POST", f"/api/agents/{DEMO}/fhir/decide", json=record).status_code == 200
    operation = {
        "resourceType": "Parameters",
        "parameter": [{"name": "agent", "valueString": DEMO}, {"name": "data", "resource": record}],
    }
    assert ask("POST", "/fhir/$decide", json=operation).status_code == 200
    hook = {
        "hook": "mendari-message-received",
        "hookInstance": "6b6a1c0e-6b0c-4a6e-9f3e-0d7c1c1e7a11",
        "context": {"userId": "Practitioner/1", "patientId": "pat-1", "communicationId": "msg-1"},
        "prefetch": {
            "communication": record["entry"][0]["resource"],
            "patient": record["entry"][1]["resource"],
        },
    }
    assert ask("POST", DEMO_HOOK, json=hook).status_code == 200
    reading, _ = message_ehr()  # the triage fixture's hook, its record read from the EHR
    assert ask("POST", HOOK, json=reading).status_code == 200
    assert ehr.requests, "the hook read nothing from the EHR"
    # An answer's salt (ADR-0039, point 5): one the caller sent, and one drawn, each served in the
    # answer's receipt alone (searched for below).
    sent_salt = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    salted = ask(
        "POST",
        DEMO_DECIDE,
        json=said,
        headers={**PLANTED_HEADERS, "mendari-answer-salt": sent_salt},
    )
    assert salted.status_code == 200, salted.text
    assert salted.json()["receipt"]["answer"]["salt"] == sent_salt
    salts = [sent_salt, decision["receipt"]["answer"]["salt"]]

    # A caller's own words, each where a request can carry them, and each refused or not found.
    for method, url, sent in (
        ("GET", f"/api/audit/{PATH_ID}", {}),
        ("GET", "/api/audit", {"params": {"agent_id": CANARY, "outcome": CANARY}}),
        ("GET", "/fhir/Task", {"params": {"identifier": CANARY, "patient": CANARY}}),
        ("GET", f"/fhir/Task/{PATH_ID}", {}),
        ("GET", "/fhir/Task", {"params": {PATH_ID: CANARY}, "headers": STRICT}),
        ("POST", "/fhir/Task/_search", {"data": {"status": CANARY}}),
        ("GET", f"/api/workflow-runs/{PATH_ID}", {}),
        ("POST", f"/api/agents/{PATH_ID}/{PATH_ID}/decide", {"json": said}),
        ("POST", DEMO_DECIDE, {"json": said, "params": {"after": CANARY}}),
        ("POST", DEMO_DECIDE, {"json": said, "params": {"shadow": CANARY}}),
        ("POST", DEMO_DECIDE, {"json": said, "headers": {"x-mendari-after": CANARY}}),
        ("POST", DEMO_DECIDE, {"json": {"message": {"body": 7, KEY: CANARY}}}),
        ("POST", DEMO_DECIDE, {"content": b'{"message": "' + CANARY.encode() + b'"'}),
        ("POST", f"/api/review/{did}", {"json": {**review, "final_label": CANARY}}),
        ("POST", "/api/holds", {"json": {"agent_id": CANARY, "reason": CANARY, KEY: CANARY}}),
        # An idempotency key is never said: not when new, replayed, nor refused (ADR-0037).
        ("POST", DEMO_DECIDE, {"json": said, "headers": {"idempotency-key": CANARY}}),
        ("POST", DEMO_DECIDE, {"json": said, "headers": {"idempotency-key": CANARY}}),
        ("POST", DEMO_DECIDE, {"json": said, "headers": {"idempotency-key": CANARY * 20}}),
        # An answer's salt that is none (ADR-0039): refused, and not repeated.
        ("POST", DEMO_DECIDE, {"json": said, "headers": {"mendari-answer-salt": CANARY}}),
        # A release token, a start and a receipt of the caller's own words: each refused.
        ("POST", f"/api/actions/{PATH_ID}/start", {"json": {"token": CANARY}}),
        ("POST", f"/api/actions/{PATH_ID}/start", {"json": {"token": token[:-8] + CANARY}}),
        (
            "POST",
            f"/api/actions/{PATH_ID}/receipt",
            {"json": {"decision_id": CANARY, "start_id": CANARY, "outcome": CANARY}},
        ),
        ("GET", f"/no/such/{PATH_ID}", {"params": {CANARY: CANARY}}),
        (CANARY.upper(), "/api/audit", {}),
    ):
        ask(method, url, **sent)
    assert sum(answer.status_code >= 400 for answer in answers) >= 12  # refusals were made
    strict = [answer for answer in answers if answer.request.headers.get("prefer")]
    assert [answer.status_code for answer in strict] == [400] and found(strict[0].text, PATH_ID)
    # An input nested past the bound, the canary its every key and its innermost value: refused
    # whole at the door, before any route has it (`core/nesting.py`).
    deep: Any = CANARY
    for _ in range(nesting.MAX_DEPTH + 1):
        deep = {CANARY: deep}
    assert ask("POST", DEMO_DECIDE, json={"message": deep}).status_code == 422

    # An exception whose message carries it, leaving each span in turn.
    def raising(error: type[Exception]) -> Callable[..., Any]:
        def raises(*_: Any, **__: Any) -> Any:
            raise error(f"the patient wrote {CANARY}")

        return raises

    left: set[str] = set()  # the spans an exception left, by what each is a span of
    for owner, name, error in (
        (AuditStore, "_write", KeyError),  # inside the exclusive session that records
        (AgentProvider, "answer", ZeroDivisionError),  # inside the slot
        (AuditStore, "record", LookupError),  # inside the decision
        (AuditStore, "query", RuntimeError),  # inside the request alone
    ):
        before = len(heard.spans)
        with monkeypatch.context() as patched:
            patched.setattr(owner, name, raising(error))
            route = "/api/audit" if name == "query" else DEMO_DECIDE
            failed = ask("GET" if name == "query" else "POST", route, json=said)
        assert failed.status_code == 500, f"{name}: {failed.status_code} {failed.text}"
        raised = [span for span in heard.spans[before:] if span.status is StatusCode.ERROR]
        assert raised, name
        for span in raised:  # its type, on the span and as its status, and no word of it
            assert span.attributes["mendari.error.type"] == error.__name__, (name, span.name)
            assert span.description == error.__name__ and span.events == []
        left |= {span.name.split(" ")[0] for span in raised}
    assert left == {"POST", "GET", "mendari.decision", "mendari.provider", "mendari.db.session"}

    # Its kept input erased, where one is kept: under `hash` there is none to erase.
    erased = ask("POST", f"/api/audit/{did}/erase", json={"reason": "request"})
    assert erased.status_code == (422 if os.environ["MENDARI_PHI_MODE"] == "hash" else 200)

    # Every signal was emitted, so the search below is of something.
    assert {span.name for span in heard.spans} >= {
        f"POST {DECIDE_ROUTE}",
        "mendari.decision",
        "mendari.provider",
        "mendari.db.session",
    }
    assert {one.name for one in heard.measurements} >= set(INSTRUMENTS) - {
        "mendari.store.busy",
        "mendari.provider.draws",  # only in the opt-in trial (tests/test_provider_controls.py)
        "mendari.provider.attempts",
        "mendari.provider.breaker",
        "mendari.decide.shed",
        "mendari.turns.waited",  # only where MENDARI_TURNS is set (tests/test_turns.py)
        "mendari.turns.forced",
        "mendari.turns.wait_ms",
        "mendari.decision.rebuilt",  # only when a stop moves while a decision is made
        "mendari.lock.bytes_over",  # only when an invariant is broken
        "mendari.replay.unavailable",  # only when a scan could not replay a record
        "mendari.store.wal_truncations",  # only after an erasure, on a SQLite file
    }
    upstream_trace = json.dumps([trace_headers(sent) for sent in [*asked, *ehr.requests]])
    logs = logged(capsys, caplog)
    nothing_leaked(heard, logs, refused(answers), upstream_trace)
    secrets_held = [os.environ["MENDARI_RELEASE_KEY"], token, json.loads(token)["payload"]]
    for salt in salts:
        unpadded = salt + "=" * (-len(salt) % 4)
        secrets_held += [salt, base64.urlsafe_b64decode(unpadded).hex()]
    for secret in secrets_held:
        assert secret not in heard.text() and secret not in logs and secret not in upstream_trace
    # What went upstream as a trace is this listener's own spans, never the caller's header.
    assert all("traceparent" in sent.headers for sent in [*asked, *ehr.requests])
    assert all("tracestate" not in sent.headers for sent in [*asked, *ehr.requests])


# What the fourth way of running adds to the first three: sign-in with memberships, the agent
# registry mounted under the engine, and an organization's agent store: every route there is.
EVERYTHING = "memberships, registry and store"
DOCUMENTED = {"off": 98, "hash": 98, "encrypt": 98, EVERYTHING: 196}


@pytest.mark.parametrize("mode", list(DOCUMENTED))
def test_every_route_with_the_canary_in_all_it_takes(
    mode: str,
    tmp_path: Path,
    heard: Capture,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The server's own description of itself, driven as its contract test drives it
    (`tests/test_openapi_contract.py`), then every route that description leaves out (a
    sign-in's and a launch's pages, the scheduled jobs, the console): the canary in every
    query parameter, every header and every text of every body, and its second in every path.
    Whatever a route does with what it is sent, none of it is in a span, a measurement, a log
    line or an error's body. Under each PHI mode in open mode, and once with every route the
    product has mounted."""
    headers = dict(PLANTED_HEADERS)
    base = "http://testserver"
    if mode == EVERYTHING:
        monkeypatch.setenv("MENDARI_ACCOUNTS", "memberships")
        monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
        monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "telemetry")
        monkeypatch.setenv("MENDARI_PUBLIC_URL", "https://mendari.test")
        monkeypatch.setenv("MENDARI_REGISTRY", "on")
        monkeypatch.setenv("MENDARI_AGENT_STORE", "on")
        monkeypatch.setenv("MENDARI_REGISTRY_REVIEW_ORG", "north-clinic")
        encrypt_mode(monkeypatch)  # sign-in never runs without it
        with encrypted_store(tmp_path / "a.db") as store:
            session = member(store, org="north-clinic", roles=["admin"])
        # The person's session beside the caller's own cookie, and the mark of the console.
        headers = {**headers, **session, "cookie": f"{session['cookie']}; theme={CANARY}"}
        base = "https://mendari.test"
    else:
        phi_mode(monkeypatch, mode)
    caplog.set_level(logging.DEBUG)

    def offline(*_: Any, **__: Any) -> Any:
        raise OSError("no network in this test")

    monkeypatch.setattr(socket, "create_connection", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    app = create_app(db_path=tmp_path / "a.db", agents_paths=[TRIAGE_DIR])
    document = app.openapi()
    answers: list[Any] = []  # a TestClient's responses
    planted_body = {KEY: CANARY, "message": {"body": CANARY, KEY: [CANARY]}}

    def placed(path: str, *, own: bool) -> str:
        """A route's path with an id in each place for one: the fixture agent's own where
        `own`, the path's canary everywhere else."""
        if own:
            path = path.replace("{namespace}", "mendari-test").replace("{name}", "triage")
        return re.sub(r"\{[^}]+\}", PATH_ID, path)

    with TestClient(
        app, base_url=base, follow_redirects=False, raise_server_exceptions=False
    ) as served:
        for path, operations in document["paths"].items():
            for method, operation in operations.items():
                for own in (True, False):
                    sent: dict[str, Any] = {}
                    body = operation.get("requestBody", {}).get("content", {})
                    if body:
                        media, described = next(iter(body.items()))
                        value: Any = planted_body
                        if own:  # a body of the route's own shape, the canary its texts
                            shaped = sample(described.get("schema", {}), document)
                            value = json.loads(json.dumps(shaped).replace(MARKER, CANARY))
                        if media == "application/json":
                            sent["json"] = value
                        elif media == "application/x-www-form-urlencoded":
                            sent["data"] = value if isinstance(value, dict) else {}
                        else:
                            sent["content"] = CANARY.encode()
                    query = {
                        parameter["name"]: CANARY
                        for parameter in operation.get("parameters", [])
                        if parameter["in"] == "query"
                    }
                    answers.append(
                        served.request(
                            method,
                            placed(path, own=own),
                            params={**query, "probe": CANARY},
                            headers=headers,
                            **sent,
                        )
                    )
        documented = len(answers)
        # What the description leaves out: each route, by each method it takes, with what a
        # sign-in, a launch or a scheduled job is sent, the canary in each.
        asked = dict.fromkeys(("code", "state", "iss", "launch", "error", "next", "probe"), CANARY)
        for route in app.router.routes:
            path = getattr(route, "path", "")
            if not path or path in document["paths"]:
                continue
            for method in sorted((getattr(route, "methods", None) or {"GET"}) - {"HEAD"}):
                sent = {} if method == "GET" else {"json": planted_body}
                answers.append(
                    served.request(
                        method, placed(path, own=False), params=asked, headers=headers, **sent
                    )
                )
    assert documented == 2 * DOCUMENTED[mode] and len(answers) - documented >= 16
    unhandled = [
        f"{a.request.method} {a.request.url.path}" for a in answers if a.status_code == 500
    ]
    assert unhandled == []
    requests = heard.of(SpanKind.SERVER)
    assert len(requests) == len(answers) - 6  # all but the three probes, each asked twice
    assert heard.total("mendari.http.requests") == len(requests)
    templates = {getattr(route, "path", None) for route in app.router.routes}
    named = {span.attributes["http.route"] for span in requests if "http.route" in span.attributes}
    assert named and all(
        route in document["paths"] or route in templates or route.startswith("/registry/")
        for route in named
    ), named
    if mode == EVERYTHING:  # the person's organization, as the guard knew it
        assert {span.attributes.get("mendari.org") for span in requests} == {None, "north-clinic"}
    nothing_leaked(heard, logged(capsys, caplog), refused(answers))


def test_a_refusal_says_where_a_body_is_wrong_in_the_routes_own_words(client: TestClient) -> None:
    """Where a body is wrong is said by the names the route's own model declares
    (`server/errors.py` `own_words`): a key the caller made up is left out, whatever its words,
    in a JSON refusal and in a FHIR one."""
    body = {"feedback": 7, KEY: {"deep": CANARY}, CANARY: 1, "extension": [CANARY]}
    answer = client.post("/cds-services/mendari-test.triage/feedback", json=body)
    assert answer.status_code == 422 and not found(answer.text)
    places = sorted(problem["loc"] for problem in answer.json()["detail"])
    assert places == [["body"], ["body"], ["body", "extension"], ["body", "feedback"]]
    fhir = client.post("/fhir/Task/_search", data={"_count": CANARY})
    assert fhir.status_code == 400 and not found(fhir.text)


def test_the_security_log_names_a_method_no_server_knows_as_other(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    """A method is a caller's text: the access line says `_OTHER` for one no server knows, as
    the span does, and the method itself for one it does."""
    capsys.readouterr()
    client.request(CANARY.upper(), "/api/audit")
    client.request("QUERY", "/api/audit")
    client.get("/api/audit")
    lines = security_lines(capsys.readouterr().out)
    assert [line["method"] for line in lines] == ["_OTHER", "QUERY", "GET"]
    assert not found(json.dumps(lines))


def test_a_callers_request_id_is_logged_as_the_id_it_is_and_is_on_no_span(
    client: TestClient, heard: Capture, capsys: pytest.CaptureFixture[str]
) -> None:
    """The one header whose value is kept: a well-formed `X-Request-Id` is the request's id,
    in the access line and on the answer, so that a caller finds its own request. It is an id
    of the caller's choosing, as a trace's is, and telemetry has no place for it."""
    capsys.readouterr()
    answer = client.get("/api/audit", headers={"x-request-id": CANARY})
    assert answer.headers["x-request-id"] == CANARY
    (line,) = security_lines(capsys.readouterr().out)
    assert line["request_id"] == CANARY
    assert heard.spans and not found(heard.text())


# -- with the process's own providers, as a deployment sets them --------------------------------

# What a deployment does: sets its SDK's providers as the process's, then serves. Run in a
# process of its own, since the API lets a process set them once. The same process then makes
# a plain FastAPI app with its own telemetry left on: the control, which shows what the same
# listener is given when FastAPI's instrumentation runs.
PROCESS_WIDE = r"""
import json
import sys
from pathlib import Path

from tests.support.otel_capture import Capture

CANARY = sys.argv[1]
capture = Capture()
capture.listen_to_the_process()

from fastapi import FastAPI
from fastapi.testclient import TestClient

from mendari.core import telemetry
from mendari.core.decision import Decision
from mendari.server.app import create_app

DECIDE = "/api/agents/mendari/portal-message-agent/decide"


def kept() -> dict:
    said = {
        "text": capture.text(),
        "scopes": sorted({name for name, _ in capture.scopes}),
        "spans": sorted({span.name for span in capture.spans}),
        "instruments": sorted({made.name for made in capture.instruments}),
        "logs": len(capture.logs),
        "problems": capture.problems(telemetry.SPAN_ATTRIBUTES, telemetry.METRIC_ATTRIBUTES),
        "errors": sorted(
            {span.attributes.get("mendari.error.type", "") for span in capture.spans} - {""}
        ),
    }
    capture.clear()
    capture.scopes.clear()
    capture.instruments.clear()
    return said


def broken(*_, **__):
    raise RuntimeError(f"the patient wrote {CANARY}")


result = {"listening": telemetry.listening()}
app = create_app(db_path=Path(sys.argv[2]))
with TestClient(app, raise_server_exceptions=False) as client:
    said = {"message": {"body": f"I need a refill. {CANARY}"}}
    statuses = [client.post(DECIDE, params={"q": CANARY}, json=said).status_code]
    statuses.append(client.get(f"/api/audit/{CANARY}", params={"agent_id": CANARY}).status_code)
    decide, Decision.decide = Decision.decide, broken
    statuses.append(client.post(DECIDE, json=said).status_code)
    Decision.decide = decide
result["statuses"] = statuses
result["mendari"] = kept()

plain = FastAPI()


@plain.get("/read/{name}")
def read(name: str) -> None:
    broken()


with TestClient(plain, raise_server_exceptions=False) as client:
    client.get(f"/read/{CANARY}", params={"q": CANARY})
result["fastapi"] = kept()
print("RESULT " + json.dumps(result))
"""


def test_a_deployments_own_providers_are_given_mendaris_signals_and_no_others(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prepare_child_store: Callable[[str | Path], None],
) -> None:
    """The process's own providers, set as an SDK sets them, are given Mendari's spans and
    measurements and nothing else: none of FastAPI's own (whose spans carry the raw path and
    query, and whose log records an unhandled exception with its message), no log record, and
    the canary nowhere, under PHI mode `encrypt`. The control shows the same listener given
    all of that by a plain FastAPI app in the same process."""
    encrypt_mode(monkeypatch)
    # The repository's root on its path, for the listener, before whatever this run's has.
    path = os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH", "")]))
    environment = {**os.environ, "MENDARI_RATE_LIMITS": "off", "PYTHONPATH": path}
    target = tmp_path / "audit.db"
    prepare_child_store(target)
    ran = subprocess.run(
        [sys.executable, "-c", PROCESS_WIDE, CANARY, str(target)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=600,  # against a child that hangs: no bound on how fast it is
        check=False,
    )
    assert ran.returncode == 0, ran.stderr[-2000:]
    (line,) = [line for line in ran.stdout.splitlines() if line.startswith("RESULT ")]
    result = json.loads(line.removeprefix("RESULT "))
    assert result["listening"] and result["statuses"] == [200, 404, 500]
    with AuditStore(target, read_only=True) as store:
        assert store.verify()["ok"] and len(store.query()) == 1
    mine = result["mendari"]
    assert mine["scopes"] == ["mendari"] and mine["logs"] == 0 and mine["problems"] == []
    assert set(mine["spans"]) >= {
        f"POST {DECIDE_ROUTE}",
        "GET /api/audit/{decision_id}",
        "mendari.decision",
        "mendari.provider",
        "mendari.db.session",
    }
    assert mine["instruments"] == sorted(INSTRUMENTS)
    assert mine["errors"] == ["RuntimeError"]  # the type as raised, not what replaces it
    assert not found(mine["text"])
    said = [line for line in ran.stdout.splitlines() if not line.startswith("RESULT ")]
    assert said and not found("\n".join(said)) and not found(ran.stderr)
    # The control: FastAPI's own telemetry, left on, hands the same listener the path, the
    # query and the exception's message.
    control = result["fastapi"]
    assert control["scopes"] == ["fastapi"] and control["logs"] >= 1
    assert found(control["text"]) and "url.query" in control["text"]
    assert control["problems"]


# -- the search finds what it is for ------------------------------------------------------------


def test_the_search_finds_an_attribute_set_past_the_allow_list(
    client: TestClient, heard: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A planted leak, as a hook would make one that spoke to the span itself: the checks the
    canary tests run fail on it, by its name and by what it holds."""
    decide = Decision.decide

    def leaking(self: Decision, inputs: Any, **asked: Any) -> Any:
        trace.get_current_span().set_attribute("url.query", json.dumps(inputs))
        return decide(self, inputs, **asked)

    monkeypatch.setattr(Decision, "decide", leaking)
    assert client.post(DECIDE, json=message(f"hello {CANARY}")).status_code == 200
    problems = heard.problems(telemetry.SPAN_ATTRIBUTES, telemetry.METRIC_ATTRIBUTES)
    assert problems == [f"span 'POST {DECIDE_ROUTE}': url.query is not on the allow-list"]
    assert found(heard.text())
    with pytest.raises(AssertionError):
        nothing_leaked(heard)
    # The same words under a name on the list are found by what they are, where its name
    # would pass.
    heard.clear()

    def leaking_under_a_name(self: Decision, inputs: Any, **asked: Any) -> Any:
        trace.get_current_span().set_attribute("mendari.org", inputs["message"]["body"])
        return decide(self, inputs, **asked)

    monkeypatch.setattr(Decision, "decide", leaking_under_a_name)
    assert client.post(DECIDE, json=message(f"hello {CANARY}")).status_code == 200
    assert heard.problems(telemetry.SPAN_ATTRIBUTES, telemetry.METRIC_ATTRIBUTES) == []
    with pytest.raises(AssertionError, match="the canary is in a span"):
        nothing_leaked(heard)


def test_the_search_finds_an_exceptions_message_once_the_api_records_it(
    client: TestClient, heard: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A planted regression: spans started the API's own way, as if `start_span` no longer
    told it otherwise. An exception that leaves them is then recorded, message and stack, and
    the checks the canary tests run fail on each."""
    started = otel_capture._Tracer.start_as_current_span

    def the_apis_own_way(self: Any, name: str, **asked: Any) -> Any:
        return started(
            self, name, **{**asked, "record_exception": True, "set_status_on_exception": True}
        )

    monkeypatch.setattr(otel_capture._Tracer, "start_as_current_span", the_apis_own_way)

    def refuses(*_: Any, **__: Any) -> None:
        raise OSError(f"the patient wrote {CANARY}")

    monkeypatch.setattr(AuditStore, "record", refuses)
    with pytest.raises(OSError):
        client.post(DECIDE, json=message("hello"))
    problems = heard.problems(telemetry.SPAN_ATTRIBUTES, telemetry.METRIC_ATTRIBUTES)
    assert f"span 'POST {DECIDE_ROUTE}': an event, 'exception'" in problems
    assert "span 'mendari.decision': an event, 'exception'" in problems
    assert any("its status says" in problem for problem in problems)
    assert found(heard.text())
    with pytest.raises(AssertionError):
        nothing_leaked(heard)
