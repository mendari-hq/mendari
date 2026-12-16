# SPDX-License-Identifier: Apache-2.0
"""A real mounted cut, one ASGI caller, no service or scheduled load."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import asdict, replace
from fractions import Fraction
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import httpx

from mendari import AuditStore
from tests.support import bench_data, bench_mounted
from tests.support.bench_scale_limits import Limits
from tests.support.child_env import measured
from tests.support.e7_soak import Observation
from tests.support.e7_soak_plan import PROBES, Offer, Plan

WORK = {"decision": 60, "queue": 15, "review": 10, "retry": 5, "proof": 5, "registry": 5}
EXTRA = {"live": 1, "queue_probe": 1, "hold": 1, "lift": 1}


@pytest.fixture(scope="module")
def mounted(request: pytest.FixtureRequest) -> Iterator[bench_mounted.Prepared]:
    with (
        patch.dict(os.environ, measured({}), clear=True),
        bench_mounted.prepare(
            bench_mounted.Recipe(200),
            "sqlite",
            limits=Limits(1024, 256, 128, 120),
            layout=request.config.pluginmanager.get_plugin("layout-hook"),
        ) as trial,
    ):
        yield trial


@pytest.fixture
def clone(
    mounted: bench_mounted.Prepared, monkeypatch: pytest.MonkeyPatch
) -> Iterator[bench_mounted.Copy]:
    # Remove conftest's install defaults before asking for an isolated copy.
    for name in list(os.environ):
        if name.startswith(bench_data.SETTINGS):
            monkeypatch.delenv(name)
    with mounted.copy() as db:
        assert (
            db.checks["engine"]["verified_events"]
            == db.checks["registry"]["verified_events"]
            == 200
        )
        yield db
    assert not Path(db.target).exists() and not db.folder.exists()


def test_control_uses_real_slots_without_rescaling_the_schedule() -> None:
    from tests.support.e7_mixed import control_offers

    offers = control_offers()
    plan = Plan(Fraction(25, 9), seed=41, jobs=False, control_minutes=35)
    assert len(offers) == 104
    assert tuple(offers[:100]) == tuple(plan.offers(0))
    assert tuple(offers[100:]) == tuple(
        next(o for o in plan.offers(30) if o.operation == name) for name, *_ in PROBES
    )
    assert Counter(o.operation for o in offers) == WORK | EXTRA
    assert Counter(o.owner for o in offers[:100]) == {
        0: 80,
        1: 10,
        2: 5,
        3: 1,
        16: 1,
        29: 1,
        42: 1,
        55: 1,
    }


def test_mounted_control_checks_the_real_mix_and_reopens_both_chains(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.support.e7_mixed import control_offers, mixed

    offers = control_offers()
    sent = TestClient.send
    times: list[int] = []
    paths: Counter[tuple[str, str]] = Counter()

    def sample_ns() -> int:
        times.append(time.monotonic_ns())
        return times[-1]

    def seen(self: TestClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        assert len(times) % 2 == 1
        path = request.url.path
        if path.endswith("/feedback"):
            path = "feedback"
        if path.startswith("/api/log/receipts/"):
            path = "receipt"
        if path.startswith("/api/holds/"):
            path = "lift"
        if path.endswith("/decide"):
            path = "retry" if "Idempotency-Key" in request.headers else "decide"
        if path == "/api/review":
            assert request.url.query == b"limit=50"
        paths[request.method, path] += 1
        return sent(self, request, **kwargs)

    before = dict(os.environ)
    with mixed(clone, offers, clock_ns=sample_ns) as trial:
        assert not times
        monkeypatch.setattr(TestClient, "send", seen)
        for n, offer in enumerate(offers):
            answer = trial.dispatch(offer)
            assert len(times) == 2 * (n + 1)
            assert type(answer) is Observation
            status = {"registry": 201, "hold": 201, "lift": 204}.get(offer.operation, 200)
            assert asdict(answer) == {
                **asdict(offer),
                "sent_ns": times[-2],
                "end_ns": times[-1],
                "status": status,
                "useful": True,
                "retry_after": False,
            }
        counts = trial.finish()
    assert before == dict(os.environ)
    assert paths == {
        ("POST", "decide"): 60,
        ("GET", "/api/review"): 16,
        ("POST", "feedback"): 10,
        ("POST", "retry"): 5,
        ("GET", "receipt"): 5,
        ("POST", "/api/registry/sites"): 5,
        ("GET", "/api/health/live"): 1,
        ("POST", "/api/holds"): 1,
        ("DELETE", "lift"): 1,
    }
    # The starting queues and the real new decisions determine the exact page sizes.
    # 22 prepared decisions (10 + 5 + 5 + two empty queues), six new organizations,
    # one deployment record and an independent lift target precede the 104 dispatches.
    assert counts == {
        **WORK,
        **EXTRA,
        "work": 100,
        "probes": 4,
        "ready_decisions": 22,
        "ready_keys": 5,
        "ready_holds": 1,
        "ready_organizations": 6,
        "audited_reads": 593,
        "probe_audited_reads": 50,
        "engine_start": 200,
        "registry_start": 200,
        "engine_ready": 230,
        "registry_ready": 200,
        "engine_end": 945,
        "registry_end": 205,
        "expired_inputs": 20,
        "expired_notes": clone.fixture["engine"]["expired"]["notes"],
        "expired_written": clone.fixture["engine"]["expired"]["written"],
        "expired_keys": 3,
        "expired_tickets": 4,
    }
    assert all(type(n) is int and n >= 0 for n in counts.values())
    # Read back independently after every app and worker handle has closed.
    with closing(sqlite3.connect(Path(clone.target).as_uri() + "?mode=ro", uri=True)) as db:
        for table, number in {
            "audit_events": 945,
            "hub_events": 205,
            "log_leaves": 947,
            "hub_log_leaves": 207,
            "decisions": 182,
            "hub_sites": 9,
            "idempotency_keys": 8,
        }.items():
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (number,)
        assert db.execute(
            "SELECT count(*) FROM audit_events WHERE event='input.read'"
        ).fetchone() == (643 + clone.fixture["engine"]["by_event"].get("input.read", 0),)
        assert db.execute("SELECT count(*) FROM decisions WHERE org='e7-63'").fetchone() == (0,)
        assert db.execute(
            "SELECT count(*), count(lifted_at) FROM automation_holds WHERE org='e7-64'"
        ).fetchone() == (2, 1)
    stdout, stderr = capsys.readouterr()
    for marker in ("E7-SYNTHETIC", "e7-00", "cookie", "user:", "request_id", clone.target):
        assert marker not in stdout + stderr + json.dumps(counts)


def one(operation: str, owner: int = 0) -> Offer:
    return Offer(0, 0, 0, operation, owner)


def test_reject_invalid_and_substituted_offers_before_a_send(clone: bench_mounted.Copy) -> None:
    from tests.support.e7_mixed import mixed

    planned = one("decision")
    bad = (
        one("unknown"),
        one("decision", 63),
        one("queue_probe", 1),
        one("live"),
        one("hold", 0),
        one("decision", False),
        replace(planned, due_ns=-1),
    )
    for declared in ((), (planned, planned), (planned, one("queue")), *((o,) for o in bad)):
        with pytest.raises(ValueError), mixed(clone, declared):
            pytest.fail("bad schedule")
    with (
        pytest.raises(ValueError),
        mixed(clone, [planned], clock_ns=lambda: pytest.fail("sent another offer")) as trial,
    ):
        trial.dispatch(replace(planned, owner=1))


def test_cannot_omit_or_double_count_an_offer(clone: bench_mounted.Copy) -> None:
    from tests.support.e7_mixed import mixed

    live = one("live", -1)
    with pytest.raises(ValueError), mixed(clone, [live, replace(live, slot=1)]) as trial:
        trial.dispatch(live)
        with pytest.raises(ValueError):
            trial.dispatch(live)
        trial.finish()
        pytest.fail("accepted incomplete evidence")


@pytest.mark.parametrize("store", ["engine", "registry"])
@pytest.mark.parametrize("when", ["start", "end"])
def test_chain_tampering_fails_even_away_from_the_last_row(
    clone: bench_mounted.Copy, store: str, when: str
) -> None:
    from tests.support.e7_mixed import mixed

    def alter() -> None:
        table = "audit_events" if store == "engine" else "hub_events"
        with closing(sqlite3.connect(clone.target)) as db, db:
            db.execute(
                f"UPDATE {table} SET hash = 'broken' WHERE seq=(SELECT min(seq) FROM {table})"
            )

    if when == "start":
        alter()
    probe = one("live", -1)
    with pytest.raises(ValueError), mixed(clone, [probe]) as trial:
        assert when == "end"
        trial.dispatch(probe)
        alter()
        trial.finish()
        pytest.fail("accepted incomplete evidence")


@pytest.mark.parametrize(
    ("operation", "field", "substitute"),
    [
        ("decision", "recommendation", "appointment"),
        ("queue", "org", "e7-01"),
        ("queue", "recommendation", "different"),
        ("review", "reporter", "someone-else"),
        ("retry", "id", "a-different-id"),
        ("proof", "proof", []),
        ("registry", "name", "another site"),
        ("hold", "org", "e7-00"),
        ("live", "status", "unready"),
    ],
)
def test_a_success_status_and_the_right_write_cannot_excuse_a_substitute_reply(
    clone: bench_mounted.Copy,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    field: str,
    substitute: Any,
) -> None:
    from tests.support.e7_mixed import mixed

    offer = one(operation, {"hold": 64, "live": -1}.get(operation, 0))
    sent = TestClient.send
    tampered = False

    def change(self: TestClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        nonlocal tampered
        answer = sent(self, request, **kwargs)
        assert answer.is_success
        body = answer.json()
        item = body[0] if isinstance(body, list) else body
        assert field in item and item[field] != substitute
        item[field] = substitute
        tampered = True
        return httpx.Response(
            answer.status_code, headers=answer.headers, request=request, json=body
        )

    with pytest.raises(ValueError), mixed(clone, [offer]) as trial:
        monkeypatch.setattr(TestClient, "send", change)
        trial.dispatch(offer)
        pytest.fail("accepted a substituted result")
    assert tampered


def test_a_valid_receipt_for_the_same_owner_but_the_wrong_decision_fails(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.e7_mixed import mixed

    first = one("proof")
    second = replace(first, slot=1)
    original = TestClient.send
    saved: list[bytes] = []

    def reuse(self: TestClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        answer = original(self, request, **kwargs)
        assert answer.status_code == 200
        saved.append(answer.content)
        return httpx.Response(200, content=saved[0], request=request, headers=answer.headers)

    with pytest.raises(ValueError), mixed(clone, [first, second]) as trial:
        monkeypatch.setattr(TestClient, "send", reuse)
        assert trial.dispatch(first).useful
        trial.dispatch(second)
        pytest.fail("accepted a different receipt")
    assert len(saved) == 2 and saved[0] != saved[1]


def test_a_queue_read_needs_its_own_exact_durable_audit(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.e7_mixed import mixed

    original = AuditStore._append_many
    changed = False

    def swap(
        self: AuditStore, db: Any, event: str, entries: Sequence[tuple[str, Any]]
    ) -> list[dict[str, Any]]:
        nonlocal changed
        assert event == "input.read"
        entries = list(entries)
        decision, data = entries[0]
        entries[0] = (decision, {**data, "reader": "another-reader"})
        changed = True
        return original(self, db, event, entries)

    offer = one("queue_probe")
    with pytest.raises(ValueError), mixed(clone, [offer]) as trial:
        monkeypatch.setattr(AuditStore, "_append_many", swap)
        trial.dispatch(offer)
        pytest.fail("accepted a substituted result")
    assert changed


@pytest.mark.parametrize("fault", ["missing_header", "rewritten_key", "extra_decision"])
def test_a_keyed_replay_needs_the_same_live_row_and_no_second_effect(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from tests.support.e7_mixed import mixed

    sent = TestClient.send
    changed = False

    def change(self: TestClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        nonlocal changed
        answer = sent(self, request, **kwargs)
        assert answer.headers["Idempotent-Replayed"] == "true"
        if fault == "missing_header":
            del answer.headers["Idempotent-Replayed"]
        elif fault == "rewritten_key":
            with closing(sqlite3.connect(clone.target)) as db, db:
                rows = db.execute(
                    "UPDATE idempotency_keys SET generation=generation+1 WHERE ids=?",
                    (answer.json()["id"],),
                )
                assert rows.rowcount == 1
        else:
            del request.headers["Idempotency-Key"]
            assert sent(self, request, **kwargs).is_success
        changed = True
        return answer

    offer = one("retry")
    with pytest.raises(ValueError), mixed(clone, [offer]) as trial:
        monkeypatch.setattr(TestClient, "send", change)
        trial.dispatch(offer)
        pytest.fail("accepted a substituted result")
    assert changed


def test_never_use_a_different_target_or_an_incomplete_queue_witness(
    clone: bench_mounted.Copy, tmp_path: Path
) -> None:
    from tests.support.e7_mixed import mixed

    with (
        patch.dict(os.environ, {"MENDARI_RATE_LIMITS": "off"}),
        pytest.raises(ValueError, match="inherited settings"),
        mixed(clone, [one("queue")]),
    ):
        pytest.fail("inherited settings")
    alternative = tmp_path / "unused.db"
    with pytest.raises(ValueError), mixed(replace(clone, target=str(alternative)), [one("queue")]):
        pytest.fail("wrong database")
    assert not alternative.exists()
    clone.queue.write_bytes(b"")
    with pytest.raises(ValueError), mixed(clone, [one("queue")]):
        pytest.fail("missing witness")


def test_wrong_owner_with_a_real_decision_and_a_valid_commit_must_fail(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support import bench_data_http
    from tests.support.e7_mixed import mixed

    sent = TestClient.send
    changed = False
    planned = one("decision")
    with pytest.raises(ValueError), mixed(clone, [planned]) as trial:
        with AuditStore(clone.target, phi=clone.engine.phi) as store:
            other, _ = bench_data_http._person(store, "e7-01", "reviewer")

        def reroute(self: TestClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
            nonlocal changed
            request.headers.update(other)
            answer = sent(self, request, **kwargs)
            assert answer.status_code == 200
            with closing(sqlite3.connect(clone.target)) as db:
                row = db.execute("SELECT org FROM decisions WHERE id=?", (answer.json()["id"],))
                assert row.fetchone() == ("e7-01",)
            changed = True
            return answer

        monkeypatch.setattr(TestClient, "send", reroute)
        trial.dispatch(planned)
        pytest.fail("accepted a committed decision by another owner")
    assert changed


def test_preflight_refuses_an_unavailable_receipt_without_sampling_the_clock(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.core.log.receipts import Receipts
    from tests.support.e7_mixed import mixed

    monkeypatch.setattr(Receipts, "find", lambda *args, **kwargs: None)
    with (
        pytest.raises(ValueError),
        mixed(clone, [one("proof", 29)], clock_ns=lambda: pytest.fail("timed setup")),
    ):
        pytest.fail("no signed receipt")


def test_acknowledged_feedback_must_survive_reopen(clone: bench_mounted.Copy) -> None:
    from tests.support.e7_mixed import mixed

    rate = one("review", 16)
    with pytest.raises(ValueError), mixed(clone, [rate]) as trial:
        assert trial.dispatch(rate).useful
        with closing(sqlite3.connect(clone.target)) as db, db:
            changed = db.execute(
                "UPDATE feedback SET rating='down' WHERE reporter='reviewer@e7-16.example.org'"
            )
            assert changed.rowcount == 1
        trial.finish()
        pytest.fail("acknowledgement survived a different stored rating")


def test_an_unrelated_commit_between_dispatches_cannot_pay_for_a_missing_read(
    clone: bench_mounted.Copy,
) -> None:
    from mendari.core import tenancy
    from tests.support.e7_mixed import mixed

    live, page = one("live", -1), replace(one("queue"), slot=1)
    with pytest.raises(ValueError), mixed(clone, [live, page]) as trial:
        assert trial.dispatch(live).useful
        with AuditStore(clone.target, phi=clone.engine.phi) as store, tenancy.acting_for("e7-00"):
            assert store.pending_reviews(reader="reviewer@e7-00.example.org")
        trial.dispatch(page)
        pytest.fail("unattributed read")


def test_a_lift_needs_a_committed_change_even_if_the_route_returns_204(
    clone: bench_mounted.Copy, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.e7_mixed import mixed

    def false_ack(*args: Any, **kwargs: Any) -> bool:
        return True

    lift = one("lift", 64)
    with pytest.raises(ValueError), mixed(clone, [lift]) as trial:
        monkeypatch.setattr(AuditStore, "lift_hold", false_ack)
        trial.dispatch(lift)
        pytest.fail("accepted a missing lift")
