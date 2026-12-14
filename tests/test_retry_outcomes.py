# SPDX-License-Identifier: Apache-2.0
"""Postgres decisions after the pipeline has left, with and without outcome lookup."""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from mendari.client import OPERATIONS
from tests.conftest import POSTGRES_URL
from tests.support.retry_effects import CASES, inventory
from tests.support.retry_outcomes import SCENARIOS, Evidence, check_evidence, exercise
from tests.support.round_trips import RoundTrips
from tests.test_idempotency import POOLER_URL
from tests.test_round_trips import trips as trips

FULL = os.environ.get("MENDARI_RETRY_EFFECTS") == "all"
BACKEND = os.environ.get("MENDARI_RETRY_BACKEND", "postgres")
METHODS = (
    tuple(OPERATIONS.values()) if FULL else ("hold", "decide", "claim_namespace", "advance_job")
)


def test_a_disconnected_request_needs_an_independent_transaction_observation() -> None:
    assert SCENARIOS == ("aborted", "unknown-commit", "unknown-abort")
    actual = Evidence("hold", "postgres", "aborted", "aborted", True)
    check_evidence(actual, "hold", "postgres", "aborted")
    for bad in (
        replace(actual, status="committed"),
        replace(actual, status=None),
        replace(actual, recovered=None),
        replace(actual, cut=False),
        replace(actual, backend="pooler"),
        replace(actual, method="decide"),
    ):
        with pytest.raises(AssertionError):
            check_evidence(bad, "hold", "postgres", "aborted")
    unknown = replace(actual, recovered=None)
    check_evidence(unknown, "hold", "postgres", "unknown-abort")
    with pytest.raises(AssertionError):
        check_evidence(unknown, "hold", "postgres", "unknown-commit")


def test_the_commit_fault_never_adds_work_to_the_measured_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trips: RoundTrips
) -> None:
    if not POSTGRES_URL:
        pytest.skip("requires the disposable Postgres fixture")
    with trips.measure() as measured:
        event = exercise(inventory(CASES)["hold"], "aborted", tmp_path, monkeypatch, "postgres")
    check_evidence(event, "hold", "postgres", "aborted")
    writes = [
        session.statements
        for session in measured.exclusive
        if session.site.endswith(":_Governance.hold_automation") and session.statements
    ]
    assert len(writes) >= 2 and set(writes) == {1}


@pytest.fixture(scope="module", autouse=True)
def results() -> Iterator[list[tuple[str, str]]]:
    done: list[tuple[str, str]] = []
    yield done
    if FULL:
        assert sorted(done) == sorted((m, s) for m in OPERATIONS.values() for s in SCENARIOS)


@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("method", METHODS)
def test_one_effect_across_unanswered_pipeline(
    method: str,
    scenario: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    results: list[tuple[str, str]],
) -> None:
    if (
        BACKEND not in ("postgres", "pooler")
        or not POSTGRES_URL
        or (BACKEND == "pooler" and not POOLER_URL)
    ):
        if FULL:
            pytest.fail("the outcome matrix requires its isolated Postgres target")
        pytest.skip("needs direct Postgres or a pooler")
    observed = exercise(inventory(CASES)[method], scenario, tmp_path, monkeypatch, BACKEND)
    check_evidence(observed, method, BACKEND, scenario)
    results.append((method, scenario))
