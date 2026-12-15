# SPDX-License-Identifier: Apache-2.0
"""Condition 2 of group commit's trigger (ADR-0033, section 5), from access lines alone."""

from __future__ import annotations

import io
import json
from fractions import Fraction
from functools import reduce
from operator import add
from pathlib import Path
from typing import Any

import pytest
from scripts import lock_trigger

from mendari.server import security_log

C = Fraction(2)
ACTOR, ORG, ADDRESS = "user:5f3a9c", "synthetic-org", "192.0.2.77"


def line(
    ts: str = "2026-01-05T12:00:00.500Z",
    wait: float = 0.1,
    held: float = 1.0,
    latency: int | None = 20,
    **fields: Any,
) -> str:
    made = {
        "ts": ts,
        "request_id": "9d1c",
        "event": "request",
        "method": "POST",
        "route": "/api/decisions",
        "status": 200,
        "outcome": "ok",
        "actor": ACTOR,
        "org": ORG,
        "ip": ADDRESS,
        "latency_ms": latency,
        "lock_wait_ms": wait,
        "lock_held_ms": held,
        **fields,
    }
    return json.dumps({k: v for k, v in made.items() if v is not None})


def judged(*lines: str, c: Fraction = C, spread: bool = False) -> dict[str, Any]:
    return lock_trigger.report(lock_trigger.read(lines, c, spread=spread), c, spread=spread)


def test_a_quiet_second_does_not_fire() -> None:
    made = judged(line())
    assert made["condition_2"] == "not_fired"
    assert made["seconds_observed"] == 1 and made["seconds_over_half"] == 0
    assert made["peak_share"] == made["p99_share"] == 0.003
    assert made["peak_second"] == "2026-01-05T12:00:00Z"
    assert (made["median_wait_ms"], made["median_hold_ms"]) == (0.1, 1.0)


@pytest.mark.parametrize(
    ("last", "condition"),
    [(0.999, "not_fired"), (1.0, "not_fired"), (1.001, "fired")],
    ids=["just under half", "exactly half", "just over half"],
)
def test_only_more_than_half_of_a_second_with_c_fires(last: float, condition: str) -> None:
    # 99 holds of 3 ms and 2 ms of COMMIT, then one that ends the second's sum at the bound.
    lines = [line(held=3.0)] * 99 + [line(held=last + 2)]
    assert judged(*lines)["condition_2"] == condition
    assert judged(*lines, c=Fraction(0))["condition_2"] == "not_fired"


def test_figures_that_floats_cannot_add_still_make_exactly_half() -> None:
    lines = [line(held=0.1)] * 5000
    assert reduce(add, [0.1] * 5000) != 500
    made = judged(*lines, c=Fraction(0))
    assert made["peak_share"] == 0.5 and made["condition_2"] == "not_fired"


def test_a_wait_above_the_hold_at_the_median_fires_at_a_low_share() -> None:
    lines = [line(wait=w, held=1.0) for w in (0.1, 1.1, 1.2)]
    made = judged(*lines)
    assert made["condition_2"] == "fired" and made["seconds_over_half"] == 0
    assert made["reason"] == "the wait exceeds the hold at the median"
    assert (made["median_wait_ms"], made["median_hold_ms"]) == (1.1, 1.0)
    assert judged(*(line(wait=w, held=1.0) for w in (0.1, 1.0, 1.2)))["condition_2"] == "not_fired"


def test_two_instances_are_summed_into_one_second(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = []
    for name, start in (("a", 0), ("b", 5)):
        path = tmp_path / f"{name}.jsonl"
        made = [line(ts=f"2026-01-05T12:00:0{n}.{start}00Z", held=298.0) for n in range(3)]
        path.write_text("\n".join(made) + "\n")
        files.append(str(path))
    assert lock_trigger.main(["--commit-ms", "2", "--json", files[0]]) == 0
    assert json.loads(capsys.readouterr().out)["peak_share"] == 0.3
    assert lock_trigger.main(["--commit-ms", "2", "--json", *files]) == 0
    both = json.loads(capsys.readouterr().out)
    assert both["peak_share"] == 0.6 and both["seconds_over_half"] == both["seconds_observed"] == 3
    assert both["condition_2"] == "fired"
    with pytest.raises(SystemExit):
        lock_trigger.main(["--commit-ms", "2", files[0], files[0]])


def test_a_refused_session_adds_no_hold_no_commit_and_no_median() -> None:
    made = judged(line(), *[line(wait=5000.0, held=0.0, status=503)] * 9)
    assert made["peak_share"] == 0.003 and made["condition_2"] == "not_fired"
    assert made["median_wait_ms"] == 0.1
    assert made["lines"]["refused_or_unknown_hold"] == 9
    only = judged(line(wait=5000.0, held=0.0, status=503))
    assert only["peak_share"] == 0 and only["seconds_observed"] == 1
    assert only["median_wait_ms"] is only["median_hold_ms"] is None


def test_other_and_malformed_lines_are_ignored_and_counted() -> None:
    other = json.dumps({"ts": "2026-01-05T12:00:00.500Z", "event": "store.busy", "count": 9})
    without = line().replace('"lock_wait_ms": 0.1, "lock_held_ms": 1.0', '"count": 1')
    bad = [
        "not json",
        "[1]",
        '{"event": "request"',
        line(ts="yesterday"),
        line(ts="2026-01-05T12:00:00.500"),  # no offset: which second is unknown
        line(held=-1.0),
        line(held=float("nan")),
        line(wait="0.1"),  # type: ignore[arg-type]
        line(held=True),
        line(lock_wait_ms=None),
        line(held=1e300),
        line().replace('"lock_held_ms": 1.0', '"lock_held_ms": 1e-999999999'),
    ]
    made = judged(line(), other, without, "", "  \n", *bad)
    assert made["lines"] == {
        "read": 3 + len(bad),
        "with_lock_times": 1,
        "refused_or_unknown_hold": 0,
        "requests_without_the_lock": 1,
        "other_events": 1,
        "malformed": len(bad),
    }
    assert made["peak_share"] == 0.003


def test_a_hold_counts_at_its_requests_end_unless_spread_over_its_latency() -> None:
    long = line(ts="2026-01-05T12:00:03.000Z", held=1998.0, latency=2500)
    whole = judged(long)
    assert (whole["seconds_observed"], whole["peak_share"]) == (1, 2.0)
    assert whole["attribution"] == "each request's end"
    spread = judged(long, spread=True)
    # 0.5 s of the first second, then two whole ones; none of the one it ended at the start of.
    assert spread["seconds_observed"] == 3 and spread["peak_share"] == 0.8
    assert spread["peak_second"] == "2026-01-05T12:00:01Z"
    assert spread["seconds_over_half"] == 2
    unknown = line(ts="2026-01-05T12:00:03.000Z", held=1998.0, latency=None)
    assert judged(unknown, spread=True)["peak_share"] == 2.0


def test_the_99th_percentile_is_of_the_observed_seconds_by_nearest_rank() -> None:
    quiet = [line(ts=f"2026-01-05T12:{n // 60:02}:{n % 60:02}.000Z") for n in range(99)]
    made = judged(*quiet, line(ts="2026-01-06T00:00:00Z", held=898.0))
    assert made["seconds_observed"] == 100
    assert (made["peak_share"], made["p99_share"]) == (0.9, 0.003)


@pytest.mark.parametrize("form", [[], ["--json"]])
def test_the_output_names_nobody_and_says_what_it_did_not_judge(
    form: list[str], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(line() + "\n" + line(ts=ACTOR) + "\n"))
    assert lock_trigger.main(["--commit-ms", "1.8", *form]) == 0
    out, err = capsys.readouterr()
    assert not err and "not_fired" in out and "1.8" in out
    assert "Conditions 3" in out and "not evaluated" in out
    for value in (ACTOR, ORG, ADDRESS, "9d1c", "/api/decisions"):
        assert value not in out


def test_c_has_no_default_and_no_evidence_is_never_not_fired(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "empty.jsonl"
    path.write_text('{"event": "request"}\n')
    for options in ([], ["--commit-ms", "-1"], ["--commit-ms", "nan"], ["--commit-ms", "fast"]):
        with pytest.raises(SystemExit) as refused:
            lock_trigger.main([*options, str(path)])
        assert refused.value.code == 2
    capsys.readouterr()
    for name in (path, tmp_path / "absent.jsonl"):
        assert lock_trigger.main(["--commit-ms", "0", str(name)]) == 2
        out, err = capsys.readouterr()
        assert not out and err.startswith("lock_trigger: ")


def test_it_reads_a_line_as_the_engine_writes_it(capsys: pytest.CaptureFixture[str]) -> None:
    import logging

    made: list[str] = []

    class Kept(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            made.append(security_log._JsonLines().format(record))

    handler = Kept()
    security_log.logger.addHandler(handler)
    try:
        security_log.event("request", status=200, latency_ms=9, lock_wait_ms=0.25, lock_held_ms=1.5)
        security_log.event("request", status=200, latency_ms=9)
    finally:
        security_log.logger.removeHandler(handler)
    found = judged(*made)
    assert found["lines"]["with_lock_times"] == found["lines"]["requests_without_the_lock"] == 1
    assert found["median_hold_ms"] == 1.5
