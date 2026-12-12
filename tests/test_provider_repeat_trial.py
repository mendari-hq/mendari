# SPDX-License-Identifier: Apache-2.0
"""Smoke-test the same measured decision and committed replay as the local experiment."""

import json
import subprocess
import sys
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
