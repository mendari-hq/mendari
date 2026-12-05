# SPDX-License-Identifier: Apache-2.0
"""What a listening OpenTelemetry SDK would be handed, kept in lists (ADR-0031, section 6).

Mendari depends on `opentelemetry-api` alone: a deployment that wants traces and metrics brings
its own SDK. So the tests bring their own listener: a tracer provider and a meter provider made
of the API's own base classes, which record every span, every attribute, every event, every
status and every measurement they are given, in this process, and export nothing.

**It records what an SDK would.** A span started as the current one goes through
`opentelemetry.trace.use_span`, the API's own block, so the hook an exception passes on its way
out of a span is the real one: told to, it calls `record_exception` (kept here as an SDK keeps
it: an `exception` event with the type, the message and the stack) and sets the status with the
message. So a span that let an exception's words out is caught with them in hand.

**What is searched** (`Capture.text`). Everything a span, a measurement or a log record holds
that is text or is made into text when exported: a span's name, its attributes' names and
values, its events and theirs, its links', its status's description, its trace state, and the
name of what made it; an instrument's name, unit and description, and every attribute of every
measurement; a log record's body, its attributes, its event's name, and its exception's type,
message and stack.

**Log records** too (`Capture.logger_provider`, the API's `_logs`): Mendari emits none through
OpenTelemetry, and FastAPI's own instrumentation would, an unhandled exception's message with
them. The listener is there to show that none arrives.

Nothing here is a dependency of the product, and nothing reaches a network.
"""

from __future__ import annotations

import importlib
import importlib.util
import random
import threading
import traceback
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from opentelemetry import metrics, trace
from opentelemetry.context import Context
from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags

# The API's logs: `opentelemetry.logs` from 1.46, which warns of the name it had before,
# `opentelemetry._logs`, the only one the release this project locks has.
_logs: Any = importlib.import_module(
    "opentelemetry.logs"
    if importlib.util.find_spec("opentelemetry.logs")
    else "opentelemetry._logs"
)


@dataclass
class Event:
    name: str
    attributes: dict[str, Any]


@dataclass
class SpanRecord:
    """One span, as it was given: nothing dropped, nothing shortened."""

    name: str
    kind: SpanKind
    scope: str  # the name of what made it (an instrumentation scope's)
    context: SpanContext
    parent: SpanContext | None
    attributes: dict[str, Any] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)
    links: list[tuple[SpanContext, dict[str, Any]]] = field(default_factory=list)
    status: StatusCode = StatusCode.UNSET
    description: str | None = None
    ended: bool = False

    @property
    def trace_id(self) -> int:
        return self.context.trace_id

    @property
    def parent_id(self) -> int | None:
        return None if self.parent is None else self.parent.span_id


@dataclass
class Measurement:
    name: str
    value: float
    attributes: dict[str, Any]


@dataclass
class Instrument:
    name: str
    kind: str  # "counter", "histogram" or "up_down_counter"
    unit: str
    description: str
    scope: str


@dataclass
class LogRecord:
    scope: str
    body: Any
    attributes: dict[str, Any]
    event_name: str | None
    exception: str  # its type, its message and its stack, as an SDK exports one


class _Span(trace.Span):
    """A span that keeps all it is told, as an SDK's does until it exports it."""

    def __init__(self, record: SpanRecord):
        self.record = record

    def end(self, end_time: int | None = None) -> None:
        self.record.ended = True

    def get_span_context(self) -> SpanContext:
        return self.record.context

    def set_attributes(self, attributes: Mapping[str, Any]) -> None:
        self.record.attributes.update(attributes)

    def set_attribute(self, key: str, value: Any) -> None:
        self.record.attributes[key] = value

    def add_event(
        self, name: str, attributes: Mapping[str, Any] | None = None, timestamp: int | None = None
    ) -> None:
        self.record.events.append(Event(name, dict(attributes or {})))

    def add_link(self, context: SpanContext, attributes: Mapping[str, Any] | None = None) -> None:
        self.record.links.append((context, dict(attributes or {})))

    def update_name(self, name: str) -> None:
        self.record.name = name

    def is_recording(self) -> bool:
        return not self.record.ended

    def set_status(self, status: Status | StatusCode, description: str | None = None) -> None:
        if isinstance(status, Status):
            self.record.status, self.record.description = status.status_code, status.description
        else:
            self.record.status, self.record.description = status, description

    def record_exception(
        self,
        exception: BaseException,
        attributes: Mapping[str, Any] | None = None,
        timestamp: int | None = None,
        escaped: bool = False,
    ) -> None:
        """As the SDK records one: an `exception` event with its type, its message and its
        stack."""
        stack = "".join(traceback.format_exception(exception))
        said = {
            "exception.type": type(exception).__qualname__,
            "exception.message": str(exception),
            "exception.stacktrace": stack,
            "exception.escaped": str(escaped),
        }
        self.add_event("exception", {**said, **dict(attributes or {})})


class _Tracer(trace.Tracer):
    def __init__(self, capture: Capture, scope: str):
        self.capture, self.scope = capture, scope

    def start_span(
        self,
        name: str,
        context: Context | None = None,
        kind: SpanKind = SpanKind.INTERNAL,
        attributes: Mapping[str, Any] | None = None,
        links: Sequence[trace.Link] | None = None,
        start_time: int | None = None,
        record_exception: bool = True,
        set_status_on_exception: bool = True,
    ) -> trace.Span:
        parent = trace.get_current_span(context).get_span_context()
        valid = parent.is_valid
        own = SpanContext(
            trace_id=parent.trace_id if valid else random.getrandbits(128) or 1,
            span_id=random.getrandbits(64) or 1,
            is_remote=False,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
            trace_state=parent.trace_state if valid else None,
        )
        record = SpanRecord(
            name, kind, self.scope, own, parent if valid else None, dict(attributes or {})
        )
        record.links = [(link.context, dict(link.attributes or {})) for link in links or ()]
        self.capture._started(record)
        return _Span(record)

    @contextmanager
    def start_as_current_span(  # type: ignore[override]
        self,
        name: str,
        context: Context | None = None,
        kind: SpanKind = SpanKind.INTERNAL,
        attributes: Mapping[str, Any] | None = None,
        links: Sequence[trace.Link] | None = None,
        start_time: int | None = None,
        record_exception: bool = True,
        set_status_on_exception: bool = True,
        end_on_exit: bool = True,
    ) -> Iterator[trace.Span]:
        span = self.start_span(
            name,
            context=context,
            kind=kind,
            attributes=attributes,
            links=links,
            start_time=start_time,
            record_exception=record_exception,
            set_status_on_exception=set_status_on_exception,
        )
        # The API's own block: its exception hook is the one an SDK's span meets.
        with trace.use_span(
            span,
            end_on_exit=end_on_exit,
            record_exception=record_exception,
            set_status_on_exception=set_status_on_exception,
        ) as active:
            yield active


class _TracerProvider(trace.TracerProvider):
    def __init__(self, capture: Capture):
        self.capture = capture

    def get_tracer(
        self,
        instrumenting_module_name: str,
        instrumenting_library_version: str | None = None,
        schema_url: str | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> trace.Tracer:
        self.capture.scopes.append((instrumenting_module_name, instrumenting_library_version))
        return _Tracer(self.capture, instrumenting_module_name)


class _Counter(metrics.Counter):
    def __init__(self, capture: Capture, name: str, unit: str = "", description: str = ""):
        self.capture, self.name = capture, name

    def add(
        self,
        amount: float,
        attributes: Mapping[str, Any] | None = None,
        context: Context | None = None,
    ) -> None:
        self.capture._measured(Measurement(self.name, amount, dict(attributes or {})))


class _UpDownCounter(metrics.UpDownCounter):
    def __init__(self, capture: Capture, name: str, unit: str = "", description: str = ""):
        self.capture, self.name = capture, name

    def add(
        self,
        amount: float,
        attributes: Mapping[str, Any] | None = None,
        context: Context | None = None,
    ) -> None:
        self.capture._measured(Measurement(self.name, amount, dict(attributes or {})))


class _Histogram(metrics.Histogram):
    def __init__(
        self,
        capture: Capture,
        name: str,
        unit: str = "",
        description: str = "",
        explicit_bucket_boundaries_advisory: Sequence[float] | None = None,
    ):
        self.capture, self.name = capture, name

    def record(
        self,
        amount: float,
        attributes: Mapping[str, Any] | None = None,
        context: Context | None = None,
    ) -> None:
        self.capture._measured(Measurement(self.name, amount, dict(attributes or {})))


class _Meter(metrics.Meter):
    """Counters and histograms, the instruments Mendari makes, and the up-down counter
    FastAPI's own instrumentation makes (the control, `tests/test_telemetry_canary.py`). An
    observable kind is refused: one is added here with the test that reads it."""

    def __init__(self, capture: Capture, name: str, version: str | None):
        super().__init__(name, version=version)
        self.capture = capture

    def _made(self, kind: str, name: str, unit: str, description: str) -> None:
        self.capture.instruments.append(Instrument(name, kind, unit, description, self.name))

    def create_counter(self, name: str, unit: str = "", description: str = "") -> metrics.Counter:
        self._made("counter", name, unit, description)
        return _Counter(self.capture, name)

    def create_histogram(
        self,
        name: str,
        unit: str = "",
        description: str = "",
        *,
        explicit_bucket_boundaries_advisory: Sequence[float] | None = None,
    ) -> metrics.Histogram:
        self._made("histogram", name, unit, description)
        return _Histogram(self.capture, name)

    def create_up_down_counter(
        self, name: str, unit: str = "", description: str = ""
    ) -> metrics.UpDownCounter:
        self._made("up_down_counter", name, unit, description)
        return _UpDownCounter(self.capture, name)

    def create_observable_counter(self, name: str, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError(f"an observable counter ({name}): this recorder keeps none")

    def create_observable_gauge(self, name: str, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError(f"an observable gauge ({name}): this recorder keeps none")

    def create_observable_up_down_counter(self, name: str, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError(f"an observable up-down counter ({name}): none is kept")


class _MeterProvider(metrics.MeterProvider):
    def __init__(self, capture: Capture):
        self.capture = capture

    def get_meter(
        self,
        name: str,
        version: str | None = None,
        schema_url: str | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> metrics.Meter:
        self.capture.scopes.append((name, version))
        return _Meter(self.capture, name, version)


class _Logger(_logs.Logger):
    def __init__(self, capture: Capture, name: str):
        super().__init__(name)
        self.capture, self.scope = capture, name

    def emit(
        self,
        record: Any = None,
        *,
        body: Any = None,
        attributes: Mapping[str, Any] | None = None,
        event_name: str | None = None,
        exception: BaseException | None = None,
        **_: Any,
    ) -> None:
        if record is not None:
            body, attributes = record.body, record.attributes
            event_name = record.event_name
        raised = "" if exception is None else "".join(traceback.format_exception(exception))
        kept = LogRecord(self.scope, body, dict(attributes or {}), event_name, raised)
        with self.capture._guard:
            self.capture.logs.append(kept)

    def enabled(self, **_: Any) -> bool:
        return True


class _LoggerProvider(_logs.LoggerProvider):
    def __init__(self, capture: Capture):
        self.capture = capture

    def get_logger(
        self,
        name: str,
        version: str | None = None,
        schema_url: str | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> Any:
        self.capture.scopes.append((name, version))
        return _Logger(self.capture, name)


class Capture:
    """One listener: its providers, and all they were given, in the order given. Spans are
    kept from the moment they start, so one that never ended is seen too (`SpanRecord.ended`)."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self.spans: list[SpanRecord] = []
        self.measurements: list[Measurement] = []
        self.instruments: list[Instrument] = []
        self.logs: list[LogRecord] = []
        # Each tracer, meter and logger asked for: its name and version.
        self.scopes: list[tuple[str, str | None]] = []
        self.tracer_provider: trace.TracerProvider = _TracerProvider(self)
        self.meter_provider: metrics.MeterProvider = _MeterProvider(self)
        self.logger_provider: Any = _LoggerProvider(self)

    def listen_to_the_process(self) -> None:
        """Set these providers as the process's own, as a deployment's SDK does: once in a
        process's life, so in a process started for it."""
        trace.set_tracer_provider(self.tracer_provider)
        metrics.set_meter_provider(self.meter_provider)
        _logs.set_logger_provider(self.logger_provider)

    def _started(self, record: SpanRecord) -> None:
        with self._guard:
            self.spans.append(record)

    def _measured(self, measurement: Measurement) -> None:
        with self._guard:
            self.measurements.append(measurement)

    # -- reading it ----------------------------------------------------------------------------

    def named(self, name: str) -> list[SpanRecord]:
        """The spans of one name, in the order they started."""
        with self._guard:
            return [span for span in self.spans if span.name == name]

    def of(self, kind: SpanKind) -> list[SpanRecord]:
        with self._guard:
            return [span for span in self.spans if span.kind is kind]

    def measured(self, name: str) -> list[Measurement]:
        """What one instrument was given, in order."""
        with self._guard:
            return [one for one in self.measurements if one.name == name]

    def total(self, name: str, **attributes: Any) -> float:
        """The sum of what one instrument was given under attributes that hold these."""
        return sum(
            one.value
            for one in self.measured(name)
            if all(one.attributes.get(key) == value for key, value in attributes.items())
        )

    def clear(self) -> None:
        with self._guard:
            self.spans.clear()
            self.measurements.clear()
            self.logs.clear()

    def problems(
        self, span_attributes: frozenset[str], metric_attributes: frozenset[str]
    ) -> list[str]:
        """What was recorded that Mendari's telemetry never is, whatever its values: a name
        off the allow-lists, a value that is no short printable text, number or truth value, an
        event, a link, a status that says more than a type's name, a trace state, a log record,
        or a signal made by anything but Mendari."""
        with self._guard:
            spans, measurements = list(self.spans), list(self.measurements)
            instruments, logs = list(self.instruments), list(self.logs)
        wrong = [f"a log record: {log.scope} {log.event_name}" for log in logs]
        for span in spans:
            where = f"span {span.name!r}"
            wrong += [f"{where}: {said}" for said in _unfit(span.attributes, span_attributes)]
            wrong += [f"{where}: an event, {event.name!r}" for event in span.events]
            wrong += [f"{where}: a link" for _ in span.links]
            if span.description is not None and not span.description.isidentifier():
                wrong.append(f"{where}: its status says {span.description!r}")
            if span.context.trace_state:
                wrong.append(f"{where}: a trace state")
            if span.scope != "mendari":
                wrong.append(f"{where}: made by {span.scope!r}")
            if not span.ended:
                wrong.append(f"{where}: never ended")
        for measurement in measurements:
            where = f"measurement {measurement.name!r}"
            wrong += [
                f"{where}: {said}" for said in _unfit(measurement.attributes, metric_attributes)
            ]
        wrong += [
            f"instrument {made.name!r}: made by {made.scope!r}"
            for made in instruments
            if made.scope != "mendari"
        ]
        return wrong

    def text(self) -> str:
        """Everything recorded that is text, or is made into text when exported, on lines of
        its own: what a canary is searched for in."""
        with self._guard:
            spans, measurements = list(self.spans), list(self.measurements)
            instruments, scopes, logs = list(self.instruments), list(self.scopes), list(self.logs)
        lines: list[str] = []
        for log in logs:
            lines += [log.scope, repr(log.body), log.event_name or "", log.exception]
            lines += _said(log.attributes)
        for span in spans:
            lines += [span.name, span.scope, span.description or "", span.kind.name]
            lines += _said(span.attributes)
            lines.append(span.context.trace_state.to_header())
            for event in span.events:
                lines += [event.name, *_said(event.attributes)]
            for linked, attributes in span.links:
                lines += [linked.trace_state.to_header(), *_said(attributes)]
        for made in instruments:
            lines += [made.name, made.kind, made.unit, made.description, made.scope]
        for measurement in measurements:
            lines += [measurement.name, *_said(measurement.attributes)]
        for name, version in scopes:
            lines += [name, version or ""]
        return "\n".join(lines)


def _said(attributes: Mapping[str, Any]) -> list[str]:
    return [f"{name}={value!r}" for name, value in attributes.items()]


def _unfit(attributes: Mapping[str, Any], allowed: frozenset[str]) -> list[str]:
    """Each attribute that is not one Mendari may set: by its name, or by its value."""
    wrong = []
    for name, value in attributes.items():
        if name not in allowed:
            wrong.append(f"{name} is not on the allow-list")
        elif isinstance(value, str):
            if len(value) > 200 or not value.isprintable():
                wrong.append(f"{name} is not a short printable text")
        elif not isinstance(value, bool | int):
            wrong.append(f"{name} is a {type(value).__name__}")
    return wrong
