# SPDX-License-Identifier: Apache-2.0
"""Smoke-test the same measured decision and committed replay as the local experiment."""

import json
import math
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest


@pytest.mark.parametrize("shape", ["3", "2+3"])
def test_local_trial_verifies_both_widths_and_every_key(
    monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    from tests.support import provider_repeat_trial as experiment

    monkeypatch.setenv("MENDARI_PROVIDER_DRAW_WIDTH", "1")
    count = sum(int(part) for part in shape.split("+"))
    result: dict[str, Any] = experiment.run(shape, 2, delay_ms=0)
    for arm in result["arms"]:
        assert arm["decisions"] == arm["replays"] == 4
        assert len(arm["samples_ms"]) == 2
        assert arm["charges"] == arm["sends"] == arm["distinct_keys"] == count * 4
        assert arm["tokens_in"] == 10 * arm["sends"] and not arm["replay_sends"]
        assert arm["peak"] <= arm["width"]
        assert arm["verified"] and arm["outcomes"] == {"AUTO": 4}
    assert len(result["arms"]) == 2 and not result["external"]
    assert "mendari-up1-" not in str(result)


def test_repeat_trial_cli_writes_only_one_aggregate_per_shape() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tests.support.provider_repeat_trial",
            "--rounds",
            "1",
            "--delay-ms",
            "0",
            "--shape",
            "3",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert len(result.stdout.splitlines()) == 1
    report = json.loads(result.stdout)
    assert report["shape"] == "3" and len(report["arms"]) == 2
    assert not result.stderr and "request_id" not in result.stdout


def test_recorded_trial_preserves_every_control_and_paired_sample() -> None:
    from tests.support.provider_repeat_trial import SHAPES, WARM

    root = Path(__file__).resolve().parents[1]
    report = json.loads((root / "notes/plans/provider-trials/repeat-rest.json").read_bytes())
    assert report["qualifying"] is False
    assert len(report["observations"]) == 2
    for observation, delay in zip(report["observations"], (0, 20), strict=True):
        rows = observation["runs"]
        assert tuple(row["shape"] for row in rows) == SHAPES
        for row in rows:
            assert row["external"] is False and row["delay_ms"] == delay
            assert row["warmups"] == WARM
            draws = sum(map(int, row["shape"].split("+")))
            for arm, width in zip(row["arms"], (1, 2), strict=True):
                assert arm["width"] == width and 0 < arm["peak"] <= width
                assert arm["verified"] and arm["outcomes"] == {"AUTO": 31 + WARM}
                assert arm["decisions"] == arm["replays"] == 31 + WARM
                assert arm["replay_sends"] == 0
                calls = draws * (31 + WARM)
                assert calls == arm["sends"] == arm["charges"] == arm["distinct_keys"]
                assert arm["tokens_in"] == 10 * calls and arm["tokens_out"] == 5 * calls
                assert math.isclose(arm["cost_usd"], 0.001 * calls)
                samples = arm["samples_ms"]
                assert len(samples) == len(arm["replays_ms"]) == 31
                assert all(t > 0 and math.isfinite(t) for t in samples + arm["replays_ms"])
                assert statistics.median(samples) == arm["median_ms"]
                assert sorted(samples)[29] == arm["p95_ms"]
