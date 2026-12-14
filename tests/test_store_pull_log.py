# SPDX-License-Identifier: Apache-2.0
"""The keyed route still learns signed withdrawals and keeps evidence of a fork."""

from __future__ import annotations

import json
from functools import partial
from typing import Any

import httpx
import pytest

from mendari.core.agent_store import OrgPins
from mendari.errors import StoreBusy
from mendari.hub.client import RegistryClient
from mendari.server import hub_routes
from tests.test_hub_client import hub as hub
from tests.test_hub_routes import Adopting
from tests.test_hub_routes import world as world
from tests.test_registry_pull_log import AGENT, ARCHIVE, SUBJECT, TRIAGE, VERSION, Recording
from tests.test_registry_pull_log import recorded as recorded
from tests.test_store_admin_retry import KEY, REPLAY, agents, same
from tests.test_store_admission_retry import only_key, usage
from tests.test_store_pull_retry import expire, pins, send, unexpected
from tests.test_store_uploads import ORG_A


@pytest.fixture(autouse=True)
def signed_registry(recorded: Recording, monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep the actual client, including its read budget. Only the wire is synthetic.
    transport = httpx.MockTransport(recorded.handle)
    monkeypatch.setattr(hub_routes, "RegistryClient", partial(RegistryClient, transport=transport))


def test_a_withdrawal_learned_by_a_new_pull_survives_recovery_of_the_first_reply(
    release_agents: None, world: Adopting, recorded: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = send(world, ref=TRIAGE.id)
    assert first.status_code == 201, first.text
    assert first.json()["pulled"]["accepted"] is True
    assert first.json()["pulled"]["archive_sha256"] == recorded.payload["archive_sha256"]
    recorded.withdraw()
    recorded.calls.clear()
    recalled = send(world, ref=TRIAGE.id, key="later")
    assert recalled.status_code == 409 and "recalled" in recalled.text
    assert "retry-after" not in recalled.headers and ARCHIVE not in recorded.calls
    before = pins(world)
    log = next(json.loads(pin["value"]) for pin in before if pin["name"] == "@log")
    assert SUBJECT in json.dumps(log)
    recorded.calls.clear()
    monkeypatch.setattr(OrgPins, "compare_and_set", unexpected)
    same(first, send(world, ref=TRIAGE.id), 201)
    assert not recorded.calls and pins(world) == before
    assert usage(world.store)["uploads"] == 1 and world.store.db.verify()["ok"]


def test_a_failed_admission_preserves_the_signed_head_and_a_later_proven_fork(
    release_agents: None, world: Adopting, recorded: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:

    def busy(*args: Any, **kwargs: Any) -> None:
        raise StoreBusy("row")

    with monkeypatch.context() as patch:
        patch.setattr(agents(world.store), "admit_pulled", busy)
        refused = send(world, ref=TRIAGE.id)
    assert refused.status_code == 503 and "retry-after" in refused.headers
    assert only_key(world.store)["state"] == "released"
    assert {row["name"] for row in pins(world)} >= {"@registry", "@log"}
    recorded.fork()
    recorded.calls.clear()
    denied = send(world, ref=TRIAGE.id)
    assert denied.status_code == 422 and "fork" in denied.text, denied.text
    assert AGENT not in recorded.calls and VERSION in recorded.calls
    assert ARCHIVE not in recorded.calls and not world.versions()
    pin = next(row for row in pins(world) if row["name"] == "@log")
    assert json.loads(pin["value"])["evidence"]
    recorded.calls.clear()
    again = send(world, ref=TRIAGE.id, key="new")
    assert again.status_code == 422 and "fork" in again.text
    assert not recorded.calls and not usage(world.store)["uploads"]


def test_a_concurrent_log_move_restarts_at_the_exact_version_and_refuses_a_withdrawal(
    release_agents: None, world: Adopting, recorded: Recording
) -> None:

    def another_pull() -> None:
        recorded.withdraw()
        assert world.pull(SUBJECT).status_code == 409

    recorded.before[ARCHIVE] = another_pull
    reply = send(world, ref=TRIAGE.id)
    assert reply.status_code == 409 and "recalled" in reply.text, reply.text
    assert recorded.calls.count(AGENT) == 1 and recorded.calls.count(VERSION) == 2
    assert not world.versions()
    assert only_key(world.store)["state"] == "released"


def test_losing_ownership_before_the_first_log_change_guards_its_companion_too(
    release_agents: None, world: Adopting, recorded: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core.idempotency import claimed

    compare = OrgPins.compare_and_set

    def replace(pins: OrgPins, registry: str, expected: Any, changes: Any) -> bool:
        if "@log" in changes:
            owner = claimed()
            assert owner is not None
            expire(world)
            assert owner.keys.take_over(owner.scope, owner.key_hash, lease_s=60)
        return compare(pins, registry, expected, changes)

    with monkeypatch.context() as patch:
        patch.setattr(OrgPins, "compare_and_set", replace)
        stopped = send(world, ref=TRIAGE.id)
    assert stopped.status_code == 409 and "retry-after" in stopped.headers
    assert REPLAY not in stopped.headers and ARCHIVE not in recorded.calls
    assert [row["name"] for row in pins(world)] == ["@registry"]
    # A companion without its matching log pin makes even read() fail closed.
    assert OrgPins(world.store.db, ORG_A, "author").read()
    expire(world)
    made = send(world, ref=TRIAGE.id, key=KEY)
    assert made.status_code == 201, made.text
    assert made.json()["digest"] == TRIAGE.digest


def test_a_withdrawal_pinned_while_loading_is_rechecked_at_admission(
    release_agents: None, world: Adopting, recorded: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = agents(world.store)
    keep = store._keep_files

    def stage(files: Any) -> None:
        keep(files)
        recorded.withdraw()
        assert world.pull(SUBJECT).status_code == 409

    with monkeypatch.context() as patch:
        patch.setattr(store, "_keep_files", stage)
        stopped = send(world, ref=TRIAGE.id)
    assert stopped.status_code == 503 and "retry-after" in stopped.headers, stopped.text
    assert not world.versions() and not usage(world.store)["uploads"]
    assert only_key(world.store)["state"] == "released"
    recorded.calls.clear()
    denied = send(world, ref=TRIAGE.id)
    assert denied.status_code == 409 and "recalled" in denied.text
    assert VERSION in recorded.calls and ARCHIVE not in recorded.calls


def test_the_registry_cannot_spend_a_second_lease_retrying_a_busy_read(
    release_agents: None, world: Adopting, recorded: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari import retrying

    monkeypatch.setattr(retrying, "_pause", unexpected)
    recorded.override[AGENT] = lambda: httpx.Response(
        503, headers={"Retry-After": "30"}, json={"detail": "synthetic-remote-error"}
    )
    stopped = send(world, ref=TRIAGE.id)
    assert stopped.status_code == 502 and "synthetic-remote-error" not in stopped.text
    assert recorded.calls == [AGENT] and not pins(world)
    assert only_key(world.store)["state"] == "released"
