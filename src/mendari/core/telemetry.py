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
- `mendari.decision`, for each decision (`deciding`, from `core/decision.py`): the agent's id and
  version, the organization it acts for, whether it is a shadow decision and whether it follows
  others in a workflow run, and, once decided, its outcome and priority.
- `mendari.provider`, for each slot a decision asks (`provider_call`): the agent's id, the slot,
  the variant, and what the slot came to: `ok`, or the code its failure is recorded under.
- `mendari.db.session`, for each exclusive session, which holds the chain's lock
  (`db_session`, from `core/db.py`): the database's kind and how it ended (`DB_OUTCOMES`).

**Metrics** (`METRICS`): `mendari.http.requests` and `mendari.http.duration_ms` (method, route
template, status class); `mendari.decisions` (agent, outcome or `error`, priority, shadow,
workflow-linked) and `mendari.decision.duration_ms` (agent, outcome); `mendari.provider.calls`
(agent, slot, variant, outcome); `mendari.db.sessions`, every session, exclusive or not (kind,
exclusive, outcome); `mendari.store.busy`, each wait on the database that ran out (the wait,
the kind); and `mendari.decide.shed`, work that calls a model refused for want of a slot (why).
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
(`inject_trace_headers`: an agent's service, a model provider, a FHIR server, the alert
webhook), but only from a valid span context: with no SDK and no `traceparent` no header is
added; with no SDK and a valid one the caller's is passed on as it came; with an SDK the call
carries the span it was made in. A request that already runs inside a span (a host's own
instrumentation around the app) is that span's child, and its header is not read again.

**Limits.**

- A provider set after the process has begun to work is heard within `ASK_EVERY` (16)
  observations, not at the next one. One set before the first request, as an SDK's
  configuration does, is heard from the first.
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
- Calls outside a decision's path carry no trace context: a registry's client, the fetch of an
  identity provider's or a CDS client's keys, a recall watch.
- An agent's own service is another process: what it traces is its author's.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from contextlib import AbstractContextManager, contextmanager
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
from mendari.errors import FAILURE_CODES, NoOrganization, OutOfTime, StoreBusy, WritesRefused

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
STORE_WAIT: Final = "mendari.store.wait"
SHED_REASON: Final = "mendari.shed.reason"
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
        DB_KIND,
        DB_EXCLUSIVE,
        DB_OUTCOME,
        STORE_WAIT,
        SHED_REASON,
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
DB_SESSIONS: Final = "mendari.db.sessions"
STORE_BUSY: Final = "mendari.store.busy"
DECIDE_SHED: Final = "mendari.decide.shed"
_OF_A_REQUEST: Final = frozenset({HTTP_METHOD, HTTP_ROUTE, HTTP_STATUS_CLASS})
METRICS: Final = (
    Metric(HTTP_REQUESTS, "counter", "{request}", "Requests answered.", _OF_A_REQUEST),
    Metric(HTTP_DURATION, "histogram", "ms", "How long a request took.", _OF_A_REQUEST),
    Metric(
        DECISIONS,
        "counter",
        "{decision}",
        "Decisions made, by outcome; `error` for one that raised.",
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
)
# How a session ended: committed; refused as busy (a wait ran out); its work's own time ran out
# while it waited; refused because this process writes nothing to the store; or rolled back,
# because the work in it raised.
DB_OUTCOMES: Final = ("ok", "busy", "out_of_time", "refused", "rolled_back")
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
    """What a hook holds around the work it observes. This one is what every hook is handed
    when nobody listens: entered, told anything and left, it does nothing."""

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


class _Watched(Observed):
    """A hook with someone listening: a span around the work, where one is due, and the time
    it took."""

    __slots__ = ("_block", "_meters", "_span", "_started")

    def __init__(self, meters: _Instruments | None):
        self._meters = meters
        self._block: AbstractContextManager[Span] | None = None
        self._span: Span = _UNHEARD
        self._started = 0.0

    def _start(
        self,
        name: str,
        attributes: Attributes,
        *,
        kind: SpanKind = SpanKind.INTERNAL,
        parent: Context | None = None,
    ) -> None:
        self._started = clock.perf_counter()
        self._block = start_span(name, kind=kind, attributes=attributes, parent=parent)
        self._span = self._block.__enter__()

    def _end(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> float:
        """End the span, the exception that leaves it said as `start_span` says one; the
        milliseconds since it started."""
        if self._block is not None:
            self._block.__exit__(kind, error, traceback)
        return (clock.perf_counter() - self._started) * 1000


class _Request(_Watched):
    __slots__ = ("_method", "_org", "_parent", "_route", "_status")

    def __init__(
        self,
        meters: _Instruments | None,
        method: str,
        route: str | None,
        parent: Context | None,
        org: Callable[[], str | None],
    ):
        super().__init__(meters)
        self._method = http_method(method)
        self._route, self._parent, self._org = route, parent, org
        self._status = 500

    def __enter__(self) -> Self:
        shown = "HTTP" if self._method == _OTHER_METHOD else self._method
        self._start(
            shown if self._route is None else f"{shown} {self._route}",
            {HTTP_METHOD: self._method, HTTP_ROUTE: self._route},
            kind=SpanKind.SERVER,
            parent=self._parent,
        )
        return self

    def answered(self, status: int) -> None:
        self._status = status

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        # An exception that leaves the app is a 500, whatever was sent before it.
        status = 500 if isinstance(error, Exception) else self._status
        self._span.set({HTTP_STATUS: status, ORG: self._org()})
        if status >= 500 and error is None:
            self._span.failed()
        took = self._end(kind, error, traceback)
        if self._meters is not None:
            said = {
                HTTP_METHOD: self._method,
                HTTP_ROUTE: self._route,
                HTTP_STATUS_CLASS: f"{status // 100}xx",
            }
            self._meters.count(HTTP_REQUESTS, said)
            self._meters.record(HTTP_DURATION, took, said)


def server_request(
    method: str,
    route: str | None,
    *,
    traceparent: str | None,
    org: Callable[[], str | None],
) -> Observed:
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
    return _Request(meters, method, route, parent, org)


def _acting_for() -> str | None:
    """The organization this work acts for, as the guard set it; None in open mode, on the
    command line, and for a principal of no organization."""
    try:
        return tenancy.current()
    except NoOrganization:
        return None


class _Decision(_Watched):
    __slots__ = ("_agent", "_linked", "_outcome", "_priority", "_shadow", "_version")

    def __init__(
        self, meters: _Instruments | None, agent: str, version: str, shadow: bool, linked: bool
    ):
        super().__init__(meters)
        self._agent, self._version, self._shadow, self._linked = agent, version, shadow, linked
        self._outcome: str | None = None
        self._priority: str | None = None

    def __enter__(self) -> Self:
        self._start(
            DECISION,
            {
                AGENT_ID: self._agent,
                AGENT_VERSION: self._version,
                ORG: _acting_for(),
                DECISION_SHADOW: self._shadow,
                DECISION_LINKED: self._linked,
            },
        )
        return self

    def decided(self, outcome: str, priority: str) -> None:
        self._outcome, self._priority = outcome, priority

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._span.set({DECISION_OUTCOME: self._outcome, DECISION_PRIORITY: self._priority})
        took = self._end(kind, error, traceback)
        if self._meters is not None:
            said = {
                AGENT_ID: self._meters.agent(self._agent),
                DECISION_OUTCOME: self._outcome or ERROR,
                DECISION_PRIORITY: self._priority,
                DECISION_SHADOW: self._shadow,
                DECISION_LINKED: self._linked,
            }
            self._meters.count(DECISIONS, said)
            self._meters.record(DECISION_DURATION, took, said)


def deciding(agent_id: str, agent_version: str, *, shadow: bool, linked: bool) -> Observed:
    """What observes one decision (`core/decision.py`): its span and its two measurements.
    `agent_id` and `agent_version` are the loaded agent's, never a caller's words for one. Tell
    it what was decided (`decided`) before leaving it; a decision that raises is counted as
    `error`."""
    tracer, meters = _heard()
    if tracer is None and meters is None:
        return UNOBSERVED
    return _Decision(meters, agent_id, agent_version, shadow, linked)


class _ProviderCall(_Watched):
    __slots__ = ("_agent", "_slot", "_variant")

    def __init__(self, meters: _Instruments | None, agent: str, slot: str, variant: str):
        super().__init__(meters)
        self._agent, self._slot, self._variant = agent, slot, variant

    def __enter__(self) -> Self:
        said = {AGENT_ID: self._agent, PROVIDER_SLOT: self._slot, PROVIDER_VARIANT: self._variant}
        self._start(PROVIDER, said)
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        code = getattr(error, "code", None)
        outcome = "ok" if error is None else code if code in FAILURE_CODES else ERROR
        self._span.set({PROVIDER_OUTCOME: outcome})
        self._end(kind, error, traceback)
        if self._meters is not None:
            agent = self._meters.agent(self._agent)
            named = agent != OTHER  # an agent past the cap: its slots and variants with it
            self._meters.count(
                PROVIDER_CALLS,
                {
                    AGENT_ID: agent,
                    PROVIDER_SLOT: self._slot if named else OTHER,
                    PROVIDER_VARIANT: self._variant if named else OTHER,
                    PROVIDER_OUTCOME: outcome,
                },
            )


def provider_call(agent_id: str, slot: str, variant: str) -> Observed:
    """What observes one slot of a decision being asked (`core/decision.py`): its span and its
    count, by what the slot came to: `ok`, or the code its failure is recorded under."""
    tracer, meters = _heard()
    if tracer is None and meters is None:
        return UNOBSERVED
    return _ProviderCall(meters, agent_id, slot, variant)


class _Session(_Watched):
    __slots__ = ("_exclusive", "_kind", "_traced")

    def __init__(self, meters: _Instruments | None, kind: str, exclusive: bool, traced: bool):
        super().__init__(meters)
        self._kind, self._exclusive, self._traced = kind, exclusive, traced

    def __enter__(self) -> Self:
        if self._traced:
            self._start(DB_SESSION, {DB_KIND: self._kind, DB_EXCLUSIVE: self._exclusive})
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if error is None:
            outcome = "ok"
        elif isinstance(error, OutOfTime):
            outcome = "out_of_time"
        elif isinstance(error, StoreBusy):
            outcome = "busy"
        elif isinstance(error, WritesRefused):
            outcome = "refused"
        else:
            outcome = "rolled_back"
        self._span.set({DB_OUTCOME: outcome})
        self._end(kind, error, traceback)
        if self._meters is not None:
            self._meters.count(
                DB_SESSIONS,
                {DB_KIND: self._kind, DB_EXCLUSIVE: self._exclusive, DB_OUTCOME: outcome},
            )
            if isinstance(error, StoreBusy) and outcome == "busy":
                self._meters.count(STORE_BUSY, {STORE_WAIT: error.wait, DB_KIND: self._kind})


def db_session(kind: str, exclusive: bool) -> Observed | None:
    """What observes one session on the database (`core/db.py`), or None when nobody listens:
    its count, by how it ended; for an exclusive one, which holds the chain's lock, a span from
    before it waits for the lock to after its commit; and a count of the wait that ran out,
    when one did."""
    tracer, meters = _heard()
    if tracer is None and meters is None:
        return None
    return _Session(meters, kind, exclusive, traced=exclusive and tracer is not None)


def count_shed(reason: str) -> None:
    """Work that calls a model was refused for want of a slot (`server/capacity.py`): `reason`
    is why, `slots` or `org_share`."""
    meters = _heard()[1]
    if meters is not None:
        meters.count(DECIDE_SHED, {SHED_REASON: reason})
