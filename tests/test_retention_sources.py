# SPDX-License-Identifier: Apache-2.0
"""Retention's three sweeps of text with no deadline of its own (docs/engineering-standard.md,
statement 11): a note written about a decision whose input is gone, an improvement dataset that
holds such an input, and the address of an invitation that ended 30 days ago.

Each is bounded, erases a thing once whoever runs beside it, keeps nothing or all of a page at a
cut, passes over a row another transaction holds, and leaves what is not its own: the chain, the
row's other fields, another organization's, and whatever it cannot judge."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from mendari import Agent, AuditStore, Decision
from mendari.cli import main
from mendari.core import _improvement, agent_store, clock, failpoints, tenancy
from mendari.core.accounts import INVITE_ADDRESS_DAYS
from mendari.core.agent_store import ERASED, AgentStore, StoreError
from mendari.core.audit import _retention
from mendari.core.phi import PhiPolicy, key_id
from mendari.errors import InvitationRefused
from mendari.evals.corrections import jsonl
from mendari.server.app import create_app
from mendari.server.scheduled_routes import _named
from tests.conftest import INPUT_HASH_KEY, PHI_KEY, encrypt_mode, encrypted_store, message
from tests.support import data_lifetime as lifetime
from tests.support.data_lifetime_scan import inspect_store
from tests.test_hosted_data import CRON, sign_in_env
from tests.test_improvement_sources import ORG_A, ORG_B, Cases, refused, reviewed

ROOT = Path(__file__).resolve().parents[1]
ACTIONS_MINI = ROOT / "tests/fixtures/mini-agents/actions-mini"
START = datetime(2026, 7, 10, 12, tzinfo=UTC)
NEXT_KEY = bytes(range(32))
ADMIN = "synthetic-admin-teasel"
ECHO = "synthetic words yarrow"
ADDRESS = "ended.yarrow@synthetic.invalid"
SWEEPS = ("later_notes", "erased_datasets", "invitation_addresses")


def _rows(store: AuditStore, sql: str, *params: Any) -> list[dict[str, Any]]:
    with store._db.snapshot() as db:
        return db.all(sql, params)


def _set(store: AuditStore, sql: str, *params: Any) -> None:
    with store._db.session(exclusive=False) as db:
        db.all(sql, params)


def _sweep(store: AuditStore, name: str) -> int:
    return {
        "later_notes": lambda: store.erase_later_notes(30),
        "erased_datasets": AgentStore(store).erase_datasets,
        "invitation_addresses": store.erase_invitation_addresses,
    }[name]()


def _at(when: datetime) -> Any:
    return clock.override(utc=lambda: when, monotonic=time.monotonic)


def _invited(store: AuditStore, address: str = ADDRESS, **kw: Any) -> dict[str, Any]:
    return store.create_invitation(
        org=ORG_A, email=address, roles=["viewer"], created_by=ADMIN, **kw
    )


@dataclass
class Due:
    """A store where each sweep has one thing to erase, and another organization's to leave."""

    store: AuditStore
    mine: Cases
    other: Cases
    dataset: str
    control: str
    note: str

    def kept(self) -> dict[str, Any]:
        return {
            table: _rows(self.store, f"SELECT * FROM {table} ORDER BY id")
            for table in ("notes", "store_datasets", "invitations")
        }


def _due(store: AuditStore, tmp_path: Path, agent: Agent) -> Due:
    mine, other = (reviewed(store, tmp_path, agent, org) for org in (ORG_A, ORG_B))
    dataset, control = mine.add()["id"], other.add()["id"]
    gone = mine.records[0]["id"]
    store.create_organization(org=ORG_A, name="Synthetic clinic", created_by=ADMIN)
    invitation = _invited(store)
    assert store.revoke_invitation(invitation["id"], org=ORG_A, revoked_by=ADMIN)
    _set(
        store,
        "UPDATE invitations SET revoked_at = '2020-01-01T00:00:00.000+00:00'",
    )
    with tenancy.acting_for(ORG_A):
        store.erase_input(gone, erased_by="operator", reason="request")
        store.record_feedback(gone, rating="down", reporter="reporter", note=ECHO)
    (note,) = _rows(
        store, "SELECT id FROM notes WHERE decision_id = ? AND sealed IS NOT NULL", gone
    )
    return Due(store, mine, other, dataset, control, note["id"])


@pytest.fixture
def due(db_target: str, tmp_path: Path, triage_agent: Agent) -> Any:
    with encrypted_store(db_target) as store:
        yield _due(store, tmp_path, triage_agent)


def _marks(due: Due) -> dict[str, str]:
    return {
        "note": ECHO,
        "case": due.mine.records[0]["input"]["message"]["body"],
        "address": ADDRESS,
        "other": due.other.records[0]["input"]["message"]["body"],
    }


WHERE = {"later_notes": "note", "erased_datasets": "case", "invitation_addresses": "address"}


@pytest.mark.parametrize("name", SWEEPS)
def test_each_sweep_erases_its_own_once_and_leaves_the_rest(
    db_target: str, due: Due, name: str
) -> None:
    store, marks = due.store, _marks(due)
    before, found = due.kept(), inspect_store(db_target, due.store.phi, marks)
    assert found["note"] == ["notes.sealed"]
    assert found["case"] == ["store_datasets.data"]
    assert found["address"] == ["invitations.email"]
    chained = _rows(store, "SELECT * FROM audit_events ORDER BY seq")
    assert _sweep(store, name) == 1
    assert inspect_store(db_target, store.phi, marks) == {
        mark: places for mark, places in found.items() if mark != WHERE[name]
    }
    after = due.kept()
    changed = {
        (table, column)
        for table in before
        for old, new in zip(before[table], after[table], strict=True)
        for column in old
        if old[column] != new[column]
    }
    assert (
        changed
        == {
            "later_notes": {("notes", column) for column in ("sealed", "erased_at", "erased_by")},
            "erased_datasets": {
                ("store_datasets", column) for column in ("data", "sealed", "size", "state")
            },
            "invitation_addresses": {("invitations", "email")},
        }[name]
    )
    events = _rows(store, "SELECT * FROM audit_events ORDER BY seq")
    assert events[: len(chained)] == chained  # nothing chained before was touched
    said = [(event["event"], json.loads(event["payload"])) for event in events[len(chained) :]]
    expected = {
        "note_id": due.note,
        "reason": "retention",
        "retention_days": 30,
        "org": ORG_A,
    }
    assert said == ([("note.erased", expected)] if name == "later_notes" else [])
    assert _sweep(store, name) == 0 and due.kept() == after
    assert store.verify(notes=True)["ok"]


@pytest.mark.parametrize("name", SWEEPS)
@pytest.mark.parametrize("point", ["db.commit.before", "db.commit.after"])
def test_a_cut_at_the_commit_keeps_all_or_nothing_and_the_next_run_finishes(
    db_target: str, due: Due, name: str, point: str
) -> None:
    before = due.kept()
    writing: list[str] = []

    def statement(_: str, context: Mapping[str, Any]) -> None:
        if not str(context["sql"]).lstrip().upper().startswith("SELECT"):
            writing.append(str(context["sql"]))

    def cut(at: str, _: Mapping[str, Any]) -> None:
        if writing:
            raise failpoints.Crash(at)

    with (
        failpoints.install({"db.statement.before": statement, point: cut}),
        pytest.raises(failpoints.Crash),
    ):
        _sweep(due.store, name)
    assert writing
    kept = point == "db.commit.after"
    assert (due.kept() != before) is kept
    assert _sweep(due.store, name) == (0 if kept else 1)
    assert WHERE[name] not in inspect_store(db_target, due.store.phi, _marks(due))
    count = _rows(
        due.store, "SELECT payload FROM audit_events WHERE event = 'note.erased' ORDER BY seq"
    )
    assert sum(due.note in row["payload"] for row in count) == (name == "later_notes")
    assert due.store.verify(notes=True)["ok"]


PROCESS = """
import sys
from contextlib import contextmanager

sys.path.insert(0, sys.argv[1])
from mendari import AuditStore
from mendari.core.agent_store import AgentStore
from mendari.core.phi import PhiPolicy, key_id

_, _, url, name, key, hashed = sys.argv
phi = PhiPolicy(mode="encrypt", key=bytes.fromhex(key), hash_key=bytes.fromhex(hashed))
with AuditStore(url, phi=phi) as store:
    backend = store._db
    waited = []

    def together(opened, writes):
        def opening(*args, **kw):
            if writes(kw) and not waited:
                waited.append(1)
                print("ready", flush=True)
                sys.stdin.readline()
            return opened(*args, **kw)
        return opening

    backend.unchained = together(backend.unchained, lambda kw: True)
    backend.session = together(backend.session, lambda kw: kw.get("exclusive"))
    sweep = {
        "later_notes": lambda: store.erase_later_notes(30),
        "erased_datasets": AgentStore(store).erase_datasets,
        "invitation_addresses": store.erase_invitation_addresses,
    }[name]
    print(sweep(), flush=True)
"""


@pytest.mark.parametrize("name", SWEEPS)
def test_two_processes_at_once_erase_each_thing_once(db_target: str, due: Due, name: str) -> None:
    """Both found the same thing to erase before either wrote."""
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", PROCESS, str(ROOT / "src"), db_target, name,
             PHI_KEY.hex(), INPUT_HASH_KEY.hex()],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        for _ in range(2)
    ]  # fmt: skip
    for process in processes:
        assert process.stdout is not None and process.stdout.readline().strip() == "ready"
    for process in processes:
        assert process.stdin is not None
        process.stdin.write("go\n")
        process.stdin.flush()
    counts = [int(process.communicate()[0]) for process in processes]
    assert sorted(counts) == [0, 1] and all(process.returncode == 0 for process in processes)
    assert WHERE[name] not in inspect_store(db_target, due.store.phi, _marks(due))
    erased = _rows(due.store, "SELECT payload FROM audit_events WHERE event = 'note.erased'")
    assert sum(due.note in row["payload"] for row in erased) == (name == "later_notes")
    assert due.store.verify(notes=True)["ok"]


@pytest.mark.parametrize(
    "name, table",
    [
        ("later_notes", "notes"),
        ("erased_datasets", "store_datasets"),
        ("invitation_addresses", "invitations"),
    ],
)
def test_a_held_row_is_passed_over_until_it_is_free(
    db_target: str, due: Due, name: str, table: str
) -> None:
    if not db_target.startswith("postgres"):
        pytest.skip("Postgres row locks")
    before = due.kept()
    with psycopg.connect(db_target) as owner:
        owner.execute(f"SELECT id FROM {table} FOR UPDATE")
        assert _sweep(due.store, name) == 0
        assert due.kept() == before
    assert _sweep(due.store, name) == 1


# -- later notes ---------------------------------------------------------------------------------


def test_a_note_goes_with_its_source_at_the_next_run_however_the_source_went(
    db_target: str, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page of one: every page is read, and a kept note between two that go is left."""
    monkeypatch.setattr(_retention, "PURGE_BATCH", 1)
    with encrypted_store(db_target) as store:
        decide = Decision(triage_agent, store=store)
        with _at(START):
            purged, live = (decide(message(f"hello {n}")) for n in range(2))
        with _at(START + timedelta(days=2)):
            asked = decide(message("hello 2"))
            for n, case in enumerate((purged, live, asked)):
                store.record_feedback(case.id, rating="up", reporter="r", note=f"{ECHO} {n}")
            assert store.erase_later_notes(30) == 0  # every source is still there
            store.erase_input(asked.id, erased_by="operator", reason="request")
            store.record_feedback(asked.id, rating="down", reporter="r", note=f"{ECHO} again")
            _set(
                store,
                "UPDATE decision_inputs SET created_at = ? WHERE decision_id = ?",
                (START + timedelta(days=2)).isoformat(timespec="milliseconds"),
                live.id,
            )
            summary = store.purge(1, source="command")
            assert (summary["inputs"], summary["notes"]) == (1, 0)
            assert store.erase_later_notes(30) == 2
        kept = _rows(store, "SELECT decision_id FROM notes WHERE sealed IS NOT NULL")
        assert kept == [{"decision_id": live.id}]
        assert inspect_store(db_target, store.phi, {"echo": ECHO}) == {"echo": ["notes.sealed"]}
        assert store.verify(notes=True)["ok"]


def _drill(_: str) -> str:
    """An automation hold: the decision waits for a person, with its recommendation."""
    return "a drill"


@pytest.mark.parametrize("gone", ["erased", "purged"])
def test_a_waiting_action_keeps_what_its_reviewer_must_read_until_the_review(
    db_target: str, gone: str
) -> None:
    """An action asked for after its decision can be released by name: what it does stays
    readable while it waits, whatever became of the input, and goes once it was judged."""
    with encrypted_store(db_target) as store:
        decide = Decision.from_path(ACTIONS_MINI, store=store, hold_source=_drill)
        with _at(START):
            case = decide(message("hello"))
            assert case.outcome == "HUMAN_REVIEW"
        with _at(START + timedelta(days=2)):
            asked = decide.authorize_action(case.id, "file_note", {"note": ECHO})
            assert asked["disposition"] == "held"
            store.record_feedback(case.id, rating="up", reporter="r", note="another text")
            if gone == "erased":
                store.erase_input(case.id, erased_by="operator", reason="request")
                # The request took every note there was. Asked again, with other words.
                asked = decide.authorize_action(case.id, "file_note", {"note": f"{ECHO} again"})
            assert store.purge(1, source="schedule")["inputs"] == int(gone == "purged")
            assert store.erase_later_notes(1) == int(gone == "purged")  # the rating's alone
            found = store.get(case.id, reader="reviewer")
            assert found
            (waiting,) = (a for a in found["actions"] if a["id"] == asked["id"])
            assert waiting["disposition"] == "held" and waiting["arguments_status"] == "open"
            assert ECHO in waiting["arguments"]["note"]
            store.resolve_review(
                case.id,
                final_label=str(case.recommendation),
                reviewer="r",
                release_actions=[asked["id"]],
            )
            assert store.erase_later_notes(1) == 1
        assert not inspect_store(db_target, store.phi, {"echo": ECHO})
        assert store.verify(notes=True)["ok"]


def test_a_waiting_action_s_arguments_still_go_at_their_own_age(db_target: str) -> None:
    with encrypted_store(db_target) as store:
        decide = Decision.from_path(ACTIONS_MINI, store=store, hold_source=_drill)
        with _at(START):
            case = decide(message("hello"))
        with _at(START + timedelta(days=2)):
            decide.authorize_action(case.id, "file_note", {"note": ECHO})
        with _at(START + timedelta(days=3)):
            store.purge(1, source="schedule")
            assert store.erase_later_notes(1) == 0
            assert inspect_store(db_target, store.phi, {"echo": ECHO})
        with _at(START + timedelta(days=3, milliseconds=1)):
            assert store.purge(1, source="schedule")["notes"] == 1
        assert not inspect_store(db_target, store.phi, {"echo": ECHO})


@pytest.mark.parametrize("storage", ["full", "hash"])
def test_a_note_with_no_erased_source_keeps_its_own_deadline(
    db_target: str, triage_agent: Agent, storage: Literal["full", "hash"]
) -> None:
    """The record holds its input itself (`off`), or never kept it (`hash`): nothing was erased,
    so nothing follows, and the note waits for its age."""
    phi = PhiPolicy()
    if storage == "hash":
        phi = PhiPolicy(mode="encrypt", key=PHI_KEY, hash_key=INPUT_HASH_KEY)
    with AuditStore(db_target, phi=phi) as store:
        case = Decision(triage_agent)(message("hello"))
        store.record(case, message("hello"), store_input=storage)
        assert not _rows(store, "SELECT decision_id FROM decision_inputs")
        store.record_feedback(case.id, rating="up", reporter="r", note=ECHO)
        assert store.purge(1, source="command")["notes"] == 0
        assert store.erase_later_notes(30) == 0
        assert inspect_store(db_target, store.phi, {"echo": ECHO}) == {"echo": ["notes.sealed"]}
        assert store.purge(0, source="command")["notes"] == 1


# -- improvement datasets ------------------------------------------------------------------------


def test_an_erased_dataset_serves_nothing_and_frees_its_bytes(db_target: str, due: Due) -> None:
    agents, store = due.mine.agents, due.store
    shown = agents.dataset(ORG_A, due.dataset)
    with refused():  # refused from the moment its source went, before anything swept it
        agents.dataset_records(ORG_A, due.dataset)
    assert agents.erase_datasets() == 1
    for read in (agents.dataset_records, agents.dataset_bytes):
        with refused():
            read(ORG_A, due.dataset)
    with refused():
        agents.decide_proposal(
            ORG_A, due.mine.digest, due.dataset, due.mine.records[1]["id"], by="author", accept=True
        )
    assert agents.dataset(ORG_A, due.dataset) == {**shown, "state": ERASED, "sealed": False}
    assert [row["state"] for row in agents.datasets(ORG_A)] == [ERASED]
    assert agents.dataset_records(ORG_B, due.control) == due.other.records
    (row,) = _rows(store, "SELECT size FROM store_datasets WHERE id = ?", due.dataset)
    assert row == {"size": 0}
    # A rotation re-seals the other dataset alone, and finds nothing here to open.
    policy = PhiPolicy("encrypt", NEXT_KEY, INPUT_HASH_KEY, read_keys=(PHI_KEY,))
    with AuditStore(db_target, phi=policy) as rotating:
        rotated = rotating.rotate_phi(to=key_id(NEXT_KEY))
        assert rotated["datasets"] == 1 and not rotated["unopenable"]
        assert rotating.verify(notes=True)["ok"]


def test_the_purge_by_age_takes_the_copy_of_what_it_purged(db_target: str, due: Due) -> None:
    """The daily run's own way: no request erased the other organization's input, its age did."""
    assert due.mine.agents.erase_datasets() == 1
    due.store.purge(0, source="schedule")
    assert not _rows(
        due.store,
        "SELECT seq FROM audit_events WHERE decision_id = ? AND event = 'input.erased'",
        due.other.records[0]["id"],
    )
    assert inspect_store(db_target, due.store.phi, {"other": _marks(due)["other"]}) == {
        "other": ["store_datasets.data"]
    }
    assert due.mine.agents.erase_datasets() == 1
    assert not inspect_store(db_target, due.store.phi, {"other": _marks(due)["other"]})


@pytest.mark.parametrize("event", ["input.erased", "input.purged"])
@pytest.mark.parametrize("place", [0, 255, 256, 599])
def test_a_source_is_found_wherever_it_is_among_a_dataset_s_cases(
    due: Due, event: str, place: int
) -> None:
    """More cases than one read takes (256): the first, the edges of a read, and the last."""
    source = due.other.records[0]["id"]
    if event == "input.erased":
        with tenancy.acting_for(ORG_B):
            due.store.erase_input(source, erased_by="operator", reason="request")
    else:
        due.store.purge(0, source="schedule")
    ids = [f"synthetic-case-{n}" for n in range(600)]
    with due.store._db.snapshot() as db:
        assert not _improvement.source_gone(db, ids)
        ids[place] = source
        assert _improvement.source_gone(db, ids)


def test_the_cases_whose_sources_stay_make_a_dataset_of_their_own(due: Due) -> None:
    assert due.mine.agents.erase_datasets() == 1
    made = due.mine.add(jsonl(due.mine.records[1:]))
    assert due.mine.agents.erase_datasets() == 0
    assert due.mine.agents.dataset_records(ORG_A, made["id"]) == due.mine.records[1:]


def test_an_uploaded_dataset_is_never_touched(due: Due) -> None:
    """Its cases name no source here, even one whose id is a decision's whose input went."""
    case = {key: due.mine.records[0][key] for key in ("id", "input", "labels")}
    made = due.mine.add((json.dumps(case) + "\n").encode(), kind="upload")
    assert due.mine.agents.erase_datasets() == 1
    assert due.mine.agents.dataset(ORG_A, made["id"])["state"] == "ready"
    assert due.mine.agents.dataset_bytes(ORG_A, made["id"])[0]


def test_a_dataset_past_the_bound_of_a_read_is_said_and_not_taken_for_an_erased_one(
    due: Due,
) -> None:
    _set(due.store, "UPDATE store_datasets SET name = ? WHERE id = ?", "n" * 20_000, due.dataset)
    (before,) = _rows(due.store, "SELECT * FROM store_datasets WHERE id = ?", due.dataset)
    for _ in range(2):
        with pytest.raises(StoreError, match=r"1 improvement dataset.*\(0 erased\)"):
            due.mine.agents.erase_datasets()
    assert _rows(due.store, "SELECT * FROM store_datasets WHERE id = ?", due.dataset) == [before]


@pytest.mark.parametrize("damage", ["seal", "other bytes"])
def test_a_dataset_that_cannot_be_read_is_kept_said_and_stops_nothing(
    due: Due, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    monkeypatch.setattr(agent_store, "STALE_BATCH", 1)
    value = "not a seal"
    if damage == "other bytes":
        value = due.store.phi.seal("dataset", '{"id":"x","input":{}}\n', due.control)
    _set(due.store, "UPDATE store_datasets SET data = ? WHERE id = ?", value, due.control)
    for erased in (1, 0):  # it fails every run until somebody looks, and erases all the same
        with pytest.raises(StoreError, match=rf"1 improvement dataset.*\({erased} erased\)"):
            due.mine.agents.erase_datasets()
    rows = _rows(due.store, "SELECT id, data, state FROM store_datasets")
    assert {row["id"]: (row["data"], row["state"]) for row in rows} == {
        due.dataset: ("", ERASED),
        due.control: (value, "ready"),
    }


# -- invitations ---------------------------------------------------------------------------------


@pytest.fixture
def people(db_target: str) -> Any:
    with encrypted_store(db_target) as store, _at(START):
        store.create_organization(org=ORG_A, name="Synthetic clinic", created_by=ADMIN)
    with encrypted_store(db_target) as store:
        yield store


def _emails(store: AuditStore) -> dict[str, str]:
    return {row["id"]: row["email"] for row in _rows(store, "SELECT id, email FROM invitations")}


@pytest.mark.parametrize("ended", ["accepted", "revoked", "expired", "refused"])
def test_an_address_goes_the_millisecond_after_thirty_days_of_its_end(
    people: AuditStore, db_target: str, ended: str
) -> None:
    """One refused to somebody else stays open, so it ends when it expires."""
    assert INVITE_ADDRESS_DAYS == 30
    end = START + timedelta(days=1 if ended in ("accepted", "revoked") else 7)
    with _at(START):
        made = _invited(people, days=7)
    with _at(START + timedelta(days=1)):
        user = people.record_user(
            issuer="https://issuer.invalid", subject="s", email="other@synthetic.invalid", name=None
        )["id"]
        if ended == "accepted":
            people.accept_invitation(made["token"], user_id=user, verified_email=ADDRESS)
        elif ended == "revoked":
            assert people.revoke_invitation(made["id"], org=ORG_A, revoked_by=ADMIN)
        elif ended == "refused":
            with pytest.raises(InvitationRefused):
                people.accept_invitation(
                    made["token"], user_id=user, verified_email="other@synthetic.invalid"
                )
    (before,) = _rows(people, "SELECT * FROM invitations")
    with _at(end + timedelta(days=30)):
        assert people.erase_invitation_addresses() == 0
        assert _rows(people, "SELECT * FROM invitations") == [before]
    with _at(end + timedelta(days=30, milliseconds=1)):
        assert people.erase_invitation_addresses() == 1
        assert _rows(people, "SELECT * FROM invitations") == [{**before, "email": ""}]
        assert people.erase_invitation_addresses() == 0
        (shown,) = people.invitations(ORG_A)
        assert shown["email"] == ""
        assert shown["status"] == ("expired" if ended == "refused" else ended)
        with pytest.raises(InvitationRefused):
            people.accept_invitation(made["token"], user_id=user, verified_email=ADDRESS)
        # An expired one can still be revoked: it writes no address back.
        assert people.revoke_invitation(made["id"], org=ORG_A, revoked_by=ADMIN) is (
            ended in ("expired", "refused")
        )
    assert not inspect_store(db_target, people.phi, {"address": ADDRESS})
    assert people.verify(notes=True)["ok"]


def test_revoking_after_expiry_does_not_start_the_days_again(people: AuditStore) -> None:
    with _at(START):
        made = _invited(people, days=1)
    with _at(START + timedelta(days=25)):
        assert people.revoke_invitation(made["id"], org=ORG_A, revoked_by=ADMIN)
    with _at(START + timedelta(days=31, milliseconds=1)):
        assert people.erase_invitation_addresses() == 1


@pytest.mark.parametrize("malformed", ["not a time", "", "2026-01-01T00:00:00"])
def test_an_open_invitation_and_a_time_that_cannot_be_read_are_kept(
    people: AuditStore, monkeypatch: pytest.MonkeyPatch, malformed: str
) -> None:
    """A page of one: the ended ones on either side of each are erased all the same."""
    monkeypatch.setattr(_retention, "SESSION_PURGE_BATCH", 1)
    with _at(START):
        made = sorted(
            _invited(people, f"n{n}@synthetic.invalid", days=1 if n % 2 else 30)["id"]
            for n in range(6)
        )
    broken = made[2]
    _set(people, "UPDATE invitations SET expires_at = ? WHERE id = ?", malformed, broken)
    before = _emails(people)
    ends = {
        row["id"]: row["expires_at"]
        for row in _rows(people, "SELECT id, expires_at FROM invitations")
    }
    now = START + timedelta(days=32)
    due = {i for i in made if i != broken and ends[i] < (START + timedelta(days=2)).isoformat()}
    with _at(now):
        assert people.erase_invitation_addresses() == len(due) > 0
    assert _emails(people) == {i: "" if i in due else before[i] for i in made}


# -- the rules -------------------------------------------------------------------------------------


def test_the_plan_gives_every_text_field_nothing_aged_out_of_one_rule() -> None:
    """The 37 fields: those with retained observations alone, and the two a sweep now reaches."""
    plan = (ROOT / "notes/plans/e7-data-lifetime.md").read_text(encoding="utf-8")
    table = plan.split("### The retention rules")[1].split("Outside the 37")[0]
    found = re.findall(r"^\| `(\w+\.\w+)` \| (\(a\)|\(b\)|\(c\)|doubtful) \| \S", table, re.M)
    rules = dict(found)
    assert len(found) == len(rules) == 37
    swept = {"invitations.email": "(a)", "store_datasets.data": "(b)"}
    assert {name: rule for name, rule in rules.items() if rule in ("(a)", "(b)")} == swept
    data = lifetime.read()
    evidence = lifetime.checked(data)
    alone = {
        name
        for name in data["text"]["holds"]
        if {seen.status for seen in evidence[_key(name)].evidence} == {"retained"}
    }
    assert rules.keys() == alone | swept.keys()


def _key(name: str) -> lifetime.Key:
    table, _, column = name.partition(".")
    return table, column


def test_nothing_deletes_the_record() -> None:
    """Audit history and signed reports are kept six years at least: no statement of the package
    deletes from a table that holds them. A table a statement works out is the limiter's, the
    logs' own or a migration's, not one of these."""
    deletes = re.compile(r"""(?:DELETE FROM |\bDelete\(\s*")(\w+)""")
    source = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "src/mendari").rglob("*.py"))
    deleted = set(deletes.findall(source))
    assert {"decision_inputs", "hub_archives"} <= deleted  # the search finds what is there
    plan = (ROOT / "notes/plans/e7-data-lifetime.md").read_text(encoding="utf-8")
    record = set(re.findall(r"^\| `(\w+)\.\w+` \| \(c\)", plan, re.M))
    record |= {"decisions", "notes", "audit_checkpoints", "checkpoint_statements"}
    assert len(record) > 20 and not deleted & record


# -- the two ways retention runs -------------------------------------------------------------------


@contextmanager
def _route(db_target: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    encrypt_mode(monkeypatch)
    sign_in_env(monkeypatch)
    monkeypatch.setenv("CRON_SECRET", CRON)
    with TestClient(create_app(db_path=db_target), base_url="https://mendari.test") as client:
        yield lambda: client.get(
            "/api/internal/retention", headers={"authorization": f"Bearer {CRON}"}
        )


def test_the_schedule_and_the_command_count_what_each_sweep_erased(
    db_target: str, due: Due, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = {name: mark for name, mark in _marks(due).items() if name != "other"}
    with _route(db_target, monkeypatch) as call:
        ran: httpx.Response = call()
        assert ran.status_code == 200
        assert {name: ran.json().get(name) for name in SWEEPS} == dict.fromkeys(SWEEPS, 1)
        again = call().json()
    assert not set(SWEEPS) & set(again)  # nothing left, nothing said
    assert not inspect_store(db_target, due.store.phi, marks)
    run, summary = due.store.runs()["retention"], due.store.last_purge()
    assert run["outcome"] == "ok" and summary and not set(SWEEPS) & set(summary)
    # The command, on what comes after.
    gone = due.mine.records[0]["id"]
    with tenancy.acting_for(ORG_A):
        due.store.record_feedback(gone, rating="down", reporter="other", note=ECHO)
    capsys.readouterr()
    assert main(["phi", "purge", "--db", db_target]) == 0
    said = capsys.readouterr().out
    assert "1 note(s) erased, written about a decision whose input is gone" in said
    assert "improvement dataset(s)" not in said and "invitation address(es)" not in said
    assert not inspect_store(db_target, due.store.phi, marks)
    assert due.store.verify(notes=True)["ok"]


@pytest.mark.parametrize("way", ["route", "set", "days"])
def test_a_later_note_s_event_says_the_period_the_run_was_given(
    db_target: str, due: Due, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """It is chained for good: the configured period, or the one the command names."""
    monkeypatch.setenv("MENDARI_RETENTION_DAYS", "47")
    if way == "route":
        with _route(db_target, monkeypatch) as call:
            assert call().json()["later_notes"] == 1
    else:
        encrypt_mode(monkeypatch)
        named = ["--days", "53"] if way == "days" else []
        assert main(["phi", "purge", "--db", db_target, *named]) == 0
    said = [
        json.loads(row["payload"])
        for row in _rows(
            due.store, "SELECT payload FROM audit_events WHERE event = 'note.erased' ORDER BY seq"
        )
    ]
    (mine,) = (payload for payload in said if payload["note_id"] == due.note)
    assert mine["retention_days"] == (53 if way == "days" else 47)
    assert due.store.verify(notes=True)["ok"]


def test_a_dataset_that_cannot_be_read_makes_the_run_partial(
    db_target: str, due: Due, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set(due.store, "UPDATE store_datasets SET data = 'x' WHERE id = ?", due.control)
    with _route(db_target, monkeypatch) as call:
        ran = call()
    assert ran.status_code == 200 and ran.json()["erased_datasets"] == "failed"
    assert (ran.json()["later_notes"], ran.json()["invitation_addresses"]) == (1, 1)
    run = due.store.runs()["retention"]
    assert (run["outcome"], run["detail"]) == ("partial", "erased_datasets")
    assert main(["phi", "purge", "--db", db_target]) == 1
    assert "improvement dataset cleanup failed" in capsys.readouterr().err


def test_a_run_s_detail_names_whole_parts_and_fits_its_column() -> None:
    assert _named(["later_notes", "wal"]) == "later_notes:wal"
    names = ["store_files", *SWEEPS, "store_uploads", "idle_jobs", "expired_access", "wal"]
    assert _named(names) == "store_files:later_notes:erased_datasets:more"
    assert len(_named(names)) <= 64
