# SPDX-License-Identifier: Apache-2.0
"""Cut the application's own business COMMIT. MENDARI_RETRY_EFFECTS=all runs the inventory."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from mendari.client import OPERATIONS
from mendari.server.idempotency import ROUTES
from tests.support.retry_effects import CASES, Observation, check_cut, inventory
from tests.support.retry_effects_app import exercise

BEFORE = "db.commit.before"
AFTER = "db.commit.after"
SMOKE = ("decide", "cds_invoke", "advance_job", "claim_namespace")
MODE = os.environ.get("MENDARI_RETRY_EFFECTS", "smoke")
if MODE not in {"smoke", "all"}:
    raise ValueError("MENDARI_RETRY_EFFECTS must be smoke or all")


def test_every_keyed_operation_has_one_executable_case() -> None:
    cases = inventory(CASES)
    assert len(cases) == len(OPERATIONS) == 68
    assert {case.call.route: name for name, case in cases.items()} == OPERATIONS
    assert {case.call.route: case.call.status for case in cases.values()} == {
        route: rule.status
        for route, rule in ROUTES.items()
        if rule.policy in {"keyed", "derived", "in_write"}
    }
    assert set(SMOKE) <= cases.keys()


def test_missing_duplicate_and_mislabelled_cases_are_errors() -> None:
    with pytest.raises(AssertionError, match=CASES[-1].name):
        inventory(CASES[:-1])
    with pytest.raises(AssertionError, match=CASES[0].name):
        inventory((*CASES, CASES[0]))
    with pytest.raises(AssertionError, match=CASES[0].name):
        inventory((replace(CASES[0], call=CASES[1].call), *CASES[1:]))


def test_a_missed_or_inconclusive_cut_is_never_counted() -> None:
    hit = Observation(BEFORE, committed=False, fenced=False, counts=(1, 1), expected=(1, 1))
    check_cut(BEFORE, [hit])
    check_cut(AFTER, [replace(hit, point=AFTER, committed=True)])
    for invalid in (
        [],
        [hit, hit],
        [replace(hit, point=AFTER)],
        [replace(hit, committed=True)],
        [replace(hit, fenced=True)],
        [replace(hit, counts=None)],
        [replace(hit, counts=(0, 1))],
        [replace(hit, counts=(1, 0))],
        [replace(hit, counts=(), expected=())],
    ):
        with pytest.raises(AssertionError):
            check_cut(BEFORE, invalid)


def test_success_cannot_hide_a_missed_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A real request and a real key. The selected event is deliberately absent.
    target = replace(inventory(CASES)["decide"], events=("automation.held",))
    with pytest.raises(AssertionError, match="missed.*decide"):
        exercise(target, BEFORE, tmp_path, monkeypatch)


@pytest.mark.parametrize("point", [BEFORE, AFTER])
@pytest.mark.parametrize("name", [case.name for case in CASES] if MODE == "all" else SMOKE)
def test_selected_effect(
    name: str, point: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exercise(inventory(CASES)[name], point, tmp_path, monkeypatch)
