# SPDX-License-Identifier: Apache-2.0
"""`mendari.log_format` gives every case of the log's test vectors its output or its error
(`docs/spec/log.md` §13, `tests/vectors/log/`, made by `scripts/log_vectors.py`, which writes
what each case must give from the specification and never asks this module).

Each code of §11 has a case that gives it; each negative case names the valid one it changes in
one thing; and the trees, their proofs and their roots are those Go's `sumdb/tlog` gave
(`tree-sumdb.json`)."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey

from mendari import log_format as lf
from tests.conftest import ROOT
from tests.support import log_cases
from tests.support.log_cases import FILES, LOGS, SUMDB, VECTORS, vector
from tests.support.mldsa65 import Signer

CASES = [(name, case) for name in FILES for case in vector(name)["cases"]]
RULE = "leaf i's hash is SHA-256(0x00 || u64 big-endian i)"


@pytest.mark.parametrize(
    ("name", "case"), CASES, ids=[f"{name}: {case['name']}" for name, case in CASES]
)
def test_each_case_gives_its_output_or_its_error(name: str, case: dict[str, Any]) -> None:
    if "output" in case:
        assert FILES[name](case["input"]) == case["output"]
        return
    with pytest.raises(lf.LogRefused) as refused:
        FILES[name](case["input"])
    assert refused.value.code == case["error"]
    if "at" in case:
        assert refused.value.at == case["at"]


# The codes said of the head at its size, and those said of the leaf at its index; any other is
# said of no place.
OF_THE_HEAD = {"origin", "missing_signature", "signature", "time", "stale", "fork", "rolled_back"}
OF_THE_HEAD |= {"recalls", "consistency"}
OF_THE_LEAF = {"inclusion", "leaf", "event_hash", "answer", "artifact"}


def place_of(name: str, case: dict[str, Any]) -> int | None:
    """The index or the size a refusal is said at: the case's own, where it names one."""
    given, code = case["input"], case["error"]
    if "at" in case:
        return int(case["at"])
    if name in ("inclusion", "consistency"):
        return int(given["index" if name == "inclusion" else "second"])
    long_proof = code == "too_large" and len(given.get("receipt", "")) in range(1, 32 * 1024)
    if code in OF_THE_LEAF or long_proof:
        return int(json.loads(given["receipt"])["index"])
    if code not in OF_THE_HEAD:
        return None
    note = given["note"] if "note" in given else json.loads(given["receipt"])["head"]
    return int(note.split("\n")[1])


@pytest.mark.parametrize("name", ["inclusion", "consistency", "note", "receipt", "registry"])
def test_each_refusal_names_the_index_or_the_size_it_is_of(name: str) -> None:
    refusals = [case for case in vector(name)["cases"] if "error" in case]
    assert refusals
    for case in refusals:
        with pytest.raises(lf.LogRefused) as refused:
            FILES[name](case["input"])
        found = refused.value.code, refused.value.at
        assert found == (case["error"], place_of(name, case)), case["name"]


def codes_of_the_spec() -> set[str]:
    page = (ROOT / "docs" / "spec" / "log.md").read_text(encoding="utf-8")
    section = page.split("\n## 11. Errors\n")[1].split("\n## 12.")[0]
    return set(re.findall(r"^\| `([a-z_]+)` \|", section, re.MULTILINE))


def codes_given() -> set[str]:
    """Every code a case gives: a negative case's, a step's of a client, a log's."""
    given = {case["error"] for _, case in CASES if "error" in case}
    given |= {step["code"] for _, case in CASES for step in steps_of(case) if "code" in step}
    logs = [json.loads(path.read_text()) for path in LOGS.glob("*/expect.json")]
    return given | {expect["error"] for expect in logs if "error" in expect}


def steps_of(case: dict[str, Any]) -> list[dict[str, Any]]:
    """What a client's case gives after each of its steps; nothing for another case."""
    output = case.get("output")
    return output.get("after", []) if isinstance(output, dict) else []


def test_every_code_of_the_specification_has_a_case_that_gives_it() -> None:
    codes = codes_of_the_spec()
    assert len(codes) >= 25
    assert codes_given() == codes


def test_the_module_names_the_codes_of_the_specification_and_no_other() -> None:
    named = {value for name, value in vars(lf).items() if value == name.lower() != name}
    assert named == codes_of_the_spec()


def test_every_file_is_read_and_every_case_is_named_once() -> None:
    found = {path.stem for path in VECTORS.glob("*.json")} - {SUMDB.stem}
    assert found == set(FILES)
    for name in FILES:
        cases = vector(name)["cases"]
        names = [case["name"] for case in cases]
        assert names and len(names) == len(set(names)), name
        for case in cases:
            assert set(case) <= {"name", "from", "input", "output", "error", "at"}, case["name"]
            assert ("output" in case) != ("error" in case), case["name"]


def test_each_negative_case_names_the_valid_case_it_changes() -> None:
    """A valid case is one that gives an output and, for a client, no code at any step."""
    for name in FILES:
        cases = {case["name"]: case for case in vector(name)["cases"]}
        valid = {
            named
            for named, case in cases.items()
            if "output" in case and not any("code" in step for step in steps_of(case))
        }
        for named, case in cases.items():
            if "error" in case:
                assert case["from"] in valid, (name, named)
            if "from" in case:
                assert case["from"] in valid, (name, named)


def test_the_proofs_made_are_the_proofs_of_the_vectors() -> None:
    """The proofs `log_format` makes of a tree are those the vectors hold, each written from RFC
    9162's recursive definition by the generator."""
    for case in vector("inclusion")["cases"]:
        given = case["input"]
        if "output" in case and given["size"] <= 257:
            levels = log_cases.ruled(given["size"])
            made = lf.inclusion_proof(levels, given["index"], given["size"])
            assert [p.hex() for p in made] == given["proof"], case["name"]
    for case in vector("consistency")["cases"]:
        given = case["input"]
        if "output" in case and given["second"] <= 257:
            levels = log_cases.ruled(given["second"])
            made = lf.consistency_proof(levels, given["first"], given["second"])
            assert [p.hex() for p in made] == given["proof"], case["name"]


def test_the_trees_and_proofs_are_those_go_s_sumdb_gave() -> None:
    """A third implementation (`golang.org/x/mod/sumdb/tlog`, run once) over the same leaves
    gave the same roots and proofs, for every size and place both hold."""
    sumdb = json.loads(SUMDB.read_text(encoding="utf-8"))
    assert (sumdb["format"], sumdb["file"]) == ("mendari.log-vectors/1", "tree-sumdb")
    files = ("tree", "inclusion", "consistency")
    assert {sumdb["leaf_hash_rule"], *(vector(name)["leaf_hash_rule"] for name in files)} == {RULE}
    roots = {int(size): root for size, root in sumdb["roots"].items()}
    ours = {case["input"]["size"]: case["output"]["root"] for case in vector("tree")["cases"]}
    assert len(ours) == 70
    assert {size: roots[size] for size in ours} == ours  # every tree of the vectors
    compared = 0
    proofs = {(held["size"], held["index"]): held["path"] for held in sumdb["inclusion"]}
    for case in vector("inclusion")["cases"]:
        given = case["input"]
        if "output" in case:
            assert roots.get(given["size"], given["root"]) == given["root"], case["name"]
            place = (given["size"], given["index"])
            assert proofs.get(place, given["proof"]) == given["proof"], case["name"]
            compared += place in proofs
    assert compared == len(proofs) == 165  # every valid proof of the vectors, and no other
    compared = 0
    proofs = {(held["first"], held["second"]): held["path"] for held in sumdb["consistency"]}
    for case in vector("consistency")["cases"]:
        given = case["input"]
        if "output" in case:
            place = (given["first"], given["second"])
            assert proofs.get(place, given["proof"]) == given["proof"], case["name"]
            compared += place in proofs
    assert compared == 137
    leaves = log_cases.ruled(300)[0]
    for held in sumdb["inclusion"]:
        if held["size"] <= 300:
            path = [bytes.fromhex(p) for p in held["path"]]
            root = bytes.fromhex(roots[held["size"]])
            lf.verify_inclusion(held["index"], held["size"], leaves[held["index"]], path, root)
    for held in sumdb["consistency"]:  # with the two roots Go gave
        first, second = held["first"], held["second"]
        path = [bytes.fromhex(p) for p in held["path"]]
        both = bytes.fromhex(roots[first]), bytes.fromhex(roots[second])
        lf.verify_consistency(first, second, path, *both)


def test_the_vectors_ml_dsa_65_signer_is_pyca_s() -> None:
    """The generator's deterministic signer (`tests/support/mldsa65.py`) makes the public key pyca
    makes of a seed, the same signature each time, and one pyca verifies."""
    for number in range(3):
        seed = bytes([number]) * 32
        ours, theirs = Signer(seed), MLDSA65PrivateKey.from_seed_bytes(seed).public_key()
        assert ours.public == theirs.public_bytes_raw()
        for text in (b"", b"a head", bytes(5000)):
            signature = ours.sign(text)
            assert signature == ours.sign(text)
            theirs.verify(signature, text)
            with pytest.raises(InvalidSignature):
                theirs.verify(signature, text + b"\0")
