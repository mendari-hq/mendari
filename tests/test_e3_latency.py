# SPDX-License-Identifier: Apache-2.0
"""Offline checks of the archived E3 evidence and the fixed-response bound."""

from __future__ import annotations

import json

import pytest

from tests.support.e3_latency import KEYS, WAITS, reports, residual_floor_ms, summarize


def test_include_failed_trials_but_never_infer_missing_control_timings() -> None:
    summary = summarize(reports())
    trials = summary["trials"]
    assert len(trials) == 30
    assert {name for name, t in trials.items() if "b_ok_p99_ratio" not in t} == {
        "control-direct",
        "control-pooled",
    }
    assert trials["control-direct"]["b_non_200"]["stopped"] == 1
    plain = trials["control-pooled"]
    assert not plain["failures"]
    assert plain["a_statuses"]["beside"] == {"200": 1536, "503": 1825}
    assert plain["b_scored_ms"]["beside"] > 1.2 * plain["b_scored_ms"]["alone"]
    # A finite scored p99 can still hide two refusals. Never use the success tail here.
    few = trials["install-direct-4"]
    assert few["b_non_200"]["beside"] == 2 and few["b_scored_ms"]["beside"] is not None
    assert few["b_residual_floor_ms"] is None
    late = trials["install-pooled-1"]
    assert late["b_non_200"]["beside"] == 527 and late["b_scored_ms"]["beside"] is None
    assert any("harness" in flag for flag in late["failures"])
    json.dumps(summary, allow_nan=False)


def test_key_mix_and_worker_counts_are_observed_at_their_own_granularity() -> None:
    summary = summarize(reports())
    b = summary["roles"]["beside org-b"]
    assert b["worker_0"] == b["200"] + b["pre_auth.slots"] == 8473
    assert b["keyed"] + b["unkeyed"] == b["200"] == 7938
    assert (b["tail_keyed"], b["tail"]) == (81, 82)
    assert summary["first"] == {
        "direct keyed held=True": 3,
        "direct keyed held=False": 11,
        "pooler unkeyed held=True": 12,
        "pooler unkeyed held=False": 2,
    }
    for trial in summary["trials"].values():
        if "b_ok_p99_ratio" in trial:
            assert all(trial["b_ok_p99_ratio"][k] > 1.2 for k in KEYS)


def test_share_two_misses_even_after_waits_and_loses_keyed_work() -> None:
    trials = summarize(reports())["trials"]
    for path, floor, keyed, ordinary in (
        ("direct", 32.0158, 505, 1087),
        ("pooled", 39.7662, 461, 1005),
    ):
        trial = trials[f"{path}-share2-1"]
        assert trial["b_residual_floor_ms"] == pytest.approx(floor, abs=0.0001)
        assert trial["b_residual_floor_ms"] > trial["b_limit_ms"]
        assert trial["a_useful_per_s"] == {"keyed": keyed / 15, "unkeyed": ordinary / 15}
        base = trials[f"{path}-default-1"]["a_useful_per_s"]
        assert keyed / 15 < 0.61 * base["keyed"]
        assert ordinary / 15 > base["unkeyed"]


def test_waits_can_concentrate_in_one_answer_and_change_the_order() -> None:
    # In 293 requests the third slowest sets p99. Only that one waits, by 1.8 ms.
    # After removing it, 28.8 enters the tail. Subtracting the mean would give 29.4.
    parts = dict.fromkeys(WAITS, 0.0)
    parts["readers"] = 0.6
    timing = {"count": 293, "tail_count": 3, "tail_mean_ms": parts}
    row = {
        "sent": 293,
        "statuses": {"200": 293},
        "successes": 293,
        "invalid_samples": 0,
        "scored_p99_ms": 30,
        "timing": timing,
    }
    after = sorted([28.8] * 290 + [30 - 1.8, 31, 32])[int(0.99 * 293)]
    floor = residual_floor_ms(row)
    assert floor is not None and 28.19 < floor <= after < 30 - 0.6
    assert residual_floor_ms({**row, "invalid_samples": 1}) is None
    assert residual_floor_ms({**row, "successes": 292}) is None
    with pytest.raises(ValueError, match="incomplete"):
        residual_floor_ms({**row, "timing": {**timing, "tail_count": 2}})
