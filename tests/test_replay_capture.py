# SPDX-License-Identifier: Apache-2.0
"""Synthetic, detached replay at the point each attempt is made (ADR-0040)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore, Decision, load_agent
from mendari.core import actions, clock, replay, replay_basis, replay_capture, replay_wire
from mendari.core.audit import ENGINE_SCHEMA, Answering
from mendari.core.audit._decisions import answer_commitment
from mendari.core.canonical import canonical
from mendari.core.decision import HOLD_UNREAD, ApprovedOverride, DecisionResult
from mendari.core.policy import GovernanceOverride
from mendari.core.replay_capture import Basis, capture
from mendari.core.workflow_runs import RunLink, Upstream
from mendari.errors import DecisionUnrecorded, HubError, StoreBusy
from tests.conftest import message
from tests.support.replay_capture import attempts
from tests.test_held_texts import MODES, writing
from tests.test_stops_moved import (
    LETTER,
    REFILL,
    RUDE,
    approve,
    hence,
    in_flight,
    pulled_and_approved,
    risky,
    served,
)


def paired(store: AuditStore, result: DecisionResult, member: bytes) -> replay_wire.Member:
    """Check a detached projection against the exact row. Never relabel it in the store."""
    with store._db.snapshot() as db:
        row = db.one(
            "SELECT d.record, d.review_status, e.payload, e.writer, e.hash "
            "FROM decisions d JOIN audit_events e "
            "ON d.id = e.decision_id WHERE d.id = ? AND e.event = 'decision.created'",
            (result.id,),
        )
        events = db.all(
            "SELECT event, payload FROM audit_events WHERE decision_id = ? ORDER BY seq",
            (result.id,),
        )
    assert row is not None and row["writer"] == ENGINE_SCHEMA.version
    assert row["hash"] == result.event_hash and result.answer_salt
    expected = answer_commitment(result, Answering(result.answer_salt))
    assert json.loads(row["payload"])["answer_sha256"] == expected
    stored = row["record"].encode()
    assert hashlib.sha256(stored).hexdigest() == json.loads(row["payload"])["record_sha256"]
    # The record the store keeps is `/2`: the member of the attempt that committed, byte for byte
    # (batch 4 of notes/plans/e6-engine-6.md), and nothing else that the answer did not have.
    kept = json.loads(stored)
    assert kept["record_format"] == replay_wire.RECORD
    assert canonical(kept["policy_replay"]).encode() == member
    assert "policy_replay" not in result.to_dict()
    # The record's `input` was always the store's own (kept, or null).
    added = {"input", "policy_replay", "record_format"}
    assert kept.keys() - result.to_record().keys() == added
    report = replay.document(stored, candidate=True)
    assert report.exit_code == 0 and report.status == report.candidate
    assert not report.authenticated
    (scanned,) = [row for row in _scanned(store) if row.decision == result.id]
    assert scanned.report.authenticated and scanned.report.status == report.status
    read = replay_wire.read(member)
    assert read.observed.review == row["review_status"]
    proposed = [json.loads(e["payload"]) for e in events if e["event"] == "action.proposed"]
    assert [a["action_id"] for a in proposed] == [a.id for a in result.actions or ()]
    assert [(a["disposition"], a["reason"]) for a in proposed] == [
        (a.disposition, a.reason) for a in read.observed.actions or ()
    ]
    held = [json.loads(e["payload"])["output"] for e in events if e["event"] == "output.held"]
    assert held == sorted(result.drafts())
    return read


def _scanned(store: AuditStore) -> list[Any]:
    """Each decision the store holds, as `mendari audit replay` reads it from the database."""
    rows: list[Any] = []
    store.replay_scan(org=None, all_orgs=True, emit=rows.append)
    return rows


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("shadow", [False, True])
def test_final_inputs_after_a_hold_moves(
    tmp_path: Path, db_target: str, mode: str, shadow: bool
) -> None:
    with AuditStore(db_target, phi=MODES[mode]) as store:
        folder = writing(tmp_path)
        fixture = folder / "fixtures" / "mock_agent.json"
        cases = json.loads(fixture.read_text())
        refill = next(case["response"] for case in cases["cases"] if case["match"] == "refill")
        refill["outputs"] = {"reply_draft": "PRIVATE-TEXT"}
        fixture.write_text(json.dumps(cases))
        engine = served(store, load_agent(folder))

        def hold() -> None:
            store.hold_automation(
                org=None, agent_id=None, agent_digest=None, reason="PRIVATE-HOLD", set_by="actor"
            )

        with attempts(engine) as seen, in_flight(hold):
            moved = engine.decide(message(REFILL), shadow=shadow)
        first, last = seen
        assert first.ids == last.ids == (moved.id, *(a.id for a in moved.actions or ()))
        assert first.salt == last.salt == moved.answer_salt
        assert first.member != last.member
        before = replay_wire.read(first.member)
        after = paired(store, moved, last.member)
        assert before.facts.evaluation and before.facts.evaluation.holds == []
        assert after.facts.evaluation and after.facts.evaluation.holds == ["operator"]
        assert before.observed.held_from == ("AUTO" if shadow else None)
        assert after.observed.held_from == ("HUMAN_REVIEW" if shadow else None)
        assert after.observed.review == "pending"
        assert after.observed.outputs and all(o.state == "held" for o in after.observed.outputs)
        assert b"PRIVATE-" not in last.member and moved.id.encode() not in last.member
        with attempts(engine) as starting:
            duplicate = engine.decide(message(REFILL), shadow=shadow)
        assert duplicate.id != moved.id
        assert len(starting) == 1 and last.member == starting[0].member
        assert store.verify()["ok"]


@pytest.mark.parametrize("text", [REFILL, LETTER, RUDE])
def test_revoked_registry_approval_rebuilds_policy_and_actions(
    tmp_path: Path, db_target: str, text: str
) -> None:
    with AuditStore(db_target) as store:
        agent, approval = pulled_and_approved(store, writing(tmp_path))
        engine = served(store, agent)

        def revoke() -> None:
            store.revoke_registry_approval(approval["id"], revoked_by="actor")

        with attempts(engine) as seen, in_flight(revoke):
            moved = engine.decide(message(text))
        first, last = seen
        assert first.ids == last.ids
        after = paired(store, moved, last.member)
        assert after.facts.evaluation and after.facts.evaluation.origin == ["unapproved"]
        assert after.observed.outcome == "HUMAN_REVIEW"
        assert all(a.disposition != "released" for a in after.observed.actions or ())
        if text == RUDE:
            assert replay_wire.read(first.member).observed.outcome == "BLOCK"
            assert any(r.code == "unapproved_block" and r.changed for r in after.observed.reasons)
        with attempts(engine) as starting:
            engine.decide(message(text))
        assert last.member == starting[0].member


@pytest.mark.parametrize(
    ("extra", "branch", "rejections"),
    [({}, "unreadable", 0), ({"rejected": ("PRIVATE-A", "PRIVATE-B")}, "refused", 2)],
)
def test_pre_policy_counts_keep_the_correct_branch(
    tmp_path: Path, db_target: str, extra: dict[str, Any], branch: str, rejections: int
) -> None:
    with AuditStore(db_target) as store:
        engine = served(store, load_agent(writing(tmp_path)))
        previous = engine.decide(message(LETTER), shadow=True)
        with attempts(engine) as seen:
            result = engine.decide(
                message(REFILL),
                unreadable=(("PRIVATE-key", "not_fetched"),) * 2,
                not_offered=("PRIVATE-limit",) * 2,
                shadow=True,
                after=[previous.id],
                **extra,
            )
        (only,) = seen
        value = paired(store, result, only.member)
        assert value.branch == branch and value.facts.rejections == rejections
        assert value.facts.unreadable == 1 and value.facts.limits == [0]
        assert value.facts.after == [0] and value.facts.evaluation is None
        assert value.observed.held_from == value.observed.outcome
        assert b"PRIVATE-" not in only.member and previous.id.encode() not in only.member


@pytest.mark.parametrize("changes", [1, 2, 3])
def test_one_or_two_approval_replacements_then_the_rebuild_limit(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: int
) -> None:
    with AuditStore(db_target) as store:
        agent = risky(tmp_path)
        engine = served(store, agent)
        approvals = [approve(store, agent, "PRIVATE-0", hence(days=10))]
        record = store.record

        def changed(*args: Any, **kwargs: Any) -> str:
            i = len(approvals)
            if i <= changes:
                approvals.append(approve(store, agent, f"PRIVATE-{i}", hence(days=10 + i)))
                store.revoke_approval(approvals[-2]["id"], revoked_by="actor")
            return record(*args, **kwargs)

        monkeypatch.setattr(store, "record", changed)
        with attempts(engine) as seen:
            if changes == 3:
                with pytest.raises(DecisionUnrecorded):
                    engine.decide(message(REFILL))
                assert len(seen) == 3
                with store._db.snapshot() as db:
                    assert not db.all("SELECT id FROM decisions")
                    assert not db.all(
                        "SELECT seq FROM audit_events WHERE event = 'decision.created'"
                    )
                return
            moved = engine.decide(message(REFILL))
        assert len(seen) == 1 + changes and len({a.ids for a in seen}) == 1
        assert all(a.salt == moved.answer_salt for a in seen)
        assert moved.governance and moved.governance["reference"] == f"PRIVATE-{changes}"
        assert moved.approval_id == approvals[-1]["id"]
        for attempt in seen:
            assert b"PRIVATE-" not in attempt.member and b"CMIO" not in attempt.member
            assert not any(str(a["id"]).encode() in attempt.member for a in approvals)
        before = replay_wire.read(seen[0].member).facts.evaluation
        final = paired(store, moved, seen[-1].member).facts.evaluation
        assert before and before.governance and before.governance.source == "external"
        assert final and final.governance and final.governance.source == "stored"


def test_commit_response_lost_then_hold_keeps_the_original_member(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The members only: the reply is lost after `store.record` returned (and counted), a path
    the real writer cannot take, so this harness counts the decision twice and is no measure of
    the tally (`tests/test_replay_writer.py` holds that)."""
    with AuditStore(db_target) as store:
        engine = served(store, load_agent(writing(tmp_path)))
        record = store.record
        committed = []

        def lost(*args: Any, **kwargs: Any) -> str:
            outcome = record(*args, **kwargs)
            committed.append(outcome)
            if len(committed) == 1:
                store.hold_automation(
                    org=None, agent_id=None, agent_digest=None, reason="PRIVATE-NEW", set_by="actor"
                )
                raise StoreBusy("statement")
            return outcome

        monkeypatch.setattr(store, "record", lost)
        with attempts(engine) as seen:
            made = engine.decide(message(REFILL))
        first, retried = seen
        assert retried == first
        assert committed == [made.event_hash, made.event_hash]
        kept = paired(store, made, first.member)
        assert kept.observed.outcome == "AUTO"
        assert kept.facts.evaluation and not kept.facts.evaluation.holds
        assert store.verify()["ok"]


@pytest.mark.parametrize("case", ["undeclared", "malformed"])
def test_action_refusals_preserve_the_check_without_its_text(
    case: str, db_target: str, tmp_path: Path
) -> None:
    with AuditStore(db_target) as store:
        engine = served(store, load_agent(writing(tmp_path)))
        with attempts(engine) as seen:
            made = engine.decide(message(case))
        data = seen[0].member
        p = paired(store, made, data).facts.evaluation
        assert p is not None and p.proposals
        assert p.proposals[-1].refusal == (
            "undeclared" if case == "undeclared" else "invalid_arguments"
        )
        assert (p.proposals[-1].action is None) == (case == "undeclared")
        assert not any(x in data for x in (b"delete_chart", b"SENTINEL", b"send_reply"))


def test_missing_or_unrepresentable_inputs_give_only_the_omission(tmp_path: Path) -> None:
    agent = load_agent(writing(tmp_path))
    made = Decision(agent).decide(message(REFILL))
    cases = [
        (made, None, "no_basis"),
        (made, Basis(shadow=True), "bounds"),
        (replace(made, limitations=("PRIVATE-TEXT",) * 2049), Basis(False), "bounds"),
        (replace(made, agent_digest="PRIVATE-DIGEST"), Basis(False), "bounds"),
    ]
    for result, basis, reason in cases:
        data = capture(agent, result, checked=(), basis=basis)
        assert json.loads(data) == {
            "format": replay_wire.FORMAT,
            "branch": "unavailable",
            "code": reason,
        }
        assert replay.verify(data).status == "unavailable"


def test_prefix_collisions_are_recorded_without_disclosing_workflow_ids(tmp_path: Path) -> None:
    agent = load_agent(writing(tmp_path))
    made = Decision(agent).decide(message(REFILL), rejected=["PRIVATE"])
    one, two = "01234567-0000-4000-8000-000000000001", "01234567-0000-4000-8000-000000000002"
    link = RunLink(
        one, (two,), (Upstream(one, "settled", "same"), Upstream(two, "settled", "same"))
    )
    data = capture(agent, replace(made, workflow_run=link), basis=Basis(False, 1), checked=())
    facts = replay_wire.read(data).facts
    assert [u.prefix for u in facts.upstream] == [None, 0] and facts.after == [1]
    assert b"01234567-" not in data and replay.verify(data).status == "no_policy"


@pytest.mark.parametrize("expiry", [False, True])
def test_final_replay_drops_a_revoked_or_expired_approval(
    db_target: str, tmp_path: Path, expiry: bool
) -> None:
    with AuditStore(db_target) as store:
        agent = risky(tmp_path)
        first = approve(store, agent, "PRIVATE-REF", hence(hours=1))
        engine = served(store, agent)

        def withdraw() -> None:
            if not expiry:
                store.revoke_approval(first["id"], revoked_by="PRIVATE-APPROVER")
                return
            # Put the preceding event beyond the approval's lifetime, on an unrelated agent.
            ahead = clock.utc_now() + timedelta(hours=2)
            with clock.override(utc=lambda: ahead, monotonic=lambda: 0.0, chain_uses_clock=True):
                store.hold_automation(
                    org=None,
                    agent_id="mendari-test/other",
                    agent_digest=None,
                    reason="PRIVATE-REASON",
                    set_by="actor",
                )

        with attempts(engine) as seen, in_flight(withdraw):
            result = engine.decide(message(REFILL))
        first_try, last = seen
        assert first_try.ids == last.ids and first_try.salt == last.salt
        start = replay_wire.read(first_try.member)
        assert start.observed.outcome == "AUTO"
        assert start.facts.evaluation and start.facts.evaluation.governance
        final = paired(store, result, last.member)
        assert final.observed.outcome == "HUMAN_REVIEW"
        assert final.facts.evaluation and final.facts.evaluation.governance is None
        assert any(s.code == "risk" and s.changed for s in final.observed.reasons)
        assert b"PRIVATE-" not in last.member + first_try.member


def test_the_original_read_tells_an_unavailable_hold_from_identical_operator_text(
    tmp_path: Path,
) -> None:
    agent = load_agent(writing(tmp_path))

    def unavailable(_: Any) -> str:
        raise StoreBusy("connection")

    for source, reason in ((unavailable, "unavailable"), (lambda _: HOLD_UNREAD, "operator")):
        made = Decision(agent, hold_source=source).decide(message(REFILL))
        data = replay_capture.from_attempt(agent, made)
        read = replay_wire.read(data)
        assert read.facts.evaluation and read.facts.evaluation.holds == [reason]
        assert replay.verify(data).status == "same"
        assert HOLD_UNREAD.encode() not in data


def test_the_private_attempt_contains_no_proposal_text_or_identifiers(tmp_path: Path) -> None:
    agent = load_agent(writing(tmp_path))
    engine = Decision(agent, hold_source=lambda _: "PRIVATE-REASON")
    result = engine.decide(message("undeclared"))
    assert result._replay is not None
    assert "_replay" not in repr(result)
    assert "_replay" not in result.to_dict()
    saved = json.dumps(asdict(result._replay), sort_keys=True)
    for marker in (
        "delete_chart",
        "send_reply",
        "SENTINEL",
        "PRIVATE-",
        result.id,
        result.agent_digest,
    ):
        assert marker not in saved
    member = replay_capture.from_attempt(agent, result)
    assert replay.verify(member).status == "same"
    assert replay_capture.from_attempt(agent, result) == member
    assert (
        replay.verify(replay_capture.from_attempt(agent, replace(result, _replay=None))).status
        == "unavailable"
    )


@pytest.mark.parametrize("source", ["yank", "withdrawn", "untrusted", "callback", "busy"])
def test_origin_causes_are_classified_at_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    from mendari.hub import client

    agent = load_agent(writing(tmp_path), origin="hub")
    pulled = {"yank": {"severity": "high"}} if source == "yank" else {}
    monkeypatch.setattr(type(agent), "pulled", property(lambda _: pulled))

    def withdrawn(*_: Any) -> bool:
        if source == "untrusted":
            raise HubError("PRIVATE-ERROR")
        return source == "withdrawn"

    def recalled(_: Any) -> str | None:
        if source == "busy":
            raise StoreBusy("connection")
        return "recalled by its registry (high)" if source == "callback" else None

    monkeypatch.setattr(client, "withdrawn", withdrawn)
    result = Decision(
        agent, origin_approval=lambda _: source != "busy", recall_source=recalled
    ).decide(message(REFILL))
    member = replay_capture.from_attempt(agent, result)
    view = replay_wire.read(member).facts.evaluation
    code = {"yank": "withdrawn", "callback": "unknown", "busy": "unavailable"}.get(source, source)
    assert view and view.origin == [code]
    assert b"PRIVATE-" not in member and b"recalled by" not in member
    assert replay.verify(member).status == "same"


def test_no_silent_substitution_of_a_missing_or_inconsistent_check(tmp_path: Path) -> None:
    agent = load_agent(writing(tmp_path))
    result = Decision(agent).decide(message(REFILL))
    saved = result._replay
    assert saved and saved.checks and saved.checks[0].declared is not None
    first, *others = saved.checks
    assert first.declared is not None
    wrong = [
        None,
        (),
        (replace(first, position=None), *others),
        (replace(first, position=10000), *others),
        (replace(first, declared=None), *others),
        (
            replace(
                first, declared=replace(first.declared, free_text=not first.declared.free_text)
            ),
            *others,
        ),
    ]
    for altered in wrong:
        changed = replace(result, _replay=replace(saved, checks=altered))
        assert replay.verify(replay_capture.from_attempt(agent, changed)).status == "unavailable"
    spec = next(iter(agent.manifest.actions.values()))
    check = actions.Checked(actions.Proposed("PRIVATE-NAME", {}), spec, None)
    assert replay_basis.checks(agent.manifest, [check]) is None
    assert replay_basis.checks(agent.manifest, [check] * 513) is None
    assert replay_basis.checks(agent.manifest, [replace(check, refusal="not_named")]) is None


def test_a_callback_identifier_is_never_store_provenance(db_target: str, tmp_path: Path) -> None:
    with AuditStore(db_target) as store:
        agent = risky(tmp_path)
        override = ApprovedOverride(
            GovernanceOverride("PRIVATE-PERSON", "PRIVATE-REF"),
            approval_id="57deafa2-74c5-438a-8054-000000000000",
        )
        engine = Decision(
            agent,
            store=store,
            governance_source=lambda _: override,
            hold_source=lambda _: "PRIVATE-HOLD",
        )
        with attempts(engine) as seen:
            made = engine.decide(message(REFILL))
        (attempt,) = seen
        evaluation = paired(store, made, attempt.member).facts.evaluation
        assert evaluation and evaluation.governance and evaluation.governance.source == "external"
        assert b"PRIVATE-" not in attempt.member and b"57deafa2" not in attempt.member


def test_an_ambiguous_or_mismatched_basis_cannot_look_complete(tmp_path: Path) -> None:
    agent = load_agent(writing(tmp_path))
    made = Decision(agent).decide(message(REFILL), rejected=("PRIVATE",))
    for result, basis in (
        (made, Basis(False, 1, holds=("operator",))),
        (made, Basis(False, 1, quota=True)),
        (made, Basis(False, 1, governance="stored")),
        (replace(made, workflow_run=RunLink("missing", ("missing",), ())), Basis(False, 1)),
    ):
        assert (
            replay.verify(capture(agent, result, basis=basis, checked=())).status == "unavailable"
        )
