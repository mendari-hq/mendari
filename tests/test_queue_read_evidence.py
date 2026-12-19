# SPDX-License-Identifier: Apache-2.0
"""The HTTP queue must account for each disclosure on the request that made it."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.core import tenancy
from mendari.server.app import create_app
from tests.conftest import encrypt_mode, encrypted_store
from tests.support import bench_data_http as http
from tests.support.bench_data import JSON, digest, encoded
from tests.support.bench_data_engine import HOT, SMALL, _agent, _decider, message
from tests.support.bench_data_fixture import count

Queue = tuple[AuditStore, httpx.Client, JSON, Path]


@pytest.fixture
def queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Queue]:
    """Three encrypted decisions, the original witness format and an in-process ASGI client."""
    encrypt_mode(monkeypatch)
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari")
    target = tmp_path / "queue.db"
    witness = tmp_path / "queue.jsonl"
    with encrypted_store(target) as store:
        decider = _decider(store, _agent(tmp_path, "routing", "1.0.0"))
        rows: list[JSON] = []
        for priority, org, rich in (
            ("stat", HOT, True),
            ("asap", SMALL, True),
            ("urgent", HOT, False),
        ):
            inputs = message(len(rows) + 1, priority, rich)
            with tenancy.acting_for(org):
                result = decider.decide(inputs)
                if rich:
                    store.record_feedback(result.id, rating="up", reporter="a", note="not shown")
            rows.append(
                {
                    "id": result.id,
                    "org": org,
                    "agent": result.agent_id,
                    "priority": priority,
                    "at": result.created_at,
                    "up": int(rich),
                    "followers": 0,
                    "actions": [a.id for a in result.actions or ()],
                    "outputs": sorted(result.outputs),
                    "input": digest(encoded(inputs)),
                }
            )
        witness.write_bytes(b"".join(encoded(row) + b"\n" for row in rows))
        # The 200-event smoke path asks once per cell. Only the three decisions above are needed.
        fixture: JSON = {
            "events": 200,
            "reviews": {"pending": 3},
            "queue_sha256": digest(encoded(rows)),
        }
        app = create_app(db_path=target, agents_paths=[tmp_path / "routing-1.0.0"])
        with TestClient(app, base_url=f"http://{http.HOST}") as client:
            yield store, cast(httpx.Client, client), fixture, witness


def test_valid_queue_keeps_the_original_counts_and_no_note_ids_in_the_report(
    queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    with tenancy.acting_for(HOT):
        queue[0].pending_reviews(reader="earlier")  # Outside this worker's interval.
    append = AuditStore._append_many

    def reordered(
        self: AuditStore, db: Any, event: str, entries: Sequence[tuple[str, Any]]
    ) -> list[JSON]:
        # Read events can arrive in a different decision order from the HTTP page.
        return append(self, db, event, sorted(entries, key=lambda e: "notes" in e[1]))

    monkeypatch.setattr(AuditStore, "_append_many", reordered)
    report = http._queue(*queue, None)
    assert report["audited_reads"] == 6 and len(report["cells"]) == 18
    assert report["deep_offset"] == 1
    assert all(cell["samples"] == 1 and "postgres" not in cell for cell in report["cells"].values())
    with queue[0]._db.snapshot() as db:
        assert all(
            row["id"].encode() not in encoded(report) for row in db.all("SELECT id FROM notes")
        )


@pytest.mark.parametrize(
    "fault", ["reader", "org", "feedback", "missing", "duplicate", "extra", "swap", "double", "id"]
)
def test_right_run_totals_cannot_hide_a_wrong_read(
    queue: Queue, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    store = queue[0]
    with store._db.snapshot() as db:
        feedback = db.one(
            "SELECT id FROM notes WHERE event = 'feedback.recorded' AND org = ?", (HOT,)
        )
        if fault == "double":
            queue[2]["events"] = count(db, "audit_events")  # Five repeats of the very same page.
    assert feedback
    append = AuditStore._append_many
    calls = 0

    def change(
        self: AuditStore, db: Any, event: str, entries: Sequence[tuple[str, Any]]
    ) -> list[JSON]:
        nonlocal calls
        assert event == "input.read"
        calls += 1
        if fault == "id" and calls <= 2:
            # The right number per page and the right totals per decision, all on the wrong pages.
            entries = [sorted(entries)[calls - 1]] * 2
        elif fault == "double" and calls <= 2:
            # Two identical requests are accounted for on just the first.
            entries = [*entries, *entries] if calls == 1 else []
        elif calls == 1:
            (rich, data), (plain, other) = sorted(entries, key=lambda e: "notes" not in e[1])
            first, second, third = data["notes"]
            if fault == "swap":
                rich, plain = plain, rich
            elif fault == "extra":
                other = {**other, "notes": [first]}
            else:
                changes: dict[str, JSON] = {
                    "reader": {"reader": f"viewer@{HOT}.example.org"},
                    "org": {"org": SMALL},
                    "feedback": {"notes": [feedback["id"], second, third]},
                    "missing": {"notes": [first, second]},
                    "duplicate": {"notes": [first, second, second]},
                }
                data = {**data, **changes[fault]}
            entries = [(rich, data), (plain, other)]
        return append(self, db, event, entries)

    monkeypatch.setattr(AuditStore, "_append_many", change)
    with pytest.raises(ValueError, match="wrong audited reads"):
        http._queue(*queue, None)


@pytest.mark.parametrize("when", ["50", "default", "501", "summary", "setup"])
def test_a_read_outside_the_reviewer_request_cannot_replace_its_own_audit(
    queue: Queue, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    store, client, _, _ = queue
    get, append, person = client.get, AuditStore._append_many, http._person
    moved = omitted = False

    def move() -> None:
        nonlocal moved
        with tenancy.acting_for(HOT):
            store.pending_reviews(reader=f"reviewer@{HOT}.example.org")
        moved = True

    def setup(store: AuditStore, org: str, role: str) -> Any:
        if when == "setup" and org == HOT and role == "reviewer":
            move()
        return person(store, org, role)

    def misplace(path: str, **kwargs: Any) -> httpx.Response:
        reply = get(path, **kwargs)
        page = kwargs["params"].get("limit", "default") if path == "/api/review" else "summary"
        if not moved and page == when:
            move()
        return reply

    def omit(
        self: AuditStore, db: Any, event: str, entries: Sequence[tuple[str, Any]]
    ) -> list[JSON]:
        nonlocal omitted
        if moved and not omitted and event == "input.read":
            omitted = True
            return []
        return append(self, db, event, entries)

    monkeypatch.setattr(client, "get", misplace)
    monkeypatch.setattr(http, "_person", setup)
    monkeypatch.setattr(AuditStore, "_append_many", omit)
    with pytest.raises(ValueError, match="wrong audited reads"):
        http._queue(*queue, None)
    assert moved


def test_summary_returns_aggregates_only(queue: Queue, monkeypatch: pytest.MonkeyPatch) -> None:
    client = queue[1]
    get = client.get

    def leak(path: str, **kwargs: Any) -> httpx.Response:
        reply = get(path, **kwargs)
        if path == "/api/review/summary":
            return httpx.Response(200, json=[{**row, "input": "synthetic"} for row in reply.json()])
        return reply

    monkeypatch.setattr(client, "get", leak)
    with pytest.raises(ValueError, match="wrong summary"):
        http._queue(*queue, None)


@pytest.mark.parametrize("fault", ["arguments", "summary", "feedback"])
def test_exact_values_are_required_even_when_ids_and_audit_events_match(
    queue: Queue, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    store, client, *_ = queue
    get = client.get
    changed = False

    def substituted(path: str, **kwargs: Any) -> httpx.Response:
        nonlocal changed
        reply = get(path, **kwargs)
        if path == "/api/review/summary" and fault == "summary":
            summary = reply.json()
            for item in summary:
                for key in ("stat", "asap", "urgent"):
                    if item[key] in (0, 1):
                        item[key] = bool(item[key])
                        changed = True
            return httpx.Response(200, json=summary)
        if path == "/api/review" and fault != "summary":
            rows = reply.json()
            for row in rows:
                if fault == "feedback" and row["feedback_up"] in (0, 1):
                    row["feedback_up"] = bool(row["feedback_up"])
                    changed = True
                for action in row.get("actions", []):
                    if fault == "arguments" and action.get("arguments") is not None:
                        action["arguments"] = {"queue": "another-team"}
                        # A matching hash in the response must not replace the original.
                        action["arguments_hash"] = store.phi.arguments_hash(action["arguments"])
                        changed = True
            return httpx.Response(200, json=rows)
        return reply

    monkeypatch.setattr(client, "get", substituted)
    with pytest.raises(ValueError, match=r"wrong (action arguments|summary|queue counts)"):
        http._queue(*queue, None)
    assert changed


class _Meter:
    """A deterministic clock and the reset-on-take counter used by bench_chain."""

    def __init__(self) -> None:
        self.now = 0
        self.costs: list[int] = []

    def charge(self, cost: int) -> None:
        self.now += cost
        self.costs.append(cost)

    def perf_counter_ns(self) -> int:
        return self.now * 1_000_000

    def take(self) -> JSON:
        self.now += 100
        costs, self.costs = self.costs, []
        return {
            "round_trips": sum(costs),
            "sessions": len(costs),
            "connections": costs.count(1),
            "statements": [cost for cost in costs if cost % 2 == 0],
            "queued": costs,
            "held": [cost for cost in costs if cost % 2 == 0],
            "lock_wait": [1 for cost in costs if cost % 2 == 0],
        }


def test_only_gets_count_even_when_evidence_and_setup_cost_more_than_requests(
    queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, client, fixture, _ = queue
    meter = _Meter()
    samples = 0
    get = client.get

    def measured(path: str, **kwargs: Any) -> httpx.Response:
        nonlocal samples
        if kwargs.get("params", {}).get("limit") == "50":
            meter.charge(samples % 5 + 1)
            samples += 1
        else:
            meter.charge(100)
        return get(path, **kwargs)

    def charge_for(function: Any) -> Any:
        def charged(*args: Any, **kwargs: Any) -> Any:
            meter.charge(100)
            return function(*args, **kwargs)

        return charged

    monkeypatch.setattr(http, "time", meter)
    monkeypatch.setattr(http, "elapsed", lambda start: (meter.perf_counter_ns() - start) / 1e6)
    monkeypatch.setattr(store._db, "snapshot", charge_for(store._db.snapshot))
    # The deep page's read, whichever read it takes: at `/6` the queue's indexes serve it in a
    # session of its own, where a store without them took a snapshot (charged above).
    monkeypatch.setattr(store, "query", charge_for(store.query))
    monkeypatch.setattr(store, "decision_events", charge_for(store.decision_events))
    monkeypatch.setattr(store, "smart_put", charge_for(store.smart_put))
    monkeypatch.setattr(client, "get", measured)
    # Exercise five repeats with the same tiny store.
    with store._db.snapshot() as db:
        fixture["events"] = count(db, "audit_events")
    report = http._queue(*queue, meter)
    assert samples == 90 and report["audited_reads"] == 30
    assert report["elapsed_ms"] == 270 and report["deep_ms"] == 100
    for cell in report["cells"].values():
        assert cell["values_ms"] == [1, 2, 3, 4, 5]
        assert cell["postgres"] == {
            "round_trips": 15,
            "sessions": 5,
            "connections_opened": 1,
            "locks": 2,
            "max_statements_under_lock": 4,
            "pool_wait_ms": 15000,
            "lock_wait_ms": 2000,
            "lock_held_ms": 6000,
        }
