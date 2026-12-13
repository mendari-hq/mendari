# SPDX-License-Identifier: Apache-2.0
"""A charge and each read receipt cross the submission boundary exactly once."""

from __future__ import annotations

from asyncio import CancelledError
from typing import Any

import pytest

from mendari.core import clock, failpoints
from mendari.core import db as database
from mendari.core.agent_store import StoreError
from mendari.core.audit import _decisions
from mendari.errors import MendariError, StoreBusy
from mendari.evals.store_jobs import JobStore
from mendari.providers import deadline
from mendari.providers.base import METER, RUN, Meter, Run
from mendari.providers.rules import RulesProvider
from mendari.server.security_log import InternalError
from tests.test_improvement_accounting import attempts, library, reads
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_job_advance_recovery import phase_of
from tests.test_job_advance_replay import advance, reports, same, stored, usage
from tests.test_job_payment_recovery import busy, expire
from tests.test_rate_limit_cost import LLM, InAll, ledger
from tests.test_rate_limit_cost import model_world as model_world
from tests.test_slice_ends import three_calls_a_case
from tests.test_store_admin_retry import KEY
from tests.test_store_improvement import _author_reader, _build, _corrected, _draft
from tests.test_store_uploads import ORG_A, Store
from tests.test_store_uploads import world as world
from tests.test_usage_ledger import gateway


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


def refuse_sqlite_commit(session: Any, commit: Any, writes: Any, returning: str) -> None:
    """Force SQLite itself to refuse COMMIT after receiving the whole write."""
    connection = session.connection
    connection.execute("CREATE TEMP TABLE busy_row(n INTEGER)")
    open_rows = connection.execute("INSERT INTO busy_row VALUES (1), (2) RETURNING n")
    try:
        commit(session, writes, returning)
    except StoreBusy as error:
        assert session.commit_started and not session.committed and connection.in_transaction
        assert getattr(error.__context__, "sqlite_errorname", None) == "SQLITE_BUSY"
        raise
    else:
        pytest.fail("expected SQLite to refuse the commit")
    finally:
        open_rows.close()


@pytest.mark.parametrize("key", [None, KEY], ids=["ordinary", "keyed"])
@pytest.mark.parametrize("paid", ["none", "earlier-case", "earlier-draw"])
def test_an_unsaved_slice_counts_a_refused_call_but_only_pauses_for_possible_payment(
    model_world: Store, monkeypatch: pytest.MonkeyPatch, key: str | None, paid: str
) -> None:
    site = model_world
    _corrected(site)
    reader = _author_reader(site)
    version = _draft(site, reader)
    dataset = _build(site, reader, version).json()["id"]
    answered = int(paid != "none")
    account = InAll(answered, after=3600 if paid == "earlier-draw" else 37)
    gateway(monkeypatch, account)
    if paid == "earlier-draw":
        three_calls_a_case(monkeypatch)
    made = site.client.post(
        "/api/store/jobs",
        headers=reader,
        json={"version": version, "dataset": {"id": dataset}, "variants": LLM},
    )
    assert made.status_code == 201
    ident = made.json()["id"]
    with site.db._db.snapshot() as db:
        session = type(db)
    commit = session.commit_with
    attempts_to_write: list[int] = []

    def refuse(self: Any, writes: Any, returning: str) -> Any:
        staged = self.staged.get("audit_events")
        if staged and staged[2][0]["event"] == "input.read":
            attempts_to_write.append(len(staged[2]))
            # End the save window only after the provider's 429. SQLite
            # refuses COMMIT itself. Postgres refuses before submission.
            deadline.stop_by(clock.monotonic() - 0.01)
            if site.db.backend == "sqlite":
                return refuse_sqlite_commit(self, commit, writes, returning)
            raise StoreBusy("statement")
        return commit(self, writes, returning)

    with monkeypatch.context() as patch:
        patch.setattr(deadline, "_STOP", None)
        patch.setattr(session, "commit_with", refuse)
        first = advance(site, ident, key, who=reader)
    assert first.status_code == 503
    assert attempts_to_write == [2 if paid == "earlier-case" else 1]
    assert (account.answered, account.refused) == (answered, 1)
    assert ledger(site.db) == (answered + 1, answered)
    assert site.db.org_usage(ORG_A).get("eval_llm", 0) == answered
    row = stored(site, ident)
    assert row["done"] == 0 and row["claimed_until"] is None and not reports(site)
    if key:
        same(first, advance(site, ident, key, who=reader), 503)
    account.limit = 20
    later = advance(site, ident, "next-poll", who=reader)
    if answered:
        assert first.json()["paid_again"] and "Retry-After" not in first.headers
        assert row["claim"].startswith("paused:")
        assert later.status_code == 503 and later.json()["paid_again"]
        assert account.answered == 1 and ledger(site.db) == (2, 1)
    else:
        assert not first.json().get("paid_again") and "Retry-After" in first.headers
        assert row["claim"] is None
        assert later.status_code == 200 and later.json()["state"] == "done"
        assert account.answered == 3 and ledger(site.db) == (4, 3)
    assert site.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("key", [None, KEY])
@pytest.mark.parametrize("point", ["read", "erasure", "cancel"])
def test_a_real_rollback_does_not_own_usage_or_count_a_read_twice(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, key: str | None, point: str
) -> None:
    site = sample.world
    if site.db.backend != "sqlite":
        pytest.skip("SQLite local commit refusal")
    ident = sample.create().json()["id"]
    before = reads(sample)
    calls = bill(monkeypatch, 0)
    commit = database.SqliteSession.commit_with
    visits: list[int] = []
    changed: list[str] = []

    def refuse(self: Any, writes: Any, returning: str) -> Any:
        staged = self.staged.get("audit_events")
        if point == "read":
            if not staged or staged[2][0]["event"] != "input.read":
                return commit(self, writes, returning)
            visits.append(sample.cases[::-1].index(staged[2][0]["decision_id"]) + 1)
        else:
            tables = {w.table for w in getattr(writes, "writes", writes)}
            if not {"store_jobs", "usage_ledger"} <= tables:
                return commit(self, writes, returning)
            # Only the terminal failure after an intervening erase can
            # carry the charge alongside a job write once the save aborts.
            visits.append({"keep": 0, "fail": -1}[phase_of(writes)])
        if len(visits) == 1:
            return refuse_sqlite_commit(self, commit, writes, returning)
        result = commit(self, writes, returning)
        if point == "read" and visits == [1, 1, 2]:
            assert self.committed
            raise RuntimeError("synthetic post-commit interruption")
        return result

    def backoff(_: float) -> float:
        if point != "read" and visits == [0] and not changed:
            assert not usage(site) and stored(site, ident)["done"] == 0
            changed.append(point)
            if point == "erasure":
                sample.erase()
            else:
                raise RuntimeError("synthetic interrupted backoff")
        return 0

    with monkeypatch.context() as patch:
        patch.setattr(_decisions, "_APPEND_BATCH", 1)
        patch.setattr(database.ids, "jitter", backoff)
        patch.setattr(database.SqliteSession, "commit_with", refuse)
        if point == "erasure":
            result = advance(site, ident, key, who=sample.headers)
            assert result.status_code == 200 and result.json()["state"] == "failed"
        else:
            with pytest.raises(InternalError, match="RuntimeError"):
                advance(site, ident, key, who=sample.headers)
    assert visits == {"read": [1, 1, 2, 3], "erasure": [0, -1], "cancel": [0]}[point]
    assert stored(site, ident)["done"] == 0 and not reports(site)
    check(sample, before, calls, 3)
