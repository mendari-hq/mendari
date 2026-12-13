# SPDX-License-Identifier: Apache-2.0
"""Synthetic evidence for attachments, two kinds of review and operator-authored history."""

from __future__ import annotations

import base64
import json
import unicodedata
from pathlib import Path

import pytest

from mendari import Agent, AuditStore, Decision, load_agent
from mendari.core import tenancy
from mendari.core.audit._notes import _commitment
from mendari.errors import NoteError
from mendari.evals.feedback import feedback_dataset
from mendari.server.serving import start_serving
from tests import test_held_texts as drafts
from tests.conftest import CHART_DIR, CLINICAL_DIR, encrypted_store, message
from tests.support import data_lifetime as lifetime
from tests.support.data_lifetime_scan import inspect_store
from tests.test_data_coverage import PATIENT, bundle
from tests.test_feedback import AUTO_REFILL, FRONT_DESK
from tests.test_improvement_sources import ORG_A, ORG_B


@pytest.mark.parametrize("mapped", [True, False], ids=["fhir-text", "nested-json"])
def test_covered_attachment(tmp_path: Path, mapped: bool) -> None:
    """The chart mapper stores text. A direct JSON input can keep the original attachment."""
    path = tmp_path / "chart.sqlite"
    marker = "synthetic-céramique-91"
    text = unicodedata.normalize("NFD", marker)
    content = text if mapped else json.dumps({"items": [{"description": text}]})
    encoded = base64.b64encode(content.encode()).decode()
    attachment = {"contentType": "text/plain" if mapped else "application/json", "data": encoded}
    marks = {"decoded": marker, "encoded": encoded}

    def check(current: AuditStore) -> None:
        assert not inspect_store(path, current.phi, marks)
        with current._db.snapshot() as db:
            assert not db.all("SELECT decision_id, ciphertext FROM decision_inputs")
        read = current.get(case.id, reader="reviewer")
        assert read and read["record"]["input"] is None and read["record"]["input_hash"] == digest
        assert current.verify(notes=True)["ok"]

    with encrypted_store(path) as store, tenancy.acting_for(ORG_A):
        decide = Decision(load_agent(CHART_DIR), store=store)
        if mapped:
            doc = {
                "resourceType": "DocumentReference",
                "id": "synthetic-doc",
                "status": "current",
                "content": [{"attachment": attachment}],
            }
            case, _ = decide.decide_fhir(bundle(PATIENT, doc))
            assert not case.unreadable
        else:
            # The chart fixture explicitly accepts extra patient fields.
            case = decide({"patient": {"age": 45, "documents": [{"attachment": attachment}]}})
        assert not case.rejected
        shown = store.get(case.id, reader="reviewer")
        assert shown
        original = shown["record"]["input"]
        if mapped:
            assert original["notes"] == text
        else:
            assert original["patient"]["documents"] == [{"attachment": attachment}]
        digest = store.phi.input_hash(original)
        assert shown["record"]["input_hash"] == digest
        with store._db.snapshot() as db:
            (row,) = db.all("SELECT decision_id, ciphertext FROM decision_inputs")
            assert row["decision_id"] == case.id
            assert store.phi.decrypt(case.id, row["ciphertext"]) == original
        expected = {"decoded": ["decision_inputs.ciphertext"]}
        if not mapped:
            expected["encoded"] = ["decision_inputs.ciphertext"]
        assert inspect_store(path, store.phi, marks) == expected
        with tenancy.acting_for(ORG_B):
            assert store.get(case.id, reader="reviewer") is None
        erased = store.erase_input(case.id, erased_by="operator", reason="request")
        assert erased["input"] and not erased["still_in_chain"]
        check(store)
    with encrypted_store(path) as reopened, tenancy.acting_for(ORG_A):
        check(reopened)


def _refs(store: AuditStore, case: str) -> dict[str, str]:
    """The actual note ids and salted commitments on the originating events."""
    refs = {}
    for event in drafts.of(store, case):
        ref = event["payload"].get("note_ref")
        if ref:
            assert ref["id"] not in refs
            refs[ref["id"]] = ref["sha256"]
    return refs


def _salts(store: AuditStore, case: str) -> dict[str, str]:
    refs = _refs(store, case)
    salts = {}
    with store._db.snapshot() as db:
        rows = db.all("SELECT id, sealed FROM notes WHERE decision_id = ?", (case,))
    for row in rows:
        note = row["id"]
        body = (
            store.phi.open_note(note, case, row["sealed"])
            if store.phi.mode == "encrypt"
            else lifetime.parse(row["sealed"])
        )
        salt = base64.b64decode(body["salt"], validate=True)
        assert len(salt) == 32 and _commitment(salt, body["text"]) == refs[note]
        salts[note] = body["salt"]
    assert salts.keys() == refs.keys() and len(set(salts.values())) == len(refs)
    return salts


VERDICTS = {"chart_note": "release", "reply_draft": "withhold"}
OUTPUTS = {"chart_note": "released", "reply_draft": "withheld"}
MARKS = {"draft": drafts.REPLY, "chart": drafts.NOTE, "argument": drafts.ARGUMENT}
REVIEW = "[review] synthetic-lilas-31"


@pytest.mark.parametrize("mode", ["hash", "encrypt", "off"])
def test_covered_hash_outputs(tmp_path: Path, mode: str) -> None:
    """Deployment hash and agent hash both omit drafts. Only the former refuses human notes."""
    path = tmp_path / "hash.sqlite"
    policy = drafts.MODES[mode]
    rating = "synthetic-apricot-18"
    markers = {**MARKS, "review": REVIEW, "feedback": rating}

    def check(current: AuditStore) -> None:
        shown = drafts.shown(current, case.id, reader="reviewer")
        assert {o["name"]: o["state"] for o in shown["outputs"]} == OUTPUTS
        assert all(o["text_status"] == "not_kept" and "text" not in o for o in shown["outputs"])
        assert len(shown["actions"]) == 3
        assert all(
            a["arguments_status"] == "not_kept" and a["arguments"] is None for a in shown["actions"]
        )
        assert not inspect_store(path, policy, markers)
        assert current.verify(notes=True)["ok"]

    with AuditStore(path, phi=policy) as store:
        folder = drafts.writing(tmp_path, store_input="full" if mode == "hash" else "hash")
        case = drafts.held(store, folder)(message(drafts.LETTER))
        assert (
            drafts.NOTE in case.outputs["chart_note"]
            and drafts.REPLY in case.outputs["reply_draft"]
        )
        assert any(drafts.ARGUMENT in a.kept() for a in case.actions or ())
        held = drafts.of(store, case.id, "output.held") + drafts.of(
            store, case.id, "action.proposed"
        )
        assert len(held) == 5 and all(e["payload"]["note_ref"] is None for e in held)
        assert not inspect_store(path, policy, markers)
        if mode == "hash":
            with pytest.raises(NoteError, match="keeps no free text"):
                store.resolve_review(
                    case.id, reviewer="reviewer", final_label="refill", texts=VERDICTS, note=REVIEW
                )
            with pytest.raises(NoteError, match="keeps no free text"):
                store.record_feedback(case.id, rating="up", note=rating)
            assert store.feedback() == [] and not drafts.of(store, case.id, "review.resolved")
            store.resolve_review(case.id, reviewer="reviewer", final_label="refill", texts=VERDICTS)
        else:
            store.resolve_review(
                case.id, reviewer="reviewer", final_label="refill", texts=VERDICTS, note=REVIEW
            )
            store.record_feedback(case.id, rating="up", note=rating)
            assert inspect_store(path, policy, markers) == {
                "review": ["notes.sealed"],
                "feedback": ["notes.sealed"],
            }
            gone = store.erase_input(case.id, erased_by="operator", reason="request")
            assert not gone["input"] and len(gone["notes"]) == 2
        check(store)
    with AuditStore(path, phi=policy) as reopened:
        check(reopened)


@pytest.mark.parametrize("mode", ["off", "encrypt"])
def test_retained_verdict(tmp_path: Path, mode: str) -> None:
    path = tmp_path / "verdict.sqlite"
    policy = drafts.MODES[mode]
    expected = {name: ["notes.sealed"] for name in MARKS}

    def check(current: AuditStore, states: dict[str, str]) -> None:
        shown = drafts.shown(current, case.id, reader="reviewer")
        assert {o["name"]: o["state"] for o in shown["outputs"]} == states
        assert {o["name"]: o["text"] for o in shown["outputs"]} == case.outputs
        (action,) = [a for a in shown["actions"] if a["name"] == "send_reply"]
        assert action["arguments"] == {"message": f"{drafts.ARGUMENT} Received."}
        assert action["disposition"] == ("held" if "held" in states.values() else "denied")
        assert inspect_store(path, policy, MARKS) == expected
        assert _refs(current, case.id) == refs
        assert current.verify(notes=True)["ok"]

    with AuditStore(path, phi=policy) as store:
        case = drafts.held(store, drafts.writing(tmp_path))(message(drafts.LETTER))
        refs = _refs(store, case.id)
        assert len(refs) == 5
        check(store, dict.fromkeys(OUTPUTS, "held"))
        store.resolve_review(case.id, final_label="refill", reviewer="reviewer", texts=VERDICTS)
        check(store, OUTPUTS)
    with AuditStore(path, phi=policy) as reopened:
        check(reopened, OUTPUTS)


@pytest.mark.parametrize("mode", ["off", "encrypt"])
def test_covered_held_erasure(tmp_path: Path, mode: str) -> None:
    path = tmp_path / "erased.sqlite"
    policy = drafts.MODES[mode]

    def check(current: AuditStore) -> None:
        assert not inspect_store(path, policy, markers)
        assert _refs(current, case.id) == refs
        shown = drafts.shown(current, case.id, reader="reviewer")
        assert shown["record"]["input"] == (message(drafts.LETTER) if mode == "off" else None)
        assert {o["name"]: o["state"] for o in shown["outputs"]} == OUTPUTS
        assert all(o["text_status"] == "erased" and "text" not in o for o in shown["outputs"])
        assert len(shown["actions"]) == 3
        assert all(
            a["arguments_status"] == "erased" and a["arguments"] is None for a in shown["actions"]
        )
        with current._db.snapshot() as db:
            rows = db.all("SELECT id, sealed, erased_at, erased_by FROM notes")
        assert {r["id"] for r in rows} == refs.keys()
        assert all(r["sealed"] is None and r["erased_at"] for r in rows)
        assert {r["id"] for r in rows if r["erased_by"] == "first"} == {reply}
        assert {r["id"] for r in rows if r["erased_by"] == "second"} == refs.keys() - {reply}
        verified = current.verify(notes=True)
        assert verified["ok"] and verified["notes"] == {"checked": 0, "erased": 6, "unchecked": 0}

    with AuditStore(path, phi=policy) as store:
        case = drafts.held(store, drafts.writing(tmp_path))(message(drafts.LETTER))
        store.resolve_review(
            case.id, final_label="refill", reviewer="reviewer", texts=VERDICTS, note=REVIEW
        )
        refs = _refs(store, case.id)
        salts = _salts(store, case.id)
        assert len(salts) == 6
        markers = {**MARKS, "review": REVIEW, **salts}
        expected = {key: ["notes.sealed"] for key in markers}
        assert inspect_store(path, policy, markers) == expected
        (reply,) = [
            e["payload"]["note_ref"]["id"]
            for e in drafts.of(store, case.id, "output.held")
            if e["payload"]["output"] == "reply_draft"
        ]
        store.erase_note(reply, erased_by="first", reason="request")
        del expected["draft"], expected[reply]
        assert inspect_store(path, policy, markers) == expected
        erased = store.erase_input(case.id, erased_by="second", reason="request")
        assert erased["still_in_chain"] == (mode == "off")
        assert set(erased["notes"]) == refs.keys() - {reply}
        check(store)
    with AuditStore(path, phi=policy) as reopened:
        check(reopened)


def test_retained_feedback(tmp_path: Path, triage_agent: Agent) -> None:
    """Supersession changes a projection. Only erasure removes the two bodies and salts."""
    path = tmp_path / "ratings.sqlite"
    reporter = "synthetic-rater-51"
    reviewer = "synthetic-reviewer-68"
    first, second = "synthetic-first-52", "synthetic-replacement-81"

    def history(current: AuditStore) -> None:
        with current._db.snapshot() as db:
            rows = db.all(
                "SELECT id, decision_id, rating, reporter, expected_question, expected_label, "
                "superseded_by FROM feedback ORDER BY rating"
            )
            assert db.all("SELECT reviewer, final_label FROM decisions") == [
                {"reviewer": reviewer, "final_label": "nurse"}
            ]
            notes = db.all("SELECT id, decision_id, event FROM notes")
        assert {(r["id"], r["decision_id"], r["event"]) for r in notes} == {
            (review["note_ref"]["id"], case.id, "review.resolved"),
            (old["id"], case.id, "feedback.recorded"),
            (new["id"], case.id, "feedback.recorded"),
        }
        assert rows == [
            {
                "id": new["id"],
                "decision_id": case.id,
                "rating": "down",
                "reporter": reporter,
                "expected_question": "destination",
                "expected_label": "front_desk",
                "superseded_by": None,
            },
            {
                "id": old["id"],
                "decision_id": case.id,
                "rating": "up",
                "reporter": reporter,
                "expected_question": None,
                "expected_label": None,
                "superseded_by": new["id"],
            },
        ]
        assert _refs(current, case.id) == refs
        assert {row["id"] for row in rows} <= refs.keys()
        events = drafts.of(current, case.id, "feedback.recorded")
        assert [e["payload"]["feedback_id"] for e in events] == [old["id"], new["id"]]
        assert events[-1]["payload"]["replaces"] == old["id"]
        assert events[-1]["payload"]["expected"] == FRONT_DESK
        assert current.verify(notes=True)["ok"]

    def erased(current: AuditStore) -> None:
        history(current)
        assert inspect_store(path, current.phi, markers) == attributed
        (shown,) = current.feedback(reader="reader")
        assert shown["id"] == new["id"] and shown["expected"] == FRONT_DESK
        assert shown["note_status"] == "erased" and shown["note"] is None
        assert feedback_dataset(current, agent_id=triage_agent.id, reader="reader") == ([], 1)

    with encrypted_store(path) as store, tenancy.acting_for(ORG_A):
        case = Decision(triage_agent, store=store)(message(AUTO_REFILL))
        review = store.resolve_review(case.id, final_label="nurse", reviewer=reviewer, note=REVIEW)
        old = store.record_feedback(case.id, rating="up", reporter=reporter, note=first)
        assert store.feedback(reader="reader")[0]["note"] == first
        new = store.record_feedback(
            case.id, rating="down", reporter=reporter, note=second, expected=FRONT_DESK
        )
        assert new["replaces"] == old["id"]
        refs = _refs(store, case.id)
        salts = _salts(store, case.id)
        assert len(salts) == 3
        history(store)
        (live,) = store.feedback(reader="reader")
        assert live["id"] == new["id"] and live["note"] == second
        (export,), skipped = feedback_dataset(store, agent_id=triage_agent.id, reader="reader")
        assert skipped == 0 and export["labels"] == {"destination": "front_desk"}
        assert [r["note"] for r in export["feedback"]] == [second]
        with tenancy.acting_for(ORG_B):
            assert store.feedback(reader="reader") == []
            with pytest.raises(NoteError, match="no note"):
                store.erase_note(old["id"], erased_by="operator", reason="request")
        bodies = {"review": REVIEW, "old": first, "new": second, **salts}
        markers = {**bodies, "reporter": reporter, "reviewer": reviewer}
        attributed = {
            "reporter": ["audit_events.payload"] * 2 + ["feedback.reporter"] * 2,
            "reviewer": ["audit_events.payload", "decisions.reviewer"],
        }
        assert inspect_store(path, store.phi, markers) == {
            **attributed,
            **{key: ["notes.sealed"] for key in bodies},
        }
    with encrypted_store(path) as store, tenancy.acting_for(ORG_A):
        history(store)
        shown = drafts.shown(store, case.id, reader="reader")
        assert [e["note"] for e in shown["events"] if e.get("note")] == [REVIEW, first, second]
        removed = store.erase_input(case.id, erased_by="operator", reason="request")
        assert removed["input"] and set(removed["notes"]) == refs.keys()
        erased(store)
    with encrypted_store(path) as reopened, tenancy.acting_for(ORG_A):
        erased(reopened)


def test_retained_governance(tmp_path: Path) -> None:
    """Use the serving decision's actual approval and hold readers, with no server or registry."""
    path = tmp_path / "history.sqlite"
    marks = {
        "hold": "synthetic hold reason sepia",
        "minutes": "synthetic approval minutes azure",
        "local": "synthetic registry reference aqua",
        "origin": "https://synthetic-registry.invalid",
    }
    expected = {
        "hold": ["audit_events.payload", "automation_holds.reason"],
        "minutes": ["audit_events.payload", "decisions.record", "governance_approvals.reference"],
        "local": ["audit_events.payload", "registry_approvals.reference"],
        "origin": ["audit_events.payload", "registry_approvals.registry"],
    }

    def check(current: AuditStore) -> None:
        assert current.holds(ORG_A) == []
        assert current.active_approval(agent.id, agent.digest) is None
        assert current.registry_approval(agent.id, agent.digest) is None
        with current._db.snapshot() as db:
            assert db.all(
                "SELECT reason, lifted_by FROM automation_holds WHERE id = ?", (hold["id"],)
            ) == [{"reason": marks["hold"], "lifted_by": "operator"}]
            assert db.all("SELECT record FROM decisions WHERE id = ?", (case.id,)) == [original]
        assert current.approvals()[0]["reference"] == marks["minutes"]
        assert current.registry_approvals()[0]["reference"] == marks["local"]
        assert inspect_store(path, current.phi, marks) == expected
        assert current.verify(notes=True)["ok"]

    with encrypted_store(path) as store, tenancy.acting_for(ORG_A):
        serving = start_serving(
            store=store,
            agents_paths=[CLINICAL_DIR],
            providers=None,
            default_providers=None,
            datasets_dir=None,
            sign_in=None,
            ehrs={},
            cds=None,
            phi=store.phi,
            budget=None,
            validation="warn",
            deadline_s=0,
            connection_for=lambda _: None,
            recall_background=False,
        )
        agent = serving.agent_or_404("mendari-test/clinical-review")
        risk = store.approve_automation(
            agent_id=agent.id,
            agent_digest=agent.digest,
            risk_level=2,
            approver="chair",
            reference=marks["minutes"],
            expires_at="2999-01-01T00:00:00+00:00",
        )
        approval = store.approve_registry_agent(
            agent_id=agent.id,
            agent_digest=agent.digest,
            registry=marks["origin"],
            approver="operator",
            reference=marks["local"],
        )
        hold = store.hold_automation(
            org=ORG_A,
            agent_id=agent.id,
            agent_digest=agent.digest,
            reason=marks["hold"],
            set_by="operator",
        )
        case = serving.decision_for(agent.id)(
            {"note": {"text": "Synthetic mild pain for two days."}}
        )
        assert f"automation is on hold: hold {hold['id']}" in case.reasons
        with store._db.snapshot() as db:
            (original,) = db.all("SELECT record FROM decisions WHERE id = ?", (case.id,))
        assert lifetime.parse(original["record"])["governance"]["reference"] == marks["minutes"]
        assert inspect_store(path, store.phi, marks) == expected
        assert store.lift_hold(hold["id"], lifted_by="operator", org=ORG_A)
        assert store.revoke_approval(risk["id"], revoked_by="operator")
        assert store.revoke_registry_approval(approval["id"], revoked_by="operator")
        assert store.erase_input(case.id, erased_by="operator", reason="request")["input"]
        check(store)
    with encrypted_store(path) as reopened, tenancy.acting_for(ORG_A):
        check(reopened)
