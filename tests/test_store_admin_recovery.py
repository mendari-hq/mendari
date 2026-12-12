# SPDX-License-Identifier: Apache-2.0
"""The selected store commit through a lost PostgreSQL reply, and its measured cost."""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from pathlib import Path
from time import perf_counter
from typing import Any

import pytest

from mendari.core import failpoints
from mendari.core.db import timing_the_lock
from mendari.core.idempotency import claimed
from mendari.hub import archive
from tests.conftest import postgres_target
from tests.support import round_trips
from tests.test_idempotency import pooled_database
from tests.test_record_write import cut
from tests.test_store_admin_retry import (
    CASES,
    REPLAY,
    Call,
    agents,
    business,
    committed,
    edit,
    operator,
    prepare,
    promote,
    same,
)
from tests.test_store_jobs import _copy
from tests.test_store_uploads import store_world


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("operation", CASES)
def test_a_lost_postgres_guard_count_recovers_the_durable_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, pooled: bool
) -> None:
    target = pooled_database if pooled else postgres_target
    with target() as url, contextmanager(store_world)(url, tmp_path, monkeypatch) as world:
        call = prepare(world, operation)
        start = len(business(world)["audit_events"])
        pids: list[int] = []
        lose = cut(completed=True, url=url, pids=pids)

        def after_submit(name: str, info: Mapping[str, Any]) -> None:
            if claimed() and info["session"].exclusive:
                lose(name, info)

        with failpoints.install({"db.commit.sent": after_submit}):
            reply = call.send(world.client)
        assert len(pids) == 1
        assert reply.status_code == CASES[operation][2] and reply.headers[REPLAY] == "true"
        assert call.send(world.client).json() == reply.json()
        committed(world, start, operation)


@pytest.mark.parametrize("backend", ["sqlite", "postgres", "pool"])
@pytest.mark.parametrize("keyed", [False, True], ids=["plain", "keyed"])
def test_store_administration_costs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str, keyed: bool
) -> None:
    """Measure a first promotion and a replacement. Replays take no chain lock."""
    targets: dict[str, AbstractContextManager[str]] = {
        "sqlite": nullcontext(str(tmp_path / "store.db")),
        "postgres": postgres_target(),
        "pool": pooled_database(),
    }
    with ExitStack() as stack:
        url = stack.enter_context(targets[backend])
        world = stack.enter_context(contextmanager(store_world)(url, tmp_path, monkeypatch))
        who = operator(world)
        store: Any = agents(world).store._db
        timed = store._lock_timed
        holds: list[float] = []
        sent: list[tuple[Call, str, Any]] = []

        def measure_hold(*args: Any, **kwargs: Any) -> None:
            with timing_the_lock() as timing:
                timed(*args, **kwargs)
            holds.append(timing.held_ms)

        monkeypatch.setattr(store, "times_lock", True)
        monkeypatch.setattr(store, "_lock_timed", measure_hold)
        trips = round_trips.install()
        stack.callback(round_trips.uninstall)

        def measure(call: Call, key: str, phase: str) -> Any:
            holds.clear()
            start = perf_counter()
            with trips.measure() as found:
                reply = call.send(world.client, key if keyed else None)
            elapsed_ms = (perf_counter() - start) * 1000
            assert reply.status_code == CASES[call.operation][2], reply.text
            sessions = found.exclusive
            if phase == "replay":
                assert not sessions and not holds
            else:
                assert len(holds) == 1
                if backend != "sqlite":
                    (session,) = sessions
                    assert session.statements == session.held_trips == 1
                    assert any("idempotency_keys" in s for s in session.shapes) is keyed
            print(
                "store-cost",
                json.dumps(
                    {
                        "backend": backend,
                        "case": key,
                        "phase": phase,
                        "trips": found.round_trips,
                        "ms": elapsed_ms,
                        "held_ms": sum(holds),
                        "rows": sum(s.rows_under_lock for s in sessions),
                        "bytes": sum(s.param_bytes for s in sessions),
                        "params": sum(s.most_parameters for s in sessions),
                    }
                ),
            )
            return reply

        def perform(call: Call, key: str) -> dict[str, Any]:
            first = measure(call, key, "keyed" if keyed else "plain")
            sent.append((call, key, first))
            return dict(first.json())

        new_key = archive.generate_key()[1].decode()
        key_id = perform(Call("add_store_key", who, body={"public_pem": new_key}), "add")["key_id"]
        perform(Call("revoke_store_key", who, {"key_id": key_id}), "revoke")
        draft = _copy(world, name="other-copy")
        perform(Call("withdraw_version", who, {"digest": draft}), "withdraw")
        first = _copy(world)
        second = edit(world, first)
        perform(promote(world, who, first), "promote")
        latest = perform(promote(world, who, second), "replace")
        perform(Call("retire_promotion", who, {"promotion_id": latest["id"]}), "retire")
        if keyed:
            before = business(world)
            for call, key, original in sent:
                same(original, measure(call, key, "replay"), original.status_code)
            assert business(world) == before
        assert world.db.verify()["ok"]


def test_a_replay_costs_no_rate_unit_and_a_busy_lookup_admits_no_work(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core.idempotency import IdempotencyKeys
    from mendari.errors import StoreBusy

    monkeypatch.setenv("MENDARI_RATE_LIMITS", "on, store=1/h:1")
    with contextmanager(store_world)(db_target, tmp_path, monkeypatch) as world:
        call = prepare(world, "withdraw_version")
        first = call.send(world.client)
        assert first.status_code == 200
        same(first, call.send(world.client), 200)
        assert call.send(world.client, "fresh").status_code == 429

        def busy(*args: Any) -> None:
            raise StoreBusy("row")

        original = business(world)
        monkeypatch.setattr(IdempotencyKeys, "look_up", busy)
        refused = call.send(world.client)
        assert refused.status_code == 503 and "Retry-After" in refused.headers
        assert business(world) == original
