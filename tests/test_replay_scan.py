# SPDX-License-Identifier: Apache-2.0
"""`mendari audit replay --db`: a read-only, organization-scoped scan of a store's decisions
(ADR-0040, section 1), on SQLite and Postgres. Records an earlier release kept (`/5` and before,
written here through `_legacy`) are all `legacy`: the scan gives the exact denominator and exits
2. Every row's bytes are tied to `record_sha256` and a
verified chain prefix before the reader sees them; nothing is written, and nothing of a record's
content reaches the output."""

from __future__ import annotations

import hashlib
import itertools
import json
import random
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from scripts import check_release

from mendari import Decision, __version__, load_agent
from mendari.cli import main
from mendari.core import replay, replay_capture, replay_wire, tenancy
from mendari.core.audit import AuditStore
from mendari.core.audit import _replay_scan as scanner
from mendari.core.canonical import canonical
from mendari.errors import StoreBusy
from mendari.evals.harness import load_dataset
from tests.conftest import DEMO_AGENT_DIR, ROOT, releasing
from tests.support import stored_contracts
from tests.support.released import catalog, downgrade, execute, postgres
from tests.support.replay_store import created as _created
from tests.support.replay_store import keep
from tests.support.replay_store import payload as _payload
from tests.support.replay_store import query as _query
from tests.support.replay_store import rechain as _rechain
from tests.support.replay_store import record_text as _record_text
from tests.support.replay_store import seq as _seq
from tests.support.replay_store import text as _text

MARKER = "Synthetic-marker-7f3a9c"


@pytest.fixture(scope="module")
def cases() -> list[dict[str, Any]]:
    agent = load_agent(DEMO_AGENT_DIR)
    records = load_dataset(agent.path("data/test.jsonl"), name="test").records[:6]
    return [record["input"] for record in records]


def _legacy() -> Any:
    """Records kept as a release before `mendari-engine/6` kept them: no member and no tag
    (`_with_member` is where the writer adds both)."""
    return stored_contracts.earlier_records()


def _decide(target: str, inputs: list[dict[str, Any]], org: str | None = None) -> list[str]:
    """Record a demo decision for each input in `org` (None: the default organization), as an
    earlier release kept it (`_legacy`), and return their ids in order."""
    agent = load_agent(DEMO_AGENT_DIR)
    made = []
    with AuditStore(target) as store, tenancy.acting_for(org), _legacy():
        for one in inputs:
            result = Decision(agent)(one)
            store.record(result, one)
            made.append(result.id)
    return made


def _scan(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, list[dict[str, Any]]]:
    code = main(["audit", "replay", *args])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    return code, lines


def _tables(target: str) -> dict[str, int]:
    """Each table's row count: the events, settings, ledger and key rows among them."""
    return {
        name: int(_query(target, f'SELECT COUNT(*) FROM "{name}"')[0][0])
        for name in sorted(catalog(target)["columns"])
    }


def _without_row(target: str, decision: str) -> None:
    """Delete a decision's row past what refers to it, as a damaged store would lack it."""
    if postgres(target):
        execute(
            target,
            "SET session_replication_role = replica",
            f"DELETE FROM decisions WHERE id = '{decision}'",
        )
        return
    execute(target, f"DELETE FROM decisions WHERE id = '{decision}'")


def _replayable(
    target: str,
    inputs: list[dict[str, Any]],
    org: str | None = None,
    *,
    shadow: bool = False,
    refused: bool = False,
    hash_only: bool = False,
    engine: str | None = None,
) -> list[str]:
    """Decisions whose stored records carry a replay member, as a later release would write
    them: projected from each decision's own facts, stored, and chained by their digest."""
    agent = load_agent(DEMO_AGENT_DIR)
    made, records = [], {}
    for one in inputs:
        result = Decision(agent, origin_cap=False).decide(
            one, shadow=shadow, rejected=("synthetic",) if refused else ()
        )
        with AuditStore(target) as store, tenancy.acting_for(org), _legacy():
            store.record(result, one, store_input="hash" if hash_only else "full")
        member = json.loads(replay_capture.from_attempt(agent, result))
        records[result.id] = canonical(
            {
                **json.loads(_record_text(target, result.id)),
                "record_format": replay_wire.RECORD,
                "policy_replay": {**member, "engine": engine or member["engine"]},
            }
        )
        made.append(result.id)
    keep(target, records)
    return made


@pytest.mark.parametrize(
    "change",
    [
        "agent",
        "decision",
        "disposition",
        "reason",
        "effect",
        "owner",
        "missing",
        "foreign_note",
        "note_owner",
        "held_output",
        "held_note",
        "request",
        "detached",
        "note_commitment",
        "note_id",
        "identifier",
        "invalid_payload",
        "invalid_json",
        "broken_proposal",
        "extra_answer",
    ],
)
def test_the_recorded_facts_need_their_own_original_events_and_row(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str], change: str
) -> None:
    first, second = _replayable(db_target, cases[:2], shadow=True)
    matched = []
    for decision in (first, second):
        events = _query(
            db_target,
            "SELECT seq, event, payload FROM audit_events "
            f"WHERE decision_id = '{decision}' ORDER BY seq",
        )
        matched.append({kind: (seq, json.loads(value)) for seq, kind, value in events})
    seq, action = matched[1]["action.proposed"]
    held_seq, held = matched[1]["output.held"]
    assert action["source"] == "answer" and held["note_ref"]
    position = _seq(db_target, first)
    if change == "agent":
        execute(db_target, f"UPDATE decisions SET agent_digest = '{MARKER}' WHERE id = '{second}'")
    elif change in ("decision", "detached"):
        (raw,) = _query(db_target, f"SELECT record FROM decisions WHERE id = '{second}'")[0]
        record = json.loads(raw)
        record["id"] = first
        text = canonical(record if change == "decision" else record["policy_replay"])
        execute(db_target, f"UPDATE decisions SET record = {_text(text)} WHERE id = '{second}'")
        payload = _payload(db_target, second)
        payload["record_sha256"] = hashlib.sha256(text.encode()).hexdigest()
        _rechain(db_target, payloads={_seq(db_target, second): payload})
    elif change == "missing":
        execute(db_target, f"DELETE FROM audit_events WHERE seq = {seq}")
        _rechain(db_target, payloads={})
    elif change == "invalid_payload":
        _rechain(db_target, payloads={seq: {"org": "default"}})
    elif change == "invalid_json":
        execute(db_target, f"UPDATE audit_events SET payload = '{MARKER}' WHERE seq = {seq}")
        _rechain(db_target, payloads={})
    elif change == "broken_proposal":
        execute(
            db_target, f"UPDATE audit_events SET created_at = created_at || ' ' WHERE seq = {seq}"
        )
    elif change == "extra_answer":
        with AuditStore(db_target) as store, store._db.session(exclusive=True) as db:
            store._append(db, second, "action.proposed", action)
    elif change == "note_owner":
        note = action["note_ref"]["id"]
        execute(db_target, f"UPDATE notes SET org = '{MARKER}' WHERE id = '{note}'")
    elif change in ("held_output", "held_note"):
        if change == "held_note":
            held["note_ref"] = action["note_ref"]
        else:
            held["output"] = MARKER
        _rechain(db_target, payloads={held_seq: held})
    else:
        action.update(
            {
                "disposition": {"disposition": "released"},
                "reason": {"reason": "automated"},
                "owner": {"org": MARKER},
                "effect": {"effect": "contact"},
                "foreign_note": {"note_ref": matched[0]["action.proposed"][1]["note_ref"]},
                "request": {"source": "request"},
                "identifier": {"action_id": MARKER},
                "note_commitment": {"note_ref": {**action["note_ref"], "sha256": MARKER}},
                "note_id": {"note_ref": {"id": MARKER}},
            }[change]
        )
        _rechain(db_target, payloads={seq: action})
    code, found = _scan(capsys, "--db", db_target, "--org", "default", "--candidate")
    a, b, summary = found
    assert a["authenticated"] and a["status"] == "same"
    assert code == 2 and b["evidence"] == "source" and not b["authenticated"]
    assert b["status"] == "invalid" and b["candidate"] is None
    assert summary["authenticated"] == 1 and summary["counts"] == {"same": 1, "invalid": 1}
    assert MARKER not in json.dumps(found)
    code, resumed = _scan(
        capsys,
        "--db",
        db_target,
        "--all-orgs",
        "--end",
        summary["end"],
        "--resume",
        str(position),
    )
    assert code == 2 and resumed[0]["decision"] == second and resumed[0]["evidence"] == "source"


def test_later_review_and_erasure_cannot_change_the_original_observation(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    (decision,) = _replayable(db_target, cases[:1], shadow=True)
    with AuditStore(db_target) as store:
        row = store.get(decision)
        assert row is not None and row["review_status"] == "pending"
        Decision(load_agent(DEMO_AGENT_DIR), store=store).authorize_action(
            decision, "synthetic_undeclared", {}
        )
        assert [
            json.loads(payload)["source"]
            for (payload,) in _query(
                db_target,
                f"SELECT payload FROM audit_events WHERE decision_id = '{decision}' "
                "AND event = 'action.proposed' ORDER BY seq",
            )
        ] == ["answer", "request"]
        store.resolve_review(
            decision, final_label=row["recommendation"], reviewer="synthetic", texts=releasing(row)
        )
        store.erase_input(decision, erased_by="operator", reason="request")
    code, lines = _scan(capsys, "--db", db_target, "--org", "default", "--candidate")
    assert code == 0 and lines[0]["status"] == lines[0]["candidate"] == "same"
    assert lines[0]["authenticated"]


def test_the_scan_needs_the_whole_creation_even_at_an_explicit_end(
    db_target: str,
    cases: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (decision,) = _replayable(db_target, cases[:1], shadow=True, hash_only=True)
    end = _query(db_target, f"SELECT hash FROM audit_events WHERE seq = {_created(decision)}")[0][0]
    monkeypatch.setattr(scanner, "PAGE_ROWS", 1)
    code, lines = _scan(capsys, "--db", db_target, "--org", "default", "--end", end)
    assert code == 2 and lines[0]["evidence"] == "source"
    _replayable(db_target, cases[1:2], refused=True)
    code, lines = _scan(capsys, "--db", db_target, "--org", "default")
    assert code == 0 and lines[-1]["counts"] == {"same": 1, "no_policy": 1}
    assert lines[-1]["authenticated"] == 2


def test_demo_decisions_scan_as_legacy_with_the_exact_denominator(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    made = _decide(db_target, cases)
    code, lines = _scan(capsys, "--db", db_target, "--org", "default")
    *rows, summary = lines
    assert code == 2
    assert [row["decision"] for row in rows] == made
    assert all(row["status"] == "legacy" and row["authenticated"] for row in rows)
    assert all(row["evidence"] is None for row in rows)
    assert summary["rows"] == len(made) and summary["counts"] == {"legacy": len(made)}
    assert summary["authenticated"] == len(made) and summary["end"]
    assert not {"incomplete", "stopped", "broken_at", "mismatched"} & summary.keys()
    code, lines = _scan(capsys, "--db", db_target, "--all-orgs", "--candidate")
    assert code == 2 and lines[-1]["candidates"] == {"not_run": len(made)}


def test_one_changed_byte_makes_only_that_row_invalid(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    made = _decide(db_target, cases[:4])
    execute(
        db_target,
        'UPDATE decisions SET record = replace(record, \'"outcome":"\', \'"outcome":" \') '
        f"WHERE id = '{made[2]}'",
    )
    _, lines = _scan(capsys, "--db", db_target, "--org", "default")
    *rows, summary = lines
    by_id = {row["decision"]: row for row in rows}
    assert by_id[made[2]]["status"] == "invalid" and by_id[made[2]]["evidence"] == "digest"
    assert not by_id[made[2]]["authenticated"]
    assert all(by_id[i]["status"] == "legacy" for i in made if i != made[2])
    assert summary["counts"] == {"legacy": 3, "invalid": 1} and summary["authenticated"] == 3


def test_a_broken_chain_invalidates_the_rows_from_the_break(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    made = _decide(db_target, cases[:4])
    execute(
        db_target,
        f"UPDATE audit_events SET created_at = created_at || ' ' WHERE seq = {_created(made[2])}",
    )
    _, lines = _scan(capsys, "--db", db_target, "--org", "default")
    rows = {row["decision"]: row for row in lines[:-1]}
    assert [rows[i]["evidence"] for i in made] == [None, None, "chain", "chain"]
    assert lines[-1]["broken_at"] == _seq(db_target, made[2])


def test_a_link_to_another_event_breaks_the_chain(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    # Only the link is changed: the event's own hash, over the true predecessor, still holds.
    made = _decide(db_target, cases[:3])
    execute(
        db_target,
        f"UPDATE audit_events SET prev_hash = '{'1' * 64}' WHERE seq = {_created(made[1])}",
    )
    _, lines = _scan(capsys, "--db", db_target, "--org", "default")
    assert [row["evidence"] for row in lines[:-1]] == [None, "chain", "chain"]
    assert lines[-1]["broken_at"] == _seq(db_target, made[1])


def test_a_break_outside_the_organizations_rows_is_never_agreement(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    own = _replayable(db_target, cases[:2], "a")
    other = _replayable(db_target, cases[:1], "b")
    code, lines = _scan(capsys, "--db", db_target, "--org", "a")
    assert code == 0 and [row["decision"] for row in lines[:-1]] == own
    execute(
        db_target,
        f"UPDATE audit_events SET created_at = created_at || ' ' WHERE seq = {_created(other[0])}",
    )
    code, lines = _scan(capsys, "--db", db_target, "--org", "a")
    assert code == 2 and lines[-1]["broken_at"] == _seq(db_target, other[0])
    assert [row["status"] for row in lines[:-1]] == ["same", "same"]  # before the break


def test_a_creation_event_moved_to_another_organization_is_counted(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    made = _replayable(db_target, cases[:3], "a")
    changed = {_seq(db_target, made[2]): {**_payload(db_target, made[2]), "org": "elsewhere"}}
    execute(
        db_target,
        f"UPDATE audit_events SET payload = {_text(canonical(*changed.values()))} "
        f"WHERE seq = {_created(made[2])}",
    )
    code, lines = _scan(capsys, "--db", db_target, "--org", "a")
    *rows, summary = lines
    assert code == 2 and [row["decision"] for row in rows] == made[:2]
    assert summary["mismatched"] == 1 and summary["broken_at"] == _seq(db_target, made[2])
    assert "elsewhere" not in json.dumps(lines)
    # The same where the chain was linked again: the count alone says it.
    _rechain(db_target, payloads=changed)
    code, lines = _scan(capsys, "--db", db_target, "--org", "a")
    assert code == 2 and lines[-1]["mismatched"] == 1 and "broken_at" not in lines[-1]


def test_a_payload_that_only_holds_the_organizations_name_is_not_its_own(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    own = _replayable(db_target, cases[:1], "a")
    other = _replayable(db_target, cases[:1], "b")
    # The text the database looks for, inside another organization's payload.
    nested = {**_payload(db_target, other[0]), "inner": {"org": "a"}}
    _rechain(db_target, payloads={_seq(db_target, other[0]): nested})
    code, lines = _scan(capsys, "--db", db_target, "--org", "a")
    assert code == 0 and [row["decision"] for row in lines[:-1]] == own
    assert lines[-1]["rows"] == 1 and "mismatched" not in lines[-1]


def test_a_decision_whose_row_is_gone_is_missing(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    made = _decide(db_target, cases[:3])
    _without_row(db_target, made[1])
    for scope in (("--org", "default"), ("--all-orgs",)):
        code, lines = _scan(capsys, "--db", db_target, *scope)
        assert code == 2 and [row["evidence"] for row in lines[:-1]] == [None, "missing", None]
        assert lines[-1]["counts"] == {"legacy": 2, "invalid": 1}


@pytest.mark.parametrize(
    ("reports", "code", "said"),
    [
        (["same", "same"], 0, {"same": 2}),
        (["no_policy", "same"], 0, {"no_policy": 1, "same": 1}),
        (["changed", "same"], 1, {"changed": 1, "same": 1}),
        (["changed", "unavailable"], 2, {"changed": 1, "unavailable": 1}),
        (["unsupported", "same"], 2, {"unsupported": 1, "same": 1}),
        (["legacy", "changed"], 2, {"legacy": 1, "changed": 1}),
        (["same", "invalid"], 2, {"same": 1, "invalid": 1}),
    ],
)
def test_each_status_is_counted_and_the_worst_gives_the_exit_code(
    tmp_path: Path,
    cases: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    reports: list[str],
    code: int,
    said: dict[str, int],
) -> None:
    target = str(tmp_path / "audit.db")
    _replayable(target, cases[:2])
    given = iter(reports)

    def reader(data: bytes, *, candidate: bool) -> replay.Report:
        status = next(given)
        return replay.Report(status, ("outcome",) if status == "changed" else ())

    monkeypatch.setattr(replay, "recorded", reader)
    found, lines = _scan(capsys, "--db", target, "--org", "default")
    assert found == code and [row["status"] for row in lines[:-1]] == reports
    assert lines[-1]["counts"] == said and lines[-1]["rows"] == 2


def test_candidate_changes_are_counted_apart(
    tmp_path: Path,
    cases: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = str(tmp_path / "audit.db")
    _replayable(target, cases[:4])
    same = replay.Report("same", candidate="same")
    given = iter(
        [
            same,
            replace(same, candidate="changed", candidate_differences=("outcome", "rule")),
            replace(same, candidate="changed", candidate_differences=("outcome",)),
            replace(same, candidate="changed", runtime_differences=("rules[0].mass",)),
        ]
    )
    monkeypatch.setattr(replay, "recorded", lambda data, *, candidate: next(given))
    code, lines = _scan(capsys, "--db", target, "--org", "default", "--candidate")
    summary = lines[-1]
    assert code == 1 and summary["counts"] == {"same": 4}
    assert summary["candidates"] == {"same": 1, "changed": 3}
    assert summary["policy_changes"] == 2 and summary["runtime_changes"] == 1


def test_records_with_a_replay_member_are_replayed(
    db_target: str,
    cases: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = _replayable(db_target, cases[:3])
    code, lines = _scan(capsys, "--db", db_target, "--org", "default")
    assert code == 0 and [row["decision"] for row in lines[:-1]] == made
    assert all(row["status"] == "same" and row["authenticated"] for row in lines[:-1])
    assert all(row["candidate"] is None for row in lines[:-1])
    assert lines[-1]["counts"] == {"same": 3} and lines[-1]["authenticated"] == 3
    code, lines = _scan(capsys, "--db", db_target, "--org", "default", "--candidate")
    assert code == 0 and lines[-1]["candidates"] == {"same": 3}
    assert lines[-1]["policy_changes"] == lines[-1]["runtime_changes"] == 0

    installed = replay._candidate

    def stricter(facts: Any, profile: str) -> dict[str, Any]:
        return {**installed(facts, profile), "outcome": "BLOCK"}

    monkeypatch.setattr(replay, "_candidate", stricter)
    code, lines = _scan(capsys, "--db", db_target, "--org", "default", "--candidate")
    assert code == 1 and lines[-1]["counts"] == {"same": 3}
    assert lines[-1]["candidates"] == {"changed": 3} and lines[-1]["policy_changes"] == 3
    code, _ = _scan(capsys, "--db", db_target, "--org", "default")
    assert code == 0  # the history is not the candidate's
    _decide(db_target, cases[:1])  # one untagged row after them: never a whole agreement
    code, lines = _scan(capsys, "--db", db_target, "--org", "default")
    assert code == 2 and lines[-1]["counts"] == {"same": 3, "invalid": 1}


def test_an_organization_never_sees_another_organizations_decisions(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    # Ids whose text holds another's ("a" in "a-b"), the same inputs in each organization, and
    # the default organization beside them.
    first = _decide(db_target, cases[:3], "a")
    second = _decide(db_target, cases[:2], "a-b")
    default = _decide(db_target, cases[:1])
    for org, own in (("a", first), ("a-b", second), ("default", default), ("b", [])):
        code, lines = _scan(capsys, "--db", db_target, "--org", org)
        *rows, summary = lines
        assert [row["decision"] for row in rows] == own, org
        assert summary["rows"] == len(own) and code == 2
    _, lines = _scan(capsys, "--db", db_target, "--all-orgs")
    assert [row["decision"] for row in lines[:-1]] == first + second + default


def test_a_row_moved_to_another_organization_is_counted_in_both_scopes_and_shown_in_neither(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    moved, kept = _replayable(db_target, cases[:2], "a")
    execute(db_target, f"UPDATE decisions SET org = 'b' WHERE id = '{moved}'")
    code, lines = _scan(capsys, "--db", db_target, "--org", "a")
    assert code == 2 and [row["decision"] for row in lines[:-1]] == [kept]
    assert lines[-1]["rows"] == 1 and lines[-1]["mismatched"] == 1
    assert "broken_at" not in lines[-1]
    code, lines = _scan(capsys, "--db", db_target, "--org", "b")
    end = _query(db_target, "SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1")[0][0]
    assert code == 2 and lines == [
        {
            "rows": 0,
            "counts": {},
            "authenticated": 0,
            "end": end,
            "mismatched": 1,
            "position": _seq(db_target, moved),
            "first_tagged": None,
        }
    ]
    assert moved not in json.dumps(lines)
    code, lines = _scan(capsys, "--db", db_target, "--all-orgs")
    rows = {row["decision"]: row for row in lines[:-1]}
    assert code == 2 and "mismatched" not in lines[-1]
    assert rows[moved]["evidence"] == "organization" and rows[kept]["status"] == "same"


def test_a_resumed_scan_counts_each_mismatch_once(
    db_target: str, cases: list[dict[str, Any]]
) -> None:
    made = _decide(db_target, cases[:5], "a")
    for moved in (made[1], made[4]):
        execute(db_target, f"UPDATE decisions SET org = 'b' WHERE id = '{moved}'")
    counted, seen, end, position = 0, [], None, None
    with AuditStore(db_target, read_only=True) as store:
        while True:
            summary = store.replay_scan(
                org="a", budget=1, end=end, resume=position,
                emit=lambda row: seen.append(row.decision),
            )  # fmt: skip
            counted += summary.get("mismatched", 0)
            end, position = summary["end"], summary["position"]
            if "incomplete" not in summary:
                break
            assert summary["stopped"] == "budget"
    assert counted == 2 and seen == [made[0], made[2], made[3]]


def test_a_scan_resumes_after_an_interruption_and_refuses_a_moved_end(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    made = _decide(db_target, cases)
    code, lines = _scan(capsys, "--db", db_target, "--org", "default", "--budget", "2")
    first = lines[-1]
    assert code == 2 and first["incomplete"] and first["rows"] == 2
    seen = [row["decision"] for row in lines[:-1]]
    # Decisions recorded after the pinned end are never part of the resumed scan.
    later = _decide(db_target, cases[:2])
    end = first["end"]
    while True:
        code, lines = _scan(
            capsys, "--db", db_target, "--org", "default", "--end", end,
            "--resume", str(lines[-1]["position"]), "--budget", "3",
        )  # fmt: skip
        seen += [row["decision"] for row in lines[:-1]]
        assert lines[-1]["end"] == end
        if not lines[-1].get("incomplete"):
            break
    assert seen == made and not set(later) & set(seen)
    code, lines = _scan(capsys, "--db", db_target, "--org", "default")
    assert [row["decision"] for row in lines[:-1]] == made + later
    for moved in ("0" * 64, end[::-1]):
        code, lines = _scan(
            capsys, "--db", db_target, "--org", "default", "--end", moved, "--resume", "1"
        )
        assert (code, lines) == (2, [{"rows": 0, "counts": {}, "refused": "end"}])
    # Past the end, before the start, and where an event was: none names an event.
    gone = _seq(db_target, made[3])
    execute(db_target, f"DELETE FROM audit_events WHERE seq = {gone}")
    for place in ("999999", "0", "-1", str(gone)):
        code, lines = _scan(
            capsys, "--db", db_target, "--org", "default", "--end", end, f"--resume={place}"
        )
        assert (code, lines) == (2, [{"rows": 0, "counts": {}, "refused": "position"}]), place


def _driver_error(target: str, *, lost: bool) -> Exception:
    """An error of this store's own driver: the snapshot gone, or a fault that stays."""
    if postgres(target):
        import psycopg

        if lost:
            return psycopg.errors.AdminShutdown(MARKER)
        return psycopg.errors.UndefinedColumn(MARKER)
    error = sqlite3.OperationalError(MARKER) if lost else sqlite3.DatabaseError(MARKER)
    error.sqlite_errorname = "SQLITE_BUSY" if lost else "SQLITE_CORRUPT"
    return error


def test_which_driver_errors_lose_a_snapshot() -> None:
    import psycopg
    from psycopg_pool import PoolTimeout

    errors = psycopg.errors
    lost: tuple[Exception, ...] = (
        StoreBusy("statement"),
        PoolTimeout(),
        psycopg.OperationalError("the connection is closed"),
        errors.SerializationFailure(),
        errors.DeadlockDetected(),
        errors.QueryCanceled(),
        errors.LockNotAvailable(),
        errors.IdleInTransactionSessionTimeout(),
        errors.ConnectionFailure(),
    )
    for error in lost:
        assert scanner._stopped_by(error) == ("snapshot", None), error
    named = sqlite3.OperationalError()
    named.sqlite_errorname = "SQLITE_IOERR_READ"
    faults: tuple[tuple[Exception, str], ...] = (
        (errors.SyntaxError(), "42601"),
        (errors.DataCorrupted(), "XX001"),
        (psycopg.ProgrammingError(), "ProgrammingError"),
        (named, "SQLITE_IOERR_READ"),
        (sqlite3.ProgrammingError(), "ProgrammingError"),
    )
    for error, code in faults:
        assert scanner._stopped_by(error) == ("database", code), error
    assert scanner._stopped_by(KeyError("x")) is None


def test_an_error_of_the_scans_own_is_raised(
    tmp_path: Path, cases: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    target = str(tmp_path / "audit.db")
    _decide(target, cases[:1])

    def wrong(*args: Any) -> Any:
        raise KeyError("wrong")

    monkeypatch.setattr(scanner, "_checked", wrong)
    with AuditStore(target, read_only=True) as store, pytest.raises(KeyError):
        store.replay_scan(org="default")


def test_a_fault_that_stays_is_named_and_not_offered_again(
    db_target: str,
    cases: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = _decide(db_target, cases[:3])
    real = scanner._checked
    fault = _driver_error(db_target, lost=False)

    def failing(db: Any, row: Any, *rest: Any) -> Any:
        if row["decision_id"] == made[1]:
            raise fault
        return real(db, row, *rest)

    monkeypatch.setattr(scanner, "_checked", failing)
    code = main(["audit", "replay", "--db", db_target, "--org", "default"])
    captured = capsys.readouterr()
    summary = json.loads(captured.out.splitlines()[-1])
    assert code == 2 and summary["incomplete"] and summary["stopped"] == "database"
    assert summary["error"] == ("42703" if postgres(db_target) else "SQLITE_CORRUPT")
    assert summary["position"] == _seq(db_target, made[0])
    assert "mendari audit verify" in captured.err and MARKER not in captured.out + captured.err


@pytest.mark.parametrize("lost", [True, False])
def test_a_failure_while_the_chain_is_pinned_keeps_the_end_it_was_given(
    db_target: str, cases: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    _decide(db_target, cases[:2])
    with AuditStore(db_target, read_only=True) as store:
        done = store.replay_scan(org="default", budget=1)

        def failing(*args: Any) -> Any:
            raise _driver_error(db_target, lost=lost)

        monkeypatch.setattr(scanner, "_chain_pages", failing)
        again = store.replay_scan(org="default", end=done["end"], resume=done["position"])
        first = store.replay_scan(org="default")
    stopped = "snapshot" if lost else "database"
    assert again["stopped"] == first["stopped"] == stopped and again["exit"] == first["exit"] == 2
    assert (again["end"], again["position"]) == (done["end"], done["position"])
    assert (first["end"], first["position"]) == (None, None)  # nothing was checked


def test_text_that_is_not_utf8_breaks_the_chain_and_not_the_scan(
    tmp_path: Path, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    # SQLite only: Postgres refuses such text when it is written.
    target = str(tmp_path / "audit.db")
    made = _decide(target, cases[:3])
    execute(
        target,
        f"UPDATE audit_events SET payload = CAST(x'ff' AS TEXT) WHERE seq = {_created(made[1])}",
    )
    code, lines = _scan(capsys, "--db", target, "--all-orgs")
    assert code == 2 and [row["evidence"] for row in lines[:-1]] == [None, "chain", "chain"]
    assert lines[-1]["broken_at"] == _seq(target, made[1]) and "incomplete" not in lines[-1]


def test_a_lost_snapshot_reports_where_to_resume(
    db_target: str,
    cases: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = _decide(db_target, cases[:4])
    real = scanner._checked
    calls = []

    def flaky(*args: Any) -> Any:
        calls.append(1)
        if len(calls) == 3:
            raise _driver_error(db_target, lost=True)
        return real(*args)

    monkeypatch.setattr(scanner, "_checked", flaky)
    seen: list[str] = []
    with AuditStore(db_target, read_only=True) as store:
        summary = store.replay_scan(org="default", emit=lambda row: seen.append(row.decision))
    assert summary["incomplete"] and summary["exit"] == 2 and seen == made[:2]
    assert summary["stopped"] == "snapshot" and "error" not in summary
    monkeypatch.setattr(scanner, "_checked", real)
    with AuditStore(db_target, read_only=True) as store:
        rest = store.replay_scan(
            org="default",
            resume=summary["position"],
            end=summary["end"],
            emit=lambda row: seen.append(row.decision),
        )
    assert seen == made and rest["rows"] == 2 and "incomplete" not in rest


class _Pages:
    """A session that says where each page it is asked for starts."""

    def __init__(self, db: Any, asked: Callable[[int], None]):
        self._db, self._asked, self.kind = db, asked, db.kind

    def all(self, sql: str, params: tuple[Any, ...]) -> Any:
        self._asked(params[0])
        return self._db.all(sql, params)


def test_pages_are_bounded_by_rows_and_bytes_with_gaps(
    db_target: str, cases: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _decide(db_target, cases)  # other events lie between the creations: gaps
    places = [_seq(db_target, one) for one in made]
    sizes = [
        int(_query(db_target, f"SELECT length(record) FROM decisions WHERE id = '{one}'")[0][0])
        for one in made
    ]
    pairs = max(a + b for a, b in itertools.pairwise(sizes))
    assert pairs < sum(sorted(sizes)[:3])  # two records fit in that many bytes, never three
    with AuditStore(db_target, read_only=True) as store, store._db.snapshot() as db:
        for count, size, starts in (
            (scanner.PAGE_ROWS, scanner.PAGE_BYTES, [0]),
            (4, scanner.PAGE_BYTES, [0, places[3]]),
            (scanner.PAGE_ROWS, pairs, [0, places[1], places[3]]),
            (scanner.PAGE_ROWS, 1, [0, *places[:-1]]),  # one row a page, however large
        ):
            monkeypatch.setattr(scanner, "PAGE_ROWS", count)
            monkeypatch.setattr(scanner, "PAGE_BYTES", size)
            pages: list[int] = []
            spied = _Pages(db, pages.append)
            rows = [row["decision_id"] for row in scanner._rows(spied, "default", 0, 10**9)]  # type: ignore[arg-type]
            assert rows == made
            assert pages == starts, (count, size)


def test_records_are_read_in_ranges_and_bounded(
    db_target: str, cases: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _decide(db_target, cases[:2])
    monkeypatch.setattr(scanner, "CHUNK_BYTES", 7)
    with AuditStore(db_target, read_only=True) as store:
        rows: list[Any] = []
        store.replay_scan(org="default", emit=rows.append)
        assert [row.report.status for row in rows] == ["legacy", "legacy"]
        monkeypatch.setattr(scanner, "MAX_RECORD", 100)
        rows = []
        store.replay_scan(org="default", emit=rows.append)
    # Past the bound a record is hashed in the same ranges and never handed to the reader.
    assert [(row.decision, row.evidence) for row in rows] == [(i, "envelope") for i in made]
    assert all(row.report.status == "unavailable" for row in rows)
    assert all(row.report.authenticated for row in rows)


def test_the_scan_writes_nothing(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    _decide(db_target, cases[:3])
    before = (catalog(db_target), _tables(db_target))
    for scope in (("--org", "default"), ("--all-orgs", "--candidate")):
        code, _ = _scan(capsys, "--db", db_target, *scope)
        assert code == 2
    assert (catalog(db_target), _tables(db_target)) == before


def test_an_older_store_is_refused_without_a_change(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    _decide(db_target, cases[:2])
    downgrade(db_target, "engine", to=4)
    before = (catalog(db_target), _tables(db_target))
    code = main(["audit", "replay", "--db", db_target, "--org", "default"])
    captured = capsys.readouterr()
    assert code == 2
    assert json.loads(captured.out) == {"rows": 0, "counts": {}, "refused": "not_migrated"}
    assert "mendari migrate" in captured.err
    assert (catalog(db_target), _tables(db_target)) == before


def test_no_content_reaches_the_output(db_target: str, capsys: pytest.CaptureFixture[str]) -> None:
    _decide(db_target, [{"message": {"body": f"{MARKER}: please refill my inhaler."}}])
    assert MARKER in _query(db_target, "SELECT record FROM decisions")[0][0]  # it is planted
    for scope in (("--org", "default"), ("--all-orgs", "--candidate")):
        main(["audit", "replay", "--db", db_target, *scope])
        captured = capsys.readouterr()
        assert MARKER not in captured.out + captured.err
    execute(db_target, "UPDATE decisions SET record = record || ' '")  # every row: invalid
    for scope in (("--org", "default"), ("--all-orgs", "--candidate")):
        main(["audit", "replay", "--db", db_target, *scope])
        captured = capsys.readouterr()
        assert MARKER not in captured.out + captured.err
        assert "Error" not in captured.out + captured.err


def test_the_options_go_together(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    target = str(tmp_path / "audit.db")
    AuditStore(target).close()
    assert main(["audit", "replay", "--db", target]) == 1
    assert main(["audit", "replay", "--db", target, "--org", "a", "--resume", "1"]) == 1
    assert main(["audit", "replay", "--db", target, "--org", "a", "--budget", "0"]) == 1
    member = tmp_path / "member.json"
    member.write_text("{}")
    assert main(["audit", "replay", "--record", str(member), "--org", "a"]) == 1
    assert main(["audit", "replay", "--db", target, "--org", "a", "--all-orgs"]) == 1
    capsys.readouterr()
    with AuditStore(target, read_only=True) as store, pytest.raises(ValueError):
        store.replay_scan(org=None)


def test_no_socket_is_opened(tmp_path: Path, cases: list[dict[str, Any]]) -> None:
    target = str(tmp_path / "audit.db")
    made = _decide(target, cases[:2])
    program = f"""
import sys
from mendari.cli import main

def audit(event, args):
    if event.startswith('socket.'):
        raise RuntimeError('socket')
sys.addaudithook(audit)
code = main(['audit', 'replay', '--db', {target!r}, '--all-orgs', '--candidate'])
import socket
try:
    socket.socket()
except RuntimeError:
    sys.exit(code)  # the hook was in force throughout
sys.exit(9)
"""
    completed = subprocess.run(
        [sys.executable, "-c", program], cwd=ROOT, capture_output=True, text=True, check=False
    )
    lines = [json.loads(line) for line in completed.stdout.splitlines()]
    assert completed.returncode == 2, completed.stderr
    assert [row["decision"] for row in lines[:-1]] == made


# -- the engine's version, a record past the reader's limits, and the order of a chain ----------


@pytest.mark.parametrize("version", ["0.5.3", "0.6.1", "1.0.0rc2"])
def test_a_later_engine_of_the_same_formats_is_read(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str], version: str
) -> None:
    _replayable(db_target, cases[:2], engine=version)
    code, lines = _scan(capsys, "--db", db_target, "--org", "default", "--candidate")
    assert code == 0 and lines[-1]["counts"] == lines[-1]["candidates"] == {"same": 2}


def _values(value: Any) -> int:
    """How many JSON values a document holds, itself one of them."""
    held = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return 1 + sum(_values(item) for item in held)


def _nested(depth: int) -> Any:
    found: Any = 0
    for _ in range(depth):
        found = [found]
    return found


def _with(target: str, decision: str, **changed: Any) -> str:
    """Give a kept record these root keys (None of them: as it was), and its digest."""
    kept = canonical({**json.loads(_record_text(target, decision)), **changed})
    keep(target, {decision: kept})
    return kept


@pytest.mark.parametrize("limit", ["values", "depth", "size", "unicode"])
def test_a_record_at_each_limit_is_read_and_one_past_it_is_not_called_damaged(
    db_target: str,
    cases: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
) -> None:
    (decision,) = _replayable(db_target, cases[:1])
    at: dict[str, Any]
    past: dict[str, Any]
    if limit == "values":
        base = {**json.loads(_record_text(db_target, decision)), "input": {"pad": []}}
        room = 1_000_000 - _values(base)
        at, past = {"pad": [0] * room}, {"pad": [0] * (room + 1)}
    elif limit == "depth":
        at, past = {"pad": _nested(63)}, {"pad": _nested(64)}
    elif limit == "size":
        at, past = {"pad": "x"}, {"pad": "xx"}
    else:
        at, past = {"pad": chr(0xD7FF)}, {"pad": chr(0xD800)}
    kept = _with(db_target, decision, input=at)
    if limit == "size":
        for module in (scanner, replay_wire):
            monkeypatch.setattr(module, "MAX_RECORD", len(kept))
    code, lines = _scan(capsys, "--db", db_target, "--org", "default")
    assert (code, lines[0]["status"], lines[0]["evidence"]) == (0, "same", None)
    kept = _with(db_target, decision, input=past)
    code, lines = _scan(capsys, "--db", db_target, "--org", "default", "--candidate")
    assert (code, lines[0]["status"], lines[0]["evidence"]) == (2, "unavailable", "envelope")
    assert lines[0]["authenticated"] and lines[0]["candidate"] is None
    assert lines[-1]["first_tagged"] == _seq(db_target, decision)
    assert replay.document(kept.encode()).status == "invalid"  # no digest to check it against
    # The same record, changed past its digest, is a damaged one.
    execute(
        db_target,
        "UPDATE decisions SET record = replace(record, '\"pad\":', '\"pat\":')",
    )
    _, lines = _scan(capsys, "--db", db_target, "--org", "default")
    assert (lines[0]["status"], lines[0]["evidence"]) == ("invalid", "digest")


def test_a_record_past_a_limit_is_read_once(
    tmp_path: Path,
    cases: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading one to its end takes seconds, all in the scan's one snapshot."""
    target = str(tmp_path / "audit.db")
    (decision,) = _replayable(target, cases[:1])
    _with(target, decision, input={"pad": chr(0xD800)})
    whole, reader = [], replay_wire.bounds

    def counted(text: str, *, member: bool) -> bool:
        if not member:
            whole.append(len(text))
        return reader(text, member=member)

    monkeypatch.setattr(replay_wire, "bounds", counted)
    _, lines = _scan(capsys, "--db", target, "--org", "default")
    assert lines[0]["evidence"] == "envelope" and len(whole) == 1


@pytest.mark.parametrize("fault", ["cut", "noise", "member", "surrogate in the member"])
def test_a_record_past_a_limit_that_is_also_malformed_is_invalid(
    tmp_path: Path, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str], fault: str
) -> None:
    target = str(tmp_path / "audit.db")
    (decision,) = _replayable(target, cases[:1])
    record = {**json.loads(_record_text(target, decision)), "input": {"pad": _nested(64)}}
    if fault == "member":
        record["policy_replay"]["facts"] = _nested(16)
    elif fault == "surrogate in the member":
        record["policy_replay"]["engine"] = chr(0xD800)
    kept = canonical(record)
    if fault == "cut":
        kept = kept[:-1]
    elif fault == "noise":
        kept = kept[:-1] + ",?}"
    keep(target, {decision: kept})
    code, lines = _scan(capsys, "--db", target, "--org", "default")
    assert code == 2 and (lines[0]["status"], lines[0]["evidence"]) == ("invalid", None)


def test_an_untagged_record_after_a_tagged_one_is_out_of_order(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    (old,) = _decide(db_target, cases[:1], "a")
    other = _decide(db_target, cases[:1], "b")
    (new,) = _replayable(db_target, cases[1:2], "a")
    later = _decide(db_target, cases[2:3], "b")
    code, lines = _scan(capsys, "--db", db_target, "--org", "a")
    assert code == 2 and [row["status"] for row in lines[:-1]] == ["legacy", "same"]
    assert lines[-1]["first_tagged"] == _seq(db_target, new)
    # Another organization's records are compared with its own only, and it is told of no other.
    code, lines = _scan(capsys, "--db", db_target, "--org", "b")
    assert code == 2 and lines[-1]["counts"] == {"legacy": 2}
    assert lines[-1]["first_tagged"] is None
    code, lines = _scan(capsys, "--db", db_target, "--all-orgs")
    rows = {row["decision"]: row for row in lines[:-1]}
    assert code == 2 and lines[-1]["first_tagged"] == _seq(db_target, new)
    assert rows[old]["status"] == rows[other[0]]["status"] == "legacy"
    assert (rows[later[0]]["status"], rows[later[0]]["evidence"]) == ("invalid", "order")
    assert not rows[later[0]]["authenticated"] and "order" not in lines[-1]


@pytest.mark.parametrize("kind", ["values", "depth", "size", "unicode", "malformed"])
def test_an_untagged_record_after_a_tagged_one_is_out_of_order_whatever_else_it_is(
    db_target: str,
    cases: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    (old,) = _decide(db_target, cases[:1])
    (first,) = _replayable(db_target, cases[1:2])
    (late,) = _decide(db_target, cases[2:3])
    kinds: dict[str, dict[str, Any]] = {
        "values": {"input": {"pad": [0] * 1_000_001}},
        "depth": {"input": {"pad": _nested(64)}},
        "size": {"input": {"pad": "x" * 20_000}},
        "unicode": {"input": {"pad": chr(0xD800)}},
        "malformed": {"policy_replay": {}},
    }
    for decision in (old, late):
        _with(db_target, decision, **kinds[kind])
    if kind == "size":
        monkeypatch.setattr(scanner, "MAX_RECORD", 20_000)
    code, lines = _scan(capsys, "--db", db_target, "--org", "default")
    before, tagged, after, summary = lines
    # The same record before the first tagged one is in its place.
    assert (before["status"], before["evidence"], before["authenticated"]) == (
        ("invalid", None, True) if kind == "malformed" else ("unavailable", "envelope", True)
    )
    assert tagged["status"] == "same"
    assert (after["status"], after["evidence"], after["authenticated"]) == (
        ("invalid", "order", False)
    )
    assert code == 2 and summary["first_tagged"] == _seq(db_target, first)


# Root objects whose strings hold what `_Tag` looks for: quotes, escapes, brackets and the key.
_AWKWARD: tuple[dict[str, Any], ...] = (
    {"record_format": "x"},
    {"a": '5" [see', "record_format": "x"},
    {"a": '5" ]see', "record_format": "x"},
    {"a": "{[", "record_format": "x"},
    {"a": "\\", "record_format": "x"},
    {"a": "[\\", "record_format": "x"},
    {"a": '\\"', "record_format": "x"},
    {"a": '"', "b": '"""[', "record_format": "x"},
    {'"[': 0, "record_format": "x"},
    {"a": {"record_format": 1}, "record_format": "x"},
    {"a": {"record_format": 1}},
    {"a": [{"record_format": 1}]},
    {"a": '}"record_format":'},
    {"a": '"record_format":'},
    {"a": "record_format", "b": ["record_format"]},
    {"a": '"]', "b": {"record_format": "}"}},
    {'"record_format': 1},
    {"record_format\\": 1},
    {},
)
_PIECES = ('"', "\\", "[", "]", "{", "}", ":", ",", "record_format", '"record_format":', "\n", "x")


def _any_value(chance: random.Random, depth: int) -> Any:
    kind = chance.randrange(4) if depth else 0
    if kind < 2:
        return "".join(chance.choices(_PIECES, k=chance.randrange(6)))
    if kind == 2:
        return [_any_value(chance, depth - 1) for _ in range(chance.randrange(3))]
    return _any_object(chance, depth - 1)


def _any_object(chance: random.Random, depth: int) -> dict[str, Any]:
    found = {
        "".join(chance.choices(_PIECES, k=2)): _any_value(chance, depth)
        for _ in range(chance.randrange(4))
    }
    if chance.random() < 0.4:
        found["record_format"] = _any_value(chance, depth)
    return found


def _is_tagged(text: bytes, size: int) -> bool:
    tag = scanner._Tag()
    for at in range(0, len(text), size):
        tag.feed(text[at : at + size], last=at + size >= len(text))
    return tag.found


def test_a_tag_is_told_from_the_text_as_a_parser_tells_it() -> None:
    chance = random.Random(40)
    made = [_any_object(chance, 3) for _ in range(3_000)]
    assert 500 < sum("record_format" in one for one in made) < 2_500
    for one in (*_AWKWARD, *made):
        text = canonical(one).encode()
        for size in (1, 2, 7, 17, len(text)):
            assert _is_tagged(text, size) is ("record_format" in one), (text, size)


def test_text_with_odd_quotes_and_brackets_does_not_hide_a_tag(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    _decide(db_target, cases[:1])
    (first,) = _replayable(db_target, cases[1:2])
    _with(db_target, first, input={"message": {"body": '5" [see'}})
    (late,) = _decide(db_target, cases[2:3])
    _replayable(db_target, cases[3:4])
    code, lines = _scan(capsys, "--db", db_target, "--org", "default", "--accept-legacy")
    assert code == 2 and lines[-1]["counts"] == {"legacy": 1, "same": 2, "invalid": 1}
    assert lines[-1]["first_tagged"] == _seq(db_target, first)
    assert (lines[2]["decision"], lines[2]["evidence"]) == (late, "order")


@pytest.mark.parametrize("kind", ["newer", "unavailable", "envelope", "damaged", "nested"])
def test_what_counts_as_the_first_tagged_record(
    db_target: str,
    cases: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    if kind == "nested":  # a caller's input can hold the same key: the root's alone is a tag
        (first,) = _decide(db_target, cases[:1])
        _with(db_target, first, input={"record_format": replay_wire.RECORD})
    else:
        (first,) = _replayable(db_target, cases[:1])
    if kind == "newer":
        _with(db_target, first, record_format="mendari.decision-record/3")
    elif kind == "unavailable":
        omitted = json.loads(replay_capture._unavailable("bounds"))
        _with(db_target, first, policy_replay=omitted)
    elif kind == "envelope":
        _with(db_target, first, input={"pad": "x" * 5000})
        monkeypatch.setattr(scanner, "MAX_RECORD", 5000)
    elif kind == "damaged":
        execute(db_target, "UPDATE decisions SET record = replace(record, 'policy', 'pol1cy')")
    (second,) = _decide(db_target, cases[1:2])
    for size in (scanner.CHUNK_BYTES, 1, 7):  # the key is found wherever a range cuts it
        monkeypatch.setattr(scanner, "CHUNK_BYTES", size)
        _, lines = _scan(capsys, "--db", db_target, "--org", "default")
        rows = {row["decision"]: row for row in lines[:-1]}
        known = kind not in ("damaged", "nested")  # bytes no digest holds say nothing
        assert lines[-1]["first_tagged"] == (_seq(db_target, first) if known else None)
        assert rows[second]["evidence"] == ("order" if known else None)
        assert rows[first]["status"] == {
            "newer": "unsupported",
            "nested": "legacy",
            "damaged": "invalid",
        }.get(kind, "unavailable")


def test_the_legacy_prefix_is_accepted_only_by_name(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    scan = ("--db", db_target, "--org", "default")
    _decide(db_target, cases[:2])
    code, lines = _scan(capsys, *scan, "--accept-legacy")
    assert code == 2 and lines[-1]["counts"] == {"legacy": 2}  # nothing was replayed
    _replayable(db_target, cases[2:3])
    _replayable(db_target, cases[3:4], refused=True)
    code, lines = _scan(capsys, *scan)
    assert code == 2 and lines[-1]["counts"] == {"legacy": 2, "same": 1, "no_policy": 1}
    code, accepted = _scan(capsys, *scan, "--accept-legacy")
    assert code == 0 and accepted == lines  # only the exit code differs
    code, _ = _scan(capsys, *scan, "--accept-legacy", "--budget", "3")
    assert code == 2
    (late,) = _decide(db_target, cases[4:5])
    code, lines = _scan(capsys, *scan, "--accept-legacy")
    assert code == 2 and lines[-2]["evidence"] == "order" and lines[-2]["decision"] == late


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("same", 0),
        ("no_policy", 0),
        ("changed", 1),
        ("unsupported", 2),
        ("unavailable", 2),
        ("invalid", 2),
    ],
)
def test_every_other_status_keeps_its_exit_code_when_the_prefix_is_accepted(
    tmp_path: Path,
    cases: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    code: int,
) -> None:
    target = str(tmp_path / "audit.db")
    _decide(target, cases[:1])
    _replayable(target, cases[1:3])
    given = iter(["legacy", "same", status])

    def reader(data: bytes, *, candidate: bool) -> replay.Report:
        found = next(given)
        return replay.Report(found, ("outcome",) if found == "changed" else ())

    monkeypatch.setattr(replay, "recorded", reader)
    found, _ = _scan(capsys, "--db", target, "--org", "default", "--accept-legacy")
    assert found == code


def test_a_resumed_scan_needs_the_first_tagged_place_and_checks_it(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    scan = ("--db", db_target, "--org", "a", "--accept-legacy")
    _decide(db_target, cases[:2], "a")
    (foreign,) = _replayable(db_target, cases[:1], "b")
    first, second = _replayable(db_target, cases[2:4], "a")
    _, lines = _scan(capsys, *scan, "--budget", "1")
    cut = lines[-1]
    assert cut["first_tagged"] is None and cut["stopped"] == "budget"
    end = ("--end", cut["end"])
    here = (*end, "--resume", str(cut["position"]))
    # Nothing is said of the earlier rows: the order is not known, and the scan is no agreement.
    code, lines = _scan(capsys, *scan, *here)
    assert code == 2 and lines[-1]["order"] == "not_checked"
    assert lines[-1]["counts"] == {"legacy": 1, "same": 2}
    code, lines = _scan(capsys, *scan, *here, "--first-tagged", "none")
    assert code == 0 and "order" not in lines[-1]
    assert lines[-1]["first_tagged"] == _seq(db_target, first)
    # Past the first tagged record, its place is given, and it is read again before it is used.
    _, lines = _scan(capsys, *scan, *end, "--budget", "3")
    cut = lines[-1]
    assert cut["position"] == cut["first_tagged"] == _seq(db_target, first)
    later = (*end, "--resume", str(cut["position"]))
    code, lines = _scan(capsys, *scan, *later, "--first-tagged", str(cut["first_tagged"]))
    assert code == 0 and [row["decision"] for row in lines[:-1]] == [second]
    assert lines[-1]["first_tagged"] == cut["first_tagged"] and "order" not in lines[-1]
    refused = (2, [{"rows": 0, "counts": {}, "refused": "tagged"}])
    for claimed in (
        "none",  # the row it resumes after is a tagged one
        "1",  # an untagged decision
        str(cut["position"] - 1),  # another organization's, or no decision's creation
        str(_seq(db_target, foreign)),
        str(_seq(db_target, second)),  # not yet scanned
        "999999",
    ):
        assert _scan(capsys, *scan, *later, "--first-tagged", claimed) == refused, claimed
    # A place whose record no longer holds its digest proves nothing.
    execute(db_target, f"UPDATE decisions SET record = record || ' ' WHERE id = '{first}'")
    given = ("--first-tagged", str(cut["first_tagged"]))
    assert _scan(capsys, *scan, *later, *given) == refused


def test_a_resumed_scan_finds_an_untagged_record_after_the_place_it_was_given(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    (first,) = _replayable(db_target, cases[:1])
    (late,) = _decide(db_target, cases[1:2])
    place = str(_seq(db_target, first))
    _, lines = _scan(capsys, "--db", db_target, "--all-orgs", "--budget", "1")
    resumed = ("--end", lines[-1]["end"], "--resume", place, "--first-tagged", place)
    code, lines = _scan(capsys, "--db", db_target, "--all-orgs", *resumed)
    assert code == 2 and lines[0]["decision"] == late and lines[0]["evidence"] == "order"
    # A chain that does not hold up to that place cannot show what the place held.
    execute(
        db_target,
        f"UPDATE audit_events SET created_at = created_at || ' ' WHERE seq = {place}",
    )
    code, lines = _scan(capsys, "--db", db_target, "--all-orgs", *resumed)
    assert code == 2 and lines[-1]["broken_at"] == int(place)
    assert lines[-1]["order"] == "not_checked"


def test_the_order_options_go_with_a_scan(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    target = str(tmp_path / "audit.db")
    AuditStore(target).close()
    member = tmp_path / "member.json"
    member.write_text("{}")
    scan = ["audit", "replay", "--db", target, "--org", "a"]
    assert main(["audit", "replay", "--record", str(member), "--accept-legacy"]) == 1
    assert main(["audit", "replay", "--record", str(member), "--first-tagged", "1"]) == 1
    assert main([*scan, "--first-tagged", "1"]) == 1  # only a resumed scan is given one
    for wrong in ("x", "0", "-1"):
        given = ("--end", "0" * 64, "--resume", "1", f"--first-tagged={wrong}")
        assert main([*scan, *given]) == 1
    capsys.readouterr()
    with AuditStore(target, read_only=True) as store, pytest.raises(ValueError):
        store.replay_scan(org="a", first_tagged=1)


def test_the_scans_bounds_are_the_readers() -> None:
    assert (scanner.MAX_BYTES, scanner.MAX_RECORD) == (
        replay_wire.MAX_BYTES,
        replay_wire.MAX_RECORD,
    )


def test_every_version_a_release_can_be_tagged_with_is_an_engines() -> None:
    """Here, not with the reader's rules: the mutation run's copy of the tree has no scripts."""
    for version in (
        *("0.5.2", "0.6.0", "10.20.30", "1.0.0a1", "1.0.0b2", "1.0.0rc12"),
        *("0.6", "0.6.0.1", "0.6.0rc", "0.6.0c1", "0.6.0.dev1", "0.6.0+local", "0.6.0-rc1", ""),
    ):
        tagged = check_release.TAG.fullmatch("v" + version) is not None
        assert tagged is (re.fullmatch(replay_wire.ENGINE, version) is not None), version
    assert re.fullmatch(replay_wire.ENGINE, __version__) and len(__version__) <= 32
