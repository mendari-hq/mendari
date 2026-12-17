# SPDX-License-Identifier: Apache-2.0
"""A served engine's log, checked from outside (docs/engineering-standard.md, statement 6): the
real `mendari serve`, with sign-in on and two organizations, decides, signs heads, rotates its key
and exports, and whoever follows it with a log reader's key alone (`scripts/check_engine_log.py`)
gives the same bytes to the two verifiers that share no code. Then the operator, who holds the
database and the log's key, cuts the log, rewrites it, forks it or stops exporting it, and both
verifiers refuse it with one code.

The operator's acts are made past the store, with the engine stopped. The follower never reads the
database. Every message, agent and key is synthetic."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from scripts import check_engine_log as check

from mendari import log_format
from mendari.core.audit import GENESIS
from tests.conftest import ROOT
from tests.support.log_http import KEY, REFILL
from tests.support.log_tables import direct, put_back, taken, trusted
from tests.support.served_engine import Served

NEXT = bytes(range(32, 64))
HOUR = 3_600_000
pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not check.VERIFIER.is_file(),
    reason="verifiers/log is not built here (npm ci && npm run build)",
)


@pytest.fixture
def served(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prepare_child_store: Callable[[str | Path], None],
) -> Iterator[Served]:
    engine = Served(db_target, tmp_path, monkeypatch, prepare_child_store)
    entry = trusted(db_target, KEY)  # given to whoever checks by another way than the engine
    said = {"origin": entry.origin, "kind": entry.kind, "from": 1}
    keys = [log_format.key_text(key) for key in entry.keys]
    (tmp_path / "entry.json").write_text(json.dumps({**said, "keys": keys}))
    monkeypatch.setenv(check.KEY, engine.keys["reader:north"])
    try:
        engine.start()
        yield engine
    finally:
        engine.close()


def followed(
    served: Served,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *more: str,
    later: int = 0,
) -> tuple[int, str]:
    """One run of the follower, its clock `later` ms ahead: its exit and all it said."""
    args = check.parser().parse_args(
        ["follow", "--engine", served.base, "--entry", str(tmp_path / "entry.json"),
         "--folder", str(tmp_path / "followed"), *more]
    )  # fmt: skip
    capsys.readouterr()
    code = check.follow(args, clock=lambda: check.now_ms() + later)
    printed = capsys.readouterr()
    return code, printed.out + printed.err


def copied(served: Served, tmp_path: Path) -> Path:
    """The operator's export, and the copy of it that is out of the operator's hands."""
    served.command("log", "export", "--dir", str(tmp_path / "site"))
    away = tmp_path / "archive"
    shutil.copytree(tmp_path / "site", away, dirs_exist_ok=True)
    return away


def test_both_verifiers_follow_a_served_log_through_a_rotation(
    served: Served, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: Any
) -> None:
    first = served.decide("north", REFILL)
    sizes = [served.size()]
    code, said = followed(served, tmp_path, capsys, "--receipt", first["id"])
    assert code == check.VALID, said
    assert f"valid: the receipt of {first['id']}" in said
    assert f"kept: {sizes[0]}\n" in said

    served.decide("south", REFILL)
    sizes.append(served.size())
    archive = copied(served, tmp_path)
    code, said = followed(served, tmp_path, capsys, "--export", str(archive))
    assert code == check.VALID and f"the export's checkpoint of {sizes[1]}" in said, said

    # A rotation, as the runbook has it: the next key introduced, then alone.
    served.stop()
    following = base64.b64encode(NEXT).decode()
    told = served.command("log", "rotate-key", MENDARI_LOG_NEXT_KEY=following)
    assert "is introduced" in told
    monkeypatch.setenv("MENDARI_LOG_KEY", following)
    served.start()
    after = served.decide("north", REFILL)
    served.decide("south", REFILL)
    sizes.append(served.size())
    archive = copied(served, tmp_path)

    # As its owner runs it: a command, its key in the environment alone.
    reader = served.keys["reader:north"]
    script = str(ROOT / "scripts" / "check_engine_log.py")
    entry = ["--entry", str(tmp_path / "entry.json")]
    ran = subprocess.run(
        [sys.executable, script, "follow", "--engine", served.base, *entry, "--folder",
         str(tmp_path / "followed"), "--export", str(archive), "--receipt", after["id"]],
        env=dict(os.environ), capture_output=True, text=True, timeout=120, check=False,
    )  # fmt: skip
    assert ran.returncode == check.VALID, ran.stdout + ran.stderr
    assert f"valid: the receipt of {after['id']}" in ran.stdout
    assert f"kept: {sizes[2]}\n" in ran.stdout
    assert sizes == sorted(set(sizes))
    state = json.loads((tmp_path / "followed" / "typescript.json").read_bytes())
    assert len(state["introductions"]) == 1  # the new key is trusted by what the old one signed

    # What was saved, with the archive's copy, says how long the log was covered by nothing.
    evidence = tmp_path / "followed" / "evidence.jsonl"
    coverage = ["coverage", *entry, "--evidence", str(evidence), "--export", str(archive)]
    assert check.main(coverage) == check.VALID
    said = capsys.readouterr().out
    assert "valid: the export\n" in said and "archive: longest: " in said
    assert f"holds the saved head of {sizes[2]}" in said
    # Nothing the follower printed or kept holds its key, or names who decided what.
    kept = b"".join(p.read_bytes() for p in (tmp_path / "followed").iterdir() if p.is_file())
    for secret in (reader, "south"):
        assert secret not in ran.stdout + ran.stderr and secret.encode() not in kept


# -- an operator who is not to be trusted ---------------------------------------------------------


def _cut(target: str, seq: int, held: Any) -> None:
    """The log's tables as they were, and no event after `seq`."""
    put_back(target, held)
    with direct(target) as db:
        db.all("DELETE FROM audit_events WHERE seq > ?", (seq,))


def _last(target: str) -> int:
    with direct(target) as db:
        return int(db.all("SELECT MAX(seq) FROM audit_events")[0][0])


def _rewrite(target: str) -> None:
    """The first decision's event changed, the chain after it made again, and the log with it:
    the bridge alone is left, for the engine to build and sign over anew."""
    with direct(target) as db:
        rows = db.all(
            "SELECT seq, decision_id, event, payload, created_at FROM audit_events ORDER BY seq"
        )
        changed = min(row[0] for row in rows if row[2] == log_format.DECISION_CREATED)
        previous = GENESIS
        db.all("UPDATE audit_events SET prev_hash = 'x' || hash, hash = 'x' || hash")
        for seq, subject, kind, payload, at in rows:
            if seq == changed:
                said = {**json.loads(payload), "record_sha256": "0" * 64}
                payload = json.dumps(said, sort_keys=True, separators=(",", ":"))
            chained = log_format.event_hash(previous, subject, kind, payload, at)
            db.all(
                "UPDATE audit_events SET payload = ?, prev_hash = ?, hash = ? WHERE seq = ?",
                (payload, previous, chained, seq),
            )
            previous = chained
        for table in ("log_heads", "log_tiles", "log_walked"):
            db.all(f"DELETE FROM {table}")
        db.all("DELETE FROM log_leaves WHERE leaf > 0")
        # With the first key left written down and no head, the engine itself signs nothing more.
        db.all("DELETE FROM settings WHERE name = 'log.root'")


def _accepted(served: Served, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> int:
    """The follower keeps the newest head. A size that is a power of two is gone past: no proof
    from one shows a fork (section 6.4), and the heads are then refused as unproved."""
    served.decide("south", REFILL)
    while (size := served.size()).bit_count() == 1:
        served.decide("south", REFILL)
    code, said = followed(served, tmp_path, capsys)
    assert code == check.VALID and f"kept: {size}\n" in said, said
    return size


@pytest.mark.parametrize("act", ["truncated", "forked", "rewritten"])
def test_both_verifiers_refuse_a_history_changed_by_whoever_holds_the_key(
    served: Served, tmp_path: Path, capsys: pytest.CaptureFixture[str], act: str
) -> None:
    served.decide("north", REFILL)
    served.size()
    served.stop()
    seq, held = _last(served.target), taken(served.target)
    served.start()
    size = _accepted(served, tmp_path, capsys)
    served.stop()
    if act == "rewritten":
        _rewrite(served.target)
    else:
        _cut(served.target, seq, held)
    served.start()
    if act == "truncated":
        assert served.size() < size
        # The engine can give no proof up to a head it no longer has: never shown consistent.
        expected = [f"consistency at {served.size()}"] * 2
    else:
        while served.size() <= size:
            served.decide("north", REFILL)
        # Shown by the proof, then kept: a client that saw a fork says so from then on.
        expected = [f"fork at {served.size()}", "fork"]
    for refusal in expected:
        code, said = followed(served, tmp_path, capsys)
        assert code == check.REFUSED, said
        assert f"refused: the engine's head of {served.size()}: {refusal}\n" in said, said
        assert ("serves a smaller head than it did" in said) == (act == "truncated")
        assert f"kept: {size}\n" in said
    # The same saved heads show it to anyone, with the engine gone.
    served.stop()
    evidence = tmp_path / "followed" / "evidence.jsonl"
    entry = str(tmp_path / "entry.json")
    code = check.main(["coverage", "--entry", entry, "--evidence", str(evidence)])
    said = capsys.readouterr().out
    if act == "truncated":
        assert "unproved: 2 saved heads" in said
    else:
        assert code == check.REFUSED and "refused: 2 saved heads: fork" in said


def test_both_verifiers_refuse_an_export_left_behind_and_a_stopped_log_is_late(
    served: Served, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: Any
) -> None:
    served.decide("north", REFILL)
    exported = served.size()
    archive = ("--export", str(copied(served, tmp_path)))
    size = _accepted(served, tmp_path, capsys)
    assert size > exported
    code, said = followed(served, tmp_path, capsys, *archive)  # within the hour: the export's lag
    assert code == check.VALID, said
    code, said = followed(served, tmp_path, capsys, *archive, later=HOUR + 60_000)
    assert code == check.REFUSED, said
    assert f"the export's checkpoint of {exported}: stale_export at {size}" in said
    # An engine that signs no more: each head verifies, and is old.
    served.stop()
    monkeypatch.delenv("MENDARI_LOG_KEY")
    served.start()
    code, said = followed(served, tmp_path, capsys, later=2 * HOUR + 60_000)
    assert code == check.LATE and "the log is stale, or stopped" in said, said


def test_a_receipt_of_another_decision_is_refused(
    served: Served, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: Any
) -> None:
    """An engine that answers with a valid receipt of another decision than the one asked for."""
    one, other = (served.decide("north", REFILL)["id"] for _ in range(2))
    real = check.Engine.get

    def swapped(self: check.Engine, path: str, cap: int) -> tuple[int, bytes]:
        return real(self, path.replace(one, other), cap)

    monkeypatch.setattr(check.Engine, "get", swapped)
    code, said = followed(served, tmp_path, capsys, "--receipt", one)
    assert code == check.REFUSED and f"refused: the receipt of {one}: event_hash" in said, said
