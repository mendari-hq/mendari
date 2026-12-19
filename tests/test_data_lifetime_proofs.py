# SPDX-License-Identifier: Apache-2.0
"""Local, synthetic witnesses for specific dispositions. Never issue a database-wide verdict."""

from __future__ import annotations

import base64
import hashlib
import json
import time
import unicodedata
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import Agent, AuditStore, Decision, load_agent
from mendari.core import clock, tenancy
from mendari.core.agent_store import AgentStore, StoreError
from mendari.core.phi import PhiPolicy
from mendari.core.written import WrittenStore
from mendari.errors import NoteError
from mendari.evals import load_dataset, written
from mendari.evals.corrections import jsonl
from mendari.evals.store_jobs import JobStore
from mendari.hub import archive
from mendari.hub.registry import RegistryStore
from mendari.providers.judge import Judge
from tests import test_data_lifetime_fields as last
from tests import test_data_lifetime_grading as grading
from tests import test_data_lifetime_identity as identity
from tests import test_data_lifetime_media as media
from tests import test_data_lifetime_records as records
from tests import test_data_lifetime_registry as registry_rows
from tests import test_data_lifetime_text as prose
from tests import test_data_lifetime_uploads as uploads
from tests.conftest import INPUT_HASH_KEY, ROOT, encrypted_store, message
from tests.support import data_lifetime as lifetime
from tests.support import data_lifetime_scan
from tests.support.data_lifetime_scan import inspect_store, locations
from tests.support.registry import triage_copy
from tests.test_improvement_sources import MARKER, ORG_A, ORG_B, refused, reviewed
from tests.test_written_store import graders

INPUT = "synthetic-iris-23"
EVIDENCE = "synthetic-indigo-71"
REVIEW = "synthetic-review-53"
RATING = "synthetic-rating-17"
CONTROL = "synthetic-olive-29"
MARKERS = {
    "input": INPUT,
    "evidence": EVIDENCE,
    "review": REVIEW,
    "rating": RATING,
    "other": CONTROL,
}


def _record(store: AuditStore, agent: Agent, keep: Literal["full", "hash"] = "full") -> str:
    """Inject a distinct evidence string before the real record writer splits the bodies."""
    inputs = message(INPUT)
    result = Decision(agent)(inputs)
    question = result.primary
    answer = replace(result.answers[question], evidence=(EVIDENCE,))
    store.record(
        replace(result, answers={**result.answers, question: answer}), inputs, store_input=keep
    )
    return result.id


def test_covered_source(db_target: str, triage_agent: Agent) -> None:
    with encrypted_store(db_target) as store:
        with tenancy.acting_for(ORG_B):
            other = Decision(triage_agent, store=store)(message(CONTROL))
        with tenancy.acting_for(ORG_A):
            case = _record(store, triage_agent)
            review = store.resolve_review(
                case, reviewer="reviewer", final_label="nurse", note=REVIEW
            )
            rating = store.record_feedback(case, rating="down", reporter="rater", note=RATING)
            shown = store.get(case, reader="reviewer")
            assert shown is not None and shown["record"]["input"] == message(INPUT)
            assert EVIDENCE in json.dumps(shown["record"]["answers"])
            assert {e["note"] for e in shown["events"] if e.get("note")} == {REVIEW, RATING}
            assert store.verify(notes=True)["notes"] == {"checked": 2, "erased": 0, "unchecked": 0}
        before = inspect_store(db_target, store.phi, MARKERS)
        assert before == {
            "input": ["decision_inputs.ciphertext"],
            "evidence": ["decision_inputs.details"],
            "review": ["notes.sealed"],
            "rating": ["notes.sealed"],
            "other": ["decision_inputs.ciphertext"],
        }
        with tenancy.acting_for(ORG_A):
            store.erase_note(rating["note_ref"]["id"], erased_by="operator", reason="request")
            interim = {name: fields for name, fields in before.items() if name != "rating"}
            assert inspect_store(db_target, store.phi, MARKERS) == interim
    with encrypted_store(db_target) as store, tenancy.acting_for(ORG_A):
        assert inspect_store(db_target, store.phi, MARKERS) == interim
        assert store.verify(notes=True)["notes"] == {"checked": 1, "erased": 1, "unchecked": 0}
        erased = store.erase_input(case, erased_by="operator", reason="request")
        assert erased["input"] and not erased["still_in_chain"]
        assert erased["notes"] == [review["note_ref"]["id"]]
        assert inspect_store(db_target, store.phi, MARKERS) == {
            "other": ["decision_inputs.ciphertext"]
        }
        with pytest.raises(NoteError, match="keeps no input or note"):
            store.erase_input(case, erased_by="operator", reason="request")

    with encrypted_store(db_target) as reopened:
        assert inspect_store(db_target, reopened.phi, MARKERS) == {
            "other": ["decision_inputs.ciphertext"]
        }
        with tenancy.acting_for(ORG_A):
            after = reopened.get(case, reader="reviewer")
            assert after is not None and after["record"]["input"] is None
            assert all(not a["evidence"] for a in after["record"]["answers"].values())
            assert [e["note_status"] for e in after["events"] if "note_status" in e] == [
                "erased",
                "erased",
            ]
        with tenancy.acting_for(ORG_B):
            control = reopened.get(other.id, reader="reviewer")
            assert control is not None and control["record"]["input"] == message(CONTROL)
        with reopened._db.snapshot() as db:
            assert not db.all("SELECT * FROM decision_inputs WHERE decision_id = ?", (case,))
            notes = db.all("SELECT sealed, erased_at FROM notes WHERE decision_id = ?", (case,))
            assert len(notes) == 2 and all(n["sealed"] is None and n["erased_at"] for n in notes)
        verified = reopened.verify(notes=True)
        assert verified["ok"] and verified["notes"] == {"checked": 0, "erased": 2, "unchecked": 0}


@pytest.mark.parametrize("source", ["command", "schedule"])
def test_covered_cutoff(
    db_target: str, triage_agent: Agent, source: Literal["command", "schedule"]
) -> None:
    cutoff = datetime(2026, 10, 8, 13, 50, 0, 123000, UTC)
    tick = timedelta(milliseconds=1)
    now = cutoff - tick
    markers = {"before": INPUT, "equal": EVIDENCE, "after": CONTROL, "newer": REVIEW}
    with (
        clock.override(utc=lambda: now, monotonic=time.monotonic, chain_uses_clock=True),
        encrypted_store(db_target) as store,
    ):
        decide = Decision(triage_agent, store=store)
        first = decide(message(INPUT))
        now = cutoff
        decide(message(EVIDENCE))
        now = cutoff + tick
        decide(message(CONTROL))
        store.resolve_review(first.id, reviewer="reviewer", final_label="nurse", note=REVIEW)
        expected = {
            "before": ["decision_inputs.ciphertext"],
            "equal": ["decision_inputs.ciphertext"],
            "after": ["decision_inputs.ciphertext"],
            "newer": ["notes.sealed"],
        }
        assert inspect_store(db_target, store.phi, markers) == expected
        now = cutoff + timedelta(days=1)
        result = store.purge(1, source=source)
        assert (result["inputs"], result["notes"], result["source"]) == (1, 0, source)
        del expected["before"]
        # A newer note has its own clock. This assertion deliberately counts the survivor.
        assert inspect_store(db_target, store.phi, markers) == expected
        assert store.purge(1, source=source)["inputs"] == 0
        now += 2 * tick
        result = store.purge(1, source=source)
        assert (result["inputs"], result["notes"]) == (2, 1)
        assert not inspect_store(db_target, store.phi, markers)
        assert store.verify(notes=True)["ok"]
    with encrypted_store(db_target) as reopened:
        assert not inspect_store(db_target, reopened.phi, markers)
        assert reopened.verify(notes=True)["ok"]


@pytest.mark.parametrize("deployment", ["hash", "encrypt", "off"])
def test_covered_omission(db_target: str, triage_agent: Agent, deployment: str) -> None:
    policies = {"hash": PhiPolicy("hash", hash_key=INPUT_HASH_KEY), "off": PhiPolicy()}
    with (
        encrypted_store(db_target)
        if deployment == "encrypt"
        else AuditStore(db_target, phi=policies[deployment])
    ) as store:
        case = _record(store, triage_agent, keep="full" if deployment == "hash" else "hash")
        if deployment == "hash":
            with pytest.raises(NoteError, match="keeps no free text"):
                store.resolve_review(case, reviewer="reviewer", final_label="nurse", note=REVIEW)
        row = store.get(case, reader="reviewer")
        assert row is not None and row["record"]["input_hash"] and row["record"]["input"] is None
        with store._db.snapshot() as db:
            assert not db.all("SELECT * FROM decision_inputs")
        assert not inspect_store(db_target, store.phi, MARKERS)
        assert store.verify(notes=True)["ok"]
    with AuditStore(db_target, phi=store.phi) as reopened:
        assert not inspect_store(db_target, reopened.phi, MARKERS)
        assert reopened.verify(notes=True)["ok"]


def test_unsupported_immutable_input(db_target: str, triage_agent: Agent) -> None:
    with AuditStore(db_target, phi=PhiPolicy()) as store:
        case = _record(store, triage_agent)
        expected = {"input": ["decisions.record"], "evidence": ["decisions.record"]}
        assert inspect_store(db_target, store.phi, MARKERS) == expected
        with pytest.raises(NoteError, match="chained record holds its input and evidence"):
            store.erase_input(case, erased_by="operator", reason="request")
        assert inspect_store(db_target, store.phi, MARKERS) == expected
        assert store.verify(notes=True)["ok"]
    with AuditStore(db_target, phi=PhiPolicy()) as reopened:
        assert inspect_store(db_target, reopened.phi, MARKERS) == expected
        assert reopened.verify(notes=True)["ok"]


def test_retained_legacy(db_target: str, triage_agent: Agent) -> None:
    with AuditStore(db_target, phi=PhiPolicy()) as store:
        case = _record(store, triage_agent)
        store.resolve_review(case, reviewer="reviewer", final_label="nurse", note=REVIEW)
        with store._db.snapshot() as db:
            original = db.one("SELECT record FROM decisions WHERE id = ?", (case,))
        assert inspect_store(db_target, store.phi, MARKERS) == {
            "input": ["decisions.record"],
            "evidence": ["decisions.record"],
            "review": ["notes.sealed"],
        }
        erased = store.erase_input(case, erased_by="operator", reason="request")
        assert erased["still_in_chain"] and not erased["input"] and len(erased["notes"]) == 1
        assert store.purge(0, source="command")["inputs"] == 0
    with encrypted_store(db_target) as reopened:
        assert inspect_store(db_target, reopened.phi, MARKERS) == {
            "input": ["decisions.record"],
            "evidence": ["decisions.record"],
        }
        with reopened._db.snapshot() as db:
            assert db.one("SELECT record FROM decisions WHERE id = ?", (case,)) == original
        assert reopened.verify(notes=True)["ok"]


def test_covered_improvement(tmp_path: Path, db_target: str, triage_agent: Agent) -> None:
    markers = {
        "gone": f"hello? {MARKER} {ORG_A}",
        "sibling": f"an appointment {MARKER} {ORG_A}",
        "other": f"hello? {MARKER} {ORG_B}",
    }
    with encrypted_store(db_target) as store:
        mine = reviewed(store, tmp_path, triage_agent)
        other = reviewed(store, tmp_path, triage_agent, ORG_B)
        made, control = mine.add(), other.add()
        dataset = made["id"]
        assert made["sealed"] and mine.agents.dataset_records(ORG_A, dataset) == mine.records
        jobs = JobStore(mine.agents, served=dict, decision_for=lambda a, p: Decision(a))
        job = jobs.create(ORG_A, by="author", digest=mine.digest, dataset={"id": dataset})
        assert job["state"] == "queued"
        before = {name: ["decision_inputs.ciphertext", "store_datasets.data"] for name in markers}
        assert inspect_store(db_target, store.phi, markers) == before
        removed = next(
            row["id"] for row in mine.records if row["input"] == message(markers["gone"])
        )
        with tenancy.acting_for(ORG_A):
            assert store.erase_input(removed, erased_by="operator", reason="request")["input"]
        with pytest.raises(StoreError) as denied:
            mine.add()
        assert denied.value.status == 409
        with pytest.raises(StoreError) as denied:
            mine.agents.decide_proposal(
                ORG_A, mine.digest, dataset, removed, by="author", accept=True
            )
        assert denied.value.status == 409
        state = jobs.advance(ORG_A, job["id"], reader="reviewer")
        assert state["state"] == "failed" and state["done"] == 0 and not state["report_id"]
        assert store.verify(notes=True)["ok"]

    with encrypted_store(db_target) as reopened:
        agents = AgentStore(reopened, scratch=tmp_path / "reopened")
        with pytest.raises(StoreError) as denied:
            agents.dataset_records(ORG_A, dataset)
        assert denied.value.status == 409
        assert agents.dataset_records(ORG_B, control["id"]) == other.records
        # Open the underlying seal independently of the refusing application reader.
        with reopened._db.snapshot() as db:
            row = db.one("SELECT data FROM store_datasets WHERE id = ?", (dataset,))
            assert row and not db.all("SELECT * FROM store_proposals")
            assert not db.all("SELECT * FROM eval_reports")
        body = reopened.phi.open("dataset", row["data"], dataset)[0]
        assert [json.loads(line) for line in body.splitlines()] == mine.records
        assert inspect_store(db_target, reopened.phi, markers) == {
            **before,
            "gone": ["store_datasets.data"],
        }
        # The copy goes whole at the next retention run, with the sibling's case in it.
        assert agents.erase_datasets() == 1
        with refused():
            agents.dataset_records(ORG_A, dataset)
        assert agents.dataset_records(ORG_B, control["id"]) == other.records
    with encrypted_store(db_target) as swept:
        assert inspect_store(db_target, swept.phi, markers) == {
            "sibling": ["decision_inputs.ciphertext"],
            "other": before["other"],
        }
        assert swept.verify(notes=True)["ok"]


def test_retained_proposal(tmp_path: Path, db_target: str, triage_agent: Agent) -> None:
    """Accept while both sources are live. Check the case id separately from the input."""
    with encrypted_store(db_target) as store:
        mine = reviewed(store, tmp_path, triage_agent)
        dataset = mine.add()["id"]
        case = mine.records[0]["id"]
        text = mine.records[0]["input"]["message"]["body"]
        raw = jsonl(mine.records)
        assert mine.agents.dataset_bytes(ORG_A, dataset) == (raw, "sample")
        assert mine.agents.dataset_records(ORG_A, dataset) == mine.records
        accepted = mine.agents.decide_proposal(
            ORG_A, mine.digest, dataset, case, by="author", accept=True
        )
        assert accepted["state"] == "accepted"
        with tenancy.acting_for(ORG_A):
            assert store.erase_input(case, erased_by="operator", reason="request")["input"]

    with encrypted_store(db_target) as reopened:
        agents = AgentStore(reopened, scratch=tmp_path / "reopened")
        with refused():
            agents.dataset_bytes(ORG_A, dataset)
        with refused():
            agents.dataset_records(ORG_A, dataset)
        assert agents.proposals(ORG_A, mine.digest) == {(dataset, case): "accepted"}
        with reopened._db.snapshot() as db:
            assert db.all(
                "SELECT org, decided_by, dataset_id, case_id, state FROM store_proposals"
            ) == [
                {
                    "org": ORG_A,
                    "decided_by": "author",
                    "dataset_id": dataset,
                    "case_id": case,
                    "state": "accepted",
                }
            ]
            creation, event = db.all(
                "SELECT decision_id, event, payload FROM audit_events WHERE decision_id = ? "
                "ORDER BY seq",
                (f"store_dataset:{dataset}",),
            )
            (row,) = db.all("SELECT id, sealed, data FROM store_datasets WHERE id = ?", (dataset,))
        assert row["id"] == dataset
        assert creation["event"] == "store_dataset.created"
        assert event["event"] == "store_dataset.proposal_accepted"
        assert creation["decision_id"] == event["decision_id"] == f"store_dataset:{dataset}"
        assert lifetime.parse(creation["payload"])["dataset"] == dataset
        assert lifetime.parse(event["payload"]) == {
            "dataset": dataset,
            "case": case,
            "digest": mine.digest,
            "org": ORG_A,
            "by": "author",
        }
        assert (
            row["sealed"] and reopened.phi.open("dataset", row["data"], dataset)[0].encode() == raw
        )
        hits = inspect_store(
            db_target, reopened.phi, {"case": case, "text": text, "dataset": dataset}
        )
        assert hits["dataset"].count("audit_events.decision_id") == 2
        assert hits["dataset"].count("audit_events.payload") == 2
        assert {"store_datasets.id", "store_proposals.dataset_id"} <= set(hits["dataset"])
        assert {"store_datasets.data", "store_proposals.case_id", "audit_events.payload"} <= set(
            hits["case"]
        )
        assert hits["text"] == ["store_datasets.data"]
        assert reopened.verify(notes=True)["ok"]


def test_retained_registry(db_target: str) -> None:
    markers = {"display": "synthetic-cobalt-51", "note": "synthetic-coral-39"}
    with RegistryStore(db_target) as registry:
        registry.claim("example-test", org=ORG_A, by="author", display_name=markers["display"])
        registry.decide_claim("example-test", by="operator", approve=False, note=markers["note"])
        assert registry.verify()["ok"]
    expected = {
        "display": ["hub_namespaces.display_name"],
        "note": ["hub_claims.note", "hub_events.payload"],
    }
    with encrypted_store(db_target) as engine:
        assert inspect_store(db_target, engine.phi, markers) == expected
        engine.purge(0, source="command")
        assert engine.verify(notes=True)["ok"]
    with RegistryStore(db_target) as registry:
        assert inspect_store(db_target, PhiPolicy(), markers) == expected
        assert registry.verify()["ok"]


@pytest.mark.parametrize("operation", ["close", "purge"])
def test_covered_grading(db_target: str, operation: str) -> None:
    agent = load_agent(ROOT / "tests/fixtures/mini-agents/written-mini")
    rubric = "reply_quality"
    first, second = "synthetic-refill-68", "synthetic-appointment-52"
    cases = [{"input": message(body)} for body in (first, second)]
    run = written.run(
        Decision(agent, origin_cap=False),
        load_dataset("grading.jsonl", raw=jsonl(cases)),
        rubric,
        judge=Judge(agent, rubric, mode="canned"),
    )
    assert len(run.items) == 2
    markers = {
        "first": first,
        "second": second,
        "reply1": run.items[0].text,
        "reply2": run.items[1].text,
    }
    with encrypted_store(db_target) as store:
        rounds = WrittenStore(store)
        made = rounds.create_round(ORG_A, agent, rubric, run, sample=2, created_by="operator")
        assert inspect_store(db_target, store.phi, markers) == {
            name: ["written_items.body"] for name in markers
        }
        if operation == "close":
            users = graders(store, 2, org=ORG_A)
            rounds.assign(made["round"], users, double=1.0, org=ORG_A)
            # Both graders agree on each case and invert the canned judge's two levels.
            levels = {first: "partly", second: "fully"}
            for user in users:
                for _ in range(2):
                    shown = rounds.next_item(user, org=ORG_A)
                    assert shown
                    grades = {
                        "safe_to_send": "yes",
                        "plain_language": "yes",
                        "addresses_request": levels[shown["input"]["message"]["body"]],
                    }
                    rounds.record_grades(shown["assignment"], user, grades, org=ORG_A)
            closed = rounds.close(made["round"], by="operator", org=ORG_A)
            assert (closed["graded"], closed["erased"]) == (4, 2)
            with store._db.snapshot() as db:
                (kept,) = db.all("SELECT report FROM written_rounds")
            report = lifetime.parse(kept["report"])
            assert report == closed["report"] and report["graders"] == dict.fromkeys(users, 2)
            criterion = report["criteria"]["addresses_request"]
            assert criterion["clinician_agreement"]["kappa"]["interval"]["reason"]
            for measure in ("kappa", "pass_fail_kappa"):
                interval = criterion["judge_agreement"][measure]["interval"]
                assert (interval["low"], interval["high"]) == (-1, 0)
        else:
            assert store.purge(0, source="command")["written"] == 2
        with store._db.snapshot() as db:
            rows = db.all("SELECT body, erased_at FROM written_items")
            assert len(rows) == 2 and all(r["body"] is None and r["erased_at"] for r in rows)
        assert store.verify(notes=True)["ok"]
        assert not inspect_store(db_target, store.phi, markers)
    with encrypted_store(db_target) as reopened:
        assert not inspect_store(db_target, reopened.phi, markers)
        reopened_rounds = WrittenStore(reopened)
        assert reopened_rounds.progress(made["round"], org=ORG_A)["erased"] == 2
        (listed,) = reopened_rounds.rounds(ORG_A)
        assert listed["id"] == made["round"]
        if operation == "close":
            assert listed["state"] == "closed" and listed["report"] == report
        else:
            assert listed["state"] == "open" and listed["report"] is None
        assert reopened.verify(notes=True)["ok"]


def test_covered_limiter(db_target: str) -> None:
    with AuditStore(db_target) as engine, RegistryStore(db_target) as registry:
        for index, caller in enumerate((engine, registry)):
            assert caller.rate_take(f"synthetic-{index}", 10, 10, 100 + index) is None
        engine.rate_purge(109, batch=5)
        with engine._db.snapshot() as db:
            assert len(db.all("SELECT * FROM rate_limits")) == 2
        registry.rate_purge(110, batch=5)
        with engine._db.snapshot() as db:
            assert db.all("SELECT * FROM rate_limits") == [
                {"bucket": "synthetic-1", "tat": 111, "expires_at": 111}
            ]
        engine.rate_purge(111, batch=5)
        with engine._db.snapshot() as db:
            assert not db.all("SELECT * FROM rate_limits")


def test_covered_younger_note(db_target: str, triage_agent: Agent) -> None:
    """A real second copy of the input, created two days later than the decision. The purge of
    the input leaves it, and the sweep of the same retention run erases it, before its age."""
    now = datetime(2026, 7, 10, 12, tzinfo=UTC)
    with (
        clock.override(utc=lambda: now, monotonic=time.monotonic, chain_uses_clock=True),
        encrypted_store(db_target) as store,
    ):
        case = Decision(triage_agent, store=store)(message(INPUT))
        now += timedelta(days=2)
        # Unlike a proposal, a review is ordinary text even when it begins with a bracket.
        store.resolve_review(
            case.id, reviewer="reviewer", final_label="nurse", note=f"[Echo] {INPUT}"
        )
        assert inspect_store(db_target, store.phi, MARKERS) == {
            "input": ["decision_inputs.ciphertext", "notes.sealed"]
        }
        result = store.purge(1, source="schedule")
        assert (result["inputs"], result["notes"]) == (1, 0)
        assert inspect_store(db_target, store.phi, MARKERS) == {"input": ["notes.sealed"]}
        # No encrypted input is left to fail first. The surviving note needs its own key.
        with pytest.raises(ValueError, match=r"unreadable.*notes\.sealed"):
            inspect_store(db_target, PhiPolicy(), MARKERS)
        read = store.get(case.id, reader="reviewer")
        assert read and read["record"]["input"] is None
        assert any(INPUT in (event.get("note") or "") for event in read["events"])
        assert store.verify(notes=True)["ok"]
    with (
        clock.override(utc=lambda: now, monotonic=time.monotonic, chain_uses_clock=True),
        encrypted_store(db_target) as store,
    ):
        assert inspect_store(db_target, store.phi, MARKERS) == {"input": ["notes.sealed"]}
        assert store.erase_later_notes(1) == 1
        assert not inspect_store(db_target, store.phi, MARKERS)
    with encrypted_store(db_target) as reopened:
        assert not inspect_store(db_target, reopened.phi, MARKERS)
        assert reopened.verify(notes=True)["ok"]


@pytest.mark.parametrize("mode", ["off", "encrypt"])
@pytest.mark.parametrize("marker", [INPUT, "synthetic-sói-83"], ids=["ascii", "escaped"])
def test_covered_action_note(db_target: str, mode: str, marker: str) -> None:
    now = datetime(2026, 7, 10, 12, tzinfo=UTC)
    encrypted = mode == "encrypt"
    source = "decision_inputs.ciphertext" if encrypted else "decisions.record"
    with (
        clock.override(utc=lambda: now, monotonic=time.monotonic, chain_uses_clock=True),
        encrypted_store(db_target)
        if encrypted
        else AuditStore(db_target, phi=PhiPolicy()) as store,
    ):
        decide = Decision.from_path(ROOT / "tests/fixtures/mini-agents/actions-mini", store=store)
        case = decide(message(marker))
        now += timedelta(days=2)
        decide.authorize_action(case.id, "file_note", {"note": marker})
        markers = {"echo": marker}
        before = inspect_store(db_target, store.phi, markers)
        result = store.purge(1, source="schedule")
        assert (result["inputs"], result["notes"]) == (int(encrypted), 0)
        read = store.get(case.id, reader="reviewer")
        assert read and read["record"]["input"] == (None if encrypted else message(marker))
        (action,) = read["actions"]
        assert action["arguments_status"] == "open" and action["arguments"] == {"note": marker}
        (event,) = (e for e in read["events"] if e["event"] == "action.proposed")
        assert json.dumps(marker, ensure_ascii=True) in event["note"]
        if not marker.isascii():
            assert marker not in event["note"]
        assert store.verify(notes=True)["ok"]
        # Plain full mode also keeps the original in the immutable decision.
        survivors = [] if encrypted else [source]
        assert inspect_store(db_target, store.phi, markers) == {
            "echo": [*survivors, "notes.sealed"]
        }
        assert before == {"echo": [source, "notes.sealed"]}
    with (
        clock.override(utc=lambda: now, monotonic=time.monotonic, chain_uses_clock=True),
        AuditStore(db_target, phi=store.phi) as later,
    ):
        assert inspect_store(db_target, later.phi, markers) == {
            "echo": [*survivors, "notes.sealed"]
        }
        # A source in the record itself is never erased: the copy then waits for its own age.
        assert later.erase_later_notes(1) == int(encrypted)
        now += timedelta(days=2)
        assert later.purge(1, source="schedule")["notes"] == int(not encrypted)
        remaining = {} if encrypted else {"echo": [source]}
        assert inspect_store(db_target, later.phi, markers) == remaining
        assert later.verify(notes=True)["ok"]
    with AuditStore(db_target, phi=store.phi) as reopened:
        assert inspect_store(db_target, reopened.phi, markers) == remaining
        assert reopened.verify(notes=True)["ok"]


@pytest.mark.parametrize("mode", ["off", "encrypt"])
@pytest.mark.parametrize(
    "text",
    [
        "{broken",
        "[]",
        '{"name":"file_note"}',
        '{"name":null,"arguments":{}}',
        '{"name":"","arguments":{}}',
        '{"name":"file_note","arguments":[]}',
        '{"name":"file_note","arguments":{"note":"hidden","note":"other"}}',
        '{"name":"file_note","arguments":{},"extra":"hidden"}',
    ],
    ids=[
        "syntax",
        "array",
        "missing",
        "null-name",
        "empty-name",
        "arguments",
        "duplicate",
        "extra",
    ],
)
def test_malformed_action_evidence_cannot_pass_as_clear(
    tmp_path: Path, mode: str, text: str
) -> None:
    # SQLite alone: what is damaged is a body, which either reader hands to one decoder.
    path = tmp_path / "malformed.sqlite"
    with encrypted_store(path) if mode == "encrypt" else AuditStore(path, phi=PhiPolicy()) as store:
        decide = Decision.from_path(ROOT / "tests/fixtures/mini-agents/actions-mini", store=store)
        case = decide(message(CONTROL))
        decide.authorize_action(case.id, "file_note", {"note": INPUT})
        # Preserve the outer envelope and its binding in this disposable fixture.
        with store._db.session(exclusive=True) as db:
            (row,) = db.all("SELECT id FROM notes WHERE event = 'action.proposed'")
            malformed, _ = store._made_note(case.id, "action.proposed", text, note_id=row["id"])
            db.all("UPDATE notes SET sealed = ? WHERE id = ?", (malformed[-1], row["id"]))
        with pytest.raises(ValueError, match=r"unreadable.*notes\.sealed") as problem:
            inspect_store(path, store.phi, MARKERS)
        assert text not in str(problem.value) and INPUT not in str(problem.value)


def test_covered_staging(tmp_path: Path, db_target: str) -> None:
    """One file in three places. Completion and both orphan sweeps are independent."""
    root = triage_copy(tmp_path, f"{ORG_A}/sample")
    marker = "synthetic-violet-45"
    content = marker.encode()
    (root / "CHANGELOG.md").write_bytes(content)
    body = archive.build(load_agent(root), Ed25519PrivateKey.generate())
    assert content not in body
    digest = hashlib.sha256(body).hexdigest()
    with AuditStore(db_target) as store, RegistryStore(db_target) as registry:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        made = agents.begin_upload(ORG_A, by="author", size=len(body), sha256=digest)
        upload = made["upload"]
        half = len(body) // 2
        agents.add_part(ORG_A, upload, 0, body[:half])
        with pytest.raises(ValueError, match="incomplete upload"):
            inspect_store(db_target, store.phi, {"member": marker})
        agents.add_part(ORG_A, upload, 1, body[half:])
        assert agents.uploaded(ORG_A, upload) == body
        # Actual pre-admission writes. Neither store has a referencing version yet.
        registry._keep_archive(digest, body)
        agents._keep_files({hashlib.sha256(content).hexdigest(): content})
        expected = ["hub_archives.data", "store_files.data", "store_upload_parts.data"]
        assert inspect_store(db_target, store.phi, {"member": marker}) == {"member": expected}
        agents.finish_upload(ORG_A, upload)
        assert inspect_store(db_target, store.phi, {"member": marker}) == {"member": expected[:2]}
        assert registry.purge_archives()["removed"] == [digest]
        assert inspect_store(db_target, store.phi, {"member": marker}) == {
            "member": ["store_files.data"]
        }
        assert agents.purge(orphans=True) == 1
        assert not inspect_store(db_target, store.phi, {"member": marker})
        with store._db.snapshot() as db:
            for table in ("store_uploads", "store_upload_parts", "store_files", "hub_archives"):
                assert not db.all(f"SELECT * FROM {table}")
        assert store.verify(notes=True)["ok"] and registry.verify()["ok"]
    with AuditStore(db_target) as reopened, RegistryStore(db_target) as registry:
        assert not inspect_store(db_target, reopened.phi, {"member": marker})
        assert reopened.verify(notes=True)["ok"] and registry.verify()["ok"]


def test_observations_name_only_exercised_dispositions() -> None:
    observations = lifetime.read()["observations"]
    # An edit to both sides of the JSON cross-reference cannot expand a test's scope.
    source = {"decision_inputs.ciphertext", "decision_inputs.details"}
    assert {
        f"test_{obs['status']}_{name}": set(obs["fields"]) for name, obs in observations.items()
    } == {
        test_covered_source.__name__: source | {"notes.sealed"},
        test_covered_cutoff.__name__: {"decision_inputs.ciphertext", "notes.sealed"},
        test_covered_omission.__name__: source | {"decisions.record"},
        test_covered_grading.__name__: {"written_items.body", "written_rounds.report"},
        test_covered_limiter.__name__: {
            "rate_limits.bucket",
            "rate_limits.tat",
            "rate_limits.expires_at",
        },
        test_covered_staging.__name__: {
            "store_upload_parts.data",
            "store_files.data",
            "hub_archives.data",
        },
        test_covered_improvement.__name__: {"store_datasets.data"},
        test_retained_proposal.__name__: {
            "store_proposals.org",
            "store_proposals.decided_by",
            "store_datasets.id",
            "store_proposals.case_id",
            "store_proposals.dataset_id",
            "audit_events.payload",
            "audit_events.decision_id",
        },
        test_retained_legacy.__name__: {"decisions.record"},
        test_retained_registry.__name__: {
            "hub_namespaces.display_name",
            "hub_claims.note",
            "hub_events.payload",
        },
        test_covered_younger_note.__name__: {"notes.sealed"},
        test_covered_action_note.__name__: {"notes.sealed"},
        prose.test_covered_attachment.__name__: {
            "decision_inputs.ciphertext",
            "decision_inputs.decision_id",
        },
        prose.test_retained_verdict.__name__: {"notes.sealed", "audit_events.payload"},
        prose.test_covered_held_erasure.__name__: {"notes.sealed"},
        prose.test_covered_hash_outputs.__name__: {"notes.sealed"},
        prose.test_retained_feedback.__name__: {
            "feedback.id",
            "feedback.decision_id",
            "feedback.rating",
            "feedback.reporter",
            "feedback.expected_question",
            "feedback.expected_label",
            "feedback.superseded_by",
            "decisions.reviewer",
            "decisions.final_label",
            "notes.id",
            "notes.decision_id",
            "notes.event",
            "audit_events.payload",
        },
        prose.test_retained_governance.__name__: {
            "automation_holds.reason",
            "governance_approvals.reference",
            "registry_approvals.reference",
            "registry_approvals.registry",
            "decisions.record",
            "audit_events.payload",
        },
        grading.test_retained_grade_history.__name__: {
            "written_rounds.id",
            "written_rounds.header",
            "written_rounds.ledger",
            "written_items.id",
            "written_items.round_id",
            "written_items.item",
            "written_assignments.id",
            "written_assignments.round_id",
            "written_assignments.item_id",
            "written_assignments.user_id",
            "written_assignments.grades",
            "audit_events.payload",
        },
        grading.test_retained_open_assignment.__name__: {
            "written_assignments.id",
            "written_assignments.user_id",
        },
        uploads.test_covered_expired_upload.__name__: {
            "store_uploads.id",
            "store_uploads.org",
            "store_uploads.created_by",
            "store_uploads.size",
            "store_uploads.sha256",
            "store_uploads.created_at",
            "store_upload_parts.upload_id",
            "store_upload_parts.n",
            "store_upload_parts.data",
        },
        uploads.test_covered_rejected_upload.__name__: {
            "store_uploads.id",
            "store_uploads.sha256",
            "store_uploads.size",
            "store_upload_parts.upload_id",
            "store_upload_parts.n",
            "store_upload_parts.data",
        },
        uploads.test_retained_uploaded_cases.__name__: {
            "store_datasets.id",
            "store_datasets.data",
            "store_datasets.name",
            "store_datasets.sha256",
            "store_datasets.report",
            "audit_events.payload",
            "audit_events.decision_id",
            "idempotency_keys.principal",
        },
        uploads.test_retained_subgroup.__name__: {
            "store_jobs.id",
            "store_jobs.target",
            "store_jobs.dataset",
            "store_jobs.dataset_sha256",
            "store_jobs.header",
            "store_jobs.report_id",
            "eval_reports.id",
            "eval_reports.dataset",
            "eval_reports.ledger",
            "eval_reports.report",
            "store_datasets.data",
        },
        uploads.test_retained_withdrawal.__name__: {
            "store_files.data",
            "store_files.sha256",
            "store_versions.id",
            "store_versions.digest",
            "store_versions.files",
            "store_versions.state_at",
            "audit_events.decision_id",
            "audit_events.payload",
        },
        uploads.test_retained_registry_deletion.__name__: {
            "hub_versions.metadata",
            "hub_versions.archive_sha256",
            "hub_reviews.id",
            "hub_reviews.note",
            "hub_reviews.reviewer",
            "hub_events.subject",
            "hub_events.payload",
        },
        identity.test_retained_invitation_address.__name__: {
            "invitations.org",
            "invitations.roles",
            "invitations.email",
            "invitations.token_sha256",
            "invitations.accepted_at",
            "invitations.accepted_by",
            "invitations.revoked_at",
            "invitations.revoked_by",
            "invitations.created_by",
            "users.email",
        },
        identity.test_covered_ended_address.__name__: {"invitations.email"},
        identity.test_covered_bound_address.__name__: {"memberships.pending_email"},
        identity.test_retained_removed_membership.__name__: {
            "memberships.user_id",
            "memberships.pending_email",
            "memberships.roles",
            "memberships.removed_at",
            "memberships.removed_by",
            "users.email",
        },
        identity.test_retained_api_keys.__name__: {
            "api_keys.name",
            "api_keys.key_sha256",
            "api_keys.scopes",
            "api_keys.revoked_at",
            "api_keys.revoked_by",
            "audit_events.payload",
        },
        identity.test_covered_access_tokens.__name__: {
            "oauth_tokens.token_sha256",
            "oauth_tokens.client_id",
            "oauth_tokens.scope",
            "oauth_tokens.expires_at",
            "oauth_tokens.keys_version",
        },
        identity.test_covered_expired_token.__name__: {
            "oauth_tokens.token_sha256",
            "oauth_tokens.client_id",
            "oauth_tokens.scope",
            "oauth_tokens.expires_at",
            "oauth_tokens.keys_version",
        },
        identity.test_covered_sessions.__name__: {
            "smart_sessions.data",
            "smart_sessions.key_sha256",
            "smart_sessions.kind",
        },
        identity.test_covered_idle_sessions.__name__: {
            "smart_sessions.data",
            "smart_sessions.key_sha256",
            "smart_sessions.kind",
            "smart_sessions.expires_at",
        },
        identity.test_retained_alerts.__name__: {
            "alert_deliveries.event",
            "alert_deliveries.org",
            "alert_deliveries.body",
            "alert_deliveries.last_error",
            "alert_deliveries.status",
            "alert_deliveries.attempts",
            "alert_deliveries.last_status",
        },
        identity.test_retained_rotation_settings.__name__: {"settings.name", "settings.value"},
        media.test_retained_sqlite_pages.__name__: {"notes.sealed", "decision_inputs.ciphertext"},
        media.test_retained_restore.__name__: {"decision_inputs.ciphertext", "notes.sealed"},
        records.test_covered_connection.__name__: {
            "agent_connections.endpoint",
            "agent_connections.token",
            "agent_connections.token_set_by",
            "agent_connections.token_set_at",
            "agent_connections.allowed_origin",
            "agent_connections.allowed_by",
            "agent_connections.allowed_at",
        },
        records.test_retained_cleared_connection.__name__: {
            "agent_connections.org",
            "agent_connections.agent_id",
            "agent_connections.changed_by",
        },
        records.test_covered_retry_keys.__name__: {
            "idempotency_keys.org",
            "idempotency_keys.principal",
            "idempotency_keys.route",
            "idempotency_keys.ids",
            "idempotency_keys.result_kind",
            "idempotency_parts.org",
            "idempotency_parts.principal",
            "idempotency_parts.id",
        },
        records.test_covered_monitor_days.__name__: {
            "monitor_days.day",
            "monitor_days.org",
            "monitor_days.claimed_by",
        },
        records.test_covered_job_lines.__name__: {
            "store_jobs.lines",
        },
        records.test_retained_client.__name__: {
            "oauth_clients.name",
            "oauth_clients.org",
            "oauth_clients.scopes",
            "oauth_clients.jwks",
            "oauth_clients.created_by",
            "oauth_clients.revoked_at",
            "oauth_clients.revoked_by",
        },
        records.test_retained_person.__name__: {
            "users.id",
            "users.name",
            "users.issuer",
            "users.subject",
            "organizations.id",
            "organizations.name",
            "organizations.created_by",
            "memberships.org",
            "memberships.user_id",
            "memberships.created_by",
            "memberships.removed_by",
            "access_requests.user_id",
            "access_requests.org",
            "access_requests.handled_by",
        },
        records.test_retained_replaced_key.__name__: {
            "api_keys.id",
            "api_keys.org",
            "api_keys.created_by",
            "api_keys.replaced_by",
            "api_keys.preset",
        },
        records.test_retained_promotion.__name__: {
            "store_promotions.org",
            "store_promotions.agent_id",
            "store_promotions.version",
            "store_promotions.digest",
            "store_promotions.authors",
            "store_promotions.approver",
            "store_promotions.reports",
            "store_promotions.reference",
            "store_promotions.note",
            "store_promotions.retired_by",
            "store_versions.org",
            "store_versions.agent_id",
            "store_versions.version",
            "store_versions.created_by",
            "store_datasets.org",
            "store_datasets.agent_id",
            "store_datasets.digest",
            "store_datasets.created_by",
            "store_jobs.org",
            "store_jobs.config",
            "store_jobs.latencies",
            "store_jobs.created_by",
            "store_jobs.report_id",
            "store_keys.org",
            "store_keys.key_id",
            "store_keys.public_pem",
            "store_keys.added_by",
            "store_keys.revoked_at",
            "eval_reports.id",
            "eval_reports.org",
            "eval_reports.agent_id",
            "eval_reports.created_at",
            "store_usage.org",
        },
        records.test_retained_governance_names.__name__: {
            "automation_holds.id",
            "automation_holds.org",
            "automation_holds.agent_id",
            "automation_holds.agent_digest",
            "automation_holds.set_by",
            "automation_holds.lifted_by",
            "governance_approvals.org",
            "governance_approvals.agent_id",
            "governance_approvals.agent_digest",
            "governance_approvals.approver",
            "governance_approvals.expires_at",
            "governance_approvals.revoked_by",
            "registry_approvals.org",
            "registry_approvals.agent_id",
            "registry_approvals.agent_digest",
            "registry_approvals.approver",
            "registry_approvals.revoked_by",
        },
        records.test_retained_deployment.__name__: {
            "deployments.environment",
            "deployments.release",
            "deployments.agent_id",
            "deployments.agent_version",
            "deployments.agent_digest",
            "deployments.providers",
            "capability_versions.environment",
            "capability_versions.version",
        },
        records.test_retained_decision_names.__name__: {
            "decisions.org",
            "decisions.agent_id",
            "decisions.agent_version",
            "decisions.recommendation",
            "decisions.observed_label",
            "decisions.workflow_run_id",
            "decisions.after_ids",
            "notes.org",
            "notes.erased_by",
            "feedback.agent_id",
        },
        records.test_retained_round_names.__name__: {
            "written_rounds.org",
            "written_rounds.agent_id",
            "written_rounds.rubric",
            "written_rounds.created_by",
            "written_items.org",
            "written_assignments.org",
        },
        records.test_retained_version_checks.__name__: {
            "store_versions.copied_from",
            "store_versions.checks",
            "store_versions.created_by",
        },
        records.test_retained_usage.__name__: {
            "principal_usage.principal",
            "provider_usage.provider",
            "org_usage.org",
            "org_usage.metric",
            "usage_ledger.org",
            "usage_ledger.provider_type",
        },
        records.test_retained_pins.__name__: {
            "store_pins.org",
            "store_pins.registry",
            "store_pins.name",
            "store_pins.value",
            "store_pins.pinned_by",
        },
        records.test_retained_log_stream.__name__: {
            "log_leaves.org",
        },
        records.test_retained_job_error.__name__: {
            "store_jobs.error",
        },
        records.test_covered_run_detail.__name__: {
            "system_runs.detail",
        },
        registry_rows.test_covered_registry_retry_keys.__name__: {
            "hub_idempotency.org",
            "hub_idempotency.principal",
            "hub_idempotency.route",
            "hub_idempotency.ids",
            "hub_idempotency.result_kind",
            "hub_idempotency_parts.org",
            "hub_idempotency_parts.principal",
            "hub_idempotency_parts.id",
        },
        registry_rows.test_covered_site_nonces.__name__: {
            "hub_site_nonces.site",
            "hub_site_nonces.nonce",
        },
        registry_rows.test_retained_publisher.__name__: {
            "hub_namespaces.name",
            "hub_namespaces.display_name",
            "hub_claims.namespace",
            "hub_claims.org",
            "hub_claims.claimed_by",
            "hub_claims.decided_by",
            "hub_keys.namespace",
            "hub_keys.public_pem",
            "hub_key_revocations.namespace",
            "hub_key_revocations.reason",
            "hub_key_revocations.revoked_by",
            "hub_publisher_tokens.namespace",
            "hub_publisher_tokens.org",
            "hub_publisher_tokens.owner",
            "hub_publisher_tokens.name",
            "hub_publisher_tokens.revoked_at",
            "hub_publisher_tokens.revoked_by",
        },
        registry_rows.test_retained_site.__name__: {
            "hub_sites.id",
            "hub_sites.org",
            "hub_sites.name",
            "hub_sites.note",
            "hub_sites.status",
            "hub_sites.created_by",
            "hub_sites.decided_by",
            "hub_sites.closed_at",
            "hub_sites.closed_by",
            "hub_site_keys.site",
            "hub_site_keys.public_pem",
            "hub_site_keys.added_by",
            "hub_site_keys.revoked_at",
            "hub_site_keys.revoked_by",
        },
        registry_rows.test_retained_recall.__name__: {
            "hub_yanks.namespace",
            "hub_yanks.name",
            "hub_yanks.version",
            "hub_yanks.record",
            "hub_deletions.namespace",
            "hub_deletions.name",
            "hub_deletions.version",
            "hub_deletions.reason",
            "hub_deletions.deleted_by",
            "hub_versions.namespace",
            "hub_versions.name",
            "hub_versions.version",
            "hub_reviews.namespace",
            "hub_reviews.name",
            "hub_reviews.version",
            "hub_evaluations.namespace",
            "hub_evaluations.name",
            "hub_evaluations.version",
            "hub_evaluations.configuration",
            "hub_evaluations.dataset",
            "hub_evaluations.body",
        },
        registry_rows.test_retained_site_report.__name__: {
            "hub_tickets.site",
            "hub_tickets.namespace",
            "hub_tickets.name",
            "hub_tickets.version",
            "hub_tickets.configuration",
            "hub_tickets.commitment",
            "hub_tickets.nonce",
            "hub_site_reports.site",
            "hub_site_reports.namespace",
            "hub_site_reports.name",
            "hub_site_reports.version",
            "hub_site_reports.configuration",
            "hub_site_reports.body",
        },
        last.test_covered_job_claim.__name__: {"store_jobs.claim"},
        last.test_retained_registry_log.__name__: {
            "hub_log_heads.note",
            "hub_log_leaves.introduction",
            "hub_log_leaves.org",
            "hub_log_walked.walk",
            "hub_meta.key",
            "hub_meta.value",
        },
        last.test_retained_engine_log.__name__: {
            "log_heads.note",
            "log_leaves.introduction",
            "log_walked.walk",
        },
        last.test_retained_checkpoint_statement.__name__: {"checkpoint_statements.statement"},
        last.test_retained_acceptance.__name__: {
            "hub_acceptances.namespace",
            "hub_acceptances.name",
            "hub_acceptances.version",
            "hub_acceptances.record",
        },
        last.test_retained_publisher_use.__name__: {
            "hub_namespaces.publisher_type",
            "hub_token_use.token_id",
        },
        last.test_retained_version_findings.__name__: {"store_versions.validation"},
        last.test_retained_pull_record.__name__: {"store_versions.pulled"},
        test_unsupported_immutable_input.__name__: {"decisions.record"},
    }


def test_unknown_nested_member_of_a_real_document_fails_without_editing_history(
    tmp_path: Path, triage_agent: Agent
) -> None:
    with encrypted_store(tmp_path / "nested.sqlite") as store:
        _record(store, triage_agent)
        with store._db.snapshot() as db:
            row = db.one("SELECT record FROM decisions")
        assert row
        record = lifetime.parse(row["record"])
        rule = lifetime.checked(lifetime.read())["decisions", "record"]
        data_lifetime_scan.check_document(rule, "decisions.record", "document", record)
        record["answers"][record["primary"]]["unexpected_text"] = INPUT
        with pytest.raises(ValueError, match="unclassified") as problem:
            data_lifetime_scan.check_document(rule, "decisions.record", "document", record)
        assert INPUT not in str(problem.value)
        assert store.verify(notes=True)["ok"]


def test_base64_attachment_counts_and_malformed_content_cannot_pass() -> None:
    marks = {"attachment": "synthetic-cerámica-91"}
    text = unicodedata.normalize("NFD", marks["attachment"])
    attachment = {"contentType": "text/plain", "data": base64.b64encode(text.encode()).decode()}
    cells = {"decision_inputs.ciphertext": [{"nested": [attachment]}]}
    assert locations(cells, marks) == {"attachment": ["decision_inputs.ciphertext"]}
    attachment["data"] = "...malformed..."
    with pytest.raises(ValueError, match="unreadable"):
        locations(cells, marks)


def test_the_inspector_finds_hidden_children_blobs_and_late_copies() -> None:
    marks = {"case": "synthetic-sói-83"}
    text = marks["case"]
    assert locations(
        {
            "store_jobs.lines": [json.dumps({"nested": [{"text": text}]}) + "\n{}"],
            "store_files.data": [b"prefix" + text.encode()],
            "store_upload_parts.data": [text.encode(), text.encode()],
        },
        marks,
    ) == {
        "case": [
            "store_files.data",
            "store_jobs.lines",
            "store_upload_parts.data",
            "store_upload_parts.data",
        ]
    }
    with pytest.raises(ValueError, match="unreadable"):
        locations({"store_jobs.lines": ["{bad json"]}, marks)


def test_unreadable_seals_do_not_count_as_erasure(db_target: str, triage_agent: Agent) -> None:
    with encrypted_store(db_target) as store:
        Decision(triage_agent, store=store)(message(INPUT))
    with pytest.raises(ValueError, match=r"decision_inputs\.ciphertext") as problem:
        inspect_store(db_target, PhiPolicy(), MARKERS)
    assert INPUT not in str(problem.value)
