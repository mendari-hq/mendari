# SPDX-License-Identifier: Apache-2.0
"""These failures belong to the released observation, never a requirement to keep a bug."""

from __future__ import annotations

from scripts import check_contracts as check


def test_rounding_and_a_falsey_ordinal_are_historical_counterexamples() -> None:
    observed = check.read(check.RELEASE / "index.json", check.INDEX_SHA256)["historical"]
    assert observed["precision"] == {
        "confidence": [False, True],
        "probability": [False, True],
        "score": [False, True],
    }
    assert observed["left_fold"] == {"cab": "0x1.3333333333334p-1", "cba": "0x1.3333333333333p-1"}
    assert observed["prohibited_first_label"] == {"named": "HUMAN_REVIEW", "raw_zero": "AUTO"}


def test_restoring_before_a_proposal_or_changing_the_hash_key_can_admit_another_start() -> None:
    observed = check.read(check.RELEASE / "index.json", check.INDEX_SHA256)["historical"]
    assert observed["request_time_action"] == {
        "same_decision": True,
        "distinct_action_ids": 3,
        "distinct_start_ids": 3,
        "same_hash_after_restore": True,
        "changed_hash_after_rotation": True,
    }
    assert check.release()["decisions"]["cross_org_replay"] is True
