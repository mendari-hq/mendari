# SPDX-License-Identifier: Apache-2.0
"""An error repeats no value it was sent, and neither does a span, a measurement or a log line
(ADR-0031, sections 3 and 6).

The contract test (`tests/test_openapi_contract.py`) asks every documented operation of a
deployment that holds something, as a caller who may, with its marker in each place a caller's
value can go: every property of a body in turn, an item of every array, a key of every map,
every query parameter. It holds every error's body to repeating none of them.

Here the same test runs whole under a listener (`tests/support/otel_capture.py`), in the two
deployments it marks: what it holds of an error's body, this holds of every span, every
measurement and every log line the same requests made. The canary's own tests, with the
canary in what an agent writes, in a header, a path and an exception's message, are
`tests/test_telemetry_canary.py`; this is a file of its own so that the two run side by side.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from opentelemetry.trace import SpanKind

from mendari.core import telemetry
from tests import test_openapi_contract as contract
from tests.support.otel_capture import Capture
from tests.test_telemetry_canary import found, logged


@pytest.mark.parametrize("mode", contract.MARKED)
def test_the_contract_tests_marker_is_in_no_span_measurement_or_log_line(
    mode: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)  # every logger's every line, as a host could show them
    heard = Capture()
    with telemetry.override(
        tracer_provider=heard.tracer_provider, meter_provider=heard.meter_provider
    ):
        contract.test_every_documented_operation(tmp_path, monkeypatch, mode)
    requests = heard.of(SpanKind.SERVER)
    assert len(requests) > 2 * contract.OPERATIONS[mode]  # each asked more ways than one
    assert heard.named("mendari.decision") and heard.named("mendari.db.session")
    assert heard.problems(telemetry.SPAN_ATTRIBUTES, telemetry.METRIC_ATTRIBUTES) == []
    assert not found(heard.text(), contract.MARKER)
    holding = [
        line[:300] for line in logged(capsys, caplog).splitlines() if found(line, contract.MARKER)
    ]
    assert not holding, "the contract test's marker is in:\n" + "\n".join(holding[:5])
