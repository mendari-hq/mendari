# SPDX-License-Identifier: Apache-2.0
"""Recovery, source publication, usage and lock cost for one signed-in test run."""

from __future__ import annotations

import json
from asyncio import CancelledError
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import Decision
from mendari.core import failpoints
from mendari.core.audit import AuditStore
from mendari.core.db import timing_the_lock
from mendari.core.idempotency import claimed
from mendari.errors import StoreBusy
from mendari.providers import deadline
from mendari.providers.agent import AgentProvider
from mendari.server import store_tests
from mendari.server.security_log import InternalError
from tests.conftest import postgres_target
from tests.support import round_trips
from tests.test_evaluation_replay import calls as calls
from tests.test_idempotency import pooled_database, rows, set_row
from tests.test_improvement_accounting import charged, reads
from tests.test_improvement_consumers import Sample
from tests.test_improvement_consumers import sample as sample
from tests.test_record_write import cut
from tests.test_store_admin_retry import REPLAY
from tests.test_store_improvement import _author_reader, _build, _corrected, _draft
from tests.test_store_uploads import store_world
from tests.test_store_uploads import world as world
from tests.test_version_test_replay import accept, receipt, remote, role, send, spent
from tests.test_version_test_replay import local as local


def test_a_resume_requires_the_original_settings_permission_and_selection_before_any_call(
    sample: Sample,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mendari.evals import behaviour_tests

    data = remote(sample)
    accept(data, data.cases[0])
    before = reads(data)
    first = Decision.decide

    def cut_case(*args: Any, **kw: Any) -> Any:
        result = first(*args, **kw)
        if len(calls) == 8:
            raise StoreBusy("lock")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Decision, "decide", cut_case)
        stopped = send(data)
    assert stopped.status_code == 503 and stopped.json()["paid_again"], stopped.text
    assert "retry-after" not in stopped.headers and len(calls) == 8
    spent(data, calls)
    assert reads(data) == before + 1
    [reserved] = rows(data.world.db)
    assert reserved["state"] == "released"
    original = behaviour_tests.every_case

    def moved(*args: Any, **kw: Any) -> Any:
        [(path, number, case)] = original(*args, **kw)
        return [(path, number, {**case, "name": "different synthetic case"})]

    def conflict() -> None:
        response = send(data)
        assert response.status_code == 409 and "retry-after" not in response.headers, response.text
        assert len(calls) == 8 and reads(data) == before + 1
        assert rows(data.world.db)[0]["ids"] == reserved["ids"]

    with monkeypatch.context() as patch:
        patch.setenv("MENDARI_AGENT_URL", "https://different.example.test/agent")
        conflict()
    with monkeypatch.context() as patch:
        patch.setattr(behaviour_tests, "every_case", moved)
        conflict()
    build = AgentProvider.__init__

    def different_default(self: AgentProvider, *a: Any, **kw: Any) -> None:
        build(self, *a, **kw)
        self.settings = self.settings.model_copy(update={"timeout_seconds": 9.0})

    with monkeypatch.context() as patch:
        patch.setattr(AgentProvider, "__init__", different_default)
        conflict()
    role(data, ["agent_author"])
    conflict()
    role(data, ["agent_author", "reviewer"])
    assert data.decide(accept=False).status_code == 200
    conflict()
    accept(data, data.cases[0])
    resumed = send(data)
    assert resumed.status_code == 200, resumed.text
    assert len(calls) == 16 and reads(data) == before + 2
    assert [(req.content, req.headers["idempotency-key"]) for req in calls[:8]] == [
        (req.content, req.headers["idempotency-key"]) for req in calls[8:]
    ]
    assert send(data).json() == receipt(resumed.json())
    assert len(calls) == 16
    spent(data, calls)


def test_losing_a_protected_source_before_the_run_spends_nothing(
    sample: Sample,
    calls: list[httpx.Request],
) -> None:
    data = remote(sample)
    accept(data, data.cases[0])
    data.erase()  # the erased source is outside the accepted subset
    refused = send(data)
    assert refused.status_code == 409 and "passed" not in refused.json()
    assert not calls and not charged(data)
    assert rows(data.world.db)[0]["state"] != "committed"


@pytest.mark.parametrize("when", ["in-provider", "read", "after-reads", "at-publication"])
def test_even_the_first_of_two_datasets_must_be_live_when_the_receipt_commits(
    sample: Sample,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    when: str,
) -> None:
    data = remote(sample)
    another = replace(data, dataset=_build(data.world, data.headers, data.version).json()["id"])
    for group in (data, another):
        accept(group, group.cases[0])
    before = reads(data)
    decide = Decision.decide
    audited = AuditStore.chain_input_reads
    backend = data.agents.store._db
    opened = backend.session
    changed = False

    def erase() -> None:
        nonlocal changed
        if not changed:
            changed = True
            data.erase()

    def answered(*a: Any, **kw: Any) -> Any:
        result = decide(*a, **kw)
        if when == "in-provider" and len(calls) == 8:
            erase()
        return result

    def audit(*a: Any, **kw: Any) -> Any:
        count = audited(*a, **kw)
        if when == "read":
            return count - 1
        if when == "after-reads" and reads(data) == before + 2:
            erase()
        return count

    def entering(*a: Any, **kw: Any) -> Any:
        if when == "at-publication" and kw.get("exclusive") and reads(data) == before + 2:
            erase()
        return opened(*a, **kw)

    monkeypatch.setattr(backend, "session", entering)
    monkeypatch.setattr(Decision, "decide", answered)
    monkeypatch.setattr(AuditStore, "chain_input_reads", audit)
    refused = send(data)
    assert changed or when == "read"
    assert refused.status_code == 409 and "passed" not in refused.json(), refused.text
    assert "retry-after" not in refused.headers
    assert reads(data) - before == len(calls) // 4 - 1
    assert rows(data.world.db)[0]["state"] != "committed"
    spent(data, calls)


@pytest.mark.parametrize("cancelled", [False, True])
def test_an_interrupted_send_without_a_result_is_metered_and_the_read_is_audited(
    sample: Sample,
    cancelled: bool,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = remote(sample)
    accept(data, data.cases[0])
    before = reads(data)
    answer = AgentProvider.answer_once
    run = store_tests.run

    def cancel(*a: Any, **kw: Any) -> Any:
        # Turn a real cancellation into an ordinary test failure only after
        # the attempt has finished unwinding, so TestClient itself stays up.
        try:
            return run(*a, **kw)
        except CancelledError:
            raise RuntimeError("synthetic cancellation") from None

    def abort(*a: Any, **kw: Any) -> Any:
        result = answer(*a, **kw)
        if len(calls) == 5:
            if cancelled:
                raise CancelledError()
            raise RuntimeError("synthetic interruption")
        return result

    with monkeypatch.context() as patch, pytest.raises(InternalError, match="RuntimeError"):
        patch.setattr(AgentProvider, "answer_once", abort)
        patch.setattr(store_tests, "run", cancel)
        send(data)
    assert len(calls) == 5 and reads(data) == before + 1
    spent(data, calls)
    assert rows(data.world.db)[0]["state"] == "reserved"
    assert send(data).status_code == 409 and len(calls) == 5
    set_row(data.world.db, "lease_until=0")
    retry = send(data)
    assert retry.status_code == 200 and reads(data) == before + 2
    assert len(calls) == 13
    assert [r.headers["idempotency-key"] for r in calls[:5]] == [
        r.headers["idempotency-key"] for r in calls[5:10]
    ]
    spent(data, calls)


def test_deadline_includes_all_groups_and_a_takeover_near_key_expiry_gets_no_work(
    sample: Sample,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = remote(sample)
    accept(data, data.cases[0])
    now = [deadline.now()]
    monkeypatch.setattr(deadline, "_now", lambda: now[0])
    original = Decision.decide

    def delayed(*a: Any, **kw: Any) -> Any:
        result = original(*a, **kw)
        now[0] += 241
        return result

    monkeypatch.setattr(Decision, "decide", delayed)
    stopped = send(data)
    assert stopped.status_code == 503 and stopped.json()["paid_again"], stopped.text
    assert len(calls) == 4 and "retry-after" not in stopped.headers
    set_row(data.world.db, "expires_at = created_at + 40000")
    refused = send(data)
    assert refused.status_code in (409, 503) and len(calls) == 4
    assert rows(data.world.db)[0]["state"] != "committed"
    spent(data, calls)


@pytest.mark.parametrize("fault", ["lease", "owner", "roles", "proof", "expiry"])
def test_lost_ownership_cannot_publish_or_silently_start_over(
    sample: Sample,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    data = remote(sample)
    accept(data, data.cases[0])
    original = AuditStore.chain_input_reads
    before = reads(data)

    def lose(*a: Any, **kw: Any) -> Any:
        result = original(*a, **kw)
        if fault == "roles":
            role(data, ["agent_author"])
        else:
            set_row(
                data.world.db,
                {
                    "lease": "lease_until=0",
                    "owner": "claim='replacement'",
                    "proof": "ids='bad'",
                    "expiry": "expires_at=0",
                }[fault],
            )
        return result

    monkeypatch.setattr(AuditStore, "chain_input_reads", lose)
    refused = send(data)
    assert refused.status_code in (403, 409, 410, 503) and "passed" not in refused.json()
    assert "retry-after" not in refused.headers
    assert len(calls) == 8 and reads(data) == before + 1
    [lost] = rows(data.world.db)
    assert lost["state"] != "committed"
    if fault == "owner":
        assert lost["state"] == "reserved" and lost["claim"] == "replacement"
    spent(data, calls)


@pytest.mark.parametrize("point", ["db.commit.before", "db.commit.after"])
def test_cut_the_final_write_separately_from_the_reads_and_meter(
    sample: Sample,
    calls: list[httpx.Request],
    point: str,
) -> None:
    data = remote(sample)
    accept(data, data.cases[0])
    seen: list[str] = []

    def lose(name: str, info: Mapping[str, Any]) -> None:
        claim = claimed()
        if claim and claim.answered_ids is not None and not seen:
            seen.append(name)
            raise StoreBusy("statement")

    with failpoints.install({point: lose}):
        reply = send(data)
    assert seen == [point] and len(calls) == 8
    spent(data, calls)
    if point.endswith("before"):
        assert reply.status_code == 503 and reply.json()["paid_again"], reply.text
        assert "retry-after" not in reply.headers
        assert send(data).status_code == 200 and len(calls) == 16
    else:
        assert reply.status_code == 200, reply.text
        assert send(data).headers[REPLAY] == "true" and len(calls) == 8
    spent(data, calls)


@contextmanager
def disposable(
    backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[str, Sample]]:
    databases: dict[str, AbstractContextManager[str]] = {
        "sqlite": nullcontext(str(tmp_path / "measure.db")),
        "postgres": postgres_target(),
        "pool": pooled_database(),
    }
    with (
        databases[backend] as target,
        contextmanager(store_world)(target, tmp_path, monkeypatch) as store,
    ):
        cases = _corrected(store)
        who = _author_reader(store)
        digest = _draft(store, who)
        dataset = _build(store, who, digest).json()["id"]
        data = Sample(store, who, dataset, digest, cases)
        accept(data, cases[0])
        yield target, data


@pytest.mark.parametrize("backend", ["sqlite", "postgres", "pool"])
def test_version_test_receipt_cost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    with disposable(backend, tmp_path, monkeypatch) as (_, data), ExitStack() as stack:
        database: Any = data.agents.store._db
        timed = database._lock_timed
        holds: list[float] = []

        def measure_hold(*a: Any, **kw: Any) -> None:
            with timing_the_lock() as timing:
                timed(*a, **kw)
            holds.append(timing.held_ms)

        monkeypatch.setattr(database, "times_lock", True)
        monkeypatch.setattr(database, "_lock_timed", measure_hold)
        trips = round_trips.install()
        stack.callback(round_trips.uninstall)
        for phase in ("plain", "keyed", "replay"):
            holds.clear()
            with trips.measure() as found:
                result = send(data, None if phase == "plain" else "cost")
            assert result.status_code == 200, result.text
            assert len(holds) == {"plain": 1, "keyed": 2, "replay": 0}[phase]
            if phase == "replay":
                assert not found.exclusive and result.headers[REPLAY] == "true"
            for session in found.exclusive:
                assert session.statements == session.held_trips == 1
            print(
                "test-receipt-cost",
                json.dumps(
                    {
                        "backend": backend,
                        "phase": phase,
                        "trips": found.round_trips,
                        "held_ms": holds,
                        "sessions": [
                            {
                                "site": s.site,
                                "shape": list(s.shapes),
                                "params": s.most_parameters,
                                "bytes": s.param_bytes,
                                "rows": s.rows_under_lock,
                            }
                            for s in found.exclusive
                        ],
                    }
                ),
            )


@pytest.mark.parametrize("backend", ["postgres", "pool"])
@pytest.mark.parametrize("stale", [False, True])
def test_unknown_guard_count_needs_the_exact_owner_and_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    stale: bool,
    calls: list[httpx.Request],
) -> None:
    with disposable(backend, tmp_path, monkeypatch) as (url, data):
        data = remote(data)
        accept(data, data.cases[0])
        database = data.agents.store._db
        opened = database.session
        before = reads(data)
        pids: list[int] = []
        lost = cut(completed=True, url=url, pids=pids)

        def entering(*a: Any, **kw: Any) -> Any:
            if stale and kw.get("exclusive") and reads(data) > before:
                set_row(data.world.db, "claim='another-owner'")
            return opened(*a, **kw)

        def lose(name: str, info: Mapping[str, Any]) -> None:
            claim = claimed()
            if claim and claim.answered_ids is not None and info["session"].exclusive:
                lost(name, info)

        monkeypatch.setattr(database, "session", entering)
        with failpoints.install({"db.commit.sent": lose}):
            reply = send(data)
        assert len(pids) == 1 and len(calls) == 8
        assert reads(data) == before + 1
        if stale:
            assert reply.status_code == 409 and "cases" not in reply.json()
            [key] = rows(data.world.db)
            assert key["state"] == "reserved" and key["claim"] == "another-owner"
        else:
            assert reply.status_code == 200, reply.text
            assert send(data).headers[REPLAY] == "true" and len(calls) == 8
        spent(data, calls)


@pytest.mark.parametrize("recycled", [False, True])
def test_a_late_owner_gets_the_winners_receipt_only_for_the_same_run(
    sample: Sample,
    recycled: bool,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    data = remote(sample)
    accept(data, data.cases[0])
    before = reads(data)
    arrived, finish = Event(), Event()
    decide = Decision.decide

    def pause(*a: Any, **kw: Any) -> Any:
        answer = decide(*a, **kw)
        if not arrived.is_set():
            arrived.set()
            assert finish.wait(timeout=20)
        return answer

    monkeypatch.setattr(Decision, "decide", pause)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(send, data)
        try:
            assert arrived.wait(timeout=20)
            [first] = rows(data.world.db)
            waiting = send(data)
            assert waiting.status_code == 409 and 1 <= int(waiting.headers["retry-after"]) <= 30
            assert len(calls) == 4
            set_row(data.world.db, "expires_at = 0" if recycled else "lease_until = 0")
            winner = send(data)
            assert winner.status_code == 200 and REPLAY not in winner.headers, winner.text
        finally:
            finish.set()
        stale = pending.result(timeout=20)
    if recycled:
        assert stale.status_code == 409 and stale.json()["paid_again"], stale.text
        assert REPLAY not in stale.headers and "retry-after" not in stale.headers
    else:
        assert stale.status_code == 200 and stale.json() == receipt(winner.json())
        assert stale.headers[REPLAY] == "true"
    assert send(data).json() == receipt(winner.json())
    [last] = rows(data.world.db)
    assert last["generation"] == first["generation"] + 1 and last["claim"] != first["claim"]
    assert (last["ids"].split()[0] != first["ids"].split()[0]) == recycled
    assert len(calls) == 12 and reads(data) == before + 1
    spent(data, calls)


def test_a_ledger_failure_cannot_be_turned_into_a_success(
    sample: Sample,
    calls: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = remote(sample)
    accept(data, data.cases[0])
    before = reads(data)
    attempts = []

    def busy(*a: Any, **kw: Any) -> None:
        attempts.append(1)
        raise StoreBusy("connection")

    monkeypatch.setattr(AuditStore, "add_usage", busy)
    reply = send(data)
    assert (
        reply.status_code == 503
        and reply.json()["paid_again"]
        and "retry-after" not in reply.headers
    )
    assert attempts == [1] and len(calls) == 8 and not charged(data)
    assert reads(data) == before + 1
    assert rows(data.world.db)[0]["state"] != "committed"
