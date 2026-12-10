# SPDX-License-Identifier: Apache-2.0
"""The log's test vectors (`tests/vectors/log/`), from `docs/spec/log.md`
(`notes/plans/e5-log-vectors.md` says what each covers, and the folder's README what each holds).

    uv run python scripts/log_vectors.py           # write them
    uv run python scripts/log_vectors.py --check   # fail if a committed file is not this

What a case must give is written here from the specification: the code of each case that must be
refused by hand, beside the change that breaks it, and each output by `tests/support/log_writer.py`,
which shares no code with the verifier (`mendari.log_format`, never imported here). Everything is
deterministic. The data is synthetic. `tree-sumdb.json` is Go's, made apart, and is left alone.
"""

from __future__ import annotations

import argparse
import calendar
import datetime
import json
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # tests.support: the writer of logs and the deterministic signer

from tests.support.log_writer import (  # noqa: E402
    LABELS,
    ZERO,
    Event,
    Key,
    KeyMade,
    Leaf,
    Opened,
    Raw,
    Tree,
    b64,
    b64url,
    canonical,
    drawn,
    entry,
    exported,
    framed,
    h,
    head_text,
    introduction,
    key_text,
    laid,
    leaf_hash,
    line,
    log_keys,
    node,
    note,
    stamp,
    tree_of,
    u64,
)

OUT = ROOT / "tests" / "vectors" / "log"
MADE_APART = {"README.md", "tree-sumdb.json"}
FORMAT = "mendari.log-vectors/1"
RULE = "leaf i's hash is SHA-256(0x00 || u64 big-endian i)"

ORIGIN = "engine.example/mendari/log"
HUB = "hub.example/mendari/registry-log"
OLD, NEW, OTHER, THIEF = Key("old"), Key("new"), Key("other"), Key("thief")
FOURTH = Key("fourth")
COMPANION = Key("companion", "mldsa65")
ACCEPTANCE = Key("acceptance")
ENTRY = entry(ORIGIN, OLD)
BOTH = entry(ORIGIN, OLD, COMPANION)
REGISTRY = entry(HUB, OLD, kind="registry")

T0 = 1_796_112_000_000  # 2026-12-01T08:00:00.000+00:00
MINUTE, HOUR = 60_000, 3_600_000
Case = dict[str, Any]


class Cases:
    """One file's cases, each negative one naming the valid case it changes."""

    def __init__(self, file: str, **more: Any):
        self.file, self.more = file, more
        self.held: list[Case] = []

    def gives(self, name: str, given: Case, output: Any) -> Case:
        self.held.append({"name": name, "input": given, "output": output})
        return given

    def refuses(
        self, name: str, from_: str, given: Case, error: str, at: int | None = None
    ) -> None:
        case = {"name": name, "from": from_, "input": given, "error": error}
        self.held.append(case if at is None else {**case, "at": at})

    def text(self) -> bytes:
        """One case a line, so a change of one is seen as one."""
        top = json.dumps({"format": FORMAT, "file": self.file, **self.more})
        cases = ",\n".join(json.dumps(case) for case in self.held)
        return f'{top[:-1]}, "cases": [\n{cases}\n]}}\n'.encode()


# -- canonical.json, time.json --------------------------------------------------------------------


def canonical_cases() -> Cases:
    cases = Cases("canonical")

    def of(text: str | bytes) -> Case:
        return {"json": b64(text.encode() if isinstance(text, str) else text)}

    def gives(name: str, text: str, written: str) -> None:
        cases.gives(name, of(text), {"canonical": written})

    gives("literals", " [ null , true,\tfalse ]\r\n", "[null,true,false]")
    gives("an empty object and an empty array", '{ "b" : { }, "a" : [ ] }', '{"a":[],"b":{}}')
    gives(
        "keys sort by code point, U+FFFF before U+1F600",
        '{"\U0001f600":1,"\uffff":2,"b":3,"B":4,"":5,"a/b":6,"a":7}',
        '{"":5,"B":4,"a":7,"a/b":6,"b":3,"\\uffff":2,"\\ud83d\\ude00":1}',
    )
    gives("the named escapes", '"\\u0008\\u0009\\u000a\\u000c\\u000d"', '"\\b\\t\\n\\f\\r"')
    gives("a quote, a backslash and a solidus", '"\\"\\\\\\/"', '"\\"\\\\/"')
    gives("U+0001 and U+0000, escaped", '"\\u0001\\u0000"', '"\\u0001\\u0000"')
    gives("U+007F is escaped, U+007E is not", '"~\x7f"', '"~\\u007f"')
    gives("U+00E9 is escaped, as itself or as an escape", '"é\\u00E9"', '"\\u00e9\\u00e9"')
    gives("U+1F600 as its two surrogates", '"\U0001f600"', '"\\ud83d\\ude00"')
    gives("a pair of surrogate escapes", '"\\uD83D\\uDE00"', '"\\ud83d\\ude00"')
    for lexeme in ("1.0", "0.1", "1e-07", "1e+16", "1.2345678901234568e+17", "-0.0"):
        gives(f"the float {lexeme}, as Python writes it", f"[{lexeme} ]", f"[{lexeme}]")
    for lexeme in ("1E5", "1e5", "1.50", "-0", "0.10", "1E+05"):
        gives(f"the lexeme {lexeme}, kept", f'{{"n": {lexeme}}}', f'{{"n":{lexeme}}}')
    whole = "123456789012345678901234567890"
    gives("integers", f"[0,-1,{whole}]", f"[0,-1,{whole}]")
    for depth in (64, 256):
        nested = "[" * depth + "]" * depth
        gives(f"nested {depth} deep", nested, nested)
    for name, from_, text in (
        ("a key twice", "literals", '{"a":1,"a":1}'),
        ("a key twice, once escaped", "literals", '{"a":1,"\\u0061":2}'),
        ("a lone high surrogate", "a pair of surrogate escapes", '"\\uD83D"'),
        ("a lone low surrogate in a key", "a pair of surrogate escapes", '{"\\uDE00":1}'),
        ("NaN", "integers", "[NaN]"),
        ("Infinity", "integers", "[Infinity]"),
        ("-Infinity", "integers", "[-Infinity]"),
        ("a plus sign", "integers", "[+1]"),
        ("a leading zero", "integers", "[01]"),
        ("no digit before the point", "integers", "[.5]"),
        ("no digit after the point", "integers", "[1.]"),
        ("invalid UTF-8", "literals", b'"\xff"'),
        ("a surrogate in UTF-8", "literals", b'"\xed\xa0\xbd"'),
        ("a byte order mark", "literals", b"\xef\xbb\xbfnull"),
        ("a raw control character", "the named escapes", '"\t"'),
        ("a second value", "literals", "null null"),
        ("nothing", "literals", ""),
        ("nested 257 deep", "nested 256 deep", "[" * 257 + "]" * 257),
    ):
        cases.refuses(name, from_, of(text), "malformed")
    return cases


def time_cases() -> Cases:
    cases = Cases("time")
    for name, time, ms in (
        ("the epoch", "1970-01-01T00:00:00.000+00:00", 0),
        ("the millisecond before the epoch", "1969-12-31T23:59:59.999+00:00", -1),
        ("a day's last millisecond", "1970-01-01T23:59:59.999+00:00", 86_399_999),
        ("29 February 2024", "2024-02-29T00:00:00.000+00:00", 1_709_164_800_000),
        ("29 February 2000", "2000-02-29T12:30:15.250+00:00", 951_827_415_250),
        ("1 March of a century's year", "2100-03-01T00:00:00.000+00:00", 4_107_542_400_000),
        ("31 December", "2026-12-31T00:00:00.000+00:00", 1_798_675_200_000),
        ("a time as 0.1.0 wrote it", "2026-10-14T09:26:53.589+00:00", None),
        ("a time of the database's clock", "2026-12-01T08:00:00.000+00:00", T0),
        ("the first year", "0001-01-01T00:00:00.000+00:00", -62_135_596_800_000),
        ("the last millisecond of 9999", "9999-12-31T23:59:59.999+00:00", 253_402_300_799_999),
    ):
        if ms is None:
            moment = datetime.datetime.fromisoformat(time)
            ms = calendar.timegm(moment.utctimetuple()) * 1000 + moment.microsecond // 1000
        cases.gives(name, {"time": time}, {"ms": ms})
    day, last = "29 February 2024", "a day's last millisecond"
    for name, from_, time in (
        ("29 February 2100", day, "2100-02-29T00:00:00.000+00:00"),
        ("29 February 2023", day, "2023-02-29T00:00:00.000+00:00"),
        ("31 April", "31 December", "2026-04-31T00:00:00.000+00:00"),
        ("month 13", "31 December", "2026-13-01T00:00:00.000+00:00"),
        ("month 0", "31 December", "2026-00-31T00:00:00.000+00:00"),
        ("day 0", "31 December", "2026-12-00T00:00:00.000+00:00"),
        ("hour 24", last, "1970-01-01T24:00:00.000+00:00"),
        ("minute 60", last, "1970-01-01T23:60:59.999+00:00"),
        ("a leap second", last, "1970-01-01T23:59:60.000+00:00"),
        ("two decimals", last, "1970-01-01T23:59:59.99+00:00"),
        ("six decimals", last, "1970-01-01T23:59:59.999000+00:00"),
        ("the offset Z", last, "1970-01-01T23:59:59.999Z"),
        ("another offset", last, "1970-01-01T23:59:59.999+01:00"),
        ("a space for the T", last, "1970-01-01 23:59:59.999+00:00"),
        (
            "a digit that is not ASCII",
            "the epoch",
            "197\N{ARABIC-INDIC DIGIT ZERO}-01-01T00:00:00.000+00:00",
        ),
        ("a final newline", "the epoch", "1970-01-01T00:00:00.000+00:00\n"),
        ("the empty text", "the epoch", ""),
    ):
        cases.refuses(name, from_, {"time": time}, "time")
    return cases


# -- leaf.json ------------------------------------------------------------------------------------

DECISION = "5f0c1f0e-7a44-4a55-8f0e-0d6f3b1c9a01"
RECORD = h(b"a record").hex()
COMMITTED = h(b"an answer's commitment").hex()


def payload_of(log: str, kind: str, subject: str, stream: str, n: int) -> str:
    """A payload of the kinds the logs here hold: digests and ids."""
    digest = h(f"{log} {kind} {subject} {n}".encode()).hex()
    if log == "registry":
        agent, _, version = subject.partition("@")
        held = {"agent": agent, "version": version, "digest": digest, "org": None}
        if kind == "agent.published":
            held |= {"archive_sha256": h(digest.encode()).hex(), "key_id": "ed25519:" + "0" * 16}
        return canonical({**held, "by": "publisher-1"})
    if kind == "decision.created":
        commitment = h(digest.encode()).hex()
        return canonical({"answer_sha256": commitment, "org": stream, "record_sha256": digest})
    return canonical({"org": stream or None, "sha256": digest})


def event(
    log: str, kind: str, org: str, subject: str, payload: str | None = None, **more: Any
) -> Event:
    held = payload_of(log, kind, subject, org, 0) if payload is None else payload
    fields = {"seq": 4184, "time": stamp(T0), **more}
    return Event(log, org=org, subject=subject, kind=kind, payload=held, **fields).hashed()


def leaf_shown(leaf: Leaf) -> Case:
    if isinstance(leaf, Opened):
        return {
            "type": "bridge",
            "origin": leaf.origin,
            "seq": leaf.seq,
            "time": leaf.time,
            "head_hash": leaf.head_hash,
        }
    assert not isinstance(leaf, Raw)
    if isinstance(leaf, KeyMade):
        return {"type": "key", "introduction": leaf.introduction}
    return {
        "type": "event",
        "seq": leaf.seq,
        "time": leaf.time,
        "org": leaf.org,
        "subject": leaf.subject,
        "kind": leaf.kind,
        "org_prev": leaf.org_prev,
        "prev_hash": leaf.prev_hash,
        "event_hash": leaf.event_hash,
        "nonce": b64(leaf.nonce),
    }


def leaf_cases() -> Cases:
    cases = Cases("leaf")

    def gives(name: str, leaf: Leaf, kind: str = "engine", payload: bool = True) -> None:
        given = {"kind": kind, "leaf": leaf_shown(leaf)}
        if isinstance(leaf, Event) and payload:
            given["payload"] = leaf.payload
        data = leaf.entry()
        cases.gives(name, given, {"entry": b64(data), "leaf_hash": leaf_hash(data).hex()})

    linked: Case = {
        "org_prev": 17,
        "prev_hash": h(b"the event before").hex(),
        "nonce": drawn(1, 16),
    }
    created = event("engine", "decision.created", "default", DECISION, **linked)
    gives("decision.created", created)
    for kind in ("output.held", "action.proposed"):
        gives(kind, event("engine", kind, "default", DECISION, **linked))
    gives(
        "automation.held over every organization, in the deployment's stream",
        event("engine", "automation.held", "", f"hold:{DECISION}", '{"org":null}', **linked),
    )
    gives(
        "input_hash.epoch, a deployment's kind with no org",
        event("engine", "input_hash.epoch", "", "keys", '{"epoch":2}', **linked),
    )
    gives(
        "a stream's first leaf",
        replace(created, org_prev=0, prev_hash=ZERO, nonce=drawn(2, 16)).hashed(),
    )
    gives("a 63-byte organization id", event("engine", "decision.created", "o" * 63, DECISION))
    gives("a subject of 255 bytes", event("engine", "decision.created", "default", "s" * 255))
    full = Event("engine", 1, "t" * 255, "o" * 255, "s" * 255, "k" * 125, "{}", nonce=drawn(3, 16))
    full = replace(full, event_hash=RECORD)
    gives("an event entry of 1,024 bytes", full, payload=False)
    assert len(full.entry()) == 1024
    gives("the bridge of an empty chain", Opened(ORIGIN))
    bridge = Opened(ORIGIN, 4183, stamp(T0 - 1000), h(b"the chain's last event").hex())
    gives("the bridge of a chain", bridge)
    key_leaf = KeyMade(introduction(ORIGIN, 1000, NEW, T0, OLD, NEW))
    gives("a key leaf", key_leaf)
    gives("a key leaf of 16,448 bytes", KeyMade("k" * 16_418))
    assert len(KeyMade("k" * 16_418).entry()) == 16_448

    def registered(name: str, kind: str, org: str, subject: str, payload: Any) -> None:
        leaf = event("registry", kind, org, subject, canonical(payload), **linked)
        gives(name, leaf, "registry")

    registered(
        "a registry leaf, its stream the payload's namespace",
        "namespace.approved",
        "acme",
        "namespace:other",
        {"namespace": "acme", "agent": "another/agent", "org": "claimant"},
    )
    version = "acme/triage@1.0.0"
    published = {"agent": "acme/triage", "version": "1.0.0", "digest": RECORD}
    registered(
        "a registry leaf, its stream of the payload's agent, the payload's org null",
        "agent.published",
        "acme",
        version,
        {**published, "org": None},
    )
    registered(
        "a registry leaf, its stream the namespace, the payload's org a claiming organization's",
        "agent.published",
        "acme",
        version,
        {**published, "org": "claimant"},
    )
    registered(
        "a registry leaf, its stream of a subject namespace:<ns>",
        "namespace.created",
        "acme",
        "namespace:acme",
        {"publisher_type": "community", "namespace": None},
    )
    registered(
        "a registry leaf, its stream of the payload's agent, whatever its subject",
        "agent.published",
        "acme",
        "namespace:other",
        published,
    )
    registered(
        "a registry leaf in the registry's own stream",
        "site.registered",
        "",
        "site:0011223344556677",
        {"org": "claimant"},
    )
    longest = f"{'n' * 63}/{'m' * 63}@1.0.0-{'r' * 58}"
    registered(
        "a version's subject of 192 bytes",
        "agent.published",
        "n" * 63,
        longest,
        {"agent": longest.partition("@")[0]},
    )
    assert len(longest) == 192

    data = created.entry()
    was = "decision.created"

    def refuses(name: str, changed: bytes, from_: str = was, kind: str = "engine") -> None:
        cases.refuses(name, from_, {"kind": kind, "entry": b64(changed)}, "leaf")

    label = framed(LABELS["engine"])
    refuses("an unknown label", data.replace(label, framed("mendari.log-leaf/2")))
    refuses("the label of another kind of log", data, kind="registry")
    refuses("one byte left over", data + b"\0")
    refuses("the last field one byte short", data[:-1])
    org = framed("default")
    refuses("a framed length past the entry", data.replace(org, b"\0\0\0\xfa" + org[4:]))
    refuses("a time of 256 bytes", replace(created, time="t" * 256).entry())
    refuses("a subject of 256 bytes", replace(created, subject="s" * 256).entry())
    grown = replace(full, kind="k" * 126).entry()
    refuses("an event entry of 1,025 bytes", grown, "an event entry of 1,024 bytes")
    refuses("a key leaf of 16,449 bytes", KeyMade("k" * 16_419).entry(), "a key leaf")
    refuses("invalid UTF-8", data.replace(org, framed(b"defaul\xff")))
    refuses("U+0000 in org", data.replace(org, framed(b"defaul\0")))
    refuses("the bridge one byte long", bridge.entry() + b"\0", "the bridge of a chain")
    refuses("an empty entry", b"")
    return cases


# -- tree.json, inclusion.json, consistency.json --------------------------------------------------

LARGE = 1_000_003


def hexes(hashes: Iterable[bytes]) -> list[str]:
    return [held.hex() for held in hashes]


def swapped(proof: list[bytes], one: int, other: int) -> list[bytes]:
    proof = list(proof)
    proof[one], proof[other] = proof[other], proof[one]
    return proof


def flipped(data: bytes) -> bytes:
    return bytes([data[0] ^ 1]) + data[1:]


def tree_files() -> list[Cases]:
    ruled = Tree([leaf_hash(u64(i)) for i in range(LARGE)])
    trees = Cases("tree", leaf_hash_rule=RULE)
    for size in (*range(1, 65), 255, 256, 257, 65_535, 65_536, 65_537):
        trees.gives(f"size {size}", {"size": size}, {"root": ruled.root(size).hex()})

    inclusion = Cases("inclusion", leaf_hash_rule=RULE)

    def held(index: int, size: int) -> Case:
        return {
            "index": index,
            "size": size,
            "leaf_hash": ruled.hashes[index].hex(),
            "proof": hexes(ruled.inclusion(index, size)),
            "root": ruled.root(size).hex(),
        }

    places = [(index, size) for size in range(1, 18) for index in range(size)]
    places += [(n, size) for size in (255, 256, 257, LARGE) for n in (0, size // 2, size - 1)]
    for index, size in places:
        inclusion.gives(f"leaf {index} of {size}", held(index, size), {"valid": True})
    was = held(5, 11)
    proof = ruled.inclusion(5, 11)
    # The last step of leaf 5 of 11 has its sibling on the right: the root of one that puts it on
    # the left is another.
    last = ruled.mth(0, 8)
    confused = node(ruled.mth(8, 11), last).hex()
    assert node(last, ruled.mth(8, 11)) == ruled.root(11)
    for name, change in (
        ("an index equal to the size", {"index": 11}),
        ("another leaf's index", {"index": 4}),
        ("a size a level deeper", {"size": 17}),
        ("a proof one hash short", {"proof": hexes(proof[:-1])}),
        ("a proof one hash long", {"proof": hexes([*proof, bytes(32)])}),
        ("no proof", {"proof": []}),
        ("two hashes swapped", {"proof": hexes(swapped(proof, 0, 1))}),
        ("one bit of a hash", {"proof": hexes([*proof[:-1], flipped(proof[-1])])}),
        ("one bit of the leaf's hash", {"leaf_hash": flipped(ruled.hashes[5]).hex()}),
        ("left taken for right at the last level", {"root": confused}),
    ):
        inclusion.refuses(name, "leaf 5 of 11", {**was, **change}, "inclusion")
    none = {**held(0, 1), "size": 0}
    inclusion.refuses("size 0", "leaf 0 of 1", none, "inclusion")
    # A root that the wrong proof leads to: only the sizes refuse it.
    one, two = ruled.hashes[:2]
    longer = {"leaf_hash": one.hex(), "proof": [two.hex()], "root": node(two, one).hex()}
    inclusion.refuses(
        "a proof past the tree's top, leading to the root given",
        "leaf 0 of 1",
        {"index": 0, "size": 1, **longer},
        "inclusion",
    )
    shorter = {"leaf_hash": one.hex(), "proof": [two.hex()], "root": node(one, two).hex()}
    inclusion.refuses(
        "a proof that stops below the tree's top, leading to the root given",
        "leaf 0 of 4",
        {"index": 0, "size": 4, **shorter},
        "inclusion",
    )
    alone = {**held(0, 1), "index": 1}
    inclusion.refuses("index 1 of one leaf, its hash the root", "leaf 0 of 1", alone, "inclusion")
    past = {**held(1, 2), "index": 3}
    inclusion.refuses(
        "an index past the size, the proof leading to the root", "leaf 1 of 2", past, "inclusion"
    )
    many = {**was, "proof": ["00" * 32] * 64}
    inclusion.refuses("a proof of 64 hashes", "leaf 5 of 11", many, "too_large")
    past = {**many, "index": 11}
    inclusion.refuses(
        "64 hashes and an index past the size (two codes)", "leaf 5 of 11", past, "too_large"
    )

    consistency = Cases("consistency", leaf_hash_rule=RULE)

    def between(first: int, second: int) -> Case:
        return {
            "first": first,
            "second": second,
            "proof": hexes(ruled.consistency(first, second)),
            "first_root": ruled.root(first).hex(),
            "second_root": ruled.root(second).hex(),
        }

    pairs = [(first, second) for second in range(1, 18) for first in range(1, second + 1)]
    pairs += [(32, 57), (64, 257), (128, 255), (256, 257), (255, 256), (1000, LARGE)]
    for first, second in pairs:
        consistency.gives(f"{first} to {second}", between(first, second), {"valid": True})
    was, proof = between(6, 13), ruled.consistency(6, 13)
    roots = {"first_root": was["second_root"], "second_root": was["first_root"]}
    for name, change in (
        ("the first larger than the second", {"first": 13, "second": 6, **roots}),
        ("from 0", {"first": 0}),
        ("an empty proof", {"proof": []}),
        ("a hash dropped", {"proof": hexes(proof[:-1])}),
        ("a hash more", {"proof": hexes([*proof, bytes(32)])}),
        ("two hashes swapped", {"proof": hexes(swapped(proof, 0, 1))}),
        ("the roots exchanged", roots),
        ("one bit of a hash", {"proof": hexes([flipped(proof[0]), *proof[1:]])}),
        ("another first root", {"first_root": ruled.root(5).hex()}),
        ("another second root", {"second_root": ruled.root(12).hex()}),
    ):
        consistency.refuses(name, "6 to 13", {**was, **change}, "consistency")
    same = between(6, 6)
    with_one = {**same, "proof": hexes(proof[:1])}
    consistency.refuses("equal sizes with a proof", "6 to 6", with_one, "consistency")
    apart = {**same, "second_root": ruled.root(7).hex()}
    consistency.refuses("equal sizes and two roots", "6 to 6", apart, "consistency")
    power = between(8, 13)
    other = {**power, "first_root": ruled.root(7).hex()}
    consistency.refuses("another root at a power of two", "8 to 13", other, "consistency")
    # Roots that the wrong proof leads to: only the sizes refuse it.
    one, two = ruled.hashes[:2]
    stops = {"proof": [two.hex()], "first_root": one.hex(), "second_root": node(one, two).hex()}
    consistency.refuses(
        "a proof that stops below the second tree's top, leading to the roots given",
        "1 to 4",
        {"first": 1, "second": 4, **stops},
        "consistency",
    )
    more, past = bytes(32), between(3, 4)
    past["proof"].append(more.hex())
    past["first_root"] = node(more, ruled.root(3)).hex()
    past["second_root"] = node(more, ruled.root(4)).hex()
    consistency.refuses(
        "a proof past the second tree's top, leading to the roots given",
        "3 to 4",
        past,
        "consistency",
    )
    three = ruled.root(3)
    turned = {"first_root": three.hex(), "second_root": node(three, more).hex()}
    consistency.refuses(
        "the first larger than the second, the proof leading to the roots given",
        "2 to 3",
        {"first": 3, "second": 2, "proof": hexes([three, more]), **turned},
        "consistency",
    )
    path = {**between(3, 3), "proof": hexes([ruled.hashes[2], node(one, two)])}
    consistency.refuses(
        "equal sizes with a proof that leads to their root", "3 to 3", path, "consistency"
    )
    unproved = {**between(3, 5), "proof": [], "second_root": ruled.root(3).hex()}
    consistency.refuses("no proof between two sizes of one root", "3 to 5", unproved, "consistency")
    # The larger root is of the same bytes, so only the hashes' lengths refuse it.
    seed, beside, left = byte_moved(ruled.consistency(3, 4))
    moved = {**between(3, 4), "proof": hexes([seed, beside, left])}
    moved["first_root"] = node(left, seed).hex()
    consistency.refuses(
        "a byte moved from a hash to the one before, leading to the roots given",
        "3 to 4",
        moved,
        "consistency",
    )
    many = {**was, "proof": ["00" * 32] * 64}
    consistency.refuses("a proof of 64 hashes", "6 to 13", many, "too_large")
    back = {**many, "first": 13, "second": 6}
    consistency.refuses(
        "64 hashes and the first larger than the second (two codes)", "6 to 13", back, "too_large"
    )
    return [trees, inclusion, consistency]


# -- note.json ------------------------------------------------------------------------------------

SHOWN_ROOT = h(b"a root")
NO_RECALLS = h(framed("mendari.recalls/1") + bytes(4))


def shown_head(
    origin: str, size: int, root: bytes, time: int, recalls: bytes | None = None
) -> Case:
    shown = {"origin": origin, "size": size, "root": b64(root), "time": time}
    return shown if recalls is None else {**shown, "recalls": b64(recalls)}


def note_cases() -> Cases:
    cases = Cases("note")
    head = (ORIGIN, 1000, SHOWN_ROOT, T0)
    text, shown = head_text(*head), shown_head(*head)
    one, two = "an Ed25519 head", "a trust entry of two keys, both signing"
    good, hybrid = note(text, ORIGIN, OLD), note(text, ORIGIN, OLD, COMPANION)

    def of(sent: str, trusted: Case = ENTRY, **more: Any) -> Case:
        return {"entry": trusted, "note": sent, **more}

    cases.gives(one, of(good), shown)
    recalling = (HUB, 1000, SHOWN_ROOT, T0, NO_RECALLS)
    registry = "a registry's head, with recalls"
    hub_text = head_text(*recalling)
    cases.gives(registry, of(note(hub_text, HUB, OLD), REGISTRY), shown_head(*recalling))
    cases.gives(
        "a line by a key the entry does not hold", of(note(text, ORIGIN, OTHER, OLD)), shown
    )
    cases.gives("an ML-DSA-65 line beside, against the Ed25519 key only", of(hybrid), shown)
    cases.gives(two, of(hybrid, BOTH), shown)
    cases.gives(
        "both lines, in the other order", of(note(text, ORIGIN, COMPANION, OLD), BOTH), shown
    )
    cases.gives("four lines", of(note(text, ORIGIN, OTHER, NEW, THIEF, OLD)), shown)
    ahead = "a head 600,000 ms ahead of the clock"
    cases.gives(ahead, of(good, clock=T0 - 600_000), shown)
    cases.refuses(
        "a head 600,001 ms ahead of the clock", ahead, of(good, clock=T0 - 600_001), "time"
    )

    def malformed(name: str, changed: str, from_: str = one, trusted: Case = ENTRY) -> None:
        origin = trusted["origin"]
        cases.refuses(name, from_, of(note(changed, origin, OLD), trusted), "malformed")

    cases.refuses("no final newline", one, of(good[:-1]), "malformed")
    cases.refuses("no signature line", one, of(text + "\n"), "malformed")
    cases.refuses("no blank line", one, of(good.replace("\n\n", "\n")), "malformed")
    cases.refuses("a hyphen for the dash", one, of(good.replace("\N{EM DASH}", "-")), "malformed")
    short_line = text + "\n" + f"\N{EM DASH} {ORIGIN} {b64(OLD.hint(ORIGIN))}\n"
    cases.refuses("a line with no signature after its key id", one, of(short_line), "malformed")
    malformed("a blank line inside the text", text.replace("\ntime", "\n\ntime"))
    for name, size in (
        ("a size with a leading zero", "01000"),
        ("a negative size", "-1000"),
        ("size 0", "0"),
        ("a size past 2^63 - 1", str(2**63)),
        ("a size in other digits", "\N{ARABIC-INDIC DIGIT ONE}000"),
    ):
        malformed(name, text.replace("\n1000\n", f"\n{size}\n"))
    root = b64(SHOWN_ROOT)
    malformed("a root of 31 bytes", text.replace(root, b64(SHOWN_ROOT[:31])))
    malformed("a root with no padding", text.replace(root, root.rstrip("=")))
    loose = root[:-2] + chr(ord(root[-2]) + 1) + "="
    malformed("a root whose last character holds more bits", text.replace(root, loose))
    malformed("a time that is not decimal", text.replace(f"time {T0}", "time 2026-12-01"))
    malformed("a time with a leading zero", text.replace("time ", "time 0"))
    malformed("a time with no word before it", text.replace("time ", ""))
    bare = hub_text.replace("recalls ", "")
    malformed("recalls with no word before it", bare, registry, REGISTRY)
    malformed("no time", text.replace(f"time {T0}\n", ""))
    malformed("an unknown line", text + "more 1\n")
    malformed("an engine's head with recalls", text + f"recalls {b64(NO_RECALLS)}\n")
    without = head_text(HUB, 1000, SHOWN_ROOT, T0)
    malformed("a registry's head with no recalls", without, registry, REGISTRY)
    malformed("an origin that starts with mendari.", text.replace(ORIGIN, "mendari.example/log"))
    malformed("an origin with a space", text.replace(ORIGIN, "engine example/log"))
    introduced = introduction(ORIGIN, 1000, NEW, T0, OLD, NEW)
    cases.refuses("an introduction given as a head", one, of(introduced), "malformed")

    padding = line("x", b"0000", bytes(12_900))
    long = good + padding
    assert len(long.encode()) >= 17 * 1024
    cases.refuses("a note of 17 KiB", one, of(long), "too_large")
    five = note(text, ORIGIN, OTHER, NEW, THIEF, ACCEPTANCE, OLD)
    cases.refuses("five lines", "four lines", of(five), "too_large")
    other = "other.example/mendari/log"
    elsewhere = note(head_text(other, 1000, SHOWN_ROOT, T0), other, OLD)
    cases.refuses("another log's head", one, of(elsewhere), "origin")
    long_origin = "o" * 256
    past = note(head_text(long_origin, 1000, SHOWN_ROOT, T0), long_origin, OLD)
    cases.refuses("an origin of 256 bytes", one, of(past), "too_large")
    # A cap comes before the form of what it bounds, and a text's lines are read in their order.
    for name, changed in (
        ("an origin of 302 bytes, a space in it (two codes)", "o" * 300 + " x"),
        ("an origin of 308 bytes that starts with mendari. (two codes)", "mendari." + "o" * 300),
        ("an origin of 256 bytes in 128 characters (two codes)", "é" * 128),
    ):
        sent = note(head_text(changed, 1000, SHOWN_ROOT, T0), ORIGIN, OLD)
        cases.refuses(name, one, of(sent), "too_large")
    sent = note(head_text(long_origin, 0, SHOWN_ROOT, T0), ORIGIN, OLD)
    cases.refuses("an origin of 256 bytes and size 0 (two codes)", one, of(sent), "too_large")
    sent = note(head_text(long_origin, 1000, SHOWN_ROOT, T0) + "more 1\n", ORIGIN, OLD)
    cases.refuses("an origin of 256 bytes and a line more (two codes)", one, of(sent), "malformed")
    cases.refuses("a note of 17 KiB, cut (two codes)", one, of(long[:-1]), "too_large")
    cases.refuses("a note of 17 KiB with U+0000 (two codes)", one, of("\0" + long), "too_large")
    unread = five.replace("\N{EM DASH}", "-", 1)
    cases.refuses("five lines, one in no form (two codes)", "four lines", of(unread), "too_large")
    sent = note(head_text(other, 0, SHOWN_ROOT, T0), other, OLD)
    cases.refuses("another log's head of size 0 (two codes)", one, of(sent), "malformed")
    cases.refuses(
        "a head by another key, ahead of the clock (two codes)",
        ahead,
        of(note(text, ORIGIN, OTHER), clock=T0 - 600_001),
        "missing_signature",
    )

    missing = "missing_signature"
    cases.refuses("signed by another key only", one, of(note(text, ORIGIN, OTHER)), missing)
    cases.refuses("the ML-DSA-65 line stripped", two, of(good, BOTH), missing)
    cases.refuses(
        "the Ed25519 line stripped", two, of(note(text, ORIGIN, COMPANION), BOTH), missing
    )
    typed = h(ORIGIN.encode() + b"\n\x06" + COMPANION.public)[:4]
    wrong_id = good + line(ORIGIN, typed, COMPANION.sign(text))
    cases.refuses("an ML-DSA-65 key id made with a type byte", two, of(wrong_id, BOTH), missing)
    named = text + "\n" + line("another.name", OLD.hint(ORIGIN), OLD.sign(text))
    cases.refuses("the key's id under another name", one, of(named), missing)
    changed = good.replace("\n1000\n", "\n1001\n")
    cases.refuses("a text changed after it was signed", one, of(changed), "signature")
    bad = good + line(ORIGIN, OLD.hint(ORIGIN), bytes(64))
    cases.refuses("a known key's failing line beside its good one", one, of(bad), "signature")
    cut = text + "\n" + line(ORIGIN, OLD.hint(ORIGIN), OLD.sign(text)[:-1])
    cases.refuses("a signature one byte short", one, of(cut), "signature")
    weak = good + line(ORIGIN, COMPANION.hint(ORIGIN), flipped(COMPANION.sign(text)))
    cases.refuses("a failing ML-DSA-65 line", two, of(weak, BOTH), "signature")
    only_bad = text + "\n" + line(ORIGIN, OLD.hint(ORIGIN), bytes(64))
    cases.refuses(
        "a failing line and a key that did not sign (two codes)", two, of(only_bad, BOTH), missing
    )
    later = entry(ORIGIN, OLD, start=1001)
    cases.refuses(
        "another log's head, below the entry's from (two codes)",
        one,
        of(elsewhere, later),
        "origin",
    )
    cases.refuses(
        "a failing line, below the entry's from (two codes)", one, of(only_bad, later), missing
    )
    return cases


# -- keys.json ------------------------------------------------------------------------------------


def keys_cases() -> Cases:
    cases = Cases("keys")
    to_new = introduction(ORIGIN, 1000, NEW, T0, OLD, NEW)
    to_both = introduction(ORIGIN, 1000, COMPANION, T0, OLD, COMPANION)
    from_both = introduction(ORIGIN, 2000, NEW, T0, OLD, COMPANION, NEW)
    successor = log_keys(ENTRY, to_new)

    def at(size: int, keys: str, trusted: Case = ENTRY) -> Case:
        return {"entry": trusted, "log_keys": keys, "size": size}

    def head(size: int, *signers: Key) -> str:
        return note(head_text(ORIGIN, size, SHOWN_ROOT, T0), ORIGIN, *signers)

    def with_head(sent: str, keys: str | None, trusted: Case = ENTRY) -> Case:
        return {"entry": trusted, "log_keys": keys, "note": sent}

    def accepted(size: int) -> Case:
        return shown_head(ORIGIN, size, SHOWN_ROOT, T0)

    later = entry(ORIGIN, NEW, start=1000)
    cases.gives("one key", at(1, log_keys(ENTRY)), {"entry": ENTRY})
    cases.gives("the entry in force at 999", at(999, successor), {"entry": ENTRY})
    made = "the entry in force at 1,000"
    cases.gives(made, at(1000, successor), {"entry": later})
    hybrid = entry(ORIGIN, OLD, COMPANION, start=1000)
    added = "an ML-DSA-65 companion added"
    cases.gives(added, at(1000, log_keys(ENTRY, to_both)), {"entry": hybrid})
    cases.gives(
        "a key of two replaced, the other kept",
        at(2000, log_keys(ENTRY, to_both, from_both)),
        {"entry": entry(ORIGIN, NEW, COMPANION, start=2000)},
    )
    two = "an introduction signed by both keys of an entry"
    cases.gives(two, at(1999, log_keys(BOTH, from_both), BOTH), {"entry": BOTH})
    before, after = "a head of 999 by the old key", "a head of 1,000 by the new key"
    cases.gives(before, with_head(head(999, OLD), successor), accepted(999))
    cases.gives(after, with_head(head(1000, NEW), successor), accepted(1000))
    held = "a head at a later entry's from"
    cases.gives(held, with_head(head(1000, NEW), None, later), accepted(1000))
    onward = log_keys(ENTRY, to_new, introduction(ORIGIN, 2000, OTHER, T0, NEW, OTHER))
    held_list = "a later entry, the document's root before it"
    cases.gives(held_list, at(1999, onward, later), {"entry": later})
    cases.gives(
        "a later entry, an introduction past it applied",
        at(2000, onward, later),
        {"entry": entry(ORIGIN, OTHER, start=2000)},
    )

    def root_note(*signers: Key, kind: str = "registry") -> Case:
        text = f"mendari.log-root/1\n{HUB}\nkind {kind}\n{OLD.text(HUB)}\ntime {T0}\n"
        sent = note(text, HUB, *signers)
        return {"acceptance_key": b64(ACCEPTANCE.public), "root_introduction": sent}

    pinned = "a registry's root introduction by its acceptance key"
    cases.gives(pinned, root_note(ACCEPTANCE), {"entry": REGISTRY})

    missing = "missing_signature"
    cases.refuses("a root introduction by another key", pinned, root_note(OLD), missing)
    cases.refuses(
        "a root introduction of an engine's log",
        pinned,
        root_note(ACCEPTANCE, kind="engine"),
        "malformed",
    )

    def listed(*signers: Key) -> Case:
        return at(1000, log_keys(ENTRY, introduction(ORIGIN, 1000, NEW, T0, *signers)))

    cases.refuses("an introduction by the new key only", made, listed(NEW), missing)
    cases.refuses("an introduction by the old key only", made, listed(OLD), missing)
    partly = log_keys(BOTH, introduction(ORIGIN, 2000, NEW, T0, OLD, NEW))
    cases.refuses("an introduction by one key of two", two, at(2000, partly, BOTH), missing)
    text, _, _ = to_new.partition("\n\n")
    text += "\n"
    unproved = note(text, ORIGIN, OLD) + line(ORIGIN, NEW.hint(ORIGIN), bytes(64))
    cases.refuses(
        "a new key's line that fails", made, at(1000, log_keys(ENTRY, unproved)), "signature"
    )
    second = introduction(ORIGIN, 999, OTHER, T0, NEW, OTHER)
    same = introduction(ORIGIN, 1000, OTHER, T0, NEW, OTHER)
    cases.refuses(
        "introductions out of order", made, at(1000, log_keys(ENTRY, to_new, second)), "keys"
    )
    cases.refuses("two of one from", made, at(1000, log_keys(ENTRY, to_new, same)), "keys")
    cases.refuses(
        "a root that is not the trust entry",
        made,
        at(1000, log_keys(entry(ORIGIN, OTHER), to_new)),
        "keys",
    )
    other = entry("other.example/mendari/log", OLD)
    cases.refuses("another log's keys", made, at(1000, log_keys(other)), "origin")
    as_registry = log_keys({**ENTRY, "kind": "registry"}, to_new)
    cases.refuses("keys of another kind of log", made, at(1000, as_registry), "origin")
    renamed = successor.replace("mendari.log-keys/1", "mendari.log-keys/2")
    cases.refuses("another format", made, at(1000, renamed), "malformed")
    more = json.dumps({**json.loads(successor), "more": 1})
    cases.refuses("a member the format does not name", made, at(1000, more), "malformed")
    zeroed = successor.replace('"from": 1,', '"from": 1.0,')
    cases.refuses("a from written 1.0", made, at(1000, zeroed), "malformed")
    cases.refuses(
        "a head of 1,000 by the old key only", after, with_head(head(1000, OLD), successor), missing
    )
    cases.refuses(
        "a head of 999 by the new key only", before, with_head(head(999, NEW), successor), missing
    )
    below = with_head(head(999, NEW), None, later)
    cases.refuses("a head below a held entry's from", held, below, missing)
    for name, unmade in (
        ("a later entry of a key no introduction makes", entry(ORIGIN, THIEF, start=1000)),
        ("a later entry from a size no introduction is", entry(ORIGIN, NEW, start=999)),
    ):
        cases.refuses(name, held_list, at(1999, onward, unmade), "keys")
    twice = successor.replace('"kind": "engine"', '"kind": "engine", "kind": "engine"')
    cases.refuses("a member written twice", made, at(1000, twice), "malformed")

    # A key of another length, under the key id that its bytes give.
    for name, algorithm, public in (
        ("an Ed25519 key of 31 bytes", "ed25519", OLD.public[:31]),
        ("an Ed25519 key of 33 bytes", "ed25519", OLD.public + b"\0"),
        ("an ML-DSA-65 key of 1,951 bytes", "mldsa65", COMPANION.public[:-1]),
    ):
        key = key_text(ORIGIN, algorithm, public)
        cases.refuses(name, "one key", at(1, log_keys({**ENTRY, "keys": [key]})), "malformed")

    # A root in no form, whatever the trust entry.
    wrong_id = OLD.text(ORIGIN).replace(OLD.hint(ORIGIN).hex(), "00000000")
    for name, changes in (
        ("a key under another key id", {"keys": [wrong_id]}),
        ("a root with no key", {"keys": []}),
        ("a root of two Ed25519 keys", {"keys": [OLD.text(ORIGIN), OTHER.text(ORIGIN)]}),
        ("a root's key of another name", {"keys": [OLD.text(HUB)]}),
        ("a root from 0", {"from": 0}),
        ("a kind of log there is not", {"kind": "x"}),
    ):
        cases.refuses(name, "one key", at(1, log_keys({**ENTRY, **changes})), "malformed")

    def told(changed: str, *signers: Key, name: str = ORIGIN, root: Case = ENTRY) -> Case:
        """The list of one introduction of this text."""
        return at(1000, log_keys(root, note(changed, name, *signers)))

    for name, before_, after_ in (
        ("an introduction's from with no word before it", "from 1000", "1000"),
        ("an introduction's time with no word before it", f"time {T0}", f"{T0}"),
        ("an introduction of another format", "mendari.log-key/1", "mendari.log-key/2"),
        ("an introduction of a key of another name", NEW.text(ORIGIN), NEW.text(HUB)),
    ):
        cases.refuses(name, made, told(text.replace(before_, after_), OLD, NEW), "malformed")
    for name, before_, after_ in (
        ("a root introduction's kind with no word before it", "kind registry", "registry"),
        ("a root introduction's time with no word before it", f"time {T0}", f"{T0}"),
        ("a root introduction of another format", "mendari.log-root/1", "mendari.log-root/2"),
    ):
        root_text = root_note()["root_introduction"].removesuffix("\n").replace(before_, after_)
        sent = {**root_note(), "root_introduction": note(root_text, HUB, ACCEPTANCE)}
        cases.refuses(name, pinned, sent, "malformed")

    # Two codes: the order of section 7.4, and of section 10.4 step 1.
    elsewhere = "other.example/mendari/log"
    away = introduction(elsewhere, 1000, NEW, T0, OLD, NEW)
    cases.refuses(
        "an introduction of another origin (two codes)",
        made,
        at(1000, log_keys(ENTRY, away)),
        "origin",
    )
    away = introduction(elsewhere, 1, NEW, T0, OLD, NEW)
    cases.refuses(
        "an introduction of another origin, no later than the root (two codes)",
        made,
        at(1000, log_keys(ENTRY, away)),
        "keys",
    )
    by_bad = note(text, ORIGIN) + line(ORIGIN, OLD.hint(ORIGIN), bytes(64))
    cases.refuses(
        "the old key's line fails and the new key's is missing (two codes)",
        made,
        at(1000, log_keys(ENTRY, by_bad)),
        "signature",
    )
    new_bad = note(text, ORIGIN) + line(ORIGIN, NEW.hint(ORIGIN), bytes(64))
    cases.refuses(
        "the old key's line is missing and the new key's fails (two codes)",
        made,
        at(1000, log_keys(ENTRY, new_bad)),
        missing,
    )
    in_turn = log_keys(ENTRY, introduction(ORIGIN, 1000, NEW, T0, NEW), second)
    cases.refuses(
        "an introduction not signed, the next out of order (two codes)",
        made,
        at(1000, in_turn),
        missing,
    )
    unread = log_keys(other, text)
    cases.refuses(
        "another log's keys, an introduction in no form (two codes)",
        made,
        at(1000, unread),
        "malformed",
    )
    cases.refuses(
        "a later entry no introduction makes, one of them not signed (two codes)",
        held_list,
        at(
            1999,
            log_keys(ENTRY, introduction(ORIGIN, 1000, NEW, T0, NEW)),
            entry(ORIGIN, THIEF, start=1000),
        ),
        missing,
    )
    long_origin = text.replace("log-key/1", "log-key/2").replace(
        f"\n{ORIGIN}\n", f"\n{'o' * 256}\n"
    )
    cases.refuses(
        "an introduction of another format, its origin of 256 bytes (two codes)",
        made,
        told(long_origin, OLD, NEW),
        "malformed",
    )
    # The texts line by line, and the document member by member.
    past, unread_key = "o" * 256, NEW.text(ORIGIN) + "x"
    long_key = NEW.text(past)
    for name, changed, error in (
        (
            "an introduction's origin of 256 bytes, its key in no form",
            text.replace(f"\n{ORIGIN}\n", f"\n{past}\n").replace(NEW.text(ORIGIN), unread_key),
            "too_large",
        ),
        (
            "an introduction's from in no form, its key's name of 256 bytes",
            text.replace("from 1000", "1000").replace(NEW.text(ORIGIN), long_key),
            "malformed",
        ),
    ):
        cases.refuses(f"{name} (two codes)", made, told(changed, OLD, NEW), error)
    root_lines = ("mendari.log-root/1", HUB, "kind registry", OLD.text(HUB), f"time {T0}")
    for name, changed_lines, by, error in (
        ("another format, its origin of 256 bytes", {0: "x", 1: past}, ACCEPTANCE, "malformed"),
        (
            "an origin of 256 bytes, an engine's kind",
            {1: past, 2: "kind engine"},
            ACCEPTANCE,
            "too_large",
        ),
        (
            "an engine's kind, its key's name of 256 bytes",
            {2: "kind engine", 3: long_key},
            ACCEPTANCE,
            "malformed",
        ),
        (
            "a key's name of 256 bytes, its time in no form",
            {3: long_key, 4: "x"},
            ACCEPTANCE,
            "too_large",
        ),
        ("a time in no form, signed by another key", {4: "x"}, OTHER, "malformed"),
    ):
        told_root = "".join(changed_lines.get(n, held) + "\n" for n, held in enumerate(root_lines))
        sent = {**root_note(), "root_introduction": note(told_root, HUB, by)}
        cases.refuses(f"a root introduction: {name} (two codes)", pinned, sent, error)
    of_three = [key.text(ORIGIN) for key in (OLD, COMPANION, OTHER)]
    long_note = "x" * (16 * 1024 + 1)
    for name, root, notes, error in (
        ("an origin of 256 bytes, a root from 0", {"origin": past, "from": 0}, [], "too_large"),
        ("a kind there is not, three keys", {"kind": "x", "keys": of_three}, [], "malformed"),
        ("a root from 0, three keys", {"from": 0, "keys": of_three}, [], "malformed"),
        ("three keys, an introduction in no form", {"keys": of_three}, ["x"], "too_large"),
        ("a root with no key, 17 introductions", {"keys": []}, ["x"] * 17, "malformed"),
        ("an introduction in no form, the next of 16 KiB", {}, ["x", long_note], "malformed"),
    ):
        given = at(1, log_keys({**ENTRY, **root}, *notes))
        cases.refuses(f"{name} (two codes)", "one key", given, error)
    for name, rooted, members, error in (
        ("another format, an origin of 256 bytes", {"origin": past}, {"format": "x"}, "malformed"),
        ("an origin of 256 bytes, a root in no form", {"origin": past}, {"root": 1}, "too_large"),
        ("three keys, no list", {"keys": of_three}, {"introductions": 1}, "too_large"),
    ):
        changed = json.dumps({**json.loads(log_keys({**ENTRY, **rooted})), **members})
        cases.refuses(f"{name} (two codes)", "one key", at(1, changed), error)
    three = log_keys(entry(ORIGIN, OLD, COMPANION, OTHER))
    cases.refuses("three keys in an entry", "one key", at(1, three), "too_large")
    many = [introduction(ORIGIN, 2 + n, NEW, T0, OLD, NEW) for n in range(17)]
    cases.refuses("17 introductions", made, at(1000, log_keys(ENTRY, *many)), "too_large")
    cases.refuses(
        "17 introductions in no form (two codes)",
        made,
        at(1000, log_keys(ENTRY, *["x"] * 17)),
        "too_large",
    )
    cases.refuses(
        "three keys in no form (two codes)",
        "one key",
        at(1, log_keys({**ENTRY, "keys": ["x"] * 3})),
        "too_large",
    )
    return cases


# -- answer.json ----------------------------------------------------------------------------------

DECIDE = "POST /api/agents/{namespace}/{name}/decide"
FHIR_DECIDE = "POST /api/agents/{namespace}/{name}/fhir/decide"
SMART_DECIDE = "POST /api/smart/decide"
SALT = drawn(1000, 32)


def commitment(view: str, salt: bytes = SALT) -> str:
    """`answer_sha256` (§9.3) of a view's canonical text."""
    return h(framed("mendari.answer/1") + framed(salt) + framed(view)).hex()


def answer_cases() -> Cases:
    cases = Cases("answer")

    def of(body: str, route: str = DECIDE, salt: str = b64url(SALT), **more: Any) -> Case:
        return {"route": route, "body": b64(body.encode()), "salt": salt, **more}

    def gives(name: str, body: str, view: str, route: str = DECIDE) -> None:
        cases.gives(name, of(body, route), {"answer_sha256": commitment(view)})

    floats = '{"id": "d-1", "confidence": 1.0, "scores": {"b": 1e-07, "a": 0.10}}'
    floats_view = (
        '{"decision":{"confidence":1.0,"id":"d-1","scores":{"a":0.10,"b":1e-07}},"outputs":{}}'
    )
    was = "an answer with floats"
    gives(was, floats, floats_view)
    gives(
        "text that is not ASCII",
        '{"id": "d-1", "rationale": "fièvre \U0001f600"}',
        '{"decision":{"id":"d-1","rationale":"fi\\u00e8vre \\ud83d\\ude00"},"outputs":{}}',
    )
    gives(
        "no action",
        '{"id": "d-1", "actions": []}',
        '{"decision":{"actions":[],"id":"d-1"},"outputs":{}}',
    )
    with_outputs = '{"id": "d-1", "outputs": {"reply": {"text": "Bonjour", "parts": [1, 2.50]}}}'
    outputs_view = (
        '{"decision":{"id":"d-1"},"outputs":{"reply":{"parts":[1,2.50],"text":"Bonjour"}}}'
    )
    served = "nested outputs"
    gives(served, with_outputs, outputs_view)
    core = '"id": "d-1", "outcome": "automated", "confidence": 0.9'
    core_view = '{"decision":{"confidence":0.9,"id":"d-1","outcome":"automated"},"outputs":{}}'
    plain = "a decision alone"
    gives(plain, f"{{{core}}}", core_view)
    beside = '"notice": {"text": "n"}, "receipt": {"status": "pending"}'
    gives(
        "notice, receipt and replay are left out",
        f'{{{core}, {beside}, "replay": null}}',
        core_view,
    )
    whole = "a replay that is complete"
    gives(whole, f'{{{core}, "replay": {{"complete": true}}}}', core_view)
    released = (
        '{"id": "d-1", "actions": [{"id": "a-1", "name": "refill", "release": {"payload": "x"}},'
        ' {"id": "a-2", "args": {"release": "kept"}}]}'
    )
    released_view = (
        '{"decision":{"actions":[{"id":"a-1","name":"refill"},'
        '{"args":{"release":"kept"},"id":"a-2"}],"id":"d-1"},"outputs":{}}'
    )
    token = "an action's release token is left out"
    gives(token, released, released_view)
    task = '"task": {"resourceType": "Task"}'
    wrapped = f'{{"decision": {{{core}}}, {task}, {beside}}}'
    gives("the same decision from fhir/decide", wrapped, core_view, FHIR_DECIDE)
    gives("the same decision from smart/decide", wrapped, core_view, SMART_DECIDE)

    for name, salt in (
        ("a salt of 31 bytes", b64url(SALT[:31])),
        ("a salt of 33 bytes", b64url(SALT + b"\0")),
        ("a salt of 29 bytes, in base64url that decodes", b64url(SALT[:29])),
        ("a salt of 35 bytes, in base64url that decodes", b64url(SALT + bytes(3))),
        ("a salt with padding", b64url(SALT) + "="),
        ("a salt that is not base64url", "+" + b64url(SALT)[1:]),
        ("an empty salt", ""),
    ):
        cases.refuses(name, was, of(floats, salt=salt), "malformed")
    cases.refuses("an answer that is no object", was, of("[]"), "malformed")
    cases.refuses(
        "an answer from fhir/decide that is no object",
        "the same decision from fhir/decide",
        of("[]", FHIR_DECIDE),
        "malformed",
    )
    twice = of(floats.replace('"id": "d-1"', '"id": "d-1", "id": "d-1"'))
    cases.refuses("an answer with a member twice", was, twice, "malformed")
    no_decision = of(f"{{{core}}}", FHIR_DECIDE)
    cases.refuses(
        "no decision member", "the same decision from fhir/decide", no_decision, "malformed"
    )

    def differs(name: str, from_: str, body: str, view: str) -> None:
        cases.refuses(name, from_, of(body, answer_sha256=commitment(view)), "answer")

    differs("1.0 written again as 1", was, floats.replace("1.0,", "1,"), floats_view)
    differs("a lexeme written again", was, floats.replace("0.10", "0.1"), floats_view)
    differs("a member added to the decision", plain, f'{{{core}, "more": 1}}', core_view)
    moved = released.replace(', "release": {"payload": "x"}', "")
    moved = moved[:-1] + ', "release": {"payload": "x"}}'
    differs("a release token moved out of its action", token, moved, released_view)
    differs("outputs dropped", served, '{"id": "d-1"}', outputs_view)
    partial = '{"id": "d-1", "outcome": "automated", "replay": {"complete": false}}'
    differs("a replay that is not complete", whole, partial, core_view)
    another = of(floats, salt=b64url(drawn(1001, 32)), answer_sha256=commitment(floats_view))
    cases.refuses("another salt", was, another, "answer")
    return cases


# -- receipt.json ---------------------------------------------------------------------------------


def document(
    leaves: Sequence[Leaf],
    index: int,
    sent: str,
    size: int,
    origin: str = ORIGIN,
    payload: bool = True,
    salt: bytes | None = None,
) -> Case:
    """A receipt (§9.1) for a leaf in the head of `size` the note `sent` holds."""
    leaf = leaves[index]
    made: Case = {
        "format": "mendari.log-receipt/1",
        "origin": origin,
        "index": index,
        "leaf": b64(leaf.entry()),
        "proof": [b64(held) for held in tree_of(leaves).inclusion(index, size)],
        "head": sent,
    }
    if payload and isinstance(leaf, Event):
        made["event"] = {"payload": leaf.payload}
    return made if salt is None else {**made, "answer": {"salt": b64url(salt)}}


def signed_head(
    leaves: Sequence[Leaf],
    size: int,
    time: int,
    *keys: Key,
    origin: str = ORIGIN,
    recalls: bytes | None = None,
) -> str:
    return note(head_text(origin, size, tree_of(leaves).root(size), time, recalls), origin, *keys)


ANSWERS = {
    mode: json.dumps({"id": f"{n}{DECISION[1:]}", "outcome": "automated", "confidence": 1.0})
    for n, mode in enumerate(("off", "hash", "encrypt"), 1)
}


def answered(body: str, **more: Any) -> str:
    """The payload of the `decision.created` event that committed to an answer."""
    view = canonical({"decision": json.loads(body), "outputs": {}})
    record = h(body.encode()).hex()
    committed = {"answer_sha256": commitment(view), "org": "default", "record_sha256": record}
    return canonical({**committed, **more})


def proved(leaf: Leaf, index: int, size: int) -> Case:
    assert isinstance(leaf, Event)
    shown = {"subject": leaf.subject, "kind": leaf.kind, "event_hash": leaf.event_hash}
    return {"index": index, "size": size, **shown}


def receipt_cases() -> Cases:
    cases = Cases("receipt")
    ids = [json.loads(body)["id"] for body in ANSWERS.values()]
    off, hashed, encrypted = ANSWERS.values()
    effected = canonical({"action": "a-1", "org": "default", "receipt_sha256": RECORD})
    rest: list[Event | KeyMade] = [
        event("engine", "decision.created", "default", ids[0], answered(off), seq=1),
        event("engine", "decision.created", "default", ids[1], answered(hashed), seq=2),
        event(
            "engine",
            "decision.created",
            "default",
            ids[2],
            answered(encrypted, requested_by="p-1"),
            seq=4,
        ),
        event("engine", "action.receipt", "default", ids[0], effected, seq=5),
        # The answer of the first decision, committed to by an event of another kind, and by a
        # decision of another id.
        event("engine", "review.resolved", "default", ids[0], answered(off), seq=6),
        event("engine", "decision.created", "default", DECISION, answered(off), seq=7),
        KeyMade(introduction(ORIGIN, 8, NEW, T0, OLD, NEW)),
        event("engine", "decision.created", "north-clinic", "d-9", seq=8),
    ]
    leaves = laid(Opened(ORIGIN), rest)
    size, sent = len(leaves), signed_head(leaves, len(leaves), T0 + 1000, OLD)

    def of(made: Case | str, trusted: Case = ENTRY, **more: Any) -> Case:
        text = made if isinstance(made, str) else json.dumps(made)
        return {"entry": trusted, "receipt": text, **more}

    def own(body: str, salt: bytes | None = SALT) -> Case:
        held = {"route": DECIDE, "body": b64(body.encode())}
        return held if salt is None else {**held, "salt": b64url(salt)}

    def pending(leaf: Leaf, **changed: Any) -> str:
        assert isinstance(leaf, Event)
        held = {
            "format": "mendari.log-receipt/1",
            "status": "pending",
            "origin": ORIGIN,
            "subject": leaf.subject,
            "event_hash": leaf.event_hash,
            "answer": {"salt": b64url(SALT)},
            "url": f"/api/log/receipts/{leaf.subject}",
        }
        return json.dumps({**held, **changed})

    first = document(leaves, 1, sent, size)
    was = "a decision's receipt under PHI mode off"
    for index, mode in enumerate(ANSWERS, 1):
        made = document(leaves, index, sent, size)
        name = f"a decision's receipt under PHI mode {mode}"
        cases.gives(name, of(made), proved(leaves[index], index, size))
    shown = proved(leaves[1], 1, size)
    bare = document(leaves, 1, sent, size, payload=False)
    cases.gives("a receipt with no event", of(bare), shown)
    with_answer = "a receipt, the answer and its salt"
    cases.gives(with_answer, of(first, answer=own(off)), shown)
    salted = document(leaves, 1, sent, size, salt=SALT)
    cases.gives("the salt from the receipt", of(salted, answer=own(off, None)), shown)
    kept = "a receipt and the pending one kept"
    cases.gives(kept, of(first, pending=pending(leaves[1])), shown)
    cases.gives(
        "the salt from the pending receipt",
        of(first, pending=pending(leaves[1]), answer=own(off, None)),
        shown,
    )
    earlier = signed_head(leaves, 3, T0 + 500, OLD)
    cases.gives(
        "a receipt in an earlier head", of(document(leaves, 1, earlier, 3)), proved(leaves[1], 1, 3)
    )
    cases.gives(
        "the receipt of an action.receipt event",
        of(document(leaves, 4, sent, size)),
        proved(leaves[4], 4, size),
    )

    published = {"agent": "acme/triage", "version": "1.0.0", "digest": RECORD}
    subject = "acme/triage@1.0.0"
    hub_rest: list[Event | KeyMade] = [
        event("registry", "namespace.created", "acme", "namespace:acme", '{"by":"p-1"}', seq=1),
        event(
            "registry",
            "agent.published",
            "acme",
            subject,
            canonical({**published, "org": None}),
            seq=2,
        ),
        event(
            "registry",
            "agent.published",
            "acme",
            "acme/triage@1.0.1",
            canonical({**published, "version": "1.0.1", "org": "claimant"}),
            seq=3,
        ),
    ]
    hub = laid(Opened(HUB), hub_rest)

    def hub_receipt(held: Sequence[Leaf], index: int) -> Case:
        at = signed_head(held, len(held), T0 + 1000, OLD, origin=HUB, recalls=NO_RECALLS)
        return of(document(held, index, at, len(held), HUB), REGISTRY)

    claimed = "agent.published with a claiming organization's org"
    for index, name in enumerate(
        ("a registry's receipt", "agent.published with an org of null", claimed), 1
    ):
        cases.gives(name, hub_receipt(hub, index), proved(hub[index], index, 4))

    # What each change breaks.
    cases.refuses("a pending receipt (two codes)", was, of(pending(leaves[1])), "pending")
    cases.refuses("a member not named", was, of({**first, "more": 1}), "malformed")
    cases.refuses("another format", was, of({**first, "format": "x"}), "malformed")
    cases.refuses("no head", was, of({k: v for k, v in first.items() if k != "head"}), "malformed")
    cases.refuses("a status that is not pending", was, of({**first, "status": "x"}), "malformed")
    cases.refuses("an index written 1.0", was, of({**first, "index": 1.0}), "malformed")
    long = json.dumps(first)
    cases.refuses("a receipt of 33 KiB", was, of(long + " " * (33 * 1024 - len(long))), "too_large")
    other = "other.example/mendari/log"
    elsewhere = signed_head(leaves, size, T0 + 1000, OLD, origin=other)
    cases.refuses("a head from another origin", was, of({**first, "head": elsewhere}), "origin")
    cases.refuses("the receipt names another origin", was, of({**first, "origin": other}), "origin")
    by_other = signed_head(leaves, size, T0 + 1000, OTHER)
    cases.refuses(
        "a head by another key", was, of({**first, "head": by_other}), "missing_signature"
    )
    cases.refuses("an index past the head", was, of({**first, "index": size}), "inclusion")
    cases.refuses("the bridge's receipt", was, of(document(leaves, 0, sent, size)), "leaf")
    cases.refuses("a key leaf's receipt", was, of(document(leaves, 7, sent, size)), "leaf")
    engine_leaf = laid(Opened(HUB), [*hub_rest, rest[0]])
    cases.refuses(
        "an engine's leaf against a registry's entry",
        "a registry's receipt",
        hub_receipt(engine_leaf, 4),
        "leaf",
    )

    # The record changed and the answer's commitment kept, before the leaf was integrated.
    leaf = leaves[1]
    assert isinstance(leaf, Event)
    altered = {**json.loads(leaf.payload), "record_sha256": COMMITTED}
    rewritten = laid(Opened(ORIGIN), [replace(leaf, payload=canonical(altered)), *rest[1:]])
    at = signed_head(rewritten, size, T0 + 1000, OLD)
    changed_event = of(document(rewritten, 1, at, size), pending=pending(leaves[1]))
    cases.refuses("another event than the pending one's", kept, changed_event, "event_hash")
    another = of(first, pending=pending(leaves[1], subject=DECISION))
    cases.refuses("another subject than the pending one's", kept, another, "event_hash")
    malformed = of(first, pending=pending(leaves[1], event_hash="0"))
    cases.refuses("a pending receipt in another form", kept, malformed, "malformed")
    for name, member in (
        ("whose status is another", {"status": "x"}),
        ("whose origin is a number", {"origin": 1}),
        ("whose url is a number", {"url": 1}),
    ):
        malformed = of(first, pending=pending(leaves[1], **member))
        cases.refuses(f"a pending receipt {name}", kept, malformed, "malformed")
    cases.refuses("a receipt that is no object", was, of("[]"), "malformed")
    swapped_payload = {**first, "event": {"payload": canonical(altered)}}
    cases.refuses("a payload changed", was, of(swapped_payload), "event_hash")

    def relabelled(held: Sequence[Leaf], index: int, org: str) -> list[Leaf]:
        one = held[index]
        assert isinstance(one, Event)
        return [*held[:index], replace(one, org=org), *held[index + 1 :]]

    labelled = relabelled(leaves, 1, "north-clinic")
    at = signed_head(labelled, size, T0 + 1000, OLD)
    cases.refuses(
        "a payload's org that is not the leaf's",
        was,
        of(document(labelled, 1, at, size)),
        "event_hash",
    )
    cases.refuses(
        "a registry's leaf labelled with the claiming organization",
        claimed,
        hub_receipt(relabelled(hub, 3, "claimant"), 3),
        "event_hash",
    )
    cases.refuses(
        "the answer of another decision's id",
        with_answer,
        of(document(leaves, 6, sent, size), answer=own(off)),
        "answer",
    )
    cases.refuses(
        "an answer changed",
        with_answer,
        of(first, answer=own(off.replace("automated", "review"))),
        "answer",
    )
    cases.refuses("an answer with no event", with_answer, of(bare, answer=own(off)), "answer")
    cases.refuses("an answer with no salt", with_answer, of(first, answer=own(off, None)), "answer")
    cases.refuses(
        "an answer against an event of another kind",
        with_answer,
        of(document(leaves, 5, sent, size), answer=own(off)),
        "answer",
    )
    # What a member holds is for the steps after the first.
    cases.refuses("an origin in no origin's form", was, of({**first, "origin": "a b"}), "origin")
    unread = {**first, "event": {"payload": "{"}}
    cases.refuses("a payload that is no JSON, not the leaf's", was, of(unread), "event_hash")

    def committed(payload: str) -> Case:
        """The receipt of an event that did commit to this payload."""
        held = laid(Opened(ORIGIN), [replace(leaf, payload=payload), *rest[1:]])
        return of(document(held, 1, signed_head(held, size, T0 + 1000, OLD), size))

    for name, payload in (
        ("a payload that is no JSON, the leaf's", "{"),
        ("a payload that is no object", "[]"),
        ("a payload whose org is a number", '{"org":1}'),
        ("a payload with a member twice", '{"org":"default","org":"default"}'),
    ):
        cases.refuses(name, was, committed(payload), "malformed")
    whole = json.dumps(first)
    for name, sent_text in (
        (
            "a receipt with a member twice",
            whole.replace('"index": 1', '"index": 99999, "index": 1'),
        ),
        ("a lone surrogate in a member", json.dumps({**first, "origin": "\ud800"})),
        ("a receipt after a byte order mark", "\ufeff" + whole),
    ):
        cases.refuses(name, was, of(sent_text), "malformed")
    twice = pending(leaves[1]).replace('"status"', '"status": "pending", "status"')
    cases.refuses(
        "a pending receipt kept, a member twice", kept, of(first, pending=twice), "malformed"
    )

    # Two codes: each step of section 10.2 and the one after it.
    bridge, changed_answer = document(leaves, 0, sent, size), own(off.replace("automated", "x"))
    not_json = {**own(off), "body": b64(b"{")}
    for name, from_, given, error in (
        ("33 KiB of no JSON", was, of("{" * 33 * 1024), "too_large"),
        ("another format, pending", was, of(pending(leaves[1], format="x")), "malformed"),
        (
            "a head by another key, the receipt of another origin",
            was,
            of({**first, "head": by_other, "origin": other}),
            "missing_signature",
        ),
        (
            "the receipt of another origin, an index past the head",
            was,
            of({**first, "origin": other, "index": size}),
            "origin",
        ),
        ("the bridge, past the head", was, of({**bridge, "index": size}), "inclusion"),
        ("the bridge, a pending receipt in no form", kept, of(bridge, pending="{"), "leaf"),
        (
            "a pending receipt in no form, a payload changed",
            kept,
            of(swapped_payload, pending="{"),
            "malformed",
        ),
        (
            "a payload changed, and the answer",
            with_answer,
            of(swapped_payload, answer=changed_answer),
            "event_hash",
        ),
        ("no event, an answer that is no JSON", with_answer, of(bare, answer=not_json), "answer"),
        (
            "no salt, an answer that is no JSON",
            with_answer,
            of(first, answer={k: v for k, v in not_json.items() if k != "salt"}),
            "malformed",
        ),
        (
            "an answer changed, and no proof",
            with_answer,
            of({**first, "proof": []}, answer=changed_answer),
            "answer",
        ),
    ):
        cases.refuses(f"{name} (two codes)", from_, given, error)
    of_another = {**first, "proof": document(leaves, 2, sent, size)["proof"]}
    cases.refuses("a proof of another index", was, of(of_another), "inclusion")
    many = {**first, "proof": [b64(bytes(32))] * 64}
    cases.refuses("a proof of 64 hashes", was, of(many), "too_large")
    return cases


# -- client.json ----------------------------------------------------------------------------------

TREE = Tree([leaf_hash(u64(i)) for i in range(2048)])


def forked(at: int) -> Tree:
    """A tree that is `TREE` up to leaf `at` and another from it."""
    return Tree([*TREE.hashes[:at], *(leaf_hash(b"fork" + u64(i)) for i in range(at, 2048))])


def proof_between(tree: Tree, one: int, other: int) -> list[str]:
    first, second = sorted((one, other))
    return [] if first == second else [b64(held) for held in tree.consistency(first, second)]


def after(
    kept: tuple[int, int] | None,
    uncovered: Sequence[tuple[int, int]] = (),
    taken: Sequence[int] = (),
    fork: bool = False,
    code: str | None = None,
    at: int | None = None,
) -> Case:
    """A client's state after a step, and the code the step gave."""
    shown: Case = {
        "K": None if kept is None else {"size": kept[0], "time": kept[1]},
        "I": list(taken),
        "U": [list(held) for held in uncovered],
        "fork": fork,
    }
    if code is not None:
        shown["code"] = code
    return shown if at is None else {**shown, "at": at}


class Story:
    """The steps of a client's case, each with the state, or the code, the specification says
    it leaves."""

    def __init__(self) -> None:
        self.steps: list[Case] = []
        self.states: list[Case] = []

    def engine(
        self,
        size: int,
        time: int,
        state: Case,
        *,
        clock: int | None = None,
        kept: int | None = None,
        tree: Tree = TREE,
        by: Key = OLD,
        keys: str | None = None,
        newest: bool = True,
        proof: list[str] | None = None,
    ) -> Story:
        step = self._step("engine", size, time, clock, kept, tree, by, proof)
        step["newest"] = newest
        if keys is not None:
            step["log_keys"] = keys
        return self._told(step, state)

    def export(
        self,
        size: int,
        time: int,
        state: Case,
        *,
        clock: int | None = None,
        kept: int | None = None,
        tree: Tree = TREE,
        by: Key = OLD,
        keys: str | None = None,
        proof: list[str] | None = None,
    ) -> Story:
        step = self._step("export", size, time, clock, kept, tree, by, proof)
        step["log_keys"] = log_keys(ENTRY) if keys is None else keys
        return self._told(step, state)

    def _step(
        self,
        source: str,
        size: int,
        time: int,
        clock: int | None,
        kept: int | None,
        tree: Tree,
        by: Key,
        proof: list[str] | None,
    ) -> Case:
        """A head of `tree`, with the proof that tree gives between it and the size kept, or the
        one given."""
        if proof is None:
            proof = [] if kept is None else proof_between(tree, kept, size)
        return {
            "source": source,
            "note": note(head_text(ORIGIN, size, tree.root(size), time), ORIGIN, by),
            "clock": time if clock is None else clock,
            "proof": proof,
        }

    def _told(self, step: Case, state: Case) -> Story:
        self.steps.append(step)
        self.states.append(state)
        return self

    def given(self, trusted: Case) -> Case:
        return {"entry": trusted, "steps": self.steps}


class Gives(Protocol):
    def __call__(
        self, name: str, story: Story, from_: str | None = None, trusted: Case = ENTRY
    ) -> None: ...


def introductions_compared(gives: Gives, first: Callable[[], Story], from_: str) -> None:
    """What of two lists of introductions is compared (§10.3): the texts signed, past the client's
    trust entry. Nobody needs a key for the changes that must leave a client as it was."""
    t, m = T0, MINUTE
    one = [(100, t)]
    to_new = introduction(ORIGIN, 150, NEW, t, OLD, NEW)
    further = introduction(ORIGIN, 300, OTHER, t + m, NEW, OTHER)
    with_new = log_keys(ENTRY, to_new)
    text = to_new.partition("\n\n")[0] + "\n"
    lined = to_new + line("anyone", b"0000", b"1")
    turned = note(text, ORIGIN, NEW, OLD)
    assert sorted(turned) == sorted(to_new) and turned != to_new
    for name, altered in (
        ("a line by another key added", lined),
        ("its two lines in the other order", turned),
    ):
        for where, held, served in (("served", to_new, altered), ("held", altered, to_new)):
            story = Story().engine(100, t, after((100, t), one, [150]), keys=log_keys(ENTRY, held))
            taken = after((100, t), one, [150])
            story.engine(100, t, taken, kept=100, keys=log_keys(ENTRY, served), clock=t + m)
            both = log_keys(ENTRY, served, further)
            covered = after((100, t), [], [150, 300])
            story.export(100, t, covered, kept=100, keys=both, clock=t + m)
            gives(f"one introduction, {name} to the one {where}", story)
    again = log_keys(ENTRY, introduction(ORIGIN, 150, NEW, t + 1, OLD, NEW))
    disagreeing = after((100, t), one, [150], fork=True, code="fork")
    gives(
        "one introduction signed at two times: two texts",
        Story()
        .engine(100, t, after((100, t), one, [150]), keys=with_new)
        .engine(100, t, disagreeing, kept=100, keys=again),
        from_,
    )

    # A client whose trust entry is later than the root: the part of the list before its entry
    # was signed by keys it does not trust, and whoever alters the list can cut it anywhere.
    later = entry(ORIGIN, OTHER, start=300)
    onward = introduction(ORIGIN, 400, FOURTH, t, OTHER, FOURTH)
    whole = log_keys(ENTRY, to_new, further, onward)
    head, waiting = (350, t), [(350, t)]

    def holding() -> Story:
        return Story().engine(350, t, after(head, waiting, [400]), by=OTHER, keys=whole)

    for name, cut in (
        ("its first introduction cut", log_keys(entry(ORIGIN, NEW, start=150), further, onward)),
        (
            "its first introduction cut, the root from 7",
            log_keys(entry(ORIGIN, NEW, start=7), further, onward),
        ),
        ("cut to the client's own entry", log_keys(later, onward)),
    ):
        story = holding()
        story.engine(350, t, after(head, waiting, [400]), kept=350, by=OTHER, keys=cut)
        story.export(350, t, after(head, [], [400]), kept=350, by=OTHER, keys=whole)
        gives(f"a later entry, and the list served with {name}", story, trusted=later)
    rogue = introduction(ORIGIN, 360, THIEF, t, OTHER, THIEF)
    gives(
        "a later entry, and two introductions past it",
        holding().engine(
            350,
            t,
            after(head, waiting, [400], fork=True, code="fork"),
            kept=350,
            by=OTHER,
            keys=log_keys(ENTRY, to_new, further, rogue),
        ),
        "a trust entry later than the export's root",
        trusted=later,
    )

    ahead = after((100, t), one, [150], code="time")
    gives(
        "introductions taken with a head that is refused",
        first()
        .engine(200, t + HOUR, ahead, kept=100, by=NEW, keys=with_new, clock=t + m)
        .engine(
            200,
            t + 2 * m,
            after((200, t + 2 * m), [*one, (200, t + 2 * m)], [150]),
            kept=100,
            by=NEW,
        ),
        from_,
    )
    rogue_list = log_keys(ENTRY, introduction(ORIGIN, 120, THIEF, t, OLD, THIEF))
    gives(
        "a list that does not agree, with a head by another key (two codes)",
        Story()
        .engine(100, t, after((100, t), one, [150]), keys=with_new)
        .export(200, t + m, disagreeing, kept=100, by=OTHER, keys=rogue_list),
        from_,
    )


def byte_moved(proof: Sequence[bytes]) -> list[bytes]:
    """The proof with the second hash's first byte at the end of the first: where the two are
    hashed side by side, what they make is the same."""
    return [proof[0] + proof[1][:1], proof[1][1:], *proof[2:]]


def proofs_that_fail(
    gives: Gives, first: Callable[[], Story], split: Tree, larger: str, behind: str
) -> None:
    """A proof is the server's and not signed: one that fails refuses the head and is evidence of
    nothing, the same head passes with the right one, and it puts no report off (§10.3)."""
    t, m = T0, MINUTE
    one, two = [(100, t)], [(100, t), (200, t + 2 * m)]
    good = proof_between(TREE, 100, 200)
    damaged = [b64(flipped(TREE.consistency(100, 200)[0])), *good[1:]]
    moved = [b64(held) for held in byte_moved(TREE.consistency(100, 200))]
    many = [b64(bytes(32))] * 64
    for name, proof, code in (
        ("one bit of a proof", damaged, "consistency"),
        ("no proof", [], "consistency"),
        ("a proof cut", good[:-1], "consistency"),
        ("a byte of a proof moved from a hash to the one before", moved, "consistency"),
        ("a proof of 64 hashes", many, "too_large"),
    ):
        gives(
            f"{name}, then the right one",
            first()
            .engine(200, t + m, after((100, t), one, code=code), proof=proof)
            .engine(200, t + m, after((200, t + m), two), kept=100, clock=t + 2 * m),
            larger,
        )
        # An export that would cover the head kept, at the last moment it is due and after it.
        late = t + HOUR
        overdue = after((100, t), one, code="stale_export", at=100)
        gives(
            f"{name} at an export check, then the right one",
            first()
            .export(200, t + m, after((100, t), one, code=code), proof=proof, clock=late)
            .export(200, t + m, overdue, proof=proof, clock=late + 1)
            .export(200, t + m, after((100, t)), kept=100, clock=late + 2),
            behind,
        )
    gives(
        "the export behind, its own tree giving the proof",
        first().export(60, t + m, after((100, t), one, code="consistency"), kept=100, tree=split),
        behind,
    )
    late = t + HOUR + 1
    gives(
        "the export shown to fork, and a head kept for more than an hour (two codes)",
        first().export(
            200,
            t + m,
            after((100, t), one, fork=True, code="fork"),
            kept=100,
            tree=split,
            clock=late,
        ),
        behind,
    )
    gives(
        "a fork from a kept size that is a power of two, which no proof shows",
        Story()
        .engine(64, t, after((64, t), [(64, t)]))
        .engine(200, t + m, after((64, t), [(64, t)], code="consistency"), kept=64, tree=split),
        larger,
    )
    gives(
        "a head ahead of the clock, and another root of the kept size (two codes)",
        first().engine(
            100, t + HOUR, after((100, t), one, code="time"), kept=100, tree=split, clock=t + m
        ),
        larger,
    )
    gives(
        "a head by another key, ahead of the clock (two codes)",
        first().engine(
            200,
            t + HOUR,
            after((100, t), one, code="missing_signature"),
            kept=100,
            by=OTHER,
            clock=t + m,
        ),
        larger,
    )


def client_cases() -> Cases:
    cases = Cases("client")
    t, m = T0, MINUTE

    def gives(name: str, story: Story, from_: str | None = None, trusted: Case = ENTRY) -> None:
        cases.gives(name, story.given(trusted), {"after": story.states})
        if from_ is not None:
            held = cases.held.pop()
            cases.held.append({"name": name, "from": from_, **held})

    def first() -> Story:
        return Story().engine(100, t, after((100, t), [(100, t)]))

    one = ((100, t), [(100, t)])
    two = [(100, t), (200, t + m)]
    larger = "none kept, then larger and consistent"
    gives(larger, first().engine(200, t + m, after((200, t + m), two), kept=100))
    equal = "equal sizes, the later time kept"
    gives(
        equal,
        first()
        .engine(100, t + m, after((100, t + m), one[1]), kept=100)
        .engine(100, t + 1, after((100, t + m), one[1]), kept=100, clock=t + 2 * m),
    )
    same = "a larger head of the kept one's time"
    gives(same, first().engine(200, t, after((200, t), [(100, t), (200, t)]), kept=100))
    receipt = "a smaller head of a receipt, consistent and not the server's newest"
    gives(receipt, first().engine(60, t - m, after(*one), kept=100, newest=False, clock=t + m))

    to_new = introduction(ORIGIN, 150, NEW, t, OLD, NEW)
    with_new = log_keys(ENTRY, to_new)
    rotated = "across a rotation, the introduction taken from the export"
    gives(
        rotated,
        first()
        .export(100, t, after((100, t), [], [150]), kept=100, keys=with_new, clock=t + m)
        .engine(
            200, t + 2 * m, after((200, t + 2 * m), [(200, t + 2 * m)], [150]), kept=100, by=NEW
        ),
    )
    further = introduction(ORIGIN, 300, OTHER, t + m, NEW, OTHER)
    with_both = log_keys(ENTRY, to_new, further)
    agreeing = "the engine's introductions, agreeing with the export's either way"
    gives(
        agreeing,
        first()
        .engine(200, t + m, after((200, t + m), two, [150]), kept=100, by=NEW, keys=with_new)
        .export(
            200,
            t + m,
            after((200, t + m), [], [150, 300]),
            kept=200,
            by=NEW,
            keys=with_both,
            clock=t + 2 * m,
        )
        .export(
            200,
            t + m,
            after((200, t + m), [], [150, 300]),
            kept=200,
            by=NEW,
            keys=with_new,
            clock=t + 3 * m,
        ),
    )
    waiting = [(200, t + m)]
    gives(
        "a trust entry later than the export's root",
        Story()
        .engine(200, t + m, after((200, t + m), waiting), by=NEW)
        .export(200, t + m, after((200, t + m), [], [300]), kept=200, by=NEW, keys=with_both)
        .engine(
            300,
            t + 2 * m,
            after((300, t + 2 * m), [(300, t + 2 * m)], [300]),
            kept=200,
            by=OTHER,
        ),
        trusted=entry(ORIGIN, NEW, start=150),
    )
    introductions_compared(gives, first, rotated)
    gives(
        "an exported head by a key only the export introduces",
        first().export(200, t + m, after((100, t), [], [150]), kept=100, by=NEW, keys=with_new),
    )
    behind = "the export behind the kept head, consistent"
    gives(
        behind,
        first()
        .engine(200, t + m, after((200, t + m), two), kept=100)
        .export(150, t + 1, after((200, t + m), [(200, t + m)]), kept=200, clock=t + 2 * m),
    )
    gives(
        "the export ahead and consistent",
        first().export(200, t + m, after((100, t)), kept=100),
    )

    # Thirty hours: a head every ten minutes, three leaves more each time, and an hourly check of
    # an export a minute behind.
    honest, sizes = Story(), list[tuple[int, int]]()
    covered = 0
    for n in range(180):
        size, time = 10 + 3 * n, t + n * 10 * m
        kept = sizes[-1][0] if sizes else None
        sizes.append((size, time))
        waiting = [held for held in sizes if held[0] > covered]
        honest.engine(size, time, after((size, time), waiting), kept=kept)
        if n % 6 == 5:  # thirty seconds later: the export holds the head of ten minutes before
            before = sizes[-2]
            covered = before[0]
            honest.export(
                *before, after((size, time), [(size, time)]), kept=size, clock=time + 30_000
            )
    gives("an honest export a minute behind, for thirty hours", honest)

    # A head carried ahead by a clock that jumped.
    jumped = t + HOUR
    ahead = jumped - 600_000
    waits = "a head too far ahead, accepted once the clock is within the bound"
    cases_after = after((200, jumped), [(100, t), (200, ahead)])
    gives(
        waits,
        first()
        .engine(200, jumped, after(*one, code="time"), kept=100, clock=ahead - 1)
        .engine(200, jumped, cases_after, kept=100, clock=ahead),
    )

    back = first().engine(60, t - m, after(*one, code="rolled_back"), kept=100, clock=t + m)
    back.engine(60, t - m, after(*one), kept=100, clock=t + 2 * m)
    back.engine(200, t + 3 * m, after((200, t + 3 * m), [(100, t), (200, t + 3 * m)]), kept=100)
    again = after((200, t + 3 * m), [(100, t), (200, t + 3 * m)], code="rolled_back")
    back.engine(60, t - m, again, kept=200, clock=t + 4 * m)
    gives("a smaller newest head, reported once for each size kept", back, receipt)

    split = forked(50)
    broken = after(*one, fork=True, code="fork")
    gives(
        "an equal size and another root",
        first().engine(100, t + m, broken, kept=100, tree=split),
        equal,
    )
    gives(
        "a larger head, not consistent",
        first().engine(200, t + m, broken, kept=100, tree=split),
        larger,
    )
    of_kept = proof_between(TREE, 60, 100)
    gives(
        "a smaller head, shown to fork by the kept head's tree (two codes)",
        first().engine(60, t - m, broken, tree=split, clock=t + m, proof=of_kept),
        receipt,
    )
    unshown = after(*one, code="consistency")
    gives(
        "a smaller head whose own tree gives the proof (two codes)",
        first().engine(60, t - m, unshown, kept=100, tree=split, clock=t + m),
        receipt,
    )
    early = after(*one, code="time")
    gives("a larger head of an earlier time", first().engine(200, t - 1, early, kept=100), larger)
    gives(
        "a larger head, not consistent and earlier (two codes)",
        first().engine(200, t - 1, broken, kept=100, tree=split),
        larger,
    )
    gives(
        "a head 600,001 ms ahead of the clock",
        first().engine(200, t + m, early, kept=100, clock=t + m - 600_001),
        larger,
    )
    gives(
        "a larger head by another key",
        first().engine(200, t + m, after(*one, code="missing_signature"), kept=100, by=OTHER),
        larger,
    )
    gives(
        "the export ahead, not consistent",
        first().export(200, t + m, broken, kept=100, tree=split),
        "the export ahead and consistent",
    )
    gives(
        "an exported head 600,001 ms ahead of the clock",
        first().export(200, t + HOUR, early, kept=100, clock=t + HOUR - 600_001),
        "the export ahead and consistent",
    )
    gives(
        "the export behind, shown to fork",
        first().export(60, t + m, broken, tree=split, proof=of_kept),
        behind,
    )
    proofs_that_fail(gives, first, split, larger, behind)
    late = t + HOUR
    stale = after((100, t), [(100, t)], code="stale_export", at=100)
    gives(
        "the export behind a head kept for more than an hour",
        first()
        .export(60, t - m, after(*one), kept=100, clock=late)
        .export(60, t - m, stale, kept=100, clock=late + 1),
        behind,
    )

    # Kept on a fork past the exported size: a head every ten minutes that extends the client's
    # own, and an export that stays where the fork starts.
    trapped = Story().engine(100, t, after((100, t), [(100, t)]))
    trapped.export(100, t, after((100, t)), kept=100)
    fork_tree, waiting, last = forked(100), list[tuple[int, int]](), 100
    for n in range(1, 9):
        size, time = 100 + 5 * n, t + n * 10 * m
        waiting.append((size, time))
        trapped.engine(size, time, after((size, time), waiting), kept=last, tree=fork_tree)
        last = size
        if n == 7:  # the first of them an hour old, not more
            state = after((size, time), waiting)
            trapped.export(100, t, state, kept=size, tree=fork_tree, clock=time)
    state = after((last, t + 80 * m), waiting, code="stale_export", at=105)
    trapped.export(100, t, state, kept=last, tree=fork_tree, clock=t + 80 * m)
    gives("a client kept on a fork past the exported size", trapped, behind)

    # A key replaced at 1,000, and an introduction the retired key signed for a thief.
    replaced = log_keys(ENTRY, introduction(ORIGIN, 1000, NEW, t, OLD, NEW))
    rogue = log_keys(ENTRY, introduction(ORIGIN, 901, THIEF, t, OLD, THIEF))
    stolen = forked(900)

    def holding() -> Story:
        story = Story().engine(900, t, after((900, t), [(900, t)]))
        return story.export(900, t, after((900, t), [], [1000]), kept=900, keys=replaced)

    lists = after((900, t), [], [1000], fork=True, code="fork")
    gives(
        "a retired key's introduction, served by the engine",
        holding().engine(1100, t + m, lists, kept=900, tree=stolen, by=THIEF, keys=rogue),
        rotated,
    )
    unsigned = after((900, t), [], [1000], code="missing_signature")
    gives(
        "the head of a key the retired one introduced",
        holding().engine(1100, t + m, unsigned, kept=900, tree=stolen, by=THIEF),
        rotated,
    )
    gives(
        "a head past an accepted introduction by the key it replaced",
        holding().engine(1100, t + m, unsigned, kept=900, by=OLD),
        rotated,
    )
    served = Story().engine(100, t, after((100, t), [(100, t)], [150]), keys=with_new)
    other_list = log_keys(ENTRY, introduction(ORIGIN, 160, OTHER, t, OLD, OTHER))
    disagreeing = after((100, t), [(100, t)], [150], fork=True, code="fork")
    served.export(100, t, disagreeing, kept=100, keys=other_list, clock=t + m)
    gives("the engine's list not a prefix of the export's", served, agreeing)
    wrong_root = after(*one, code="keys")
    gives(
        "keys of another root",
        first().export(100, t, wrong_root, kept=100, keys=log_keys(entry(ORIGIN, OTHER))),
        rotated,
    )
    refused = first().engine(100, t + m, broken, kept=100, tree=split)
    refused.engine(200, t + 2 * m, broken, kept=100).export(200, t + 2 * m, broken, kept=100)
    gives("everything after a fork", refused, larger)
    return cases


# -- stream.json ----------------------------------------------------------------------------------


def stream_cases() -> Cases:
    cases = Cases("stream")
    rest: list[Event | KeyMade] = []
    for n in range(1, 401):  # three of four are the organization's
        org = "default" if n % 4 else "north-clinic"
        subject, time = f"d-{n}", stamp(T0 + n * 1000)
        rest.append(event("engine", "decision.created", org, subject, seq=n, time=time))
    leaves = laid(Opened(ORIGIN), rest)
    indices = [n for n in range(1, 401) if n % 4]

    def of(
        held: Sequence[Leaf],
        chosen: Sequence[int],
        size: int,
        org: str = "default",
        asked: int | None = None,
        trusted: Case = ENTRY,
    ) -> Case:
        registry = trusted["kind"] == "registry"
        origin, recalls = trusted["origin"], NO_RECALLS if registry else None
        tree, served = tree_of(held), []
        for index in chosen:
            leaf = held[index]
            assert isinstance(leaf, Event)
            proof = [b64(p) for p in tree.inclusion(index, size)]
            one = {"index": index, "leaf": b64(leaf.entry()), "payload": leaf.payload}
            served.append({**one, "proof": proof})
        sent = signed_head(held, size, T0 + HOUR, OLD, origin=origin, recalls=recalls)
        return {"entry": trusted, "org": org, "note": sent, "asked": asked, "leaves": served}

    cases.gives("a stream of one leaf", of(leaves, [1], 2), {"leaves": 1})
    cases.gives(
        "300 leaves, the first 150 in one head", of(leaves, indices[:150], 201), {"leaves": 150}
    )
    rest_of = of(leaves, indices[150:], 401, asked=indices[150])
    cases.gives("300 leaves, the last 150 in a later head", rest_of, {"leaves": 150})
    few = [1, 2, 3, 5, 6]
    was = "five leaves from the start"
    good = of(leaves, few, 9)
    cases.gives(was, good, {"leaves": 5})
    middle = "a stream asked for from its middle"
    cases.gives(middle, of(leaves, [3, 5, 6], 9, asked=3), {"leaves": 3})

    published = {"agent": "acme/triage", "digest": RECORD}
    hub_rest: list[Event | KeyMade] = [
        event("registry", "namespace.created", "acme", "namespace:acme", '{"by":"p-1"}', seq=1),
        event(
            "registry",
            "agent.published",
            "acme",
            "acme/triage@1.0.0",
            canonical({**published, "version": "1.0.0", "org": None}),
            seq=2,
        ),
        event("registry", "namespace.created", "other", "namespace:other", '{"by":"p-2"}', seq=3),
        event(
            "registry",
            "agent.published",
            "acme",
            "acme/triage@1.0.1",
            canonical({**published, "version": "1.0.1", "org": "claimant"}),
            seq=4,
        ),
    ]
    hub = laid(Opened(HUB), hub_rest)
    namespace = "a registry namespace's stream, whatever its payloads' org"
    cases.gives(namespace, of(hub, [1, 2, 4], 5, "acme", trusted=REGISTRY), {"leaves": 3})

    cases.refuses("a leaf left out", was, of(leaves, [1, 2, 5, 6], 9), "org_walk", 5)
    cases.refuses("the first leaf left out", was, of(leaves, few[1:], 9), "org_walk", 2)
    cases.refuses(
        "the first leaf asked for left out", middle, of(leaves, [5, 6], 9, asked=3), "org_walk", 5
    )
    added = of(leaves, [1, 2, 3, 4, 5, 6], 9)
    cases.refuses("another organization's leaf added", was, added, "org_walk", 4)

    def relabelled(held: Sequence[Leaf], index: int, org: str) -> list[Leaf]:
        """The leaf given another stream at integration, and every link made to match."""
        chosen = [one for one in held[1:] if isinstance(one, Event)]
        chosen[index - 1] = replace(chosen[index - 1], org=org)
        first = held[0]
        assert isinstance(first, Opened)
        return laid(first, chosen)

    def committed(held: Sequence[Leaf], payload: str) -> list[Leaf]:
        """The log whose third event did commit to this payload."""
        chosen = [one for one in held[1:9] if isinstance(one, Event)]
        chosen[2] = replace(chosen[2], payload=payload)
        return laid(Opened(ORIGIN), chosen)

    labelled = of(relabelled(leaves[:9], 4, "default"), [1, 2, 3, 4, 5, 6], 9)
    cases.refuses("a leaf relabelled at integration", was, labelled, "org_walk", 4)
    leaf = leaves[3]
    assert isinstance(leaf, Event)
    mislabelled = [*leaves[:3], replace(leaf, org="north-clinic"), *leaves[4:]]
    cases.refuses(
        "a leaf labelled with another organization, its payload the one asked for",
        was,
        of(mislabelled, few, 9),
        "org_walk",
        3,
    )

    def linked(*org_prev: int) -> list[Leaf]:
        """Five leaves of the organization, each naming the predecessor given."""
        made: list[Leaf] = [Opened(ORIGIN)]
        chained = ZERO
        for n, before in enumerate(org_prev, 1):
            one = event("engine", "decision.created", "default", f"d-{n}", seq=n)
            one = replace(one, org_prev=before, prev_hash=chained, nonce=drawn(n, 16)).hashed()
            made.append(one)
            chained = one.event_hash
        return made

    in_order = "five leaves of one organization, asked for from the third"
    cases.gives(in_order, of(linked(0, 1, 2, 3, 4), [3, 4, 5], 6, asked=3), {"leaves": 3})
    for name, org_prev, chosen, asked, where in (
        ("a leaf before the one asked for, after it", (0, 1, 5, 3, 4), [5, 3], 5, 3),
        ("a leaf that names itself, served again", (0, 1, 3, 3, 4), [3, 3, 3], 3, 3),
        ("two leaves that name each other, served twice", (0, 1, 4, 3, 4), [3, 4, 3, 4], 3, 3),
        ("a later leaf named by an earlier one", (5, 1, 2, 3, 0), [5, 1], None, 1),
        ("the one leaf asked for, naming a later one", (0, 1, 2, 3, 7), [5], 5, 5),
    ):
        given = of(linked(*org_prev), chosen, 6, asked=asked)
        cases.refuses(name, in_order, given, "org_walk", where)
    cases.refuses(
        "none served of what was asked for", middle, of(leaves, [], 9, asked=3), "org_walk"
    )
    cases.refuses(
        "a leaf before the first asked for",
        middle,
        of(leaves, [1, 2, 3], 9, asked=2),
        "org_walk",
        1,
    )
    twice = committed(leaves, '{"org":"default","org":"default"}')
    cases.refuses("a payload with a member twice", was, of(twice, few, 9), "malformed")
    altered = [dict(one) for one in good["leaves"]]
    altered[2]["payload"] = altered[1]["payload"]
    cases.refuses("a payload changed", was, {**good, "leaves": altered}, "event_hash", 3)
    moved = [dict(one) for one in good["leaves"]]
    moved[2]["proof"] = moved[1]["proof"]
    cases.refuses("a proof of another index", was, {**good, "leaves": moved}, "inclusion", 3)
    bridge = {**good["leaves"][0], "index": 0, "leaf": b64(leaves[0].entry())}
    bridge["proof"] = [b64(p) for p in tree_of(leaves).inclusion(0, 9)]
    with_bridge = {**good, "leaves": [bridge, *good["leaves"]]}
    cases.refuses("the bridge served as a leaf", was, with_bridge, "leaf", 0)

    # Two codes or two places: each step is run for every leaf before the next (section 10.5).
    by_other = signed_head(leaves, 9, T0 + HOUR, OTHER)
    unproved = {**with_bridge, "leaves": [*with_bridge["leaves"][:-1]]}
    unproved["leaves"].append({**good["leaves"][-1], "proof": []})
    wrong_hash = [dict(one) for one in with_bridge["leaves"][::-1]]
    wrong_hash[0]["payload"] = "{}"
    foreign = of(leaves, [4, 5, 6], 9)
    foreign["leaves"][2]["payload"] = "{}"
    for name, given, error, where in (
        ("a head by another key, no proof", {**unproved, "note": by_other}, "missing_signature", 9),
        ("the bridge, and a later leaf with no proof", unproved, "inclusion", 6),
        ("a payload changed, and the bridge after it", {**good, "leaves": wrong_hash}, "leaf", 0),
        ("another organization's leaf, and a later payload changed", foreign, "event_hash", 6),
        (
            "a leaf left out, and another organization's after it",
            of(leaves, [1, 2, 5, 8], 9),
            "org_walk",
            8,
        ),
        ("the first leaf left out, and a later one", of(leaves, [2, 5, 6], 9), "org_walk", 5),
    ):
        cases.refuses(f"{name} (two codes)", was, given, error, where)
    claimant = relabelled(hub, 4, "claimant")
    cases.refuses(
        "a registry's leaf labelled with the claiming organization",
        namespace,
        of(claimant, [4], 5, "claimant", trusted=REGISTRY),
        "org_walk",
        4,
    )
    return cases


# -- registry.json --------------------------------------------------------------------------------

ARCHIVE = b"the bytes of an archive"
RECALLED = (  # in the order of their bytes: - then . then / then the digits then @
    "a-b/x@1.0.0",
    "a/b-c@1.0.0",
    "a/b@1.0.0",
    "a/b@1.0.0-rc.1",
    "a/b@1.0.10",
    "a/b@1.0.9",
)
PULLED = "acme/triage@1.0.0"


def recalled_in(leaves: Sequence[Leaf], size: int) -> list[Case]:
    """The recalled versions of a tree of `size`, sorted as their lines' bytes (§10.6)."""
    found = [
        {"version": leaf.subject, "index": index, "event_hash": leaf.event_hash}
        for index, leaf in enumerate(leaves[:size])
        if isinstance(leaf, Event) and leaf.kind == "agent.yanked"
    ]
    return sorted(found, key=lambda one: f"{one['version']} {one['event_hash']}".encode())


def recalls_hash(listed: Sequence[Case]) -> bytes:
    lines = [framed(f"{one['version']} {one['event_hash']}") for one in listed]
    return h(framed("mendari.recalls/1") + len(lines).to_bytes(4, "big") + b"".join(lines))


def registry_cases() -> Cases:
    cases = Cases("registry")
    digest = h(b"the agent's digest").hex()

    def hub_event(kind: str, subject: str, **more: Any) -> Event:
        agent, _, version = subject.partition("@")
        held = {"agent": agent, "version": version, "org": None, "by": "p-1", **more}
        return event("registry", kind, agent.partition("/")[0], subject, canonical(held))

    names = {"digest": digest, "archive_sha256": h(ARCHIVE).hex()}
    rest: list[Event] = [
        hub_event("agent.published", PULLED, **names),
        hub_event("agent.accepted", PULLED, **names),
        hub_event("agent.published", "acme/triage@1.0.1", **names),
        *(hub_event("agent.yanked", version, severity="critical") for version in RECALLED[::-1]),
        *(hub_event("agent.published", f"acme/other@1.0.{n}", digest=RECORD) for n in range(4)),
        hub_event("agent.yanked", "acme/other@1.0.1", severity="low"),
    ]
    rest = [replace(one, seq=n, time=stamp(T0 + n * 1000)) for n, one in enumerate(rest, 1)]
    leaves = laid(Opened(HUB), rest)
    size, time = len(leaves) - 1, T0 + HOUR  # the last recall comes after this head
    assert [one["version"] for one in recalled_in(leaves, size)] == list(RECALLED)

    def head(
        at: int,
        when: int,
        held: Sequence[Leaf] = leaves,
        by: Key = OLD,
        said: Sequence[Case] | None = None,
    ) -> str:
        """A head that commits to the versions its leaves recall, or to those `said`."""
        recalls = recalls_hash(recalled_in(held, at) if said is None else said)
        return signed_head(held, at, when, by, origin=HUB, recalls=recalls)

    def listing(listed: Sequence[Case], **changed: Any) -> str:
        document = {"format": "mendari.registry-recalls/1", "origin": HUB, "size": size}
        return json.dumps({**document, "recalls": listed, **changed})

    def pull(
        at: int = size,
        when: int = time,
        kept: Case | None = None,
        proof: Sequence[str] = (),
        index: int = 1,
        **changed: Any,
    ) -> Case:
        sent = head(at, when)
        return {
            "entry": REGISTRY,
            "kept": kept,
            "version": PULLED,
            "note": sent,
            "proof": list(proof),
            "recalls": listing(recalled_in(leaves, at), size=at),
            "receipt": json.dumps(document(leaves, index, sent, at, HUB)),
            "archive": b64(ARCHIVE),
            "digest": digest,
            "clock": when + 1000,
            "max_age": 6 * HOUR,
            **changed,
        }

    tree = tree_of(leaves)

    def keeping(at: int, when: int, held: Sequence[Leaf] = leaves) -> Case:
        return {"note": head(at, when, held), "clock": when}

    def accepted(at: int, when: int) -> Case:
        return {"K": {"size": at, "time": when}}

    was = "a pull: a fresh head, the list in the order of its bytes"
    cases.gives(was, pull(), accepted(size, time))
    since = keeping(5, time - HOUR)
    extends = "a head that extends the kept one"
    proof = proof_between(tree, 5, size)
    cases.gives(extends, pull(kept=since, proof=proof), accepted(size, time))
    beat = pull(kept=keeping(size, time - HOUR))
    cases.gives("a heartbeat: the kept size, a later time", beat, accepted(size, time))
    grown = pull(
        at=size + 1,
        when=time + MINUTE,
        kept=keeping(size, time),
        proof=proof_between(tree, size, size + 1),
    )
    cases.gives("a list that grew by one recall", grown, accepted(size + 1, time + MINUTE))
    old = "a head six hours old less a millisecond"
    cases.gives(old, pull(clock=time + 6 * HOUR - 1), accepted(size, time))
    cases.gives("a head six hours old", pull(clock=time + 6 * HOUR), accepted(size, time))

    cases.refuses("a recalled version", was, pull(version="a/b@1.0.9"), "recalled")
    late = pull(clock=time + 6 * HOUR + 1)
    cases.refuses("a head six hours and a millisecond old", old, late, "stale")
    lower = pull(clock=time + 5 * MINUTE + 1, max_age=5 * MINUTE)
    cases.refuses("a head past a lower maximum age", old, lower, "stale")
    cases.refuses("a head 600,001 ms ahead", was, pull(clock=time - 600_001), "time")

    listed = recalled_in(leaves, size)

    def with_list(recalls: Sequence[Case], **changed: Any) -> Case:
        return pull(recalls=listing(recalls, **changed))

    other_event = [{**listed[0], "event_hash": RECORD}, *listed[1:]]
    cases.refuses("a list with another event", was, with_list(other_event), "recalls")
    cases.refuses("a list with a recall left out", was, with_list(listed[1:]), "recalls")
    cases.refuses("a list in another order", was, with_list(listed[::-1]), "recalls")
    cases.refuses("a list of another size", was, with_list(listed, size=size - 1), "recalls")
    cases.refuses("a list of another origin", was, with_list(listed, origin=ORIGIN), "recalls")
    reformed = with_list(listed, format="mendari.registry-recalls/2")
    cases.refuses("a list of another format", was, reformed, "malformed")
    cases.refuses("a list with a version twice", was, with_list([*listed, listed[0]]), "malformed")
    for name, version in (
        ("a name with an upper-case letter", "a/B@1.0.0"),
        ("a name with a letter that is not ASCII", "a/é@1.0.0"),
        ("a version not in the registry's form", "a/b@1.0"),
    ):
        changed = [{**listed[0], "version": version}, *listed[1:]]
        cases.refuses(name, was, with_list(changed), "malformed")

    split = laid(Opened(HUB), [*rest[:2], replace(rest[2], subject="acme/triage@6.6.6"), *rest[3:]])
    fork = pull(kept=keeping(5, time - HOUR, split), proof=proof)
    cases.refuses("a forked head", extends, fork, "fork")
    rolled = pull(kept=keeping(size + 1, time), proof=proof_between(tree, size, size + 1))
    cases.refuses("a rolled-back head", extends, rolled, "rolled_back")
    cases.refuses("no proof from the kept head", extends, pull(kept=since), "consistency")
    many = pull(kept=since, proof=[b64(bytes(32))] * 64)
    cases.refuses("a proof of 64 hashes from the kept head", extends, many, "too_large", size)

    # The kept head commits to a recall, and a later one of its size and root leaves it out, with
    # a list and a receipt that agree with it.
    withheld = head(size, time, said=listed[1:])
    hidden = pull(
        kept=keeping(size, time - HOUR),
        note=withheld,
        recalls=listing(listed[1:]),
        receipt=json.dumps(document(leaves, 1, withheld, size, HUB)),
    )
    beats = "a heartbeat: the kept size, a later time"
    cases.refuses("a heartbeat that leaves a recall out", beats, hidden, "fork")

    sent = head(size, time)
    bare = json.dumps(document(leaves, 1, sent, size, HUB, payload=False))
    cases.refuses("a receipt with no event", was, pull(receipt=bare), "malformed")
    earlier = json.dumps(document(leaves, 1, head(5, time), 5, HUB))
    cases.refuses("a receipt for another head", was, pull(receipt=earlier), "inclusion")
    cases.refuses("the published event of another version", was, pull(index=3), "artifact")
    cases.refuses("an event of another kind", was, pull(index=2), "artifact")
    # The payload is the version's, and the leaf's subject is another's.
    chosen = [replace(rest[0], subject="acme/other@9.9.9"), *rest[1:]]
    renamed = laid(Opened(HUB), chosen)
    at = head(size, time, renamed)
    of_renamed = json.dumps(document(renamed, 1, at, size, HUB))
    relisted = listing(recalled_in(renamed, size))
    cases.refuses(
        "the version's payload under another subject",
        was,
        pull(note=at, recalls=relisted, receipt=of_renamed),
        "artifact",
    )
    twice = listing(listed).replace('"size"', '"size": 1, "size"', 1)
    cases.refuses("a list with a member twice", was, pull(recalls=twice), "malformed")
    twice = json.dumps(document(leaves, 1, sent, size, HUB)).replace(
        '"index"', '"index": 9, "index"'
    )
    cases.refuses("a receipt with a member twice", was, pull(receipt=twice), "malformed")

    # Two codes: each step of section 10.6 and the one after it.
    by_other = head(size, time, by=OTHER)
    stale = time + 6 * HOUR + 1
    unlisted = {"recalls": "{"}
    bare_earlier = json.dumps(document(leaves, 1, head(5, time), 5, HUB, payload=False))
    unproved = json.dumps({**document(leaves, 1, sent, size, HUB), "proof": []})
    for name, from_, given, error in (
        (
            "a head by another key, too old",
            old,
            pull(note=by_other, clock=stale),
            "missing_signature",
        ),
        (
            "a head too old, forked",
            extends,
            pull(kept=keeping(5, time - HOUR, split), proof=proof, clock=stale),
            "stale",
        ),
        ("a forked head, a list in no form", extends, {**fork, **unlisted}, "fork"),
        ("a rolled-back head, a list in no form", extends, {**rolled, **unlisted}, "rolled_back"),
        (
            "a list in no form, of another size",
            was,
            with_list([*listed, listed[0]], size=size - 1),
            "malformed",
        ),
        (
            "a list that is not the head's, the version in it",
            was,
            with_list([*listed, {**listed[0], "version": PULLED}]),
            "recalls",
        ),
        (
            "a recalled version, a receipt in no form",
            was,
            pull(version="a/b@1.0.9", receipt="{"),
            "recalled",
        ),
        (
            "a receipt for another head, which another key signed",
            was,
            pull(receipt=json.dumps(document(leaves, 1, head(5, time, by=OTHER), 5, HUB))),
            "inclusion",
        ),
        ("a receipt for another head, with no event", was, pull(receipt=bare_earlier), "malformed"),
        (
            "a receipt with no proof, another archive",
            was,
            pull(receipt=unproved, archive=b64(b"")),
            "inclusion",
        ),
    ):
        cases.refuses(f"{name} (two codes)", from_, given, error)
    cases.refuses("another archive", was, pull(archive=b64(ARCHIVE + b"\0")), "artifact")
    cases.refuses("another digest", was, pull(digest=RECORD), "artifact")
    return cases


# -- logs/ ----------------------------------------------------------------------------------------

CHAINED = Opened(ORIGIN, 4183, stamp(T0 - 60_000), h(b"the chain before the log").hex())
ORGS = ("default", "north-clinic", "default", "south-clinic", "default", "north-clinic")
KINDS = ("decision.created", "output.held", "action.proposed", "decision.created")


def events(count: int, start: int = 1) -> list[Event]:
    """`count` events of three organizations and the deployment, seven seconds apart (every
    fifth at its predecessor's time), their `seq` with a gap where a transaction rolled back."""
    made = []
    for n in range(start, start + count):
        org = "" if n % 25 == 0 else ORGS[n % len(ORGS)]
        kind = "automation.held" if not org else KINDS[n % len(KINDS)]
        subject = f"hold:h-{n}" if not org else f"d-{n:06d}"
        time = stamp(T0 + (n - (n % 5 == 0)) * 7000)
        payload = payload_of("engine", kind, subject, org, n)
        made.append(Event("engine", 4183 + n + n // 37, time, org, subject, kind, payload))
    return made


def ms_of(leaf: Leaf) -> int:
    assert isinstance(leaf, Event)
    moment = datetime.datetime.fromisoformat(leaf.time)
    return calendar.timegm(moment.utctimetuple()) * 1000 + moment.microsecond // 1000


def newest(leaves: Sequence[Leaf]) -> int:
    """The time of the newest event leaf."""
    return max(ms_of(leaf) for leaf in leaves if isinstance(leaf, Event))


def log_head(leaves: Sequence[Leaf], size: int, *keys: Key, time: int | None = None) -> str:
    """A head of the first `size` leaves, signed a second and a half after the newest of them."""
    when = newest(leaves[:size]) + 1500 if time is None else time
    return signed_head(leaves, size, when, *(keys or (OLD,)))


class Logs:
    """The export directories, each with what checking it must give."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def valid(
        self,
        name: str,
        files: dict[str, bytes],
        leaves: int,
        heads: int,
        trusted: Case = ENTRY,
        streams: int = 3,
    ) -> None:
        counts = {"leaves": leaves, "heads": heads, "streams": streams}
        self._kept(name, files, {"entry": trusted, "valid": True, **counts})

    def refused(
        self,
        name: str,
        files: dict[str, bytes],
        error: str,
        at: int | None = None,
        trusted: Case = ENTRY,
    ) -> None:
        expect = {"entry": trusted, "error": error}
        self._kept(name, files, expect if at is None else {**expect, "at": at})

    def _kept(self, name: str, files: dict[str, bytes], expect: Case) -> None:
        for path, data in files.items():
            self.files[f"logs/{name}/{path}"] = data
        self.files[f"logs/{name}/expect.json"] = (json.dumps(expect, indent=1) + "\n").encode()


def logs() -> dict[str, bytes]:
    made = Logs()
    keys = log_keys(ENTRY)
    sizes = (20, 60, 100, 150, 200, 256, 271)

    long = laid(CHAINED, events(1000))
    twelve = (2, 40, 101, 180, 256, 257, 400, 512, 640, 800, 999, 1001)
    made.valid("honest", exported(long, keys, [log_head(long, n) for n in twelve]), 1001, 12)

    specs = events(270)
    base = laid(CHAINED, specs)
    heads = [log_head(base, size) for size in sizes]
    made.valid("honest-271", exported(base, keys, heads), 271, 7)

    small = laid(Opened(ORIGIN), events(30))
    opened = log_head(small, 1, time=T0)  # the first head of a new log: its bridge, and no event
    three = [opened, log_head(small, 9), log_head(small, 31)]
    made.valid("honest-bridge-empty", exported(small, keys, three), 31, 3)
    last = newest(small)
    beats = [log_head(small, 31, time=last + wait) for wait in (1500, HOUR, 2 * HOUR)]
    made.valid("honest-heartbeat", exported(small, keys, beats), 31, 3)
    backwards = [beats[0], beats[2], beats[1]]
    made.refused("head-earlier", exported(small, keys, backwards), "time", 31)
    # The signer's clock was behind the database's: its head's time is its newest leaf's.
    skewed = [log_head(small, 20), log_head(small, 31, time=last)]
    made.valid("honest-skew", exported(small, keys, skewed), 31, 2)
    # The database's clock jumped an hour ahead at leaf 15 and returned: every later event carries
    # the jumped time, no head was signed while the signer held, then one covers them all.
    ahead = stamp(T0 + 15 * 7000 + HOUR)
    carried = [*events(14), *(replace(one, time=ahead) for one in events(16, 15))]
    jumped = laid(Opened(ORIGIN), carried)
    held = [log_head(jumped, 10), log_head(jumped, 31, time=newest(jumped))]
    made.valid("honest-clock-jump", exported(jumped, keys, held), 31, 2)
    both = [log_head(small, 15, OLD, COMPANION), log_head(small, 31, OLD, COMPANION)]
    made.valid("honest-two-keys", exported(small, log_keys(BOTH), both), 31, 2, BOTH)
    stripped = [both[0], log_head(small, 31, OLD)]
    made.refused(
        "stripped", exported(small, log_keys(BOTH), stripped), "missing_signature", trusted=BOTH
    )

    rotations(made)
    tampered(made, specs, base, heads)
    fresh(made, specs)
    cut_to_the_head(made, base, heads)
    registered(made)
    in_order(made)
    return made.files


def rotations(made: Logs) -> None:
    """A key replaced at size 101: its key leaf at index 100."""
    note_of = introduction(ORIGIN, 101, NEW, T0 + 100 * 7000, OLD, NEW)
    keys = log_keys(ENTRY, note_of)
    before, later = events(99), events(39, 100)
    leaves = laid(CHAINED, [*before, KeyMade(note_of), *later])
    heads = [log_head(leaves, 50), log_head(leaves, 100)]
    heads += [log_head(leaves, size, NEW) for size in (101, 120, 140)]
    made.valid("honest-rotation", exported(leaves, keys, heads), 140, 5)
    pending = leaves[:100]
    made.valid("honest-rotation-pending", exported(pending, keys, heads[:2]), 100, 2)

    old_key = [*heads[:3], log_head(leaves, 120), heads[4]]
    made.refused("rotation-old-key", exported(leaves, keys, old_key), "missing_signature", 120)
    alone = log_keys(ENTRY, introduction(ORIGIN, 101, NEW, T0 + 100 * 7000, OLD))
    made.refused("rotation-not-cosigned", exported(leaves, alone, heads), "missing_signature")
    without = laid(CHAINED, events(139))
    again = [*heads[:2], *(log_head(without, size, NEW) for size in (101, 120, 140))]
    made.refused("rotation-no-leaf", exported(without, keys, again), "keys")
    # Two codes: the leaves, then a key leaf that is missing, then the heads' times.
    last = without[130]
    assert isinstance(last, Event) and last.org_prev
    astray = [*without[:130], replace(last, org_prev=0), *without[131:]]
    again = [*heads[:2], log_head(astray, 140, NEW)]
    made.refused("keys-after-leaves", exported(astray, keys, again), "org_walk", 130)
    early = log_head(without, 140, NEW, time=newest(without) - 1)
    made.refused("keys-before-times", exported(without, keys, [*heads[:2], early]), "keys", 100)
    rogue = KeyMade(introduction(ORIGIN, 131, THIEF, T0 + 130 * 7000, NEW, THIEF))
    with_rogue = laid(CHAINED, [*before, KeyMade(note_of), *later[:29], rogue, *later[29:]])
    again = [*heads[:4], log_head(with_rogue, 141, NEW)]
    made.refused("rotation-rogue-leaf", exported(with_rogue, keys, again), "keys", 130)
    covered = without[:120]
    again = [*heads[:2], log_head(covered, 120, NEW)]
    made.refused("rotation-pending-covered", exported(covered, keys, again), "keys")


def tampered(
    made: Logs, specs: Sequence[Event], base: Sequence[Leaf], heads: Sequence[str]
) -> None:
    """`honest-271` with one change, its earlier heads kept: the first of them that covers leaf
    90 is at 100."""
    keys = log_keys(ENTRY)
    files = exported(base, keys, heads)

    def remade(leaves: Sequence[Leaf]) -> dict[str, bytes]:
        return exported(leaves, keys, [*heads[:-1], log_head(leaves, len(leaves))])

    payload = payload_of("engine", specs[89].kind, specs[89].subject, specs[89].org, -1)
    rewritten = [*specs[:89], replace(specs[89], payload=payload), *specs[90:]]
    made.refused("rewrite", remade(laid(CHAINED, rewritten)), "fork", 100)
    leaf = base[90]
    assert isinstance(leaf, Event)
    altered = [*base[:90], replace(leaf, nonce=drawn(9999, 16)), *base[91:]]
    bundles = {
        path: data
        for path, data in exported(altered, keys, heads).items()
        if path.startswith("tile/entries/")
    }
    made.refused("rewrite-unsigned", {**files, **bundles}, "tiles", 90)

    cut = base[:171]
    later = newest(base) + HOUR
    shorter = [*heads, log_head(cut, 171, time=later)]
    made.refused("cut", exported(cut, keys, shorter), "rolled_back", 171)
    shorter = [*heads, log_head(cut, 171)]
    made.refused("cut-earlier", exported(cut, keys, shorter), "rolled_back", 171)
    other = laid(CHAINED, rewritten)
    two = [*heads, log_head(other, 271, time=later)]
    made.refused("fork", exported(base, keys, two), "fork", 271)
    moved = [*base[:90], base[91], base[90], *base[92:]]
    made.refused("reorder", remade(moved), "fork", 100)
    made.refused("drop", remade(laid(CHAINED, [*specs[:89], *specs[90:]])), "fork", 100)

    # A head's time before the last leaf it covers, and after the head before it.
    early = log_head(base, 150, time=newest(base[:149]) - 1)
    backdated = [*heads[:3], early, *heads[4:]]
    made.refused("backdate-head", exported(base, keys, backdated), "time", 150)
    wrong = [*heads[:-1], log_head(base, 271, OTHER)]
    made.refused("wrong-key", exported(base, keys, wrong), "missing_signature")
    made.refused("checkpoint-other", exported(base, keys, heads, heads[-2]), "malformed")


def fresh(made: Logs, specs: Sequence[Event]) -> None:
    """The first 100 leaves of `honest-271` with one change and one head over them: no earlier
    head shows the change, and the leaves themselves do."""
    keys = log_keys(ENTRY)
    specs = specs[:99]
    base = laid(CHAINED, specs)
    time = newest(base) + 1500

    def alone(leaves: Sequence[Leaf]) -> dict[str, bytes]:
        return exported(leaves, keys, [log_head(leaves, len(leaves), time=time)])

    def with_leaf(index: int, change: Callable[[Event], Event]) -> dict[str, bytes]:
        leaf = base[index]
        assert isinstance(leaf, Event)
        return alone([*base[:index], change(leaf), *base[index + 1 :]])

    made.refused("reorder-fresh", alone([*base[:90], base[91], base[90], *base[92:]]), "chain", 90)
    made.refused("drop-fresh", alone([*base[:90], *base[91:]]), "chain", 90)
    before = base[89]
    assert isinstance(before, Event)
    seq = before.seq - 1
    both = with_leaf(90, lambda one: replace(one, seq=seq, prev_hash=ZERO))
    made.refused("chain-before-order", both, "chain", 90)
    made.refused("seq-rewrite", with_leaf(90, lambda one: replace(one, seq=seq)), "order", 90)

    def retimed(text: str) -> dict[str, bytes]:
        changed = [*specs[:89], replace(specs[89], time=text), *specs[90:]]
        return alone(laid(CHAINED, changed))

    made.refused("backdate", retimed(stamp(ms_of(before) - 1)), "time", 90)
    made.refused("bad-time", retimed(specs[89].time.replace("+00:00", "Z")), "time", 90)

    last = base[99]
    assert isinstance(last, Event)
    skipped = base[last.org_prev]
    assert isinstance(skipped, Event) and skipped.org_prev
    past = skipped.org_prev
    made.refused("org-skip", with_leaf(99, lambda one: replace(one, org_prev=past)), "org_walk", 99)
    other = replace(CHAINED, head_hash=h(b"another chain").hex())
    made.refused("bridge-hash", alone([other, *base[1:]]), "chain", 1)
    other = replace(CHAINED, origin="other.example/mendari/log")
    made.refused("bridge-origin", alone([other, *base[1:]]), "bridge", 0)
    unread = Raw(CHAINED.entry()[:-1])
    made.refused("bridge-cut", alone([unread, *base[1:]]), "bridge", 0)
    made.refused("bridge-again", alone([*base[:90], CHAINED, *base[91:]]), "leaf", 90)


def cut_to_the_head(made: Logs, base: Sequence[Leaf], heads: Sequence[str]) -> None:
    """A signer that held at 200 of `honest-271` while its tree grew to 271 (§7.1): the export is
    cut to the head's size (§8.2), and one that is not is refused."""
    keys = log_keys(ENTRY)
    signed = heads[:5]
    held = exported(base[:200], keys, signed)
    before = exported(base[:150], keys, heads[:4])  # the export before it, its partials left there
    made.valid("honest-held", {**before, **held}, 200, 5)
    made.refused("tiles-past-head", exported(base, keys, signed), "tiles")


def registered(made: Logs) -> None:
    """A registry's log, whose heads commit to the versions recalled as well."""
    rest = []
    for n, (kind, stream, subject) in enumerate(
        (
            ("namespace.created", "acme", "namespace:acme"),
            ("agent.published", "acme", "acme/triage@1.0.0"),
            ("site.registered", "", "site:0011223344556677"),
            ("agent.published", "other", "other/agent@1.0.0"),
            ("agent.yanked", "acme", "acme/triage@1.0.0"),
            ("agent.published", "acme", "acme/triage@1.0.1"),
        ),
        1,
    ):
        payload = None if kind.startswith("agent.") else canonical({"by": "p-1"})
        time = stamp(T0 + n * 1000)
        rest.append(event("registry", kind, stream, subject, payload, seq=n, time=time))
    leaves = laid(Opened(HUB), rest)

    def head(size: int, time: int, listed: Sequence[Case] | None = None) -> str:
        recalls = recalls_hash(recalled_in(leaves, size) if listed is None else listed)
        return signed_head(leaves, size, time, OLD, origin=HUB, recalls=recalls)

    keys = log_keys(REGISTRY)
    first, later = head(4, T0 + 10_000), head(7, T0 + 20_000)
    beat = head(7, T0 + 20_000 + HOUR)
    honest = exported(leaves, keys, [first, later, beat])
    made.valid("honest-registry", honest, 7, 3, REGISTRY, streams=2)
    hidden = head(7, T0 + 20_000 + HOUR, [])
    forked_ = exported(leaves, keys, [first, later, hidden])
    made.refused("registry-recall-hidden", forked_, "fork", 7, REGISTRY)


def in_order(made: Logs) -> None:
    """A log of 31 leaves with two faults: the order of §10.4 gives the code, and the place."""
    keys = log_keys(ENTRY)
    specs = events(30)
    leaves = laid(Opened(ORIGIN), specs)
    heads = [log_head(leaves, 9), log_head(leaves, 31)]
    whole = exported(leaves, keys, heads)
    time = newest(leaves) + 1500

    def lines(*texts: str) -> bytes:
        return "".join(text + "\n" for text in texts).encode()

    def as_line(sent: str) -> str:
        return json.dumps({"note": sent})

    def changed(index: int, **fields: Any) -> list[Leaf]:
        one = leaves[index]
        assert isinstance(one, Event)
        return [*leaves[:index], replace(one, **fields), *leaves[index + 1 :]]

    def alone(held: Sequence[Leaf]) -> dict[str, bytes]:
        return exported(held, keys, [log_head(held, 31, time=time)])

    # Steps 1 and 2.
    other_root = log_keys(entry(ORIGIN, OTHER)).encode()
    unread = {**whole, "log-keys.json": other_root, "heads.jsonl": b"[]\n"}
    made.refused("keys-before-heads", unread, "keys")
    by_other = log_head(leaves, 9, OTHER)
    unread = {**whole, "heads.jsonl": lines(as_line(by_other), '{"note": 1}')}
    made.refused("heads-parsed-first", unread, "malformed")
    twice = as_line(heads[1]).replace('{"note"', '{"note": "", "note"')
    unread = {**whole, "heads.jsonl": lines(as_line(heads[0]), twice)}
    made.refused("heads-member-twice", unread, "malformed")
    smaller = log_head(leaves, 20, OTHER, time=time)
    files = exported(leaves[:20], keys, [*heads, smaller])
    made.refused("cut-wrong-key", files, "missing_signature", 20)
    altered = laid(Opened(ORIGIN), [*specs[:4], replace(specs[4], subject="d-x"), *specs[5:]])
    files = exported(leaves, keys, [*heads, log_head(altered, 31, time=time - 1)])
    made.refused("fork-earlier", files, "fork", 31)
    back = [heads[1], heads[0]]
    made.refused(
        "heads-before-checkpoint", exported(leaves, keys, back, heads[1]), "rolled_back", 9
    )
    files = exported(leaves, keys, heads, heads[0])
    del files["tile/0/000.p/31"]
    made.refused("checkpoint-before-tiles", files, "malformed")

    files = {path: data for path, data in whole.items() if path != "log-keys.json"}
    made.refused("keys-missing", files, "malformed")

    # Steps 3 to 5.
    files = {path: data for path, data in whole.items() if path != "tile/entries/000.p/31"}
    made.refused("bundle-missing", files, "tiles", 0)
    tile = whole["tile/0/000.p/31"]
    files = {**whole, "tile/0/000.p/31": flipped(tile)}
    made.refused("tile-changed", files, "tiles")
    long = laid(CHAINED, events(270))
    remade = laid(
        CHAINED, [*events(89), replace(events(1, 90)[0], subject="d-x"), *events(180, 91)]
    )
    files = exported(remade, keys, [log_head(long, 100), log_head(remade, 271)])
    files["tile/1/000.p/1"] = flipped(files["tile/1/000.p/1"])
    made.refused("tiles-before-fork", files, "tiles")
    bundle = "tile/entries/000.p/31"
    files = exported(altered, keys, [heads[0], log_head(altered, 31)])
    longer = {**files, "tile/0/000.p/31": files["tile/0/000.p/31"] + bytes(32)}
    made.refused("tile-longer", longer, "tiles")
    made.refused("fork-before-entries", {**files, bundle: files[bundle] + b"\0"}, "fork", 9)
    unchained = changed(5, prev_hash=ZERO)
    files = alone(unchained)
    swapped_one = [*unchained[:20], *changed(20, nonce=bytes(16))[20:]]
    files[bundle] = exported(swapped_one, keys, heads)[bundle]
    made.refused("entries-before-leaves", files, "tiles", 20)
    files = exported(long, keys, [log_head(long, 271)])
    last = "tile/entries/001.p/15"
    made.refused("bundle-longer", {**files, last: files[last] + b"\0"}, "tiles", 256)

    # Step 6: a leaf's checks in their order, and the leaves in theirs.
    unopened = leaves[1:]
    files = exported(unopened, keys, [log_head(unopened, 30, time=time)])
    made.refused("no-bridge", files, "bridge", 0)
    before = leaves[19]
    assert isinstance(before, Event)
    seq, earlier = before.seq, stamp(ms_of(before) - 1)
    made.refused("order-before-time", alone(changed(20, seq=seq, time="x")), "order", 20)
    made.refused("time-before-walk", alone(changed(20, time=earlier, org_prev=20)), "time", 20)
    two = [*changed(10, org_prev=10)[:20], *changed(20, prev_hash=ZERO)[20:]]
    made.refused("leaves-in-order", alone(two), "org_walk", 10)
    astray = changed(20, org_prev=20)
    files = exported(astray, keys, [log_head(leaves, 9, time=T0 - 1), log_head(astray, 31)])
    made.refused("leaves-before-times", files, "org_walk", 20)


# -- writing and checking -------------------------------------------------------------------------


def vectors() -> dict[str, bytes]:
    """Every file, by its path in `tests/vectors/log/`."""
    files = [
        canonical_cases(),
        time_cases(),
        leaf_cases(),
        *tree_files(),
        note_cases(),
        keys_cases(),
        answer_cases(),
        receipt_cases(),
        client_cases(),
        stream_cases(),
        registry_cases(),
    ]
    return {**{f"{cases.file}.json": cases.text() for cases in files}, **logs()}


def main() -> int:
    parser = argparse.ArgumentParser(description="The log's test vectors (docs/spec/log.md).")
    parser.add_argument("--check", action="store_true", help="compare, do not write")
    check = parser.parse_args().check
    made = vectors()
    found = {
        path.relative_to(OUT).as_posix(): path
        for path in OUT.rglob("*")
        if path.is_file() and path.relative_to(OUT).as_posix() not in MADE_APART
    }
    stray = sorted(set(found) - set(made))
    if check:
        differs = [
            name
            for name, data in made.items()
            if name not in found or found[name].read_bytes() != data
        ]
        for name in sorted([*differs, *stray]):
            print(f"tests/vectors/log/{name} is not what scripts/log_vectors.py makes")
        return 1 if differs or stray else 0
    for name in stray:
        found[name].unlink()
    for name, data in made.items():
        path = OUT / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    print(f"wrote {len(made)} files, {sum(map(len, made.values())):,} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
