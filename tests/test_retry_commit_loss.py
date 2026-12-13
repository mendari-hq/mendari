# SPDX-License-Identifier: Apache-2.0
"""Lose a real Postgres pipeline reply for a selected business commit, never a setup write."""

from __future__ import annotations

import os
import shlex
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from mendari.client import OPERATIONS
from tests.conftest import POSTGRES_URL, ROOT
from tests.support.retry_effects import (
    CASES,
    SENT,
    Observation,
    Result,
    check_cut,
    inventory,
    problems,
)
from tests.support.retry_effects_app import exercise
from tests.test_idempotency import POOLER_URL

FULL = os.environ.get("MENDARI_RETRY_EFFECTS") == "all"
TARGET = os.environ.get("MENDARI_RETRY_BACKEND", "postgres")
METHODS = tuple(OPERATIONS.values()) if FULL else ("decide", "advance_job", "claim_namespace")


def test_ci_requires_complete_effect_accounting_on_each_database_path() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    seen = []
    for job in ("retries", "round-trips"):
        for step in jobs[job]["steps"]:
            env = step.get("env", {})
            if env.get("MENDARI_RETRY_EFFECTS") != "all":
                continue
            backend = env["MENDARI_RETRY_BACKEND"]
            assert not step.get("continue-on-error") and "if" not in step
            argv = shlex.split(step["run"])
            assert argv[:4] == ["uv", "run", "pytest", "-n0"]
            assert "tests/test_retry_effects.py" in argv
            if backend == "sqlite":
                assert env.get("MENDARI_RETRY_PROCESS_LOSS") == "all"
                assert "tests/test_retry_process_loss.py" in argv
            else:
                assert "tests/test_retry_commit_loss.py" in argv
                assert "tests/test_retry_outcomes.py" in argv
            seen.append(backend)
    assert sorted(seen) == ["pooler", "postgres", "sqlite"]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("postgresql://localhost/db", "postgresql://127.0.0.1/db"),
        (
            "postgresql://localhost@localhost:6432/db?options=x",
            "postgresql://localhost@127.0.0.1:6432/db?options=x",
        ),
        ("postgresql://127.0.0.1:5678/db", "postgresql://127.0.0.1:5678/db"),
        ("postgresql://localhost.invalid/db", "postgresql://localhost.invalid/db"),
    ],
)
def test_only_the_fixture_host_is_normalized_before_disabling_dns(url: str, expected: str) -> None:
    from tests.support.retry_effects_app import _loopback

    assert _loopback(url) == expected


def test_lost_reply_evidence_requires_an_observed_postgres_commit_and_a_real_cut() -> None:
    sent = Observation(SENT, True, False, None, (1, 2), backend="postgres", cut=True)
    check_cut(SENT, [sent], backend="postgres")
    for invalid in (
        replace(sent, committed=False),
        replace(sent, cut=False),
        replace(sent, counts=sent.expected),
        replace(sent, backend="sqlite"),
        replace(sent, fenced=True),
    ):
        with pytest.raises(AssertionError):
            check_cut(SENT, [invalid], backend=invalid.backend)
    assert len(problems([], backend="postgres", points=(SENT,))) == len(OPERATIONS)


@pytest.fixture(scope="module", autouse=True)
def recorded() -> Iterator[list[Result]]:
    observations: list[Result] = []
    yield observations
    if FULL:
        assert not problems(observations, backend=TARGET, points=(SENT,))


@pytest.mark.parametrize("name", METHODS)
def test_recover_the_actual_operation_without_its_write_counts(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: list[Result]
) -> None:
    if (
        TARGET not in ("postgres", "pooler")
        or not POSTGRES_URL
        or (TARGET == "pooler" and not POOLER_URL)
    ):
        if FULL:
            pytest.fail("the full lost-reply matrix requires a disposable Postgres fixture")
        pytest.skip("select direct or pooled Postgres to exercise a lost pipeline reply")
    case = inventory(CASES)[name]
    recorded.append(Result(name, case.call.route, SENT, None))
    recorded[-1] = exercise(case, SENT, tmp_path, monkeypatch, backend=TARGET)
