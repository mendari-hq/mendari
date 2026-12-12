# SPDX-License-Identifier: Apache-2.0
"""Attribution is a within-block comparison, independent of passing the 1.20x target."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.support.e3_latency import A, B


def run(
    arm: str, *, k: int = 100, u: int = 100, p99: float = 110, wait: float = 10
) -> dict[str, Any]:
    limits = {"total": 32, "per_org": 16, "mixed": True, "held": 0, "effective_share": 16}
    classes = {"keyed": {"successes": k}, "unkeyed": {"successes": u}}
    a = {"seconds": 15.0, "by_key": classes, "offered_per_s": 240.0}
    b = {
        "seconds": 15.0,
        "offered_per_s": 21.0,
        "scored_p99_ms": p99,
        "sent": 315,
        "timing": {"count": 315, "combined_wait_ms": {"p99": wait}},
    }
    d: dict[str, Any] = {
        "routing": arm,
        "mirrored": True,
        "observed": True,
        "wire": False,
        "scored": True,
        "limits_by_worker": [limits, limits],
        "stop_confirmed": True,
        "priming": {"successes": 4, "recorded": 4, "limits_by_worker": [limits, limits]},
        "phases": {"beside": {A: a, B: b}},
        "isolation": {
            "zero_refusals": True,
            "p99_held": False,
            "first_held": True,
            "stopped_held": True,
            "factor": 1.2,
        },
        "schedule": {
            org: {
                "planned": 1000,
                "confirmed": 1000,
                "duplicates": 0,
                "unexpected": 0,
                "clients": {"0": {}},
            }
            for org in (A, B, "strangers")
        },
        "failures": ["beside B p99 must be within 1.20 times B alone"],
    }
    return {
        "commit": "unit",
        "baseline": "same",
        "parts": {
            "orgs": {
                "diagnostics": d,
                "shape": "two",
                "delay_ms": 1,
                "target": "pooler",
                "capacity": 210.0,
                "connections": {"budget": {"total": 22}},
                "verified": True,
                "unrecorded": 0,
                "failures": ["diagnostics: " + f for f in d["failures"]],
            }
        },
    }


def test_both_classes_must_match_the_reference_independently_at_the_exact_edge() -> None:
    from tests.support.e3_latency_pair import compare

    same = run("same-skew")
    matched = compare(same, run("skewed", k=95, u=105, p99=100, wait=9))
    assert matched["matched"] and matched["both_lower"] is True
    assert matched["a"]["keyed"]["change_pct"] == -5
    assert matched["a"]["unkeyed"]["change_pct"] == 5
    assert matched["b"]["skewed"]["p99_ms"] == 100
    assert matched["b"]["skewed"]["combined_wait_p99_ms"] == 9
    assert matched["b"]["skewed"]["p99_held"] is False
    # Same total, both expensive and cheap classes out of bounds.
    for k, u in [(94, 106), (106, 94), (94, 100), (100, 106), (0, 0)]:
        mismatch = compare(same, run("skewed", k=k, u=u, p99=80, wait=2))
        assert not mismatch["matched"] and mismatch["both_lower"] is None
        assert mismatch["withheld"]
    zero = compare(run("same-skew", k=0), run("skewed", k=0))
    assert not zero["matched"] and zero["a"]["keyed"]["change_pct"] is None


def test_pair_does_not_compare_rounded_rates_or_infer_a_win_from_one_metric() -> None:
    from tests.support.e3_latency_pair import compare

    for p99, wait in [(111, 6), (90, 10), (110, 9)]:
        pair = compare(run("same-skew"), run("skewed", p99=p99, wait=wait))
        assert pair["matched"] and pair["both_lower"] is False
    pair = compare(run("same-skew", k=999), run("skewed", k=949))
    assert not pair["matched"]  # 50/999 rounds to 5.0% at one decimal


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("mirrored", False),
        ("stop_confirmed", False),
        ("observed", False),
        ("wire", True),
        ("routing", "balanced"),
        ("limits_by_worker", []),
        ("failures", ["org-b harness: late"]),
    ],
)
def test_withhold_attribution_for_invalid_or_differently_instrumented_arms(
    field: str,
    value: Any,
) -> None:
    from tests.support.e3_latency_pair import compare

    other = run("skewed", p99=99, wait=9)
    other["parts"]["orgs"]["diagnostics"][field] = value
    pair = compare(run("same-skew"), other)
    assert pair["both_lower"] is None and pair["withheld"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("target", "direct"),
        ("shape", "two-5ms"),
        ("capacity", 211),
        ("verified", False),
        ("unrecorded", 1),
        ("failures", ["ordinary failure"]),
    ],
)
def test_never_mix_shapes_paths_or_broken_ordinary_gates(field: str, value: Any) -> None:
    from tests.support.e3_latency_pair import compare

    other = run("skewed", p99=99, wait=9)
    other["parts"]["orgs"][field] = value
    assert compare(run("same-skew"), other)["both_lower"] is None


def test_unobserved_or_incomplete_wait_is_unknown_even_when_throughput_matches() -> None:
    from tests.support.e3_latency_pair import compare

    same, other = run("same-skew"), run("skewed")
    for r in (same, other):
        d = r["parts"]["orgs"]["diagnostics"]
        d["observed"] = False
        d["phases"]["beside"][B]["timing"] = {"count": 0}
    pair = compare(same, other)
    assert pair["matched"] and pair["both_lower"] is None
    assert pair["b"]["skewed"]["combined_wait_p99_ms"] is None
    same, other = run("same-skew"), run("skewed", p99=1, wait=1)
    other["parts"]["orgs"]["diagnostics"]["phases"]["beside"][B]["timing"]["count"] -= 1
    assert compare(same, other)["both_lower"] is None


def test_read_two_fresh_reports_without_touching_archive_or_paths(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.support.e3_latency_pair import main

    files = [tmp_path / f"private-{i}.json" for i in range(2)]
    for file, data in zip(files, (run("same-skew"), run("skewed", k=94)), strict=True):
        file.write_text(json.dumps(data))
    assert main([str(f) for f in files]) == 1
    result = capsys.readouterr().out
    assert "private-" not in result and not json.loads(result)["matched"]
