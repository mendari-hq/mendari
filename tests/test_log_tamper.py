# SPDX-License-Identifier: Apache-2.0
"""Whole logs, checked from an export directory alone (`docs/spec/log.md` §10.4): the honest
ones of `tests/vectors/log/logs/` are valid, with their counts, and each of the tamper corpus
(rewrite, cut, fork, reorder, drop, backdate, and what a verifier could skip by checking less)
is refused with the code, and at the place, its `expect.json` names."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mendari import log_format as lf
from tests.support import log_writer as w
from tests.support.log_cases import LOGS, directory, entry_of

HONEST = {
    "honest", "honest-271", "honest-bridge-empty", "honest-rotation", "honest-heartbeat",
    "honest-skew", "honest-rotation-pending", "honest-clock-jump", "honest-two-keys",
    "honest-held", "honest-registry", "honest-bridge-edge", "honest-recalls",
    "honest-heads-line", "honest-published-digits", "honest-engine-yanked",
    "honest-companion", "honest-key-back", "honest-later-entry",
}  # fmt: skip
TAMPERED = {
    "rewrite", "rewrite-unsigned", "cut", "cut-earlier", "fork", "reorder", "reorder-fresh",
    "seq-rewrite", "drop", "drop-fresh", "backdate", "backdate-head", "bad-time", "org-skip",
    "bridge-hash", "bridge-origin", "wrong-key", "stripped", "rotation-old-key",
    "rotation-not-cosigned", "rotation-no-leaf", "rotation-rogue-leaf",
    "rotation-pending-covered", "checkpoint-other", "head-earlier", "bridge-cut", "bridge-again",
    "tiles-past-head", "tile-changed", "bundle-longer", "registry-recall-hidden",
    "heads-member-twice", "keys-missing", "bundle-missing", "no-bridge", "tile-longer",
    "heads-empty", "heads-not-ended", "heads-blank-line", "heads-member-more", "heads-no-note",
    "heads-line-long", "heads-more-not-ended", "checkpoint-cut", "backdate-head-last",
    "backdate-head-key", "entry-longest",
    "bundle-cut", "bundle-short", "bridge-no-seq", "bridge-no-time", "bridge-no-hash",
    "bridge-seq-alone", "bridge-time-alone", "bridge-hash-alone", "bridge-bad-time",
    "first-seq", "first-time", "first-seq-after-key", "first-time-after-key",
    "recalls-left-out", "recalls-late", "recalls-early", "recalls-dropped-later",
    "recalls-of-none", "recalls-in-chain-order", "recalls-other-version", "recalls-other-event",
    "org-skip-own", "org-skip-own-first", "org-skip-registry", "rotation-leaf-line-more",
    "rotation-keys-line-more", "rotation-no-leaves", "heads-missing", "checkpoint-missing",
    "bundle-length-past-end", "recall-other-digits", "recall-no-version", "recall-twice",
    # The key document altered by someone with no key (§7.4, `after`).
    "companion-first-out", "companion-middle-out", "companion-two-out", "companion-turned",
    "companion-last-out", "key-back-first-out", "key-back-middle-out", "key-back-two-out",
    "key-back-turned", "key-back-last-out", "later-entry-early-head",
    # Two faults, of which the order of §10.4 names one.
    "keys-before-heads", "heads-parsed-first", "cut-wrong-key", "fork-earlier",
    "heads-before-checkpoint", "checkpoint-before-tiles", "tiles-before-fork",
    "fork-before-entries", "entries-before-leaves", "chain-before-order", "order-before-time",
    "time-before-walk", "leaves-in-order", "keys-after-leaves", "keys-before-times",
    "leaves-before-times", "time-before-recalls", "recalls-before-next-time",
    "heads-line-long-cut", "heads-line-before-long", "heads-long-not-ended",
    "keys-before-heads-missing", "heads-before-checkpoint-missing",
    "checkpoint-missing-before-tiles", "walk-before-recall", "recall-before-next-walk",
    "recall-before-times", "recall-before-recalls",
}  # fmt: skip


def expected(folder: Path) -> dict[str, Any]:
    held: dict[str, Any] = json.loads((folder / "expect.json").read_text(encoding="utf-8"))
    return held


def test_the_corpus_holds_every_case_of_the_plan() -> None:
    assert {path.name for path in LOGS.iterdir()} == HONEST | TAMPERED
    for name in HONEST | TAMPERED:
        assert ("valid" in expected(LOGS / name)) == (name in HONEST), name


@pytest.mark.parametrize("name", sorted(HONEST))
def test_an_honest_log_is_valid(name: str) -> None:
    expect = expected(LOGS / name)
    report = lf.verify_log(directory(LOGS / name), entry_of(expect["entry"]))
    counts = {"leaves": report.leaves, "heads": report.heads, "streams": report.streams}
    assert {"entry": expect["entry"], "valid": True, **counts} == expect


@pytest.mark.parametrize("name", sorted(TAMPERED))
def test_a_tampered_log_is_refused_with_its_code_where_it_was_changed(name: str) -> None:
    expect = expected(LOGS / name)
    with pytest.raises(lf.LogRefused) as refused:
        lf.verify_log(directory(LOGS / name), entry_of(expect["entry"]))
    assert (refused.value.code, refused.value.at) == (expect["error"], expect.get("at"))


BASES = ("honest-271", "honest-rotation")


def refused_at(base: str, files: dict[str, bytes]) -> tuple[str, int | None]:
    with pytest.raises(lf.LogRefused) as refused:
        lf.verify_log(files, entry_of(expected(LOGS / base)["entry"]))
    return refused.value.code, refused.value.at


@pytest.mark.parametrize("base", BASES)
def test_every_file_of_an_export_is_needed(base: str) -> None:
    files = directory(LOGS / base)
    for path in files:
        rest = {name: data for name, data in files.items() if name != path}
        code, _ = refused_at(base, rest)
        assert code == ("tiles" if path.startswith("tile/") else "malformed"), path


@pytest.mark.parametrize("base", BASES)
def test_one_bit_of_any_file_changed_is_found(base: str) -> None:
    """Every byte of an export is held by something: a bit changed in any file, at its first,
    its middle and its last byte, is refused."""
    files = directory(LOGS / base)
    for path, data in files.items():
        for place in (0, len(data) // 2, len(data) - 1):
            changed = bytearray(data)
            changed[place] ^= 1
            refused_at(base, {**files, path: bytes(changed)})


@pytest.mark.parametrize("base", BASES)
def test_a_tile_or_a_bundle_cut_or_grown_is_refused(base: str) -> None:
    files = directory(LOGS / base)
    for path, data in files.items():
        if path.startswith("tile/"):
            assert refused_at(base, {**files, path: data[:-1]})[0] == "tiles", path
            assert refused_at(base, {**files, path: data + b"\0"})[0] == "tiles", path


@pytest.mark.parametrize(
    ("base", "first"), [("honest-271", "000"), ("honest-rotation", "000.p/140")]
)
def test_tiles_of_another_root_are_the_tiles_fault_and_no_fork(base: str, first: str) -> None:
    """Whatever the log's size: under 256 leaves no tile above level 0 finds it too."""
    files = directory(LOGS / base)
    path = f"tile/0/{first}"
    for place in (0, len(files[path]) - 32):
        tile = files[path][:place] + bytes(32) + files[path][place + 32 :]
        assert refused_at(base, {**files, path: tile}) == ("tiles", None)


def test_a_bundle_missing_or_with_bytes_left_over_is_said_at_its_first_leaf() -> None:
    files = directory(LOGS / "honest-271")
    for path, first in (("tile/entries/000", 0), ("tile/entries/001.p/15", 256)):
        rest = {name: data for name, data in files.items() if name != path}
        assert refused_at("honest-271", rest) == ("tiles", first)
        longer = {**files, path: files[path] + b"\0"}
        assert refused_at("honest-271", longer) == ("tiles", first)


def test_a_file_the_head_s_size_does_not_call_for_is_not_read() -> None:
    expect = expected(LOGS / "honest-held")
    files = directory(LOGS / "honest-held")
    assert {"tile/0/000.p/150", "tile/0/000.p/200", "tile/entries/000.p/150"} <= set(files)
    stray = {name: b"x" for name in ("tile/0/000", "tile/0/001", "tile/1/000.p/1", "tile/x")}
    assert lf.verify_log({**files, **stray}, entry_of(expect["entry"])).leaves == 200


def test_the_heads_file_is_whole_lines_of_one_note_each() -> None:
    files = directory(LOGS / "honest-rotation")
    heads = files["heads.jsonl"]
    first = heads.split(b"\n")[0]
    for changed in (
        b"",
        heads[:-1],
        heads + b"\n",
        b"[]\n" + heads,
        first[:-1] + b',"more":1}\n' + heads,
        b'{"note":1}\n' + heads,
        b"\xff\n" + heads,
    ):
        found = refused_at("honest-rotation", {**files, "heads.jsonl": changed})
        assert found == ("malformed", None), changed[:40]


def test_a_wrong_tile_two_levels_up_is_the_tiles_fault() -> None:
    """The smallest log with a tile of level 2 has 65,536 leaves. Its bundles are left out, so that
    an export whose tiles all hold is refused at its first leaf (step 5), and one whose level-2
    tile does not before that (step 3), at no leaf."""
    levels = [w.leaf_hash(b"one entry, 65,536 times")]
    for _ in range(16):
        levels.append(w.node(levels[-1], levels[-1]))
    key = w.Key("old")
    origin = "engine.example/mendari/log"
    trusted = w.entry(origin, key)
    sent = w.note(w.head_text(origin, 65_536, levels[16], 1), origin, key)
    files = {f"tile/0/{number:03}": levels[0] * 256 for number in range(256)}
    files |= {"tile/1/000": levels[8] * 256, "tile/2/000.p/1": levels[16]}
    files |= {"log-keys.json": w.log_keys(trusted).encode(), "checkpoint": sent.encode()}
    files["heads.jsonl"] = json.dumps({"note": sent}).encode() + b"\n"

    def place(changed: dict[str, bytes]) -> tuple[str, int | None]:
        with pytest.raises(lf.LogRefused) as refused:
            lf.verify_log(changed, entry_of(trusted))
        return refused.value.code, refused.value.at

    assert place(files) == ("tiles", 0)
    for wrong in (levels[15], levels[16] * 2, b""):
        assert place({**files, "tile/2/000.p/1": wrong}) == ("tiles", None)
    del files["tile/2/000.p/1"]
    assert place(files) == ("tiles", None)
