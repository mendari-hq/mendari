# SPDX-License-Identifier: Apache-2.0
"""Page-local evidence must preserve engine /5's full and checkpoint verdicts."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from mendari import Agent, AuditStore, Decision
from mendari.core.audit import _verify
from mendari.core.db import Session
from tests.conftest import message
from tests.test_verify_complete import EMERGENCY, ROUTINE, SCREENED, rows, seq_of, tamper


@pytest.mark.parametrize("tail", [False, True])
def test_only_one_page_of_decision_records_and_one_batch_of_notes(
    triage_agent: Agent,
    store: AuditStore,
    monkeypatch: pytest.MonkeyPatch,
    tail: bool,
) -> None:
    engine = Decision(triage_agent, providers=SCREENED, store=store)
    root = engine(message(ROUTINE))
    assert store.record_checkpoint()["ok"]
    for i in range(8):
        child = engine.decide(message(ROUTINE), after=[root.id])
        store.record_feedback(child.id, rating="up", reporter="r", note=f"example {i}")
        store.record_outcome(child.id, final_label="billing", source="ehr", recorded_by="r")
    baseline = store.verify(notes=not tail, since_checkpoint=tail)
    assert baseline["ok"]
    if not tail:
        assert baseline["notes"] == {"checked": 8, "erased": 0, "unchecked": 0}
    seen: list[int] = []
    sizes: list[int] = []
    original = _verify._chain_break

    def observe(*args: Any, **kw: Any) -> Any:
        # Page-local record and row dictionaries. At most one extra direct parent here.
        seen.append(max(len(args[3]), len(args[4])))
        return original(*args, **kw)

    snapshot = store._db.snapshot

    @contextmanager
    def watch(*, long: bool = False) -> Iterator[Session]:
        with snapshot(long=long) as db:
            query = db.all

            def read(sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
                found = query(sql, params)
                if " FROM notes" in sql and "sealed" in sql:
                    sizes.append(len(found))
                return found

            monkeypatch.setattr(db, "all", read)
            yield db

    monkeypatch.setattr(store._db, "snapshot", watch)
    monkeypatch.setattr(_verify, "_chain_break", observe)
    monkeypatch.setattr(_verify, "_VERIFY_PAGE", 3)
    monkeypatch.setattr(_verify, "_VERIFY_BATCH", 2)
    assert store.verify(notes=not tail, since_checkpoint=tail) == baseline
    assert max(seen) <= 4
    if tail:
        assert not sizes
    else:
        assert sizes and max(sizes) <= 2 and sum(sizes) == 8


@pytest.mark.parametrize("page_size,batch", [(1, 1), (2, 1), (3, 2), (7, 2), (2000, 500)])
def test_predecessors_outcomes_and_later_erasure_cross_independent_boundaries(
    triage_agent: Agent,
    store: AuditStore,
    monkeypatch: pytest.MonkeyPatch,
    page_size: int,
    batch: int,
) -> None:
    engine = Decision(triage_agent, providers=SCREENED, store=store)
    root = engine(message(ROUTINE))
    store.record_feedback(root.id, rating="up", reporter="author", note="first")
    checkpoint = store.record_checkpoint()
    assert checkpoint["ok"]
    store.record_feedback(root.id, rating="up", reporter="second", note="after the cut")
    child = engine.decide(message(ROUTINE), after=[root.id])
    report = engine.decide(message(ROUTINE), after=[root.id, child.id])
    for label in ("billing", "nurse"):
        store.record_outcome(report.id, final_label=label, source="ehr", recorded_by="r")
    pending = engine(message(EMERGENCY))
    store.resolve_review(pending.id, final_label="nurse", reviewer="r", note="resolved")
    store.record_feedback(child.id, rating="down", reporter="staff", note="removed")
    store.erase_input(child.id, erased_by="staff", reason="request")
    monkeypatch.setattr(_verify, "_VERIFY_PAGE", page_size)
    monkeypatch.setattr(_verify, "_VERIFY_BATCH", batch)
    whole = store.verify(notes=True)
    tail = store.verify(since_checkpoint=True)
    assert whole["ok"] and tail["ok"] and whole["head"] == tail["head"]
    assert whole["notes"] == {"checked": 3, "erased": 1, "unchecked": 0}
    assert "notes" not in tail
    with pytest.raises(ValueError, match="full verification only"):
        store.verify(since_checkpoint=True, notes=True)
    assert tail["events"] == whole["events"] - checkpoint["events"]
    # The latest label is a row-level check on a full walk only.
    tamper(store, "UPDATE decisions SET observed_label='billing' WHERE id=?", (report.id,))
    assert store.verify(since_checkpoint=True) == tail
    assert store.verify(notes=True) == {
        "ok": False,
        "events": whole["events"],
        "broken_at": seq_of(store, report.id, "decision.created"),
        "reason": "decision",
    }
    assert store.verify(head="f" * 64) == {
        "ok": False,
        "events": whole["events"],
        "reason": "statement",
    }


def test_the_first_broken_creation_wins_across_unsorted_rows(
    triage_agent: Agent,
    store: AuditStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    monkeypatch.setattr(_verify, "_VERIFY_BATCH", 1)
    monkeypatch.setattr(_verify, "_VERIFY_PAGE", 1)
    engine = Decision(triage_agent, providers=SCREENED)
    inputs = message(ROUTINE)
    for name in ("zz", "a", "middle"):
        result = replace(engine(inputs), id=name, input_hash=store.phi.input_hash(inputs))
        store.record(result, inputs)
    assert store.verify()["ok"]
    tamper(store, "UPDATE decisions SET review_status='pending' WHERE id IN ('a','zz')")
    assert store.verify() == {"ok": False, "events": 3, "reason": "decision", "broken_at": 1}


def test_a_fresh_erase_is_outside_both_note_and_settlement_passes(
    triage_agent: Agent,
    store: AuditStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = Decision(triage_agent, providers=SCREENED, store=store)
    made = engine(message(ROUTINE))
    store.record_feedback(made.id, rating="up", reporter="staff", note="synthetic note")
    original = store.verify(notes=True)
    assert original["notes"]["checked"] == 1
    actions: list[str] = []
    pages = _verify._chain_pages

    def beside(db: Session, first: int | None, top: int | None) -> Iterator[list[dict[str, Any]]]:
        yield from pages(db, first, top)
        if not actions:
            actions.append("written")
            store.record_outcome(made.id, final_label="billing", source="ehr", recorded_by="r")
            store.erase_input(made.id, erased_by="staff", reason="request")

    monkeypatch.setattr(_verify, "_chain_pages", beside)
    assert store.verify(notes=True) == original
    current = store.verify(notes=True)
    assert current["ok"] and current["events"] > original["events"]
    assert current["notes"] == {"checked": 0, "erased": 1, "unchecked": 0}
    assert actions == ["written"]


@pytest.mark.parametrize("key", ["", None])
def test_no_lower_bound_can_skip_the_first_unchained_row(
    triage_agent: Agent,
    store: AuditStore,
    monkeypatch: pytest.MonkeyPatch,
    key: str | None,
) -> None:
    if key is None and store.backend != "sqlite":
        pytest.skip("Postgres primary keys cannot be null")
    engine = Decision(triage_agent, providers=SCREENED, store=store)
    engine(message(ROUTINE))
    record = rows(store, "SELECT * FROM decisions")[0]
    record["id"] = key
    names = ",".join(record)
    marks = ",".join("?" for _ in record)
    tamper(store, f"INSERT INTO decisions ({names}) VALUES ({marks})", tuple(record.values()))
    monkeypatch.setattr(_verify, "_VERIFY_BATCH", 1)
    assert store.verify() == {"ok": False, "reason": "decision", "events": 1, "unchained": 1}


@pytest.mark.parametrize("batch", [1, 2, 5, 500])
def test_invalid_text_and_binary_primary_keys_keep_the_legacy_count(
    triage_agent: Agent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: int
) -> None:
    with AuditStore(tmp_path / "ill-formed.db") as store:
        engine = Decision(triage_agent, providers=SCREENED, store=store)
        engine(message(ROUTINE))
        record = rows(store, "SELECT * FROM decisions")[0]
        names = ",".join(record)
        for raw in ("CAST(x'ff' AS TEXT)", "x'ff'", "CAST(x'fe' AS TEXT)", "x'fc'"):
            marks = ",".join(raw if key == "id" else "?" for key in record)
            values = tuple(v for key, v in record.items() if key != "id")
            tamper(store, f"INSERT INTO decisions ({names}) VALUES ({marks})", values)
        monkeypatch.setattr(_verify, "_VERIFY_BATCH", batch)
        assert store.verify() == {"ok": False, "reason": "decision", "events": 1, "unchained": 3}


def test_a_refill_releases_the_previous_batch_of_sealed_values(
    triage_agent: Agent, store: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    import weakref

    class Text(str):
        pass

    engine = Decision(triage_agent, providers=SCREENED, store=store)
    first = engine(message(ROUTINE))
    for i in range(10):
        store.record_feedback(first.id, rating="up", reporter=f"person-{i}", note="value")
    living: list[weakref.ReferenceType[Text]] = []
    peaks = []
    snapshot = store._db.snapshot

    @contextmanager
    def watch(*, long: bool = False) -> Iterator[Session]:
        with snapshot(long=long) as db:
            original = db.all

            def read(sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
                result: list[dict[str, Any]] = original(sql, params)
                if "FROM notes WHERE id IN" in sql:
                    for row in result:
                        row["sealed"] = Text(row["sealed"])
                        living.append(weakref.ref(row["sealed"]))
                    peaks.append(sum(ref() is not None for ref in living))
                return result

            monkeypatch.setattr(db, "all", read)
            yield db

    monkeypatch.setattr(store._db, "snapshot", watch)
    monkeypatch.setattr(_verify, "_VERIFY_BATCH", 3)
    assert store.verify(notes=True)["notes"]["checked"] == 10
    assert peaks == [3, 3, 3, 1]
    assert not any(ref() is not None for ref in living)
