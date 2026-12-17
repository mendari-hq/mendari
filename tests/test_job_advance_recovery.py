# SPDX-License-Identifier: Apache-2.0
"""Real and simulated lost write counts at the separate job transactions."""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import Context
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mendari import Decision
from mendari.core import failpoints
from mendari.core.agent_store import StoreError
from mendari.core.db import Session
from mendari.core.idempotency import IdempotencyKeys, claimed
from mendari.errors import OutOfTime, StoreBusy
from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore
from mendari.server.security_log import InternalError
from tests.conftest import member, postgres_target
from tests.support import round_trips
from tests.test_idempotency import pooled_database
from tests.test_improvement_accounting import meter
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_job_advance_replay import PAID, advance, job, keys, reports, same, stored, usage
from tests.test_record_write import cut
from tests.test_store_admin_retry import KEY, REPLAY
from tests.test_store_improvement import _author_reader, _build, _corrected, _draft
from tests.test_store_uploads import ORG_A, Store, store_world
from tests.test_store_uploads import world as world


def phase_of(writes: Any) -> str:
    effects = {write.table: write for write in getattr(writes, "writes", writes)}
    if "eval_reports" in effects:
        return "finish"
    if "store_jobs" in effects:
        fields = effects["store_jobs"].columns
        if "error" in fields:  # it empties the lines too
            return "fail"
        if "lines" in fields:
            return "keep"
        return "claim" if "state" in fields else "release"
    return "elsewhere"


def interrupt_at(
    monkeypatch: pytest.MonkeyPatch, world: Store, phase: str, fault: str
) -> list[str]:
    with world.db._db.snapshot() as opened:
        session = type(opened)
    original = session.commit_with
    seen: list[str] = []

    def interrupt(self: Session, writes: Any, returning: str) -> Any:
        stop = phase_of(writes) == phase and not seen and claimed() is not None
        if stop and fault == "before":
            seen.append(phase)
            raise StoreBusy("connection")
        answer = original(self, writes, returning)
        if stop:
            seen.append(phase)
            assert self.committed
            if fault == "after":
                raise StoreBusy("connection")
            self.counts = None
            self.fenced = False
        return answer

    monkeypatch.setattr(session, "commit_with", interrupt)
    return seen


def prepare(phase: str, patch: pytest.MonkeyPatch) -> None:
    if phase == "fail":

        def missing(*args: Any, **kw: Any) -> None:
            raise StoreError("synthetic job error", 409)

        patch.setattr(JobStore, "_agent", missing)
    elif phase == "release":

        def pause(*args: Any, **kw: Any) -> Any:
            return store_jobs._Slice(
                None, PAID, 30, ended=OutOfTime("row"), under_way=True, paid=True
            )

        patch.setattr(JobStore, "_slice", pause)


@pytest.mark.parametrize("phase", ["claim", "keep", "release", "fail", "finish"])
@pytest.mark.parametrize("fault", ["missing", "after"])
def test_confirmed_writes_and_lost_counts_never_charge_twice(
    world: Store, monkeypatch: pytest.MonkeyPatch, phase: str, fault: str
) -> None:
    ident = job(world, 1)
    sent = meter(monkeypatch)
    prepare(phase, monkeypatch)
    interrupted = interrupt_at(monkeypatch, world, phase, fault)
    first = advance(world, ident)
    assert interrupted == [phase]
    expected = 503 if phase == "release" else 200
    assert first.status_code == expected, first.text
    if phase == "release":
        assert first.json()["paid_again"] and "retry-after" not in first.headers
    else:
        assert first.json()["state"] == ("failed" if phase == "fail" else "done")
    same(first, advance(world, ident), expected)
    assert usage(world) == int(phase != "fail")
    assert reports(world) == len(sent) == int(phase not in ("fail", "release"))
    assert world.db.verify()["ok"]


@pytest.mark.parametrize("phase", ["claim", "keep", "finish", "fail", "release"])
def test_a_known_abort_does_not_start_a_second_step(
    world: Store, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    ident = job(world, 1)
    sent = meter(monkeypatch)
    prepare(phase, monkeypatch)
    interrupted = interrupt_at(monkeypatch, world, phase, "before")
    first = advance(world, ident)
    assert interrupted == [phase]
    if phase == "keep":
        assert first.status_code == 200
    elif phase == "release":
        assert first.status_code == 503
        assert "retry-after" not in first.headers
        assert stored(world, ident)["done"] == 0
        assert keys(world)[0]["state"] != "released"
        return
    else:
        assert first.status_code == 503
        first = advance(world, ident)
    assert first.status_code == 200, first.text
    assert first.json()["state"] == ("failed" if phase == "fail" else "done")
    assert reports(world) == usage(world) == len(sent) == int(phase != "fail")
    assert world.db.verify()["ok"]


@pytest.mark.parametrize("phase", ["claim", "keep", "finish"])
@pytest.mark.parametrize("missing", [False, True])
def test_an_unreadable_witness_never_gives_back_or_repeats_an_uncertain_step(
    world: Store, monkeypatch: pytest.MonkeyPatch, phase: str, missing: bool
) -> None:
    ident = job(world, 1)
    sent = meter(monkeypatch)
    interrupted = interrupt_at(monkeypatch, world, phase, "missing")
    lookup = IdempotencyKeys.look_up
    checks = []

    def busy(self: IdempotencyKeys, *args: Any) -> Any:
        if interrupted:
            checks.append(True)
            if missing:
                return None
            raise StoreBusy("connection")
        return lookup(self, *args)

    with monkeypatch.context() as patch:
        patch.setattr(IdempotencyKeys, "look_up", busy)
        first = advance(world, ident)
    assert checks and first.status_code == 503 and "retry-after" not in first.headers, first.text
    (row,) = keys(world)
    assert row["state"] == ("committed" if phase == "finish" else "reserved")
    assert len(sent) == usage(world) == int(phase != "claim")
    second = advance(world, ident)
    if phase == "finish":
        assert second.status_code == 200 and second.headers[REPLAY] == "true"
    else:
        assert second.status_code == 409
    assert len(sent) == usage(world) == int(phase != "claim")


def test_after_an_unknown_crash_the_same_key_cannot_auto_confirm_its_own_paid_work(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world, 1)
    sent = meter(monkeypatch)

    def crashed(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("synthetic interruption before settlement")

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_keep", crashed)
        with pytest.raises(InternalError, match="RuntimeError"):
            advance(world, ident, pay=True)
    (row,) = keys(world)
    assert row["state"] == "reserved" and len(sent) == 1
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE idempotency_keys SET lease_until=0")
        db.all("UPDATE store_jobs SET claimed_until='2020-01-01T00:00:00+00:00'")
    original = advance(world, ident, pay=True)
    assert original.status_code in (409, 503) and "retry-after" not in original.headers
    for key in (None, "no-consent"):
        refused = advance(world, ident, key)
        assert refused.status_code == 503 and refused.json()["paid_again"]
    assert len(sent) == 1
    assert advance(world, ident, "another-press", pay=True).json()["state"] == "done"
    assert len(sent) == 2 and reports(world) == 1


def test_an_unsettled_last_save_with_a_changed_prefix_cannot_publish_a_report(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world, 1)
    with monkeypatch.context() as patch:
        interrupted = interrupt_at(patch, world, "finish", "before")
        assert advance(world, ident).status_code == 503 and interrupted
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE store_jobs SET latencies='[1000]' WHERE id=?", (ident,))
    response = advance(world, ident)
    assert response.status_code in (409, 410) and "retry-after" not in response.headers
    assert not reports(world) and stored(world, ident)["state"] == "running"


def test_a_separate_read_commit_does_not_authorize_a_second_charge_or_clear_a_pause(
    sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = sample.create().json()["id"]
    sent = meter(monkeypatch)
    monkeypatch.setattr(store_jobs, "within_stop", lambda _: 0.0)

    def refused(*a: Any, **kw: Any) -> None:
        raise StoreBusy("lock")

    monkeypatch.setattr(type(sample.world.db), "chain_input_reads", refused)
    first = advance(sample.world, ident, who=sample.headers)
    assert (
        first.status_code == 503
        and first.json()["paid_again"]
        and "retry-after" not in first.headers
    )
    same(first, advance(sample.world, ident, who=sample.headers), 503)
    assert len(sent) == usage(sample.world) == len(sample.cases)
    assert stored(sample.world, ident)["done"] == 0 and reports(sample.world) == 0


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("phase", ["claim", "keep", "finish", "fail", "release", "read"])
def test_postgres_witnesses_each_commit_outside_the_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool, phase: str
) -> None:
    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(store_world)(url, tmp_path, monkeypatch) as site:
        who = None
        if phase == "read":
            source = reviewed(site)
            who = source.headers
            ident = source.create().json()["id"]
        else:
            ident = job(site, 1)
        prepare(phase, monkeypatch)
        sent = meter(monkeypatch)
        lost: list[int] = []
        lose = cut(completed=True, url=url, pids=lost)

        def after_submit(name: str, context: Mapping[str, Any]) -> None:
            db = context["session"]
            if lost or claimed() is None:
                return
            sql = db.last_sql
            if phase == "read":
                staged = db.staged.get("audit_events")
                if staged and staged[2][0]["event"] == "input.read":
                    lose(name, context)
                return
            if "store_jobs" not in sql or "idempotency_keys" not in sql:
                return
            matched = {
                "claim": "state" in sql
                and "claimed_until" in sql
                and "lines" not in sql
                and "error" not in sql
                and "usage_ledger" not in sql,
                "keep": "lines" in sql and "eval_reports" not in sql,
                "finish": "eval_reports" in sql,
                "fail": "error" in sql,
                "release": "lines" not in sql and "usage_ledger" in sql,
            }
            if matched[phase]:
                lose(name, context)

        with failpoints.install({"db.commit.sent": after_submit}):
            first = advance(site, ident, who=who)
        assert len(lost) == 1, first.text
        assert first.status_code == (503 if phase == "release" else 200), first.text
        same(first, advance(site, ident, who=who), first.status_code)
        assert usage(site) == len(sent) + int(phase == "release")
        assert reports(site) == int(phase not in ("release", "fail"))
        assert site.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("phase", ["keep", "finish", "fail", "release"])
def test_a_committed_postgres_transaction_can_contain_only_the_losing_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool, phase: str
) -> None:
    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(store_world)(url, tmp_path, monkeypatch) as site:
        ident = job(site, 1)
        sent = meter(monkeypatch)
        if phase == "release":
            prepare(phase, monkeypatch)
        if phase == "fail":
            run = JobStore._slice

            def denied(self: JobStore, *args: Any, **kw: Any) -> Any:
                return replace(run(self, *args, **kw), denied=StoreError("synthetic denial", 409))

            monkeypatch.setattr(JobStore, "_slice", denied)
        method = "_" + phase
        original = getattr(JobStore, method)

        def displace(self: JobStore, *args: Any, **kw: Any) -> Any:
            owner = claimed()
            assert owner
            with self.store._db.session(exclusive=False) as db:
                db.all("UPDATE idempotency_keys SET lease_until=0")
            assert owner.keys.take_over(owner.scope, owner.key_hash, lease_s=300)
            return original(self, *args, **kw)

        monkeypatch.setattr(JobStore, method, displace)
        lost: list[int] = []
        lose = cut(completed=True, url=url, pids=lost)

        def after_submit(name: str, context: Mapping[str, Any]) -> None:
            sql = context["session"].last_sql
            if (
                not lost
                and claimed()
                and "store_jobs" in sql
                and ("usage_ledger" in sql or "eval_reports" in sql)
                and (("eval_reports" in sql) == (phase == "finish"))
            ):
                lose(name, context)

        with failpoints.install({"db.commit.sent": after_submit}):
            reply = advance(site, ident)
        assert len(lost) == 1
        assert reply.status_code in (409, 503) and REPLAY not in reply.headers, reply.text
        assert keys(site)[0]["state"] == "reserved"
        assert stored(site, ident)["done"] == int(phase == "finish")
        assert reports(site) == 0 and len(sent) + int(phase == "release") == usage(site) == 1
        assert stored(site, ident)["state"] == "running"
        assert site.db.verify()["ok"]


def reviewed(site: Store) -> Sample:
    cases = _corrected(site)
    who = _author_reader(site)
    version = _draft(site, who)
    dataset = _build(site, who, version).json()["id"]
    return Sample(site, who, dataset, version, cases)


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("protected", [False, True])
def test_cost_in_the_preexisting_lock_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool, protected: bool
) -> None:
    # Fix the synthetic latency so comparing statement bytes cannot measure
    # the machine's load rather than the guard.
    decide = Decision.decide

    def timed(self: Decision, *args: Any, **kw: Any) -> Any:
        return replace(decide(self, *args, **kw), latency_ms=10)

    monkeypatch.setattr(Decision, "decide", timed)
    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(store_world)(url, tmp_path, monkeypatch) as site:
        source = reviewed(site) if protected else None
        who = source.headers if source else None
        trips = round_trips.install()
        try:
            for keyed in (False, True):
                if source:
                    ident = source.create().json()["id"]
                else:
                    ident = job(site, 3, name="sample-" + str(int(keyed)))
                with trips.measure() as measured:
                    result = advance(site, ident, KEY if keyed else None, who=who)
                assert result.status_code == 200 and result.json()["state"] == "done", result.text
                phases = measured.exclusive
                assert len(phases) == (3 if protected else 1)
                assert all(s.statements == s.held_trips == 1 for s in phases)
                cost = {
                    "pooled": pooled,
                    "protected": protected,
                    "keyed": keyed,
                    "trips": measured.round_trips,
                    "held": [
                        {
                            "bytes": s.param_bytes,
                            "rows": s.rows_under_lock,
                            "params": s.most_parameters,
                            "site": s.key,
                            "shapes": dict(s.shapes),
                            "statements": s.statements,
                            "held_trips": s.held_trips,
                        }
                        for s in phases
                    ],
                }
                if keyed:
                    with trips.measure() as replay:
                        again = advance(site, ident, who=who)
                    same(result, again)
                    assert not replay.exclusive
                    cost["replay"] = replay.round_trips
                print("job-step-cost", json.dumps(cost))
        finally:
            round_trips.uninstall()


@pytest.mark.parametrize("phase", ["claim", "keep", "finish"])
def test_the_readback_must_name_the_exact_writer_before_any_dependent_work(
    world: Store, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    ident = job(world, 1)
    sent = meter(monkeypatch)
    interrupted = interrupt_at(monkeypatch, world, phase, "missing")
    lookup = IdempotencyKeys.look_up
    checked = []

    def unrelated(self: IdempotencyKeys, *args: Any) -> Any:
        result = lookup(self, *args)
        if interrupted and result:
            checked.append(result.generation)
            return replace(result, claim="replacement", state="reserved", status=None)
        return result

    monkeypatch.setattr(IdempotencyKeys, "look_up", unrelated)
    response = advance(world, ident)
    assert checked and response.status_code in (409, 410, 503), response.text
    assert REPLAY not in response.headers
    assert usage(world) == len(sent) == int(phase != "claim")
    assert reports(world) == int(phase == "finish")
    assert keys(world)[0]["state"] != "released"


def test_a_cut_between_the_last_save_and_report_cannot_run_the_slice_again(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world)
    sent = meter(monkeypatch)

    def crash(*args: Any, **kw: Any) -> None:
        raise RuntimeError("synthetic report interruption")

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_report", crash)
        with pytest.raises(InternalError, match="RuntimeError"):
            advance(world, ident)
    (row,) = keys(world)
    assert row["state"] == "reserved" and "report" in row["ids"].split()
    assert not reports(world) and usage(world) == 2
    assert advance(world, ident).status_code == 409
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE idempotency_keys SET lease_until=0")
    finished = advance(world, ident)
    assert finished.status_code == 200 and finished.json()["state"] == "done"
    same(finished, advance(world, ident))
    assert reports(world) == 1 and usage(world) == len(sent) == 2
    assert keys(world)[0]["ids"].split()[0] == row["ids"].split()[0]


def test_a_report_won_while_the_first_caller_prepares_the_ledger(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world)
    sent = meter(monkeypatch)
    finish = JobStore._finish
    winning = []

    def another(self: JobStore, *args: Any, **kw: Any) -> Any:
        if claimed():
            winning.append(Context().run(advance, world, ident, None))
        return finish(self, *args, **kw)

    monkeypatch.setattr(JobStore, "_finish", another)
    result = advance(world, ident)
    assert result.status_code == 200 and result.json() == winning[0].json(), result.text
    same(result, advance(world, ident))
    assert reports(world) == 1 and len(sent) == usage(world) == 2


@pytest.mark.parametrize("pooled", [False, True])
def test_postgres_late_nonfinal_witness_survives_a_second_author_finishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool
) -> None:
    """The current job alone cannot witness a particular earlier step."""
    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(store_world)(url, tmp_path, monkeypatch) as site:
        ident = job(site, 2)
        other = member(site.db, org=ORG_A, roles=["agent_author"], sub="colleague")
        sent = meter(monkeypatch)
        monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0)
        lost: list[int] = []
        lose = cut(completed=True, url=url, pids=lost)
        completed: list[Any] = []
        lookup = IdempotencyKeys.look_up

        def after_submit(name: str, context: Mapping[str, Any]) -> None:
            db = context["session"]
            if not lost and claimed() and "store_jobs" in db.last_sql and "lines" in db.last_sql:
                lose(name, context)

        def before_witness(self: IdempotencyKeys, *args: Any) -> Any:
            if lost and not completed and claimed():
                completed.append(Context().run(advance, site, ident, None, who=other))
            return lookup(self, *args)

        monkeypatch.setattr(IdempotencyKeys, "look_up", before_witness)
        with failpoints.install({"db.commit.sent": after_submit}):
            progress = advance(site, ident)
        assert len(lost) == len(completed) == 1
        assert completed[0].json()["state"] == "done" and completed[0].json()["done"] == 2
        assert progress.json()["state"] == "running" and progress.json()["done"] == 1
        assert progress.json()["report_id"] is None
        same(progress, advance(site, ident))
        assert len(sent) == usage(site) == 2 and reports(site) == 1
        assert site.db.verify(notes=True)["ok"]


def test_a_failed_save_that_cannot_also_save_a_paid_pause_is_never_safely_retryable(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world, 1)
    sent = meter(monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(store_jobs, "within_stop", lambda _: 0.0)

        def busy(*args: Any, **kwargs: Any) -> None:
            raise StoreBusy("row")

        patch.setattr(JobStore, "_keep", busy)
        lost = interrupt_at(patch, world, "release", "before")
        first = advance(world, ident)
    assert lost and first.status_code == 503 and "retry-after" not in first.headers
    assert first.json()["paid_again"]
    assert len(sent) == usage(world) == 1 and reports(world) == 0
    assert keys(world)[0]["state"] == "reserved"
    assert advance(world, ident).status_code == 409


def test_an_unavailable_answer_after_dispatch_must_not_release_the_working_step(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world, 1)
    sends = []

    def pending(*args: Any, **kwargs: Any) -> None:
        sends.append(True)
        raise StoreBusy("connection")

    monkeypatch.setattr(Decision, "decide", pending)
    first = advance(world, ident)
    assert first.status_code == 503 and "retry-after" not in first.headers
    assert keys(world)[0]["state"] == "reserved"
    assert advance(world, ident).status_code == 409
    assert len(sends) == 1 and stored(world, ident)["claimed_until"]


def test_an_unreadable_witness_of_the_job_claim_stops_before_dispatch(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world)
    sent = meter(monkeypatch)
    lost = interrupt_at(monkeypatch, world, "claim", "missing")
    lookup = IdempotencyKeys.look_up

    def moved(self: IdempotencyKeys, *args: Any) -> Any:
        result = lookup(self, *args)
        if lost:
            with world.db._db.session(exclusive=False) as db:
                db.all("UPDATE store_jobs SET claim='replacement' WHERE id=?", (ident,))
        return result

    monkeypatch.setattr(IdempotencyKeys, "look_up", moved)
    response = advance(world, ident)
    assert response.status_code == 503 and "retry-after" not in response.headers
    assert not sent and not usage(world) and not reports(world)
    assert stored(world, ident)["claim"] == "replacement"
    assert keys(world)[0]["state"] == "reserved"


@pytest.mark.parametrize("attempt", [1, 2])
def test_a_busy_dispatch_check_preserves_the_exact_prefix_and_work(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, attempt: int
) -> None:
    from mendari.evals import _job_steps

    site = sample.world
    ident = sample.create().json()["id"]
    sent = meter(monkeypatch)
    checks = 0
    allowed = _job_steps.Step.check_dispatch

    def busy(self: _job_steps.Step) -> None:
        nonlocal checks
        checks += 1
        if checks == attempt:
            raise StoreBusy("connection")
        allowed(self)

    with monkeypatch.context() as patch:
        patch.setattr(_job_steps.Step, "check_dispatch", busy)
        result = advance(site, ident, who=sample.headers)
    assert result.status_code == 503 and "retry-after" in result.headers
    assert len(sent) == usage(site) == stored(site, ident)["done"] == attempt - 1
    (before,) = keys(site)
    if attempt == 1:
        assert before["state"] == "released"
        completed = advance(site, ident, who=sample.headers)
        assert completed.json()["state"] == "done"
        assert keys(site)[0]["ids"].split()[0] == before["ids"].split()[0]
    else:
        assert before["state"] == "committed"
        same(result, advance(site, ident, who=sample.headers), 503)
        assert advance(site, ident, "new-step", who=sample.headers).json()["state"] == "done"
    assert len(sent) == usage(site) == len(sample.cases) and reports(site) == 1


@pytest.mark.parametrize("after", ["moved", "finished"])
def test_a_report_handoff_checks_the_exact_last_save_before_preparing_any_figures(
    world: Store, monkeypatch: pytest.MonkeyPatch, after: str
) -> None:
    ident = job(world)
    report = JobStore._report
    sent = meter(monkeypatch)
    earlier = []

    def changed(self: JobStore, *args: Any, **kw: Any) -> Any:
        if claimed():
            if after == "moved":
                with self.store._db.session(exclusive=False) as db:
                    db.all("UPDATE store_jobs SET latencies='[991,992]' WHERE id=?", (ident,))
            else:
                earlier.append(Context().run(advance, world, ident, None))
        return report(self, *args, **kw)

    monkeypatch.setattr(JobStore, "_report", changed)
    result = advance(world, ident)
    if after == "moved":
        assert result.status_code == 409 and "retry-after" not in result.headers
        assert stored(world, ident)["state"] == "running" and not reports(world)
    else:
        assert result.status_code == 200 and result.json() == earlier[0].json()
        same(result, advance(world, ident))
        assert reports(world) == 1
    assert usage(world) == len(sent) == 2


def test_a_delayed_failure_cannot_replace_another_callers_finished_report(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world, 1)
    original = JobStore._finish
    other = []

    def rejected(self: JobStore, *args: Any, **kw: Any) -> Any:
        if claimed():
            other.append(Context().run(advance, world, ident, None))
            raise StoreError("a stale report worker failed", 409)
        return original(self, *args, **kw)

    monkeypatch.setattr(JobStore, "_finish", rejected)
    result = advance(world, ident)
    assert result.status_code == 200 and result.json() == other[0].json()
    same(result, advance(world, ident))
    assert reports(world) == 1 and world.db.verify()["ok"]


@pytest.mark.parametrize("later", ["held", "finished"])
def test_a_replacement_key_can_only_observe_a_displaced_step(
    world: Store, monkeypatch: pytest.MonkeyPatch, later: str
) -> None:
    ident = job(world, 1)
    sent = meter(monkeypatch)

    def interrupted(*args: Any, **kw: Any) -> None:
        raise RuntimeError("synthetic dispatch interruption")

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_keep", interrupted)
        with pytest.raises(InternalError):
            advance(world, ident)
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE idempotency_keys SET lease_until=0")
        if later == "finished":
            db.all("UPDATE store_jobs SET claimed_until='2020-01-01T00:00:00+00:00'")
    if later == "finished":
        assert advance(world, ident, None, pay=True).json()["state"] == "done"
    observed = advance(world, ident)
    assert observed.status_code == 200, observed.text
    if later == "held":
        assert observed.json()["held"] and observed.json()["lost"] == 0
    else:
        assert observed.json()["state"] == "done"
    same(observed, advance(world, ident))
    assert len(sent) == (2 if later == "finished" else 1)


@pytest.mark.parametrize("pooled", [False, True])
def test_postgres_a_revoked_reader_cannot_finish_but_another_author_can(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool
) -> None:
    """A role change after the last save fences the report and even its historical replay."""
    from tests.test_improvement_accounting import reads

    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(store_world)(url, tmp_path, monkeypatch) as site:
        source = reviewed(site)
        ident = source.create().json()["id"]
        colleague = member(site.db, org=ORG_A, roles=["agent_author", "reviewer"], sub="new-reader")
        before = reads(source)
        sent = meter(monkeypatch)
        original = JobStore._finish
        memberships: list[str] = []

        def revoke(self: JobStore, *args: Any, **kw: Any) -> Any:
            current = claimed()
            assert current
            chosen = self.store.membership_in_force(current.scope.principal, ORG_A)
            assert chosen
            memberships.append(chosen["id"])
            Context().run(
                site.db.set_membership_roles,
                chosen["id"],
                ["agent_author"],
                org=ORG_A,
                changed_by="test",
            )
            return original(self, *args, **kw)

        with monkeypatch.context() as patch:
            patch.setattr(JobStore, "_finish", revoke)
            denied = advance(site, ident, who=source.headers)
        assert denied.status_code == 403 and not reports(site)
        (row,) = keys(site)
        assert row["state"] == "reserved" and "report" in row["ids"].split()
        assert stored(site, ident)["done"] == len(source.cases)
        assert advance(site, ident, who=source.headers).status_code == 403
        winner = advance(site, ident, "new-key", who=colleague)
        assert winner.status_code == 200 and winner.json()["state"] == "done"
        with site.db._db.session(exclusive=False) as db:
            db.all("UPDATE idempotency_keys SET lease_until=0 WHERE state='reserved'")
        assert advance(site, ident, who=source.headers).status_code == 403
        site.db.set_membership_roles(
            memberships[0], ["agent_author", "reviewer"], org=ORG_A, changed_by="test"
        )
        claimed_result = advance(site, ident, who=source.headers)
        assert claimed_result.status_code == 200 and claimed_result.json() == winner.json()
        same(claimed_result, advance(site, ident, who=source.headers))
        source.erase()
        assert advance(site, ident, who=source.headers).status_code == 410
        assert advance(site, ident, "new-key", who=colleague).status_code == 410
        assert len(sent) == usage(site) == reads(source) - before == len(source.cases)
        assert reports(site) == 1 and site.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("lost", [0, 2])
def test_the_release_loser_preserves_its_actual_case_count_and_usage(
    world: Store, monkeypatch: pytest.MonkeyPatch, lost: int
) -> None:
    """Even the fallback after a busy save can lose the job before writing the pause."""
    from tests.test_job_held import given_back, held_by_another_call

    ident = job(world, 2)
    save = JobStore._release
    sent = meter(monkeypatch)

    def busy(*args: Any, **kw: Any) -> None:
        raise StoreBusy("lock")

    def lost_claim(self: JobStore, *a: Any, **kw: Any) -> Any:
        held_by_another_call(world, ident)
        return save(self, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_release", lost_claim)
        if lost:
            patch.setattr(store_jobs, "within_stop", lambda _: 0.0)
            patch.setattr(JobStore, "_keep", busy)
        else:
            prepare("release", patch)
        result = advance(world, ident)
    assert result.status_code == 200 and result.json()["lost"] == lost and result.json()["held"]
    assert stored(world, ident)["claim"] == "another-call"
    assert usage(world) == (len(sent) if lost else 1)
    given_back(world, ident)
    assert advance(world, ident, None).json()["state"] == "done"
    same(result, advance(world, ident))
    assert usage(world) == len(sent) + int(not lost)


def test_a_verified_later_report_still_cannot_replace_this_handoffs_saved_prefix(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world, 1)
    with monkeypatch.context() as patch:
        cut_after_progress = interrupt_at(patch, world, "finish", "before")
        assert advance(world, ident).status_code == 503 and cut_after_progress
    with world.db._db.session(exclusive=False) as db:
        db.all("UPDATE store_jobs SET latencies='[1001]' WHERE id=?", (ident,))
    assert advance(world, ident, None).json()["state"] == "done"
    refused = advance(world, ident)
    assert refused.status_code == 409 and "retry-after" not in refused.headers
    assert reports(world) == 1 and keys(world)[0]["state"] == "released"
