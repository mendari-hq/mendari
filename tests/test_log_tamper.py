# SPDX-License-Identifier: Apache-2.0
"""Whole logs, checked from an export directory alone (`docs/spec/log.md` §10.4): the honest
ones of `tests/vectors/log/logs/` are valid, with their counts, and each of the tamper corpus
(rewrite, cut, fork, reorder, drop, backdate, and what a verifier could skip by checking less)
is refused with the code, and at the place, its `expect.json` names."""

from __future__ import annotations

import io
import json
from collections import defaultdict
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
    "recall-before-times", "recall-before-recalls", "entries-before-leaves-earlier-bundle",
    "leaves-in-order-earlier-bundle", "leaves-before-times-earlier-bundle",
    "leaves-before-recalls",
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


def test_a_default_factory_cannot_supply_a_missing_checkpoint() -> None:
    files = directory(LOGS / "honest-271")
    checkpoint = files.pop("checkpoint")
    supplied = defaultdict(lambda: checkpoint, files)
    assert refused_at("honest-271", supplied) == ("malformed", None)
    assert "checkpoint" not in supplied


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


def test_upper_hashes_end_at_the_last_complete_subtree() -> None:
    """A full upper tile, a partial one, and 255 more leaves which form no upper hash.
    The next tile is never opened before its first hash is needed."""
    hashes = [w.h(w.u64(i)) for i in range(257)]
    files = {"tile/1/000": b"".join(hashes[:256]), "tile/1/001.p/1": hashes[256]}
    asked: list[str] = []

    def read(name: str) -> io.BytesIO:
        asked.append(name)
        return io.BytesIO(files[name])

    upper = lf._upper_hashes(read, 8, 257 * 256 + 255)
    assert [next(upper) for _ in range(256)] == hashes[:256]
    assert asked == ["tile/1/000"]
    assert list(upper) == hashes[256:]
    assert asked == list(files)


class ShortReads(io.BytesIO):
    """A binary file whose read may return fewer bytes than requested before EOF."""

    def __init__(self, data: bytes, width: int) -> None:
        super().__init__(data)
        self.width = width
        self.eof = False

    def read(self, size: int | None = -1) -> bytes:
        assert size is not None and size > 0
        assert not self.eof
        chunk = super().read(min(size, self.width))
        self.eof = not chunk
        return chunk


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("log-keys.json", "malformed"),
        ("log-keys.json", "too_large"),
        ("checkpoint", "malformed"),
        ("tile/0/000", "tiles"),
        ("tile/1/000.p/1", "tiles"),
    ],
)
def test_a_short_read_cannot_hide_trailing_bytes(path: str, code: str) -> None:
    """The first read gives exactly a valid file. Only the next reveals the extra bytes."""
    folder = LOGS / "honest-271"
    files = directory(folder)
    valid = files[path]
    if code == "too_large":
        valid = valid.ljust(lf.MAX_KEYS_BYTES)

    def read(name: str) -> io.BytesIO:
        if name == path:
            return ShortReads(valid + b"\0", len(valid))
        return io.BytesIO(files[name])

    with pytest.raises(lf.LogRefused) as refused:
        lf.verify_log(read, entry_of(expected(folder)["entry"]))
    assert (refused.value.code, refused.value.at) == (code, None)


def test_a_whole_export_can_be_read_seven_bytes_at_a_time() -> None:
    folder = LOGS / "honest-271"
    files = directory(folder)
    entry = entry_of(expected(folder)["entry"])
    assert lf.verify_log(lambda name: ShortReads(files[name], 7), entry) == lf.LogReport(271, 7, 3)


@pytest.mark.parametrize("width", [1, 7])
def test_short_reads_of_bundle_lengths_and_entries_stop_at_their_boundaries(width: int) -> None:
    """Split even the u16 prefix, keep empty entries, and locate EOF in either field."""
    entries = [b"", b"abcdefghij", b"last"]
    hashes = [w.leaf_hash(entry) for entry in entries]
    bundle = lf.entries_bundle(entries)
    assert list(lf._bundle(ShortReads(bundle, width), 256, hashes)) == entries
    for data, index in (
        (b"", 256),
        (b"\x01", 256),
        (bundle[:3], 257),
        (bundle[:-1], 258),
        (bundle + b"x", 256),
    ):
        with pytest.raises(lf.LogRefused) as refused:
            list(lf._bundle(ShortReads(data, width), 256, hashes))
        assert (refused.value.code, refused.value.at) == ("tiles", index)


@pytest.mark.parametrize(
    ("path", "code", "at"),
    [
        ("log-keys.json", "too_large", None),
        ("heads.jsonl", "too_large", None),
        ("checkpoint", "malformed", None),
        ("tile/0/000", "tiles", None),
        ("tile/1/000.p/1", "tiles", None),
        ("tile/entries/000", "tiles", 0),
        ("tile/entries/001.p/15", "tiles", 256),
    ],
)
def test_a_read_stops_at_the_first_excess_byte(path: str, code: str, at: int | None) -> None:
    """Only the requested width, a line or a document, plus the byte proving it too long.
    Even a bundle's tail can be arbitrarily long. Every handle closes on refusal."""
    folder = LOGS / "honest-271"
    files = directory(folder)
    if path == "log-keys.json":
        files[path] = files[path].ljust(4 * 1024 * 1024)
    if path == "heads.jsonl":
        files[path] = files[path].splitlines()[0].ljust(128 * 1024)
    limit = len(files[path])
    files[path] += bytes(32)
    ends: list[int] = []
    opened: list[io.BytesIO] = []

    class Measured(io.BytesIO):
        def close(self) -> None:
            ends.append(self.tell())
            super().close()

    def read(name: str) -> io.BytesIO:
        source = Measured(files[name]) if name == path else io.BytesIO(files[name])
        opened.append(source)
        return source

    with pytest.raises(lf.LogRefused) as refused:
        lf.verify_log(read, entry_of(expected(folder)["entry"]))
    assert (refused.value.code, refused.value.at) == (code, at)
    assert ends == [limit + 1]
    assert all(source.closed for source in opened)


@pytest.mark.parametrize("rewind", [1, 2])
@pytest.mark.parametrize("change", ["rewrite", "cut", "empty", "append"])
def test_only_the_heads_verified_in_step_two_count_on_replay(rewind: int, change: str) -> None:
    """The earlier-root check and the leaf check must each see the same signed history.
    Even another well-formed line, or an extra head out of order, must not pass."""
    folder = LOGS / "honest-271"
    files = directory(folder)
    original = files["heads.jsonl"]
    first, _, rest = original.partition(b"\n")
    changed = {
        "rewrite": b" " + original,
        "cut": rest,
        "empty": b"",
        "append": original + first + b"\n",
    }

    class Moving(io.BytesIO):
        rewinds = 0

        def seek(self, offset: int, whence: int = 0) -> int:
            self.rewinds += 1
            if self.rewinds == rewind:
                super().seek(0)
                self.truncate()
                self.write(changed[change])
            return super().seek(offset, whence)

    def read(name: str) -> io.BytesIO:
        return Moving(original) if name == "heads.jsonl" else io.BytesIO(files[name])

    with pytest.raises(lf.LogRefused) as refused:
        lf.verify_log(read, entry_of(expected(folder)["entry"]))
    assert (refused.value.code, refused.value.at) == ("malformed", None)


def test_a_swapped_tile_and_its_matching_bundle_are_not_the_signed_tree() -> None:
    """After checking the tree a reader gives a different, internally consistent pair.
    The altered nonce changes no part of the chain a walk checks."""
    folder = LOGS / "honest-271"
    files = directory(folder)
    tile, bundle = "tile/0/001.p/15", "tile/entries/001.p/15"
    first = files[tile]
    data = bytearray(files[bundle])
    size = int.from_bytes(data[:2])
    data[size + 1] ^= 1
    files[bundle] = bytes(data)
    files[tile] = w.leaf_hash(bytes(data[2 : size + 2])) + first[32:]
    seen = 0

    def read(name: str) -> io.BytesIO:
        nonlocal seen
        if name == tile:
            seen += 1
            if seen == 1:
                return io.BytesIO(first)
        return io.BytesIO(files[name])

    with pytest.raises(lf.LogRefused) as refused:
        lf.verify_log(read, entry_of(expected(folder)["entry"]))
    assert (refused.value.code, refused.value.at) == ("tiles", None)


def test_a_failed_read_closes_the_open_bundle_and_gives_no_verdict() -> None:
    folder = LOGS / "honest-271"
    files = directory(folder)
    opened: dict[str, io.BytesIO] = {}

    class Interrupted(io.BytesIO):
        def readline(self, size: int | None = -1) -> bytes:
            if "tile/entries/000" in opened:
                raise OSError("interrupted during the leaf walk")
            return super().readline(size)

    def read(name: str) -> io.BytesIO:
        source = Interrupted(files[name]) if name == "heads.jsonl" else io.BytesIO(files[name])
        opened[name] = source
        return source

    with pytest.raises(OSError, match="interrupted during the leaf walk"):
        lf.verify_log(read, entry_of(expected(folder)["entry"]))
    assert all(source.closed for source in opened.values())


def test_the_first_failure_is_by_step_across_bundles() -> None:
    """An early head predates a leaf, a later one in the first bundle does not link,
    then the next bundle is missing. A fork and a bad upper tile each come first."""
    origin, key = "engine.example/mendari/log", w.Key("old")
    trusted = w.entry(origin, key)
    leaves = w.laid(
        w.Opened(origin),
        [w.Event("engine", n, w.stamp(n), "org", "d", "kind", "{}") for n in range(1, 259)],
    )
    leaves[100] = leaves[99]
    tree = w.tree_of(leaves)
    early = w.note(w.head_text(origin, 2, tree.root(2), 0), origin, key)
    last = w.note(w.head_text(origin, 259, tree.root(259), 259), origin, key)
    files = w.exported(leaves, w.log_keys(trusted), [early, last])

    def check(code: str, at: int | None) -> None:
        with pytest.raises(lf.LogRefused) as refused:
            lf.verify_log(files, entry_of(trusted))
        assert (refused.value.code, refused.value.at) == (code, at)

    check("chain", 100)
    del files["tile/entries/001.p/3"]
    check("tiles", 256)
    fork = w.note(w.head_text(origin, 1, bytes(32), 0), origin, key)
    files["heads.jsonl"] = json.dumps({"note": fork}).encode() + b"\n" + files["heads.jsonl"]
    check("fork", 1)
    files["tile/1/000.p/1"] = bytes(32)
    check("tiles", None)
