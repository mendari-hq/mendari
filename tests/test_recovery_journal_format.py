# SPDX-License-Identifier: Apache-2.0
"""The recovery journal's format (`notes/plans/e6-recovery-journal-format.md`): the verifier gives
each vector its output or its error, stands alone, repeats nothing it read, and holds one batch in
memory at a time. `follow`, which reads a generation still open, gives what `verify` does."""

from __future__ import annotations

import ast
import base64
import io
import json
import re
import subprocess
import sys
import traceback
import tracemalloc
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
from scripts import journal_vectors as writer
from scripts.journal_vectors import EMERGENCY, HOLD, HYBRID, ORDINARY, Journal

from mendari.core.recovery import journal as rj
from tests.conftest import ROOT

VERIFIER = Path(rj.__file__)
DRAFT = ROOT / "notes" / "plans" / "e6-recovery-journal-format.md"


def cases(name: str) -> list[dict[str, Any]]:
    held: list[dict[str, Any]] = json.loads((writer.OUT / f"{name}.json").read_bytes())["cases"]
    return held


DIGESTS, CUTS = cases("digests"), cases("cuts")
VALID = {case["name"]: case["input"] for case in CUTS if "output" in case}
REFUSED = [case for case in CUTS if "error" in case]


def whole(case: dict[str, Any]) -> dict[str, str | None]:
    return {**VALID[case["from"]], **case["input"]} if "from" in case else case["input"]


def verify(given: dict[str, str | None]) -> rj.Verified:
    cut, trusted = given["cut"], given["trusted"]
    assert cut is not None and trusted is not None
    lanes = {
        lane: io.BytesIO(text.encode()) for lane in rj.LANES if (text := given[lane]) is not None
    }
    return rj.verify(cut.encode(), lanes, trusted.encode())


def shown(found: rj.Verified) -> dict[str, Any]:
    lanes = {
        lane: {"entries": held.entries, "batches": held.batches, "head": held.head,
               "open": list(held.open)}
        for lane, held in found.lanes.items()
    }  # fmt: skip
    return {
        "generation": found.generation,
        "recovery": found.recovery,
        "key_epoch": found.key_epoch,
        "lanes": lanes,
    }


# -- the vectors ----------------------------------------------------------------------------------


@pytest.mark.parametrize("case", CUTS, ids=[case["name"] for case in CUTS])
def test_each_case_gives_its_output_or_its_error(case: dict[str, Any]) -> None:
    if "output" in case:
        assert shown(verify(whole(case))) == case["output"]
        return
    assert case["input"], "it changes nothing"
    with pytest.raises(rj.JournalRefused) as refused:
        verify(whole(case))
    error = refused.value
    assert (error.code, error.lane, error.at) == (case["error"], case.get("lane"), case.get("at"))
    # It says a code and a place, and neither it nor its traceback holds what was read.
    assert re.fullmatch(r"[a-z_]+(?: in (?:emergency|ordinary) at \d+)?", str(error))
    said = "".join(traceback.format_exception(error))
    assert "synthetic" not in said and not re.search(r"[0-9a-f]{16}", said)


@pytest.mark.parametrize("case", DIGESTS, ids=[case["name"] for case in DIGESTS])
def test_each_digest_is_the_drafts(case: dict[str, Any]) -> None:
    ((kind, given),) = case["input"].items()
    if kind == "lane_start":
        found = rj.lane_start(**given)
    elif kind == "slot":
        found = rj.slot(given)
    elif kind == "intent":
        found = rj.digest("mendari.recovery-intent/1", rj.canonical(given))
    elif kind == "trust":
        keys = {key["algorithm"]: base64.b64decode(key["public"]) for key in given["keys"]}
        found = rj.trust_digest(rj.TrustEntry(given["epoch"], keys))
    else:
        fields = [part.encode() for part in given["fields"]]
        found = rj.tag(base64.b64decode(given["under"]), given["epoch"], given["label"], fields)
    assert found == case["output"]


def test_the_vectors_are_their_scripts(capsys: pytest.CaptureFixture[str]) -> None:
    assert writer.main(["--check"]) == 0, capsys.readouterr().out


def test_a_vector_changed_or_added_by_hand_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(writer, "vectors", lambda: {"digests.json": b"{}\n"})
    monkeypatch.setattr(writer, "OUT", tmp_path)
    assert writer.main(["--check"]) == 1
    assert writer.main([]) == 0 and writer.main(["--check"]) == 0
    (tmp_path / "other.json").write_bytes(b"{}")
    assert writer.main(["--check"]) == 1
    (tmp_path / "other.json").unlink()
    (tmp_path / "digests.json").write_bytes(b"{} \n")
    assert writer.main(["--check"]) == 1


def test_every_code_of_the_draft_has_a_case_and_no_other_is_given() -> None:
    page = DRAFT.read_text(encoding="utf-8")
    section = page.split("\n## 10. Errors\n")[1].split("\n## 11.")[0]
    said = set(re.findall(r"^\| `([a-z_]+)` \|", section, re.MULTILINE))
    assert said == {case["error"] for case in REFUSED}
    raised = re.findall(r"JournalRefused\(([^)]*)", VERIFIER.read_text(encoding="utf-8"))
    names = {name for given in raised for name in re.findall(r"\b[A-Z][A-Z_]+\b", given)}
    assert {getattr(rj, name) for name in names - {"ORDINARY"}} == said  # a lane, its place


# -- it stands alone ------------------------------------------------------------------------------


def imported(path: Path) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            found |= {f"{node.module}.{alias.name}" for alias in node.names}
    return found


def test_the_verifier_imports_the_standard_library_and_pyca_alone() -> None:
    roots = {name.split(".")[0] for name in imported(VERIFIER)}
    assert roots - set(sys.stdlib_module_names) == {"cryptography"}
    assert not roots & {"os", "socket", "ssl", "urllib", "http", "subprocess", "time", "datetime"}
    # And what the vectors must give is never asked of it.
    script = ROOT / "scripts" / "journal_vectors.py"
    assert not any("mendari" in name for name in imported(script))


ALONE = """
import importlib.util, io, json, sys
spec = importlib.util.spec_from_file_location("verifier", sys.argv[1])
rj = sys.modules["verifier"] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rj)
given = json.load(sys.stdin)
def verify():
    lanes = {lane: io.BytesIO(given[lane].encode()) for lane in rj.LANES}
    return rj.verify(given["cut"].encode(), lanes, given["trusted"].encode())
verify()  # once, for what the library loads the first time it is used
verifying = True  # and not at exit, where coverage.py saves what it traced
def refuse(event, args):
    if not verifying:
        return
    if event == "open" or event.partition(".")[0] in ("socket", "subprocess", "os", "import"):
        raise SystemExit("reached outside: " + event)
sys.addaudithook(refuse)
found = verify()
verifying = False
print(found.generation, sorted({"mendari", "tests", "scripts"} & sys.modules.keys()))
"""


def test_it_runs_by_itself_and_opens_nothing() -> None:
    ran = subprocess.run(
        [sys.executable, "-I", "-c", ALONE, str(VERIFIER)],
        input=json.dumps(VALID[writer.TWO]), capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert (ran.returncode, ran.stdout, ran.stderr) == (0, "1 []\n", "")


# -- the limits -----------------------------------------------------------------------------------


def test_the_drafts_limits_are_the_verifiers() -> None:
    page = " ".join(DRAFT.read_text(encoding="utf-8").split())
    assert (rj.MAX_BATCH_ENTRIES, rj.MAX_ENTRY_BYTES, rj.MAX_BATCH_BYTES) == (256, 8192, 262_144)
    for said in (
        f"A batch has 1 to {rj.MAX_BATCH_ENTRIES} entries",
        f"({rj.MAX_ENTRY_BYTES:,} bytes)",
        f"({rj.MAX_BATCH_BYTES:,} bytes)",
        f"at most {rj.MAX_LANE_ENTRIES:,} entries in one generation",
        f"at most {rj.MAX_INTRODUCTIONS}",
        f"A cut's `statement`, at most {rj.MAX_CUT_BYTES // 1024} KiB with its signatures",
        f"is one document, at most {rj.MAX_CUT_BYTES // 1024} KiB",
    ):
        assert said in page, said


def filled(size: int, name: str = "n") -> list[writer.Entry]:
    """Entries that bring a batch of `ordinary`, the second after `HOLD`'s, to `size` bytes."""
    entries = [writer.long_entry(8192, f"{name}{at}") for at in range(31)]
    journal = Journal().batch(ORDINARY, *entries, writer.long_entry(1000, "last"))
    short = size - len(journal.lanes[ORDINARY].lines[0])
    return [*entries, writer.long_entry(1000 + short, "last")]


def test_a_batch_of_256_kib_passes_and_one_byte_more_does_not() -> None:
    for size in (rj.MAX_BATCH_BYTES, rj.MAX_BATCH_BYTES + 1):
        journal = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, *filled(size)).seal()
        assert len(journal.lanes[ORDINARY].lines[0]) == size
        if size == rj.MAX_BATCH_BYTES:
            assert verify(journal.given()).lanes[ORDINARY].entries == 33
            continue
        with pytest.raises(rj.JournalRefused) as refused:
            verify(journal.given())
        assert (refused.value.code, refused.value.lane, refused.value.at) == ("bound", ORDINARY, 0)


@pytest.mark.parametrize("member", ["cut", "trusted"])
def test_a_document_of_256_kib_is_read_and_one_byte_more_is_not(member: str) -> None:
    """Neither can verify at that size, so the one at the limit is refused for what it says."""
    for size, code in ((rj.MAX_CUT_BYTES, "malformed"), (rj.MAX_CUT_BYTES + 1, "bound")):
        text = '"' + "a" * (size - 2) + '"'
        with pytest.raises(rj.JournalRefused, match=f"^{code}$"):
            verify({**VALID[writer.ONE], member: text})


class Endless(io.RawIOBase):
    """A file with no end and no line's end, that counts what is read of it."""

    given = 0

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        buffer[:] = b"a" * len(buffer)
        self.given += len(buffer)
        return len(buffer)


def test_no_more_of_a_line_is_read_than_a_batch_may_have() -> None:
    given = VALID[writer.ONE]
    endless = Endless()
    with pytest.raises(rj.JournalRefused, match=r"^bound in emergency at 0$"):
        rj.verify(
            (given["cut"] or "").encode(),
            {EMERGENCY: io.BufferedReader(endless), ORDINARY: io.BytesIO()},
            (given["trusted"] or "").encode(),
        )
    assert endless.given <= rj.MAX_BATCH_BYTES + 1 + io.DEFAULT_BUFFER_SIZE


def test_a_long_lane_is_held_one_batch_at_a_time(tmp_path: Path) -> None:
    journal = Journal().batch(EMERGENCY, HOLD)
    for at in range(24):
        entries = [writer.long_entry(8192, f"b{at} {one}") for one in range(31)]
        journal.batch(ORDINARY, *entries)
    journal.seal()
    paths = {lane: tmp_path / lane for lane in rj.LANES}
    for lane, path in paths.items():
        path.write_text(journal.lanes[lane].text)
    size = paths[ORDINARY].stat().st_size
    cut, trusted = journal.cut().encode(), journal.trusted().encode()
    with paths[EMERGENCY].open("rb") as emergency, paths[ORDINARY].open("rb") as ordinary:
        tracemalloc.start()
        found = rj.verify(cut, {EMERGENCY: emergency, ORDINARY: ordinary}, trusted)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    assert found.lanes[ORDINARY].entries == 24 * 31 + 1
    assert size > 6_000_000 and peak < 8 * rj.MAX_BATCH_BYTES < size / 2


# -- signatures the vectors cannot hold -----------------------------------------------------------


def test_another_valid_signature_is_not_the_file_the_cut_names() -> None:
    """ML-DSA-65 signs with fresh randomness, so one statement has many valid signatures. The head
    covers the statement alone, and the cut's checksum tells the files apart."""
    journal = writer.two_keys().seal()
    given = journal.given()
    lines = journal.lanes[ORDINARY].lines
    batch = json.loads(lines[1])
    seed = writer.h(b"mendari.recovery-journal-vectors/1 key mldsa65 companion")
    key = MLDSA65PrivateKey.from_seed_bytes(seed)
    data = writer.canonical(batch["statement"]).encode()
    again = key.sign(data, rj.JOURNAL.encode())
    assert HYBRID.sign(batch["statement"]) == batch["signatures"]
    batch["signatures"][1]["signature"] = writer.b64(again)
    text = "\n".join([lines[0], writer.canonical(batch), *lines[2:]]) + "\n"
    assert text != given[ORDINARY]
    with pytest.raises(rj.JournalRefused, match=r"^checksum in ordinary at 6$"):
        verify({**given, ORDINARY: text})


# -- a generation that may still be open ----------------------------------------------------------


def began() -> Journal:
    journal = Journal().batch(EMERGENCY, HOLD)
    journal.batch(ORDINARY, writer.start_entry(carried=0), writer.A, writer.B)
    journal.batch(ORDINARY, writer.committed(writer.A), writer.aborted(writer.B), writer.C)
    return journal


def follow(journal: Journal, lanes: dict[str, str] | None = None, **told: Any) -> rj.Followed:
    """With the custodian's marks where the lanes stand, unless `told`."""
    marks = {
        lane: {"entries": held.first, "head": held.head} for lane, held in journal.lanes.items()
    }
    trusted = journal.trusted(**{"marks": marks, "fence": journal.fence, **told})
    texts = {lane: held.text for lane, held in journal.lanes.items()} | (lanes or {})
    return rj.follow({k: io.BytesIO(v.encode()) for k, v in texts.items()}, trusted.encode())


def test_an_open_generation_is_read_up_to_the_custodians_marks() -> None:
    journal = began()
    found = follow(journal)
    assert [(one.operation, one.state, one.seq) for one in found.operations] == [
        (writer.made_id("hold"), "open", 0),
        (writer.made_id("a"), "committed", 7),
        (writer.made_id("b"), "aborted", 0),
        (writer.made_id("c"), "open", 0),
    ]
    assert found.operations[1].payload == writer.A["payload"] and not found.sealed
    assert found.start == writer.start_entry(carried=0)["payload"]
    journal.seal()
    sealed = follow(journal)
    assert sealed.operations == found.operations
    assert sealed.sealed == dict.fromkeys(rj.LANES, writer.made_id("recovery"))
    given = journal.given()
    assert verify(given).lanes[ORDINARY].open == (writer.made_id("c"),)


def test_an_open_generation_that_is_cut_longer_or_anothers_is_refused() -> None:
    journal = began()
    text = journal.lanes[ORDINARY].text
    first = text.split("\n")[0] + "\n"
    (before, (_, head)), ((held, hold),) = (
        journal.lanes[lane].ends for lane in (ORDINARY, EMERGENCY)
    )
    place, other = (
        dict(zip(("entries", "head"), before, strict=True)),
        {"entries": held, "head": hold},
    )
    assert head != place["head"]
    for lanes, told, code in (
        ({ORDINARY: first}, {}, "unsealed"),  # its last batch left out
        ({ORDINARY: text[:-1]}, {}, "truncated"),
        ({ORDINARY: ""}, {}, "unsealed"),
        ({}, {"marks": {ORDINARY: place, EMERGENCY: other}}, "fork"),  # more than was confirmed
        ({}, {"marks": {ORDINARY: {**place, "entries": 6}, EMERGENCY: other}}, "fork"),
        ({}, {"deployment": writer.made_id("other")}, "deployment"),
        ({}, {"generation": 2}, "generation"),
        ({}, {"root": {"epoch": 1, "keys": writer.Keys("thief").public()}}, "signature"),
    ):
        with pytest.raises(rj.JournalRefused) as refused:
            follow(journal, lanes, **told)
        assert refused.value.code == code, (lanes.keys(), told.keys())
    journal.fence = 0
    with pytest.raises(rj.JournalRefused, match="malformed"):
        follow(journal)
    with pytest.raises(rj.JournalRefused, match=r"^start in ordinary at 0$"):
        follow(Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, writer.A))
    raised = began().batch(ORDINARY, writer.D, fence=3)
    with pytest.raises(rj.JournalRefused, match=r"^fence in ordinary at 7$"):
        follow(raised)
    with pytest.raises(rj.JournalRefused, match=r"^lane$"):
        rj.follow({ORDINARY: io.BytesIO()}, journal.trusted(fence=1).encode())
    after = began().seal().batch(ORDINARY, writer.D)
    with pytest.raises(rj.JournalRefused, match=r"^sealed in ordinary at 7$"):
        follow(after)
