# SPDX-License-Identifier: Apache-2.0
"""The recovery journal's erasures (ADR-0042, layer 3): written before an erasure commits, read
after a restore that kept no database. Each store is real, on SQLite and Postgres; each restore
is a real backup put back; the custodian is the service itself, over a folder. Synthetic data."""

from __future__ import annotations

import contextvars
import io
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

from mendari import Agent, AuditStore, Decision, load_agent
from mendari.cli import main
from mendari.core import failpoints, tenancy
from mendari.core.agent_store import AgentStore
from mendari.core.db import Delete
from mendari.core.recovery import custodian, erasures, journal, lane
from mendari.core.recovery.custodian import FolderCustodian, HttpCustodian, Moved, custodian_url
from mendari.core.recovery.lane import ErasureLane
from mendari.core.recovery.records import ENROLMENT, RESTORE_ID, requested
from mendari.core.written import CLOSED, CLOSING, WrittenStore
from mendari.errors import (
    ErasuresUnproven,
    ErasureUnconfirmed,
    JournalUnreachable,
    MendariError,
    NoteError,
    ReviewError,
    StoreBusy,
)
from mendari.server.erasures import ErasureGuard
from tests.conftest import encrypt_mode, encrypted_store, message
from tests.support.child_env import measured
from tests.support.recovery_custodian import ADDRESS, KEY, TAG_KEY, TOKEN, Line
from tests.test_cds_open_mode import free_port
from tests.test_data_lifetime_media import _backups
from tests.test_erasure_restore import (
    ERASED_AGAIN,
    LATER,
    MARKS,
    Filled,
    by_hand,
    chain,
    filled,
    inspect_store,
    live,
    site_plan,
    site_scripts,
    the_run,
    writer_agent,
)
from tests.test_held_texts import writing
from tests.test_improvement_sources import ORG_A, refused, reviewed
from tests.test_retention_sources import ACTIONS_MINI
from tests.test_retention_sources import ADDRESS as INVITED

__all__ = ["filled", "the_run", "writer_agent"]  # fixtures


@pytest.fixture
def line(tmp_path: Path) -> Line:
    return Line(tmp_path / "custodian")


@pytest.fixture
def enrolled(
    db_target: str, tmp_path: Path, triage_agent: Agent, writer_agent: Agent, the_run: Any,
    line: Line,
) -> Iterator[Filled]:  # fmt: skip
    with encrypted_store(db_target) as store:
        filled = Filled(store, triage_agent, load_agent(writing(tmp_path)), the_run, writer_agent)
        store.recovery = line.lane()
        assert store.recovery.enrol(store).state == "ok"
        yield filled


def ours(store: AuditStore) -> ErasureLane:
    assert store.recovery is not None
    return store.recovery


def operations(line: Line) -> list[tuple[str, int]]:
    found = line.lane().follow()
    assert found is not None
    return [(one.state, len(one.payload["targets"])) for one in found.operations]


def restored_from(copy: str, lane: ErasureLane) -> AuditStore:
    store = encrypted_store(copy)
    store.recovery = lane
    return store


TARGETS = {
    "input": [2],
    "note": [1],
    "held texts and arguments": [6],
    "round": [1],
    "retention": [2, 6, 4],
}


@pytest.mark.parametrize("what", ERASED_AGAIN)
def test_an_erasure_is_recorded_first_and_made_again_after_a_restore(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path, what: str
) -> None:
    """The copy lacks the last event the journal knows of. Recovered from the journal alone, it
    keeps what the first store keeps, under the first reasons; once more changes nothing; and a
    second, older restore is found and recovered from the generation the first one opened."""
    with _backups(db_target, tmp_path) as copies:
        by_hand(what)(enrolled)
        assert operations(line) == [("committed", n) for n in TARGETS[what]]
        assert ours(enrolled.store).status(enrolled.store).state == "ok"
        first = chain(enrolled.store)
        for generation, copy in enumerate(copies, 1):
            with restored_from(copy, line.lane()) as restored:
                before = chain(restored)
                found = ours(restored).status(restored)
                assert found.state == "erasures_pending"
                assert ours(restored).recover(restored).rolled
                assert live(restored) == live(enrolled.store)
                assert inspect_store(copy, restored.phi, MARKS) == inspect_store(
                    db_target, enrolled.store.phi, MARKS
                )
                added = chain(restored)[len(before) :]
                counts: dict[str, int] = {}
                for event in added:
                    counts[event["event"]] = counts.get(event["event"], 0) + 1
                assert counts == ERASED_AGAIN[what]
                reasons = {
                    (e["event"], json.loads(e["payload"]).get("reason"),
                     json.loads(e["payload"]).get("retention_days"))
                    for e in first[len(before) :] if e["event"] != "retention.purged"
                }  # fmt: skip
                assert {
                    (e["event"], json.loads(e["payload"]).get("reason"),
                     json.loads(e["payload"]).get("retention_days")) for e in added
                } == reasons  # fmt: skip
                assert restored.verify(notes=True)["ok"]
                again = ours(restored).recover(restored)
                assert (again.status.state, again.rolled, again.erased) == ("ok", False, 0)
                assert again.generation == generation + 1
                assert chain(restored) == before + added
        assert operations(line) == [("committed", n) for n in TARGETS[what]]


def with_a_later_note(it: Filled) -> str:
    """A note written about a decision once its input was erased: retention's to take."""
    by_hand("input")(it)
    before = set(live(it.store)["note"])
    it.store.record_feedback(it.case, rating="down", reporter="rater", note=LATER)
    (later,) = live(it.store)["note"] - before
    return later


def test_a_note_that_went_with_its_source_is_recorded_first_and_made_again(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path
) -> None:
    """Retention takes it whatever its age (`erase_later_notes`). A backup from between the two
    erasures brings it back, and is recovered from the journal: the same event, once."""
    store, later = enrolled.store, with_a_later_note(enrolled)
    with _backups(db_target, tmp_path) as copies:
        assert store.erase_later_notes(30) == 1 and store.erase_later_notes(30) == 0
        assert operations(line) == [("committed", 2), ("committed", 1)]
        (made,) = (json.loads(e["payload"]) for e in chain(store)[-1:])
        assert (made["note_id"], made["reason"], made["retention_days"]) == (later, "retention", 30)
        for copy in copies:
            with restored_from(copy, line.lane()) as restored:
                before = chain(restored)
                assert later in live(restored)["note"]
                assert ours(restored).status(restored).state == "erasures_pending"
                assert ours(restored).recover(restored).erased == 1
                assert live(restored) == live(store)
                assert not inspect_store(copy, restored.phi, {"later": LATER})
                (added,) = chain(restored)[len(before) :]
                assert (added["event"], json.loads(added["payload"])) == ("note.erased", made)
                assert restored.verify(notes=True)["ok"]


def test_a_note_that_goes_with_its_source_stays_where_no_journal_hears_of_it(
    enrolled: Filled, line: Line, db_target: str
) -> None:
    store = enrolled.store
    with_a_later_note(enrolled)
    before, kept = chain(store), live(store)
    line.down = True
    with pytest.raises(JournalUnreachable, match="Nothing was erased"):
        store.erase_later_notes(30)
    line.down = False
    with (
        encrypted_store(db_target) as another,  # a process with no journal's settings
        pytest.raises(JournalUnreachable, match="MENDARI_RECOVERY_CUSTODIAN"),
    ):
        another.erase_later_notes(30)
    assert (chain(store), live(store)) == (before, kept)
    assert store.erase_later_notes(30) == 1


def test_a_held_note_ends_the_sweep_that_named_it_and_no_erasure_is_confirmed(
    enrolled: Filled, line: Line, db_target: str
) -> None:
    """With no journal the sweep passes over a row another transaction holds. What the journal
    says is made has to be: a note kept under a `committed` entry would make a server whose
    renewal was cut refuse every request."""
    if not db_target.startswith("postgres"):
        pytest.skip("Postgres row locks")
    store = enrolled.store
    held = with_a_later_note(enrolled)
    store.record_feedback(enrolled.case, rating="up", reporter="another", note=LATER)
    before = chain(store)
    with psycopg.connect(db_target) as owner:
        owner.execute("SELECT id FROM notes WHERE id = %s FOR UPDATE", (held,))
        with pytest.raises(StoreBusy):
            store.erase_later_notes(30)
    assert chain(store) == before
    assert operations(line) == [("committed", 2), ("aborted", 2)]
    assert store.erase_later_notes(30) == 2
    assert operations(line)[-1] == ("committed", 2)


def test_a_reviewed_actions_text_erased_again_leaves_nothing_to_release(
    line: Line, db_target: str, tmp_path: Path
) -> None:
    """The backup is from while the action waited; its text went once it was reviewed. Recovered,
    the review is to be made again, and nobody can read what the action would do."""
    with encrypted_store(db_target) as store:
        decide = Decision.from_path(ACTIONS_MINI, store=store, hold_source=lambda _: "a drill")
        store.recovery = line.lane()
        assert store.recovery.enrol(store).state == "ok"
        case = decide(message("synthetic"))
        store.erase_input(case.id, erased_by="operator", reason="request")
        asked = decide.authorize_action(case.id, "file_note", {"note": LATER})
        assert asked["disposition"] == "held" and store.erase_later_notes(30) == 0
        final = str(case.recommendation)
        with _backups(db_target, tmp_path) as copies:
            store.resolve_review(
                case.id, final_label=final, reviewer="r", release_actions=[asked["id"]]
            )
            assert store.erase_later_notes(30) == 1
            for copy in copies:
                with restored_from(copy, line.lane()) as restored:
                    assert ours(restored).recover(restored).erased == 1
                    assert not inspect_store(copy, restored.phi, {"later": LATER})
                    with pytest.raises(ReviewError, match="erased before this review"):
                        restored.resolve_review(
                            case.id, final_label=final, reviewer="r", release_actions=[asked["id"]]
                        )
                    done = restored.resolve_review(case.id, final_label=final, reviewer="r")
                    (denied,) = (one for one in done["actions"] if one["id"] == asked["id"])
                    assert (denied["disposition"], denied["reason"]) == ("denied", "text_erased")


@pytest.mark.parametrize("source", ["erased since the backup", "erased before it"])
def test_what_no_event_says_was_erased_goes_again_at_the_next_retention_run(
    line: Line, db_target: str, tmp_path: Path, triage_agent: Agent, source: str
) -> None:
    """An improvement dataset holding an erased input, and an ended invitation's address: no event
    names either, so no journal does. Each follows from what the restored store has, once the
    input is erased again there: the dataset is refused to every reader until the sweep
    empties it, and the address is shown to administrators until then."""
    with encrypted_store(db_target) as store:
        store.recovery = line.lane()
        assert store.recovery.enrol(store).state == "ok"
        cases = reviewed(store, tmp_path, triage_agent, ORG_A)
        made, gone = cases.add()["id"], cases.records[0]["id"]
        marks = {"case": cases.records[0]["input"]["message"]["body"], "address": INVITED}
        store.create_organization(org=ORG_A, name="Synthetic clinic", created_by="operator")
        store.create_invitation(org=ORG_A, email=INVITED, roles=["viewer"], created_by="operator")
        with store._db.session(exclusive=False) as db:
            db.all("UPDATE invitations SET expires_at = '2020-01-01T00:00:00.000+00:00'")

        def erased() -> None:
            with tenancy.acting_for(ORG_A):
                store.erase_input(gone, erased_by="operator", reason="request")

        def sweep(of: AuditStore) -> tuple[int, int]:
            return AgentStore(of).erase_datasets(), of.erase_invitation_addresses()

        if source == "erased before it":
            erased()
        with _backups(db_target, tmp_path) as copies:
            if source == "erased since the backup":
                erased()
            before = chain(store)
            assert sweep(store) == (1, 1) and chain(store) == before  # nothing says so
            assert not inspect_store(db_target, store.phi, marks)
            for copy in copies:
                with restored_from(copy, line.lane()) as restored:
                    ours(restored).recover(restored)
                    agents, ended = AgentStore(restored), chain(restored)
                    with refused():
                        agents.dataset_records(ORG_A, made)
                    (invited,) = restored.invitations(ORG_A)
                    assert invited["email"] == INVITED
                    assert sweep(restored) == (1, 1) and sweep(restored) == (0, 0)
                    assert not inspect_store(copy, restored.phi, marks)
                    assert chain(restored) == ended and restored.verify(notes=True)["ok"]


def test_the_journal_holds_no_id_reason_or_text(
    enrolled: Filled, line: Line, tmp_path: Path
) -> None:
    notes = enrolled.notes(enrolled.case)
    by_hand("input")(enrolled)
    by_hand("round")(enrolled)
    enrolled.store.purge(37, source="command")
    held = b"".join(
        path.read_bytes() for path in (tmp_path / "custodian").rglob("*") if path.is_file()
    ).decode()
    for secret in (enrolled.case, *notes, enrolled.round, "request", "operator", "retention_days",
                   "note", "round_closed", *MARKS.values(), TAG_KEY.decode()):  # fmt: skip
        assert secret not in held


def test_a_backup_from_after_the_erasure_is_served_as_it_is(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path
) -> None:
    by_hand("input")(enrolled)
    with _backups(db_target, tmp_path) as copies:
        for copy in copies:
            with restored_from(copy, line.lane()) as restored:
                before = chain(restored)
                assert ours(restored).status(restored).state == "ok"
                assert not ours(restored).recover(restored).rolled
                assert chain(restored) == before


@pytest.mark.parametrize("what", ERASED_AGAIN)
def test_without_its_custodian_nothing_is_erased(enrolled: Filled, line: Line, what: str) -> None:
    before, kept = chain(enrolled.store), live(enrolled.store)
    line.down = True
    with pytest.raises(JournalUnreachable, match="Nothing was erased"):
        by_hand(what)(enrolled)
    assert (chain(enrolled.store), live(enrolled.store)) == (before, kept)
    assert enrolled.rounds.progress(enrolled.round)["state"] == "open"
    line.down = False
    by_hand(what)(enrolled)
    assert live(enrolled.store) != kept


def test_a_lost_answer_is_not_a_second_batch(enrolled: Filled, line: Line) -> None:
    """The custodian kept it and the answer did not arrive: the same bytes sent again are known."""
    seen: list[str] = []

    def once(method: str) -> bool:
        seen.append(method)
        return method == "POST" and seen.count("POST") in (1, 3)

    line.lost = once
    by_hand("input")(enrolled)
    assert operations(line) == [("committed", 2)]


def test_a_refusal_writes_nothing_or_is_aborted(
    enrolled: Filled, line: Line, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused as it is read, the journal hears nothing. Refused under the lock, it hears that
    the erasure can never be made, so nothing makes it later."""
    store = enrolled.store
    with pytest.raises(NoteError):
        store.erase_input("no-such-decision", erased_by="operator", reason="request")
    with pytest.raises(NoteError):
        store.erase_note("no-such-note", erased_by="operator", reason="request")
    with pytest.raises(MendariError):
        enrolled.rounds.close("00000000-0000-4000-8000-000000000000", by="operator")
    assert operations(line) == []
    (note,) = enrolled.notes(enrolled.case)
    mine, other = ours(store), encrypted_store(db_target)
    append = mine._put

    def first(generation: int, entries: Any) -> None:
        append(generation, entries)
        monkeypatch.setattr(mine, "_put", append)
        with other:
            other.recovery = line.lane()  # another process, its settings the same
            other.erase_note(note, erased_by="someone", reason="error")

    monkeypatch.setattr(mine, "_put", first)
    with pytest.raises(NoteError, match="to erase"):
        store.erase_note(note, erased_by="operator", reason="request")
    assert sorted(operations(line)) == [("aborted", 1), ("committed", 1)]


@pytest.mark.parametrize(
    "error, state",
    [(StoreBusy("statement"), "aborted"), (OSError("synthetic"), "open")],
    ids=["not committed", "not known"],
)
def test_only_an_erasure_known_not_to_be_made_is_aborted(
    enrolled: Filled, line: Line, monkeypatch: pytest.MonkeyPatch, error: Exception, state: str
) -> None:
    """A COMMIT whose outcome is not known is the driver's own error: the intent stays, and is
    read as an erasure that may have been made."""

    def fails(*_: Any) -> None:
        raise error

    monkeypatch.setattr(type(enrolled.store), "_append_many", fails)
    with pytest.raises(type(error)):
        enrolled.store.erase_input(enrolled.case, erased_by="operator", reason="request")
    assert operations(line) == [(state, 2)]


def test_a_note_made_after_the_request_is_left(
    enrolled: Filled, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's decision 12: the input and the notes there were when it was asked."""
    store, mine = enrolled.store, ours(enrolled.store)
    before, append = set(enrolled.notes(enrolled.case)), mine._put

    def then_a_note(generation: int, entries: Any) -> None:
        append(generation, entries)
        monkeypatch.setattr(mine, "_put", append)
        store.record_feedback(enrolled.case, rating="up", reporter="rater", note="synthetic-late")

    monkeypatch.setattr(mine, "_put", then_a_note)
    erased = store.erase_input(enrolled.case, erased_by="operator", reason="request")
    assert set(erased["notes"]) == before
    (late,) = set(enrolled.notes(enrolled.case)) - before
    assert late in live(store)["note"] and enrolled.case not in live(store)["input"]


def test_a_confirmation_that_is_lost_is_said_and_finished(
    enrolled: Filled, line: Line, clock_override: Callable[..., None]
) -> None:
    mine = ours(enrolled.store)
    append, calls = mine._put, []

    def down_after_one(generation: int, entries: Any) -> None:
        calls.append(entries)
        if len(calls) > 1:
            line.down = True
        append(generation, entries)

    mine._put = down_after_one  # type: ignore[method-assign]
    with pytest.raises(ErasureUnconfirmed) as said:
        by_hand("input")(enrolled)
    assert said.value.operation == calls[0][0]["operation"]
    assert enrolled.case not in live(enrolled.store)["input"]
    line.down, mine._put = False, append  # type: ignore[method-assign]
    assert operations(line) == [("open", 2)]
    before = chain(enrolled.store)
    assert mine.settle(enrolled.store) == 0  # it may still be under way
    clock_override(utc=lambda: datetime.now(UTC) + timedelta(seconds=lane.ERASE_PREPARED_S + 1))
    assert mine.settle(enrolled.store) == 1
    assert operations(line) == [("committed", 2)]
    assert chain(enrolled.store) == before  # it was done: nothing is chained again
    assert mine.settle(enrolled.store) == 0


class Stop(BaseException):
    """The process ended here."""


def stops(monkeypatch: pytest.MonkeyPatch, mine: ErasureLane, at: int) -> list[str]:
    """Each durable step of an erasure or a recovery, stopped before the `at`th (counted from 0):
    so after the one before it, whatever that was. The steps it came to."""
    came: list[str] = []

    def guard(owner: Any, name: str) -> None:
        whole = getattr(owner, name)

        def step(*args: Any, **given: Any) -> Any:
            if len(came) == at:
                raise Stop
            came.append(name)
            return whole(*args, **given)

        monkeypatch.setattr(owner, name, step)

    guard(mine, "_send")
    guard(mine, "_mark")
    for owner, name in ((AuditStore, "erase_again"), (WrittenStore, "close_again")):
        guard(owner, name)
    return came


def test_a_process_stopped_between_any_two_steps_of_an_erasure(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, clock_override: Callable[..., None],
) -> None:  # fmt: skip
    """Before the intent: nothing happened. After it: the erasure was asked for, and is made once
    its time has passed, or at once after a restore. After the commit: it is confirmed."""
    store = enrolled.store
    (note,) = enrolled.notes(enrolled.case)
    with pytest.MonkeyPatch.context() as patch:
        stops(patch, ours(store), 0)
        with pytest.raises(Stop):
            store.erase_note(note, erased_by="operator", reason="request")
    assert operations(line) == [] and note in live(store)["note"]
    with _backups(db_target, tmp_path) as copies:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(store._db, "session", lambda **_: (_ for _ in ()).throw(Stop()))
            with pytest.raises(Stop):
                store.erase_note(note, erased_by="operator", reason="request")
        assert operations(line) == [("open", 1)] and note in live(store)["note"]
        with restored_from(copies[0], line.lane()) as restored:
            assert ours(restored).status(restored).state == "ok"  # nothing says it was made
            ours(restored).recover(restored)  # and what was asked for is made
            assert note not in live(restored)["note"]
            assert operations(line) == [("committed", 1)]
            with pytest.MonkeyPatch.context() as patch:
                stops(patch, ours(restored), 1)
                with pytest.raises(Stop):
                    restored.erase_input(enrolled.case, erased_by="operator", reason="request")
            assert operations(line)[-1][0] == "open"
            assert enrolled.case not in live(restored)["input"]
            later = timedelta(seconds=lane.ERASE_PREPARED_S + 1)
            clock_override(utc=lambda: datetime.now(UTC) + later)
            assert ours(restored).settle(restored) == 1
            assert {state for state, _ in operations(line)} == {"committed"}
            assert ours(restored).status(restored) == lane.Status("ok", "", 3)


def test_a_recovery_stopped_before_any_step_is_finished_by_the_next(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One store, one recovery, stopped before its first durable step, then before the second of
    what is left, and so on: refused at every one, and whole at the end."""
    monkeypatch.setattr(lane, "_batches", small(lane._batches))
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        by_hand("round")(enrolled)
        by_hand("held texts and arguments")(enrolled)
        with restored_from(copies[0], line.lane()) as restored:
            seen: list[str] = []
            for _ in range(40):
                with pytest.MonkeyPatch.context() as patch:
                    came = stops(patch, ours(restored), 1)
                    try:
                        ours(restored).recover(restored)
                    except Stop:
                        seen += came
                        assert ours(restored).status(restored).state == "erasures_pending"
                        continue
                    seen += came
                    break
            assert {"_send", "erase_again", "close_again", "_mark"} == set(seen)
            assert seen.count("_send") == 2 + 3  # two seals, and three batches of one carried pair
            assert live(restored) == live(enrolled.store)
            assert enrolled.rounds.progress(enrolled.round)["state"] == CLOSED
            assert ours(restored).status(restored) == lane.Status("ok", "", 2)
            assert restored.verify(notes=True)["ok"]


def small(whole: Any) -> Any:
    """A batch holds one carried erasure, so that three need three."""

    def one_at_a_time(pairs: Any) -> Iterator[list[Any]]:
        yield from pairs

    return one_at_a_time


def test_two_recoveries_at_once_open_one_generation(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        with (
            restored_from(copies[0], line.lane()) as one,
            restored_from(copies[0], line.lane()) as two,
        ):
            send = ErasureLane._send
            done: list[bool] = []

            def other_first(self: ErasureLane, generation: int, batch: bytes) -> None:
                if self is one.recovery and not done:
                    done.append(True)
                    assert ours(two).recover(two).rolled
                send(self, generation, batch)

            monkeypatch.setattr(ErasureLane, "_send", other_first)
            ours(one).recover(one)
            assert ours(one).status(one) == lane.Status("ok", "", 2)
            assert live(one)["input"] == live(enrolled.store)["input"]
            assert [e["event"] for e in chain(one)].count("input.erased") == 1


def test_a_store_from_before_enrolment_is_found(
    db_target: str, tmp_path: Path, triage_agent: Agent, line: Line
) -> None:
    with encrypted_store(db_target) as store:
        case = Decision(triage_agent, store=store)(message("synthetic")).id
        with _backups(db_target, tmp_path) as copies:
            Decision(triage_agent, store=store)(message("synthetic, later"))
            store.recovery = line.lane()
            store.recovery.enrol(store)
            store.erase_input(case, erased_by="operator", reason="request")
            with restored_from(copies[0], line.lane()) as restored:
                assert ours(restored).status(restored).state == "erasures_pending"
                with pytest.raises(JournalUnreachable, match="one generation"):
                    restored.erase_input(case, erased_by="operator", reason="request")
                ours(restored).recover(restored)
                assert live(restored)["input"] == set()


def days_later(clock_override: Callable[..., None], days: float) -> None:
    clock_override(utc=lambda: datetime.now(UTC) + timedelta(days=days))


def test_what_no_backup_is_from_before_is_left_out_by_a_renewal_alone(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path,
    clock_override: Callable[..., None], monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """A recovery carries all: what it erased again was in that database until that moment, and
    a backup of it can be from then. A renewal leaves out what was erased, in the history it
    goes on with, before any backup there is: what a generation carried in, once the generation
    itself is that old."""
    monkeypatch.setattr(lane, "FULL", 1)
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        days_later(clock_override, 9)
        by_hand("round")(enrolled)
        with restored_from(copies[0], line.lane(days=7)) as restored:
            mine = ours(restored)
            mine.recover(restored)
            assert live(restored) == live(enrolled.store)
            assert operations(line) == [("committed", 2), ("committed", 1)]
            (note,) = enrolled.notes(enrolled.letter)[:1]
            restored.erase_note(note, erased_by="operator", reason="request")
            days_later(clock_override, 15)
            assert mine.renew(restored)  # the generation is of day 9: six days old
            assert len(operations(line)) == 3
            days_later(clock_override, 17)
            (note,) = enrolled.notes(enrolled.letter)[1:2]
            restored.erase_note(note, erased_by="operator", reason="request")
            days_later(clock_override, 25)
            assert mine.renew(restored)
            assert operations(line) == []
            assert mine.status(restored).state == "ok"


def test_a_backup_older_than_the_horizon_is_recovered_from_what_renewals_left_out(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path,
    clock_override: Callable[..., None], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    """The number given was too low. The older generations still have the erasures, one each,
    and every such restore is made whole from them, a second one too. Where one of them
    cannot be read, that is said."""
    encrypt_mode(monkeypatch)
    monkeypatch.setattr(lane, "FULL", 1)
    monkeypatch.setattr(lane, "configured", lambda: line.lane(days=7))
    store, mine = enrolled.store, line.lane(days=7)
    store.recovery = mine
    end = f"{chain(store)[-1]['seq']}:{chain(store)[-1]['hash']}"
    for name in ("one", "two", "three"):
        (tmp_path / name).mkdir()

    def ran(how: str, copy: str, *more: str) -> str:
        capsys.readouterr()
        code = main(["recovery", "erasures", how, "--db", copy, *more])
        said = capsys.readouterr()
        assert code == 0, said.err
        return said.out

    with (
        _backups(db_target, tmp_path / "one") as first,
        _backups(db_target, tmp_path / "two") as second,
        _backups(db_target, tmp_path / "three") as third,
    ):
        by_hand("input")(enrolled)
        days_later(clock_override, 9)
        assert mine.renew(store) and operations(line) == []
        by_hand("round")(enrolled)
        days_later(clock_override, 19)
        assert mine.renew(store) and operations(line) == []
        for copies in (first, second):
            copy = str(copies[0])
            assert "cannot be told" not in ran("--apply", copy)
            assert "recovery journal: ok" in ran("--check", copy, "--anchor", end)
            with restored_from(copy, line.lane(days=7)) as restored:
                assert live(restored) == live(store)
                assert restored.verify(notes=True)["ok"]
        (path,) = (tmp_path / "custodian").glob("*/00000002/ordinary.jsonl")
        path.write_bytes(path.read_bytes()[:-40])
        copy = str(third[0])
        assert "cannot be told whether the journal was begun" in ran("--apply", copy)
        assert "so is what only that generation has" in ran("--check", copy, "--anchor", end)
        with restored_from(copy, line.lane(days=7)) as restored:
            assert enrolled.case not in live(restored)["input"]  # the first generation's


def test_an_erasure_finished_late_is_as_old_as_when_it_was_made(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path,
    clock_override: Callable[..., None], monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Asked for on day 0, by a process that stopped, and made on day 10: a backup of day 5 has
    the item, and is put back on day 37, when the request is older than any backup."""
    mine = line.lane(days=35)
    enrolled.store.recovery = mine
    with monkeypatch.context() as cut:
        cut.setattr(type(enrolled.store), "_append_many", fails_with(OSError("synthetic")))
        with pytest.raises(OSError):
            enrolled.store.erase_input(enrolled.case, erased_by="operator", reason="request")
    with _backups(db_target, tmp_path) as copies:
        days_later(clock_override, 10)
        assert mine.settle(enrolled.store) == 1
        assert enrolled.case not in live(enrolled.store)["input"]
        days_later(clock_override, 36)
        monkeypatch.setattr(lane, "FULL", 1)
        assert mine.renew(enrolled.store)
        with restored_from(copies[0], line.lane(days=35)) as restored:
            assert enrolled.case in live(restored)["input"]
            ours(restored).recover(restored)
            assert live(restored) == live(enrolled.store)


def test_a_full_lane_is_renewed_with_nothing_erased_again(
    enrolled: Filled, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    by_hand("input")(enrolled)
    mine, before = ours(enrolled.store), chain(enrolled.store)
    assert not mine.renew(enrolled.store)
    monkeypatch.setattr(lane, "FULL", 3)
    assert mine.renew(enrolled.store)
    assert chain(enrolled.store) == before
    assert mine.status(enrolled.store) == lane.Status("ok", "", 2)
    by_hand("round")(enrolled)
    assert operations(line) == [("committed", 2), ("committed", 1)]


def test_a_renewal_of_many_batches_loses_none_and_takes_none_meanwhile(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path, triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """The store's row is written once all is carried. Until then an erasure asked for by
    another process is refused, at each step; after it, the next one is recorded."""
    store, mine = enrolled.store, ours(enrolled.store)
    decide = Decision(triage_agent, store=store)
    cases = [decide(message(f"synthetic {n}")).id for n in range(141)]
    with _backups(db_target, tmp_path) as copies:
        for case in cases[:-1]:
            store.erase_input(case, erased_by="operator", reason="request")
        monkeypatch.setattr(lane, "FULL", 280)
        assert not mine.renew(store)  # every one would be carried: there is no room to gain
        for _ in range(20):
            refused = mine._intent([("note", "synthetic")], requested("request"))
            ended = journal.intent_digest(refused)
            mine._put(1, [refused, lane._ending(refused["operation"], ended, "aborted", {})])
        send, steps = ErasureLane._send, []

        def another(self: ErasureLane, generation: int, batch: bytes) -> None:
            send(self, generation, batch)
            if self is not mine:
                return
            steps.append(generation)
            with (
                restored_from(db_target, line.lane()) as other,
                pytest.raises(JournalUnreachable),
            ):
                other.erase_input(cases[-1], erased_by="operator", reason="request")

        with monkeypatch.context() as during:
            during.setattr(ErasureLane, "_send", another)
            assert mine.renew(store)
        assert steps == [1, 1, 2, 2]  # two seals, the start with its first, and the rest
        assert operations(line) == [("committed", 1)] * 140
        assert mine.status(store) == lane.Status("ok", "", 2)
        store.erase_input(cases[-1], erased_by="operator", reason="request")
        monkeypatch.setattr(erasures, "PAGE", 10)  # how many one transaction makes again
        with restored_from(copies[0], line.lane()) as restored:
            assert ours(restored).recover(restored).erased == 141
            assert live(restored) == live(store)


def test_a_full_journal_refuses_erasures_and_is_still_recovered(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where nothing can be left out, a lane fills. What is refused then is the next erasure,
    with room kept for the lane's seal."""
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        monkeypatch.setattr(lane, "ROOM", journal.MAX_LANE_ENTRIES - 2)
        with pytest.raises(JournalUnreachable, match="full"):
            by_hand("round")(enrolled)
        assert operations(line) == [("committed", 2)]
        with restored_from(copies[0], line.lane()) as restored:
            ours(restored).recover(restored)
            assert live(restored) == live(enrolled.store)


def test_a_late_erasure_that_keeps_failing_is_made_once_it_can_be(
    enrolled: Filled, line: Line, clock_override: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    with monkeypatch.context() as cut:
        cut.setattr(type(enrolled.store), "_append_many", fails_with(OSError("synthetic")))
        with pytest.raises(OSError):
            enrolled.store.erase_input(enrolled.case, erased_by="operator", reason="request")
        days_later(clock_override, 1)
        for _ in range(3):
            with pytest.raises(OSError):
                ours(enrolled.store).settle(enrolled.store)
    assert operations(line) == [("open", 2)]
    assert ours(enrolled.store).settle(enrolled.store) == 1
    assert operations(line) == [("committed", 2)]
    assert enrolled.case not in live(enrolled.store)["input"]


def test_a_backup_that_holds_the_new_generations_start_is_erased_again_too(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path, triage_agent: Agent
) -> None:
    """An older backup recovered first, with nothing to erase, begins a generation at an event
    both hold: the newer one has it, and what was erased after both."""
    store = enrolled.store
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    with _backups(db_target, tmp_path / "a") as older:
        case = Decision(triage_agent, store=store)(message("synthetic, between")).id
        with _backups(db_target, tmp_path / "b") as newer:
            store.erase_input(case, erased_by="operator", reason="request")
            with restored_from(older[0], line.lane()) as first:
                done = ours(first).recover(first)
                assert (done.rolled, done.erased, done.generation) == (True, 0, 2)
            with restored_from(newer[0], line.lane()) as second:
                assert ours(second).status(second).state == "erasures_pending"
                assert case in live(second)["input"]
                assert ours(second).recover(second).erased == 1
                assert live(second) == live(store)
                assert ours(second).status(second).state == "ok"


@pytest.mark.parametrize("how", ["recover", "finish"])
def test_a_newer_backup_put_in_an_older_ones_place_as_it_is_judged_is_judged_again(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path, triage_agent: Agent, how: str
) -> None:
    """The newer one has the event the older was judged at, and an erased item the older never
    had: it goes on from there with events from before the judging, and gets no row for it."""
    store = enrolled.store
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    with _backups(db_target, tmp_path / "a") as older:
        case = Decision(triage_agent, store=store)(message("synthetic, between")).id
        with _backups(db_target, tmp_path / "b") as newer:
            store.erase_input(case, erased_by="operator", reason="request")
            with (
                restored_from(older[0], line.lane()) as first,
                restored_from(newer[0], line.lane()) as second,
            ):
                mine = ours(first)
                if how == "finish":  # the generation begins there, and only the row is missing
                    ours(first).recover(first)
                    with lane._Judged.reading(first) as (_, judged):
                        pass
                    with first._db.snapshot() as db:
                        held = lane.enrolment(db)
                    assert held is not None
                    ours(first)._mark(first, held, judged)
                mark = mine._mark

                def then_put_back(_: AuditStore, row: dict[str, Any], judged: lane._Judged) -> None:
                    mark(second, row, judged)

                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(mine, "_mark", then_put_back)
                    with suppress(JournalUnreachable):
                        getattr(mine, how)(first)
                assert case in live(second)["input"]
                assert ours(second).status(second).state == "erasures_pending"
                assert ours(second).recover(second).erased == 1


def test_a_write_under_way_as_a_store_is_judged_is_not_a_put_back(
    enrolled: Filled, line: Line, triage_agent: Agent
) -> None:
    """Another session stamped its event and has not committed as the store is judged: the event
    comes after, and is the store's own."""
    store, mine = enrolled.store, line.lane()
    case = Decision(triage_agent, store=store)(message("synthetic, written to")).id
    stamped, judged, found = threading.Event(), threading.Event(), []

    def held(_: str, __: Any) -> None:
        if threading.current_thread() is writer:
            stamped.set()
            judged.wait(1)  # long enough for a judging that does not wait for it

    def judge() -> None:
        found.append(mine._live(store, []).judged)
        judged.set()

    with failpoints.install({"db.commit.before": held}):
        write = partial(store.record_feedback, case, rating="up", reporter="rater")
        writer = threading.Thread(target=contextvars.copy_context().run, args=(write,))
        writer.start()
        assert stamped.wait(10)
        time.sleep(0.05)  # the clock goes on past the stamp
        judging = threading.Thread(target=judge)
        judging.start()
        writer.join()
        judging.join()
    store.record_feedback(case, rating="up", reporter="rater")
    assert mine._holds(store, found[0])


WRITING = """
import sys, threading
from tests.conftest import encrypted_store
store, case = encrypted_store(sys.argv[1]), sys.argv[2]
def write():
    while True:
        store.record_feedback(case, rating="up", reporter="rater")
for _ in range(4):
    threading.Thread(target=write, daemon=True).start()
print("writing", flush=True)
sys.stdin.read()
"""


def test_a_generation_is_changed_beside_processes_that_write_all_the_while(
    enrolled: Filled, line: Line, db_target: str, triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    if not db_target.startswith("postgres"):
        pytest.skip("SQLite has one writer at a time: its own waits are not this rule's")
    store, mine = enrolled.store, line.lane()
    case = Decision(triage_agent, store=store)(message("synthetic, written to")).id
    root = str(Path(__file__).parents[1])
    command = [sys.executable, "-c", WRITING, db_target, case]
    with ExitStack() as stack:
        for _ in range(2):
            child = stack.enter_context(
                subprocess.Popen(
                    command, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    env=measured({**os.environ, "PYTHONPATH": root}),
                )
            )  # fmt: skip
            stack.callback(child.kill)
            assert child.stdout is not None and child.stdout.readline() == b"writing\n"
        before, mark, moved = len(chain(store)), mine._mark, []

        def marked(*given: Any) -> None:
            try:
                mark(*given)
            except Moved:
                moved.append(given)
                raise

        monkeypatch.setattr(mine, "_mark", marked)
        for generation in range(2, 12):
            found = mine.follow()
            assert found is not None and mine._next(store, found)
            assert mine.status(store) == lane.Status("ok", "", generation)
        assert len(chain(store)) > before and not moved


def test_a_recovery_run_on_an_empty_database_first_hides_nothing(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path
) -> None:
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        with restored_from(str(tmp_path / "fresh.db"), line.lane()) as fresh:
            assert ours(fresh).recover(fresh).generation == 2
        with restored_from(copies[0], line.lane()) as restored:
            with pytest.raises(ErasuresUnproven, match="recover the store"):
                with restored._db.unchained([]) as db:
                    db.commit_with([Delete("settings", ("name",), ((ENROLMENT,),))], "")
                ours(restored).enrol(restored)
            assert ours(restored).recover(restored).erased == 2
            assert live(restored) == live(enrolled.store)


def test_a_database_put_in_an_empty_ones_place_as_it_is_recovered_is_judged_again(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path
) -> None:
    """What was found of a store with no events says nothing of one that has some: the backup
    put in its place meanwhile gets no row of the new generation."""
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        with (
            restored_from(str(tmp_path / "fresh.db"), line.lane()) as fresh,
            restored_from(copies[0], line.lane()) as restored,
        ):
            mine = ours(fresh)
            mark = mine._mark

            def then_put_back(_: AuditStore, row: dict[str, Any], judged: lane._Judged) -> None:
                mark(restored if row["generation"] else fresh, row, judged)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(mine, "_mark", then_put_back)
                with pytest.raises(JournalUnreachable):
                    mine.recover(fresh)
            assert ours(restored).status(restored).state == "erasures_pending"
            assert ours(restored).recover(restored).erased == 2
            assert live(restored) == live(enrolled.store)


def fails_with(error: Exception) -> Callable[..., None]:
    def fails(*_: Any) -> None:
        raise error

    return fails


@pytest.mark.parametrize("how", ["settled", "recovered"])
def test_a_refusal_the_journal_missed_is_never_made_later(
    how: str, enrolled: Filled, line: Line, db_target: str, tmp_path: Path,
    clock_override: Callable[..., None], monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Refused under the lock with the custodian gone before it heard so. The store keeps that
    it was refused, and the journal is told once it answers: the round is a person's to close."""
    store, mine = enrolled.store, ours(enrolled.store)
    append = mine._put

    def then_down(generation: int, entries: Any) -> None:
        append(generation, entries)
        line.down = True

    with monkeypatch.context() as cut:
        cut.setattr(mine, "_put", then_down)
        cut.setattr(type(store), "_append_many", fails_with(StoreBusy("statement")))
        with pytest.raises(StoreBusy):
            enrolled.rounds.close(enrolled.round, by="operator")
        assert enrolled.rounds.progress(enrolled.round)["state"] == CLOSING
        line.down = False
        cut.setattr(mine, "_put", append)
        assert operations(line) == [("open", 1)]
        with _backups(db_target, tmp_path) as copies, restored_from(copies[0], mine) as copy:
            with copy._db.unchained([]) as db:  # a copy whose row is of no generation yet
                db.commit_with([Delete("settings", ("name",), ((ENROLMENT,),))], "")
            before = live(copy)
            if how == "recovered":
                assert mine.recover(copy).withheld == ()
                assert live(copy) == before
                assert enrolled.rounds.progress(enrolled.round)["state"] == CLOSING
                return
        days_later(clock_override, 1)
        assert mine.settle(store) == 1
    assert operations(line) == [("aborted", 1)]
    assert enrolled.rounds.progress(enrolled.round)["state"] == CLOSING
    with store._db.snapshot() as db:
        assert not db.all("SELECT name FROM settings WHERE name LIKE ?", ("recovery.refused:%",))
    assert mine.settle(store) == 0


# -- what another writer, a stop or a put-back may do meanwhile ------------------------------------


def stopped_before_its_write(store: AuditStore, decision: str) -> None:
    """An erasure asked for, whose process ended before anything was erased."""
    with pytest.MonkeyPatch.context() as cut:
        cut.setattr(type(store), "_append_many", fails_with(OSError("synthetic")))
        with pytest.raises(OSError):
            store.erase_input(decision, erased_by="operator", reason="request")


def confirmation_lost(store: AuditStore, line: Line, decision: str) -> None:
    """An erasure made, with the custodian gone before it heard so."""
    mine = ours(store)
    with pytest.MonkeyPatch.context() as cut:
        cut.setattr(mine, "_end", lambda *_: False)
        with pytest.raises(ErasureUnconfirmed):
            store.erase_input(decision, erased_by="operator", reason="request")


def test_of_two_processes_that_tell_one_refusal_neither_fails(
    enrolled: Filled, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both read the store's row before either takes it away."""
    store, mine = enrolled.store, ours(enrolled.store)
    stopped_before_its_write(store, enrolled.case)
    found = mine.follow()
    assert found is not None
    mine._keep_refused(store, [{"operation": one.operation} for one in found.operations])
    read = lane._refusals

    def then_the_other(db: Any) -> dict[str, int]:
        rows = read(db)
        monkeypatch.setattr(lane, "_refusals", read)
        other = line.lane()
        assert other._tell_refused(store, found) == {found.operations[0].operation}
        return rows

    monkeypatch.setattr(lane, "_refusals", then_the_other)
    assert mine.settle(store) == 1
    assert operations(line) == [("aborted", 2)]


def test_a_renewal_that_erases_anything_carries_all(
    enrolled: Filled, db_target: str, tmp_path: Path, line: Line,
    clock_override: Callable[..., None],
) -> None:  # fmt: skip
    """A database put back as it is renewed kept the item until now, so that a backup of the last
    days may: how long ago it was first erased says nothing of that."""
    mine = ours(enrolled.store)
    with _backups(db_target, tmp_path) as copies:
        enrolled.store.erase_input(enrolled.case, erased_by="operator", reason="request")
        days_later(clock_override, 5)
        found = mine.follow()
        assert found is not None
        horizon = found.operations[0].payload["at"] + 3 * 86_400
        assert mine._carried(found, horizon) == []
        with restored_from(copies[0], mine) as copy:
            made = mine._roll(copy, found, horizon)
            assert made is not None and made.erased == 2
    assert operations(line) == [("committed", 2)]


def test_a_generation_not_whole_yet_is_ended_by_nobody(
    enrolled: Filled, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One renewal stopped before it had carried all. Another, that found the store well before
    it, reads that generation: it carries the rest and loses none."""
    store, mine = enrolled.store, ours(enrolled.store)
    monkeypatch.setattr(lane, "_batches", small(lane._batches))
    monkeypatch.setattr(lane, "FULL", 1)
    (note,) = enrolled.notes(enrolled.case)
    store.erase_note(note, erased_by="operator", reason="request")
    for case in (enrolled.case, enrolled.letter):
        store.erase_input(case, erased_by="operator", reason="request")
    made = operations(line)
    with pytest.MonkeyPatch.context() as patch:
        stops(patch, mine, 3)  # two seals, then the start with the first erasure
        with pytest.raises(Stop):
            mine.renew(store)
    assert len(operations(line)) == 1
    assert line.lane().renew(store)
    assert operations(line) == made and mine.status(store).state == "ok"


def test_a_renewal_that_waits_for_one_erasure_makes_those_that_had_their_time(
    enrolled: Filled, line: Line, clock_override: Callable[..., None]
) -> None:
    """One asked for and never made; the same again just before the seals, and another. The first
    does not wait for the time of the others to pass: the store is served meanwhile."""
    store, mine = enrolled.store, ours(enrolled.store)
    stopped_before_its_write(store, enrolled.case)
    days_later(clock_override, 1)
    stopped_before_its_write(store, enrolled.case)
    stopped_before_its_write(store, enrolled.letter)
    found = mine.follow()
    assert found is not None
    mine._seal(found)
    assert mine.finish(store)
    kept = live(store)["input"]
    assert enrolled.case not in kept and enrolled.letter in kept
    assert [state for state, _ in operations(line)] == ["open"] * 3
    days_later(clock_override, 2)
    assert mine.finish(store) and enrolled.letter not in live(store)["input"]
    assert [state for state, _ in operations(line)] == ["committed"] * 3


def test_an_erasure_past_its_time_is_not_left_to_who_was_first_to_seal(
    enrolled: Filled, line: Line, clock_override: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Two servers go on with one change. The one that sealed the generation has not erased yet,
    and may have stopped: the other does not say that the store lacks nothing."""
    store, mine = enrolled.store, ours(enrolled.store)
    stopped_before_its_write(store, enrolled.case)
    days_later(clock_override, 1)
    found = mine.follow()
    assert found is not None
    with pytest.MonkeyPatch.context() as patch:
        stops(patch, mine, 1)  # the first of the two seals
        with pytest.raises(Stop):
            mine._seal(found)
    seal = mine._seal

    def after_the_other(of: Any) -> None:
        monkeypatch.setattr(mine, "_seal", seal)
        line.lane()._seal(of)
        seal(of)

    monkeypatch.setattr(mine, "_seal", after_the_other)
    assert mine.finish(store)
    assert enrolled.case not in live(store)["input"]
    assert operations(line) == [("committed", 2)]


def test_a_change_of_generation_that_another_ended_makes_nothing_refused(
    enrolled: Filled, line: Line, clock_override: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Held up past an erasure's time, after its seals. Meanwhile another goes on with it: the
    next generation says what was refused, and the store no longer does."""
    store, mine = enrolled.store, ours(enrolled.store)
    stopped_before_its_write(store, enrolled.case)
    found = mine.follow()
    assert found is not None
    mine._keep_refused(store, [{"operation": one.operation} for one in found.operations])
    look = mine._live

    def then_another(*given: Any) -> Any:
        monkeypatch.setattr(mine, "_live", look)
        other = line.lane()
        assert other.recover(store).generation == 2
        assert other.settle(store) == 0
        days_later(clock_override, 1)
        return look(*given)

    monkeypatch.setattr(mine, "_live", then_another)
    with pytest.raises(Moved):
        mine._roll(store, found)
    assert enrolled.case in live(store)["input"] and operations(line) == [("aborted", 2)]


def test_a_refusal_the_journal_was_read_before_is_not_forgotten(
    enrolled: Filled, line: Line, clock_override: Callable[..., None]
) -> None:
    """A process held up for long since it read the journal: that the operation is not in what it
    read does not say that the journal never had it."""
    store, mine = enrolled.store, ours(enrolled.store)
    earlier = mine.follow()
    assert earlier is not None
    stopped_before_its_write(store, enrolled.case)
    found = mine.follow()
    assert found is not None
    mine._keep_refused(store, [{"operation": one.operation} for one in found.operations])
    days_later(clock_override, 1)
    assert mine.settle(store, earlier) == 1
    assert operations(line) == [("aborted", 2)] and enrolled.case in live(store)["input"]


def test_an_erasure_made_on_a_copy_hides_none_the_copy_lacks(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path
) -> None:
    """Of the same generation, so the copy may record its own: the journal's last event is then
    one the copy has, and the one before it is not."""
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        for copy in copies[:1]:
            with restored_from(copy, line.lane()) as restored:
                restored.erase_input(enrolled.letter, erased_by="operator", reason="request")
                assert restored.purge(3650, source="command")["inputs"] == 0
                assert ours(restored).status(restored).state == "erasures_pending"
                assert ours(restored).recover(restored).rolled
                assert live(restored)["input"] == set()
                assert ours(restored).status(restored) == lane.Status("ok", "", 2)


def test_a_confirmation_later_than_a_put_back_hides_no_erasure(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path
) -> None:
    """One process waits on the custodian to confirm, the database is put back, and another
    erasure is made there before the confirmation lands."""
    store = enrolled.store
    with _backups(db_target, tmp_path) as copies, restored_from(copies[0], line.lane()) as copy:
        mine, put, calls = ours(store), ours(store)._put, []

        def late(generation: int, entries: Any) -> None:
            calls.append(entries)
            if len(calls) == 2:
                assert ours(copy).status(copy).state == "ok"  # it was asked for, no more is known
                copy.erase_input(enrolled.letter, erased_by="operator", reason="request")
            put(generation, entries)

        mine._put = late  # type: ignore[method-assign]
        by_hand("input")(enrolled)
        assert ours(copy).status(copy).state == "erasures_pending"
        ours(copy).recover(copy)
        assert live(copy)["input"] == set()


def test_a_store_with_nothing_of_what_was_asked_confirms_it_for_no_other(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path, triage_agent: Agent,
    clock_override: Callable[..., None],
) -> None:  # fmt: skip
    """Two backups, the older from before the item. Put back first, it has nothing to erase; the
    newer one holds all the older has, and the item."""
    store = enrolled.store
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    with _backups(db_target, tmp_path / "a") as older:
        case = Decision(triage_agent, store=store)(message("synthetic, between")).id
        with _backups(db_target, tmp_path / "b") as newer:
            confirmation_lost(store, line, case)
            days_later(clock_override, 1)
            with restored_from(older[0], line.lane()) as first:
                assert ours(first).settle(first) == 1
                assert ours(first).status(first).state == "ok"
            with restored_from(newer[0], line.lane()) as second:
                assert ours(second).status(second).state == "erasures_pending"
                ours(second).recover(second)
                assert case not in live(second)["input"]


def test_an_erasure_between_a_renewals_two_seals_is_refused_and_the_journal_read(
    enrolled: Filled, line: Line, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From the first seal on nothing but the other is taken: neither an intent nor an end."""
    store, mine = enrolled.store, ours(enrolled.store)
    with restored_from(db_target, line.lane()) as other:
        theirs = ours(other)
        under_way = theirs._intent([("note", "synthetic")], requested("request"))
        theirs._put(1, [under_way])
        for _ in range(2):  # room for a renewal to gain
            gone = theirs._intent([("note", "synthetic")], requested("request"))
            theirs._put(1, [gone])
            assert theirs._end(1, [gone], "aborted", {})
        send = mine._send
        seals: list[int] = []

        def then_another(generation: int, batch: bytes) -> None:
            send(generation, batch)
            if not seals:
                seals.append(generation)
                with pytest.raises(JournalUnreachable):
                    other.erase_input(enrolled.case, erased_by="operator", reason="request")
                assert not theirs._end(1, [under_way], "aborted", {})

        monkeypatch.setattr(mine, "_send", then_another)
        monkeypatch.setattr(lane, "FULL", 1)
        assert mine.renew(store)
        assert mine.status(store) == lane.Status("ok", "", 2)
        assert enrolled.case in live(store)["input"]
        other.erase_input(enrolled.case, erased_by="operator", reason="request")
        assert theirs.status(store).state == "ok"


# The round's state after an erasure that was recorded and refused: a close is recorded once its
# report is made, with the round `closing`, as one that was cut is.
STILL = {"round": CLOSING, "input": "open"}


@pytest.mark.parametrize("what", ["round", "input"])
@pytest.mark.parametrize("how", ["renewed", "recovered"])
def test_a_refusal_during_a_renewal_is_never_made_later(
    what: str, how: str, enrolled: Filled, line: Line, db_target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Asked for just before the seal and refused after it, when the journal takes no word of
    it: the store's own is read, and the next generation says it was refused."""
    store, mine, before = enrolled.store, ours(enrolled.store), chain(enrolled.store)
    with restored_from(db_target, line.lane()) as other:
        theirs, put = ours(other), mine._put

        def then_sealed(generation: int, entries: Any) -> None:
            put(generation, entries)
            monkeypatch.setattr(mine, "_put", put)
            found = theirs.follow()
            assert found is not None
            theirs._seal(found)
            assert theirs.finish(other)  # it has its time to end: nothing is done of it yet
            assert theirs.status(other).detail == "sealed"

        with monkeypatch.context() as cut:
            cut.setattr(mine, "_put", then_sealed)
            cut.setattr(type(store), "_append_many", fails_with(StoreBusy("statement")))
            with pytest.raises(StoreBusy):
                by_hand(what)(enrolled)
            if how == "renewed":
                assert theirs.finish(other)
            else:
                assert theirs.recover(other).erased == 0
        assert theirs.status(other) == lane.Status("ok", "", 2)
    assert chain(store) == before
    assert enrolled.rounds.progress(enrolled.round)["state"] == STILL[what]
    assert enrolled.case in live(store)["input"]
    assert [state for state, _ in operations(line)] == ["aborted"]
    mine.settle(store)
    with store._db.snapshot() as db:
        assert not db.all("SELECT name FROM settings WHERE name LIKE ?", ("recovery.refused:%",))


@pytest.mark.parametrize("what", ["round", "input"])
def test_an_intent_kept_with_its_answers_lost_is_never_made_later(
    what: str, enrolled: Filled, line: Line, clock_override: Callable[..., None]
) -> None:
    """The person was told that nothing was erased, and nothing is."""
    store, before = enrolled.store, chain(enrolled.store)
    line.lost = lambda method: method == "POST"
    with pytest.raises(JournalUnreachable, match="Nothing was erased"):
        by_hand(what)(enrolled)
    line.lost = lambda _: False
    assert [state for state, _ in operations(line)] == ["open"]
    days_later(clock_override, 1)
    ours(store).settle(store)
    assert [state for state, _ in operations(line)] == ["aborted"]
    assert chain(store) == before and enrolled.case in live(store)["input"]
    assert enrolled.rounds.progress(enrolled.round)["state"] == STILL[what]


def test_a_refusal_the_journal_never_had_is_forgotten_once_it_cannot_arrive(
    enrolled: Filled,
    line: Line,
    clock_override: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, mine = enrolled.store, ours(enrolled.store)

    def kept() -> int:
        with store._db.snapshot() as db:
            return len(
                db.all("SELECT name FROM settings WHERE name LIKE ?", ("recovery.refused:%",))
            )

    with monkeypatch.context() as cut:
        cut.setattr(mine, "_send", fails_with(JournalUnreachable("synthetic")))
        with pytest.raises(JournalUnreachable):
            by_hand("input")(enrolled)
    mine.settle(store)
    assert kept() == 1  # a batch sent and not answered may still land
    days_later(clock_override, 1)
    mine.settle(store)
    assert kept() == 0 and operations(line) == []


def test_a_journal_others_write_to_meanwhile_is_read_and_is_not_altered(
    enrolled: Filled, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch lands after each reading of the marks: what they say is verified up to them."""
    by_hand("input")(enrolled)
    mine, another = line.lane(), line.lane()
    read = mine.custodian.lane

    def overtaken(deployment: str, generation: int, which: str, begin: int) -> bytes:
        one = another._intent([("note", "synthetic")], requested("request"))
        another._put(1, [one, lane._ending(one["operation"], journal.intent_digest(one),
                                           "aborted", {})])  # fmt: skip
        return read(deployment, generation, which, begin)

    monkeypatch.setattr(mine.custodian, "lane", overtaken)
    for _ in range(3):
        assert mine.status(enrolled.store).state == "ok"


def test_what_was_verified_of_a_lane_is_not_verified_again(
    enrolled: Filled, line: Line, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the batches that are new are, over the very bytes read before: changed, they are
    read again from the start, and refused."""
    mine, taken = line.lane(), []
    whole = journal._Lane.take

    def counted(self: Any, data: bytes) -> Any:
        taken.append(self.name)
        return whole(self, data)

    monkeypatch.setattr(journal._Lane, "take", counted)
    by_hand("input")(enrolled)
    first = mine.follow()
    assert first is not None and len(taken) == 3  # the start, an intent and its end
    by_hand("note" if enrolled.notes(enrolled.case) == [] else "round")(enrolled)
    taken.clear()
    second = mine.follow()
    assert second is not None and len(taken) == 2
    assert second == line.lane().follow()
    assert second.operations[: len(first.operations)] == first.operations
    (path,) = (tmp_path / "custodian").rglob("ordinary.jsonl")
    path.write_bytes(path.read_bytes().replace(b'"at":1', b'"at":2', 1))
    by_hand("held texts and arguments")(enrolled)
    with pytest.raises(journal.JournalRefused, match="signature"):
        mine.follow()
    with pytest.raises(journal.JournalRefused, match="signature"):
        mine.follow()


def test_an_acknowledgement_cut_after_the_enrolment_goes_on(
    enrolled: Filled, line: Line, tmp_path: Path
) -> None:
    """The custodian took the deployment on and has no entry of it: there is no journal yet."""
    store, fresh = enrolled.store, Line(tmp_path / "another").lane()
    lost = ("no_journal", "dr.synthetic")
    with pytest.MonkeyPatch.context() as cut:
        cut.setattr(fresh, "_send", fails_with(JournalUnreachable("synthetic")))
        with pytest.raises(JournalUnreachable):
            fresh.enrol(store, acknowledged=lost)
    unknown(store, fresh, "no_journal")
    with pytest.raises(MendariError, match="only an acknowledgement"):
        fresh.enrol(store)
    assert fresh.enrol(store, acknowledged=lost).state == "ok"
    found = fresh.follow()
    assert found is not None and len(found.acknowledged) == 1


@pytest.mark.parametrize("what", ERASED_AGAIN)
def test_an_erasure_is_made_within_its_time_or_not_at_all(
    what: str, enrolled: Filled, line: Line, clock_override: Callable[..., None]
) -> None:
    """A process held up between its intent and its write, a machine put to sleep say: by then a
    server may have made it, and what no backup is from before is reckoned from its intent."""
    mine, before, kept = ours(enrolled.store), chain(enrolled.store), live(enrolled.store)
    put = mine._put

    def then_asleep(generation: int, entries: Any) -> None:
        put(generation, entries)
        days_later(clock_override, 1)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(mine, "_put", then_asleep)
        with pytest.raises(JournalUnreachable, match="Nothing was erased"):
            by_hand(what)(enrolled)
    assert (chain(enrolled.store), live(enrolled.store)) == (before, kept)
    assert [state for state, _ in operations(line)] == ["aborted"]
    by_hand(what)(enrolled)
    assert live(enrolled.store) != kept


def test_a_rounds_report_takes_as_long_as_it_takes(
    enrolled: Filled, line: Line, db_target: str, clock_override: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """The bound is the erasure's, not its report's: a server that looks meanwhile finds nothing a
    stopped process left, and the person closes the round, with the resamples asked for."""
    from mendari.evals import written

    whole, asked = written.report, []
    with restored_from(db_target, line.lane()) as server:

        def slow(*args: Any, **given: Any) -> Any:
            asked.append(given["resamples"])
            if len(asked) == 1:
                days_later(clock_override, 1)
                ours(server).settle(server)
            return whole(*args, **given)

        monkeypatch.setattr(written, "report", slow)
        enrolled.rounds.close(enrolled.round, by="operator", resamples=2_500)
        assert ours(server).status(server).state == "ok"
    closed = [json.loads(one["payload"]) for one in chain(enrolled.store)
              if one["event"] == "written.round_closed"]  # fmt: skip
    assert [one["by"] for one in closed] == ["operator"] and asked == [2_500]
    assert operations(line) == [("committed", 1)] and not live(enrolled.store)["item"]


def test_a_refusal_is_said_where_the_store_cannot_keep_it(
    enrolled: Filled, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The driver's own error, as the store writes the refusal down, is not the caller's."""
    store, mine = enrolled.store, ours(enrolled.store)
    monkeypatch.setattr(type(store), "_append_many", fails_with(StoreBusy("statement")))
    monkeypatch.setattr(mine, "_end", lambda *_: False)
    monkeypatch.setattr(store._db, "unchained", fails_with(OSError("synthetic")))
    with pytest.raises(StoreBusy):
        store.erase_input(enrolled.case, erased_by="operator", reason="request")


def test_of_two_enrolments_at_once_one_says_the_other_was_first(
    filled: Filled, line: Line, db_target: str
) -> None:
    """Both read that the journal has no entry. One begins it; the other is told, and once more
    finds the store enrolled."""
    one, two = line.lane(), line.lane()
    with encrypted_store(db_target) as other, pytest.MonkeyPatch.context() as patch:
        send = one._send

        def after_the_other(generation: int, batch: bytes) -> None:
            assert two.enrol(other).state == "ok"
            send(generation, batch)

        patch.setattr(one, "_send", after_the_other)
        with pytest.raises(MendariError, match="another enrolment"):
            one.enrol(filled.store)
    assert one.enrol(filled.store) == lane.Status("ok", "", 1)


def test_a_store_put_back_as_it_is_enrolled_is_told_so(
    filled: Filled, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The event the journal began at is gone from it: no row is written, and the person is told."""
    mine = line.lane()
    mark = mine._mark

    def put_back(store: AuditStore, row: dict[str, Any], judged: lane._Judged) -> None:
        mark(store, row, replace(judged, head=f"1:{'0' * 64}"))  # another history's event

    with monkeypatch.context() as patch:
        patch.setattr(mine, "_mark", put_back)
        with pytest.raises(MendariError, match="put back"):
            mine.enrol(filled.store)
    assert mine.status(filled.store).state != "ok"
    assert mine.enrol(filled.store) == lane.Status("ok", "", 1)


# -- a journal that is not there, or not what it was ----------------------------------------------


def unknown(store: AuditStore, mine: ErasureLane | None, detail: str) -> None:
    assert lane.status_of(store, mine).detail == detail
    assert lane.status_of(store, mine).state == "erasures_unknown"
    if mine is not None:
        before = chain(store)
        with pytest.raises(ErasuresUnproven):
            mine.recover(store)
        assert chain(store) == before


def test_a_journal_that_cannot_be_read_is_never_no_erasures(
    enrolled: Filled, line: Line, tmp_path: Path
) -> None:
    by_hand("input")(enrolled)
    store, folder = enrolled.store, tmp_path / "custodian"
    unknown(store, None, "no_settings")
    with pytest.raises(JournalUnreachable):
        lane.unrecorded(store)
    unknown(store, Line(tmp_path / "another").lane(), "no_journal")
    unknown(store, line.lane(key=b"another-signing-seed-of-32-bytes"), "no_journal")
    unknown(store, line.lane(tag_key=b"another-tag-keys-seed-of-32-byte"), "tag_key")
    line.down = True
    unknown(store, line.lane(), "unreachable")
    line.down = False
    other = ErasureLane(HttpCustodian(ADDRESS, "x" * 40, client=line.client), KEY, TAG_KEY)
    unknown(store, other, "token")
    (held,) = folder.rglob("state.json")
    said = held.read_bytes()
    held.write_bytes(b"{}")  # the custodian answers, and cannot read its own
    unknown(store, line.lane(), "malformed")
    with pytest.raises(MendariError, match=r"refused \(malformed\)"):
        line.lane().enrol(store, acknowledged=("malformed", "dr.synthetic"))
    held.write_bytes(said)
    (path,) = folder.rglob("ordinary.jsonl")
    whole = path.read_bytes()
    lines = whole.splitlines(keepends=True)
    path.write_bytes(whole.replace(b'"at":1', b'"at":2', 1))
    unknown(store, line.lane(), "signature")
    path.write_bytes(b"".join(lines[:-1]))
    unknown(store, line.lane(), "unsealed")
    path.write_bytes(whole)
    assert line.lane().status(store).state == "ok"


def test_a_journal_lost_with_a_store_from_before_enrolment_is_no_fresh_start(
    db_target: str, tmp_path: Path, triage_agent: Agent, line: Line
) -> None:
    """Neither knows of a journal, and the settings say there is one: nothing is served, and
    nothing erased unrecorded, until a person enrols it or says what is lost."""
    with encrypted_store(db_target) as store:
        case = Decision(triage_agent, store=store)(message("synthetic")).id
        with _backups(db_target, tmp_path) as copies:
            store.recovery = line.lane()
            store.recovery.enrol(store)
            store.erase_input(case, erased_by="operator", reason="request")
            emptied = Line(tmp_path / "emptied")
            with restored_from(copies[0], emptied.lane()) as restored:
                unknown(restored, emptied.lane(), "not_enrolled")
                with pytest.raises(JournalUnreachable, match="not enrolled"):
                    restored.erase_input(case, erased_by="operator", reason="request")
                mine = ours(restored)
                said = mine.enrol(restored, acknowledged=("not_enrolled", "dr.synthetic"))
                assert said.state == "ok"


def test_a_journal_put_back_to_an_earlier_day_is_refused(
    enrolled: Filled, line: Line, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its own marks agree with it: the store's record of the generation is what knows."""
    import shutil

    folder, kept = tmp_path / "custodian", tmp_path / "kept"
    shutil.copytree(folder, kept)
    monkeypatch.setattr(lane, "FULL", 1)
    assert ours(enrolled.store).renew(enrolled.store)
    shutil.rmtree(folder)
    kept.rename(folder)
    unknown(enrolled.store, line.lane(), "journal_older")


def test_a_journal_put_back_within_its_generation_is_not_noticed(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path
) -> None:
    """A limit of a folder, which the guide says (a write-once custodian has none): what was
    erased since the copy is in no journal, and a backup from before it is served."""
    import shutil

    folder, kept = tmp_path / "custodian", tmp_path / "kept"
    shutil.copytree(folder, kept)
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        shutil.rmtree(folder)
        kept.rename(folder)
        assert line.lane().status(enrolled.store).state == "ok"
        with restored_from(copies[0], line.lane()) as restored:
            assert ours(restored).status(restored).state == "ok"
            assert enrolled.case in live(restored)["input"]


def test_a_person_ends_a_journal_that_is_lost(enrolled: Filled, line: Line, tmp_path: Path) -> None:
    fresh = Line(tmp_path / "another").lane()
    with pytest.raises(MendariError, match="only an acknowledgement"):
        fresh.enrol(enrolled.store)
    with pytest.raises(MendariError, match="recovered, not acknowledged"):
        line.lane().enrol(enrolled.store, acknowledged=("no_journal", "dr.synthetic"))
    assert fresh.enrol(enrolled.store, acknowledged=("no_journal", "dr.synthetic")).state == "ok"
    found = fresh.follow()
    assert found is not None
    (said,) = found.acknowledged
    assert said["state"] == "erasures_unknown" and "dr.synthetic" not in json.dumps(said)


@pytest.mark.parametrize("key", [KEY, b"synthetic-journal-signing-seed-2"], ids=["kept", "new"])
def test_a_backup_from_before_another_custodian_is_recovered(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path, key: bytes
) -> None:
    """The way out of a custodian that is gone, with its keys or without them: the journal there is
    now has what was erased since, and says of a backup from before it that it has no more."""
    another = Line(tmp_path / "another")
    end = chain(enrolled.store)[-1]
    lost = ("no_journal", "dr.synthetic")
    with _backups(db_target, tmp_path) as copies:
        by_hand("note")(enrolled)  # only the journal that is lost has this one
        mine = enrolled.store.recovery = another.lane(key=key)
        unknown(enrolled.store, mine, "no_journal")
        assert mine.enrol(enrolled.store, acknowledged=lost).state == "ok"
        by_hand("input")(enrolled)
        with restored_from(copies[0], another.lane(key=key)) as restored:
            again = ours(restored)
            if key != KEY:
                unknown(restored, again, "another_deployment")
                with pytest.raises(ErasuresUnproven):
                    again.recover(restored)
                said = again.enrol(restored, acknowledged=("another_deployment", "dr.synthetic"))
                assert said.detail == "generation"
                found = again.follow()
                assert found is not None and len(found.acknowledged) == 2
            assert again.status(restored).state == "erasures_pending"
            assert again.begun_after(restored) is True
            assert again.recover(restored).status.state == "ok"
            assert enrolled.case not in live(restored)["input"]
            assert again.begun_after(restored, f"{end['seq']}:{end['hash']}") is True


@pytest.mark.parametrize("how", ["applied", "served"])
def test_a_backup_of_a_lost_journals_later_generation_is_recovered(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path, how: str,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    """The journal of the same keys begins at 1 again, and the backup's row says 3: that is the
    lost one's number. No journal has what was erased between the two, so no server serves the
    backup, whatever the new one has against it, until a person was told."""
    encrypt_mode(monkeypatch)
    store, another = enrolled.store, Line(tmp_path / "another")
    monkeypatch.setattr(lane, "configured", another.lane)
    for _ in range(2):
        found = ours(store).follow()
        assert found is not None and ours(store)._next(store, found)
    end = chain(store)[-1]
    with _backups(db_target, tmp_path) as copies:
        by_hand("note")(enrolled)  # only the journal that is lost has this one
        store.recovery = another.lane()
        lost = ("no_journal", "dr.synthetic")
        assert ours(store).enrol(store, acknowledged=lost).state == "ok"
        if how == "applied":
            by_hand("input")(enrolled)
        copy = str(copies[0])
        with restored_from(copy, another.lane()) as restored:
            guard = ErasureGuard(restored, ours(restored))
            assert guard.refusal() == "erasures_pending"
            command = ["recovery", "erasures", "--db", copy]
            assert main([*command, "--apply"]) == 0
            assert "journal begun after the backup" in capsys.readouterr().out
            assert (enrolled.case in live(restored)["input"]) is (how == "served")
            assert main([*command, "--check", "--anchor", f"{end['seq']}:{end['hash']}"]) == 0
            assert "journal begun after the backup" in capsys.readouterr().out
            assert ErasureGuard(restored, another.lane()).refusal() is None


def test_a_backup_of_a_lost_journals_same_generation_is_not_taken_for_the_new_ones(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path, triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    """The same keys, the same number and an event both have: the older backup, recovered with
    nothing to erase, began the new journal's generation 2 at an event the later one has too. That
    one's row says 2 of the lost journal, and it holds what the new one says was erased."""
    encrypt_mode(monkeypatch)
    store, another = enrolled.store, Line(tmp_path / "another")
    monkeypatch.setattr(lane, "configured", another.lane)
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    with _backups(db_target, tmp_path / "one") as older:
        case = Decision(triage_agent, store=store)(message("synthetic")).id
        found = ours(store).follow()
        assert found is not None and ours(store)._next(store, found)
        end = chain(store)[-1]
        with _backups(db_target, tmp_path / "two") as later:
            store.recovery = another.lane()
            lost = ("no_journal", "dr.synthetic")
            assert ours(store).enrol(store, acknowledged=lost).state == "ok"
            store.erase_input(case, erased_by="operator", reason="request")
            for copy in (str(older[0]), str(later[0])):
                command = ["recovery", "erasures", "--db", copy]
                assert main([*command, "--check"]) == 1
                assert "journal begun after the backup" in capsys.readouterr().out
                with restored_from(copy, another.lane()) as restored:
                    assert ErasureGuard(restored, ours(restored)).refusal() == "erasures_pending"
                assert main([*command, "--apply"]) == 0
                capsys.readouterr()
            with restored_from(copy, another.lane()) as restored:
                assert case not in live(restored)["input"]
                assert ErasureGuard(restored, ours(restored)).refusal() is None
            # As a site's restore asks last, whatever event a generation began at.
            assert main([*command, "--check", "--anchor", f"{end['seq']}:{end['hash']}"]) == 0
            assert "journal begun after the backup" in capsys.readouterr().out


def test_the_commands_enrol_check_recover_and_acknowledge(
    filled: Filled, line: Line, db_target: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    """The journal alone, with no database kept: `--from` is not asked for."""
    now: list[ErasureLane | None] = [line.lane()]
    monkeypatch.setattr(lane, "configured", lambda: now[0])
    encrypt_mode(monkeypatch)

    def ran(*command: str) -> tuple[int, str]:
        capsys.readouterr()
        code = main(["recovery", *command])
        said = capsys.readouterr()
        return code, said.out + said.err

    def shown(*command: str) -> tuple[int, dict[str, Any]]:
        code, said = ran("erasures", *command, "--json")
        return code, json.loads(said)

    code, said = ran("erasures", "--check", "--db", db_target)
    assert code == 1 and "recovery journal: erasures_unknown (not_enrolled)" in said
    code, said = ran("erasures", "--apply", "--db", db_target)
    assert code == 1 and "mendari recovery enrol" in said
    journal_set, now[0] = now[0], None
    assert ran("erasures", "--check", "--db", db_target)[0] == 1  # no journal, and no --from
    now[0] = journal_set
    assert "generation 1" in ran("enrol", "--db", db_target)[1]
    with _backups(db_target, tmp_path) as copies:
        filled.store.recovery = line.lane()
        by_hand("input")(filled)
        copy = str(copies[0])
        code, found = shown("--check", "--db", copy)
        assert code == 1 and found["journal"]["state"] == "erasures_pending"
        code, found = shown("--apply", "--db", copy)
        assert (code, found["journal"]["state"], found["erased_again"]) == (0, "ok", 2)
        assert shown("--check", "--db", copy)[0] == 0
        assert "recovery journal: ok" in ran("erasures", "--check", "--db", copy)[1]
        code, found = shown("--apply", "--db", copy)
        assert (code, found["erased_again"]) == (0, 0)

        now[0] = None
        code, found = shown("--check", "--db", copy)
        assert code == 1 and found["journal"]["detail"] == "no_settings"
        erase = ["notes", "erase", "--db", copy, "--id", "n-1", "--reason", "request"]
        assert main([*erase, "--by", "operator"]) == 1
        assert "MENDARI_RECOVERY_CUSTODIAN" in capsys.readouterr().err

        now[0] = Line(tmp_path / "another").lane()
        lost = ("erasures", "--db", copy, "--acknowledge")
        assert ran(*lost, "unreachable", "--by", "dr.synthetic")[0] == 1
        assert ran(*lost, "no_journal")[0] == 1  # by whom
        assert ran(*lost, "no_journal", "--by", "dr.synthetic")[0] == 0
        assert shown("--check", "--db", copy)[1]["journal"] == {
            "state": "ok", "detail": "", "generation": 1
        }  # fmt: skip


def test_a_backup_from_before_the_journal_was_begun_is_said_to_be(
    filled: Filled, line: Line, db_target: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    """What was erased between the backup and the enrolment is in no journal: the recovered copy
    still has it, and the command that recovers it says so, as does each that is told where the
    backup ended. Not for good: a later backup of that history lacks nothing the journal has not."""
    encrypt_mode(monkeypatch)

    def begun_after(*command: str) -> bool | None:
        capsys.readouterr()
        main(["recovery", "erasures", *command, "--json"])
        said: bool | None = json.loads(capsys.readouterr().out)["journal_begun_after_backup"]
        return said

    def end(store: AuditStore) -> str:
        last = chain(store)[-1]
        return f"{last['seq']}:{last['hash']}"

    store = filled.store
    for name in ("before", "after", "later"):
        (tmp_path / name).mkdir()
    with _backups(db_target, tmp_path / "before") as older:
        oldest = end(store)
        store.erase_input(filled.case, erased_by="operator", reason="request")
        monkeypatch.setattr(lane, "configured", line.lane)
        store.recovery = line.lane()
        store.recovery.enrol(store)
        newest = end(store)
        with _backups(db_target, tmp_path / "after") as newer:
            by_hand("round")(filled)
            for copies, at, missing in ((newer, newest, False), (older, oldest, True)):
                copy = str(copies[0])
                assert begun_after("--check", "--db", copy) is missing
                assert begun_after("--apply", "--db", copy) is missing
                assert begun_after("--check", "--db", copy, "--anchor", at) is missing
                # One that ends before the journal's first event, whatever it has since.
                assert begun_after("--check", "--db", copy, "--anchor", "0:-")
                with restored_from(copy, line.lane()) as restored:
                    assert (filled.case in live(restored)["input"]) is missing
                assert not begun_after("--check", "--db", copy)
            with restored_from(older[0], line.lane()) as restored:
                restored.erase_input(filled.case, erased_by="operator", reason="request")
                made = end(restored)
                with _backups(older[0], tmp_path / "later") as last:
                    restored.erase_input(filled.letter, erased_by="operator", reason="request")
                    copy = str(last[0])
                    assert begun_after("--apply", "--db", copy) is False
                    assert begun_after("--check", "--db", copy, "--anchor", made) is False


def test_an_older_generation_nobody_can_read_stops_no_command(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    """Only the current one says what the store lacks. An older one can say whether the journal was
    begun before a backup: where it cannot be read, that is said, and nothing else fails."""
    encrypt_mode(monkeypatch)
    monkeypatch.setattr(lane, "configured", line.lane)
    monkeypatch.setattr(lane, "FULL", 1)

    def ran(*command: str) -> tuple[int, dict[str, Any]]:
        capsys.readouterr()
        code = main(["recovery", "erasures", *command, "--json"])
        return code, json.loads(capsys.readouterr().out)

    store = enrolled.store
    with _backups(db_target, tmp_path) as copies:
        for what in ("note", "input"):
            by_hand(what)(enrolled)
            assert ours(store).renew(store)
        (path,) = (tmp_path / "custodian").glob("*/00000001/ordinary.jsonl")
        path.write_bytes(path.read_bytes()[:-40])
        for how in ("--check", "--apply"):
            code, said = ran(how, "--db", db_target)
            assert code == 0 and said["journal_begun_after_backup"] is False
        copy = str(copies[0])
        code, said = ran("--check", "--db", copy)
        assert code == 1 and said["journal_begun_after_backup"] is None
        code, said = ran("--apply", "--db", copy)
        assert code == 0 and said["journal_begun_after_backup"] is None
        check = ["recovery", "erasures", "--check", "--db", copy]
        assert main([*check, "--anchor", "1:" + "0" * 64]) == 0
        assert "cannot be told whether the journal was begun" in capsys.readouterr().out


@pytest.mark.parametrize("what", TARGETS)
def test_an_enrolled_store_is_erased_from_by_no_process_that_has_no_journal(
    filled: Filled, line: Line, db_target: str, what: str
) -> None:
    """One that was running before the enrolment has read that there is none."""
    assert filled.store.recovery is None
    with encrypted_store(db_target) as another:
        another.recovery = line.lane()
        assert another.recovery.enrol(another).state == "ok"
    before, kept = chain(filled.store), live(filled.store)
    with pytest.raises(JournalUnreachable, match="MENDARI_RECOVERY_CUSTODIAN"):
        by_hand(what)(filled)
    assert (chain(filled.store), live(filled.store)) == (before, kept)
    assert operations(line) == []


def test_an_enrolment_with_erasures_made_beside_it_is_refused(
    filled: Filled, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its journal has the event it began at, and not what another process erased after: cut
    there, and gone on with later, it would say that nothing is missing."""
    store, mine = filled.store, line.lane()
    with monkeypatch.context() as patch:
        patch.setattr(ErasureLane, "_mark", fails_with(StoreBusy("lock")))
        with pytest.raises(StoreBusy):
            mine.enrol(store)
    by_hand("input")(filled)
    with pytest.raises(MendariError, match="erased since this journal was begun"):
        mine.enrol(store)
    assert lane.status_of(store, None).state == "off"
    again = line.lane(key=b"another-signing-seed-of-32-bytes")
    assert again.enrol(store).state == "ok"


def test_a_copy_recovered_takes_the_journal_and_the_original_takes_it_back(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    encrypt_mode(monkeypatch)
    monkeypatch.setattr(lane, "configured", line.lane)
    store = enrolled.store
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        assert main(["recovery", "erasures", "--apply", "--db", str(copies[0])]) == 0
        assert "any other copy of it is refused" in capsys.readouterr().out
        assert ours(store).status(store) == lane.Status("erasures_pending", "generation", 2)
        before = chain(store)
        done = ours(store).recover(store)
        assert (done.status.state, done.erased, done.generation) == ("ok", 0, 3)
        assert chain(store) == before


def test_engines_whose_clocks_are_apart_lose_no_erasure(
    enrolled: Filled, line: Line, db_target: str, clock_override: Callable[..., None]
) -> None:
    """A limit the guide states: one that is further ahead than an erasure may take makes another's
    for it. It is made once, and the first is told that nothing is left."""
    store, ahead = enrolled.store, [0]
    clock_override(utc=lambda: datetime.now(UTC) + timedelta(seconds=ahead[0]))
    mine = ours(store)
    put = mine._put

    def then_another(generation: int, entries: Any) -> None:
        put(generation, entries)
        mine._put = put  # type: ignore[method-assign]
        ahead[0] = lane.ERASE_PREPARED_S + 10
        with restored_from(db_target, line.lane()) as other:
            assert ours(other).settle(other) == 1
        ahead[0] = 0

    mine._put = then_another  # type: ignore[method-assign]
    with pytest.raises(NoteError, match="keeps no input"):
        store.erase_input(enrolled.case, erased_by="operator", reason="request")
    made = [e for e in chain(store) if e["event"] == "input.erased"]
    assert len(made) == 1 and enrolled.case not in live(store)["input"]
    assert line.lane().status(store).state == "ok"


@pytest.mark.parametrize(
    "status, body",
    [(404, b"404 page not found"), (200, b"<html>welcome</html>"), (204, b""), (409, b""),
     (410, b""), (422, b'{"error":"malformed"}'), (401, b""), (502, b"")],
)  # fmt: skip
def test_an_answer_that_is_not_the_custodians_says_nothing_of_the_journal(
    enrolled: Filled, line: Line, status: int, body: bytes
) -> None:
    """A proxy before it, or another service at its address."""
    store, before = enrolled.store, chain(enrolled.store)
    line.instead = status, body
    unknown(store, line.lane(), "unreachable")
    with pytest.raises(JournalUnreachable):
        store.erase_input(enrolled.case, erased_by="operator", reason="request")
    for asked in (
        lambda: ours(store).custodian.enrol(line.kept.trusted(ours(store).deployment) or b""),
        lambda: ours(store).custodian.append("0" * 32, 1, b"x"),
        lambda: ours(store).custodian.lane("0" * 32, 1, "ordinary"),
    ):
        with pytest.raises(JournalUnreachable):
            asked()
    line.instead = None
    assert chain(store) == before and line.lane().status(store).state == "ok"


@pytest.mark.parametrize("backup", ["enrolled", "older"])
@pytest.mark.parametrize("cut", [False, True], ids=["whole", "cut"])
def test_the_sites_restore_accepts_what_the_journal_alone_knew(
    backup: str, cut: bool, filled: Filled, line: Line, db_target: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """A new machine: the database the restore replaced is another store's, and says nothing.
    The backup may be from before the enrolment, and the journal's step may be cut once the
    erasures are made: the restore is resumed, and comes to it again."""
    enrolled, restore = filled, site_scripts(tmp_path, monkeypatch)
    enrolled.store.recovery = line.lane()
    if backup == "enrolled":
        ours(enrolled.store).enrol(enrolled.store)
    with _backups(db_target, tmp_path) as copies:
        if backup == "older":
            ours(enrolled.store).enrol(enrolled.store)
        for what in ("input", "round"):
            by_hand(what)(enrolled)
        with (
            AuditStore(tmp_path / "another.db") as other,
            restored_from(copies[0], line.lane()) as restored,
        ):
            other.hold_automation(
                org=None, agent_id=None, agent_digest=None, reason="r", set_by="operator"
            )
            plan, marks = site_plan(restore, restored)
            restored.reopen_log(plan.origin, by="operator", engines_stopped=True)
            hold = {"org": None, "agent_id": None, "agent_digest": None}
            restored.hold_automation(**hold, reason=restore["REASON"], set_by="operator")
            restored.end_sessions("all", ended_by="operator", reason=restore["REASON"])

            def step() -> str:
                with restored._db.snapshot() as db:
                    return str(
                        restore["next_step"](db, plan, marks, plan.final_log, other._db.snapshot)[0]
                    )

            assert step() == "checkpoint"
            if cut:
                again = erasures.apply

                def then_down(*args: Any, **given: Any) -> Any:
                    made = again(*args, **given)
                    line.down = True
                    return made

                with monkeypatch.context() as patch:
                    patch.setattr(erasures, "apply", then_down)
                    with pytest.raises(JournalUnreachable):
                        ours(restored).recover(restored)
                line.down = False
                assert step() == "checkpoint"
            assert ours(restored).recover(restored).erased == (0 if cut else 2)
            assert live(restored) == live(enrolled.store)
            assert step() == "checkpoint"
            assert restored.record_checkpoint()["ok"]
            assert step() == "ready"
            (note,) = enrolled.notes(enrolled.letter)[:1]
            restored.erase_note(note, erased_by="operator", reason="request")
            with pytest.raises(restore["Refused"], match="unexpected event"):
                step()


def test_a_torn_copy_is_not_trusted(enrolled: Filled, line: Line) -> None:
    store = enrolled.store
    if store.path is None:
        pytest.skip("a file copied while it is written is SQLite's")
    import sqlite3

    with sqlite3.connect(store.path) as raw:
        raw.execute("DROP TRIGGER IF EXISTS audit_events_append_only")
        for (name,) in raw.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'"):
            raw.execute(f"DROP TRIGGER {name}")
        last = raw.execute("SELECT MAX(seq) FROM audit_events").fetchone()[0]
        raw.execute("UPDATE audit_events SET hash = ? WHERE seq = ?", ("0" * 64, last - 1))
    unknown(store, line.lane(), "chain")


# -- the custodian --------------------------------------------------------------------------------


def test_a_custodian_stopped_mid_batch_keeps_whole_ones_alone(
    enrolled: Filled, line: Line, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the disk before its state says so: a whole batch is taken in, a part of one cut off."""
    (path,) = (tmp_path / "custodian").rglob("ordinary.jsonl")
    write = FolderCustodian._write
    monkeypatch.setattr(FolderCustodian, "_write", lambda *_: (_ for _ in ()).throw(OSError()))
    with pytest.raises(JournalUnreachable):
        by_hand("input")(enrolled)
    monkeypatch.setattr(FolderCustodian, "_write", write)
    assert operations(line) == [("open", 2)]
    whole = path.read_bytes()
    with path.open("ab") as out:
        out.write(whole.splitlines(keepends=True)[-1][:100])
    assert operations(line) == [("open", 2)]
    assert path.read_bytes() == whole


def test_the_custodian_takes_a_batch_only_where_its_lane_ends(enrolled: Filled, line: Line) -> None:
    mine = line.lane()
    held = mine._held()
    assert held is not None
    entry = mine._intent([("note", "synthetic")], requested("request"))
    batch = mine._batch(held, "ordinary", 1, [entry])
    other = mine._batch(
        held, "ordinary", 1, [mine._intent([("note", "another")], requested("request"))]
    )
    mine._send(1, batch)
    mine._send(1, batch)
    with pytest.raises(Moved):
        mine._send(1, other)
    with pytest.raises(Moved):
        mine._send(2, other)
    forged = line.lane(key=b"another-signing-seed-of-32-bytes")
    with pytest.raises(journal.JournalRefused):
        line.kept.append(mine.deployment, 1, forged._batch(held, "ordinary", 1, [entry]))
    end = {"type": "committed", "operation": entry["operation"], "payload": {
        "intent": journal.intent_digest(entry), "witness": "state:" + "0" * 64}}  # fmt: skip
    mine._put(1, [end])
    from mendari.core.recovery.custodian import Ended

    with pytest.raises(Ended):
        mine._put(1, [end])
    assert mine.follow() is not None


def test_the_service_asks_for_its_token_and_repeats_nothing(line: Line, tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    from mendari.server.custodian import custodian_app
    from tests.support.recovery_custodian import TOKEN

    with pytest.raises(ValueError, match="32"):
        custodian_app(line.kept, token="short")
    client = TestClient(custodian_app(line.kept, token=TOKEN))
    known = {"Authorization": f"Bearer {TOKEN}"}
    one = "0" * 32
    for method, path in (("GET", f"/v1/{one}/latest/trusted"), ("PUT", f"/v1/{one}"),
                         ("POST", f"/v1/{one}/1")):  # fmt: skip
        assert client.request(method, path).status_code == 401
    assert client.get("/live").text == "ok"
    assert client.get(f"/v1/{one}/latest/trusted", headers=known).status_code == 404
    for path in (
        f"/v1/{one}/x/trusted",
        f"/v1/{one}/1/ordinary",
        f"/v1/{one}/1/ordinary?from=-1",
        "/v1/..%2f..%2fetc/1/ordinary",
    ):
        assert client.get(path, headers=known).status_code in (404, 422)
    said = client.put(f"/v1/{one}", headers=known, content=b"synthetic-canary")
    assert (said.status_code, said.json()) == (422, {"error": "malformed"})
    long = client.post(f"/v1/{one}/1", headers=known, content=io.BytesIO(b"x" * (1 << 19)))
    assert long.status_code == 413
    assert client.delete(f"/v1/{one}/1", headers=known).status_code == 405


def test_the_command_serves_the_journals_over_tls(enrolled: Filled, tmp_path: Path) -> None:
    """`mendari recovery custodian` in a process of its own, reached as a deployment reaches it:
    over TLS, checked against the authority given. What one process kept the next one holds."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    made = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    certificate, private = tmp_path / "cert.pem", tmp_path / "key.pem"
    certificate.write_bytes(made.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    folder, port = tmp_path / "journals", free_port()
    folder.mkdir()
    command = [
        sys.executable, "-m", "mendari.cli", "recovery", "custodian", "--folder", str(folder),
        "--host", "127.0.0.1", "--port", str(port), "--cert", str(certificate),
        "--key", str(private),
    ]  # fmt: skip
    environment = measured(
        {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "MENDARI_RECOVERY_TOKEN": TOKEN}
    )

    def reached(authority: str | None, token: str = TOKEN) -> ErasureLane:
        address = f"https://localhost:{port}"
        return ErasureLane(HttpCustodian(address, token, authority=authority), KEY, TAG_KEY)

    @contextmanager
    def serving() -> Iterator[ErasureLane]:
        with subprocess.Popen(command, env=environment, cwd=tmp_path) as child:
            try:
                mine = reached(certificate.read_text())
                while True:
                    assert child.poll() is None, "the custodian ended"
                    try:
                        mine.custodian.trusted(mine.deployment, None)
                        break
                    except JournalUnreachable:
                        time.sleep(0.05)
                yield mine
                assert isinstance(mine.custodian, HttpCustodian)
                mine.custodian._client.close()  # else the stop waits for its connection
            finally:
                child.terminate()
                child.wait()

    store = enrolled.store
    with serving() as mine:
        for wrong in (reached(None), reached(certificate.read_text(), "x" * 40)):
            with pytest.raises(JournalUnreachable):
                wrong.custodian.trusted(wrong.deployment, None)
        assert mine.enrol(store, acknowledged=("no_journal", "dr.synthetic")).state == "ok"
        store.recovery = mine
        store.erase_input(enrolled.case, erased_by="operator", reason="request")
    with serving() as again:
        assert again.status(store).state == "ok"
        found = again.follow()
        assert found is not None and [one.state for one in found.operations] == ["committed"]


def test_erasures_asked_for_at_once_are_all_made_and_confirmed(
    enrolled: Filled, line: Line, triage_agent: Agent
) -> None:
    """Each reads the lane's end and appends there, and only the first of those that read one end
    is taken. The custodian takes a while, as over a network."""
    store = enrolled.store
    decide = Decision(triage_agent, store=store)
    cases = [decide(message(f"synthetic {n}")).id for n in range(32)]

    class Far(FolderCustodian):
        def trusted(self, *asked: Any) -> bytes | None:
            time.sleep(0.005)
            return super().trusted(*asked)

    mine = store.recovery = ErasureLane(Far(line.kept.folder), KEY, TAG_KEY)
    together = threading.Barrier(16)
    failed: list[BaseException] = []

    def erase(own: list[str]) -> None:
        together.wait()
        for case in own:
            try:
                store.erase_input(case, erased_by="operator", reason="request")
            except MendariError as error:
                failed.append(error)

    workers = [threading.Thread(target=erase, args=(cases[n::16],)) for n in range(16)]
    for one in workers:
        one.start()
    for one in workers:
        one.join()
    assert not failed
    assert operations(line) == [("committed", 1)] * 32 and mine.status(store).state == "ok"


def test_a_connection_is_not_used_as_the_custodian_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The service closes one that was idle, and a question sent on it then is lost: ours is left
    well before."""
    assert custodian.IDLE_S + custodian.TIMEOUT_S < custodian.SERVICE_IDLE_S
    monkeypatch.setattr(custodian, "IDLE_S", 0.1)
    connections = set()

    class Held(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            connections.add(self.client_address)
            self.send_response(200)
            self.send_header("Content-Length", "1")
            self.send_header(*custodian.SIGN)
            self.end_headers()
            self.wfile.write(b"x")

        def log_message(self, *_: Any) -> None: ...

    with ThreadingHTTPServer(("127.0.0.1", 0), Held) as served:
        threading.Thread(target=served.serve_forever, daemon=True).start()
        reached = HttpCustodian(f"http://127.0.0.1:{served.server_port}", TOKEN)
        assert reached.trusted("0" * 32) == b"x"
        assert reached.trusted("0" * 32) == b"x"
        assert len(connections) == 1
        time.sleep(0.3)
        assert reached.trusted("0" * 32) == b"x"
        assert len(connections) == 2
        reached._client.close()
        served.shutdown()


@pytest.mark.parametrize("status", [200, 422])
def test_an_answer_that_never_ends_is_left(
    clock_override: Callable[..., None], status: int
) -> None:
    now = [0.0]
    clock_override(monotonic=lambda: now[0])

    def dripped() -> Iterator[bytes]:
        while now[0] < 10 * custodian.WITHIN_S:
            now[0] += 1.0
            yield b" "

    def answer(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=[custodian.SIGN], content=dripped())

    with (
        httpx.Client(transport=httpx.MockTransport(answer)) as client,
        pytest.raises(JournalUnreachable, match="took too long"),
    ):
        HttpCustodian(ADDRESS, TOKEN, client=client).trusted("0" * 32)
    assert now[0] <= custodian.WITHIN_S + 1


def test_a_long_journal_over_a_slow_link_is_read(
    enrolled: Filled, line: Line, clock_override: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """No answer takes longer than `WITHIN_S`, and the whole lane takes as many as it needs."""
    for what in ("note", "input", "round"):
        by_hand(what)(enrolled)
    whole = line.lane().follow()
    assert whole is not None
    monkeypatch.setattr(custodian, "PART_BYTES", 1000)
    now, answers, direct = [0.0], [], line.client

    def slowly(request: httpx.Request) -> httpx.Response:
        said = direct.send(request)
        answers.append(len(said.content))

        def dripped() -> Iterator[bytes]:
            for at in range(0, len(said.content), 50):
                now[0] += 1.0  # 50 bytes a second: 20 s a part
                yield said.content[at : at + 50]

        return httpx.Response(said.status_code, headers=[custodian.SIGN], content=dripped())

    clock_override(monotonic=lambda: now[0])
    with httpx.Client(transport=httpx.MockTransport(slowly)) as client:
        line.client = client
        found = line.lane().follow()
    assert found is not None and found.operations == whole.operations
    assert now[0] > 2 * custodian.WITHIN_S and answers.count(1000) >= 3
    monkeypatch.setattr(lane, "MAX_LANE_BYTES", 2000)
    line.client = direct
    with pytest.raises(JournalUnreachable, match="too long"):
        line.lane().follow()


@pytest.mark.parametrize(
    "url",
    ["http://custodian.example", "https://localhost:8443", "https://127.0.0.1", "https://[::1]",
     "https://a.localhost", "https://0.0.0.0", "https://u:p@custodian.example",
     "https://custodian.example/path", "https://custodian.example?x=1", "", "https://x:port"],
)  # fmt: skip
def test_this_machine_is_no_custodian(url: str) -> None:
    with pytest.raises(MendariError, match="another machine"):
        custodian_url(url)


def test_the_settings_are_set_together(monkeypatch: pytest.MonkeyPatch) -> None:
    import base64

    given = {
        "MENDARI_RECOVERY_CUSTODIAN": "https://custodian.example:8443/",
        "MENDARI_RECOVERY_TOKEN": "t" * 40,
        "MENDARI_RECOVERY_KEY": base64.b64encode(KEY).decode(),
        "MENDARI_RECOVERY_TAG_KEY": base64.b64encode(TAG_KEY).decode(),
    }
    for name in (*given, "MENDARI_LOG_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert lane.configured() is None
    for name, value in given.items():
        monkeypatch.setenv(name, value)
        if name != "MENDARI_RECOVERY_TAG_KEY":
            with pytest.raises(MendariError, match="set together"):
                lane.configured()
    made = lane.configured()
    assert made is not None and "synthetic" not in repr(made)
    monkeypatch.setenv("MENDARI_RECOVERY_TAG_KEY", given["MENDARI_RECOVERY_KEY"])
    with pytest.raises(MendariError, match="two different keys"):
        lane.configured()


def test_a_store_with_no_journal_asks_nothing_of_one(
    db_target: str, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    with encrypted_store(db_target) as store:
        case = Decision(triage_agent, store=store)(message("synthetic")).id
        snapshots: list[bool] = []
        whole = store._db.snapshot

        def counted(**given: bool) -> Any:
            snapshots.append(True)
            return whole(**given)

        monkeypatch.setattr(store._db, "snapshot", counted)
        store.erase_input(case, erased_by="operator", reason="request")
        assert not snapshots
        monkeypatch.undo()
        assert lane.status_of(store, None).state == "off"
        with store._db.snapshot() as db:
            assert db.one("SELECT name FROM settings WHERE name = ?", (ENROLMENT,)) is None
        assert RESTORE_ID not in json.dumps([e["payload"] for e in chain(store)])


def test_the_guide_gives_a_slow_link_the_time_the_code_does() -> None:
    guide = Path(__file__).parents[1] / "docs" / "guides" / "install-at-your-site.md"
    assert f"in parts of 1 MiB with {custodian.WITHIN_S:.0f} s for each" in guide.read_text("utf-8")
