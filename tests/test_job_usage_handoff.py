# SPDX-License-Identifier: Apache-2.0
"""A charge and each read receipt cross the submission boundary exactly once."""

from __future__ import annotations

from asyncio import CancelledError
from typing import Any

import pytest

from mendari.core import failpoints
from mendari.core.agent_store import StoreError
from mendari.core.audit import _decisions
from mendari.errors import MendariError, StoreBusy
from mendari.evals.store_jobs import JobStore
from mendari.providers.base import METER, RUN, Meter, Run
from mendari.providers.rules import RulesProvider
from mendari.server.security_log import InternalError
from tests.test_improvement_accounting import attempts, library, reads
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_job_advance_replay import advance, reports, stored, usage
from tests.test_job_payment_recovery import busy, expire
from tests.test_store_admin_retry import KEY
from tests.test_store_uploads import ORG_A
from tests.test_store_uploads import world as world


def bill(monkeypatch: pytest.MonkeyPatch, cut_at: int) -> list[Meter]:
    """One priced call per case, with a separate accounting row for the first."""
    sent: list[Meter] = []
    original = RulesProvider.answer

    def answer(self: RulesProvider, *args: Any, **kw: Any) -> Any:
        meter, run = METER.get(), RUN.get()
        assert meter is not None and run is not None
        if not sent or sent[-1] is not meter:
            sent.append(meter)
            n = len(sent)
            kind = "agent" if n == 1 else "llm"
            meter.call(kind)
            meter.answered(kind, 8 * n, 3 * n, 0.125 * n)
            if n == cut_at:
                run.mark(StoreBusy("row"))
        return original(self, *args, **kw)

    monkeypatch.setattr(RulesProvider, "answer", answer)
    return sent


def check(sample: Sample, at: int, calls: list[Meter], expected: int) -> None:
    assert usage(sample.world) == len(calls) == expected
    with sample.world.db._db.snapshot() as db:
        amounts = db.all(
            "SELECT calls, priced_calls, input_tokens, output_tokens, cost_usd FROM usage_ledger "
            "WHERE purpose=? AND org=?",
            ("evaluation", ORG_A),
        )
    total = sum(range(1, expected + 1))
    assert sum(row["priced_calls"] for row in amounts) == expected
    assert sum(row["input_tokens"] for row in amounts) == 8 * total
    assert sum(row["output_tokens"] for row in amounts) == 3 * total
    assert sum(row["cost_usd"] for row in amounts) == 0.125 * total
    # This fixture builds its dataset from the most recent corrections first.
    assert [ident for ident, _ in attempts(sample, at)] == sample.cases[::-1][:expected]
    assert sample.world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("key", [None, KEY])
def test_an_error_classifying_the_first_interrupted_case_preserves_its_usage(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    ident = sample.create().json()["id"]
    before = reads(sample)
    calls = bill(monkeypatch, 1)

    def broken(*a: Any, **kw: Any) -> None:
        raise MendariError("classification unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(Run, "paid_calls", broken)
        patch.setattr(JobStore, "_fail", busy)
        first = advance(sample.world, ident, key, who=sample.headers)
    assert first.status_code == 503 and "retry-after" not in first.headers
    assert first.json()["paid_again"]
    for retry in (key, "new"):
        again = advance(sample.world, ident, retry, who=sample.headers)
        assert again.status_code == 503 and again.json()["paid_again"]
    check(sample, before, calls, 1)


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("key", [None, KEY])
@pytest.mark.parametrize("phase", ["read", "usage"])
def test_the_commit_of_each_read_batch_and_standalone_charge_decides_recovery(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, when: str, key: str | None, phase: str
) -> None:
    site = sample.world
    ident = sample.create().json()["id"]
    before = reads(sample)
    limit = (1 if key is None else 2) if phase == "usage" else 0
    calls = bill(monkeypatch, limit)
    with site.db._db.snapshot() as db:
        session = type(db)
    commit = session.commit_with
    hits: list[str] = []
    failure = CancelledError if key is None else RuntimeError

    def stop(*a: Any) -> None:
        raise failure("synthetic transaction interruption")

    def denied(*a: Any, **kw: Any) -> None:
        raise StoreError("synthetic publication refusal", 409)

    def interrupt(self: Any, writes: Any, returning: str) -> Any:
        staged = self.staged.get("audit_events")
        read = staged and staged[2][0]["event"] == "input.read"
        tables = {w.table for w in getattr(writes, "writes", writes)}
        if (phase == "read" and read) or (phase == "usage" and tables == {"usage_ledger"}):
            hits.append(phase)
            if len(hits) == (2 if phase == "read" else 1):
                with failpoints.install({f"db.commit.{when}": stop}):
                    return commit(self, writes, returning)
        return commit(self, writes, returning)

    with monkeypatch.context() as patch:
        patch.setattr(_decisions, "_APPEND_BATCH", 1)
        patch.setattr(session, "commit_with", interrupt)
        if key is not None and phase == "usage":
            patch.setattr(JobStore, "_keep", denied)
            patch.setattr(JobStore, "_fail", busy)
        if key is None:
            with pytest.raises(CancelledError):
                library(sample).advance(ORG_A, ident, reader="reader")
        else:
            with pytest.raises(InternalError, match="RuntimeError"):
                advance(site, ident, key, who=sample.headers)
    assert hits and not reports(site)
    expire(site, ident)
    paused = advance(site, ident, "next", who=sample.headers)
    assert paused.status_code == 503 and paused.json()["paid_again"]
    check(sample, before, calls, limit or len(sample.cases))


@pytest.mark.parametrize("key", [None, KEY])
def test_a_displaced_claim_cannot_write_its_usage_again_when_reading_progress_fails(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    site = sample.world
    ident = sample.create().json()["id"]
    before = reads(sample)
    calls = bill(monkeypatch, 2)
    keep = JobStore._keep

    def replaced(self: JobStore, *a: Any, **kw: Any) -> Any:
        with site.db._db.session(exclusive=False) as db:
            db.all("UPDATE store_jobs SET claim='other',config='{}' WHERE id=?", (ident,))
        return keep(self, *a, **kw)

    monkeypatch.setattr(JobStore, "_keep", replaced)
    refused = advance(site, ident, key, who=sample.headers)
    assert refused.status_code == 409 and stored(site, ident)["claim"] == "other"
    check(sample, before, calls, 2)
