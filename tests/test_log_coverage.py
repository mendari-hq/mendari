# SPDX-License-Identifier: Apache-2.0
"""The longest time nothing outside the operator's hands covered a log
(`scripts/check_engine_log.py coverage`; docs/operations/log-export.md), over synthetic logs whose
gaps are known: each head's signed time and its arrival outside are chosen here, so every figure
is worked out by hand. Also what a follower reads, and refuses to read."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripts import check_engine_log as check

from mendari.client import LogHeads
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
        given = check.Given(against, tuple(proof), self.keys.encode())
        return check.Observation(received, source, note, given)

    def receipt(self, index: int, size: int, signed: int) -> dict[str, Any]:
        leaf = self.leaves[index]
        assert isinstance(leaf, w.Event)
        return {
            "format": "mendari.log-receipt/1",
            "origin": ORIGIN,
            "index": index,
            "leaf": w.b64(leaf.entry()),
            "proof": [w.b64(held) for held in self.tree.inclusion(index, size)],
            "head": self.note(size, signed),
            "event": {"payload": leaf.payload},
        }


def entry_file(log: Log, tmp_path: Path) -> str:
    path = tmp_path / "entry.json"
    path.write_text(json.dumps(log.entry))
    return str(path)


def evidence(tmp_path: Path, *seen: check.Observation) -> str:
    path = tmp_path / "evidence.jsonl"
    path.write_bytes(b"".join(written(one) for one in seen))
    return str(path)


def written(one: check.Observation) -> bytes:
    return one.line() + (b"" if one.given is None else one.given.line(one.note))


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
    assert code == check.NO_VERDICT and "clock went back before line 3" in said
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


def test_a_head_the_engine_proved_nothing_of_is_refused_as_the_follower_refused_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A log cut short: a smaller head signed later, and no proof that the one before extends it."""
    log = Log()
    nothing = check.Given(299, (), log.keys.encode())
    cut = replace(log.seen(START + 2 * HOUR, 100, START + 2 * HOUR), given=nothing)
    path = evidence(
        tmp_path, log.seen(START, 10, START), log.seen(START + HOUR, 299, START + HOUR, 10), cut
    )
    code, told, said = ran(log, tmp_path, capsys, START + 3 * HOUR, "--evidence", path)
    assert code == check.REFUSED and "refused: 1 saved heads: consistency" in said
    assert told["outside: now"].startswith(f"{2 * HOUR} ms"), said  # it ended no gap


@pytest.mark.parametrize("which", ["alone", "lost", "unknown", "behind"])
def test_a_head_never_shown_to_extend_the_others_is_no_verdict_and_covers_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], which: str
) -> None:
    log = Log()
    after = START + 20 * MINUTE
    unshown = {
        "alone": replace(log.seen(after, 200, after), given=None),  # nothing came with it
        "lost": log.seen(after, 200, after),  # by a follower that had lost its state
        "unknown": log.seen(after, 200, after, 150),  # from a head that was not saved
        "behind": log.seen(after, 200, after, 10),  # from an older head than the newest
    }[which]
    path = evidence(
        tmp_path, log.seen(START, 10, START), log.seen(START + 1, 100, START + 1, 10), unshown
    )
    code, told, said = ran(log, tmp_path, capsys, START + HOUR, "--evidence", path)
    assert code == check.NO_VERDICT and "NO VERDICT: 1 saved heads were never shown" in said
    assert told["outside: now"].startswith(f"{HOUR - 1} ms"), said


def test_a_head_nothing_came_with_still_shows_a_fork_at_a_size_already_held(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log, other = Log(), Log(word="other")
    for word, expected in ((other, check.REFUSED), (log, check.VALID)):
        bare = replace(word.seen(START + MINUTE, 10, START + MINUTE), given=None)
        path = evidence(tmp_path, log.seen(START, 10, START), bare)
        code, _, said = ran(log, tmp_path, capsys, START + HOUR, "--evidence", path)
        assert code == expected, said


def test_evidence_with_no_head_is_no_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = Log()
    code, _, said = ran(log, tmp_path, capsys, START, "--evidence", evidence(tmp_path))
    assert code == check.NO_VERDICT and "NO VERDICT: outside: no head that holds" in said


def test_a_save_cut_short_is_no_head_and_a_line_that_is_none_is_no_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = Log()
    path = Path(evidence(tmp_path, log.seen(START, 10, START)))
    whole = path.read_bytes()
    path.write_bytes(whole + whole[:20])
    code, told, said = ran(log, tmp_path, capsys, START + 1, "--evidence", str(path))
    assert code == check.VALID and told["outside: longest"].startswith("1 ms"), said
    stray = check.Given(0, (), None).line("of no head saved")
    for wrong in (b"{}\n", b"[]\n", b"x\n", whole.replace(b'"engine"', b'"other"'), stray):
        path.write_bytes(whole + wrong)
        code, _, said = ran(log, tmp_path, capsys, START + 1, "--evidence", str(path))
        assert code == check.NO_VERDICT and "line 3 of the evidence" in said


# -- a whole export, and the store's own listing --------------------------------------------------


def whole(log: Log, tmp_path: Path, signed: Sequence[tuple[int, int]]) -> Path:
    folder = tmp_path / "export"
    size = signed[-1][0]
    notes = [log.note(*head) for head in signed]
    for name, data in w.exported(log.leaves[:size], log.keys, notes).items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    return folder


def stored(log: Log, size: int, signed: int, at: int, **more: Any) -> dict[str, Any]:
    note = log.note(size, signed).encode()
    return {
        "Key": f"a-path/heads/{size:020d}-{signed:020d}",
        "LastModified": iso(at),
        "Size": len(note),
        "ETag": f'"{hashlib.md5(note, usedforsecurity=False).hexdigest()}"',
        **more,
    }


def listing(tmp_path: Path, versions: Sequence[dict[str, Any]], **more: Any) -> str:
    """As `aws s3api list-object-versions` prints it, under a deployment's prefix."""
    path = tmp_path / "listing.json"
    path.write_text(json.dumps({"Versions": versions, **more}))
    return str(path)


def first_tile(folder: Path) -> Path:
    """The first full tile of level 0, by name: a listing's order is the file system's, and a
    partial tile is a folder (`001.p`) beside them."""
    return min(path for path in (folder / "tile" / "0").iterdir() if path.is_file())


@built
def test_a_stores_listing_times_each_head_of_a_whole_export(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Stored 30 s after each signature, but for the one at minute 60, stored two hours late: what
    came after minute 30 waited until 180, and the seconds a store leaves out count."""
    log = Log()
    signed = [(10, START), (100, START + 30 * MINUTE), (280, START + 60 * MINUTE)]
    folder = whole(log, tmp_path, signed)
    times = (START + 30_000, START + 30 * MINUTE + 30_000, START + 180 * MINUTE)
    versions = [stored(log, *head, at) for head, at in zip(signed, times, strict=True)]
    until = START + 181 * MINUTE
    args = ("--export", str(folder), "--listing", listing(tmp_path, versions))
    code, told, said = ran(log, tmp_path, capsys, until, *args)
    assert code == check.VALID and "valid: the export" in said, said
    assert told["store: longest"].startswith(f"{150 * MINUTE + 999} ms"), said
    # A head whose object is not listed was never shown to be stored, nor one whose name is there
    # with other bytes, or with nothing that says which.
    del versions[1]
    args = ("--export", str(folder), "--listing", listing(tmp_path, versions))
    _, told, said = ran(log, tmp_path, capsys, until, *args)
    assert "store: 1 of 3 heads are not in its listing" in said
    assert told["store: longest"].startswith(f"{180 * MINUTE + 999} ms"), said
    for wrong in ({"ETag": f'"{"0" * 32}"'}, {"ETag": None}, {"Size": 1}, {"Size": None}):
        held = {name: value for name, value in wrong.items() if value is not None}
        other = stored(log, *signed[1], times[1])
        other = {name: value for name, value in other.items() if name not in wrong} | held
        args = ("--export", str(folder), "--listing", listing(tmp_path, [*versions, other]))
        _, told, said = ran(log, tmp_path, capsys, until, *args)
        assert "store: 1 of 3 heads are listed without the size and the ETag" in said, said
        assert told["store: longest"].startswith(f"{180 * MINUTE + 999} ms"), said
    assert "a listing is the store's own, made by someone the operator does not control" in said
    # A store that holds none of them covers nothing.
    args = ("--export", str(folder), "--listing", listing(tmp_path, []))
    code, _, said = ran(log, tmp_path, capsys, until, *args)
    assert code == check.NO_VERDICT and "NO VERDICT: store: no head that holds" in said


def test_of_an_objects_versions_the_latest_that_is_the_head_counts(tmp_path: Path) -> None:
    log, path = Log(), tmp_path / "listing.json"
    key = f"heads/{10:020d}-{START:020d}"
    notes = {key: log.note(10, START)}
    versions = [stored(log, 10, START, START + n) for n in (9_000, 1_000)]
    versions.append(stored(log, 10, START, START + 20_000, ETag='"another"'))
    listing(tmp_path, versions, Contents=[{"Key": "checkpoint"}])
    assert check.stored_at(path, notes) == {key: START + 9_999}
    assert check.stored_at(path, {}) == {}
    no_zone = {"Versions": [{"Key": key, "LastModified": "2026-01-01T00:00:00"}]}
    listings: tuple[Any, ...] = ([], no_zone)
    for wrong in listings:
        path.write_text(json.dumps(wrong))
        with pytest.raises(check.NoVerdict):
            check.stored_at(path, notes)


@built
def test_an_export_that_holds_a_link_is_no_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The two verifiers differ on one: it is the copy that is wrong, and neither of them."""
    log = Log()
    folder = whole(log, tmp_path, [(280, START)])
    moved = tmp_path / "elsewhere"
    tile = first_tile(folder)
    tile.rename(moved)
    tile.symlink_to(moved)
    path = evidence(tmp_path, log.seen(START, 270, START))
    args = ("--evidence", path, "--export", str(folder))
    code, _, said = ran(log, tmp_path, capsys, START + HOUR, *args)
    assert code == check.NO_VERDICT and "holds a link" in said and "DISAGREE" not in said, said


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
    tile = first_tile(good)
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
    [
        "http://engine.example",
        "https://who:secret@engine.example",
        "ftp://engine.example",
        "https://engine.example?a=secret",
        "https://engine.example:secret",
        "https://engine.example:99999",
        "https://",
        "https://[",
    ],
)
def test_a_key_is_sent_over_https_alone_to_an_address(tmp_path: Path, engine: str) -> None:
    with pytest.raises(check.NoVerdict) as refused:
        check.Engine(engine, "ohk_not-a-real-one")
    assert "secret" not in str(refused.value)


@built
@pytest.mark.parametrize(
    "export",
    [
        "https://engine.example/api/log",
        "https://ENGINE.example:443/api/log",
        "https://engine.example./api/log",
        "https://engine.example:8443/api/log",
        "http://archive.example",
        "https://archive.example:none",
    ],
)
def test_an_export_is_read_over_https_from_another_host_than_the_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], export: str
) -> None:
    log = Log()
    monkeypatch.setenv(check.KEY, "ohk_not-a-real-one")
    args = follower(log, tmp_path, "--export", export)
    transport = serving(log, 10, START, [])
    assert check.follow(args, clock=lambda: START, transport=transport) == check.NO_VERDICT
    said = capsys.readouterr()
    assert "another host than the engine" in said.err or "is no address" in said.err
    assert "the export's checkpoint" not in said.out


@built
def test_a_redirect_is_no_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(check.KEY, "ohk_not-a-real-one")
    away = httpx.MockTransport(
        lambda request: httpx.Response(302, headers={"location": "https://elsewhere.example/"})
    )
    assert check.follow(follower(Log(), tmp_path), transport=away) == check.NO_VERDICT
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


class Operator:
    """An engine and its export, as whoever runs them would have them answer: `drops` names the
    routes (`head`, `keys`, `proof`, `receipt`, `log-keys.json`) that close the connection."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, *more: str):
        monkeypatch.setenv(check.KEY, "ohk_not-a-real-one")
        self.folder, self._capsys = tmp_path / "followed", capsys
        self.evidence = self.folder / "evidence.jsonl"
        self.log = self.archive = Log()
        self.drops = set[str]()
        self.args = follower(self.log, tmp_path, "--export", "https://archive.example", *more)
        self.served = self.exported = (10, START)
        self.receipts: dict[str, dict[str, Any]] = {}

    def serve(self, size: int, at: int, log: Log | None = None, *, export: bool = True) -> None:
        self.log, self.served = log or self.log, (size, at)
        if export:
            self.archive, self.exported = self.log, self.served

    def _answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        name = next(
            (n for n in ("proof", "receipt") if f"/{n}" in path), path.rpartition("/")[2]
        )  # fmt: skip
        if name in self.drops:
            raise httpx.ConnectError("closed", request=request)
        if name == "receipt":
            return httpx.Response(200, json=self.receipts[path.rpartition("/")[2]])
        if name == "checkpoint":
            return httpx.Response(200, text=self.archive.note(*self.exported))
        return serving(self.log, *self.served, []).handle_request(request)

    def followed(self, at: int) -> tuple[int, str]:
        transport = httpx.MockTransport(self._answer)
        self._capsys.readouterr()
        code = check.follow(self.args, clock=lambda: at, transport=transport)
        printed = self._capsys.readouterr()
        return code, printed.out + printed.err

    def covered(self, until: int) -> tuple[int, str]:
        self._capsys.readouterr()
        entry = ("--entry", self.args.entry, "--until", iso(until))
        code = check.main(["coverage", *entry, "--evidence", str(self.evidence)])
        printed = self._capsys.readouterr()
        return code, printed.out + printed.err

    def saved(self) -> list[str]:
        lines = [json.loads(line) for line in self.evidence.read_text().splitlines()]
        return [line["note"] for line in lines if "note" in line]


@pytest.fixture
def operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Operator:
    return Operator(tmp_path, monkeypatch, capsys)


@built
@pytest.mark.parametrize("gone", [{"proof"}, {"head", "keys", "proof"}])
def test_an_engine_that_drops_the_connection_does_not_put_the_export_off(
    operator: Operator, gone: set[str]
) -> None:
    """The export stands at 50 while the engine's head of 100 has waited five hours."""
    assert operator.followed(START)[0] == check.VALID
    operator.serve(100, START + 1, export=False)
    assert operator.followed(START + 1)[0] == check.VALID
    operator.drops, operator.exported = gone, (50, START + 1)
    code, said = operator.followed(START + 5 * HOUR)
    assert code == check.REFUSED, said
    assert "refused: the export's checkpoint of 50: stale_export at 100" in said
    assert operator.log.note(50, START + 1) in operator.saved()


@built
def test_an_export_no_proof_could_be_asked_for_is_saved_and_no_verdict(operator: Operator) -> None:
    """Within the export's hour nothing is late, and no one can say the two are one history."""
    assert operator.followed(START)[0] == check.VALID
    operator.drops, operator.exported = {"head", "proof"}, (50, START + 1)
    code, said = operator.followed(START + 2)
    assert code == check.NO_VERDICT and "refused" not in said, said
    assert operator.log.note(50, START + 1) in operator.saved()
    # Its keys come from whoever holds the export: they cannot undo that its head was seen.
    operator.drops, operator.exported = {"log-keys.json"}, (60, START + 2)
    assert operator.followed(START + 3)[0] == check.NO_VERDICT
    assert operator.log.note(60, START + 2) in operator.saved()


@built
@pytest.mark.parametrize("gone", ["keys", "proof"])
def test_a_forked_head_is_saved_whatever_the_engine_then_drops_and_asked_about_again(
    operator: Operator, gone: str
) -> None:
    good, other = operator.log, Log(word="other")
    assert operator.followed(START)[0] == check.VALID
    operator.serve(100, START + 1, other, export=False)
    operator.drops = {gone}
    code, said = operator.followed(START + 1)
    assert code == check.NO_VERDICT, said
    assert other.note(100, START + 1) in operator.saved()
    code, said = operator.covered(START + 2)
    assert code == check.NO_VERDICT and "1 saved heads were never shown" in said
    # The operator goes back to the first history, with every proof of it: the head it once served
    # is still asked about, and no proof of that one holds.
    operator.drops = set()
    operator.serve(120, START + 3, good)
    code, said = operator.followed(START + 3)
    assert code == check.REFUSED, said
    assert "valid: the engine's head of 120" in said
    assert "refused: an earlier head of 100, asked again: fork at 100" in said
    assert operator.covered(START + 4)[0] == check.REFUSED
    code, said = operator.followed(START + 4)  # and both verifiers say so from then on
    assert code == check.REFUSED and "refused: the engine's head of 120: fork" in said, said


@built
def test_a_head_the_engine_proves_later_covers_from_when_it_was_first_seen(
    operator: Operator,
) -> None:
    assert operator.followed(START)[0] == check.VALID
    operator.serve(100, START + MINUTE)
    operator.drops = {"proof"}
    assert operator.followed(START + MINUTE)[0] == check.NO_VERDICT
    assert operator.followed(START + 2 * MINUTE)[0] == check.NO_VERDICT
    assert len(operator.saved()) == 3  # 10 from each side, and 100 once: it is the same head
    operator.drops = set()
    operator.serve(120, START + 3 * MINUTE)
    code, said = operator.followed(START + 3 * MINUTE)
    assert code == check.VALID and "valid: an earlier head of 100, asked again" in said, said
    assert "kept: 120\n" in said
    code, said = operator.followed(START + 4 * MINUTE)
    assert code == check.VALID and "asked again" not in said, said
    code, said = operator.covered(START + 4 * MINUTE)
    assert code == check.VALID, said
    assert f"outside: longest: {2 * MINUTE} ms" in said


@built
def test_no_more_earlier_heads_are_asked_about_than_a_run_may(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(check, "ASKED_AGAIN", 2)
    assert operator.followed(START)[0] == check.VALID
    operator.drops = {"proof"}
    for size in (20, 30, 40):
        operator.serve(size, START + size)
        assert operator.followed(START + size)[0] == check.NO_VERDICT
    operator.drops = set()
    operator.serve(50, START + 50)
    code, said = operator.followed(START + 50)
    assert code == check.NO_VERDICT and "1 earlier heads are still to be asked about" in said
    assert operator.followed(START + 51)[0] == check.VALID


@built
def test_every_head_is_on_the_disk_before_a_verifier_reads_it(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[str] = []
    for name in ("head", "export"):
        real = getattr(LogHeads, name)

        def stepped(
            self: LogHeads, entry: Any, note: str, *a: Any, real: Any = real, **k: Any
        ) -> Any:
            assert note in operator.saved()
            read.append(note)
            return real(self, entry, note, *a, **k)

        monkeypatch.setattr(LogHeads, name, stepped)
    operator.exported = (9, START)
    assert operator.followed(START)[0] == check.VALID
    assert read == [operator.log.note(10, START), operator.log.note(9, START)]


@built
def test_a_follower_that_lost_its_state_does_not_start_again_beside_its_evidence(
    operator: Operator, tmp_path: Path
) -> None:
    assert operator.followed(START)[0] == check.VALID
    for name in ("python.json", "typescript.json"):
        (operator.folder / name).unlink()
    operator.serve(100, START + 1, Log(word="other"))
    before = operator.evidence.read_bytes()
    with pytest.raises(check.NoVerdict, match="states that kept them are gone"):
        operator.followed(START + 1)
    assert operator.evidence.read_bytes() == before


@built
def test_a_first_run_that_accepted_nothing_is_no_lost_state(operator: Operator) -> None:
    operator.drops = {"keys", "log-keys.json"}
    assert operator.followed(START)[0] == check.NO_VERDICT
    assert len(operator.saved()) == 1
    operator.drops = set()
    assert operator.followed(START + 1)[0] == check.VALID


@built
def test_each_verifier_is_given_the_proof_from_the_head_it_keeps(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second one did not run once, and is a head behind the first."""
    assert operator.followed(START)[0] == check.VALID
    operator.serve(100, START + 1)
    with monkeypatch.context() as held:
        held.setattr(check.Follower, "_node", _not_run)
        assert operator.followed(START + 1)[0] == check.NO_VERDICT
    operator.serve(200, START + 2)
    code, said = operator.followed(START + 2)
    assert code == check.VALID, said


def _not_run(*_: Any) -> str:
    raise check.NoVerdict("the second verifier did not run")


@built
def test_both_verifiers_check_a_receipt(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    operator.args.receipt = ["case-7"]
    good = operator.log.receipt(7, 10, START)
    operator.receipts["case-7"] = good
    code, said = operator.followed(START)
    assert code == check.VALID and "valid: the receipt of case-7" in said, said
    operator.receipts["case-7"] = {**good, "event": {"payload": "{}"}}
    code, said = operator.followed(START + 1)
    assert code == check.REFUSED and "refused: the receipt of case-7: event_hash" in said, said
    # What one of them alone refuses is a disagreement.
    real = check.Node.run

    def refusing(self: check.Node, command: str, *given: str) -> tuple[str, str]:
        return ("leaf at 7", "") if command == "verify-receipt" else real(self, command, *given)

    monkeypatch.setattr(check.Node, "run", refusing)
    operator.receipts["case-7"] = good
    code, said = operator.followed(START + 2)
    assert code == check.DISAGREE and "python says valid, typescript says leaf at 7" in said, said


@built
def test_a_receipt_that_does_not_come_does_not_put_the_newest_head_off(operator: Operator) -> None:
    operator.args.receipt, operator.drops = ["case-7"], {"receipt"}
    code, said = operator.followed(START)
    assert code == check.NO_VERDICT and "valid: the engine's head of 10" in said, said


@built
def test_the_gravest_thing_found_is_the_exit(
    capsys: pytest.CaptureFixture[str],
) -> None:
    steps: dict[int, Callable[[check.Verdicts], object]] = {
        check.DISAGREE: lambda found: found.say("a", ("valid", "fork")),
        check.REFUSED: lambda found: found.say("a", ("fork", "fork")),
        check.NO_VERDICT: lambda found: found.none("a"),
        check.LATE: lambda found: found.late("a"),
        check.VALID: lambda found: found.say("a", ("valid", "valid")),
    }
    grave = list(steps)
    for first in grave:
        for second in grave:
            found = check.Verdicts()
            steps[first](found)
            steps[second](found)
            assert found.exit == min(first, second, key=grave.index), (first, second)


def test_an_answer_past_its_cap_or_its_time_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[int] = []

    def parts(count: int) -> Iterator[bytes]:
        for n in range(count):
            sent.append(n)
            yield b"x" * 10

    def engine(count: int) -> check.Engine:
        answer = httpx.MockTransport(lambda _: httpx.Response(200, content=parts(count)))
        return check.Engine("https://engine.example", "ohk_not-a-real-one", answer)

    assert engine(3).get("head", 30) == (200, b"x" * 30)
    sent.clear()
    with pytest.raises(check.NoVerdict, match="past its cap"):
        engine(1_000).get("head", 29)
    assert len(sent) < 5
    ticks = iter(range(0, 1_000, 20))
    monkeypatch.setattr(check.time, "monotonic", lambda: next(ticks))
    sent.clear()
    with pytest.raises(check.NoVerdict, match="or its time"):
        engine(1_000).get("head", 10_000)
    assert len(sent) < 5


@built
def test_one_follower_uses_a_folder_at_a_time(operator: Operator) -> None:
    with check._alone(operator.folder), pytest.raises(check.NoVerdict, match="another follower"):
        operator.followed(START)
    assert not operator.evidence.exists()
    assert operator.followed(START)[0] == check.VALID


@built
def test_nothing_is_written_after_a_line_cut_short(operator: Operator) -> None:
    assert operator.followed(START)[0] == check.VALID
    with operator.evidence.open("ab") as held:
        held.write(b'{"received": 1')
    torn = operator.evidence.read_bytes()
    operator.serve(20, START + 1)
    code, said = operator.followed(START + 1)
    assert code == check.NO_VERDICT and "remove that line, then run again" in said
    assert operator.evidence.read_bytes() == torn


def test_an_entry_that_is_not_an_engines_log_is_not_followed(tmp_path: Path) -> None:
    path = tmp_path / "entry.json"
    path.write_text(json.dumps(w.entry(ORIGIN, KEY, kind="registry")))
    with pytest.raises(check.NoVerdict, match="not an engine's log"):
        check.trust_entry(path)
    for wrong in ("[" * 200_000, "[]", "{", '{"origin": 1, "kind": [], "from": {}, "keys": 5}'):
        path.write_text(wrong)
        with pytest.raises(check.NoVerdict, match="cannot be read, or is not in its form"):
            check.trust_entry(path)


# -- this machine's own failures ------------------------------------------------------------------


@built
def test_a_full_disk_is_no_verdict_and_leaves_no_half_line(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing is accepted that could not be saved, and the export is tried all the same."""
    assert operator.followed(START)[0] == check.VALID
    before = operator.evidence.read_bytes()

    def full(_: int) -> None:
        raise OSError(errno.ENOSPC, "no space")

    operator.serve(100, START + 1)
    with monkeypatch.context() as held:
        held.setattr(check.os, "fsync", full)
        code, said = operator.followed(START + 1)
    assert code == check.NO_VERDICT and said.count("(ENOSPC)") == 2, said
    assert "kept: 10\n" in said and operator.evidence.read_bytes() == before
    assert operator.followed(START + 2)[0] == check.VALID


@built
def test_a_file_that_cannot_be_made_for_the_engines_head_does_not_put_the_export_off(
    operator: Operator, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, asked = check.tempfile.TemporaryDirectory, list[Any]()

    def once(**named: Any) -> Any:
        asked.append(named)
        if len(asked) == 1:
            raise OSError(errno.ENOSPC, "no space")
        return real(**named)

    monkeypatch.setattr(check.tempfile, "TemporaryDirectory", once)
    code, said = operator.followed(START)
    assert code == check.NO_VERDICT and said.count("(ENOSPC)") == 1, said
    assert "valid: the export's checkpoint of 10" in said


@built
@pytest.mark.skipif(os.geteuid() == 0, reason="root writes anywhere")
def test_evidence_that_cannot_be_written_does_not_put_a_late_export_off(
    operator: Operator,
) -> None:
    assert operator.followed(START)[0] == check.VALID
    operator.serve(100, START + 1, export=False)
    assert operator.followed(START + 1)[0] == check.VALID
    operator.serve(200, START + 2, export=False)
    operator.evidence.chmod(0o400)
    code, said = operator.followed(START + 5 * HOUR)
    assert code == check.REFUSED and "(EACCES)" in said, said
    assert "the export's checkpoint of 10: stale_export at 100" in said


@built
def test_what_is_wrong_on_this_machine_is_no_verdict_and_never_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    log = Log()
    monkeypatch.setenv(check.KEY, "ohk_not-a-real-one")
    entry, followed = entry_file(log, tmp_path), tmp_path / "followed"
    common = ["follow", "--entry", entry, "--engine", "https://engine.example", "--folder"]

    def said(*args: str) -> str:
        assert check.main([*common, *args]) == check.NO_VERDICT
        printed = capsys.readouterr()
        assert "ohk_" not in printed.out + printed.err
        return printed.err

    assert "(EEXIST)" in said(entry)  # a file, where the folder should be
    followed.mkdir()
    for wrong in ('{"kept": 5}', '{"kept": "_w"}', "[]", "{}", "[" * 200_000, "\\"):
        (followed / "typescript.json").write_text(wrong)
        assert "the TypeScript verifier's state cannot be read" in said(str(followed))
    (followed / "typescript.json").unlink()
    (followed / "python.json").write_text("{")
    assert "state" in said(str(followed))
    (followed / "python.json").unlink()
    monkeypatch.setenv(check.KEY, "ohk_\N{LATIN SMALL LETTER E WITH ACUTE}")
    assert "is no API key" in said(str(followed))


def test_the_root_of_a_stream_of_leaves_is_the_trees() -> None:
    tree = Log(300).tree
    for size in (1, 2, 3, 7, 8, 255, 256, 257, 300):
        assert check.tree_root(iter(tree.hashes[:size])) == tree.root(size)
