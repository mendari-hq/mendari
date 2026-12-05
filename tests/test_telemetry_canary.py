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

The listener is `tests/support/otel_capture.py`. Everything is synthetic.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from opentelemetry import metrics, trace
from opentelemetry.trace import SpanKind, StatusCode

from mendari import AuditStore
from mendari import alerts as alerts_module
from mendari.core import telemetry
from mendari.core.decision import Decision
from mendari.errors import OutOfTime, StoreBusy, WriterFenced
from mendari.providers.agent import AgentProvider
from mendari.server.app import create_app
from mendari.server.capacity import ModelWork, Slot
from tests.conftest import (
    CALM_ANSWERS,
    CALM_URL,
    CALM_VERSION,
    TRIAGE_DIR,
    encrypt_mode,
    encrypted_store,
    message,
    signed_in,
)
from tests.support.cds_messages import HOOK, message_ehr
from tests.support.chart_ehr import ChartEhr
from tests.support.otel_capture import Capture, SpanRecord

CANARY = "zqcanary7f3k9d2mxw"  # letters and digits only: no encoding of it hides it


def found(text: str, canary: str = CANARY) -> bool:
    """Whether `text` holds the canary, whatever the case it was put in."""
    return canary.lower() in text.lower()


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
}
# Each instrument the record names, with its kind.
INSTRUMENTS = {
    "mendari.http.requests": "counter",
    "mendari.http.duration_ms": "histogram",
    "mendari.decisions": "counter",
    "mendari.decision.duration_ms": "histogram",
    "mendari.provider.calls": "counter",
    "mendari.db.sessions": "counter",
    "mendari.store.busy": "counter",
    "mendari.decide.shed": "counter",
}


def test_the_allow_lists_are_the_records_and_each_signal_declares_only_names_on_them() -> None:
    assert set(telemetry.SPAN_ATTRIBUTES) == SPAN_ATTRIBUTES
    assert set(telemetry.METRIC_ATTRIBUTES) == METRIC_ATTRIBUTES
    # Aligned: every name on a list is one some signal carries, and no signal carries another.
    assert set().union(*telemetry.SPANS.values()) == SPAN_ATTRIBUTES
    assert set().union(*(metric.attributes for metric in telemetry.METRICS)) == METRIC_ATTRIBUTES
    assert {metric.name: metric.kind for metric in telemetry.METRICS} == INSTRUMENTS
    # What a metric carries of a span's is the same name: one vocabulary, a subset for metrics.
    only_metrics = {"http.response.status_class", "mendari.store.wait", "mendari.shed.reason"}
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
    assert heard.spans == [] and heard.instruments == []
    with telemetry.start_span("mendari.decision", attributes={"mendari.agent.id": "a/b"}):
        assert trace.get_current_span().get_span_context().is_valid
    (kept,) = heard.spans
    assert (kept.name, kept.scope, kept.ended) == ("mendari.decision", "mendari", True)
    assert kept.attributes == {"mendari.agent.id": "a/b"} and kept.kind is SpanKind.INTERNAL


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
                pass
            seen.decided("AUTO", "routine")
    cap = telemetry.MAX_METRIC_AGENTS
    for name in ("mendari.decisions", "mendari.decision.duration_ms", "mendari.provider.calls"):
        named = [one.attributes["mendari.agent.id"] for one in heard.measured(name)]
        assert set(named) == {*agents[:cap], "other"}, name
        assert named.count("other") == 12 and named.count(agents[0]) == 2, name
    calls = heard.measured("mendari.provider.calls")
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

    monkeypatch.setattr(alerts_module.httpx, "post", post)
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
    with telemetry.server_request("GET", "/api/audit", traceparent=sent, org=lambda: None):
        assert telemetry.inject_trace_headers({})["traceparent"].split("-")[1] != TRACE_ID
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
