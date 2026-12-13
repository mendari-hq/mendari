# SPDX-License-Identifier: Apache-2.0
"""CI's job `retries` (`tests/support/retries_job.py`) in small: a few dozen requests, answers
dropped, with release tokens on, on each database. The job's own checks are held here too: a
decision recorded beyond those asked for, an online action run again, or a kill asked for that
never happened each fails it. Every message is synthetic."""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

from mendari.client import Client
from mendari.server import idempotency as served_keys
from tests.conftest import ROOT
from tests.support import retries_job

AGENT = ROOT / "tests" / "fixtures" / "mini-agents" / "actions-mini"


def test_saved_integration_runs_exercised_both_loss_boundaries_and_recovery() -> None:
    path = ROOT / "notes/plans/e4-trials/integration.json"
    runs = json.loads(path.read_bytes())
    assert runs["agent"] == AGENT.relative_to(ROOT).as_posix()
    assert runs["seed"] == 4 and runs["drop"] == 0.1
    for backend, requests, kills in (("sqlite", 10_000, 3), ("postgres", 2_000, 2)):
        report = runs[backend]
        assert retries_job.failures(report) == []
        assert report["requests"] >= requests
        assert report["decisions"] == report["decide_calls"] > 0
        assert report["starts"] == report["receipts"] > 0
        assert report["kills_asked"] == len(report["recovery_s"]) == kills
        assert all(seconds > 0 for seconds in report["recovery_s"])
        assert report["drops"]["before"] > 0 and report["drops"]["after"] > 0
        assert report["tokens"] is (backend == "postgres")
        assert (report["tokens_checked"] > 0) is report["tokens"]


def small(target: str, **overrides: Any) -> dict[str, Any]:
    options: dict[str, Any] = {
        "requests": 60,
        "target": target,
        "agent_dir": AGENT,
        "seed": 7,
        "drop": 0.2,
        "kills": 0,
        "tokens": True,
    }
    return retries_job.run(**{**options, **overrides})


def test_a_small_run_holds_and_checks_tokens(db_target: str) -> None:
    before = served_keys._Keyed.given_back
    report = small(db_target)
    assert retries_job.failures(report) == []
    assert report["decisions"] == report["decide_calls"] > 0
    assert report["tokens_checked"] > 0 and report["starts"] > 0
    assert report["receipts"] == report["starts"] == report["acknowledgements"]
    assert report["receipt_mismatches"] == 0
    assert report["drops"].get("before") and report["drops"].get("after")
    # What the run set for itself is put back.
    assert served_keys._Keyed.given_back is before
    assert "MENDARI_RELEASE_KEY" not in os.environ


def test_an_acknowledgement_without_a_durable_receipt_fails_the_job(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The runner gets an apparent success without any receipt reaching the store.
    monkeypatch.setattr(Client, "receipt", lambda *args, **kwargs: None)
    report = small(db_target, requests=25, drop=0.0)
    assert report["starts"] > 0 and report["receipts"] == 0
    assert report["receipt_mismatches"] == report["starts"]
    assert "receipt_mismatches" in retries_job.failures(report)


def test_the_job_fails_a_report_that_does_not_hold() -> None:
    held = {
        "duplicates": 0,
        "after_stop": 0,
        "trace_refused": 0,
        "kills": 2,
        "kills_asked": 2,
        "ran_again": 0,
        "tokens": True,
        "releases": 5,
        "tokens_checked": 5,
    }
    assert retries_job.failures(held) == []
    assert retries_job.failures({**held, "duplicates": 1}) == ["duplicates"]
    assert retries_job.failures({**held, "kills": 0}) == ["kills"]
    assert retries_job.failures({**held, "ran_again": 1}) == ["ran_again"]
    assert retries_job.failures({**held, "tokens_checked": 0}) == ["tokens_checked"]
    assert retries_job.failures({**held, "tokens": False, "tokens_checked": 0}) == []


def test_a_decision_made_twice_under_one_key_is_counted(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decision route made to ignore its key: a resend after a lost answer makes a second
    decision, and the job counts it."""
    monkeypatch.delitem(served_keys.ROUTES, ("POST", "/api/agents/{namespace}/{name}/decide"))
    report = small(db_target, drop=0.4, tokens=False)
    assert report["decisions"] > report["decide_calls"]
    assert "duplicates" in retries_job.failures(report)
