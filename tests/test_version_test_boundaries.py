# SPDX-License-Identifier: Apache-2.0
"""Changes between a test run's authorization, source checks and guarded write."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import Decision
from mendari.core import failpoints, store_admin, tenancy
from mendari.core.agent_store import AgentStore, CheckedDataset
from mendari.core.idempotency import Claim, IdempotencyKeys, KeyRow, KeyScope, claimed
from mendari.errors import StoreBusy
from mendari.server.app import create_app
from tests.conftest import DASHBOARD
from tests.support.registry import HTTPS
from tests.test_evaluation_replay import calls as calls
from tests.test_idempotency import rows, set_row
from tests.test_improvement_accounting import reads
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_record_write import cut
from tests.test_store_admin_retry import HEADER, KEY, REPLAY
from tests.test_store_improvement import _corrected
from tests.test_store_uploads import ORG_A
from tests.test_store_uploads import world as world
from tests.test_version_test_recovery import disposable
from tests.test_version_test_replay import PATH, accept, receipt, remote, role, send, spent
from tests.test_version_test_replay import local as local


def test_erasing_an_earlier_source_between_the_two_final_checks_blocks_the_whole_receipt(
    sample: Sample,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The two groups are disjoint. Checking the last dataset alone would succeed.
    world = sample.world
    extra = _corrected(world, labels=("billing",), bodies=("Synthetic request for a bill",))
    response = world.client.post(
        f"/api/store/agents/{ORG_A}/inbox-router/improvement",
        headers=sample.headers,
        json={"version": sample.version, "limit": 1},
    )
    assert response.status_code == 201, response.text
    other = replace(sample, dataset=response.json()["id"], cases=extra)
    assert [r["id"] for r in sample.agents.dataset_records(ORG_A, other.dataset)] == extra
    early, late = sorted((sample, other), key=lambda item: item.dataset)
    for group in (early, late):
        accept(group, group.cases[0])
    before = reads(sample)
    original = AgentStore.checked_dataset
    checked: list[str] = []

    def check(self: AgentStore, org: str, ident: str) -> CheckedDataset:
        found = original(self, org, ident)
        if reads(sample) == before + 2:
            checked.append(ident)
            if checked == [early.dataset]:
                early.erase()
        return found

    monkeypatch.setattr(AgentStore, "checked_dataset", check)
    denied = send(sample)
    assert denied.status_code == 409 and "passed" not in denied.json(), denied.text
    assert checked == [early.dataset, late.dataset]
    assert reads(sample) == before + 2 and rows(world.db)[0]["state"] == "released"
    assert world.db.verify(notes=True)["ok"]


def test_permission_loss_mid_run_stops_the_next_protected_read(
    sample: Sample,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = remote(sample)
    for case in data.cases[:2]:
        accept(data, case)
    before = reads(data)
    original = Decision.decide

    def decide(*a: Any, **kw: Any) -> Any:
        answer = original(*a, **kw)
        if len(calls) == 8:
            role(data, ["agent_author"])
        return answer

    monkeypatch.setattr(Decision, "decide", decide)
    refused = send(data)
    assert refused.status_code == 403 and refused.json()["paid_again"], refused.text
    assert "cases" not in refused.json() and reads(data) == before + 1
    assert len(calls) == 8 and send(data).status_code == 409
    spent(data, calls)


@pytest.mark.parametrize("loss", ["reader", "author", "membership"])
def test_replay_rechecks_the_membership_after_the_guard_read(
    sample: Sample,
    monkeypatch: pytest.MonkeyPatch,
    loss: str,
) -> None:
    accept(sample, sample.cases[0])
    first = send(sample)
    assert first.status_code == 200
    original = IdempotencyKeys.look_up
    changed = False

    def lookup(self: IdempotencyKeys, scope: KeyScope, hashed: str) -> KeyRow | None:
        nonlocal changed
        key = original(self, scope, hashed)
        if key and not changed:
            changed = True
            if loss == "membership":
                member = sample.world.db.membership_in_force(scope.principal, scope.org)
                assert member
                sample.world.db.remove_membership(
                    member["id"], org=scope.org, removed_by="operator"
                )
            else:
                role(sample, ["agent_author"] if loss == "reader" else ["reviewer"])
        return key

    monkeypatch.setattr(IdempotencyKeys, "look_up", lookup)
    replayed = send(sample)
    assert changed
    if loss == "reader":
        assert replayed.json() == receipt(first.json(), allowed=False)
    else:
        assert replayed.status_code == 403 and REPLAY not in replayed.headers


def test_daily_budget_stops_real_sends_across_groups_without_recharging_on_replay(
    sample: Sample,
    calls: list[httpx.Request],
    db_target: str,
) -> None:
    data = remote(sample)
    accept(data, data.cases[0])
    before = reads(data)
    app = create_app(db_path=db_target, budget_limits={"agent": 5})
    with TestClient(app, base_url=HTTPS, headers=DASHBOARD) as client:
        stopped = client.post(
            PATH.format(digest=data.version), headers={**data.headers, HEADER: KEY}
        )
    assert stopped.status_code == 429 and stopped.json()["paid_again"], stopped.text
    assert "retry-after" not in stopped.headers and reads(data) == before + 1
    assert len(calls) == data.world.db.usage("agent") == 5
    spent(data, calls)
    retry = send(data)
    assert retry.status_code == 200 and send(data).json() == receipt(retry.json())
    assert len(calls) == 13 and reads(data) == before + 2
    spent(data, calls)


@pytest.mark.parametrize("backend", ["postgres", "pool"])
@pytest.mark.parametrize("stale", [False, True])
def test_cut_binding_acknowledgement_only_an_exact_live_witness_allows_a_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    stale: bool,
    calls: list[httpx.Request],
) -> None:
    with disposable(backend, tmp_path, monkeypatch) as (url, base):
        data = remote(base)
        database = data.agents.store._db
        original = database.session
        pids: list[int] = []
        lost = cut(completed=True, url=url, pids=pids)

        def opening(*a: Any, **kw: Any) -> Any:
            key = claimed()
            if stale and key and len(key.ids) == 2 and kw.get("counter"):
                set_row(data.world.db, "claim='different'")
            return original(*a, **kw)

        def lose(name: str, info: Mapping[str, Any]) -> None:
            key = claimed()
            if key and len(key.ids) == 2:
                assert not calls
                lost(name, info)

        monkeypatch.setattr(database, "session", opening)
        with failpoints.install({"db.commit.sent": lose}):
            reply = send(data)
        assert len(pids) == 1
        if stale:
            assert reply.status_code == 409 and "retry-after" in reply.headers, reply.text
            assert not calls and rows(data.world.db)[0]["claim"] == "different"
        else:
            assert reply.status_code == 200 and len(calls) == 4, reply.text
            assert send(data).headers[REPLAY] == "true"
            spent(data, calls)


@pytest.mark.parametrize("fault", ["absent", "busy"])
def test_an_unreadable_witness_stops_the_attempt_without_a_second_charge(
    sample: Sample,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    data = remote(sample)
    accept(data, data.cases[0])
    with data.world.db._db.snapshot() as db:
        kind = type(db)
    original = kind.commit_with
    lookup = IdempotencyKeys.look_up
    attempted: list[str] = []

    def lost(self: Any, *a: Any, **kw: Any) -> Any:
        result = original(self, *a, **kw)
        claim = claimed()
        if claim and claim.answered_ids is not None:
            self.counts = None
        return result

    def missing(self: IdempotencyKeys, scope: KeyScope, hashed: str) -> KeyRow | None:
        claim = claimed()
        if claim and claim.answered_ids is not None:
            attempted.append(fault)
            if fault == "busy":
                raise StoreBusy("connection")
            return None
        return lookup(self, scope, hashed)

    with monkeypatch.context() as patch:
        patch.setattr(kind, "commit_with", lost)
        patch.setattr(IdempotencyKeys, "look_up", missing)
        uncertain = send(data)
    assert attempted == [fault]
    assert uncertain.status_code == 503 and "retry-after" not in uncertain.headers
    assert uncertain.json()["error"] == "PartlyDone"
    assert send(data).headers[REPLAY] == "true" and len(calls) == 8
    spent(data, calls)


def test_typed_receipt_and_transition_check_their_bound_data(sample: Sample) -> None:
    assert send(sample).status_code == 200
    store = sample.world.db
    [row] = rows(store)
    scope = KeyScope(ORG_A, row["principal"])
    key = store.idempotency.look_up(scope, row["key_hash"])
    assert key
    for bad in (
        store_admin.TestReceipt(sample.version, 1, -1, None),
        store_admin.TestReceipt(sample.version, 499, 2, None),
        store_admin.TestReceipt(sample.version, 1, 0, (-1, 0)),
        store_admin.TestReceipt("a synthetic name", 0, 0, None),
    ):
        with pytest.raises(ValueError):
            bad.references(store, key)
    with tenancy.acting_for("other"):
        assert store_admin.replay_tests(store, key, reader=True) is None
    inconsistent = Claim(
        store.idempotency,
        scope,
        key.key_hash,
        key.fingerprint,
        key.route,
        store_admin.TESTS,
        bound=key,
    )
    with pytest.raises(ValueError):
        inconsistent.bound_guard(key.ids, finished=True)
