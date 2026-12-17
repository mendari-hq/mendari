# SPDX-License-Identifier: Apache-2.0
"""The longest time nothing outside the operator's hands covered a log
(`scripts/check_engine_log.py coverage`; docs/operations/log-export.md), over synthetic logs whose
gaps are known: each head's signed time and its arrival outside are chosen here, so every figure
is worked out by hand. Also what a follower reads, and refuses to read."""

from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripts import check_engine_log as check

from tests.support import log_writer as w

ORIGIN = "coverage.example/mendari/log"
KEY = w.Key("coverage")
START = 1_700_000_000_000
MINUTE, HOUR = 60_000, 3_600_000
BUILT = shutil.which("node") is not None and check.VERIFIER.is_file()
built = pytest.mark.skipif(not BUILT, reason="verifiers/log is not built here")


class Log:
    """An engine's log of `count` events a second apart, its heads signed when a test says."""

    def __init__(self, count: int = 300, word: str = "case"):
        events = [
            w.Event("engine", n, w.stamp(START - HOUR + n * 1_000), "north", f"{word}-{n}", "k",
                    w.canonical({"org": "north"}))
            for n in range(1, count)
        ]  # fmt: skip
        self.leaves = w.laid(w.Opened(ORIGIN), events)
        self.tree = w.tree_of(self.leaves)
        self.entry = w.entry(ORIGIN, KEY)
        self.keys = w.log_keys(self.entry)

    def note(self, size: int, signed: int) -> str:
        return w.note(w.head_text(ORIGIN, size, self.tree.root(size), signed), ORIGIN, KEY)

    def seen(
        self, received: int, size: int, signed: int, against: int = 0, source: str = check.ENGINE
    ) -> check.Observation:
        proof = self.tree.consistency(*sorted((against, size))) if against else []
        note = self.note(size, signed)
        return check.Observation(received, source, note, against, tuple(proof), self.keys.encode())


def entry_file(log: Log, tmp_path: Path) -> str:
    path = tmp_path / "entry.json"
    path.write_text(json.dumps(log.entry))
    return str(path)


def evidence(tmp_path: Path, *seen: check.Observation) -> str:
    path = tmp_path / "evidence.jsonl"
    path.write_bytes(b"".join(one.line() for one in seen))
    return str(path)


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1_000, UTC).isoformat()


def ran(
    log: Log, tmp_path: Path, capsys: pytest.CaptureFixture[str], until: int, *args: str
) -> tuple[int, dict[str, str], str]:
    """The exit, the first line said under each name, and all of it."""
    code = check.main(
        ["coverage", "--entry", entry_file(log, tmp_path), "--until", iso(until), *args]
    )
    printed = capsys.readouterr()
    told: dict[str, str] = {}
    for line in printed.out.splitlines():
        name, _, rest = line.rpartition(": ") if line.count(": ") == 1 else ("", "", "")
        told.setdefault(name or line, rest)
        parts = line.split(": ", 2)
        if len(parts) == 3:
            told.setdefault(f"{parts[0]}: {parts[1]}", parts[2])
    return code, told, printed.out + printed.err


def test_a_known_gap_runs_from_a_signature_to_the_next_heads_arrival(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Heads signed at 0, 10 and 70 minutes reach the outside at 1, 12 and 75. What was chained
    just after minute 10 waited until 75: 65 minutes, 63 of them by the outside clock alone."""
    log = Log()
    path = evidence(
        tmp_path,
        log.seen(START + 1 * MINUTE, 10, START),
        log.seen(START + 12 * MINUTE, 100, START + 10 * MINUTE, 10),
        log.seen(START + 75 * MINUTE, 299, START + 70 * MINUTE, 100),
    )
    code, told, said = ran(log, tmp_path, capsys, START + 80 * MINUTE, "--evidence", path)
    assert code == check.VALID, said
    longest = told["outside: longest"]
    assert longest.startswith(f"{65 * MINUTE} ms, from 2023-11-14T22:23:20.000+00:00"), said
    assert "a head of 100" in longest and "a head of 299" in longest
    assert f"{63 * MINUTE} ms by the outside clock alone" in longest
    assert told["outside: now"].startswith(f"{10 * MINUTE} ms"), said  # 70 to 80
    # Nothing came from an archive: that is said, and no figure is given for it.
    assert "archive: no head: nothing is covered" in said
    assert "assumes: each gap starts at a time the operator signed." in said


def test_the_archive_is_measured_apart_from_what_the_engine_served(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = Log()
    path = evidence(
        tmp_path,
        log.seen(START, 10, START),
        log.seen(START + 1, 10, START, 10, check.EXPORT),
        log.seen(START + 30 * MINUTE, 100, START + 30 * MINUTE, 10),
        log.seen(START + 60 * MINUTE, 200, START + 60 * MINUTE, 100),
        # The same old checkpoint again covers nothing new: it ends no gap.
        log.seen(START + 60 * MINUTE + 1, 10, START, 200, check.EXPORT),
        log.seen(START + 90 * MINUTE, 200, START + 60 * MINUTE, 200, check.EXPORT),
    )
    until = START + 90 * MINUTE
    code, told, said = ran(log, tmp_path, capsys, until, "--evidence", path)
    assert code == check.VALID, said
    assert told["outside: longest"].startswith(f"{30 * MINUTE} ms"), said
    assert told["archive: longest"].startswith(f"{90 * MINUTE} ms"), said
    # A bound is each timeline's own.
    bound = ("--evidence", path, "--at-most")
    assert ran(log, tmp_path, capsys, until, *bound, "outside=1800")[0] == check.VALID
    code, _, said = ran(log, tmp_path, capsys, until, *bound, "archive=3600")
    assert code == check.LATE and "late: archive: a gap is over 3600 s" in said


def test_a_bound_on_an_archive_never_seen_is_late(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = Log()
    path = evidence(tmp_path, log.seen(START, 10, START))
    for name in ("archive", "store"):
        code, _, said = ran(
            log, tmp_path, capsys, START, "--evidence", path, "--at-most", f"{name}=99999"
        )
        assert code == check.LATE and f"late: {name}: nothing covers the log" in said


def test_a_gap_still_open_counts_and_a_heartbeat_ends_one_without_leaves(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = Log()
    path = evidence(
        tmp_path,
        log.seen(START, 10, START),
        log.seen(START + 5 * MINUTE, 20, START + 5 * MINUTE, 10),
        log.seen(START + HOUR, 20, START + HOUR, 20),  # the same tree, signed again
    )
    code, told, said = ran(log, tmp_path, capsys, START + 4 * HOUR, "--evidence", path)
    assert code == check.VALID, said
    assert told["outside: longest"].startswith(f"{3 * HOUR} ms") and "still open" in said
    assert told["outside: longest that added leaves"].startswith(f"{5 * MINUTE} ms"), said


def test_the_signers_clock_lengthens_a_gap_and_never_shortens_one_past_an_arrival(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Signed five minutes ahead of the outside clock: the gap starts at the arrival, not later.
    Signed an hour behind: the gap is an hour longer, beside the arrivals' own figure."""
    log = Log()
    for signed, gap in ((START + 5 * MINUTE, 20 * MINUTE), (START - HOUR, 80 * MINUTE)):
        path = evidence(
            tmp_path,
            log.seen(START, 10, signed),
            log.seen(START + 20 * MINUTE, 20, START + 20 * MINUTE, 10),
        )
        _, told, said = ran(log, tmp_path, capsys, START + 20 * MINUTE, "--evidence", path)
        assert told["outside: longest"].startswith(f"{gap} ms"), said
        assert f"{20 * MINUTE} ms by the outside clock alone" in told["outside: longest"]


def test_an_outside_clock_that_went_back_gives_no_figure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = Log()
    path = evidence(tmp_path, log.seen(START + 1, 10, START), log.seen(START, 20, START, 10))
    code, _, said = ran(log, tmp_path, capsys, START + HOUR, "--evidence", path)
    assert code == check.NO_VERDICT and "clock went back before line 2" in said
    assert "longest" not in said
    # Nor does a time before the last head arrived.
    path = evidence(tmp_path, log.seen(START + HOUR, 10, START))
    code, _, said = ran(log, tmp_path, capsys, START, "--evidence", path)
    assert code == check.NO_VERDICT and "arrived after" in said


def test_a_saved_fork_is_refused_and_covers_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log, other = Log(), Log(word="other")
    forked = other.seen(START + 10 * MINUTE, 100, START + 10 * MINUTE, 10)
    path = evidence(tmp_path, log.seen(START, 10, START), forked)
    code, told, said = ran(log, tmp_path, capsys, START + HOUR, "--evidence", path)
    assert code == check.REFUSED and "refused: 1 saved heads: fork" in said
    assert told["outside: longest"].startswith(f"{HOUR} ms"), said  # the fork ended no gap


def test_a_head_with_no_proof_covers_nothing_and_is_counted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = Log()
    unproved = check.Observation(
        START + 10 * MINUTE, check.ENGINE, log.note(100, START), 10, (), log.keys.encode()
    )
    lost = log.seen(START + 20 * MINUTE, 200, START)  # by a follower that had lost its state
    unknown = log.seen(START + 30 * MINUTE, 200, START, 150)  # from a head that was not saved
    path = evidence(tmp_path, log.seen(START, 10, START), unproved, lost, unknown)
    code, told, said = ran(log, tmp_path, capsys, START + HOUR, "--evidence", path)
    assert code == check.VALID and "unproved: 3 saved heads" in said
    assert told["outside: longest"].startswith(f"{HOUR} ms"), said


def test_a_save_cut_short_is_no_head_and_a_line_that_is_none_is_no_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = Log()
    path = Path(evidence(tmp_path, log.seen(START, 10, START)))
    whole = path.read_bytes()
    path.write_bytes(whole + whole[:-9])
    code, told, said = ran(log, tmp_path, capsys, START + 1, "--evidence", str(path))
    assert code == check.VALID and told["outside: longest"].startswith("1 ms"), said
    for wrong in (b"{}\n", b"[]\n", b"x\n", whole.replace(b'"engine"', b'"other"')):
        path.write_bytes(whole + wrong)
        code, _, said = ran(log, tmp_path, capsys, START + 1, "--evidence", str(path))
        assert code == check.NO_VERDICT and "line 2 of the evidence" in said


# -- a whole export, and the store's own listing --------------------------------------------------


def whole(log: Log, tmp_path: Path, signed: Sequence[tuple[int, int]]) -> Path:
    folder = tmp_path / "export"
    size = signed[-1][0]
    notes = [log.note(*head) for head in signed]
    for name, data in w.exported(log.leaves[:size], log.keys, notes).items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    return folder


def listing(tmp_path: Path, stored: dict[tuple[int, int], int], **more: Any) -> str:
    """As `aws s3api list-object-versions` prints it, under a deployment's prefix."""
    versions = [
        {"Key": f"a-path/heads/{size:020d}-{signed:020d}", "LastModified": iso(at)}
        for (size, signed), at in stored.items()
    ]
    path = tmp_path / "listing.json"
    path.write_text(json.dumps({"Versions": versions, **more}))
    return str(path)


@built
def test_a_stores_listing_times_each_head_of_a_whole_export(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Stored 30 s after each signature, but for the one at minute 60, stored two hours late: what
    came after minute 30 waited until 180, and the seconds a store leaves out count."""
    log = Log()
    signed = [(10, START), (100, START + 30 * MINUTE), (280, START + 60 * MINUTE)]
    folder = whole(log, tmp_path, signed)
    at = {head: head[1] + 30_000 for head in signed}
    at[signed[2]] = START + 180 * MINUTE
    until = START + 181 * MINUTE
    args = ("--export", str(folder), "--listing", listing(tmp_path, at))
    code, told, said = ran(log, tmp_path, capsys, until, *args)
    assert code == check.VALID and "valid: the export" in said, said
    assert told["store: longest"].startswith(f"{150 * MINUTE + 999} ms"), said
    # A head whose object is not listed was never shown to be stored.
    del at[signed[1]]
    args = ("--export", str(folder), "--listing", listing(tmp_path, at))
    _, told, said = ran(log, tmp_path, capsys, until, *args)
    assert "store: 1 of 3 heads are not in its listing" in said
    assert told["store: longest"].startswith(f"{180 * MINUTE + 999} ms"), said


def test_of_an_objects_versions_the_latest_counts(tmp_path: Path) -> None:
    key = f"heads/{10:020d}-{START:020d}"
    versions = [{"Key": key, "LastModified": iso(START + n)} for n in (9_000, 1_000)]
    path = tmp_path / "listing.json"
    path.write_text(json.dumps({"Versions": versions, "Contents": [{"Key": "checkpoint"}]}))
    assert check.stored_at(path) == {key: START + 9_999}
    no_zone = {"Versions": [{"Key": key, "LastModified": "2026-01-01T00:00:00"}]}
    listings: tuple[Any, ...] = ([], no_zone)
    for wrong in listings:
        path.write_text(json.dumps(wrong))
        with pytest.raises(check.NoVerdict):
            check.stored_at(path)


@built
def test_an_export_of_another_history_than_the_saved_heads_is_a_fork(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each is valid alone: only the saved head shows that the export is another log."""
    log, other = Log(), Log(word="other")
    path = evidence(tmp_path, log.seen(START, 270, START))
    good = whole(log, tmp_path / "good", [(280, START + MINUTE)])
    args = ("--evidence", path, "--export")
    code, _, said = ran(log, tmp_path, capsys, START + HOUR, *args, str(good))
    assert code == check.VALID and "holds the saved head of 270" in said, said
    bad = whole(other, tmp_path / "bad", [(280, START + MINUTE)])
    code, _, said = ran(log, tmp_path, capsys, START + HOUR, *args, str(bad))
    assert code == check.REFUSED
    assert "valid: the export\n" in said
    assert "refused: the export against the saved heads: fork at 270" in said
    # And one that is no valid log is refused by both verifiers.
    tile = next((good / "tile" / "0").iterdir())
    tile.write_bytes(bytes(32) + tile.read_bytes()[32:])
    code, _, said = ran(log, tmp_path, capsys, START + HOUR, *args, str(good))
    assert code == check.REFUSED and "refused: the export: tiles" in said, said


# -- what a follower reads, and from where --------------------------------------------------------


def follower(log: Log, tmp_path: Path, *args: str) -> Any:
    return check.parser().parse_args(
        ["follow", "--entry", entry_file(log, tmp_path), "--folder", str(tmp_path / "followed"),
         "--engine", "https://engine.example", *args]
    )  # fmt: skip


def serving(log: Log, size: int, signed: int, asked: list[httpx.Request]) -> httpx.MockTransport:
    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        if request.url.path.endswith("/head"):
            note = log.note(size, signed)
            return httpx.Response(200, json={"origin": ORIGIN, "note": note})
        if request.url.path.endswith("keys") or request.url.path.endswith("keys.json"):
            return httpx.Response(200, text=log.keys)
        if request.url.path.endswith("checkpoint"):
            return httpx.Response(200, text=log.note(size, signed))
        first, second = (int(request.url.params[name]) for name in ("from", "to"))
        proof = [w.b64(held) for held in log.tree.consistency(first, second)]
        return httpx.Response(200, json={"proof": proof})

    return httpx.MockTransport(answer)


@built
def test_the_key_is_read_from_the_environment_and_goes_to_the_engine_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    log, asked = Log(), list[httpx.Request]()
    args = follower(log, tmp_path, "--export", "https://archive.example/path")
    monkeypatch.delenv(check.KEY, raising=False)
    with pytest.raises(check.NoVerdict, match="no argument"):
        check.follow(args)
    monkeypatch.setenv(check.KEY, "ohk_not-a-real-one")
    transport = serving(log, 10, START, asked)
    assert check.follow(args, clock=lambda: START, transport=transport) == check.VALID
    by_host = {request.url.host: "authorization" in request.headers for request in asked}
    assert by_host == {"engine.example": True, "archive.example": False}
    said = capsys.readouterr()
    kept = b"".join(p.read_bytes() for p in (tmp_path / "followed").rglob("*") if p.is_file())
    assert "ohk_" not in said.out + said.err and b"ohk_" not in kept


@built
def test_a_head_seen_again_is_not_saved_again_and_an_old_one_is_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    log = Log()
    monkeypatch.setenv(check.KEY, "ohk_not-a-real-one")
    args, transport = follower(log, tmp_path), serving(log, 10, START, [])
    for at, code in ((0, check.VALID), (2 * HOUR, check.VALID), (2 * HOUR + 1, check.LATE)):
        assert check.follow(args, clock=lambda at=at: START + at, transport=transport) == code  # type: ignore[misc]
    assert "late: the newest head was signed 7200001 ms ago" in capsys.readouterr().out
    assert len(list(check.observations(tmp_path / "followed" / "evidence.jsonl"))) == 1


@pytest.mark.parametrize(
    "engine",
    ["http://engine.example", "https://who:secret@engine.example", "ftp://engine.example"],
)
def test_a_key_is_sent_over_https_alone(tmp_path: Path, engine: str) -> None:
    with pytest.raises(check.NoVerdict) as refused:
        check.Engine(engine, "ohk_not-a-real-one")
    assert "secret" not in str(refused.value)


@built
def test_an_export_read_through_the_engine_and_a_redirect_are_no_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    log = Log()
    monkeypatch.setenv(check.KEY, "ohk_not-a-real-one")
    args = follower(log, tmp_path, "--export", "https://engine.example/api/log")
    transport = serving(log, 10, START, [])
    assert check.follow(args, clock=lambda: START, transport=transport) == check.NO_VERDICT
    assert "another host than the engine" in capsys.readouterr().err
    away = httpx.MockTransport(
        lambda request: httpx.Response(302, headers={"location": "https://elsewhere.example/"})
    )
    assert check.follow(follower(log, tmp_path), transport=away) == check.NO_VERDICT
    assert "served no head (302)" in capsys.readouterr().err


@built
def test_verifiers_that_disagree_are_said_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A stand-in for the second verifier that refuses what the first accepts."""
    log = Log()
    monkeypatch.setenv(check.KEY, "ohk_not-a-real-one")
    stub = tmp_path / "cli.js"
    stub.write_text('console.log("refused: signature at 10"); process.exitCode = 20;')
    args = follower(log, tmp_path, "--verifier", str(stub))
    transport = serving(log, 10, START, [])
    assert check.follow(args, clock=lambda: START, transport=transport) == check.DISAGREE
    assert "python says valid, typescript says signature at 10" in capsys.readouterr().out


def test_the_root_of_a_stream_of_leaves_is_the_trees() -> None:
    tree = Log(300).tree
    for size in (1, 2, 3, 7, 8, 255, 256, 257, 300):
        assert check.tree_root(iter(tree.hashes[:size])) == tree.root(size)
