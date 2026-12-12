# SPDX-License-Identifier: Apache-2.0
"""A confirmation covers only its own paid pause. No automatic reuse after an interruption."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from mendari import Decision, retrying
from mendari.client import CallFailed, Client
from mendari.errors import AccountRefused, MendariError, OutOfTime, StoreBusy
from mendari.evals import store_jobs
from mendari.evals.store_jobs import JobStore
from tests.support.registry import HTTPS
from tests.test_improvement_accounting import meter, reads
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_job_advance_recovery import interrupt_at
from tests.test_job_advance_replay import PAID, WAIT, advance, job, reports, stored, usage
from tests.test_store_admin_retry import KEY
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
