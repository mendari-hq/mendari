# SPDX-License-Identifier: Apache-2.0
"""Usage for live decisions that stop between a send and the record (ADR-0032).

On both databases, check what the decision actually kept, and count attempts to write
usage on its own. A claim's guard leaves usage unconditional even when it writes no
decision. A caller that lost the answer to COMMIT cannot infer rollback from an error.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from typing import Any

import httpx
import psycopg
import pytest

from mendari import Agent, AuditStore, CallBudget, Decision
from mendari.core import failpoints, idempotency, tenancy
from mendari.core.audit import StopsMoved
from mendari.core.db import PostgresBackend
from mendari.core.decision import APPROVAL_UNREAD, Basis, DecisionResult
from mendari.errors import DecisionUnrecorded, ProviderError, StoreBusy
from mendari.providers.base import METER, OVER_QUOTA, Metered, measuring
from tests.conftest import postgres_target
from tests.support.confidence_agents import REFILL, serve
from tests.test_idempotency import SCOPE, claim_of, hashed
from tests.test_provider_accounting import SCREEN, agent_reply, reply
from tests.test_record_write import cut
from tests.test_usage_counted_once import once
from tests.test_usage_ledger import gateway

PRICED = Metered(1, 1, 10, 5, 0.001)
SENT = Metered(1)


def standalone(store: AuditStore, monkeypatch: pytest.MonkeyPatch) -> list[Mapping[str, Metered]]:
    """Every attempt, including an empty or failed one, outside the record."""
    attempts: list[Mapping[str, Metered]] = []
    original = store.add_usage

    def add(purpose: str, usage: Mapping[str, Metered]) -> None:
        assert purpose == "decision"
        attempts.append(usage)
        original(purpose, usage)

    monkeypatch.setattr(store, "add_usage", add)
    return attempts


def ledger(store: AuditStore) -> dict[str, Metered]:
    rows = store.usage_ledger()
    assert all(row["purpose"] == "decision" for row in rows)
    assert len(rows) == len({row["provider_type"] for row in rows})
    return {
        row["provider_type"]: Metered(
            row["calls"],
            row["priced_calls"],
            row["input_tokens"],
            row["output_tokens"],
            row["cost_usd"] or 0.0,
        )
        for row in rows
    }


def at_record_commit(stage: str, fault: Exception) -> dict[str, failpoints.Action]:
    """Postgres commits reads too. Interrupt the decision's own write only, once."""
    recording = False

    def ready(name: str, context: Mapping[str, Any]) -> None:
        nonlocal recording
        if "INSERT INTO audit_events" in context["sql"]:
            recording = True

    def interrupt(name: str, context: Mapping[str, Any]) -> None:
        nonlocal recording
        if recording:
            recording = False
            raise fault

    return {"db.statement.before": ready, stage: interrupt}


@pytest.mark.parametrize("ordinary", [False, True], ids=["bug", "provider"])
@pytest.mark.parametrize(
    "stage",
    [
        "preflight",
        "upstream.provider.after",
        "make_answer",
        "next_slot",
        "decision.hold.after_read",
        "decision.record.before",
        "prepare",
        "rebuild",
        "db.commit.before",
        "db.commit.after",
        "decision.record.after",
    ],
)
def test_a_send_is_kept_once_and_an_unexpected_error_still_escapes(
    store: AuditStore,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    ordinary: bool,
) -> None:
    """Only an ordinary error *in* a slot is reduced to a failure in a recorded result."""
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return reply(request)

    gateway(monkeypatch, respond)
    subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
    attempts = standalone(store, monkeypatch)
    fault = ProviderError("invalid_response", "synthetic") if ordinary else RuntimeError("bug")

    def fail(*args: Any, **kwargs: Any) -> None:
        raise fault

    points: dict[str, failpoints.Action] = {}
    if stage in ("preflight", "make_answer"):
        monkeypatch.setattr(subject.providers["router"], stage, fail)
    elif stage == "next_slot":
        monkeypatch.setattr(subject.providers["screen"], "preflight", fail)
    elif stage == "prepare":
        monkeypatch.setattr(store, "_prepared", fail)
    elif stage == "rebuild":

        def move(*args: Any, **kwargs: Any) -> None:
            raise StopsMoved(hold="synthetic")

        monkeypatch.setattr(store, "record", move)
        monkeypatch.setattr(Basis, "moved", fail)
    elif stage.startswith("db.commit."):
        points = at_record_commit(stage, fault)
    else:
        points[stage] = once(failpoints.fail(fault))

    handled = ordinary and stage in (
        "preflight",
        "upstream.provider.after",
        "make_answer",
        "next_slot",
    )
    committed = handled or stage in ("decision.record.after", "db.commit.after")
    expected = (
        {}
        if stage == "preflight"
        else {"llm": SENT if stage == "upstream.provider.after" else PRICED}
    )
    with tenancy.acting_for("synthetic"), failpoints.install(points):
        if handled:
            result = subject(REFILL)
            assert set(result.errors.values()) == {"invalid_response"}
            assert result.usage == expected
            if expected:
                assert result.cost_usd == (None if expected["llm"] == SENT else 0.001)
                assert result.input_tokens == expected["llm"].input_tokens
        else:
            with pytest.raises(type(fault)) as caught:
                subject(REFILL)
            assert caught.value is fault
    assert METER.get() is None and OVER_QUOTA.get() is None
    assert len(requests) == int(bool(expected))
    assert len(store.query()) == int(committed)
    assert attempts == ([expected] if expected and not committed else [])
    assert ledger(store) == expected
    assert all(row["org"] == "synthetic" for row in store.usage_ledger())
    assert store.verify(notes=True)["ok"]


def test_a_later_bug_keeps_the_first_calls_price_and_the_unanswered_send(
    store: AuditStore, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway(monkeypatch, lambda request: reply(request, "destination"))
    calls = serve(monkeypatch, [ValueError("unexpected")])
    budget = CallBudget(store, {"llm": 1, "agent": 1}, org_limits={"agent": 1, "llm": 1})
    subject = Decision(
        triage_agent, providers={"router": "llm", "screen": "agent"}, store=store, budget=budget
    )
    attempts = standalone(store, monkeypatch)
    with pytest.raises(ValueError, match="unexpected"):
        subject(REFILL)
    assert len(calls) == store.usage("agent") == store.usage("llm") == 1
    assert store.org_usage("default") == {"agent": 1, "llm": 1}
    assert attempts == [{"llm": PRICED, "agent": SENT}]
    assert ledger(store) == attempts[0] and not store.query()
    assert {row["provider_type"]: row["cost_usd"] for row in store.usage_ledger()} == {
        "llm": 0.001,
        "agent": None,
    }


@pytest.mark.parametrize("outcome", ["busy", "lost"])
def test_failure_of_standalone_usage_never_retries_or_masks_the_original_bug(
    store: AuditStore, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    gateway(monkeypatch, reply)
    subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
    original = store.add_usage
    attempted = []

    def refuse(purpose: str, usage: Mapping[str, Metered]) -> None:
        attempted.append(usage)
        if outcome == "busy":
            raise StoreBusy("connection")
        original(purpose, usage)
        raise RuntimeError("reply lost")

    monkeypatch.setattr(store, "add_usage", refuse)
    bug = ValueError("original bug")
    with (
        failpoints.install({"decision.record.before": failpoints.fail(bug)}),
        pytest.raises(ValueError) as caught,
    ):
        subject(REFILL)
    assert caught.value is bug and caught.value.__cause__ is not None
    assert attempted == [{"llm": PRICED}]
    assert ledger(store) == ({} if outcome == "busy" else {"llm": PRICED})
    assert not store.query()


@pytest.mark.parametrize("after", ["commit", "record"])
def test_a_lost_busy_reply_on_the_last_try_does_not_repeat_a_confirmed_write(
    store: AuditStore, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch, after: str
) -> None:
    """As in the retry contract, but with a paid call and no time left to retry."""
    gateway(monkeypatch, reply)
    subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
    attempts = standalone(store, monkeypatch)
    monkeypatch.setattr("mendari.core.decision.retried", lambda work, **kwargs: work())
    points = {}
    if after == "commit":
        points = at_record_commit("db.commit.after", StoreBusy("statement"))
    else:
        record = store.record

        def lost(*args: Any, **kwargs: Any) -> None:
            record(*args, **kwargs)
            raise StoreBusy("statement")

        monkeypatch.setattr(store, "record", lost)
    with failpoints.install(points):
        result = subject(REFILL)
    assert not attempts and ledger(store) == {"llm": PRICED}
    assert len(store.query()) == 1 and store.verify(notes=True)["ok"]
    kept = store.get(result.id)
    assert kept is not None and kept["events"][0]["hash"] == result.event_hash


def test_no_second_attempt_on_a_final_busy_record_and_a_busy_ledger(
    store: AuditStore, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway(monkeypatch, reply)
    subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
    attempts = []

    def busy(*args: Any, **kwargs: Any) -> None:
        attempts.append("busy")
        raise StoreBusy("lock")

    monkeypatch.setattr(store, "record", busy)
    monkeypatch.setattr(store, "add_usage", busy)
    monkeypatch.setattr("mendari.core.decision.retried", lambda work, **kwargs: work())
    with pytest.raises(DecisionUnrecorded) as caught:
        subject(REFILL)
    assert caught.value.calls_unkept == 1 and attempts == ["busy", "busy"]
    assert not ledger(store) and not store.query()


def test_cancellation_after_a_paid_reply_settles_known_unrecorded_usage(
    store: AuditStore, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway(monkeypatch, reply)
    subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
    attempts = standalone(store, monkeypatch)

    def cancel(*args: Any) -> None:
        raise asyncio.CancelledError()

    with (
        failpoints.install({"decision.record.before": cancel}),
        pytest.raises(asyncio.CancelledError),
    ):
        subject(REFILL)
    assert attempts == [{"llm": PRICED}] and ledger(store) == attempts[0]
    assert not store.query() and store.verify()["ok"]


def test_a_confirmed_standalone_charge_is_never_reported_lost(
    store: AuditStore, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway(monkeypatch, reply)
    subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
    attempts = standalone(store, monkeypatch)
    original = store.add_usage

    def busy(*args: Any, **kwargs: Any) -> None:
        raise StoreBusy("lock")

    def interrupted(*args: Any) -> None:
        raise StoreBusy("statement")

    def cut_after(purpose: str, usage: Mapping[str, Metered]) -> None:
        with failpoints.install({"db.commit.after": interrupted}):
            original(purpose, usage)

    monkeypatch.setattr(store, "record", busy)
    monkeypatch.setattr(store, "add_usage", cut_after)
    monkeypatch.setattr("mendari.core.decision.retried", lambda work, **kwargs: work())
    with pytest.raises(DecisionUnrecorded) as caught:
        subject(REFILL)
    assert attempts == [{"llm": PRICED}] and ledger(store) == attempts[0]
    assert caught.value.calls_unkept == 0 and not store.query()


def test_a_terminal_unrecorded_result_is_never_retried_as_a_busy_attempt(
    store: AuditStore, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DecisionUnrecorded is a StoreBusy subclass, but already owns the separate write."""
    gateway(monkeypatch, reply)
    subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
    attempts = standalone(store, monkeypatch)

    def finished(result: DecisionResult, *args: Any, **kwargs: Any) -> None:
        assert not attempts, "retried a decision whose usage is already settled"
        store.add_usage("decision", result.usage)
        raise DecisionUnrecorded(result.id, "lock")

    monkeypatch.setattr(store, "record", finished)
    with pytest.raises(DecisionUnrecorded):
        subject(REFILL)
    assert attempts == [{"llm": PRICED}] and ledger(store) == attempts[0]
    assert not store.query()


@pytest.mark.parametrize("stop", ["hold", "approval"])
def test_a_paid_call_is_recorded_once_under_the_final_stops(
    store: AuditStore, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    """A real hold during recording rebuilds the answer. A busy approval read lowers it."""
    calls = serve(monkeypatch, [agent_reply(SCREEN, 0.125)])
    subject = Decision(
        triage_agent, providers={"screen": "agent"}, store=store, hold_source=lambda _: None
    )
    attempts = standalone(store, monkeypatch)

    def hold(name: str, context: Mapping[str, Any]) -> None:
        store.hold_automation(
            org=None, agent_id=None, agent_digest=None, reason="synthetic hold", set_by="t"
        )

    def busy(_sources: object) -> None:
        raise StoreBusy("connection")

    if stop == "approval":
        monkeypatch.setattr(subject, "_origin_holds", busy)
    points = {"decision.record.before": hold} if stop == "hold" else {}
    with failpoints.install(points):
        result = subject(REFILL)
    assert result.outcome.value == "HUMAN_REVIEW"
    expected = APPROVAL_UNREAD if stop == "approval" else "hold "
    assert any(expected in reason for reason in result.reasons)
    assert len(calls) == 1 and not attempts
    assert ledger(store) == result.usage == {"agent": Metered(1, 1, 7, 3, 0.125)}
    assert len(store.query()) == 1 and store.verify(notes=True)["ok"]


@pytest.mark.parametrize("lost", [False, True])
def test_a_fenced_claim_already_wrote_its_usage_with_its_guard(
    store: AuditStore, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    gateway(monkeypatch, reply)
    subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
    attempts = standalone(store, monkeypatch)
    keys = store.idempotency
    row, _ = keys.reserve(
        SCOPE,
        hashed("stale"),
        fingerprint="f" * 64,
        route="POST /api/test",
        result_kind="decision",
        ids=(str(uuid.uuid4()),),
        lease_s=-1.0,
    )
    stale = claim_of(keys, row)
    taken = keys.take_over(SCOPE, row.key_hash, lease_s=60.0)
    assert taken is not None
    points = at_record_commit("db.commit.after", StoreBusy("statement")) if lost else {}
    with (
        idempotency.claiming(stale),
        failpoints.install(points),
        pytest.raises(idempotency.ClaimFenced),
    ):
        subject(REFILL)
    assert stale.fenced and not store.query() and ledger(store) == {"llm": PRICED}
    with idempotency.claiming(claim_of(keys, taken)):
        current = subject(REFILL)
    assert current.id == stale.ids[0] and len(store.query()) == 1
    assert ledger(store) == {"llm": Metered(2, 2, 20, 10, 0.002)}
    assert not attempts and store.verify(notes=True)["ok"]


@pytest.mark.parametrize(("known", "guarded"), [(True, False), (False, False), (True, True)])
def test_a_busy_error_while_commit_is_in_flight_is_not_proof_of_rollback(
    triage_agent: Agent, monkeypatch: pytest.MonkeyPatch, known: bool, guarded: bool
) -> None:
    gateway(monkeypatch, reply)
    monkeypatch.setattr("mendari.core.decision.retried", lambda work, **kwargs: work())
    if not known:
        monkeypatch.setattr(PostgresBackend, "outcome", lambda *_: None)
    with postgres_target() as url, AuditStore(url) as store:
        subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
        attempts = standalone(store, monkeypatch)
        claim = None
        if guarded:
            row, _ = store.idempotency.reserve(
                SCOPE,
                hashed("sent"),
                fingerprint="f" * 64,
                route="POST /api/test",
                result_kind="decision",
                ids=(str(uuid.uuid4()),),
                lease_s=60.0,
            )
            claim = claim_of(store.idempotency, row)

        def interrupted(name: str, context: Mapping[str, Any]) -> None:
            cut(completed=True, url=url)(name, context)
            raise StoreBusy("statement")

        with (
            idempotency.claiming(claim),
            failpoints.install({"db.commit.sent": once(interrupted)}),
        ):
            if known and not guarded:
                assert subject(REFILL).event_hash is not None
            else:
                with pytest.raises(RuntimeError, match="unknown") as raised:
                    subject(REFILL)
                assert isinstance(raised.value.__cause__, StoreBusy)
        assert not attempts and ledger(store) == {"llm": PRICED}
        assert len(store.query()) == 1 and store.verify(notes=True)["ok"]


def test_an_unknown_commit_never_writes_usage_again(
    triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The test knows the server committed. The engine cannot learn that from its lookup."""
    gateway(monkeypatch, reply)
    monkeypatch.setattr(PostgresBackend, "outcome", lambda *_: None)
    with postgres_target() as url, AuditStore(url) as store:
        subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
        attempts = standalone(store, monkeypatch)
        with (
            failpoints.install({"db.commit.sent": once(cut(completed=True, url=url))}),
            pytest.raises(psycopg.OperationalError),
        ):
            subject(REFILL)
        assert not attempts and ledger(store) == {"llm": PRICED}
        assert len(store.query()) == 1 and store.verify(notes=True)["ok"]


def test_an_exception_in_a_measured_case_does_not_write_live_usage(
    store: AuditStore, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway(monkeypatch, reply)
    attempts = standalone(store, monkeypatch)
    subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
    with (
        measuring(),
        failpoints.install({"decision.record.before": failpoints.fail(ValueError("case"))}),
        pytest.raises(ValueError, match="case"),
    ):
        subject(REFILL)
    assert not attempts and not ledger(store) and not store.query()
