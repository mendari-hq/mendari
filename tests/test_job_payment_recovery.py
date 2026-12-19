# SPDX-License-Identifier: Apache-2.0
"""A confirmation covers only its own paid pause. No automatic reuse after an interruption."""

from __future__ import annotations

from asyncio import CancelledError
from contextvars import Context
from typing import Any

import httpx
import pytest

from mendari import Decision, retrying
from mendari.client import CallFailed, Client
from mendari.core import tenancy
from mendari.errors import AccountRefused, EvaluationUnrecorded, MendariError, OutOfTime, StoreBusy
from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore
from mendari.providers.rules import RulesProvider
from mendari.server.security_log import InternalError
from tests.support.registry import HTTPS
from tests.test_improvement_accounting import library, meter, reads
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_job_advance_recovery import interrupt_at, phase_of
from tests.test_job_advance_replay import PAID, WAIT, advance, job, reports, stored, usage
from tests.test_store_admin_retry import KEY, REPLAY, agents
from tests.test_store_uploads import ORG_A, Store
from tests.test_store_uploads import world as world


def busy(*args: Any, **kwargs: Any) -> None:
    raise StoreBusy("statement")


def dropped(*args: Any, **kwargs: Any) -> Any:
    return store_jobs._Slice(None, PAID, 30, ended=OutOfTime("row"), under_way=True, paid=True)


@pytest.mark.parametrize("busy_terminal", [True, False])
@pytest.mark.parametrize("reviewed", [True, False])
def test_an_error_after_one_billed_reply_retains_usage_even_if_failure_cannot_commit(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, busy_terminal: bool, reviewed: bool
) -> None:
    site = sample.world
    ident = sample.create().json()["id"] if reviewed else job(site)
    before = reads(sample)
    sent = meter(monkeypatch)
    decide = Decision.decide

    def second(*args: Any, **kw: Any) -> Any:
        if sent:
            raise MendariError("synthetic case failure")
        return decide(*args, **kw)

    monkeypatch.setattr(Decision, "decide", second)
    with monkeypatch.context() as patch:
        if busy_terminal:
            patch.setattr(JobStore, "_fail", busy)
        first = advance(site, ident, who=sample.headers)
    assert len(sent) == usage(site) == 1 and reports(site) == 0
    assert reads(sample) - before == (2 if reviewed else 0)
    if busy_terminal:
        assert first.status_code == 503 and "retry-after" not in first.headers
        assert first.json()["paid_again"] and first.json()["pause"]
        assert stored(site, ident)["claim"].startswith("paused:")
        assert advance(site, ident, who=sample.headers).json()["paid_again"]
        assert advance(site, ident, key="other", who=sample.headers).json()["paid_again"]
    else:
        assert first.status_code == 200 and first.json()["state"] == "failed"
        assert advance(site, ident, who=sample.headers).json()["state"] == "failed"
    assert len(sent) == usage(site) == 1 and site.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("short", [True, False])
def test_an_unkeyed_confirmation_that_does_no_work_preserves_the_prior_pause(
    world: Store, monkeypatch: pytest.MonkeyPatch, short: bool
) -> None:
    ident = job(world, 1)
    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_slice", dropped)
        first = advance(world, ident)
    marker = first.json()["pause"]
    assert marker and usage(world) == 1

    def empty(*a: Any, **kw: Any) -> Any:
        if short:
            return store_jobs._Slice(None, {}, 30, short_s=42)
        return store_jobs._Slice(None, {}, 30, ended=AccountRefused("rate_limited", turned=WAIT))

    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_slice", empty)
        refused = advance(world, ident, None, pay=True)
        assert refused.status_code == (200 if short else 429)
    before = stored(world, ident)
    later = advance(world, ident, "poll")
    assert later.status_code == 503 and later.json()["pause"] == marker
    assert later.json()["paid_again"] and "retry-after" not in later.headers
    assert usage(world) == 1 and stored(world, ident) == before and reports(world) == 0


def test_a_lost_paid_pause_and_usage_record_does_not_claim_the_call_was_counted(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world, 1)
    monkeypatch.setattr(JobStore, "_slice", dropped)
    interrupted = interrupt_at(monkeypatch, world, "release", "before")
    monkeypatch.setattr(type(world.db), "add_usage", busy)
    response = advance(world, ident)
    assert interrupted and response.status_code == 503 and "retry-after" not in response.headers
    assert "could not be counted" in response.json()["detail"]
    assert response.json()["paid_again"] and "pause" not in response.json()
    assert usage(world) == 0
    assert advance(world, ident).status_code == 409


def test_the_sdk_cannot_retry_consent_without_the_pause_it_was_given() -> None:
    calls = []

    def transport(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={})

    with (
        Client(
            HTTPS,
            session_cookie="__Host-mendari_session=" + "X" * 32,
            organization=ORG_A,
            transport=httpx.MockTransport(transport),
        ) as client,
        pytest.raises(ValueError, match="pause"),
    ):
        client.advance_job("job", pay_again=True, key=KEY)
    assert not calls


@pytest.mark.parametrize(
    "status,settled,wait",
    [(503, True, "1"), (429, True, "7200"), (429, False, "1800"), (409, False, None)],
)
def test_a_job_client_can_distinguish_a_new_step_from_a_pending_key(
    monkeypatch: pytest.MonkeyPatch, status: int, settled: bool, wait: str | None
) -> None:
    def transport(request: httpx.Request) -> httpx.Response:
        headings = {}
        if settled:
            headings["Mendari-Job-Step"] = "settled"
        if wait is not None:
            headings["Retry-After"] = wait
        return httpx.Response(status, headers=headings, json={"detail": "synthetic"})

    monkeypatch.setattr(retrying, "_pause", lambda _: pytest.fail("unexpected retry"))
    # The client's clock stands still: its tenth of a second is too short for any wait named
    # here, and never runs out under the one answer.
    monkeypatch.setattr(retrying, "_now", lambda: 0.0)
    with (
        Client(
            HTTPS,
            session_cookie="__Host-mendari_session=" + "X" * 32,
            organization=ORG_A,
            transport=httpx.MockTransport(transport),
            deadline_s=0.1,
        ) as client,
        pytest.raises(CallFailed) as refusal,
    ):
        client.advance_job("job", key=KEY)
    result = refusal.value.answer
    assert result.job_step_settled is settled
    assert result.retry_after_s == (int(wait) if wait is not None else None)


@pytest.mark.parametrize("missing_ledger", [False, True])
def test_unavailable_mid_case_retains_the_partial_meter_and_attempted_input_receipts(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, missing_ledger: bool
) -> None:
    from mendari.providers.base import RUN

    site = sample.world
    ident = sample.create().json()["id"]
    original_reads = reads(sample)
    calls = meter(monkeypatch)
    first = Decision.decide

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        if not calls:
            return first(*args, **kwargs)
        live = RUN.get()
        assert live and live.measured
        live.measured.call("llm")
        live.measured.answered("llm", 7, 3, 0.001)
        raise StoreBusy("statement")

    monkeypatch.setattr(Decision, "decide", interrupted)
    if missing_ledger:
        monkeypatch.setattr(type(site.db), "add_usage", busy)
    reply = advance(site, ident, who=sample.headers)
    assert reply.status_code == 503 and "retry-after" not in reply.headers
    assert reads(sample) - original_reads == 2
    assert usage(site) == (0 if missing_ledger else 2)
    if missing_ledger:
        assert "could not be counted" in reply.json()["detail"] and reply.json()["paid_again"]
    else:
        assert reply.json()["error"] == "PartlyDone"
    assert advance(site, ident, who=sample.headers).status_code == 409
    assert (
        stored(site, ident)["done"] == 0 and reports(site) == 0 and site.db.verify(notes=True)["ok"]
    )


def expire(world: Store, job_id: str) -> None:
    with world.db._db.session(exclusive=False) as session:
        session.all(
            "UPDATE store_jobs SET claimed_until='2020-01-01T00:00:00+00:00' WHERE id=?", (job_id,)
        )


def test_unkeyed_interruption_after_a_billed_case_retains_the_charge_and_pause(
    world: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = job(world)
    calls = meter(monkeypatch)
    original = Decision.decide

    def interrupted(*a: Any, **kw: Any) -> Any:
        if calls:
            raise StoreBusy("connection")
        return original(*a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Decision, "decide", interrupted)
        refusal = advance(world, job_id, None)
    assert refusal.status_code == 503 and "retry-after" not in refusal.headers
    assert len(calls) == usage(world) == 1
    expire(world, job_id)
    observed = advance(world, job_id, "next")
    assert observed.status_code == 503 and observed.json()["paid_again"]
    assert len(calls) == usage(world) == 1 and reports(world) == 0


def test_an_unkeyed_unrecorded_charge_requires_fresh_consent_on_another_client(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = job(world)
    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_slice", dropped)
        patch.setattr(type(world.db), "add_usage", busy)
        patch.setattr(JobStore, "_release", lambda *args, **kwargs: None)
        response = advance(world, job_id, None)
    assert response.status_code == 503 and response.json()["paid_again"] and usage(world) == 0
    assert "could not be counted" in response.json()["detail"]
    sent = meter(monkeypatch)
    expire(world, job_id)
    pause = advance(world, job_id, "later")
    assert pause.status_code == 503 and pause.json()["paid_again"] and pause.json()["pause"]
    assert not sent and usage(world) == reports(world) == 0


def test_the_first_possible_remote_send_requires_a_durable_claim(
    world: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mendari.evals import _job_steps

    job_id = job(world, 1)
    seen = []

    def remote_case(*args: Any, **kwargs: Any) -> None:
        seen.append(stored(world, job_id)["claim"])
        raise StoreBusy("connection")

    monkeypatch.setattr(Decision, "is_remote", property(lambda self: True))
    monkeypatch.setattr(Decision, "decide", remote_case)
    response = advance(world, job_id, None)
    assert len(seen) == 1 and seen[0].startswith(_job_steps.ACTIVE)
    assert response.status_code == 503 and "retry-after" not in response.headers
    expire(world, job_id)
    assert advance(world, job_id, None).json()["paid_again"]
    assert len(seen) == 1 and not usage(world)


@pytest.mark.parametrize("fault", ["before", "lost-count", "superseded"])
def test_an_unconfirmed_initial_claim_never_authorizes_dispatch(
    world: Store, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    job_id = job(world, 1)
    with world.db._db.snapshot() as opened:
        session = type(opened)
    commit = session.commit_with
    seen: list[str] = []

    def cut(self: Any, writes: Any, returning: str) -> Any:
        if phase_of(writes) != "claim" or seen:
            return commit(self, writes, returning)
        seen.append("claim")
        if fault == "before":
            raise StoreBusy("statement")
        answer = commit(self, writes, returning)
        assert self.committed
        self.counts = None
        return answer

    release = JobStore._release

    def supersede(self: JobStore, *args: Any, **kwargs: Any) -> Any:
        with world.db._db.session(exclusive=False) as db:
            db.all("UPDATE store_jobs SET claim='successor' WHERE id=?", (job_id,))
        return release(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Decision, "is_remote", property(lambda self: True))
        patch.setattr(Decision, "decide", lambda *a, **kw: pytest.fail("premature dispatch"))
        patch.setattr(session, "commit_with", cut)
        if fault == "superseded":
            patch.setattr(JobStore, "_release", supersede)
        response = advance(world, job_id, None)
    assert seen == ["claim"]
    assert response.status_code == 503 and not response.json().get("paid_again")
    assert usage(world) == 0
    if fault == "superseded":
        assert stored(world, job_id)["claim"] == "successor"
        assert advance(world, job_id, "poll").json()["held_s"] > 0
    else:
        assert stored(world, job_id)["claim"] is None
        assert advance(world, job_id, "retry").json()["state"] == "done"


@pytest.mark.parametrize("next_key", [None, "later"])
@pytest.mark.parametrize("point", ["returned", "partial", "slice"])
def test_an_unkeyed_custom_charge_is_protected_even_if_no_later_marker_can_commit(
    world: Store, monkeypatch: pytest.MonkeyPatch, point: str, next_key: str | None
) -> None:
    from mendari.evals import _job_steps
    from mendari.providers.base import RUN

    job_id = job(world, 2)
    with world.db._db.snapshot() as opened:
        session = type(opened)
    commit = session.commit_with
    dispatches: list[str] = []
    sent = meter(monkeypatch)
    decide = Decision.decide

    def unavailable(self: Any, writes: Any, returning: str) -> Any:
        if phase_of(writes) == "release":
            raise StoreBusy("statement")
        return commit(self, writes, returning)

    def interrupted(*args: Any, **kw: Any) -> Any:
        if sent:
            raise StoreBusy("row")
        dispatches.append(stored(world, job_id)["claim"])
        if point == "returned":
            return decide(*args, **kw)
        if point == "slice":
            return dropped()
        current = RUN.get()
        assert current and current.measured
        current.measured.call("llm")
        current.measured.answered("llm", 7, 3, 0.001)
        raise StoreBusy("row")

    with monkeypatch.context() as patch:
        patch.setattr(session, "commit_with", unavailable)
        if point == "slice":
            patch.setattr(JobStore, "_slice", interrupted)
        else:
            patch.setattr(Decision, "decide", interrupted)
        response = advance(world, job_id, None)
    assert len(dispatches) == 1 and dispatches[0].startswith(_job_steps.ACTIVE)
    assert response.status_code == 503 and "retry-after" not in response.headers
    assert usage(world) == 1 and reports(world) == 0
    expire(world, job_id)
    pause = advance(world, job_id, next_key)
    assert pause.status_code == 503 and pause.json()["paid_again"]
    assert usage(world) == 1 and reports(world) == 0 and stored(world, job_id)["done"] == 0


@pytest.mark.parametrize("key", [None, KEY])
def test_a_local_busy_interruption_never_requires_repayment(
    world: Store, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    ident = job(world, 1)
    with monkeypatch.context() as patch:
        patch.setattr(RulesProvider, "answer", busy)
        first = advance(world, ident, key)
    assert first.status_code == 503 and not first.json().get("paid_again")
    assert stored(world, ident)["claim"] is None
    assert advance(world, ident, "retry").json()["state"] == "done"
    assert not usage(world) and reports(world) == 1


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("lost_count", [False, True])
def test_a_reviewed_confirmation_without_a_send_restores_even_a_legacy_claim(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, legacy: bool, lost_count: bool
) -> None:
    world = sample.world
    ident = sample.create().json()["id"]
    owner = ("" if legacy else "reviewed:step:") + "a" * 32
    with world.db._db.session(exclusive=False) as db:
        db.all(
            "UPDATE store_jobs SET state='running', claim=?, claimed_until=? WHERE id=?",
            (owner, "2020-01-01T00:00:00+00:00", ident),
        )
        session = type(db)
    original = stored(world, ident)
    observed = advance(world, ident, "observer", who=sample.headers)
    assert observed.status_code == 503 and observed.json()["paid_again"]
    commit = session.commit_with
    missing: list[str] = []

    def lost(self: Any, writes: Any, returning: str) -> Any:
        value = commit(self, writes, returning)
        if phase_of(writes) == "claim":
            assert self.counts == [1] and self.committed
            self.counts = None
            missing.append("claim")
        return value

    with monkeypatch.context() as patch:
        if lost_count:
            patch.setattr(session, "commit_with", lost)
        patch.setattr(RulesProvider, "answer", busy)
        interrupted = advance(world, ident, None, pay=True, who=sample.headers)
    assert missing == (["claim"] if lost_count else [])
    assert interrupted.status_code == 503
    assert stored(world, ident) == original
    calls = meter(monkeypatch)
    again = advance(world, ident, "poll", who=sample.headers)
    assert again.status_code == 503 and again.json()["pause"] == observed.json()["pause"]
    assert not calls and not usage(world) and not reports(world)


def test_a_lost_local_claim_returns_its_own_settled_observation(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident = job(world, 1)
    owner = JobStore(
        agents(world),
        served=dict,
        decision_for=lambda agent, variants: Decision(
            agent, providers=dict(variants), origin_cap=False
        ),
    )
    original = RulesProvider.answer

    def successor() -> None:
        with tenancy.acting_for(ORG_A), monkeypatch.context() as patch:
            patch.setattr(RulesProvider, "answer", original)
            assert owner.advance(ORG_A, ident, pay_again=True)["state"] == "done"

    def interrupted(*a: Any, **kw: Any) -> None:
        expire(world, ident)
        Context().run(successor)
        raise StoreBusy("row")

    monkeypatch.setattr(RulesProvider, "answer", interrupted)
    first = advance(world, ident)
    before = stored(world, ident)
    second = advance(world, ident)
    assert first.status_code == second.status_code == 200
    assert second.headers[REPLAY] == "true" and first.json()["state"] == "done"
    assert first.json()["lost"] == second.json()["lost"] == 0
    assert stored(world, ident) == before and reports(world) == 1 and not usage(world)


@pytest.mark.parametrize("key", [None, KEY])
def test_a_provider_exception_preserves_earlier_usage_and_attempted_reads(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    world = sample.world
    ident = sample.create().json()["id"]
    prior_reads = reads(sample)
    calls = meter(monkeypatch)
    decide = Decision.decide

    def second(*a: Any, **kw: Any) -> Any:
        if calls:
            raise RuntimeError("synthetic custom provider interruption")
        return decide(*a, **kw)

    monkeypatch.setattr(Decision, "decide", second)
    with pytest.raises(InternalError, match="RuntimeError"):
        advance(world, ident, key, who=sample.headers)
    assert reads(sample) - prior_reads == 2
    assert usage(world) == len(calls) == 1 and not reports(world)
    expire(world, ident)
    again = advance(world, ident, "another", who=sample.headers)
    assert again.status_code == 503 and again.json()["paid_again"]
    assert usage(world) == len(calls) == 1 and world.db.verify(notes=True)["ok"]


@pytest.mark.parametrize("cancelled", [True, False])
@pytest.mark.parametrize("missing", [True, False])
def test_a_partial_meter_survives_exceptional_exit_and_a_lost_ledger_is_reported(
    sample: Sample, monkeypatch: pytest.MonkeyPatch, cancelled: bool, missing: bool
) -> None:
    from mendari.providers.base import RUN

    site = sample.world
    ident = sample.create().json()["id"]
    before = reads(sample)
    error = CancelledError if cancelled else RuntimeError

    def stop(*a: Any, **kw: Any) -> None:
        run = RUN.get()
        assert run and run.measured
        run.measured.call("agent")
        run.measured.answered("agent", 5, 2, 0.01)
        raise error("synthetic interruption")

    with monkeypatch.context() as patch:
        patch.setattr(Decision, "decide", stop)
        if missing:
            patch.setattr(type(site.db), "add_usage", busy)
        expected = EvaluationUnrecorded if missing and not cancelled else error
        with pytest.raises(expected) as caught:
            library(sample).advance(ORG_A, ident, reader="reader")
    if missing and cancelled:
        assert "could not be counted" in caught.value.__notes__[0]
    if missing and not cancelled:
        assert isinstance(caught.value, EvaluationUnrecorded)
        assert caught.value.paid_again and caught.value.calls_unkept == 1
    assert usage(site) == int(not missing) and reads(sample) - before == 1
    expire(site, ident)
    paused = advance(site, ident, "fresh", who=sample.headers)
    assert paused.status_code == 503 and paused.json()["paid_again"]
    assert (
        usage(site) == int(not missing) and not reports(site) and site.db.verify(notes=True)["ok"]
    )


@pytest.mark.parametrize("key", [None, KEY])
def test_an_interrupted_custom_decision_with_no_usage_report_stays_uncertain(
    world: Store, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    ident = job(world, 1)
    with monkeypatch.context() as patch:
        # No returned result or final transfer of the decision's meter.
        # Unlike a confirmed local refusal, an empty tally is inconclusive.
        patch.setattr(Decision, "decide", busy)
        first = advance(world, ident, key)
    assert first.status_code == 503 and "retry-after" not in first.headers
    assert stored(world, ident)["claimed_until"]
    expire(world, ident)
    paused = advance(world, ident, "retry")
    assert paused.status_code == 503 and paused.json()["paid_again"]
    assert not usage(world) and reports(world) == 0


@pytest.mark.parametrize("key", [None, KEY])
def test_a_local_failure_before_any_send_never_claims_payment(
    world: Store, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    job_id = job(world, 1)

    def refused(self: RulesProvider, *args: Any, **kwargs: Any) -> None:
        # Run the actual decision's finally block. An unreported custom
        # decision cannot establish a zero-send result by its type alone.
        assert not self.remote
        raise MendariError("local decision did not complete")

    monkeypatch.setattr(RulesProvider, "answer", refused)
    monkeypatch.setattr(JobStore, "_fail", busy)
    response = advance(world, job_id, key)
    assert response.status_code == 503 and not response.json().get("paid_again")
    assert usage(world) == 0 and stored(world, job_id)["claim"] is None


@pytest.mark.parametrize("key", [None, KEY])
def test_an_absent_meter_and_a_busy_failure_write_never_authorize_a_second_send(
    world: Store, monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    job_id = job(world, 1)
    sends = []

    def failed(*args: Any, **kwargs: Any) -> None:
        sends.append("dispatched")
        raise MendariError("custom result unavailable")

    monkeypatch.setattr(Decision, "decide", failed)
    with monkeypatch.context() as patch:
        patch.setattr(JobStore, "_fail", busy)
        response = advance(world, job_id, key)
    assert response.status_code == 503 and "retry-after" not in response.headers
    assert response.json()["paid_again"] and stored(world, job_id)["claim"]
    assert "may repeat paid work" in response.json()["detail"]
    assert "calls were paid" not in response.json()["detail"]
    if key is not None:
        replayed = advance(world, job_id, key)
        assert (
            replayed.headers[REPLAY] == "true"
            and replayed.json()["detail"] == response.json()["detail"]
        )
    again = advance(world, job_id, "poll")
    assert again.status_code == 503 and again.json()["paid_again"]
    assert again.json()["detail"] == response.json()["detail"]
    assert sends == ["dispatched"] and not usage(world) and not reports(world)


@pytest.mark.parametrize(
    ("error", "keyed"), [(RuntimeError, True), (RuntimeError, False), (CancelledError, False)]
)
@pytest.mark.parametrize(
    "point", ["ledger", "give-back", "before-save", "refresh", "all-cases", "commit", "after"]
)
def test_usage_passes_from_draws_to_the_save_exactly_once(
    sample: Sample,
    monkeypatch: pytest.MonkeyPatch,
    point: str,
    error: type[BaseException],
    keyed: bool,
) -> None:
    from mendari.core.agent_store import AgentStore
    from mendari.providers.base import METER, RUN, Meter

    site = sample.world
    ident = sample.create().json()["id"]
    before = reads(sample)
    answer = RulesProvider.answer
    calls: list[Meter] = []
    expected = len(sample.cases) if point == "all-cases" else 2

    def paid(self: RulesProvider, *a: Any, **kw: Any) -> Any:
        meter = METER.get()
        run = RUN.get()
        assert meter and run
        if not calls or calls[-1] is not meter:
            calls.append(meter)
            meter.call("agent")
            meter.answered("agent", 7, 3, 0.001)
            if len(calls) == 2 and point != "all-cases":
                run.mark(StoreBusy("row"))
        return answer(self, *a, **kw)

    def cut(*a: Any, **kw: Any) -> None:
        assert len(calls) == expected
        raise error("synthetic interruption")

    refresh = AgentStore.refresh_dataset

    def revalidate(self: AgentStore, *a: Any, **kw: Any) -> Any:
        if len(calls) == expected:
            cut()
        return refresh(self, *a, **kw)

    with site.db._db.snapshot() as opened:
        session = type(opened)
    commit = session.commit_with

    def interrupted(self: Any, writes: Any, returning: str) -> Any:
        if phase_of(writes) == "keep":
            if point == "after":
                commit(self, writes, returning)
                assert self.committed
            cut()
        return commit(self, writes, returning)

    with monkeypatch.context() as patch:
        patch.setattr(RulesProvider, "answer", paid)
        if point == "ledger":
            patch.setattr(store_jobs.ledgers, "build", cut)
        elif point == "give-back":
            patch.setattr(JobStore, "_give_back", cut)
        elif point == "before-save":
            patch.setattr(JobStore, "_keep", cut)
        elif point in ("refresh", "all-cases"):
            patch.setattr(AgentStore, "refresh_dataset", revalidate)
        else:
            patch.setattr(session, "commit_with", interrupted)
        if keyed:
            with pytest.raises(InternalError, match="RuntimeError"):
                advance(site, ident, KEY, who=sample.headers)
        else:
            with pytest.raises(error, match="synthetic interruption"):
                library(sample).advance(ORG_A, ident, reader="reader")
    assert len(calls) == usage(site) == reads(sample) - before == expected
    assert stored(site, ident)["done"] == int(point == "after") and reports(site) == 0
    expire(site, ident)
    paused = advance(site, ident, "next-step", who=sample.headers)
    assert paused.status_code == 503 and paused.json()["paid_again"]
    assert usage(site) == expected and site.db.verify(notes=True)["ok"]
