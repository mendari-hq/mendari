# SPDX-License-Identifier: Apache-2.0
"""PostgreSQL guard recovery and chain-lock cost of adding a signed registry version."""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from mendari.core import failpoints
from mendari.core.idempotency import claimed
from tests.conftest import postgres_target
from tests.support import round_trips
from tests.test_hub_client import Hub
from tests.test_hub_client import hub as hub
from tests.test_hub_routes import adopting
from tests.test_idempotency import pooled_database
from tests.test_record_write import cut
from tests.test_store_admin_retry import REPLAY, agents, same
from tests.test_store_admission_retry import only_key, usage
from tests.test_store_pull_retry import expire, one_pull, send
from tests.test_store_uploads import ORG_A


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("won", [False, True])
def test_the_lost_guard_count_requires_the_original_owner(
    hub: Hub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool, won: bool
) -> None:
    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(adopting)(url, tmp_path, monkeypatch, hub) as world:
        first = world.publish()
        store = agents(world.store)
        keep = store._keep_files
        pids: list[int] = []
        lose = cut(completed=True, url=url, pids=pids)

        def stage(files: Mapping[str, bytes]) -> None:
            keep(files)
            if not won:
                owner = claimed()
                assert owner
                expire(world)
                assert owner.keys.take_over(owner.scope, owner.key_hash, lease_s=60)

        def after_submit(name: str, info: Mapping[str, Any]) -> None:
            if claimed() is not None and info["session"].exclusive:
                lose(name, info)

        with monkeypatch.context() as patch, failpoints.install({"db.commit.sent": after_submit}):
            patch.setattr(store, "_keep_files", stage)
            reply = send(world)
        assert len(pids) == 1
        row = only_key(world.store)
        if not won:
            assert reply.status_code == 409 and "retry-after" in reply.headers, reply.text
            assert REPLAY not in reply.headers and row["state"] == "reserved"
            assert not world.versions() and usage(world.store)["uploads"] == 0
            world.publish(version="2.0.0")
            expire(world)
            reply = send(world)
        one_pull(world, reply)
        assert reply.json()["digest"] == first.digest
        assert only_key(world.store)["ids"].split()[0] == row["ids"].split()[0]
        same(reply, send(world), 201)


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("keyed", [False, True])
def test_only_the_original_draft_holds_the_chain_for_one_statement(
    hub: Hub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool, keyed: bool
) -> None:
    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(adopting)(url, tmp_path, monkeypatch, hub) as world:
        world.publish()
        world.as_(ORG_A, "agent_author")
        trips = round_trips.install()
        try:
            with trips.measure() as measured:
                first = send(world) if keyed else world.pull(accept_new_key=False)
            assert first.status_code == 201, first.text
            (session,) = measured.exclusive
            assert session.statements == session.held_trips == 1
            assert any("idempotency_keys" in shape for shape in session.shapes) is keyed
            cost = {
                "backend": "pool" if pooled else "direct",
                "keyed": keyed,
                "trips": measured.round_trips,
                "rows": session.rows_under_lock,
                "bytes": session.param_bytes,
                "params": session.most_parameters,
            }
            if keyed:
                with trips.measure() as replayed:
                    again = send(world)
                same(first, again, 201)
                assert not replayed.exclusive
                cost["replay_trips"] = replayed.round_trips
            print("pull-cost", json.dumps(cost))
        finally:
            round_trips.uninstall()


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("stage", ["selection", "pin"])
def test_a_lost_intermediate_count_never_continues_under_uncertain_ownership(
    hub: Hub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool, stage: str
) -> None:
    from tests.test_store_pull_retry import pins

    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(adopting)(url, tmp_path, monkeypatch, hub) as world:
        first = world.publish()
        selected: list[str] = []
        pids: list[int] = []
        lose = cut(completed=True, url=url, pids=pids)

        def writing(name: str, info: Mapping[str, Any]) -> None:
            if claimed() is None:
                return
            stmt = str(info["sql"])
            if stage == "selection" and stmt.startswith("UPDATE idempotency_keys"):
                selected.append(stmt)
            if stage == "pin" and stmt.startswith("INSERT INTO store_pins"):
                selected.append(stmt)

        def after_submit(name: str, info: Mapping[str, Any]) -> None:
            if selected and not pids:
                lose(name, info)

        with failpoints.install({"db.statement.before": writing, "db.commit.sent": after_submit}):
            stopped = send(world)
        assert len(pids) == len(selected) == 1
        assert stopped.status_code == 503 and "retry-after" in stopped.headers, stopped.text
        pending = only_key(world.store)
        assert pending["state"] == "reserved"
        assert bool(pins(world)) is (stage == "pin")
        assert not world.versions() and not usage(world.store)["uploads"]
        assert send(world).status_code == 409
        world.publish(version="2.0.0")
        expire(world)
        reply = send(world)
        one_pull(world, reply)
        assert reply.json()["digest"] == first.digest
        assert only_key(world.store)["ids"].split()[0] == pending["ids"].split()[0]
