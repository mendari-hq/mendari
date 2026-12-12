# SPDX-License-Identifier: Apache-2.0
"""A transaction can commit its usage even when its guarded business rows did not."""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import Agent, AuditStore, Decision
from mendari.core import failpoints, idempotency
from mendari.errors import PartlyDone, StoreBusy
from mendari.server.app import create_app
from tests.conftest import DEMO_AGENT_DIR, message, postgres_target
from tests.support.confidence_agents import REFILL
from tests.test_idempotency import DECIDE, LETTER, SCOPE, claim_of, hashed, pooled_database, rows
from tests.test_provider_accounting import reply
from tests.test_provider_settlement import PRICED, ledger, standalone
from tests.test_record_write import cut
from tests.test_usage_counted_once import once
from tests.test_usage_ledger import gateway


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("won", [False, True])
def test_a_lost_commit_reply_must_establish_the_guard_result(
    pooled: bool, won: bool, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway(monkeypatch, reply)
    target = pooled_database if pooled else postgres_target
    with target() as url, AuditStore(url) as store:
        subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
        separate = standalone(store, monkeypatch)
        keys = store.idempotency
        row, _ = keys.reserve(
            SCOPE,
            hashed("lost"),
            fingerprint="f" * 64,
            route="POST /api/test",
            result_kind="decision",
            ids=(str(uuid.uuid4()),),
            lease_s=60.0 if won else -1.0,
        )
        claim = claim_of(keys, row)
        if not won:
            assert keys.take_over(SCOPE, row.key_hash, lease_s=60) is not None
        with (
            idempotency.claiming(claim),
            failpoints.install({"db.commit.sent": once(cut(completed=True, url=url))}),
        ):
            if won:
                result = subject(REFILL)
                assert result.id == row.ids[0] and result.event_hash
            else:
                with pytest.raises(idempotency.ClaimFenced):
                    subject(REFILL)
        assert claim.committed == won and claim.fenced != won
        assert ledger(store) == {"llm": PRICED} and not separate
        assert len(store.query()) == int(won)
        current = keys.look_up(SCOPE, row.key_hash)
        assert current and current.state == ("committed" if won else "reserved")
        assert store.verify(notes=True)["ok"]


@pytest.mark.parametrize("fault", ["busy", "missing", "record"])
def test_no_second_call_if_the_commit_cannot_be_confirmed(
    fault: str, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway(monkeypatch, reply)
    with postgres_target() as url, AuditStore(url) as store:
        subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
        separate = standalone(store, monkeypatch)
        keys = store.idempotency
        row, _ = keys.reserve(
            SCOPE,
            hashed("absent"),
            fingerprint="e" * 64,
            route="POST /api/test",
            result_kind="decision",
            ids=(str(uuid.uuid4()),),
            lease_s=60.0,
        )
        claim = claim_of(keys, row)

        def unreadable(*args: Any) -> None:
            if fault == "busy":
                raise StoreBusy("connection")

        if fault == "record":
            monkeypatch.setattr(store, "_recorded_already", unreadable)
        else:
            monkeypatch.setattr(keys, "look_up", unreadable)
        with (
            idempotency.claiming(claim),
            failpoints.install({"db.commit.sent": once(cut(completed=True, url=url))}),
            pytest.raises(PartlyDone),
        ):
            subject(REFILL)
        assert claim.committed or claim.unconfirmed
        assert not separate and ledger(store) == {"llm": PRICED}
        assert len(store.query()) == 1 and store.verify(notes=True)["ok"]


def test_an_unrelated_key_row_cannot_prove_ownership_after_losing_the_count(
    store: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = store.idempotency
    row, _ = keys.reserve(
        SCOPE,
        hashed("witness"),
        fingerprint="a" * 64,
        route="POST /api/test",
        result_kind="decision",
        ids=(str(uuid.uuid4()),),
        lease_s=60.0,
    )
    answer = replace(row, state="committed", status=200)
    for wrong in (
        replace(answer, org="other"),
        replace(answer, principal="other"),
        replace(answer, key_hash="b" * 64),
        replace(answer, claim="other"),
        replace(answer, generation=1),
        replace(answer, fingerprint="c" * 64),
        replace(answer, route="POST /other"),
        replace(answer, result_kind="hold"),
        replace(answer, ids=("later",)),
        replace(answer, parts=2),
        replace(answer, status=201),
    ):
        monkeypatch.setattr(keys, "look_up", lambda *_, found=wrong: found)
        claim = claim_of(keys, row)
        with pytest.raises(idempotency.ClaimFenced):
            claim.finish_reserved(fenced=False, missing_counts=True)
        assert claim.fenced and claim.unconfirmed and not claim.committed


def test_an_unknown_json_decision_keeps_its_reservation_until_reconciled(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Uncertain(Exception):
        pass

    def lost(*args: Any, **kwargs: Any) -> None:
        raise Uncertain()

    with (
        TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as client,
        AuditStore(db_target) as store,
    ):
        header = {"Idempotency-Key": "unknown"}
        with monkeypatch.context() as patch:
            patch.setattr(AuditStore, "record", lost)
            with pytest.raises(Uncertain):
                client.post(DECIDE, json=message(LETTER), headers=header)
        [held] = rows(store)
        assert held["state"] == "reserved" and not store.query()
        retry = client.post(DECIDE, json=message(LETTER), headers=header)
        assert retry.status_code == 409 and int(retry.headers["Retry-After"]) > 0
        with store._db.session(exclusive=False) as db:
            db.all("UPDATE idempotency_keys SET lease_until = 0")
        final = client.post(DECIDE, json=message(LETTER), headers=header)
        assert final.status_code == 200 and final.json()["id"] == held["ids"]
        assert len(store.query()) == 1 and store.verify()["ok"]
