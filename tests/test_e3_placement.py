# SPDX-License-Identifier: Apache-2.0
"""The placement experiment has one fixed order and denominator on each database path."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.support import e3_placement as trial
from tests.support.e3_latency import A, B
from tests.test_e3_latency_pair import run


def sample(*, wins: int = 4) -> list[dict[str, Any]]:
    reports = []
    for no, order in enumerate(trial.ORDER):
        for arm in order:
            win = arm == "skewed" and no < wins
            report = run(arm, p99=99 if win else 110, wait=9 if win else 10)
            report.update(load=[2.5, 3.5], minutes=round(1.2 + len(reports) * 0.01, 2))
            orgs = report["parts"]["orgs"]
            orgs.update(phase_s=15.0, stopped_phase_s=15.0)
            d = orgs["diagnostics"]
            d["mirrored"] = bool(no % 2)
            d["phases"]["alone"][B]["scored_p99_ns"] = 80_000_000
            d["phases"]["beside"][B]["first"] = {"status": 200, "took_ms": 90.0}
            reports.append(report)
    return reports


def test_four_matched_wins_do_not_qualify_an_isolation_miss() -> None:
    reports = sample()
    scored = trial.summarize(reports)
    assert scored["placements"] == 20 and scored["isolation_passes"] == 0
    assert scored["matched"] == 5 and scored["both_lower"] == 4
    assert scored["further_study"] is True and not scored["qualifying"]
    assert [p["mirrored"] for p in scored["blocks"]] == [False, True, False, True, False]
    assert not trial.summarize(sample(wins=3))["further_study"]
    for index in range(4):
        assert {block[index] for block in trial.ORDER[:4]} == set(trial.ORDER[0])
    for block in scored["blocks"]:
        assert len(block["runs"]) == 4
        for row in block["runs"]:
            assert row["p99_held"] is False and row["first_held"] is True
            assert len(row["sha256"]) == 64


@pytest.mark.parametrize("why", ["lost", "rate", "control", "aborted", "late"])
def test_a_bad_block_is_preserved_and_never_replaced_by_four_successes(why: str) -> None:
    reports = sample(wins=5)
    arm = "balanced" if why == "control" else "skewed"
    orgs = reports[16 + trial.ORDER[4].index(arm)]["parts"]["orgs"]
    d = orgs["diagnostics"]
    if why == "rate":
        d["phases"]["beside"][A]["by_key"]["keyed"]["successes"] = 94
    elif why == "aborted":
        for name in ("phases", "isolation", "schedule", "limits_by_worker"):
            del d[name]
        d["aborted"] = "priming"
    elif why == "late":
        d["schedule"][B]["outside_statuses"] = {"200": 39, "503": 1}
    else:
        orgs["unrecorded"] = 1
    scored = trial.summarize(reports)
    assert scored["placements"] == 20 and not scored["further_study"]
    assert scored["matched"] == scored["both_lower"] == 4
    last = scored["blocks"][-1]
    assert last["withheld"] and last["both_lower"] is None


@pytest.mark.parametrize(
    "why", ["mirror", "order", "different", "missing", "extra", "repeat", "meter", "short", "score"]
)
def test_cannot_mix_trials_or_drop_a_run(why: str) -> None:
    reports = sample()
    last = reports[-1]["parts"]["orgs"]
    d = last["diagnostics"]
    if why == "mirror":
        d["mirrored"] = True
    elif why == "order":
        reports[0], reports[1] = reports[1], reports[0]
    elif why == "different":
        reports[-1]["commit"] = "other"
    elif why == "meter":
        d["observed"] = False
    elif why == "score":
        d["scored"] = False
    elif why == "short":
        last["phase_s"] = 14.9
    elif why == "repeat":
        reports[-1] = reports[trial.ORDER[0].index(d["routing"])]
    elif why == "missing":
        reports.pop()
    else:
        reports.append(reports[0])
    with pytest.raises(ValueError):
        trial.summarize(reports)


def test_shuffled_directory_entries_cannot_change_the_planned_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = trial.names()
    paths = dict(zip(files, sample(), strict=True))
    for label in reversed(files):
        (tmp_path / label).write_text(json.dumps(paths[label]), encoding="utf-8")
    assert trial.main([str(tmp_path)]) == 0
    read = json.loads(capsys.readouterr().out)
    assert read["both_lower"] == 4 and read["matched"] == 5
    (tmp_path / files[-1]).unlink()
    with pytest.raises(SystemExit) as error:
        trial.main([str(tmp_path)])
    assert error.value.code == 2
