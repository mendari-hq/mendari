# SPDX-License-Identifier: Apache-2.0
"""The recovery journal's erasures (ADR-0042, layer 3): written before an erasure commits, read
after a restore that kept no database. Each store is real, on SQLite and Postgres; each restore
is a real backup put back; the custodian is the service itself, over a folder. Synthetic data."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from mendari import Agent, AuditStore, Decision, load_agent
from mendari.cli import main
from mendari.core.recovery import journal, lane
from mendari.core.recovery.custodian import FolderCustodian, HttpCustodian, Moved, custodian_url
from mendari.core.recovery.lane import ErasureLane
from mendari.core.recovery.records import ENROLMENT, RESTORE_ID
from mendari.core.written import CLOSED, WrittenStore
from mendari.errors import (
    ErasuresUnproven,
    ErasureUnconfirmed,
    JournalUnreachable,
    MendariError,
    NoteError,
    StoreBusy,
)
from tests.conftest import encrypt_mode, encrypted_store, message
from tests.support.child_env import measured
from tests.support.recovery_custodian import KEY, TAG_KEY, TOKEN, Line
from tests.test_cds_open_mode import free_port
from tests.test_data_lifetime_media import _backups
from tests.test_erasure_restore import (
    ERASED_AGAIN,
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
            other.recovery = None
            other.erase_note(note, erased_by="someone", reason="error")

    monkeypatch.setattr(mine, "_put", first)
    with pytest.raises(NoteError, match="to erase"):
        store.erase_note(note, erased_by="operator", reason="request")
    assert operations(line) == [("aborted", 1)]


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
        stops(patch, ours(store), 1)
        with pytest.raises(Stop):
            store.erase_input(enrolled.case, erased_by="operator", reason="request")
    assert operations(line)[-1][0] == "open" and enrolled.case not in live(store)["input"]
    clock_override(utc=lambda: datetime.now(UTC) + timedelta(seconds=lane.ERASE_PREPARED_S + 1))
    assert ours(store).settle(store) == 1
    assert {state for state, _ in operations(line)} == {"committed"}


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


def test_what_no_backup_is_from_before_is_carried_no_further(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path,
    clock_override: Callable[..., None],
) -> None:  # fmt: skip
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        clock_override(utc=lambda: datetime.now(UTC) + timedelta(days=9))
        by_hand("round")(enrolled)
        with restored_from(copies[0], line.lane(days=7)) as restored:
            ours(restored).recover(restored)
            assert live(restored) == live(enrolled.store)  # all is made again, carried or not
    assert operations(line) == [("committed", 1)]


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
    (path,) = folder.rglob("ordinary.jsonl")
    whole = path.read_bytes()
    lines = whole.splitlines(keepends=True)
    path.write_bytes(whole.replace(b'"at":1', b'"at":2', 1))
    unknown(store, line.lane(), "signature")
    path.write_bytes(b"".join(lines[:-1]))
    unknown(store, line.lane(), "unsealed")
    path.write_bytes(whole)
    assert line.lane().status(store).state == "ok"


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
    assert code == 0 and "recovery journal: off (not_enrolled)" in said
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


def test_the_sites_restore_accepts_what_the_journal_alone_knew(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new machine: the database the restore replaced is another store's, and says nothing."""
    restore = site_scripts(tmp_path, monkeypatch)
    with _backups(db_target, tmp_path) as copies:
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
            assert ours(restored).recover(restored).erased == 2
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
    from mendari.core.recovery.records import requested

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
    for path in (f"/v1/{one}/x/trusted", f"/v1/{one}/1/ordinary", "/v1/..%2f..%2fetc/1/ordinary"):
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
