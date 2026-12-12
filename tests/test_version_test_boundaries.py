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
from mendari.core import db as database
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


@pytest.mark.parametrize("backend", ["postgres", "pool"])
def test_lost_initial_reservation_reply_recovers_the_original_uuid_before_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    calls: list[httpx.Request],
) -> None:
    with disposable(backend, tmp_path, monkeypatch) as (url, source):
        data = remote(source)
        original = IdempotencyKeys.reserve
        run_ids: list[str] = []
        pids: list[int] = []

        def reserve(self: IdempotencyKeys, *a: Any, **kw: Any) -> tuple[KeyRow, bool]:
            run_ids.append(kw["ids"][0])
            lost = cut(completed=True, url=url, pids=pids)
            with failpoints.install({"db.commit.sent": lost}):
                return original(self, *a, **kw)

        monkeypatch.setattr(IdempotencyKeys, "reserve", reserve)
        response = send(data)
        assert response.status_code == 200 and len(pids) == 1, response.text
        assert send(data).headers[REPLAY] == "true" and len(calls) == 4
        [key] = rows(data.world.db)
        assert run_ids == [key["ids"].split()[0]] and key["generation"] == 0
        with data.world.db._db.snapshot() as db:
            assert not db.all("SELECT * FROM idempotency_parts")
        spent(data, calls)


def test_an_unrelated_append_rechecks_sources_without_repeating_a_call_or_read(
    sample: Sample,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = remote(sample)
    accept(data, data.cases[0])
    before = reads(data)
    database = data.agents.store._db
    opened = database.session
    attempts: list[int] = []

    def entering(*a: Any, **kw: Any) -> Any:
        if kw.get("exclusive") and reads(data) > before:
            attempts.append(len(calls))
            if len(attempts) == 1:
                role(data, ["agent_author", "reviewer", "viewer"])
        return opened(*a, **kw)

    monkeypatch.setattr(database, "session", entering)
    result = send(data)
    assert result.status_code == 200 and attempts == [8, 8], result.text
    assert send(data).json() == receipt(result.json())
    assert len(calls) == 8 and reads(data) == before + 1
    spent(data, calls)


@pytest.mark.parametrize("paid", [False, True])
def test_busy_lookup_after_a_fence_only_allows_automatic_retry_without_payment(
    sample: Sample,
    paid: bool,
    monkeypatch: pytest.MonkeyPatch,
    calls: list[httpx.Request],
) -> None:
    data = remote(sample) if paid else sample
    original = Decision.decide
    lookup = IdempotencyKeys.look_up
    taken = False

    def steal(*a: Any, **kw: Any) -> Any:
        nonlocal taken
        answer = original(*a, **kw)
        if not taken:
            with database.keeping():
                set_row(data.world.db, "claim='other'")
            taken = True
        return answer

    def read(self: IdempotencyKeys, scope: KeyScope, hashed: str) -> KeyRow | None:
        if taken:
            raise StoreBusy("connection")
        return lookup(self, scope, hashed)

    monkeypatch.setattr(Decision, "decide", steal)
    monkeypatch.setattr(IdempotencyKeys, "look_up", read)
    response = send(data)
    assert response.status_code == 503, response.text
    assert ("retry-after" not in response.headers) == paid
    assert bool(response.json().get("paid_again")) == paid
    [held] = rows(data.world.db)
    assert held["state"] == "reserved" and held["claim"] == "other"
    if paid:
        assert len(calls) == 4
        spent(data, calls)
    else:
        assert not calls


def test_a_changed_endpoint_during_the_first_case_stops_remaining_draws(
    sample: Sample,
    monkeypatch: pytest.MonkeyPatch,
    calls: list[httpx.Request],
) -> None:
    from mendari.providers.agent import AgentProvider

    data = remote(sample)
    answer = AgentProvider.answer_once

    def changed(*a: Any, **kw: Any) -> Any:
        result = answer(*a, **kw)
        monkeypatch.setenv("MENDARI_AGENT_URL", "https://new.example.test/agent")
        return result

    monkeypatch.setattr(AgentProvider, "answer_once", changed)
    response = send(data)
    assert response.status_code == 409 and response.json()["paid_again"], response.text
    assert "retry-after" not in response.headers and len(calls) == 1
    assert send(data).status_code == 409 and len(calls) == 1
    spent(data, calls)


def test_invalid_or_replaced_dataset_cannot_be_silently_dropped(
    sample: Sample,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = remote(sample)
    accept(data, data.cases[0])
    before = reads(data)
    original = AgentStore.checked_dataset
    mode = "kind"

    def replaced(self: AgentStore, org: str, ident: str) -> CheckedDataset:
        current = original(self, org, ident)
        if mode == "kind":
            return replace(current, kind="upload")
        if mode == "selection":
            return replace(current, records=[])
        if reads(data) > before:
            return replace(current, raw=current.raw + b"\n")
        return current

    monkeypatch.setattr(AgentStore, "checked_dataset", replaced)
    for mode in ("kind", "selection"):
        assert send(data).status_code == 409 and not calls, mode
    mode = "commitment"
    refused = send(data)
    assert refused.status_code == 409 and refused.json()["paid_again"]
    assert len(calls) == 8 and reads(data) == before + 1
    spent(data, calls)


def test_resolution_errors_never_switch_build_and_a_withdrawn_build_cannot_resume(
    sample: Sample,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = remote(sample)
    selected = data.agents.load(ORG_A, data.version)

    def broken(*a: Any, **kw: Any) -> Any:
        if problem == "busy":
            raise StoreBusy("lock")
        if problem == "missing":
            raise OSError("synthetic-private-path")
        return replace(selected, digest="sha256:" + "0" * 64)

    with monkeypatch.context() as patch:
        patch.setattr(data.agents, "load", broken)
        for problem, code in (("busy", 503), ("missing", 422), ("different", 409)):
            response = send(data)
            assert response.status_code == code and "synthetic-private-path" not in response.text, (
                problem
            )
    assert not calls
    accept(data, data.cases[0])
    before = reads(data)

    def erased(*a: Any, **kw: Any) -> Any:
        with database.keeping():  # an independent erasure, outside the run's own writes
            data.erase()
        raise StoreBusy("row")

    with monkeypatch.context() as patch:
        patch.setattr(AgentStore, "refresh_dataset", erased)
        refused = send(data)
    assert refused.status_code == 503 and refused.json().get("paid_again"), refused.text
    assert len(calls) == 4 and reads(data) == before
    assert send(data).status_code == 409
    withdrawn = data.world.client.delete(
        f"/api/store/versions/{data.version}", headers=data.headers
    )
    assert withdrawn.status_code == 200
    assert send(data).status_code == 409 and len(calls) == 4
    spent(data, calls)


def test_slow_preparation_uses_up_the_deadline_before_binding_or_any_provider_call(
    sample: Sample,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mendari.providers import deadline

    data = remote(sample)
    now = [deadline.now()]
    original = store_admin.test_selection

    def delay(claim: Claim, digest: str) -> tuple[str, ...]:
        now[0] += 241
        return original(claim, digest)

    monkeypatch.setattr(deadline, "_now", lambda: now[0])
    monkeypatch.setattr(store_admin, "test_selection", delay)
    response = send(data)
    assert response.status_code == 503 and "time limit" in response.text, response.text
    assert "paid_again" not in response.json() and not calls
    [held] = rows(data.world.db)
    assert held["state"] == "released" and len(held["ids"].split()) == 2


def test_model_and_service_configuration_are_bound_even_before_the_first_send(
    sample: Sample,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yaml

    from tests.conftest import TRIAGE_DIR

    monkeypatch.setenv("LLM_MODEL", "synthetic-model")
    manifest = yaml.safe_load((TRIAGE_DIR / "agent.yaml").read_text())
    manifest["id"] = f"{ORG_A}/inbox-router"
    manifest["providers"]["router"]["use"] = "llm"
    change = sample.world.client.post(
        f"/api/store/versions/{sample.version}/edits",
        headers=sample.headers,
        json={
            "files": [{"path": "agent.yaml", "content": yaml.safe_dump(manifest, sort_keys=False)}]
        },
    )
    assert change.status_code == 201, change.text
    data = replace(sample, version=change.json()["digest"])
    attempted: list[str] = []

    def stop(*a: Any, **kw: Any) -> None:
        attempted.append("stopped before submission")
        raise StoreBusy("row")

    monkeypatch.setattr(Decision, "decide", stop)
    assert send(data).status_code == 503
    for setting, value in (("LLM_MODEL", "other-model"), ("LLM_BASE_URL", "https://other.test")):
        with monkeypatch.context() as patch:
            patch.setenv(setting, value)
            assert send(data).status_code == 409
    assert len(attempted) == 1


def test_another_organization_context_is_refused_before_opening_work(
    sample: Sample,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mendari.server import store_tests
    from tests.test_evaluation_replay import forbidden

    run = store_tests.run

    def foreign(*a: Any, **kw: Any) -> Any:
        with tenancy.acting_for("another"):
            return run(*a, **kw)

    monkeypatch.setattr(store_tests, "run", foreign)
    monkeypatch.setattr(AgentStore, "load", forbidden)
    monkeypatch.setattr(AgentStore, "checked_dataset", forbidden)
    response = send(sample)
    assert response.status_code == 403
    assert rows(sample.world.db)[0]["state"] == "released"


def test_an_inconsistent_takeover_read_never_starts_a_provider(
    sample: Sample,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = remote(sample)
    original = IdempotencyKeys.take_over

    def changed(self: IdempotencyKeys, *a: Any, **kw: Any) -> KeyRow:
        taken = original(self, *a, **kw)
        assert taken
        return replace(taken, ids=("wrong-run", *taken.ids[1:]))

    def busy(*a: Any, **kw: Any) -> None:
        raise StoreBusy("connection")

    with monkeypatch.context() as patch:
        patch.setattr(Decision, "decide", busy)
        assert send(data).status_code == 503
    [released] = rows(data.world.db)
    assert released["state"] == "released"
    with monkeypatch.context() as patch:
        patch.setattr(IdempotencyKeys, "take_over", changed)
        wait = send(data)
    assert wait.status_code == 409 and "retry-after" in wait.headers and not calls
    [held] = rows(data.world.db)
    assert held["ids"] == released["ids"] and held["state"] == "reserved"
    set_row(data.world.db, "lease_until=0")
    assert send(data).status_code == 200 and len(calls) == 4
    spent(data, calls)
