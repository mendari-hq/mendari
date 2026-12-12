# SPDX-License-Identifier: Apache-2.0
"""The log's two commands (ADR-0039, point 4 "A rotation" and point 12 "A new log on a restored
database"; docs/operations/incident-runbook.md):

- `mendari log rotate-key`: the next key's introduction, at the next batch, signed by both keys;
  refused where the key document has no room; it turns until a turn introduced it, never taking a
  turn that says `more` (or lost its race) for done;
- `mendari log reopen`: a log of a new name on this database, its old rows replaced, its bridge at
  the chain's last event, `log.reopened` chained as its first event; refused without its
  confirmation, for the origin in force, and on a database whose log is not open. Checked on SQLite
  and Postgres, by the specification's verifier and, where it is built, by the TypeScript one.

Every event and key is synthetic."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from mendari import log_format
from mendari.cli import main
from mendari.core.audit import AuditStore
from mendari.core.db import _alone_keys
from mendari.core.log.integrator import Integrator, Turn
from mendari.log_format import Bridge, EventLeaf, KeyLeaf
from tests.conftest import ROOT
from tests.support.log_tables import (
    direct,
    heads,
    leaves,
    notes,
    taken,
    trusted,
    verified,
    written_to,
)
from tests.support.timing import time_bound
from tests.test_log_integrator import chained, every_event_is_a_leaf

KEY = bytes(range(32))
NEXT = bytes(range(32, 64))
CLI = ROOT / "verifiers" / "log" / "dist" / "src" / "cli.js"
NODE = shutil.which("node")


def b64(seed: bytes) -> str:
    return base64.b64encode(seed).decode()


@pytest.fixture
def opened(db_target: str) -> str:
    """A database whose log holds a signed head over a few events."""
    with AuditStore(db_target) as store:
        chained(store, 5)
        assert Integrator(store, KEY).turn().signed
    return db_target


def origin_of(target: str) -> str:
    with direct(target) as db:
        return str(db.all("SELECT value FROM settings WHERE name = 'log.origin'")[0][0])


# -- rotate-key -----------------------------------------------------------------------------------


def test_rotate_key_introduces_the_next_key_signed_by_both(
    opened: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MENDARI_LOG_KEY", b64(KEY))
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", origin_of(opened))  # as the settings hold it
    monkeypatch.setenv("MENDARI_LOG_NEXT_KEY", b64(NEXT))
    with AuditStore(opened) as store:
        chained(store, 2)
    assert main(["log", "rotate-key", "--db", opened]) == 0
    told = capsys.readouterr().out
    assert "MENDARI_LOG_KEY" in told and "MENDARI_LOG_NEXT_KEY" in told
    assert b64(NEXT) not in told and b64(KEY) not in told  # never a key
    held = leaves(opened)
    assert isinstance(held[-1], KeyLeaf)
    read = log_format.read_introduction(held[-1].introduction)
    assert read.start == len(held) and len(read_lines(held[-1].introduction)) == 2
    with AuditStore(opened) as store:
        chained(store, 1)
        assert Integrator(store, NEXT).turn() == Turn(leaves=1, signed=True)
    assert verified(opened, KEY).leaves == len(held) + 1
    # Again: the next key is in force already, and nothing is written.
    before = taken(opened)
    monkeypatch.setenv("MENDARI_LOG_KEY", b64(KEY))
    assert main(["log", "rotate-key", "--db", opened]) == 0
    assert "in force already" in capsys.readouterr().out
    assert taken(opened) == before


def read_lines(note: str) -> list[Any]:
    """An introduction's signature lines: the key in force's and the new key's."""
    return list(log_format.read_note(note).signatures)


def test_rotate_key_needs_the_next_key_beside_the_key(
    opened: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MENDARI_LOG_KEY", b64(KEY))
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", origin_of(opened))  # as the settings hold it
    monkeypatch.delenv("MENDARI_LOG_NEXT_KEY", raising=False)
    before = taken(opened)
    assert main(["log", "rotate-key", "--db", opened]) == 1
    assert "MENDARI_LOG_NEXT_KEY" in capsys.readouterr().err
    assert taken(opened) == before


@pytest.mark.parametrize("named", ["", "elsewhere.example/mendari/log"])
def test_rotate_key_introduces_nothing_into_a_log_the_settings_do_not_name(
    opened: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    named: str,
) -> None:
    """The keys sign only the log MENDARI_LOG_ORIGIN names (ADR-0039, point 12): naming another,
    nothing is written and the command says why (`log.untrusted`); unset beside a key, the
    settings are refused before anything is read, naming the setting."""
    monkeypatch.setenv("MENDARI_LOG_KEY", b64(KEY))
    monkeypatch.setenv("MENDARI_LOG_NEXT_KEY", b64(NEXT))
    if named:
        monkeypatch.setenv("MENDARI_LOG_ORIGIN", named)
    else:
        monkeypatch.delenv("MENDARI_LOG_ORIGIN", raising=False)
    before = taken(opened)
    assert main(["log", "rotate-key", "--db", opened]) == 1
    said = capsys.readouterr().err
    assert ("log.untrusted" if named else "is set without MENDARI_LOG_ORIGIN") in said, said
    assert taken(opened) == before


def test_rotate_key_is_refused_where_the_key_document_has_no_room(
    opened: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MENDARI_LOG_KEY", b64(KEY))
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", origin_of(opened))  # as the settings hold it
    monkeypatch.setenv("MENDARI_LOG_NEXT_KEY", b64(NEXT))
    monkeypatch.setattr(log_format, "MAX_INTRODUCTIONS", 0)
    before = taken(opened)
    assert main(["log", "rotate-key", "--db", opened]) == 1
    assert "no room" in capsys.readouterr().err
    assert taken(opened) == before


def test_rotate_key_turns_until_introduced_never_taking_more_for_done(
    opened: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process that has not walked the log yet introduces nothing that turn (`more`), and one
    that lost its race did nothing: neither is done."""
    monkeypatch.setenv("MENDARI_LOG_KEY", b64(KEY))
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", origin_of(opened))  # as the settings hold it
    monkeypatch.setenv("MENDARI_LOG_NEXT_KEY", b64(NEXT))
    real = Integrator.turn
    early = [Turn(more=True), Turn(ran=False), Turn(more=True)]
    asked: list[dict[str, bool]] = []

    def turn(self: Integrator, **options: bool) -> Turn:
        asked.append(options)
        return early.pop(0) if early else real(self, **options)

    monkeypatch.setattr(Integrator, "turn", turn)
    assert main(["log", "rotate-key", "--db", opened]) == 0
    assert len(asked) == 4 and all(options.get("introduce") for options in asked)
    assert isinstance(leaves(opened)[-1], KeyLeaf)


# -- reopen ---------------------------------------------------------------------------------------


def test_reopen_needs_its_confirmation(opened: str, capsys: pytest.CaptureFixture[str]) -> None:
    before = taken(opened)
    assert main(["log", "reopen", "--db", opened]) == 1
    assert "--new-log" in capsys.readouterr().err
    assert taken(opened) == before


def test_reopen_refuses_the_origin_in_force(
    opened: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", origin_of(opened))
    before = taken(opened)
    assert main(["log", "reopen", "--new-log", "--db", opened]) == 1
    assert "another" in capsys.readouterr().err
    assert taken(opened) == before


def test_reopen_opens_a_log_of_a_new_name_at_the_chains_last_event(
    opened: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("MENDARI_LOG_ORIGIN", raising=False)
    old = origin_of(opened)
    old_heads = notes(opened)
    with AuditStore(opened) as store:
        chained(store, 3)  # not yet leaves of the old log
        with direct(opened) as db:
            last = db.all("SELECT MAX(seq) FROM audit_events")[0][0]
    assert main(["log", "reopen", "--new-log", "--db", opened]) == 0
    new = origin_of(opened)
    told = capsys.readouterr().out
    assert new != old and new in told and old in told
    # The old log's rows are gone; leaf 0 is the bridge at the chain's last event before the
    # reopening, and nothing is signed yet.
    assert notes(opened) == [] and not set(old_heads) & set(notes(opened))
    (bridge,) = leaves(opened)
    assert isinstance(bridge, Bridge) and bridge.origin == new and bridge.seq == last
    with direct(opened) as db:
        assert db.all("SELECT COUNT(*) FROM log_tiles")[0][0] == 0
        assert db.all("SELECT COUNT(*) FROM log_walked")[0][0] == 0
        assert db.all("SELECT name FROM settings WHERE name = 'log.root'") == []
        reopened = db.all(
            "SELECT seq, payload FROM audit_events WHERE event = 'log.reopened' ORDER BY seq"
        )
    (event,) = reopened
    assert event[0] > last
    payload = json.loads(event[1])
    assert payload["origin"] == new and payload["previous"] == old
    assert payload["leaves"] == 6 and payload["signed"] == 6  # the bridge and five events
    with AuditStore(opened) as store:
        assert store.verify()["ok"] is True  # nothing chained was changed
        said = Integrator(store, KEY).turn()
    assert said == Turn(leaves=1, signed=True)  # its first event leaf is the reopening
    first = leaves(opened)[1]
    assert isinstance(first, EventLeaf) and first.kind == "log.reopened"
    every_event_after(opened, last)
    report = verified(opened, KEY)
    assert report.leaves == 2 and heads(opened)[-1].origin == new
    if NODE is None or not CLI.exists():
        pytest.skip("verifiers/log is not built here (npm ci && npm run build)")
    written_to(tmp_path / "export", opened, KEY)
    entry = str(tmp_path / "export.entry.json")
    ran = subprocess.run(
        [NODE, str(CLI), "verify-dir", str(tmp_path / "export"), "--entry", entry],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr


def every_event_after(target: str, last: int) -> None:
    """The new log's event leaves are the chain's events after its bridge, each once, in order."""
    made = [leaf.seq for leaf in leaves(target) if isinstance(leaf, EventLeaf)]
    with direct(target) as db:
        chained_after = [row[0] for row in db.all("SELECT seq FROM audit_events ORDER BY seq")]
    assert made == [seq for seq in chained_after if seq > last]


def test_an_integrator_that_held_the_old_log_signs_nothing_of_the_new_one(opened: str) -> None:
    """It holds the old log in memory: the engines are restarted after a reopening."""
    with AuditStore(opened) as store:
        running = Integrator(store, KEY)
        running.turn()
        assert main(["log", "reopen", "--new-log", "--db", opened]) == 0
        said = running.turn()
        assert said.alert == "log.untrusted" and not said.signed
        assert Integrator(store, KEY).turn().signed


def test_reopen_is_refused_while_an_integrator_holds_the_log_never_waiting(
    opened: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """On Postgres a turn holds the log's own lock outside the chain's: the reopening, under the
    chain's lock, tries it and is refused at once (invariant W), and changes nothing."""
    if not opened.startswith(("postgres://", "postgresql://")):
        pytest.skip("the log's own lock is Postgres's; SQLite has one writer at a time")
    with AuditStore(opened) as store:
        keys = _alone_keys(store._db.lock_key, "log")  # type: ignore[attr-defined]
    before = taken(opened)
    with direct(opened) as turn:
        turn.all("SELECT pg_advisory_lock(?::int, ?::int)", keys)
        started = time.monotonic()
        assert main(["log", "reopen", "--new-log", "--db", opened]) == 1
        assert time.monotonic() - started < time_bound(10)
        turn.all("SELECT pg_advisory_unlock(?::int, ?::int)", keys)
    assert "integrator is writing the log" in capsys.readouterr().err
    assert taken(opened) == before


def test_reopen_is_refused_beside_an_engine_that_ran_in_the_last_minutes(
    opened: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An engine's integrator writes `log.alive` once a minute: a reopening beside it changes
    nothing; once each engine is stopped (`--engines-stopped`, as a restore says) it opens the
    new log and prints the MENDARI_LOG_ORIGIN line to set on every instance."""
    monkeypatch.delenv("MENDARI_LOG_ORIGIN", raising=False)
    with AuditStore(opened) as store:
        store.log_alive()
    before = taken(opened)
    assert main(["log", "reopen", "--new-log", "--db", opened]) == 1
    assert "--engines-stopped" in capsys.readouterr().err
    assert taken(opened) == before
    assert main(["log", "reopen", "--new-log", "--engines-stopped", "--db", opened]) == 0
    assert f"\n  MENDARI_LOG_ORIGIN={origin_of(opened)}\n" in capsys.readouterr().out


def test_reopen_needs_a_log_to_replace(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = str(tmp_path / "fresh.db")
    with AuditStore(target) as store:
        trusted  # noqa: B018  (imported for the export's entry)
        with direct(target) as db:
            db.all("DELETE FROM settings WHERE name = 'log.origin'")
        del store
    assert main(["log", "reopen", "--new-log", "--db", target]) == 1
    assert "log" in capsys.readouterr().err
    every_event_is_a_leaf  # noqa: B018
