# SPDX-License-Identifier: Apache-2.0
"""Where each marker was ever written, later cleared or not, beside where it was declared to go."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import Agent, AuditStore, load_agent
from mendari.core import clock, tenancy
from mendari.core.agent_store import AgentStore
from mendari.core.db import Insert
from mendari.core.phi import PhiPolicy
from mendari.core.written import WrittenStore
from mendari.errors import NoteError
from mendari.hub import archive
from mendari.hub.registry import RegistryStore
from tests import test_data_lifetime_grading as grading
from tests import test_data_lifetime_identity as identity
from tests import test_data_lifetime_proofs as proofs
from tests import test_data_lifetime_uploads as uploads
from tests import test_held_texts as drafts
from tests.conftest import encrypted_store, message
from tests.support import data_lifetime as lifetime
from tests.support import data_lifetime_writes as interception
from tests.support.data_lifetime_scan import inspect_store
from tests.support.data_lifetime_writes import Recorder, Sent, Start, Write
from tests.support.registry import triage_copy
from tests.test_held_texts import MODES
from tests.test_improvement_sources import ORG_A, reviewed

recorded = interception.recorded  # the fixture, for this module alone


def _as_declared(
    name: str,
    recorder: Recorder,
    phi: PhiPolicy,
    markers: Mapping[str, str],
    secrets: Mapping[str, str] | None = None,
) -> None:
    """The fields each marker ever reached are the ones its witness declares, no more, no fewer,
    and nothing stored got there unseen."""
    reached = recorder.locations(phi, markers, secrets=secrets)
    recorder.check_complete()
    declared = lifetime.read()["writes"][name]
    assert reached == {marker: set(each["written"]) for marker, each in declared.items()}


@pytest.mark.parametrize("mode", ["off", "encrypt", "hash"])
def test_a_case_and_its_notes(
    db_target: str, triage_agent: Agent, recorded: Start, mode: str
) -> None:
    """Under hash, nothing typed is ever sent, not even to be cleared at once."""
    markers = {"input": proofs.INPUT, "evidence": proofs.EVIDENCE, "review": proofs.REVIEW}
    with AuditStore(db_target, phi=MODES[mode]) as store:
        recorder = recorded(db_target)
        case = proofs._record(store, triage_agent)
        if mode == "hash":
            with pytest.raises(NoteError, match="keeps no free text"):
                store.resolve_review(
                    case, reviewer="reviewer", final_label="nurse", note=proofs.REVIEW
                )
        else:
            note = store.resolve_review(
                case, reviewer="reviewer", final_label="nurse", note=proofs.REVIEW
            )["note_ref"]["id"]
            store.erase_input(case, erased_by="operator", reason="request")
            sealed = [w for w in recorder.writes() if (w.table, w.column) == ("notes", "sealed")]
            assert [(w.operation, w.key, w.value is None) for w in sealed] == [
                ("insert", (note,), False),
                ("update", (note,), True),
            ]
        _as_declared(f"case_{mode}", recorder, store.phi, markers)


def test_held_texts_and_proposals(db_target: str, tmp_path: Path, recorded: Start) -> None:
    with encrypted_store(db_target) as store:
        recorder = recorded(db_target)
        case = drafts.held(store, drafts.writing(tmp_path))(message(drafts.LETTER))
        verdicts = {"chart_note": "release", "reply_draft": "withhold"}
        store.resolve_review(case.id, final_label="refill", reviewer="reviewer", texts=verdicts)
        store.erase_input(case.id, erased_by="operator", reason="request")
        markers = {
            "input": drafts.LETTER,
            "draft": drafts.REPLY,
            "chart": drafts.NOTE,
            "argument": drafts.ARGUMENT,
        }
        _as_declared("held_texts", recorder, store.phi, markers)


def test_an_improvement_dataset(
    db_target: str, tmp_path: Path, triage_agent: Agent, recorded: Start
) -> None:
    with encrypted_store(db_target) as store:
        recorder = recorded(db_target)
        mine = reviewed(store, tmp_path, triage_agent)
        dataset = mine.add()["id"]
        case = mine.records[0]
        mine.agents.decide_proposal(
            ORG_A, mine.digest, dataset, case["id"], by="author", accept=True
        )
        with tenancy.acting_for(ORG_A):
            store.erase_input(case["id"], erased_by="operator", reason="request")
        markers = {"input": case["input"]["message"]["body"], "dataset": dataset}
        _as_declared("improvement", recorder, store.phi, markers)


def test_an_uploaded_evaluation(db_target: str, tmp_path: Path, recorded: Start) -> None:
    with encrypted_store(db_target) as store:
        recorder = recorded(db_target)
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        uploads._evaluate(agents, tmp_path)
        markers = {
            "input": uploads.TEXT,
            "case": uploads.IDS[0],
            "subgroup": uploads.GROUP,
            "tail": uploads.TAIL,
            "name": uploads.NAME,
        }
        _as_declared("evaluation", recorder, store.phi, markers)


def test_a_grading_round(db_target: str, recorded: Start) -> None:
    with encrypted_store(db_target) as store:
        recorder = recorded(db_target)
        made, _, assigned = grading._assign(store)
        grader = next(iter(assigned))
        grading._grade(store, assigned[grader], grader)
        WrittenStore(store).close(made, by="operator", org=ORG_A)
        markers = {"draft": grading.DRAFT, "case": grading.CASE}
        _as_declared("grading", recorder, store.phi, markers)


def test_addresses(db_target: str, recorded: Start) -> None:
    invited, pending = "invited.poppy@synthetic.invalid", "pending.quince@synthetic.invalid"
    with encrypted_store(db_target) as store:
        recorder = recorded(db_target)
        store.create_organization(org=ORG_A, name="Synthetic clinic", created_by="admin")
        made = store.create_invitation(
            org=ORG_A, email=invited, roles=["viewer"], created_by="admin"
        )
        user = identity._person(store, invited)
        store.accept_invitation(made["token"], user_id=user, verified_email=invited)
        store.add_membership(org=ORG_A, roles=["viewer"], created_by="admin", email=pending)
        store.bind_pending(identity._person(store, pending), pending)
        markers = {"invited": invited, "pending": pending, "token": made["token"]}
        _as_declared("addresses", recorder, store.phi, markers)


def test_sessions(db_target: str, recorded: Start) -> None:
    with encrypted_store(db_target) as store:
        recorder = recorded(db_target)
        cookies = identity._open_sessions(store, 60)
        for kind in identity.HELD:
            store.smart_delete(kind, kind)
        _as_declared("sessions", recorder, store.phi, {**identity.HELD, **identity.CLAIMS}, cookies)


def test_a_registry_archive(db_target: str, tmp_path: Path, recorded: Start) -> None:
    root = triage_copy(tmp_path, "synthetic-publisher/router")
    member, note = "synthetic-member-rowan", "synthetic-claim-rue"
    (root / "CHANGELOG.md").write_text(member)
    agent, key = load_agent(root), Ed25519PrivateKey.generate()
    raw = archive.build(agent, key)
    version = ("synthetic-publisher", "router", agent.version)
    with RegistryStore(db_target) as registry:
        recorder = recorded(db_target)
        registry.claim(version[0], org=ORG_A, by="author")
        registry.add_key(version[0], archive.public_pem(key.public_key()).decode(), by="author")
        registry.publish(*version, raw, by="author")
        registry.decide_claim(version[0], approve=True, by="operator", note=note)
        registry.delete(*version, reason="synthetic-reason-sage", by="operator")
        markers = {"member": member, "note": note, "reason": "synthetic-reason-sage"}
        _as_declared("registry", recorder, PhiPolicy(), markers)


def _brief(store: AuditStore, *statements: tuple[str, tuple[Any, ...]]) -> None:
    """Written and gone again in one transaction: no later look at the rows can tell."""
    with store._db.session(exclusive=True) as db:
        for sql, params in statements:
            db.all(sql, params)


_MARK = "synthetic-écho-71"
_PART = b"synthetic part of " + _MARK.encode()
BRIEF: dict[str, tuple[tuple[tuple[str, tuple[Any, ...]], ...], str]] = {
    "nested path": (
        (
            (
                "INSERT INTO memberships (id, org, roles, created_by, created_at) "
                # In the statement itself: the writer pin holds what the product writes.
                f"VALUES (?, ?, '{json.dumps([{'hidden': {'text': _MARK}}])}', ?, ?)",
                ("m1", ORG_A, "author", "now"),
            ),
            ("DELETE FROM memberships WHERE id = ?", ("m1",)),
        ),
        "memberships.roles",
    ),
    "hidden child": (
        (
            (
                "INSERT INTO store_upload_parts (upload_id, n, data) VALUES (?, ?, ?)",
                ("no-such-upload", 0, _PART),
            ),
            ("DELETE FROM store_upload_parts WHERE upload_id = ?", ("no-such-upload",)),
        ),
        "incomplete upload without a parent",
    ),
}


@pytest.mark.parametrize("name", sorted(BRIEF))
def test_content_no_reader_knows_is_a_coverage_failure(
    db_target: str, recorded: Start, name: str
) -> None:
    statements, why = BRIEF[name]
    markers = {"echo": _MARK}
    with encrypted_store(db_target) as store:
        recorder = recorded(db_target)
        assert recorder.locations(store.phi, markers) == {"echo": set()}
        _brief(store, *statements)
        assert not inspect_store(db_target, store.phi, markers)  # gone before it looks
        with pytest.raises(ValueError, match=why) as problem:
            recorder.locations(store.phi, markers)
        assert _MARK not in str(problem.value)


_INSERT_PART = "INSERT INTO store_upload_parts (upload_id, n, data) VALUES (?, 0, ?)"
_DELETE_PART = "DELETE FROM store_upload_parts WHERE upload_id = ?"


@pytest.mark.parametrize(
    "how", ["updated", "sent again", "replaced by the store", "stored before", "set on conflict"]
)
def test_a_part_replaced_since_is_a_coverage_failure(
    db_target: str, tmp_path: Path, recorded: Start, how: str
) -> None:
    """Only the last bytes of a part assemble into the upload its digest names. Any others it
    was sent are a body no reader can open, so they are refused, never left out."""
    clean = json.dumps({"text": "synthetic-clear-71"}, ensure_ascii=False).encode()
    marked = json.dumps({"text": _MARK}, ensure_ascii=False).encode().ljust(len(clean))
    clean = clean.ljust(len(marked))
    markers = {"echo": _MARK}
    with encrypted_store(db_target) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        digest = hashlib.sha256(clean).hexdigest()
        made = agents.begin_upload(ORG_A, by="author", size=len(clean), sha256=digest)
        upload = str(made["upload"])
        if how == "stored before":
            agents.add_part(ORG_A, upload, 0, marked)
        recorder = recorded(db_target)
        agents.add_part(ORG_A, upload, 0, clean)
        if how != "stored before":
            agents.add_part(ORG_A, upload, 0, clean)  # the same bytes again hide nothing
            assert recorder.locations(store.phi, markers) == {"echo": set()}
        if how == "updated":
            update = "UPDATE store_upload_parts SET data = ? WHERE upload_id = ?"
            _brief(store, (update, (marked, upload)), (update, (clean, upload)))
        elif how == "sent again":
            _brief(
                store,
                (_DELETE_PART, (upload,)),
                (_INSERT_PART, (upload, marked)),
                (_DELETE_PART, (upload,)),
                (_INSERT_PART, (upload, clean)),
            )
        elif how == "replaced by the store":
            agents.add_part(ORG_A, upload, 0, marked)
            agents.add_part(ORG_A, upload, 0, clean)
        elif how == "set on conflict":
            upsert = f"{_INSERT_PART} ON CONFLICT (upload_id, n) DO UPDATE SET data = ?"
            _brief(store, (upsert, (upload, marked, clean)))
        assert not inspect_store(db_target, store.phi, markers)  # gone before it looks
        with pytest.raises(ValueError, match="upload part") as problem:
            recorder.locations(store.phi, markers)
        assert _MARK not in str(problem.value)


def test_a_brief_blob_is_found_where_it_was(db_target: str, recorded: Start) -> None:
    markers = {"echo": _MARK}
    digest = hashlib.sha256(_PART).hexdigest()
    with encrypted_store(db_target) as store:
        recorder = recorded(db_target)
        columns = [c for t, c in lifetime.catalog(db_target) if t == "store_files"]
        row = {"sha256": digest, "data": _PART, "size": len(_PART)}
        given = tuple(row.get(column, "synthetic") for column in columns)
        _brief(
            store,
            (
                f"INSERT INTO store_files ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                given,
            ),
            ("DELETE FROM store_files WHERE sha256 = ?", (digest,)),
        )
        assert not inspect_store(db_target, store.phi, markers)
        assert recorder.locations(store.phi, markers) == {"echo": {"store_files.data"}}
        assert recorder.writes()[-1] == Write("store_files", "*", "delete", (digest,), None)


def test_a_late_job_write_is_found_where_it_was(
    db_target: str, tmp_path: Path, recorded: Start
) -> None:
    """After the evaluation is done and its upload gone, a job row repeats an input for a
    moment. Its witness then has one field more than it declares."""
    with encrypted_store(db_target) as store:
        recorder = recorded(db_target)
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        _, _, job, _ = uploads._evaluate(agents, tmp_path)
        markers = {"input": uploads.TEXT}
        declared = set(lifetime.read()["writes"]["evaluation"]["input"]["written"])
        assert recorder.locations(store.phi, markers) == {"input": declared}
        with store._db.snapshot() as db:
            (row,) = db.all("SELECT lines FROM store_jobs WHERE id = ?", (job,))
        late = json.dumps({"late": uploads.TEXT}) + "\n"
        _brief(
            store,
            ("UPDATE store_jobs SET lines = ? WHERE id = ?", (late, job)),
            ("UPDATE store_jobs SET lines = ? WHERE id = ?", (row["lines"], job)),
        )
        assert "store_jobs.lines" not in inspect_store(db_target, store.phi, markers)["input"]
        assert recorder.locations(store.phi, markers) == {"input": declared | {"store_jobs.lines"}}


def test_a_write_past_the_sessions_is_missed_by_name(db_target: str, recorded: Start) -> None:
    with encrypted_store(db_target) as store:
        recorder = recorded(db_target)
        sql = f"INSERT INTO settings (name, value) VALUES ('first_admin', '{_MARK}')"
        if db_target.startswith("postgresql://"):
            import psycopg

            with psycopg.connect(db_target) as remote:
                remote.execute(sql.encode())
        else:
            with closing(sqlite3.connect(db_target)) as local, local:
                local.execute(sql)
        assert recorder.locations(store.phi, {"echo": _MARK}) == {"echo": set()}
        with pytest.raises(ValueError, match=r"unrecorded write to settings\.(name|value)"):
            recorder.check_complete()


def test_a_known_value_put_past_the_sessions_in_another_row_is_missed(
    db_target: str, recorded: Start
) -> None:
    """The value was recorded, in this column, and not for this row."""
    with encrypted_store(db_target) as store:
        recorder = recorded(db_target)
        insert = "INSERT INTO settings (name, value) VALUES (?, ?)"
        _brief(store, (insert, ("one", _MARK)), (insert, ("two", "synthetic-clear-71")))
        recorder.check_complete()
        sql = f"UPDATE settings SET value = '{_MARK}' WHERE name = 'two'"
        if db_target.startswith("postgresql://"):
            import psycopg

            with psycopg.connect(db_target) as remote:
                remote.execute(sql.encode())
        else:
            with closing(sqlite3.connect(db_target)) as local, local:
                local.execute(sql)
        with pytest.raises(ValueError, match=r"unrecorded write to settings\.value"):
            recorder.check_complete()


def test_a_write_that_names_no_row_explains_its_values_anywhere(
    db_target: str, recorded: Start
) -> None:
    with encrypted_store(db_target) as store:
        recorder = recorded(db_target)
        insert = "INSERT INTO settings (name, value) VALUES (?, ?)"
        _brief(
            store,
            (insert, ("one", "a")),
            ("UPDATE settings SET value = ? WHERE value = ?", ("b", "a")),
        )
        recorder.check_complete()


def test_a_statement_the_recorder_cannot_follow_stops_it(db_target: str, recorded: Start) -> None:
    with encrypted_store(db_target) as store:
        recorder = recorded(db_target)
        _brief(store, ("INSERT INTO settings (name, value) SELECT id, id FROM notes", ()))
        for ask in (recorder.writes, recorder.check_complete):
            with pytest.raises(ValueError, match=r"unread writes: .*selected rows"):
                ask()


def test_an_opaque_field_needs_a_reason_and_is_still_searched(
    db_target: str, recorded: Start
) -> None:
    sealed, clear = "synthetic-sealed-yarrow", "synthetic-clear-woad"
    with encrypted_store(db_target) as store:
        with pytest.raises(ValueError, match="needs a reason"):
            recorded(db_target, opaque={"smart_sessions.data": " "})
        strict = recorded(db_target)
        declared = recorded(db_target, opaque={"smart_sessions.data": "No cookie in this test"})
        until = int(clock.epoch_s()) + 60
        store.smart_put("one", "member", {"held": sealed}, until)
        store.smart_put("two", "user", {"held": clear}, until)
        markers = {"sealed": sealed, "clear": clear}
        with pytest.raises(ValueError, match="unreadable fixture envelope in smart_sessions"):
            strict.locations(store.phi, markers)
        assert declared.locations(store.phi, markers) == {
            "sealed": set(),
            "clear": {"smart_sessions.data"},
        }


_NUMBERS = {
    "rate_limits": frozenset({"tat", "expires_at"}),
    "log_leaves": frozenset({"leaf", "seq"}),
}


@pytest.mark.parametrize(
    "sql, params, expected",
    [
        ("SELECT body FROM notes WHERE id = ?", ("a",), []),
        ("CREATE TRIGGER t BEFORE INSERT ON notes BEGIN DELETE FROM notes; END", (), []),
        (
            "INSERT INTO settings (name, value) VALUES (?, 'it''s'), ('b', ?);",
            ("a", "c"),
            [
                Sent("insert", "settings", {"name": ("a",), "value": ("it's",)}, {}),
                Sent("insert", "settings", {"name": ("b",), "value": ("c",)}, {}),
            ],
        ),
        (
            "INSERT INTO settings (name, value) VALUES (?, ?) ON CONFLICT (name) "
            "DO UPDATE SET value = ? WHERE settings.value <> ? RETURNING name",
            ("a", "b", "c", "d"),
            [Sent("insert", "settings", {"name": ("a",), "value": ("b", "c")}, {})],
        ),
        (
            "INSERT INTO rate_limits (bucket, tat) VALUES (?, ?) ON CONFLICT (bucket) "
            "DO UPDATE SET tat = rate_limits.tat + 1",
            ("a", 1),
            [Sent("insert", "rate_limits", {"bucket": ("a",), "tat": (1,)}, {})],
        ),
        (
            "INSERT INTO settings (name, value) VALUES (?, ?) ON CONFLICT (name) "
            "DO UPDATE SET value = excluded.value",
            ("a", "b"),
            [Sent("insert", "settings", {"name": ("a",), "value": ("b",)}, {})],
        ),
        (
            "UPDATE rate_limits SET tat = tat + ?, expires_at = tat + 1 WHERE bucket = ?",
            (2, "a"),
            [Sent("update", "rate_limits", {"tat": (2,)}, {"bucket": "a"})],
        ),
        ("INSERT INTO log_leaves (leaf, seq) SELECT 0, MAX(seq) FROM audit_events", (), []),
        (
            "UPDATE notes SET sealed = NULL, erased_by = ? WHERE id = ? AND org <> ? AND event = ?",
            ("a", "b", "c", "d"),
            [
                Sent(
                    "update",
                    "notes",
                    {"sealed": (None,), "erased_by": ("a",)},
                    {"id": "b", "event": "d"},
                )
            ],
        ),
        (
            "DELETE FROM notes WHERE id = ? OR org = ?",
            ("a", "b"),
            [Sent("delete", "notes", {}, {})],
        ),
        ("DELETE FROM log_leaves", (), [Sent("delete", "log_leaves", {}, {})]),
    ],
)
def test_the_statements_the_stores_run_are_read_whole(
    sql: str, params: tuple[Any, ...], expected: list[Sent]
) -> None:
    assert (
        interception.statement(sql, params, lambda table: _NUMBERS.get(table, frozenset()))
        == expected
    )


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE notes SET sealed = (SELECT value FROM settings WHERE name = ?)",
        "UPDATE notes SET sealed = (SELECT value FROM settings WHERE name = 'first_admin')",
        "UPDATE notes SET sealed = event || ?",
        "UPDATE notes SET sealed = \"event\" || 'x'",
        "UPDATE notes SET sealed = ? || ?",  # a text in two halves is in neither
        "UPDATE notes SET sealed = ? FROM settings WHERE name = ?",
        "INSERT INTO notes (id, sealed) VALUES (?, (SELECT value FROM settings WHERE name = ?))",
        "INSERT INTO notes (id, sealed) VALUES (?, ?) ON CONFLICT (id) "
        "DO UPDATE SET sealed = excluded.id",
        "INSERT INTO notes (id, sealed) VALUES (?, ?) ON CONFLICT (id) "
        "DO UPDATE SET sealed = notes.event || excluded.sealed",
        "INSERT OR REPLACE INTO notes (id) VALUES (?)",
        'UPDATE "notes" SET sealed = ?',
        "INSERT INTO notes SELECT * FROM notes",
        "INSERT INTO notes (id, sealed) SELECT id, sealed FROM notes",
        "WITH moved AS (SELECT 1) UPDATE notes SET sealed = 'x'",
        "UPDATE notes SET sealed = event",
        "REPLACE INTO notes (id) VALUES ('a')",
    ],
)
def test_a_write_it_cannot_read_is_never_taken_for_a_read(sql: str) -> None:
    with pytest.raises(interception.Unread):
        interception.statement(sql, ("a", "b", "c"), lambda _: frozenset())


def test_a_listed_conflict_is_read_as_a_statement_is() -> None:
    def listed(then: str) -> list[Sent]:
        return interception.listed(
            Insert("settings", ("name", "value"), (("a", "b"),), then), lambda _: frozenset()
        )

    conflict = "ON CONFLICT (name) DO UPDATE SET value = "
    assert listed(f"{conflict}'c'") == [
        Sent("insert", "settings", {"name": ("a",), "value": ("b", "c")}, {})
    ]
    for computed in ("excluded.name", "(SELECT MAX(id) FROM notes)", "settings.value || 'c'"):
        with pytest.raises(interception.Unread):
            listed(conflict + computed)


@pytest.mark.parametrize("change", ["undeclared", "unknown", "repeated", "no marker"])
def test_a_witness_cannot_declare_a_copy_the_inventory_does_not(change: str) -> None:
    data = lifetime.read()
    seen = data["writes"]["evaluation"]["input"]
    if change == "undeclared":
        seen["written"].append("notes.sealed")
    elif change == "unknown":
        seen["written"].append("notes.forgotten")
    elif change == "repeated":
        seen["written"].append(seen["written"][0])
    else:
        data["writes"]["evaluation"] = {}
    with pytest.raises(ValueError, match=r"copy|field|marker"):
        lifetime.checked(data)


def test_every_declared_witness_is_made_above() -> None:
    """A declaration no test compares would say something nobody checked."""
    declared = lifetime.read()["writes"]
    assert {name: len(markers) for name, markers in declared.items()} == {
        "case_off": 3,
        "case_encrypt": 3,
        "case_hash": 3,
        "held_texts": 4,
        "improvement": 2,
        "evaluation": 5,
        "grading": 2,
        "addresses": 3,
        "sessions": 7,
        "registry": 3,
    }
    marks = [mark for markers in declared.values() for mark in markers.values()]
    assert sum(not mark["written"] for mark in marks) == 7  # never sent at all
    assert len({field for mark in marks for field in mark["written"]}) == 26
