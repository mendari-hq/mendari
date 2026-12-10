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
from tests.support.log_cases import LOGS, directory, entry_of

HONEST = {
    "honest", "honest-271", "honest-bridge-empty", "honest-rotation", "honest-heartbeat",
    "honest-skew", "honest-rotation-pending", "honest-clock-jump", "honest-two-keys",
    "honest-held", "honest-registry",
}  # fmt: skip
TAMPERED = {
    "rewrite", "rewrite-unsigned", "cut", "cut-earlier", "fork", "reorder", "reorder-fresh",
    "seq-rewrite", "drop", "drop-fresh", "backdate", "backdate-head", "bad-time", "org-skip",
    "bridge-hash", "bridge-origin", "wrong-key", "stripped", "rotation-old-key",
    "rotation-not-cosigned", "rotation-no-leaf", "rotation-rogue-leaf",
    "rotation-pending-covered", "checkpoint-other", "head-earlier", "bridge-cut", "bridge-again",
    "tiles-past-head", "tile-changed", "bundle-longer", "registry-recall-hidden",
    "heads-member-twice", "keys-missing", "bundle-missing", "no-bridge", "tile-longer",
    # Two faults, of which the order of §10.4 names one.
    "keys-before-heads", "heads-parsed-first", "cut-wrong-key", "fork-earlier",
    "heads-before-checkpoint", "checkpoint-before-tiles", "tiles-before-fork",
    "fork-before-entries", "entries-before-leaves", "chain-before-order", "order-before-time",
    "time-before-walk", "leaves-in-order", "keys-after-leaves", "keys-before-times",
    "leaves-before-times",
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
    assert refused.value.code == expect["error"]
    if "at" in expect:
        assert refused.value.at == expect["at"]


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
