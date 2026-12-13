# SPDX-License-Identifier: Apache-2.0
"""A small phase-1 trial. The bridge's stored rows and the test projections stay separate."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from typing import Any

import pytest

from tests.support import e6_replay_trial as trial


@pytest.fixture(scope="module")
def cases() -> dict[str, trial.Case]:
    return trial.capture()


def test_adjacent_live_scores_have_identical_displays_but_choose_different_paths(
    cases: dict[str, trial.Case],
) -> None:
    assert tuple(cases) == ("filled", "below", "stacked", "shadow")
    assert cases == trial.capture()
    filled, below = cases["filled"], cases["below"]
    first, second = (json.loads(case.stored) for case in (filled, below))
    assert first["answers"] == second["answers"]
    assert first["answers"][first["primary"]]["value"] == 2.0
    assert first["outcome"] == "BLOCK" and second["outcome"] in ("AUTO", "ABSTAIN")
    for case, bits in ((filled, "4000000000000000"), (below, "3fffffffffffffff")):
        doc = json.loads(case.member)
        evaluation = doc["facts"]["evaluation"]
        assert evaluation["answers"][0]["score"] == bits
        assert evaluation["rules"][1]["labels"] == [0, 1, 2, 0]
        assert evaluation["rules"][1]["min_probability"] == "3fe3333333333334"
        assert doc["observed"]["outcome"] == json.loads(case.stored)["outcome"]


def test_which_restriction_lowered_the_live_decision_survives_detachment(
    cases: dict[str, trial.Case],
) -> None:
    stacked, shadow = (json.loads(cases[key].member)["observed"] for key in ("stacked", "shadow"))
    assert stacked["outcome"] == shadow["outcome"] == "HUMAN_REVIEW"
    assert stacked["held_from"] == "HUMAN_REVIEW" and shadow["held_from"] == "AUTO"
    assert stacked["reasons"] == [
        {"code": "rule", "at": 1},
        {"code": "label", "at": 1, "changed": True},
        {"code": "hold", "at": None, "causes": ["shadow"]},
        {"code": "action_disabled", "at": 1},
    ]
    assert shadow["reasons"] == [
        {"code": "rule", "at": 1},
        {"code": "hold", "at": None, "causes": ["shadow"], "changed": True},
    ]
    assert [item["position"] for item in stacked["actions"]] == [0, 1]


@pytest.mark.parametrize("seed", [0, 2])
def test_cold_reader_separates_synthetic_agreement_from_writer_coverage(
    cases: dict[str, trial.Case], seed: int
) -> None:
    report = trial.run(cases, sys.executable, seed)
    assert report["scope"] == "synthetic" and report["release_evidence"] is False
    assert report["target"]["seed"] == seed
    assert report["bridge"] == {"writer": 5, "rows": 4, "legacy": 4, "replayed": 0}
    assert report["detached"] == {"rows": 4, "same": 4, "policy_changes": 0, "runtime_changes": 0}
    assert report["controls"]["reordered"] == ["reasons"]
    assert report["controls"]["bad_mass"] == "invalid"
    high = json.loads(cases["below"].stored)["outcome"] == "AUTO"
    assert report["controls"]["threshold"] == [
        "outcome",
        "recommendation",
        "priority",
        "rule",
        "fallback" if high else "review",
        "reasons",
        *([] if high else ["outputs"]),
        "actions",
    ]
    text = json.dumps(report)
    for marker in ("input_hash", "agent_digest", "answers", "facts", "observed", "E6-PRIVATE"):
        assert marker not in text


@pytest.mark.parametrize("fault", ["omit", "substitute", "relabel", "drift"])
def test_no_filtered_or_misclassified_corpus_can_pass(
    cases: dict[str, trial.Case], fault: str
) -> None:
    changed = cases.copy()
    first = cases["filled"]
    if fault == "omit":
        del changed["shadow"]
    elif fault == "substitute":
        changed["below"] = first
    elif fault == "relabel":
        changed["filled"] = replace(first, stored=first.member)
    else:
        doc: dict[str, Any] = json.loads(first.member)
        doc["observed"]["priority"] = "routine"
        changed["filled"] = replace(first, member=trial.encode(doc))
    with pytest.raises(AssertionError):
        trial.run(changed, sys.executable, 0)
