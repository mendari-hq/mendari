# SPDX-License-Identifier: Apache-2.0
"""The admission statement through a lost PostgreSQL reply, directly and through PgBouncer."""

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
from tests.test_idempotency import pooled_database
from tests.test_record_write import cut
from tests.test_store_admin_retry import KEY, REPLAY, agents, business, same
from tests.test_store_admission_retry import CASES, admission, one_draft, only_key, usage
from tests.test_store_uploads import store_world


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("operation", CASES)
@pytest.mark.parametrize("won", [False, True])
def test_a_committed_transaction_with_no_counts_can_also_be_a_losing_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool, operation: str, won: bool
) -> None:
    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(store_world)(url, tmp_path, monkeypatch) as world:
        call = admission(world, operation)
        start = business(world)
        totals = usage(world)
        store = agents(world)
        keep = store._keep_files
        pids: list[int] = []
        lose = cut(completed=True, url=url, pids=pids)

        def stage(files: Mapping[str, bytes]) -> None:
            keep(files)
            if not won:
                owner = claimed()
                assert owner is not None
                with world.db._db.session(exclusive=False, counter=True) as db:
                    db.all("UPDATE idempotency_keys SET lease_until = 0")
                assert owner.keys.take_over(owner.scope, owner.key_hash, lease_s=60) is not None

        def after_submit(name: str, info: Mapping[str, Any]) -> None:
            if claimed() is not None and info["session"].exclusive:
                lose(name, info)

        with monkeypatch.context() as patch, failpoints.install({"db.commit.sent": after_submit}):
            patch.setattr(store, "_keep_files", stage)
            reply = call.send(world.client)
        assert len(pids) == 1
        row = only_key(world)
        if not won:
            assert reply.status_code == 409 and "retry-after" in reply.headers, reply.text
            assert REPLAY not in reply.headers
            assert row["state"] == "reserved" and row["generation"] == 1
            after = business(world)
            for table in ("store_versions", "audit_events"):
                assert after[table] == start[table]
            assert usage(world) == totals
            with world.db._db.session(exclusive=False, counter=True) as db:
                db.all("UPDATE idempotency_keys SET lease_until = 0")
            reply = call.send(world.client)
        one_draft(world, call, len(start["audit_events"]), reply)
        same(reply, call.send(world.client), 201)
        assert only_key(world)["ids"].split()[0] == row["ids"].split()[0]


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("keyed", [False, True])
def test_one_held_statement_for_admission_and_no_held_statement_for_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pooled: bool, keyed: bool
) -> None:
    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(store_world)(url, tmp_path, monkeypatch) as world:
        trips = round_trips.install()
        try:
            for operation in CASES:
                call = admission(world, operation)
                key = f"{KEY}-{operation}" if keyed else None
                with trips.measure() as measured:
                    first = call.send(world.client, key)
                assert first.status_code == 201, first.text
                (session,) = measured.exclusive
                assert session.statements == session.held_trips == 1
                assert any("idempotency_keys" in shape for shape in session.shapes) is keyed
                cost = {
                    "backend": "pool" if pooled else "direct",
                    "case": operation,
                    "keyed": keyed,
                    "trips": measured.round_trips,
                    "rows": session.rows_under_lock,
                    "bytes": session.param_bytes,
                    "params": session.most_parameters,
                }
                if keyed:
                    with trips.measure() as replayed:
                        again = call.send(world.client, key)
                    same(first, again, 201)
                    assert not replayed.exclusive
                    cost["replay_trips"] = replayed.round_trips
                print("admission-cost", json.dumps(cost))
            assert world.db.verify()["ok"]
        finally:
            round_trips.uninstall()
