# SPDX-License-Identifier: Apache-2.0
"""An erasure made after a backup, once that backup is restored (ADR-0042, the first source: the
database a restore kept). Each restore is a real one: SQLite's backup API and a copy of the
files, `pg_dump` and `pg_restore`. Synthetic data, sealed under keys made for the tests."""

from __future__ import annotations

import json
import runpy
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from mendari import Agent, AuditStore, Decision, load_agent
from mendari.cli import main
from mendari.core import clock
from mendari.core import written as written_store
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.db import schema_snapshot
from mendari.core.recovery import erasures
from mendari.core.recovery.records import RESTORE_ID, RESTORED, Erasure
from mendari.core.written import CLOSED, CLOSING, WrittenStore
from mendari.errors import ErasuresUnproven, MendariError, NoteError, StoreBusy
from mendari.evals import resolve_dataset, written
from mendari.evals.written import WrittenRun
from mendari.providers.judge import Judge
from tests.conftest import POSTGRES_URL, encrypt_mode, encrypted_store, message
from tests.sim.erasure_model import Damaged
from tests.support.data_lifetime_scan import inspect_store
from tests.test_data_lifetime_media import _backups
from tests.test_deploy import SITE
from tests.test_held_texts import ARGUMENT, LETTER, REPLY, writing
from tests.test_restore import a_new_database
from tests.test_written_store import CLINIC, MINI, RUBRIC, graders

INPUT, NOTE, LATER = "synthetic-entrée-71", "synthetic-première-72", "synthetic-suivante-73"
MARKS = {"input": INPUT, "note": NOTE, "held": REPLY, "argument": ARGUMENT}


@pytest.fixture(scope="module")
def writer_agent() -> Agent:
    return load_agent(MINI)


@pytest.fixture(scope="module")
def the_run(writer_agent: Agent) -> WrittenRun:
    dataset = resolve_dataset(writer_agent, "written")
    judge = Judge(writer_agent, RUBRIC, mode="canned")
    return written.run(Decision(writer_agent, origin_cap=False), dataset, RUBRIC, judge=judge)


IMAGE = "registry.example/mendari-engine@sha256:" + "5" * 64


def site_scripts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`deploy/site/restore.py` as the site runs it, with `upgrade.py` beside it."""
    folder = tmp_path / "site"
    folder.mkdir()
    for name in ("restore.py", "upgrade.py"):
        shutil.copyfile(SITE / name, folder / name)
    monkeypatch.syspath_prepend(str(folder))
    monkeypatch.delitem(sys.modules, "upgrade", raising=False)
    try:
        return runpy.run_path(str(folder / "restore.py"))
    finally:
        sys.modules.pop("upgrade", None)


class Filled:
    """A store that keeps one of each thing an erasure takes."""

    def __init__(self, store: AuditStore, triage: Agent, texts: Agent, run: Any, writer: Agent):
        self.store = store
        self.case = Decision(triage, store=store)(message(INPUT)).id
        store.record_feedback(self.case, rating="up", reporter="rater", note=NOTE)
        self.letter = Decision(texts, store=store)(message(LETTER)).id
        self.rounds = WrittenStore(store)
        self.round = self.rounds.create_round(
            CLINIC, writer, RUBRIC, run, sample=4, created_by="ops"
        )["round"]

    def notes(self, decision: str) -> list[str]:
        with self.store._db.snapshot() as db:
            found = db.all("SELECT id FROM notes WHERE decision_id = ? ORDER BY id", (decision,))
        return [row["id"] for row in found]


@pytest.fixture
def filled(
    db_target: str, tmp_path: Path, triage_agent: Agent, writer_agent: Agent, the_run: WrittenRun
) -> Iterator[Filled]:
    with encrypted_store(db_target) as store:
        yield Filled(store, triage_agent, load_agent(writing(tmp_path)), the_run, writer_agent)


def chain(store: AuditStore) -> list[dict[str, Any]]:
    with store._db.snapshot() as db:
        return db.all(
            "SELECT seq, decision_id, event, payload, hash FROM audit_events ORDER BY seq"
        )


def compared(
    kept: AuditStore, restored: AuditStore, anchor: str | None = None
) -> erasures.Comparison:
    with kept._db.snapshot() as before, restored._db.snapshot() as after:
        return erasures.compare(before, after, anchor)


def live(store: AuditStore) -> dict[str, set[str]]:
    with store._db.snapshot() as db:
        return {
            "input": {r["id"] for r in db.all("SELECT decision_id AS id FROM decision_inputs")},
            "note": {r["id"] for r in db.all("SELECT id FROM notes WHERE sealed IS NOT NULL")},
            "item": {
                r["id"] for r in db.all("SELECT id FROM written_items WHERE body IS NOT NULL")
            },
        }


def by_hand(what: str) -> Callable[[Filled], object]:
    def erase(it: Filled) -> object:
        if what == "input":
            return it.store.erase_input(it.case, erased_by="operator", reason="request")
        if what == "note":
            (note,) = it.notes(it.case)
            return it.store.erase_note(note, erased_by="operator", reason="error")
        if what == "held texts and arguments":
            return it.store.erase_input(it.letter, erased_by="operator", reason="error")
        if what == "round":
            return it.rounds.close(it.round, by="operator")
        return it.store.purge(0, source="command")

    return erase


ERASED_AGAIN: dict[str, dict[str, int]] = {
    "input": {"note.erased": 1, "input.erased": 1},
    "note": {"note.erased": 1},
    "held texts and arguments": {"note.erased": 5, "input.erased": 1},
    "round": {"written.round_closed": 1},
    "retention": {"note.erased": 6, "input.purged": 2, "written.erased": 1},
}


@pytest.mark.parametrize("what", ERASED_AGAIN)
def test_what_was_erased_after_the_backup_is_erased_again_and_once(
    filled: Filled, db_target: str, tmp_path: Path, what: str
) -> None:
    """The copy brings each item back and verifies. Made again, the erasures leave it with what
    the kept database keeps, chained with the first reason and `mendari:restore`; a second run
    chains nothing and changes nothing."""
    with _backups(db_target, tmp_path) as copies:
        by_hand(what)(filled)
        first = chain(filled.store)
        for copy in copies:
            with encrypted_store(copy) as restored:
                assert restored.verify(notes=True)["ok"]
                before = chain(restored)
                found = compared(filled.store, restored)
                assert found.lost and found.pending == found.lost and not found.unexplained
                assert found.anchor == f"{before[-1]['seq']}:{before[-1]['hash']}"
                erasures.apply(restored, found.lost)
                assert live(restored) == live(filled.store)
                assert inspect_store(copy, restored.phi, MARKS) == inspect_store(
                    db_target, filled.store.phi, MARKS
                )
                added = chain(restored)[len(before) :]
                counts: dict[str, int] = {}
                for event in added:
                    counts[event["event"]] = counts.get(event["event"], 0) + 1
                assert counts == ERASED_AGAIN[what]
                originals = {
                    (e["event"], e["decision_id"], json.loads(e["payload"]).get("note_id")):
                    json.loads(e["payload"]) for e in first[len(before) :]
                }  # fmt: skip
                for event in added:
                    payload = json.loads(event["payload"])
                    original = originals[
                        event["event"], event["decision_id"], payload.get("note_id")
                    ]
                    assert payload.keys() == original.keys()
                    for named in ("erased_by", "by"):
                        if named in payload:
                            assert payload.pop(named) == RESTORE_ID
                            assert original.pop(named) == "operator"
                    assert payload == original
                verified = restored.verify(notes=True)
                assert verified["ok"] and verified["notes"]["erased"] == 6 - len(
                    live(restored)["note"]
                )
                again = compared(filled.store, restored)
                assert not again.lost and not again.unexplained
                assert erasures.apply(restored, found.lost).erased == 0
                assert chain(restored) == before + added


def test_a_note_that_went_with_its_source_is_erased_again_from_the_database_kept(
    filled: Filled, db_target: str, tmp_path: Path
) -> None:
    """Retention takes a note about an erased input whatever its age: in the replaced database it
    is one more note erased by retention."""
    by_hand("input")(filled)
    filled.store.record_feedback(filled.case, rating="down", reporter="rater", note=LATER)
    with _backups(db_target, tmp_path) as copies:
        assert filled.store.erase_later_notes(30) == 1
        for copy in copies:
            with encrypted_store(copy) as restored:
                found = compared(filled.store, restored)
                (one,) = found.lost
                assert (one.what, one.reason, one.retention_days) == ("note", None, 30)
                assert erasures.apply(restored, found.lost).erased == 1
                assert live(restored) == live(filled.store)
                assert not inspect_store(copy, restored.phi, {"later": LATER})
                assert restored.verify(notes=True)["ok"]


def test_a_backup_taken_after_the_erasure_lacks_nothing(
    filled: Filled, db_target: str, tmp_path: Path
) -> None:
    for what in ("input", "round"):
        by_hand(what)(filled)
    with _backups(db_target, tmp_path) as copies:
        filled.store.record_feedback(filled.letter, rating="up", reporter="rater", note=LATER)
        for copy in copies:
            with encrypted_store(copy) as restored:
                assert not compared(filled.store, restored).lost


def test_a_backlog_is_erased_again_in_parts_and_a_cut_run_finishes(
    filled: Filled,
    db_target: str,
    tmp_path: Path,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three batches of a purge: exactly what the kept database erased, never an item made
    after the purge's instant; a run cut between two parts is finished by the next."""
    from mendari.core.audit import _retention

    decide = Decision(triage_agent, store=filled.store)
    for n in range(4):
        decide(message(f"{INPUT} {n}"))
    monkeypatch.setattr(_retention, "PURGE_BATCH", 2)
    monkeypatch.setattr(erasures, "PAGE", 2)
    with _backups(db_target, tmp_path) as copies:
        filled.store.purge(0, source="schedule")
        later = decide(message(LATER)).id
        for copy in copies:
            with encrypted_store(copy) as restored:
                parts: list[int] = []
                whole = AuditStore.erase_again

                def cut(
                    store: AuditStore,
                    lost: Sequence[Erasure],
                    parts: list[int] = parts,
                    whole: Any = whole,
                    **given: bool,
                ) -> int:
                    if len(parts) == 2:
                        raise KeyboardInterrupt
                    parts.append(whole(store, lost, **given))
                    return parts[-1]

                monkeypatch.setattr(AuditStore, "erase_again", cut)
                with pytest.raises(KeyboardInterrupt):
                    erasures.apply(restored, compared(filled.store, restored).lost)
                monkeypatch.setattr(AuditStore, "erase_again", whole)
                left = compared(filled.store, restored).lost
                assert parts and len(left) == 6 + 6 + 4 - sum(parts)
                assert erasures.apply(restored, left).erased == len(left)
                assert live(restored) == {"input": set(), "note": set(), "item": set()}
                assert restored.verify(notes=True)["ok"]
        assert live(filled.store)["input"] == {later}


def test_what_the_restored_store_chained_since_is_not_an_erasure_undone(
    filled: Filled, db_target: str, tmp_path: Path, triage_agent: Agent
) -> None:
    """With events of its own after the backup (a hold, a decision, a note), the point both share
    is found; given the restore's own anchor, the same; what was made since is left alone."""
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(filled)
        filled.store.record_feedback(filled.letter, rating="up", reporter="rater", note=LATER)
        for copy in copies:
            with encrypted_store(copy) as restored:
                head = chain(restored)[-1]
                restored.hold_automation(
                    org=None, agent_id=None, agent_digest=None, reason="restored", set_by="op"
                )
                own = Decision(triage_agent, store=restored)(message(LATER)).id
                restored.record_feedback(filled.letter, rating="up", reporter="r", note=LATER)
                for given in (None, f"{head['seq']}:{head['hash']}"):
                    found = compared(filled.store, restored, given)
                    assert found.anchor == f"{head['seq']}:{head['hash']}"
                    assert {one.subject for one in found.lost} == {filled.case}
                    assert not found.unexplained
                erasures.apply(restored, found.lost)
                assert own in live(restored)["input"]
                wrong = f"{head['seq']}:{'0' * 64}"
                for anchor in (wrong, "0", "1:xyz"):
                    with pytest.raises(ErasuresUnproven):
                        compared(filled.store, restored, anchor)


def test_another_store_is_refused_and_what_no_event_explains_is_only_listed(
    filled: Filled, db_target: str, tmp_path: Path, triage_agent: Agent
) -> None:
    with encrypted_store(tmp_path / "another.sqlite") as other:
        Decision(triage_agent, store=other)(message(INPUT))
        with pytest.raises(ErasuresUnproven, match="share no event") as refused:
            compared(other, filled.store)
        assert refused.value.code == "erasures_unknown"
    with encrypted_store(tmp_path / "empty.sqlite") as empty:
        assert compared(filled.store, empty).anchor == "0:-"
    with _backups(db_target, tmp_path) as copies:
        # A row gone from the kept database with no event that says how.
        with filled.store._db.session(exclusive=True) as db:
            db.all("DELETE FROM decision_inputs WHERE decision_id = ?", (filled.case,))
        for copy in copies:
            with encrypted_store(copy) as restored:
                found = compared(filled.store, restored)
                assert found.unexplained == (("input", filled.case),) and not found.lost


def test_a_round_that_cannot_be_closed_again_is_withheld_alone(
    filled: Filled, db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its floors are laxer than a later engine's: it stays `closing`, no grader is shown a text
    of it, the rest is erased, and the restore has nothing left to do."""
    (grader,) = graders(filled.store, 1)
    filled.rounds.assign(filled.round, [grader], double=0)
    with _backups(db_target, tmp_path) as copies:
        by_hand("round")(filled)
        by_hand("input")(filled)
        monkeypatch.setattr(written, "laxer_floors", lambda *_: ["kappa"])
        for copy in copies:
            with encrypted_store(copy) as restored:
                rounds = WrittenStore(restored)
                shown = rounds.next_item(grader, org=CLINIC)
                assert shown is not None
                for _ in range(2):
                    applied = erasures.apply(restored, compared(filled.store, restored).lost)
                    assert applied.withheld == (filled.round,) and not applied.closed
                found = compared(filled.store, restored)
                assert found.withheld == {filled.round} and found.lost and not found.pending
                assert rounds.next_item(grader, org=CLINIC) is None
                assert rounds.progress(filled.round)["state"] == CLOSING
                assert filled.case not in live(restored)["input"]
                assert restored.verify(notes=True)["ok"]
        monkeypatch.undo()
        with encrypted_store(copies[0]) as restored:
            assert erasures.apply(restored, compared(filled.store, restored).lost).closed
            assert WrittenStore(restored).progress(filled.round)["state"] == CLOSED
            assert not compared(filled.store, restored).lost


def test_the_sites_restore_gives_the_reason_a_kept_database_is_known_by(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert site_scripts(tmp_path, monkeypatch)["REASON"] == RESTORED


def test_the_name_is_refused_a_person(filled: Filled) -> None:
    (note,) = filled.notes(filled.case)
    for call in (
        lambda: filled.store.erase_input(filled.case, erased_by=RESTORE_ID, reason="request"),
        lambda: filled.store.erase_input(filled.case, erased_by=f" {RESTORE_ID} ", reason="error"),
        lambda: filled.store.erase_note(note, erased_by=RESTORE_ID, reason="request"),
    ):
        with pytest.raises(NoteError, match="own name"):
            call()
    with pytest.raises(MendariError, match="own name"):
        filled.rounds.close(filled.round, by=RESTORE_ID)
    assert live(filled.store)["input"] == {filled.case, filled.letter}
    with pytest.raises(ValueError, match="at most"):
        filled.store.erase_again([Erasure("note", str(n), "s", "note.erased") for n in range(501)])
    assert written_store.RESTORE_ID == RESTORE_ID


def test_the_command_checks_applies_and_says_what_is_left(
    filled: Filled,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    encrypt_mode(monkeypatch)

    def run(how: str, copy: str, *more: str) -> tuple[int, dict[str, Any]]:
        capsys.readouterr()
        command = ["recovery", "erasures", how, "--from", db_target, "--db", copy, "--json"]
        code = main([*command, *more])
        said = capsys.readouterr()
        assert INPUT not in said.out + said.err and NOTE not in said.out + said.err
        return code, json.loads(said.out) if said.out else {}

    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(filled)
        by_hand("round")(filled)
        copy = copies[0]
        left = {"input": 1, "note": 1, "written_item": 4}
        code, said = run("--check", copy)
        assert code == 1 and said["left"] == left and said["erased_again"] == 0
        code, said = run("--apply", copy, "--anchor", said["anchor"])
        assert code == 0 and said["erased_again"] == 2
        assert said["rounds_closed_again"] == [filled.round]
        assert said["left"] == dict.fromkeys(left, 0) and said["unexplained"] == []
        assert run("--check", copy)[0] == 0
        assert main(["recovery", "erasures", "--check", "--from", copy, "--db", copy]) == 1
        assert "not the restored one" in capsys.readouterr().err
        assert main(["recovery", "erasures", "--apply", "--from", db_target, "--db", copy]) == 0
        out = capsys.readouterr().out
        assert "still to erase again: nothing" in out and "the next retention run" in out
        erase = ["phi", "erase", "--db", copy, "--decision", filled.letter, "--reason", "request"]
        assert main([*erase, "--by", RESTORE_ID]) == 1


def test_a_database_that_was_itself_put_back_does_not_say_all_that_was_erased(
    filled: Filled, db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    """What a restore replaced is the store's last history only where it has the backup's last
    event, went on from it, and was not put back since. Else an erasure can be in neither."""
    encrypt_mode(monkeypatch)
    store = filled.store

    def whole(kept: str, *more: str) -> bool | None:
        capsys.readouterr()
        command = ["recovery", "erasures", "--check", "--from", kept, "--db", copy, "--json"]
        main([*command, *more])
        said = capsys.readouterr()
        return json.loads(said.out)["kept_is_whole"] if said.out else None

    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    last = chain(store)[-1]
    end = ("--anchor", f"{last['seq']}:{last['hash']}")
    with (
        _backups(db_target, tmp_path / "one") as first,
        _backups(db_target, tmp_path / "two") as second,
    ):
        copy, seeded = str(first[0]), str(second[0])
        assert whole(seeded) is whole(seeded, *end) is False  # it ends where the backup does
        by_hand("note")(filled)
        assert whole(db_target) is whole(db_target, *end) is True
        hold: dict[str, Any] = {
            "org": None,
            "agent_id": None,
            "agent_digest": None,
            "set_by": "operator",
        }
        with encrypted_store(seeded) as again:
            again.hold_automation(**hold, reason="an incident")
            assert whole(seeded, *end) is True
            again.hold_automation(**{**hold, "org": "default"}, reason=RESTORED)
            assert whole(seeded, *end) is False
        assert whole(db_target, "--anchor", "1:" + "0" * 64) is None
        assert main(["recovery", "erasures", "--check", "--from", seeded, "--db", copy]) == 0
        assert "does not have all that was erased" in capsys.readouterr().out


def test_a_kept_database_put_back_to_before_the_backup_gives_what_it_has(
    filled: Filled, db_target: str, tmp_path: Path
) -> None:
    """It lacks the backup's last event, with nothing in it that says so: what it erased is erased
    again from the last event both hold, and it is not taken for the store's last history."""
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    with _backups(db_target, tmp_path / "one") as first:
        filled.store.record_feedback(filled.letter, rating="up", reporter="rater")
        last = chain(filled.store)[-1]
        with (
            _backups(db_target, tmp_path / "two") as second,
            encrypted_store(first[0]) as kept,
            encrypted_store(second[0]) as restored,
        ):
            kept.erase_input(filled.case, erased_by="operator", reason="request")
            for anchor in (None, f"{last['seq']}:{last['hash']}"):
                found = compared(kept, restored, anchor)
                assert {one.subject for one in found.lost} == {filled.case}
                assert found.history == ("went_on" if anchor is None else "put_back")


def site_plan(restore: dict[str, Any], restored: AuditStore) -> tuple[Any, str]:
    """The plan a site's restore of this copy confirms, and the copy's marks."""
    with restored._db.snapshot() as db:
        marks = f"{ENGINE_SCHEMA.version}.0"
        head = restore["head"](db, "audit_events")
        origin = restore["site"].commitment("origin", restore["engine_origin"](db))
    plan = restore["Plan"](
        stamp="20261212000000123456",
        name="mendari-20261212T000000Z.dump",
        source=IMAGE,
        target=IMAGE,
        source_id="sha256:" + "5" * 64,
        target_id="sha256:" + "5" * 64,
        database="123-42",
        staged="123-43",
        before=marks,
        copy=marks,
        after=marks,
        mode="keep",
        origin="site.example/reopened",
        engine_log="-." + origin,
        registry_log="-",
        audit=head,
        registry="-",
        old_origin=origin,
        registry_origin="-",
        sha256="6" * 64,
        upgrade="-",
        again="erasures",
    )
    return plan, marks


@pytest.mark.parametrize("what", ["input", "round", "retention"])
def test_the_sites_restore_reads_the_erasures_made_again_from_real_rows(
    filled: Filled,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    what: str,
) -> None:
    """`deploy/site/restore.py` `next_step`, on a real backup: the step `erasures` follows the
    sign-out, its events are accepted, and the checkpoint is at the last of them. An erasure the
    replaced database does not imply is refused."""
    restore = site_scripts(tmp_path, monkeypatch)
    with _backups(db_target, tmp_path) as copies:
        by_hand(what)(filled)
        with encrypted_store(copies[0]) as restored, filled.store._db.snapshot() as kept:

            @contextmanager
            def replaced() -> Iterator[Any]:
                yield kept

            plan, marks = site_plan(restore, restored)
            assert plan.line.startswith("site-restore/4 ")
            assert restore["Plan"].parse(plan.line) == plan

            def step() -> str:
                with restored._db.snapshot() as db:
                    return str(restore["next_step"](db, plan, marks, plan.final_log, replaced)[0])

            restored.reopen_log(plan.origin, by="operator", engines_stopped=True)
            hold: dict[str, Any] = {"org": None, "agent_id": None, "agent_digest": None}
            restored.hold_automation(**hold, reason=restore["REASON"], set_by="operator")
            assert step() == "sessions"
            restored.end_sessions("all", ended_by="operator", reason=restore["REASON"])
            assert step() == "erasures"
            erasures.apply(restored, compared(filled.store, restored).lost)
            assert step() == "checkpoint"
            assert restored.record_checkpoint()["ok"]
            assert step() == "ready"
            if what == "input":
                restored.erase_input(filled.letter, erased_by="operator", reason="request")
                with pytest.raises(restore["Refused"], match="unexpected event"):
                    step()


def test_what_was_lost_and_not_erased_comes_back_and_is_listed(
    filled: Filled,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Rows gone from the replaced database with no event, the accident a restore is for. The
    site's restore ends with them, erases again what an event names, and lists them, by id, for a
    person: who erases one then takes its notes too. During the restore no erasure by hand is taken,
    whatever it is of."""
    encrypt_mode(monkeypatch)
    restore = site_scripts(tmp_path, monkeypatch)
    with _backups(db_target, tmp_path) as copies:
        by_hand("round")(filled)
        with filled.store._db.session(exclusive=True) as db:
            db.all("DELETE FROM decision_inputs")
        copy = str(copies[0])
        with encrypted_store(copy) as restored:
            plan, marks = site_plan(restore, restored)
            before = live(restored)
            restored.reopen_log(plan.origin, by="operator", engines_stopped=True)
            hold: dict[str, Any] = {"org": None, "agent_id": None, "agent_digest": None}
            restored.hold_automation(**hold, reason=restore["REASON"], set_by="operator")
            restored.end_sessions("all", ended_by="operator", reason=restore["REASON"])

            def step() -> str:
                with restored._db.snapshot() as db:
                    return str(
                        restore["next_step"](
                            db, plan, marks, plan.final_log, filled.store._db.snapshot
                        )[0]
                    )

            def ran(how: str, *more: str) -> tuple[int, str]:
                capsys.readouterr()
                code = main(["recovery", "erasures", how, "--db", copy, "--from", db_target, *more])
                return code, capsys.readouterr().out

            assert step() == "erasures"
            code, said = ran("--apply")
            assert (
                code == 0 and "2 item(s) kept here" in said and "no event there names them" in said
            )
            assert live(restored) == {**before, "item": set()}
            assert step() == "checkpoint"
            assert restored.record_checkpoint()["ok"]
            assert step() == "ready"
            code, said = ran("--check", "--json")
            listed = json.loads(said)["unexplained"]
            assert code == 0 and {one["id"] for one in listed} == {filled.case, filled.letter}
            restored.erase_input(filled.case, erased_by="operator", reason="request")
            assert live(restored)["input"] == {filled.letter}
            with pytest.raises(restore["Refused"], match="unexpected event"):
                step()


@pytest.mark.parametrize("what", ERASED_AGAIN)
@pytest.mark.parametrize("some", [False, True], ids=["all its rows", "some of its rows"])
def test_what_an_event_names_is_erased_again_though_its_row_was_lost_since(
    filled: Filled, db_target: str, tmp_path: Path, what: str, some: bool
) -> None:
    """The accident a restore is for comes after erasures too: what the kept chain names is erased
    again, whatever rows are left, and only what no event names comes back."""
    with _backups(db_target, tmp_path) as copies:
        by_hand(what)(filled)
        kept = live(filled.store)
        with filled.store._db.session(exclusive=True) as db:
            for table in ("written_assignments", "written_items", "notes", "decision_inputs"):
                key = "decision_id" if table == "decision_inputs" else "id"
                rows = db.all(f"SELECT {key} AS id FROM {table} ORDER BY {key}")
                for row in rows[: len(rows) // 2] if some else rows:
                    db.all(f"DELETE FROM {table} WHERE {key} = ?", (row["id"],))
        for copy in copies:
            with encrypted_store(copy) as restored:
                before = chain(restored)
                found = compared(filled.store, restored)
                assert found.lost and not found.uncounted
                erasures.apply(restored, found.lost)
                assert live(restored) == kept
                counts: dict[str, int] = {}
                for event in chain(restored)[len(before) :]:
                    counts[event["event"]] = counts.get(event["event"], 0) + 1
                assert counts == ERASED_AGAIN[what]
                again = compared(filled.store, restored)
                assert not again.lost
                lost = {key for _, key in again.unexplained}
                assert lost == set().union(*kept.values()) - set().union(
                    *live(filled.store).values()
                )
                assert restored.verify(notes=True)["ok"]


def test_a_rounds_erasure_that_only_a_count_tells_of_is_named(
    filled: Filled,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Retention cut between two batches took two texts of four, and their rows are gone: which two
    is not to be told. Nothing is guessed, and the round is named."""
    encrypt_mode(monkeypatch)
    with _backups(db_target, tmp_path) as copies:
        with filled.store._db.session(exclusive=True) as db:
            rows = db.all("SELECT id, created_at FROM written_items ORDER BY id")
            for row in rows[2:]:
                db.all(
                    "UPDATE written_items SET created_at = ? WHERE id = ?",
                    ("2999-01-01T00:00:00+00:00", row["id"]),
                )
        assert filled.store.purge_written(0) == 2
        with filled.store._db.session(exclusive=True) as db:
            db.all("DELETE FROM written_items WHERE body IS NULL")
        for copy in copies:
            with encrypted_store(copy) as restored:
                found = compared(filled.store, restored)
                assert not found.lost and found.uncounted == (filled.round,)
                assert {key for _, key in found.unexplained} == {row["id"] for row in rows[:2]}
        capsys.readouterr()
        command = ["recovery", "erasures", "--check", "--from", db_target, "--db", str(copies[0])]
        assert main(command) == 0
        assert f"retention erased texts of round {filled.round} there" in capsys.readouterr().out


def two_retention_runs(store: AuditStore, second: int) -> list[str]:
    """One of the round's texts erased at 30 days and, a day later, the next `second` at 7. Returns
    the ids of them all, in that order."""
    with store._db.session(exclusive=True) as db:
        ids = [str(row["id"]) for row in db.all("SELECT id FROM written_items ORDER BY id")]

    def aged(items: Sequence[str]) -> None:
        with store._db.session(exclusive=True) as db:
            for one in ids:
                day = "2001" if one in items else "2999"
                db.all(
                    "UPDATE written_items SET created_at = ? WHERE id = ?",
                    (f"{day}-01-01T00:00:00+00:00", one),
                )

    aged(ids[:1])
    assert store.purge_written(30) == 1
    aged(ids[1 : 1 + second])
    a_day_later = datetime.now(UTC) + timedelta(days=1)
    with clock.override(utc=lambda: a_day_later, monotonic=time.monotonic, chain_uses_clock=True):
        assert store.purge_written(7) == second
    return ids


def test_a_text_whose_emptied_row_is_there_is_erased_again_with_its_own_days(
    filled: Filled, db_target: str, tmp_path: Path
) -> None:
    """Two retention runs, of other days, took a text and then two of four, and one of the rows
    they emptied is lost: only that one's text cannot be told."""
    store = filled.store
    with _backups(db_target, tmp_path) as copies:
        ids = two_retention_runs(store, 2)
        with store._db.session(exclusive=True) as db:
            db.all("DELETE FROM written_items WHERE id = ?", (ids[2],))
        for copy in copies:
            with encrypted_store(copy) as restored:
                found = compared(store, restored)
                assert {(one.id, one.retention_days) for one in found.lost} == {
                    (ids[0], 30),
                    (ids[1], 7),
                }
                assert found.uncounted == (filled.round,)
                assert found.unexplained == (("written_item", ids[2]),)
                erasures.apply(restored, found.lost)
                assert live(restored)["item"] == set(ids[2:])
                assert restored.verify(notes=True)["ok"]
        with store._db.session(exclusive=True) as db:  # and a row that was never erased
            db.all("DELETE FROM written_items WHERE id = ?", (ids[3],))
        with encrypted_store(copies[-1]) as restored:
            assert compared(store, restored).uncounted == (filled.round,)


@pytest.mark.parametrize("erased_at", [None, "2026-12-21 05:00:00"], ids=["no time", "no offset"])
def test_a_restore_ends_where_a_text_was_emptied_by_hand_at_no_time_that_can_be_read(
    filled: Filled,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    erased_at: str | None,
) -> None:
    """Two retention runs each took a text of the round since the backup, and somebody emptied a
    third with SQL. Theirs are erased again; that one, which no event is known to have erased, is
    listed, and the site's restore goes on."""
    encrypt_mode(monkeypatch)
    restore = site_scripts(tmp_path, monkeypatch)
    with _backups(db_target, tmp_path) as copies:
        ids = two_retention_runs(filled.store, 1)
        with filled.store._db.session(exclusive=True) as db:
            db.all(
                "UPDATE written_items SET body = NULL, erased_at = ? WHERE id = ?",
                (erased_at, ids[2]),
            )
        with encrypted_store(copies[0]) as restored:
            plan, marks = site_plan(restore, restored)
            restored.reopen_log(plan.origin, by="operator", engines_stopped=True)
            hold: dict[str, Any] = {"org": None, "agent_id": None, "agent_digest": None}
            restored.hold_automation(**hold, reason=restore["REASON"], set_by="operator")
            restored.end_sessions("all", ended_by="operator", reason=restore["REASON"])

            def step() -> str:
                with restored._db.snapshot() as db:
                    return str(
                        restore["next_step"](
                            db, plan, marks, plan.final_log, lambda: schema_snapshot(db_target)
                        )[0]
                    )

            assert step() == "erasures"
            command = ["recovery", "erasures", "--from", db_target, "--db", str(copies[0])]
            capsys.readouterr()
            code = main([*command, "--anchor", plan.audit, "--apply", "--json"])
            told = capsys.readouterr()
            assert code == 0, told.err
            assert json.loads(told.out)["unexplained"] == [{"what": "written_item", "id": ids[2]}]
            assert step() == "checkpoint"
            assert live(restored)["item"] == set(ids[2:])


def damaged(db: Any, table: str) -> Any:
    return Damaged(db, table)


DAMAGED = ("decision_inputs", "decisions", "notes", "written_items")


@pytest.mark.parametrize("table", DAMAGED)
def test_a_kept_database_with_a_damaged_table_still_says_what_its_events_name(
    filled: Filled, db_target: str, tmp_path: Path, table: str
) -> None:
    with _backups(db_target, tmp_path) as copies:
        for what in ("input", "round"):
            by_hand(what)(filled)
        for copy in copies:
            with encrypted_store(copy) as restored:
                with filled.store._db.snapshot() as kept, restored._db.snapshot() as after:
                    found = erasures.compare(damaged(kept, table), after)
                assert found.damaged and found.lost and not found.unexplained
                erasures.apply(restored, found.lost)
                assert live(restored) == live(filled.store)


def test_a_restore_from_a_damaged_database_ends(
    filled: Filled,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The step of the site's restore and its command, over a kept database whose audit trail cannot
    be read, then one whose notes cannot. A database that only did not answer is not
    taken for a damaged one."""
    encrypt_mode(monkeypatch)
    restore = site_scripts(tmp_path, monkeypatch)
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(filled)
        with encrypted_store(copies[0]) as restored:
            plan, marks = site_plan(restore, restored)
            restored.reopen_log(plan.origin, by="operator", engines_stopped=True)
            hold: dict[str, Any] = {"org": None, "agent_id": None, "agent_digest": None}
            restored.hold_automation(**hold, reason=restore["REASON"], set_by="operator")
            restored.end_sessions("all", ended_by="operator", reason=restore["REASON"])

            whole = erasures._Kept.__init__

            def damage(table: str) -> None:
                monkeypatch.setattr(
                    erasures._Kept, "__init__", lambda one, db: whole(one, damaged(db, table))
                )

            def step() -> str:
                with restored._db.snapshot() as db:
                    return str(
                        restore["next_step"](
                            db, plan, marks, plan.final_log, filled.store._db.snapshot
                        )[0]
                    )

            damage("audit_events")
            assert step() == "checkpoint"

            def busy(*_: Any, **__: Any) -> None:
                raise StoreBusy("statement")

            damage("notes")
            with monkeypatch.context() as slow:
                slow.setattr(Damaged, "all", busy)
                with pytest.raises(StoreBusy):
                    step()
            assert step() == "erasures"
            capsys.readouterr()
            command = ["recovery", "erasures", "--from", db_target, "--db", str(copies[0])]
            assert main([*command, "--apply"]) == 0
            assert "is damaged: some of its rows cannot be read" in capsys.readouterr().out
            assert step() == "checkpoint"
            assert live(restored) == live(filled.store)


@contextmanager
def page_damaged(target: str, tmp_path: Path, seq: int) -> Iterator[str]:
    """A copy of this database in whose files the page of `audit_events` that holds this event is
    overwritten. Postgres reads it by its indexes, as where the trail is long, so that all but that
    page is read still."""
    if not target.startswith("postgresql://"):
        copy = tmp_path / "damaged.sqlite"
        with closing(sqlite3.connect(target)) as source, closing(sqlite3.connect(copy)) as made:
            source.backup(made)
            made.execute("PRAGMA journal_mode = DELETE")
            (size,) = made.execute("PRAGMA page_size").fetchone()
            (page,) = made.execute(
                "SELECT rootpage FROM sqlite_master WHERE name = 'audit_events'"
            ).fetchone()
        data = bytearray(copy.read_bytes())
        while data[(page - 1) * size] == 5:  # an interior page: each cell a page and its last key
            at = (page - 1) * size
            page = int.from_bytes(data[at + 8 : at + 12], "big")
            for n in reversed(range(int.from_bytes(data[at + 3 : at + 5], "big"))):
                cell = at + int.from_bytes(data[at + 12 + 2 * n : at + 14 + 2 * n], "big")
                key, byte = 0, 128
                for byte in data[cell + 4 : cell + 13]:
                    key = key << 7 | byte & 127
                    if byte < 128:
                        break
                if key >= seq:
                    page = int.from_bytes(data[cell : cell + 4], "big")
        data[(page - 1) * size : page * size] = b"\xff" * size
        copy.write_bytes(data)
        yield str(copy)
        return
    schema = target.rpartition("%3D")[2]
    dump, restore = shutil.which("pg_dump"), shutil.which("pg_restore")
    assert dump is not None and restore is not None  # `_backups` asked for them
    archive, name = tmp_path / "damaged.dump", f"damaged_{uuid.uuid4().hex[:12]}"
    subprocess.run(
        [dump, "--format=custom", f"--schema={schema}", f"--file={archive}", POSTGRES_URL],
        check=True,
    )
    with a_new_database() as whole:
        subprocess.run([restore, "--no-owner", f"--dbname={whole}", str(archive)], check=True)
        with psycopg.connect(whole) as made:
            at = made.execute(
                f"SELECT (ctid::text::point)[0]::int FROM {schema}.audit_events WHERE seq = %s",
                (seq,),
            ).fetchone()
            assert at is not None
        with psycopg.connect(POSTGRES_URL, autocommit=True) as server:
            try:
                # Files copied and read by nobody yet: no page of them is in memory.
                server.execute(
                    f'CREATE DATABASE "{name}" TEMPLATE "{whole.rpartition("/")[2]}" '
                    "STRATEGY FILE_COPY"
                )
                own = f"{whole.rpartition('/')[0]}/{name}"
                with psycopg.connect(own) as made:
                    found = made.execute(
                        "SELECT pg_relation_filepath(%s::regclass)", (f"{schema}.audit_events",)
                    ).fetchone()
                    assert found is not None
                server.execute(
                    f"COPY (SELECT 1) TO PROGRAM 'cat > /dev/null; "
                    f"dd if=/dev/urandom of={found[0]} bs=8192 count=1 seek={at[0]} conv=notrunc'"
                )
                yield f"{own}?options=-csearch_path%3D{schema}%20-cenable_seqscan%3Doff"
            finally:
                server.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.mark.parametrize("page", ["first", "middle"])
def test_a_restore_ends_whichever_page_of_the_kept_trail_is_damaged(
    filled: Filled,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    page: str,
) -> None:
    """A page of it from before the backup, lost on the disk, holds nothing that was chained since:
    the step of the site's restore reads the rest, and so does the command it asks for. The one in
    the middle is where a search for the last event both hold begins."""
    encrypt_mode(monkeypatch)
    restore = site_scripts(tmp_path, monkeypatch)
    for _ in range(40):
        filled.store.record_feedback(filled.letter, rating="up", reporter="rater")
    lost = 1 if page == "first" else (chain(filled.store)[-1]["seq"] + 3) // 2
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(filled)
        with (
            page_damaged(db_target, tmp_path, lost) as kept,
            encrypted_store(copies[0]) as restored,
        ):
            with pytest.raises((sqlite3.DatabaseError, psycopg.Error)), schema_snapshot(kept) as db:
                db.all("SELECT payload FROM audit_events WHERE seq = ?", (lost,))
            plan, marks = site_plan(restore, restored)
            restored.reopen_log(plan.origin, by="operator", engines_stopped=True)
            hold: dict[str, Any] = {"org": None, "agent_id": None, "agent_digest": None}
            restored.hold_automation(**hold, reason=restore["REASON"], set_by="operator")
            restored.end_sessions("all", ended_by="operator", reason=restore["REASON"])

            def step() -> str:
                with restored._db.snapshot() as db:
                    return str(
                        restore["next_step"](
                            db, plan, marks, plan.final_log, lambda: schema_snapshot(kept)
                        )[0]
                    )

            assert step() == "erasures"
            command = ["recovery", "erasures", "--from", kept, "--db", str(copies[0])]
            command += ["--anchor", plan.audit]
            assert main([*command, "--apply"]) == 0, capsys.readouterr().err
            assert step() == "checkpoint"
            assert live(restored) == live(filled.store)


def test_a_mistyped_kept_database_is_refused_before_anything_is_done(
    filled: Filled, db_target: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = chain(filled.store)
    with closing(sqlite3.connect(tmp_path / "other.sqlite")) as other:
        other.execute("CREATE TABLE synthetic (id)")
    for name in ("none.sqlite", "other.sqlite"):
        command = ["recovery", "erasures", "--apply", "--db", db_target]
        assert main([*command, "--from", str(tmp_path / name)]) == 1
        assert "error: " in capsys.readouterr().err
    assert chain(filled.store) == before and not (tmp_path / "none.sqlite").exists()
