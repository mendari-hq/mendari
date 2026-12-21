# SPDX-License-Identifier: Apache-2.0
"""Traces and metrics that hold nothing a patient wrote (ADR-0031, section 6).

Mendari speaks to OpenTelemetry here and nowhere else, and through its API alone: a deployment
that wants traces and metrics brings its own SDK and sets its providers as the process's
(`opentelemetry.trace.set_tracer_provider`, `opentelemetry.metrics.set_meter_provider`, or the
SDK's own configuration). From then on what is listed below reaches them. Nothing here exports,
samples, or starts a thread.

**What may be said** is two allow-lists, `SPAN_ATTRIBUTES` and `METRIC_ATTRIBUTES`. An attribute
whose name is on neither is dropped where it is set; a value is a truth value, a whole number,
or a text of at most `MAX_VALUE_CHARS` printable characters. Every value comes from Mendari's
own vocabulary (an outcome, a wait, a failure's code, a route's template) or from what a
deployment set up (an agent's id and version, a provider's slot and variant, an organization's
id): none is a caller's text. A method no server knows is `_OTHER`, and a path that matches no
route has no `http.route`. No span has an event or a link.

**Spans** (`SPANS`: each with the attributes it may carry):

- `<METHOD> <route template>` (`<METHOD>` alone where no route matched; `HTTP` for a method no
  server knows), a server span for each request but the health probes (`server_request`, from
  `server/security_log.py`): the method, the route's template, the status, and the organization
  of the principal the guard let through.
- `mendari.decision`, for each decision a store records (`deciding`, from `core/decision.py`):
  the agent's id and version, the organization it acts for, whether it is a shadow decision and
  whether it follows others in a workflow run, and, once decided, its outcome and priority. A
  decision made with no store (an evaluation's case, a test's, a probe's) is no decision of
  the deployment's: it has no span and is not counted.
- `mendari.provider`, for each slot a decision asks, an evaluation's case included
  (`provider_call`): the agent's id, the slot, the variant, and what the slot came to: `ok`,
  or the code its failure is recorded under. A slot is one span and one count whether or not a
  call left the process: the budget's count and the provider's own check are inside it.
- `mendari.db.session`, for each exclusive session, which holds the chain's lock
  (`db_session`, from `core/db.py`): the database's kind and how it ended (`DB_OUTCOMES`).

**Metrics** (`METRICS`): `mendari.http.requests` and `mendari.http.duration_ms` (method, route
template, status class); `mendari.decisions` (agent, outcome or `error`, priority, shadow,
workflow-linked) and `mendari.decision.duration_ms` (agent, outcome); `mendari.provider.calls`
(agent, slot, variant, outcome); during the serving circuit trial, `mendari.provider.draws`
(agent, slot, variant, draw outcome), `mendari.provider.attempts` (agent, slot, variant)
and `mendari.provider.breaker` (event). `mendari.db.sessions` counts every session (kind,
exclusive, outcome); `mendari.store.busy`, each wait on the database that ran out (the wait,
the kind); `mendari.decide.shed`, work that calls a model refused for want of a slot (why);
`mendari.turns.waited`, `mendari.turns.forced` and `mendari.turns.wait_ms`, a decision's waits
for its turn, those that ran out, and how long each took (where it waited: `start`, `return` or
`session`), none where `MENDARI_DECISIONS_AT_WORK` and
`MENDARI_TURNS` are both 0 (`core/turns.py`);
`mendari.decision.rebuilt`, each decision rebuilt because a stop moved while it was made
(the kind, ADR-0037); `mendari.lock.bytes_over`, each list of writes sent under the chain's
lock past its bound in bytes (the kind, ADR-0038: an invariant broken, which the log line names
by its site); `mendari.idempotency.requests`, each request sent with an idempotency key, by
what became of the key (ADR-0037, never the key); `mendari.replay.unavailable`, each decision
whose record a replay scan will report `unavailable`, by one closed cause (`count_replay`, which
the operator's checks' `replay_members` tallies in this process too: the share of decisions
recorded with no member, and apart from it those whose member is kept in a record a reader
cannot hold whole); and `mendari.store.wal_truncations`, each attempt to truncate a SQLite
store's write-ahead log (`truncated` or `incomplete`), by what made it (`WAL_ATTEMPTS`: an
erasure, a purge, or the server's retry of one an erasure left).
No metric names an organization. A metric names an agent by its id for the first
`MAX_METRIC_AGENTS` agents a listener hears of; any after is `other`, its slot and variant with
it, so the series a deployment keeps are bounded whatever it is asked to decide with.

**An exception that leaves a span leaves its type and nothing else.** The API's own block
records an exception as an event, with its message and its stack, and sets the span's status to
its words, and it does so for every span the exception leaves on its way up. A message can
quote the input. So every span is started here, by `start_span`, which tells the API to do
neither and says `mendari.error.type` and a status of that type's name. A work stopped from
outside (a cancelled task) is no error of its own and says nothing.

**Nobody listening costs a look.** Until a provider is set the API hands out its own
placeholders, which record nothing (`_silent`). Each hook asks once whether anyone listens and,
if nobody does, is handed one shared object that does nothing: no span is started, no clock is
read, no attribute is built. The API itself is asked on the first observation and on every
`ASK_EVERY`-th after it, since its answer is the costly part while none is set (`_Process`).

**A caller's trace** (W3C Trace Context). A request's `traceparent` is read
(`extract_trace_context`), and every call Mendari makes upstream for that request carries one
(`inject_trace_headers`): a call to an agent's service or a model provider
(`providers/http.py`), every request to a FHIR server and to an EHR's, an identity provider's
or a CDS client's token and key endpoints (`standards/fhir_client.py` `GuardedHttp`), and a
post to the alert webhook (`alerts.py`). Only from a valid span context: with no SDK and no
`traceparent` no header is added; with no SDK and a valid one the caller's is passed on, its
two ids and its flags; with an SDK the call carries the span it was made in. A request that
already runs inside a span (a host's own instrumentation around the app) is that span's child,
and its header is not read again.

**Limits.**

- A provider set after the process has begun to work is heard within `ASK_EVERY` (16)
  observations, not at the next one. One set before the first request, as an SDK's
  configuration does, is heard from the first.
- `mendari.decisions` says `error` for every decision that raised, whether the engine failed
  (a busy store, a fault) or refused what it was asked (an `after` that names no run it may
  join, an input nested too deep): the span's `mendari.error.type` and the request's status
  tell the two apart, the metric does not.
- A caller's `tracestate` is never read, so it is neither recorded nor passed upstream: it is
  free text of the caller's choosing (up to 256 printable characters an entry), and the
  standard lets a service at a boundary of trust drop it. What goes upstream as `tracestate`
  is only what a listening SDK put on its own span.
- A `traceparent`'s ids are the caller's own 48 hexadecimal digits, recorded and passed on as
  ids are.
- FastAPI's own instrumentation is off in Mendari's apps (`FASTAPI_ARGUMENTS`): its spans
  carry the raw path and query, and its log records an unhandled exception's message. What a
  host adds around the app itself (an auto-instrumentation agent, a contrib package for ASGI,
  httpx or the database driver) records what that package records, not what is listed here.
- Three kinds of call carry no trace context: a registry's client (`hub/client.py`), the
  watch for a registry's recalls (`server/recalls.py`) and the installer's own.
- An agent's own service is another process: what it traces is its author's.
- A registry run on its own (`mendari.hub.registry`, not mounted under an engine) has no
  request span: the request's span is the engine's request log's. Its sessions on the database
  are observed as any are.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Final, Literal, Self, TypeVar

from opentelemetry import context as otel_context
from opentelemetry import metrics, trace
from opentelemetry.context import Context
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from mendari.core import clock, tenancy
from mendari.errors import (
    FAILURE_CODES,
    NoOrganization,
    OutOfTime,
    ProviderError,
    StoreBusy,
    WritesRefused,
)

# What a tracer and a meter of Mendari's are asked for by: the instrumentation scope's name.
SCOPE: Final = "mendari"
# The longest text an attribute's value may be.
MAX_VALUE_CHARS: Final = 200
# The agents a metric names by their ids; any after is `OTHER`.
MAX_METRIC_AGENTS: Final = 64
OTHER: Final = "other"

Value = str | bool | int
Attributes = Mapping[str, Value | None]

HTTP_METHOD: Final = "http.request.method"
HTTP_ROUTE: Final = "http.route"
HTTP_STATUS: Final = "http.response.status_code"
HTTP_STATUS_CLASS: Final = "http.response.status_class"
ORG: Final = "mendari.org"
AGENT_ID: Final = "mendari.agent.id"
AGENT_VERSION: Final = "mendari.agent.version"
DECISION_OUTCOME: Final = "mendari.decision.outcome"
DECISION_PRIORITY: Final = "mendari.decision.priority"
DECISION_SHADOW: Final = "mendari.decision.shadow"
DECISION_LINKED: Final = "mendari.decision.workflow_linked"
DB_KIND: Final = "mendari.db.kind"
DB_EXCLUSIVE: Final = "mendari.db.exclusive"
DB_OUTCOME: Final = "mendari.db.outcome"
PROVIDER_SLOT: Final = "mendari.provider.slot"
PROVIDER_VARIANT: Final = "mendari.provider.variant"
PROVIDER_OUTCOME: Final = "mendari.provider.outcome"
PROVIDER_EVENT: Final = "mendari.provider.event"
STORE_WAIT: Final = "mendari.store.wait"
SHED_REASON: Final = "mendari.shed.reason"
TURN_AT: Final = "mendari.turn.at"
IDEMPOTENCY_STATE: Final = "mendari.idempotency.state"
REPLAY_CAUSE: Final = "mendari.replay.cause"
WAL_OUTCOME: Final = "mendari.wal.outcome"
WAL_ATTEMPT: Final = "mendari.wal.attempt"
ERROR_TYPE: Final = "mendari.error.type"

# Every name a span's attribute may have.
SPAN_ATTRIBUTES: Final = frozenset(
    {
        HTTP_METHOD,
        HTTP_ROUTE,
        HTTP_STATUS,
        ORG,
        AGENT_ID,
        AGENT_VERSION,
        DECISION_OUTCOME,
        DECISION_PRIORITY,
        DECISION_SHADOW,
        DECISION_LINKED,
        DB_KIND,
        DB_EXCLUSIVE,
        DB_OUTCOME,
        PROVIDER_SLOT,
        PROVIDER_VARIANT,
        PROVIDER_OUTCOME,
        ERROR_TYPE,
    }
)
# Every name a measurement's attribute may have: few values each, and no organization.
METRIC_ATTRIBUTES: Final = frozenset(
    {
        HTTP_METHOD,
        HTTP_ROUTE,
        HTTP_STATUS_CLASS,
        AGENT_ID,
        DECISION_OUTCOME,
        DECISION_PRIORITY,
        DECISION_SHADOW,
        DECISION_LINKED,
        PROVIDER_SLOT,
        PROVIDER_VARIANT,
        PROVIDER_OUTCOME,
        PROVIDER_EVENT,
        DB_KIND,
        DB_EXCLUSIVE,
        DB_OUTCOME,
        STORE_WAIT,
        SHED_REASON,
        TURN_AT,
        IDEMPOTENCY_STATE,
        REPLAY_CAUSE,
        WAL_OUTCOME,
        WAL_ATTEMPT,
    }
)

REQUEST: Final = "request"  # a request's span is named by its method and route (`_Request`)
DECISION: Final = "mendari.decision"
PROVIDER: Final = "mendari.provider"
DB_SESSION: Final = "mendari.db.session"
# Each span, with the attributes it may carry.
SPANS: Final[Mapping[str, frozenset[str]]] = {
    REQUEST: frozenset({HTTP_METHOD, HTTP_ROUTE, HTTP_STATUS, ORG, ERROR_TYPE}),
    DECISION: frozenset(
        {
            AGENT_ID,
            AGENT_VERSION,
            ORG,
            DECISION_OUTCOME,
            DECISION_PRIORITY,
            DECISION_SHADOW,
            DECISION_LINKED,
            ERROR_TYPE,
        }
    ),
    PROVIDER: frozenset({AGENT_ID, PROVIDER_SLOT, PROVIDER_VARIANT, PROVIDER_OUTCOME, ERROR_TYPE}),
    DB_SESSION: frozenset({DB_KIND, DB_EXCLUSIVE, DB_OUTCOME, ERROR_TYPE}),
}


@dataclass(frozen=True)
class Metric:
    """An instrument: its name, its kind, its unit, what it counts, and the attributes a
    measurement of it may carry."""

    name: str
    kind: Literal["counter", "histogram"]
    unit: str
    description: str
    attributes: frozenset[str]


HTTP_REQUESTS: Final = "mendari.http.requests"
HTTP_DURATION: Final = "mendari.http.duration_ms"
DECISIONS: Final = "mendari.decisions"
DECISION_DURATION: Final = "mendari.decision.duration_ms"
PROVIDER_CALLS: Final = "mendari.provider.calls"
PROVIDER_DRAWS: Final = "mendari.provider.draws"
PROVIDER_ATTEMPTS: Final = "mendari.provider.attempts"
PROVIDER_BREAKER: Final = "mendari.provider.breaker"
DB_SESSIONS: Final = "mendari.db.sessions"
STORE_BUSY: Final = "mendari.store.busy"
DECIDE_SHED: Final = "mendari.decide.shed"
TURNS_WAITED: Final = "mendari.turns.waited"
TURNS_FORCED: Final = "mendari.turns.forced"
TURNS_WAIT: Final = "mendari.turns.wait_ms"
DB_LOCK_HELD: Final = "mendari.db.lock_held_ms"
DECISION_REBUILT: Final = "mendari.decision.rebuilt"
LOCK_BYTES_OVER: Final = "mendari.lock.bytes_over"
IDEMPOTENCY_REQUESTS: Final = "mendari.idempotency.requests"
REPLAY_UNAVAILABLE: Final = "mendari.replay.unavailable"
# Why a decision's record holds no member a scan can replay (notes/plans/e6-engine-6.md, section
# 3): the first four keep the omission `bounds` in place of a member (`replay_capture.CAUSES`),
# `envelope` keeps its member in a record a reader cannot hold whole. Closed: nothing else is said.
REPLAY_CAUSES: Final = ("size", "arithmetic_profile", "inconsistent", "internal", "envelope")
WAL_TRUNCATIONS: Final = "mendari.store.wal_truncations"
_OF_A_REQUEST: Final = frozenset({HTTP_METHOD, HTTP_ROUTE, HTTP_STATUS_CLASS})
METRICS: Final = (
    Metric(HTTP_REQUESTS, "counter", "{request}", "Requests answered.", _OF_A_REQUEST),
    Metric(HTTP_DURATION, "histogram", "ms", "How long a request took.", _OF_A_REQUEST),
    Metric(
        DECISIONS,
        "counter",
        "{decision}",
        "Decisions a store records, by outcome; `error` for one that raised.",
        frozenset(
            {AGENT_ID, DECISION_OUTCOME, DECISION_PRIORITY, DECISION_SHADOW, DECISION_LINKED}
        ),
    ),
    Metric(
        DECISION_DURATION,
        "histogram",
        "ms",
        "How long a decision took, its providers and its record included.",
        frozenset({AGENT_ID, DECISION_OUTCOME}),
    ),
    Metric(
        PROVIDER_CALLS,
        "counter",
        "{call}",
        "Slots a decision asked, by what each came to: `ok` or its failure's code.",
        frozenset({AGENT_ID, PROVIDER_SLOT, PROVIDER_VARIANT, PROVIDER_OUTCOME}),
    ),
    Metric(
        PROVIDER_DRAWS,
        "counter",
        "{draw}",
        "Remote draws reaching circuit admission or a shared result, by outcome.",
        frozenset({AGENT_ID, PROVIDER_SLOT, PROVIDER_VARIANT, PROVIDER_OUTCOME}),
    ),
    Metric(
        PROVIDER_ATTEMPTS,
        "counter",
        "{attempt}",
        "HTTP attempts for those draws, including retries.",
        frozenset({AGENT_ID, PROVIDER_SLOT, PROVIDER_VARIANT}),
    ),
    Metric(
        PROVIDER_BREAKER,
        "counter",
        "{event}",
        "Serving circuit events, once per decision and upstream for each event.",
        frozenset({PROVIDER_EVENT}),
    ),
    Metric(
        DB_SESSIONS,
        "counter",
        "{session}",
        "Sessions on the database, by how each ended.",
        frozenset({DB_KIND, DB_EXCLUSIVE, DB_OUTCOME}),
    ),
    Metric(
        STORE_BUSY,
        "counter",
        "{wait}",
        "Waits on the database that ran out, by the wait.",
        frozenset({STORE_WAIT, DB_KIND}),
    ),
    Metric(
        DECIDE_SHED,
        "counter",
        "{request}",
        "Work that calls a model refused for want of a slot, by why.",
        frozenset({SHED_REASON}),
    ),
    Metric(
        TURNS_WAITED,
        "counter",
        "{wait}",
        "Waits of a decision for its turn at the process's work "
        "(`MENDARI_DECISIONS_AT_WORK`, `MENDARI_TURNS`), by where.",
        frozenset({TURN_AT}),
    ),
    Metric(
        TURNS_FORCED,
        "counter",
        "{wait}",
        "Those waits that ran out: the decision went on without its turn.",
        frozenset({TURN_AT}),
    ),
    Metric(
        TURNS_WAIT,
        "histogram",
        "ms",
        "How long each of those waits took.",
        frozenset({TURN_AT}),
    ),
    Metric(
        DB_LOCK_HELD,
        "histogram",
        "ms",
        "How long an exclusive session held the audit chain's lock: the server's own times "
        "where its write gives them, else the client's (ADR-0033).",
        frozenset({DB_KIND}),
    ),
    Metric(
        DECISION_REBUILT,
        "counter",
        "{decision}",
        "Decisions rebuilt because a stop moved while they were made (ADR-0037).",
        frozenset({DB_KIND}),
    ),
    Metric(
        LOCK_BYTES_OVER,
        "counter",
        "{write}",
        "Lists of writes sent under the audit chain's lock past their bound in bytes: an "
        "invariant broken (ADR-0038).",
        frozenset({DB_KIND}),
    ),
    Metric(
        IDEMPOTENCY_REQUESTS,
        "counter",
        "{request}",
        "Requests sent with an idempotency key, by what became of the key (ADR-0037): `new`, "
        "`replayed`, `conflict`, `mismatch`, `takeover`, `released` or `erased`. Never the key.",
        frozenset({IDEMPOTENCY_STATE}),
    ),
    Metric(
        REPLAY_UNAVAILABLE,
        "counter",
        "{decision}",
        "Decisions whose record a replay scan will report `unavailable`, by why: `size`, "
        "`arithmetic_profile`, `inconsistent` or `internal`, the record keeps the omission "
        "`bounds` in place of its member; `envelope`, it keeps its member, in a record a reader "
        "cannot hold whole.",
        frozenset({REPLAY_CAUSE}),
    ),
    Metric(
        WAL_TRUNCATIONS,
        "counter",
        "{attempt}",
        "Attempts to fold a SQLite store's write-ahead log into its file and truncate it: "
        "`truncated`, or `incomplete` where a reader or a writer kept it; after an `erasure`, in "
        "a `purge`, or the server's `retry` of what an erasure left.",
        frozenset({WAL_OUTCOME, WAL_ATTEMPT}),
    ),
)
# How a session ended: committed; refused as busy (a wait ran out); its work's own time ran out
# while it waited; refused because this process writes nothing to the store; or rolled back,
# because the work in it raised.
DB_OUTCOMES: Final = ("ok", "busy", "out_of_time", "refused", "rolled_back")
# What made an attempt to truncate a SQLite store's write-ahead log: an erasure's own, which
# never waits; a purge's, which waits for the readers; and the server's retry of one an erasure
# left incomplete, which never waits (`server/wal_retry.py`).
WAL_ATTEMPTS: Final = ("erasure", "purge", "retry")
# What a decision that raised is counted under, where one that was made has its outcome; and
# what a slot that raised anything but a provider's failure came to.
ERROR: Final = "error"

# What Mendari's apps are made with (`FastAPI(**FASTAPI_ARGUMENTS)`): FastAPI's own telemetry
# off, every signal of it. Once a host sets a provider it would start a server span of its own
# for each request with the raw path and the whole query string, and record an unhandled
# exception, message and stack, as a log record; and told to by the environment it would set
# providers itself. Mendari's request span is the one above. A FastAPI too old to have the
# setting keeps it among the arguments it does not use.
FASTAPI_ARGUMENTS: Final[Mapping[str, Any]] = {
    "telemetry": {
        "tracing": False,
        "metrics": False,
        "logs": False,
        "operation_spans": False,
        "auto_configure": False,
    }
}

# The methods a span or a metric names; any other is `_OTHER` (a method is the caller's text).
_METHODS: Final = frozenset(
    {"CONNECT", "DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT", "QUERY", "TRACE"}
)
_OTHER_METHOD: Final = "_OTHER"
# The packages whose providers are the API's own placeholders (`_silent`).
_API: Final = ("opentelemetry.trace", "opentelemetry.metrics")
_PROPAGATOR: Final = TraceContextTextMapPropagator()
_TRACEPARENT: Final = "traceparent"


def http_method(method: str) -> str:
    """A request's method as a span, a metric and the security log name it: itself where it is
    one a server knows, `_OTHER` for any other. A method is the caller's text: a client may
    send any token as one."""
    return method if method in _METHODS else _OTHER_METHOD


# -- who listens -----------------------------------------------------------------------------


class _Instruments:
    """One meter provider's instruments, made once, and the agents its metrics name."""

    def __init__(self, provider: metrics.MeterProvider):
        meter = provider.get_meter(SCOPE, version=_version())
        self._counters: dict[str, metrics.Counter] = {}
        self._histograms: dict[str, metrics.Histogram] = {}
        self._allowed = {metric.name: metric.attributes for metric in METRICS}
        for metric in METRICS:
            if metric.kind == "counter":
                self._counters[metric.name] = meter.create_counter(
                    metric.name, unit=metric.unit, description=metric.description
                )
            else:
                self._histograms[metric.name] = meter.create_histogram(
                    metric.name, unit=metric.unit, description=metric.description
                )
        self._agents: set[str] = set()
        self._lock = threading.Lock()

    def count(self, name: str, attributes: Attributes) -> None:
        self._counters[name].add(1, attributes=_clean(attributes, self._allowed[name]))

    def record(self, name: str, value: float, attributes: Attributes) -> None:
        self._histograms[name].record(value, attributes=_clean(attributes, self._allowed[name]))

    def agent(self, agent_id: str) -> str:
        """`agent_id` as a metric names it: itself for the first `MAX_METRIC_AGENTS` agents
        this listener's metrics named, `OTHER` for any after."""
        known = self._agents
        if agent_id in known:
            return agent_id
        with self._lock:
            if agent_id in known or len(known) < MAX_METRIC_AGENTS:
                known.add(agent_id)
                return agent_id
        return OTHER


class _Process:
    """The process's own listener: whatever tracer and meter providers a deployment set
    (`trace.set_tracer_provider`, `metrics.set_meter_provider`, or the environment's), which
    it may do after Mendari is imported. The API lets each be set once, so one that is found is
    kept. Until both are, the API is asked on the first observation and then on every
    `ASK_EVERY`-th, not on each: its answer costs half a microsecond while none is set."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tracer: trace.Tracer | None = None
        self._instruments: _Instruments | None = None
        self._observations = 0

    def heard(self, *, now: bool = False) -> tuple[trace.Tracer | None, _Instruments | None]:
        """The tracer to start spans with and the instruments to measure with, None for each
        that nobody listens for. `now`: ask the API whatever the count."""
        tracer, instruments = self._tracer, self._instruments
        if tracer is not None and instruments is not None:
            return tracer, instruments
        self._observations = seen = self._observations + 1
        if now or seen % ASK_EVERY == 1:
            return self._ask()
        return tracer, instruments

    def _ask(self) -> tuple[trace.Tracer | None, _Instruments | None]:
        with self._lock:
            if self._tracer is None:
                tracers = _provider(trace.get_tracer_provider)
                if tracers is not None:
                    self._tracer = _tracer_of(tracers)
            if self._instruments is None:
                meters = _provider(metrics.get_meter_provider)
                if meters is not None:
                    self._instruments = _Instruments(meters)
            return self._tracer, self._instruments


class _Given:
    """The listener given for a block (`override`): its providers, and what is made of each,
    once. One left out is the process's."""

    def __init__(
        self,
        tracer_provider: trace.TracerProvider | None,
        meter_provider: metrics.MeterProvider | None,
    ):
        self._providers = (tracer_provider, meter_provider)
        self._lock = threading.Lock()
        self._made: tuple[trace.Tracer | None, _Instruments | None] | None = None

    def heard(self, *, now: bool = False) -> tuple[trace.Tracer | None, _Instruments | None]:
        tracers, meters = self._providers
        made = self._made
        if made is None:
            with self._lock:
                made = self._made
                if made is None:
                    made = self._made = (
                        None if tracers is None or _silent(tracers) else _tracer_of(tracers),
                        None if meters is None or _silent(meters) else _Instruments(meters),
                    )
        if tracers is not None and meters is not None:
            return made
        process = _PROCESS.heard(now=now)
        return (
            process[0] if tracers is None else made[0],
            process[1] if meters is None else made[1],
        )


# While nobody listens, the API is asked for the process's providers once in this many
# observations (`_Process`).
ASK_EVERY: Final = 16
_PROCESS: Final = _Process()
# The listener given for a block (`override`), None outside one.
_GIVEN: ContextVar[_Given | None] = ContextVar("mendari_telemetry", default=None)


@contextmanager
def override(
    *,
    tracer_provider: trace.TracerProvider | None = None,
    meter_provider: metrics.MeterProvider | None = None,
) -> Iterator[None]:
    """Emit to these providers in this context, whatever the process's are: for a test, whose
    listener is its own and ends with it (the API lets a process set its providers once). One
    left out is the process's."""
    token = _GIVEN.set(_Given(tracer_provider, meter_provider))
    try:
        yield
    finally:
        _GIVEN.reset(token)


def listening() -> bool:
    """Whether a tracer or a meter records what is emitted here, asked of the API now."""
    given = _GIVEN.get()
    tracer, instruments = (_PROCESS if given is None else given).heard(now=True)
    return tracer is not None or instruments is not None


def _heard() -> tuple[trace.Tracer | None, _Instruments | None]:
    """Who listens in this context: a tracer and the instruments, None for each nobody
    listens for."""
    given = _GIVEN.get()
    return _PROCESS.heard() if given is None else given.heard()


def _provider(asked: Callable[[], Any]) -> Any:
    """The process's provider, from the API's own getter, when it is one that records; None
    while it is the API's own placeholder, and when the environment names one that does not
    load: the API raises then, each time it is asked, and says so in its log. The work goes
    on, and nobody listens."""
    try:
        provider = asked()
    except Exception:
        return None
    return None if _silent(provider) else provider


def _tracer_of(provider: trace.TracerProvider) -> trace.Tracer:
    return provider.get_tracer(SCOPE, instrumenting_library_version=_version())


def _silent(provider: object) -> bool:
    """Whether `provider` is one of the API's own, whose spans and instruments record nothing:
    the one in place until an SDK's is set, and the one that is always a no-op."""
    module = type(provider).__module__
    return any(module == own or module.startswith(own + ".") for own in _API)


def _version() -> str:
    from mendari import __version__  # the package's own module imports this one

    return __version__


# -- what is said ----------------------------------------------------------------------------


def _text(value: str) -> str:
    """`value` as an attribute may hold it: its printable characters, `MAX_VALUE_CHARS` at
    most."""
    return "".join(filter(str.isprintable, value))[:MAX_VALUE_CHARS]


def _clean(attributes: Attributes | None, allowed: frozenset[str]) -> dict[str, Value]:
    """`attributes` as a span or a measurement may carry them: those named on `allowed`, each
    a truth value, a whole number or a short printable text. Any other is left out."""
    kept: dict[str, Value] = {}
    for name, value in (attributes or {}).items():
        if name not in allowed:
            continue
        if isinstance(value, str):
            kept[name] = _text(value)
        elif isinstance(value, bool | int):
            kept[name] = value
    return kept


class Span:
    """What the work inside a span may say of it: attributes, through the allow-list, and that
    it failed. This one is nobody's: what it is told goes nowhere."""

    __slots__ = ()

    def set(self, attributes: Attributes) -> None:
        """Say these of the span: the ones on `SPAN_ATTRIBUTES`."""

    def failed(self) -> None:
        """The work failed with no exception to say so (an answer of 500): an error, with no
        words."""


class _Recorded(Span):
    __slots__ = ("_span",)

    def __init__(self, span: trace.Span):
        self._span = span

    def set(self, attributes: Attributes) -> None:
        self._span.set_attributes(_clean(attributes, SPAN_ATTRIBUTES))

    def failed(self) -> None:
        self._span.set_status(Status(status_code=StatusCode.ERROR))


_UNHEARD: Final = Span()


@contextmanager
def start_span(
    name: str,
    *,
    kind: SpanKind = SpanKind.INTERNAL,
    attributes: Attributes | None = None,
    parent: Context | None = None,
) -> Iterator[Span]:
    """A span around the block, the current one inside it, with `attributes` (those on
    `SPAN_ATTRIBUTES`), under `parent` (a caller's trace, `extract_trace_context`) or else the
    span the block is in. An exception that leaves the block leaves its type's name on the span
    (`mendari.error.type`, and an error status of that name) and nothing of its message: the
    API is told to record none (the module's docstring).

    With nobody listening no span is started; `parent`, if any, is the current context inside
    the block all the same, so that a call made there passes the caller's trace on."""
    tracer = _heard()[0]
    if tracer is None:
        if parent is None:
            yield _UNHEARD
            return
        token = otel_context.attach(parent)
        try:
            yield _UNHEARD
        finally:
            otel_context.detach(token)
        return
    with tracer.start_as_current_span(
        _text(name),
        context=parent,
        kind=kind,
        attributes=_clean(attributes, SPAN_ATTRIBUTES),
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield _Recorded(span)
        except Exception as error:
            said = _text(type(error).__name__)
            span.set_attribute(ERROR_TYPE, said)
            span.set_status(Status(status_code=StatusCode.ERROR, description=said))
            raise


# -- a caller's trace ------------------------------------------------------------------------


def extract_trace_context(traceparent: str | None) -> Context | None:
    """The caller's trace as a context to start a span under, from its `traceparent` header
    (W3C Trace Context); None when it sent none, or one that is not valid. Nothing else of the
    caller's is read: its `tracestate` is its own text (the module's limits)."""
    if not traceparent:
        return None
    context = _PROPAGATOR.extract({_TRACEPARENT: traceparent}, context=otel_context.get_current())
    return context if trace.get_current_span(context).get_span_context().is_valid else None


_Headers = TypeVar("_Headers", bound=MutableMapping[str, str])


def inject_trace_headers(headers: _Headers) -> _Headers:
    """`headers`, with what passes this work's trace to the service a call goes to, where
    there is a trace to pass: `traceparent`, and the `tracestate` a listening SDK put on its
    span. Nothing is added unless the current span context is valid: with no SDK, only inside a
    request that came with a valid `traceparent`, which is then passed on as it came."""
    if trace.get_current_span().get_span_context().is_valid:
        _PROPAGATOR.inject(headers)
    return headers


# -- the hooks -------------------------------------------------------------------------------


class Observed:
    """What a hook hands the work it observes, to be told what the work came to. This one is
    what every hook is when nobody listens: entered, told anything and left, it does nothing."""

    __slots__ = ()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    def answered(self, status: int) -> None:
        """The status a request was answered with, as far as it is known."""

    def decided(self, outcome: str, priority: str) -> None:
        """The outcome and priority a decision came to."""


UNOBSERVED: Final = Observed()


class _Told(Observed):
    """What a hook with someone listening hands the work: it keeps what it is told."""

    __slots__ = ("outcome", "priority", "status")

    def __init__(self) -> None:
        self.status = 500  # until the request is answered
        self.outcome: str | None = None
        self.priority: str | None = None

    def answered(self, status: int) -> None:
        self.status = status

    def decided(self, outcome: str, priority: str) -> None:
        self.outcome, self.priority = outcome, priority


def server_request(
    method: str,
    route: str | None,
    *,
    traceparent: str | None,
    org: Callable[[], str | None],
) -> AbstractContextManager[Observed]:
    """What observes one request (`server/security_log.py`): its server span, under the
    caller's trace when its `traceparent` names one, and its two measurements. `route` is the
    route's template, never a path; `org` says, once the request is answered, the organization
    of the principal the guard let through. Tell it the status (`answered`) before leaving it."""
    tracer, meters = _heard()
    parent = None
    if traceparent and not trace.get_current_span().get_span_context().is_valid:
        parent = extract_trace_context(traceparent)
    if tracer is None and meters is None and parent is None:
        return UNOBSERVED
    return _request(meters, http_method(method), route, parent, org)


@contextmanager
def _request(
    meters: _Instruments | None,
    method: str,
    route: str | None,
    parent: Context | None,
    org: Callable[[], str | None],
) -> Iterator[Observed]:
    told = _Told()
    shown = "HTTP" if method == _OTHER_METHOD else method
    said: dict[str, Value | None] = {HTTP_METHOD: method, HTTP_ROUTE: route}
    started = clock.perf_counter()
    status = 500
    try:
        with start_span(
            shown if route is None else f"{shown} {route}",
            kind=SpanKind.SERVER,
            attributes=said,
            parent=parent,
        ) as span:
            raised = False
            try:
                yield told
            except Exception:
                raised = True
                raise
            finally:
                # An exception that leaves the app is a 500, whatever was sent before it.
                status = 500 if raised else told.status
                span.set({HTTP_STATUS: status, ORG: org()})
                if status >= 500 and not raised:
                    span.failed()
    finally:
        if meters is not None:
            said[HTTP_STATUS_CLASS] = f"{status // 100}xx"
            meters.count(HTTP_REQUESTS, said)
            meters.record(HTTP_DURATION, (clock.perf_counter() - started) * 1000, said)


def _acting_for() -> str | None:
    """The organization this work acts for, as the guard set it; None in open mode, on the
    command line, and for a principal of no organization."""
    try:
        return tenancy.current()
    except NoOrganization:
        return None


def deciding(
    agent_id: str, agent_version: str, *, shadow: bool, linked: bool
) -> AbstractContextManager[Observed]:
    """What observes one decision a store records (`core/decision.py`): its span and its two
    measurements. `agent_id` and `agent_version` are the loaded agent's, never a caller's words
    for one. Tell it what was decided (`decided`) before leaving it; a decision that raises is
    counted as `error`."""
    tracer, meters = _heard()
    if tracer is None and meters is None:
        return UNOBSERVED
    return _decision(meters, agent_id, agent_version, shadow, linked)


@contextmanager
def _decision(
    meters: _Instruments | None, agent: str, version: str, shadow: bool, linked: bool
) -> Iterator[Observed]:
    told = _Told()
    said: dict[str, Value | None] = {DECISION_SHADOW: shadow, DECISION_LINKED: linked}
    started = clock.perf_counter()
    try:
        with start_span(
            DECISION,
            attributes={**said, AGENT_ID: agent, AGENT_VERSION: version, ORG: _acting_for()},
        ) as span:
            try:
                yield told
            finally:
                span.set({DECISION_OUTCOME: told.outcome, DECISION_PRIORITY: told.priority})
    finally:
        if meters is not None:
            said[AGENT_ID] = meters.agent(agent)
            said[DECISION_OUTCOME] = told.outcome or ERROR
            said[DECISION_PRIORITY] = told.priority
            meters.count(DECISIONS, said)
            meters.record(DECISION_DURATION, (clock.perf_counter() - started) * 1000, said)


def provider_call(agent_id: str, slot: str, variant: str) -> AbstractContextManager[Observed]:
    """What observes one slot of a decision being asked (`core/decision.py`): its span and its
    count, by what the slot came to: `ok`, or the code its failure is recorded under."""
    tracer, meters = _heard()
    if tracer is None and meters is None:
        return UNOBSERVED
    return _slot(meters, agent_id, slot, variant)


@contextmanager
def _slot(meters: _Instruments | None, agent: str, slot: str, variant: str) -> Iterator[Observed]:
    outcome = "ok"
    try:
        with start_span(
            PROVIDER, attributes={AGENT_ID: agent, PROVIDER_SLOT: slot, PROVIDER_VARIANT: variant}
        ) as span:
            try:
                yield UNOBSERVED
            except ProviderError as error:
                outcome = error.code if error.code in FAILURE_CODES else ERROR
                raise
            except BaseException:
                outcome = ERROR
                raise
            finally:
                span.set({PROVIDER_OUTCOME: outcome})
    finally:
        if meters is not None:
            meters.count(
                PROVIDER_CALLS,
                {**_provider_names(meters, agent, slot, variant), PROVIDER_OUTCOME: outcome},
            )


def _provider_names(meters: _Instruments, agent: str, slot: str, variant: str) -> Attributes:
    named = meters.agent(agent)
    return {
        AGENT_ID: named,
        PROVIDER_SLOT: OTHER if named == OTHER else slot,
        PROVIDER_VARIANT: OTHER if named == OTHER else variant,
    }


def count_provider_draw(agent: str, slot: str, variant: str, outcome: str, attempts: int) -> None:
    """A serving draw and each of its HTTP attempts, after all helpers have joined."""
    meters = _heard()[1]
    if meters is not None:
        names = _provider_names(meters, agent, slot, variant)
        if outcome not in ("ok", "timeout", "inconclusive", "unsent", "refused", "cached"):
            outcome = ERROR
        meters.count(PROVIDER_DRAWS, {**names, PROVIDER_OUTCOME: outcome})
        for _ in range(attempts):
            meters.count(PROVIDER_ATTEMPTS, names)


def count_breaker(event: str) -> None:
    """An upstream can span several slots. Report the transition without an identity."""
    meters = _heard()[1]
    if meters is not None and event in ("open", "refused", "probe", "reopen", "close", "untracked"):
        meters.count(PROVIDER_BREAKER, {PROVIDER_EVENT: event})


def db_session(kind: str, exclusive: bool) -> AbstractContextManager[Observed] | None:
    """What observes one session on the database (`core/db.py`), or None when nobody listens:
    its count, by how it ended; for an exclusive one, which holds the chain's lock, a span from
    before it waits for the lock to after its commit; and a count of the wait that ran out,
    when one did."""
    tracer, meters = _heard()
    if tracer is None and meters is None:
        return None
    return _session(meters, kind, exclusive, traced=exclusive and tracer is not None)


@contextmanager
def _session(
    meters: _Instruments | None, kind: str, exclusive: bool, *, traced: bool
) -> Iterator[Observed]:
    said: dict[str, Value | None] = {DB_KIND: kind, DB_EXCLUSIVE: exclusive}
    outcome = "ok"
    waited: str | None = None  # the wait that ran out on a busy store
    try:
        with start_span(DB_SESSION, attributes=said) if traced else nullcontext(_UNHEARD) as span:
            try:
                yield UNOBSERVED
            except BaseException as error:
                if isinstance(error, OutOfTime):
                    outcome = "out_of_time"
                elif isinstance(error, StoreBusy):
                    outcome, waited = "busy", error.wait
                elif isinstance(error, WritesRefused):
                    outcome = "refused"
                else:
                    outcome = "rolled_back"
                raise
            finally:
                span.set({DB_OUTCOME: outcome})
    finally:
        if meters is not None:
            meters.count(DB_SESSIONS, {**said, DB_OUTCOME: outcome})
            if waited is not None:
                meters.count(STORE_BUSY, {STORE_WAIT: waited, DB_KIND: kind})


def lock_held(kind: str, held_ms: float) -> None:
    """An exclusive session of a `kind` database held the chain's lock `held_ms` (`core/db.py`
    `_lock_timed`): its histogram, where a deployment listens. Only a hold that is known: a
    session the lock refused held nothing, and one whose write's answer was cut held it for a
    time its client cannot tell."""
    meters = _heard()[1]
    if meters is not None:
        meters.record(DB_LOCK_HELD, held_ms, {DB_KIND: kind})


def count_rebuilt(kind: str) -> None:
    """A decision was rebuilt because its write found, under the chain's lock, a stop it was
    not decided under (`Decision._record`, ADR-0037), on a `kind` database."""
    meters = _heard()[1]
    if meters is not None:
        meters.count(DECISION_REBUILT, {DB_KIND: kind})


class _ReplayTally:
    """This process's decisions recorded since it started: those whose record keeps the omission
    `bounds` in place of a member, by cause, and those whose member is kept in a record a reader
    cannot hold whole (`envelope`): the operator's checks' `replay_members`. Counts only, no id;
    whether or not a listener is set. One process's: each instance of a deployment counts its
    own, from its own start."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._decisions = 0
        self._envelope = 0
        self._omitted: dict[str, int] = {}

    def count(self, cause: str | None) -> None:
        with self._lock:
            self._decisions += 1
            if cause == "envelope":
                self._envelope += 1
            elif cause is not None:
                self._omitted[cause] = self._omitted.get(cause, 0) + 1

    def view(self) -> dict[str, Any]:
        with self._lock:
            omitted = dict(sorted(self._omitted.items()))
            decisions, envelope = self._decisions, self._envelope
        share = round(sum(omitted.values()) / decisions, 6) if decisions else 0.0
        return {
            "decisions": decisions,
            "omitted": omitted,
            "omitted_share": share,
            "envelope": envelope,
        }


_REPLAY_TALLY = _ReplayTally()


def count_replay(cause: str | None) -> None:
    """A decision's record committed with its replay member (`cause` None), or with one of
    `REPLAY_CAUSES` (`_decisions._counted`): once a decision. A cause not in that list is a
    caller's own word, never said: it counts as `internal`."""
    if cause is not None and cause not in REPLAY_CAUSES:
        cause = "internal"
    _REPLAY_TALLY.count(cause)
    if cause is None:
        return
    meters = _heard()[1]
    if meters is not None:
        meters.count(REPLAY_UNAVAILABLE, {REPLAY_CAUSE: cause})


def replay_tally() -> dict[str, Any]:
    """Since this process started: `decisions` recorded, those `omitted` (by cause) and their
    share, and `envelope`, those whose member is kept in a record a reader cannot hold whole."""
    return _REPLAY_TALLY.view()


def count_bytes_over(kind: str) -> None:
    """A list of writes was sent under the chain's lock past its bound in bytes, on a `kind`
    database (`core/db.py` `_bytes_held`, ADR-0038): an invariant broken."""
    meters = _heard()[1]
    if meters is not None:
        meters.count(LOCK_BYTES_OVER, {DB_KIND: kind})


def count_wal_truncation(truncated: bool, attempt: str) -> None:
    """An attempt to fold a SQLite store's write-ahead log into its file and truncate it
    (`core/db.py` `truncate_wal`, `retry_wal`): whether it did, or a reader or a writer kept it,
    and what made it (one of `WAL_ATTEMPTS`)."""
    meters = _heard()[1]
    if meters is not None:
        outcome = "truncated" if truncated else "incomplete"
        meters.count(WAL_TRUNCATIONS, {WAL_OUTCOME: outcome, WAL_ATTEMPT: attempt})


def count_idempotency(state: str) -> None:
    """A request sent with an idempotency key, by what became of the key (ADR-0037): one of
    `server/idempotency.py`'s `OUTCOMES`. Never the key or its hash."""
    meters = _heard()[1]
    if meters is not None:
        meters.count(IDEMPOTENCY_REQUESTS, {IDEMPOTENCY_STATE: state})


def count_shed(reason: str) -> None:
    """Work that calls a model was refused for want of a slot (`server/capacity.py`): `reason`
    is why, `slots` or `org_share`."""
    meters = _heard()[1]
    if meters is not None:
        meters.count(DECIDE_SHED, {SHED_REASON: reason})


def turn_waited(at: str, seconds: float, *, forced: bool) -> None:
    """A decision waited for its turn (`core/turns.py`): `at` is where, `start`, `return` or
    `session`, and `forced` that the wait ran out. Never whose."""
    meters = _heard()[1]
    if meters is not None:
        where = {TURN_AT: at}
        meters.count(TURNS_WAITED, where)
        meters.record(TURNS_WAIT, seconds * 1000, where)
        if forced:
            meters.count(TURNS_FORCED, where)
