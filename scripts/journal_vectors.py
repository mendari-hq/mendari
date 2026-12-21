# SPDX-License-Identifier: Apache-2.0
"""The recovery journal's test vectors (`tests/vectors/recovery-journal/`), from the draft
`notes/plans/e6-recovery-journal-format.md`.

    uv run python scripts/journal_vectors.py           # write them
    uv run python scripts/journal_vectors.py --check   # fail if a committed file is not this

What a case must give is written here from the draft: each refusal's code and place by hand,
beside the change that breaks it. This never imports the verifier
(`src/mendari/core/recovery/journal.py`), so a mistake in one is not made twice. The keys and
ids come from fixed seeds, every byte is the same each time, and everything is synthetic.
"""

from __future__ import annotations

import argparse
import base64
import copy
import functools
import hashlib
import hmac
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # tests.support: framing, and the deterministic ML-DSA-65 signer

from tests.support.log_writer import b64, canonical, framed, h  # noqa: E402
from tests.support.mldsa65 import Signer  # noqa: E402

OUT = ROOT / "tests" / "vectors" / "recovery-journal"
MADE_APART = {"README.md"}
FORMAT = "mendari.recovery-journal-vectors/1"
EMERGENCY, ORDINARY = LANES = ("emergency", "ordinary")
Case = dict[str, Any]
Entry = dict[str, Any]
Given = dict[str, str | None]


def made_id(name: str) -> str:
    return h(b"mendari.recovery-journal-vectors/1 id " + name.encode()).hex()[:32]


def digest(label: str, value: Any) -> str:
    data = value if isinstance(value, bytes) else canonical(value).encode()
    return h(framed(label) + framed(data)).hex()


def tag(key: bytes, epoch: int, label: str, *fields: bytes) -> str:
    message = framed(label) + b"".join(framed(part) for part in fields)
    return f"hmac-sha256:{epoch}:{hmac.new(key, message, hashlib.sha256).hexdigest()}"


TAG_KEY = h(b"mendari.recovery-journal-vectors/1 tag key")


def target(name: str, epoch: int = 1) -> str:
    fields = (made_id("deployment"), "engine", "decision", name)
    return tag(TAG_KEY, epoch, "mendari.recovery-subject/1", *(part.encode() for part in fields))


# -- keys -----------------------------------------------------------------------------------------


@functools.cache
def signer(name: str, algorithm: str) -> tuple[bytes, Callable[[bytes, bytes], bytes]]:
    seed = h(f"mendari.recovery-journal-vectors/1 key {algorithm} {name}".encode())
    if algorithm == "ed25519":
        key = Ed25519PrivateKey.from_private_bytes(seed)
        return key.public_key().public_bytes_raw(), lambda data, _: key.sign(data)
    made = Signer(seed)
    return made.public, functools.cache(made.sign)


@dataclass(frozen=True)
class Keys:
    """A trust entry's keys, each by the name its seed is made from."""

    ed25519: str
    mldsa65: str | None = None

    @property
    def named(self) -> list[tuple[str, str]]:
        held = [("ed25519", self.ed25519)]
        return held if self.mldsa65 is None else [*held, ("mldsa65", self.mldsa65)]

    def public(self) -> list[dict[str, str]]:
        return [
            {"algorithm": algorithm, "public": b64(signer(name, algorithm)[0])}
            for algorithm, name in self.named
        ]

    def sign(self, statement: Any, context: str | None = None) -> list[dict[str, str]]:
        data = canonical(statement).encode()
        said = (statement["format"] if context is None else context).encode()
        return [
            {"algorithm": algorithm, "signature": b64(signer(name, algorithm)[1](data, said))}
            for algorithm, name in self.named
        ]


FIRST = Keys("first")
HYBRID = Keys("first", "companion")
ROTATED = Keys("second", "second companion")


# -- entries --------------------------------------------------------------------------------------


def intent(name: str, *targets: str, restriction: str = "erase", store: str = "engine") -> Entry:
    """An intent, its operation and, unless others are given, its one target made from `name`."""
    payload: dict[str, Any] = {
        "store": store,
        "restriction": restriction,
        "targets": sorted(targets or [target(name)]),
    }
    if restriction == "erase":
        payload |= {"at": 1_800_000_000, "facts": facts(name)}
    return {"type": "intent", "operation": made_id(name), "payload": payload}


def facts(name: str) -> str:
    """An erasure's reason, as only the tag key's holder can read it."""
    fields = (made_id(name), "reason", "request")
    return tag(TAG_KEY, 1, "mendari.recovery-facts/1", *(part.encode() for part in fields))


def committed(said: Entry, witness: str | None = None, seq: int | None = 7) -> Entry:
    witness = witness or "event:" + h(b"event " + said["operation"].encode()).hex()
    payload = {"intent": digest("mendari.recovery-intent/1", said), "witness": witness}
    placed = {"seq": seq} if seq is not None and witness.startswith("event:") else {}
    return {"type": "committed", "operation": said["operation"], "payload": {**payload, **placed}}


def aborted(said: Entry) -> Entry:
    payload = {"intent": digest("mendari.recovery-intent/1", said)}
    return {"type": "aborted", "operation": said["operation"], "payload": payload}


def start_entry(name: str = "start", **changes: Any) -> Entry:
    payload = {
        "anchor": "7:" + h(b"anchor").hex(),
        "carried": 1,
        "horizon": 1_790_000_000,
        "journal": made_id("journal"),
        "previous": h(b"previous").hex(),
        "tags": tag(TAG_KEY, 1, "mendari.recovery-tag-key/1", made_id("deployment").encode()),
        **changes,
    }
    return {"type": "start", "operation": made_id(name), "payload": payload}


def acknowledged(**changes: Any) -> Entry:
    payload = {
        "state": "erasures_unknown",
        "listed": h(b"listed").hex(),
        "by": target("synthetic-operator"),
        **changes,
    }
    return {"type": "acknowledged", "operation": made_id("acknowledged"), "payload": payload}


def seal(lane: str, recovery: str = "recovery") -> Entry:
    payload = {"recovery": made_id(recovery)}
    return {"type": "seal", "operation": made_id(f"seal {lane}"), "payload": payload}


# -- a generation ---------------------------------------------------------------------------------


@dataclass
class Lane:
    start: str
    head: str
    first: int = 0
    lines: list[str] = field(default_factory=list)
    ends: list[tuple[int, str]] = field(default_factory=list)  # where each batch ended

    @property
    def text(self) -> str:
        return "".join(line + "\n" for line in self.lines)


class Journal:
    """A writer of one generation. It writes what it is told, right or wrong: `changes` replace
    members of a statement before it is signed."""

    def __init__(
        self,
        root: Keys = FIRST,
        *,
        deployment: str = "deployment",
        stores: Sequence[str] = ("engine", "registry"),
        generation: int = 1,
    ):
        self.named: dict[str, Any] = {
            "deployment": made_id(deployment),
            "stores": {store: made_id(f"{deployment} {store}") for store in stores},
            "generation": generation,
        }
        self.root = root
        self.entry = {"epoch": 1, "keys": root.public()}
        self.keys, self.epoch, self.fence = root, 1, 1
        self.introductions: list[Any] = []
        self.lanes = {}
        for lane in LANES:
            start = digest("mendari.recovery-lane-start/1", {**self.named, "lane": lane})
            self.lanes[lane] = Lane(start, start)

    def batch(
        self,
        lane: str,
        /,
        *entries: Entry,
        keys: Keys | None = None,
        signatures: Callable[[Any], Any] | None = None,
        **changes: Any,
    ) -> Journal:
        held = self.lanes[lane]
        statement = {
            "format": "mendari.recovery-journal/1",
            **self.named,
            "fence": self.fence,
            "lane": lane,
            "first": held.first,
            "count": len(entries),
            "predecessor": held.head,
            "key_epoch": self.epoch,
            "entries": list(entries),
            **changes,
        }
        signed = (signatures or (keys or self.keys).sign)(statement)
        held.lines.append(canonical({"statement": statement, "signatures": signed}))
        held.head = digest("mendari.recovery-batch/1", statement)
        held.first += len(entries)
        held.ends.append((held.first, held.head))
        return self

    def introduce(
        self,
        new: Keys,
        *,
        by: Keys | None = None,
        accepted: Keys | None = None,
        at: dict[str, Any] | None = None,
        **changes: Any,
    ) -> Journal:
        place = {
            lane: {"first": held.first, "predecessor": held.head, **(at or {}).get(lane, {})}
            for lane, held in self.lanes.items()
        }
        statement = {
            "format": "mendari.recovery-key/1",
            "deployment": self.named["deployment"],
            "generation": self.named["generation"],
            "epoch": self.epoch + 1,
            "after": digest("mendari.recovery-trust/1", self.entry),
            "keys": new.public(),
            "at": place,
            **changes,
        }
        self.introductions.append(
            {
                "statement": statement,
                "signatures": (by or self.keys).sign(statement),
                "accepted": (accepted or new).sign(statement),
            }
        )
        self.keys, self.epoch = new, statement["epoch"]  # what follows says the same epoch
        self.entry = {"epoch": self.epoch, "keys": new.public()}
        return self

    def seal(self) -> Journal:
        """Both lanes' seals, under the fence the recovery took."""
        self.fence += 1
        for lane in LANES:
            self.batch(lane, seal(lane))
        return self

    def cut(
        self,
        *,
        keys: Keys | None = None,
        signatures: Callable[[Any], Any] | None = None,
        lanes: dict[str, Any] | None = None,
        **changes: Any,
    ) -> str:
        said = {
            lane: {
                "batches": len(held.lines),
                "entries": held.first,
                "bytes": len(held.text),
                "head": held.head,
                "sha256": h(held.text.encode()).hex(),
                **(lanes or {}).get(lane, {}),
            }
            for lane, held in self.lanes.items()
        }
        statement = {
            "format": "mendari.recovery-cut/1",
            **self.named,
            "fence": self.fence,
            "recovery": made_id("recovery"),
            "key_epoch": self.epoch,
            "introductions": self.introductions,
            "lanes": said,
            **changes,
        }
        signed = (signatures or (keys or self.keys).sign)(statement)
        return canonical({"statement": statement, "signatures": signed})

    def trusted(self, marks: dict[str, Any] | None = None, **changes: Any) -> str:
        """What the custodian says: by default, that each lane stands where its first batch
        ended, under the fence of then."""
        at = {
            lane: dict(zip(("entries", "head"), held.ends[0], strict=True))
            for lane, held in self.lanes.items()
        }
        return canonical(
            {
                "format": "mendari.recovery-trusted/1",
                **self.named,
                "fence": 1,
                "root": {"epoch": 1, "keys": self.root.public()},
                "marks": {**at, **(marks or {})},
                **changes,
            }
        )

    def given(self, **members: str | None) -> Given:
        texts = {lane: held.text for lane, held in self.lanes.items()}
        return {"trusted": self.trusted(), "cut": self.cut(), **texts, **members}

    def holds(self, recovery: str = "recovery", **still_open: Sequence[str]) -> Any:
        """What a verifier says of it, the open operations named by hand."""
        lanes = {
            lane: {
                "entries": held.first,
                "batches": len(held.lines),
                "head": held.head,
                "open": [made_id(name) for name in still_open.get(lane, ())],
            }
            for lane, held in self.lanes.items()
        }
        return {
            "generation": self.named["generation"],
            "recovery": made_id(recovery),
            "key_epoch": self.epoch,
            "lanes": lanes,
        }


# -- the cases ------------------------------------------------------------------------------------


class Cases:
    """One file's cases. A negative one names the valid case it changes, and holds only the
    members of its input that differ."""

    def __init__(self, file: str):
        self.file = file
        self.held: list[Case] = []
        self.valid: dict[str, Given] = {}

    def gives(self, name: str, given: Any, output: Any) -> None:
        self.valid[name] = given
        self.held.append({"name": name, "input": given, "output": output})

    def refuses(self, name: str, from_: str, given: Given, error: str, *place: str | int) -> None:
        """`place` is the lane and the index, or nothing."""
        before = self.valid[from_]
        changed = {member: text for member, text in given.items() if before[member] != text}
        case = {"name": name, "from": from_, "input": changed, "error": error}
        self.held.append({**case, **dict(zip(("lane", "at"), place, strict=False))})

    def text(self) -> bytes:
        top = json.dumps({"format": FORMAT, "file": self.file})
        cases = ",\n".join(json.dumps(case) for case in self.held)
        return f'{top[:-1]}, "cases": [\n{cases}\n]}}\n'.encode()


def digest_cases() -> Cases:
    cases = Cases("digests")
    named = Journal().named
    for lane in LANES:
        start = {**named, "lane": lane}
        found = digest("mendari.recovery-lane-start/1", start)
        cases.gives(f"the start of {lane}", {"lane_start": start}, found)
        cases.gives(
            f"the slot after the start of {lane}",
            {"slot": found},
            digest("mendari.recovery-slot/1", bytes.fromhex(found)),
        )
    for name, keys in (("one key", FIRST), ("two keys", HYBRID)):
        entry = {"epoch": 1, "keys": keys.public()}
        cases.gives(
            f"a trust entry of {name}", {"trust": entry}, digest("mendari.recovery-trust/1", entry)
        )
    said = intent("a")
    cases.gives("an intent", {"intent": said}, digest("mendari.recovery-intent/1", said))
    deployment = made_id("deployment")
    for name, label, fields in (
        (
            "a subject's tag",
            "mendari.recovery-subject/1",
            [deployment, "engine", "decision", "d-synthetic-1"],
        ),
        (
            "a proposal's tag",
            "mendari.recovery-proposal/1",
            [deployment, "org-a", "d-synthetic-1", "book_visit", '{"slot":3}'],
        ),
        (
            "the same letters in other fields",
            "mendari.recovery-proposal/1",
            [deployment, "org-a", "d-synthetic-1", "book_visi", 't{"slot":3}'],
        ),
        ("a field that is not ASCII", "mendari.recovery-subject/1", ["é", ""]),
    ):
        # `under`, not `key`: the secret scan would take a published test key for a real one.
        given = {"under": b64(TAG_KEY), "epoch": 2, "label": label, "fields": fields}
        made = tag(TAG_KEY, 2, label, *(part.encode() for part in fields))
        cases.gives(name, {"tag": given}, made)
    return cases


A, B, C, D = (intent(name) for name in ("a", "b", "c", "d"))
HOLD = intent("hold", restriction="hold")


def one_key() -> Journal:
    """Five entries and a seal in `ordinary`, one and a seal in `emergency`: `a` confirmed, `b`
    and the hold still open, and `c` confirmed by a retry as well."""
    journal = Journal()
    journal.batch(EMERGENCY, HOLD)
    journal.batch(ORDINARY, A, B).batch(ORDINARY, committed(A), C).batch(ORDINARY, committed(C))
    return journal


def two_keys() -> Journal:
    """Its companion key introduced after one batch of each lane, then both keys changed."""
    journal = Journal()
    journal.batch(EMERGENCY, HOLD).batch(ORDINARY, A, B)
    journal.introduce(HYBRID).batch(ORDINARY, committed(A), C)
    journal.introduce(ROTATED).batch(ORDINARY, committed(C))
    return journal


def long_entry(size: int, name: str = "long") -> Entry:
    """An intent of `size` bytes: as many tags as fit, the first epochs long enough to fill it."""
    tags = [target(f"{name} {at}") for at in range((size - 320) // 81)]
    made, at = intent(name, *tags), 0
    while (short := size - len(canonical(made))) > 0:
        tags[at] = target(f"{name} {at}", 10 ** min(short, 15))
        made, at = intent(name, *tags), at + 1
    assert len(canonical(made)) == size
    return made


def spare_bits(text: str) -> str:
    """Base64 that ends in `==`, with a bit set that no byte takes: it decodes to the same."""
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    made = text[:-3] + letters[letters.index(text[-3]) + 1] + "=="
    assert text.endswith("==") and base64.b64decode(made) == base64.b64decode(text)
    return made


def replaced(text: str, old: str, new: str) -> str:
    assert text.count(old) >= 1, old
    return text.replace(old, new, 1)


ONE, TWO = "one key", "two introductions"


def cut_cases() -> Cases:
    cases = Cases("cuts")
    valid_cases(cases)
    lane_cases(cases)
    file_cases(cases)
    statement_cases(cases)
    entry_cases(cases)
    key_cases(cases)
    trusted_cases(cases)
    shape_cases(cases)
    return cases


def valid_cases(cases: Cases) -> None:
    one = one_key().seal()
    cases.gives(ONE, one.given(), one.holds(emergency=["hold"], ordinary=["b"]))
    two = two_keys().seal()
    cases.gives(TWO, two.given(), two.holds(emergency=["hold"], ordinary=["b"]))
    empty = Journal(HYBRID, stores=["registry"], generation=7).seal()
    starts = {lane: {"entries": 0, "head": held.start} for lane, held in empty.lanes.items()}
    cases.gives(
        "nothing but seals, the marks at each lane's start",
        empty.given(trusted=empty.trusted(marks=starts)),
        empty.holds(),
    )
    ended = {
        lane: dict(zip(("entries", "head"), held.ends[-1], strict=True))
        for lane, held in one.lanes.items()
    }
    cases.gives(
        "the marks at the seals",
        one.given(trusted=one.trusted(marks=ended, fence=2)),
        one.holds(emergency=["hold"], ordinary=["b"]),
    )
    again = one_key().batch(ORDINARY, A, committed(A), C, committed(C)).seal()
    cases.gives(
        "each entry sent again, and counted once",
        again.given(),
        again.holds(emergency=["hold"], ordinary=["b"]),
    )
    names = [f"n{at}" for at in range(256)]
    full = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, *map(intent, names)).seal()
    cases.gives(
        "a batch of 256 entries", full.given(), full.holds(emergency=["hold"], ordinary=names)
    )
    last = Journal(generation=2**53 - 1).seal()
    cases.gives("a generation of 2^53 - 1, the last number", last.given(), last.holds())
    rotated = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, A)
    for at in range(16):
        rotated.introduce(Keys(f"rotation {at}")).batch(ORDINARY, intent(f"r{at}"))
    cases.gives(
        "16 introductions",
        rotated.seal().given(),
        rotated.holds(emergency=["hold"], ordinary=["a", *(f"r{at}" for at in range(16))]),
    )
    long = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, long_entry(8192)).seal()
    cases.gives(
        "an entry of 8,192 bytes", long.given(), long.holds(emergency=["hold"], ordinary=["long"])
    )


def lane_cases(cases: Cases) -> None:
    """What the erasures' entries add (ADR-0042)."""
    began = Journal().batch(ORDINARY, start_entry(), A, committed(A))
    began.batch(ORDINARY, acknowledged(), B, aborted(B), C)
    began.batch(EMERGENCY, HOLD).seal()
    cases.gives(
        "a start, a carried erasure, an acknowledgement and an abort",
        began.given(),
        began.holds(emergency=["hold"], ordinary=["c"]),
    )
    state = Journal().batch(EMERGENCY, HOLD)
    state.batch(
        ORDINARY, start_entry(anchor="0:-", carried=0), A, committed(A, "state:" + "1" * 64)
    )
    cases.gives("an empty chain's start", state.seal().given(), state.holds(emergency=["hold"]))

    def refuses(name: str, error: str, at: int, *entries: Entry) -> None:
        journal = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, A, B, committed(A))
        journal.batch(ORDINARY, *entries).seal()
        cases.refuses(name, ONE, journal.given(), error, ORDINARY, at)

    refuses("a start after another entry", "start", 3, start_entry())
    refuses("an abort after its confirmation", "operation", 3, aborted(A))
    refuses("a confirmation after its abort", "operation", 4, aborted(B), committed(B))
    refuses("an abort of nothing", "intent", 3, aborted(C))
    refuses("an acknowledgement twice", "operation", 4, acknowledged(), acknowledged())
    refuses(
        "an acknowledgement of a state there is none of", "malformed", 3, acknowledged(state="ok")
    )
    refuses(
        "an acknowledgement that names a person", "malformed", 3, acknowledged(by="synthetic name")
    )
    refuses("an event with no place", "malformed", 3, committed(B, seq=None))
    refuses("an event at place 0", "malformed", 3, committed(B, seq=0))
    placed = committed(B, "state:" + "1" * 64)
    placed["payload"]["seq"] = 7
    refuses("a state with a place", "malformed", 3, placed)
    refuses("the same event at another place", "operation", 3, committed(A, seq=8))
    for member in ("at", "facts"):
        bare = copy.deepcopy(C)
        del bare["payload"][member]
        refuses(f"an erasure with no {member}", "malformed", 3, bare)
    told = intent("d", restriction="deny")
    told["payload"]["at"] = 1
    refuses("another restriction with an instant", "malformed", 3, told)
    clear = copy.deepcopy(C)
    clear["payload"]["facts"] = "request"
    refuses("an erasure's reason in clear", "malformed", 3, clear)

    def began_with(name: str, error: str, lane: str, entry: Entry) -> None:
        journal = Journal()
        for one in LANES:
            journal.batch(one, *([entry] if one == lane else [HOLD if one == EMERGENCY else A]))
        cases.refuses(name, ONE, journal.seal().given(), error, lane, 0)

    began_with("a start in the other lane", "start", EMERGENCY, start_entry())
    began_with("a start with no anchor's hash", "malformed", ORDINARY, start_entry(anchor="7:-"))
    began_with("a start of no journal", "malformed", ORDINARY, start_entry(journal=""))
    began_with(
        "a start that says why in free text", "malformed", ORDINARY, start_entry(why="synthetic")
    )


def file_cases(cases: Cases) -> None:
    """The files changed after they were signed."""
    one = one_key().seal()
    lines = [line + "\n" for line in one.lanes[ORDINARY].lines]

    def ordinary(name: str, text: str | None, error: str, *place: str | int) -> None:
        cases.refuses(name, ONE, one.given(ordinary=text), error, *place)

    text = "".join(lines)
    ordinary("an instant changed", replaced(text, '"at":18', '"at":17'), "signature", ORDINARY, 0)
    changed = [lines[0], replaced(lines[1], target("c"), target("z")), *lines[2:]]
    ordinary("a target changed", "".join(changed), "signature", ORDINARY, 2)
    swapped = json.loads(lines[0])
    swapped["statement"]["entries"].reverse()
    ordinary(
        "two entries of a batch swapped",
        canonical(swapped) + "\n" + "".join(lines[1:]),
        "signature",
        ORDINARY,
        0,
    )
    moved = [lines[0], lines[2], lines[1], lines[3]]
    ordinary("two batches swapped", "".join(moved), "order", ORDINARY, 2)
    ordinary("a batch left out", "".join([lines[0], *lines[2:]]), "order", ORDINARY, 2)
    ordinary("the first batch left out", "".join(lines[1:]), "order", ORDINARY, 0)
    ordinary("a batch twice", "".join([*lines[:2], *lines[1:]]), "order", ORDINARY, 4)
    ordinary("the seal left out", "".join(lines[:-1]), "unsealed", ORDINARY, 5)
    ordinary("the last two batches left out", "".join(lines[:-2]), "unsealed", ORDINARY, 4)
    ordinary("an empty file", "", "unsealed", ORDINARY, 0)
    ordinary("the last line's end left out", text[:-1], "truncated", ORDINARY, 5)
    ordinary("cut inside a batch", text[:-200], "truncated", ORDINARY, 5)
    ordinary("a lane that is not given", None, "lane")
    ordinary("the other lane's file", one.lanes[EMERGENCY].text, "lane", ORDINARY, 0)
    ordinary("a byte after the seal", text + "\n", "sealed", ORDINARY, 6)
    ordinary("the seal twice", text + lines[-1], "sealed", ORDINARY, 6)
    ordinary("an empty line", text.replace("\n", "\n\n", 1), "malformed", ORDINARY, 2)
    after = one_key().seal().batch(ORDINARY, D)
    cases.refuses("a batch signed after the seal", ONE, after.given(), "sealed", ORDINARY, 6)


def statement_cases(cases: Cases) -> None:
    """Batches and cuts signed by the right keys, that say what they must not."""

    def batch(name: str, error: str, at: int, **changes: Any) -> None:
        """The second batch of `ordinary`, changed and signed, and the rest chained to it."""
        journal = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, A, B)
        journal.batch(ORDINARY, committed(A), C, **changes).batch(ORDINARY, committed(C)).seal()
        cases.refuses(name, ONE, journal.given(), error, ORDINARY, at)

    one, other = one_key().seal(), Journal(deployment="other")
    batch("a batch of another deployment", "deployment", 2, deployment=other.named["deployment"])
    batch("a batch of another store scope", "deployment", 2, stores=other.named["stores"])
    fewer = {"engine": one.named["stores"]["engine"]}
    batch("a batch of fewer stores", "deployment", 2, stores=fewer)
    batch("a batch of another generation", "generation", 2, generation=2)
    batch("a batch of another lane", "lane", 2, lane=EMERGENCY)
    batch("an index passed over", "order", 2, first=3)
    batch("an index taken twice", "order", 2, first=1)
    batch("a count that is not the entries'", "order", 2, count=3)
    batch("another predecessor", "order", 2, predecessor=one.lanes[ORDINARY].start)
    batch("a batch of a later version", "version", 2, format="mendari.recovery-journal/2")
    batch("a batch that says it is a cut", "version", 2, format="mendari.recovery-cut/1")
    batch("a batch signed by a stranger", "signature", 2, keys=Keys("thief"))
    batch("a batch with no signature", "missing_signature", 2, signatures=lambda _: [])
    batch(
        "a batch with a signature its keys do not ask for",
        "signature",
        2,
        keys=Keys("first", "thief"),
    )
    batch("an epoch no one introduced", "key_epoch", 2, key_epoch=2)

    raised = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, A, B, fence=3)
    raised.batch(ORDINARY, committed(A), C, fence=2)
    cases.refuses("a fence that goes back", ONE, raised.seal().given(), "fence", ORDINARY, 2)
    flat = one_key().batch(EMERGENCY, seal(EMERGENCY))
    flat.batch(ORDINARY, seal(ORDINARY))
    cases.refuses("a seal under the old fence", ONE, flat.given(), "fence", EMERGENCY, 1)

    def cut(name: str, error: str, *place: str | int, **changes: Any) -> None:
        cases.refuses(name, ONE, one.given(cut=one.cut(**changes)), error, *place)

    cut("a cut of another deployment", "deployment", deployment=other.named["deployment"])
    cut("a cut of another store scope", "deployment", stores=other.named["stores"])
    cut("a cut of a later generation", "generation", generation=2)
    cut("a cut of a later version", "version", format="mendari.recovery-cut/2")
    cut("a cut signed by a stranger", "signature", keys=Keys("thief"))
    cut("a cut with no signature", "missing_signature", signatures=lambda _: [])
    cut("a cut under another epoch", "introduction", key_epoch=2)
    cut("a cut of another fence", "fence", EMERGENCY, 2, fence=3)
    cut("a cut of another recovery", "seal", EMERGENCY, 1, recovery=made_id("other recovery"))
    zero = "0" * 64
    for name, error, at, changed in (
        ("batches", "cut", 6, {"batches": 5}),
        ("entries, one more", "cut", 6, {"entries": 7}),
        ("entries, one fewer", "cut", 5, {"entries": 5}),
        ("head", "cut", 6, {"head": zero}),
        ("bytes", "checksum", 6, {"bytes": len(one.lanes[ORDINARY].text) + 1}),
        ("checksum", "checksum", 6, {"sha256": zero}),
    ):
        cut(f"a cut with another {name}", error, ORDINARY, at, lanes={ORDINARY: changed})
    at_limit = {ORDINARY: {"entries": 65_536}}  # allowed, and not what this lane has
    cut("a cut with a lane at its limit", "cut", ORDINARY, 6, lanes=at_limit)
    cut("a cut with a lane past its limit", "bound", lanes={ORDINARY: {"entries": 65_537}})
    tampered = replaced(one.cut(), '"fence":2', '"fence":3')
    cases.refuses("a cut changed", ONE, one.given(cut=tampered), "signature")


def entry_cases(cases: Cases) -> None:
    def ordinary(name: str, error: str, at: int, *entries: Entry) -> None:
        """One more batch of `ordinary` before the seals."""
        journal = one_key().batch(ORDINARY, *entries).seal()
        cases.refuses(name, ONE, journal.given(), error, ORDINARY, at)

    other = intent("b", target("z"))
    ordinary("an operation with another intent", "operation", 5, other)
    ordinary(
        "an operation with another restriction", "operation", 6, D, intent("b", restriction="deny")
    )
    ordinary("an operation of the other lane", "operation", 5, HOLD)
    other_witness = committed(A, "state:" + "1" * 64)
    ordinary("an operation with another witness", "operation", 5, other_witness)
    free_text = committed(A, "synthetic free text")
    ordinary("a witness in free text", "malformed", 5, free_text)
    ordinary("a witness of another kind", "malformed", 5, committed(A, "note:" + "1" * 64))
    ordinary("a confirmation of nothing", "intent", 5, committed(D))
    ordinary("a confirmation before its intent", "intent", 5, committed(D), D)
    ordinary("a confirmation of the other lane's", "intent", 5, committed(HOLD))
    wrong = {**committed(B), "payload": committed(A)["payload"]}
    ordinary("a confirmation of another intent", "intent", 5, wrong)
    ordinary("a seal among other entries", "seal", 6, D, seal(ORDINARY))

    def sealed(name: str, error: str, entry: Entry) -> None:
        journal = one_key()
        journal.fence += 1
        journal.batch(EMERGENCY, seal(EMERGENCY)).batch(ORDINARY, entry)
        cases.refuses(name, ONE, journal.given(), error, ORDINARY, 5)

    sealed("a seal of another recovery", "seal", seal(ORDINARY, "other recovery"))
    sealed(
        "a seal under an operation's id", "operation", {**seal(ORDINARY), "operation": made_id("b")}
    )
    sealed("one seal in both lanes", "operation", seal(EMERGENCY))

    more = Journal().batch(EMERGENCY, HOLD)
    more.batch(ORDINARY, *(intent(f"n{at}") for at in range(257))).seal()
    cases.refuses(
        "a batch of 257 entries", "a batch of 256 entries", more.given(), "bound", ORDINARY, 0
    )
    long = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, long_entry(8193)).seal()
    cases.refuses(
        "an entry of 8,193 bytes", "an entry of 8,192 bytes", long.given(), "bound", ORDINARY, 0
    )


def key_cases(cases: Cases) -> None:
    two = two_keys().seal()

    def refuses(name: str, journal: Journal, error: str, *place: str | int) -> None:
        cases.refuses(name, TWO, journal.given(), error, *place)

    def signed(name: str, error: str, by: Keys, context: str | None = None) -> None:
        """The batch after the companion was introduced, signed otherwise."""
        journal = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, A, B).introduce(HYBRID)
        journal.batch(ORDINARY, committed(A), C, signatures=lambda told: by.sign(told, context))
        refuses(
            name,
            journal.introduce(ROTATED).batch(ORDINARY, committed(C)).seal(),
            error,
            ORDINARY,
            2,
        )

    signed("a batch without its ML-DSA signature", "missing_signature", FIRST)
    signed("a batch with a stranger's ML-DSA signature", "signature", Keys("first", "thief"))
    signed("a batch with a stranger's Ed25519 signature", "signature", Keys("thief", "companion"))
    signed("an ML-DSA signature with no context", "signature", HYBRID, "")
    signed("an ML-DSA signature for a cut", "signature", HYBRID, "mendari.recovery-cut/1")
    journal = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, A, B).introduce(HYBRID)
    journal.batch(ORDINARY, committed(A), C, signatures=lambda told: HYBRID.sign(told)[::-1])
    refuses("signatures out of order", journal.seal(), "malformed", ORDINARY, 2)
    journal = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, A, B).introduce(HYBRID)
    journal.batch(ORDINARY, committed(A), C, signatures=lambda told: HYBRID.sign(told)[1:])
    refuses(
        "a batch without its Ed25519 signature", journal.seal(), "missing_signature", ORDINARY, 2
    )
    cut = two.cut(keys=Keys("second"))
    cases.refuses(
        "a cut without its ML-DSA signature", TWO, two.given(cut=cut), "missing_signature"
    )

    def cut_with(name: str, error: str, *place: str | int, **changes: Any) -> None:
        cases.refuses(name, TWO, two.given(cut=two.cut(**changes)), error, *place)

    first, second = two.introductions
    cut_with("the first introduction left out", "introduction", introductions=[second])
    cut_with("the last introduction left out", "introduction", introductions=[first])
    cut_with("the introductions swapped", "introduction", introductions=[second, first])
    cut_with("an introduction twice", "introduction", introductions=[first, first, second])
    older = {"introductions": [first], "key_epoch": 2, "keys": HYBRID}
    cut_with("the last introduction left out, and signed for", "key_epoch", EMERGENCY, 1, **older)
    none = {"introductions": [], "key_epoch": 1, "keys": FIRST}
    cut_with("every introduction left out, and signed for", "key_epoch", EMERGENCY, 1, **none)
    changed = copy.deepcopy([first, second])
    changed[0]["statement"]["at"][ORDINARY]["first"] = 1
    cut_with("an introduction changed", "signature", introductions=changed)
    for member in ("signatures", "accepted"):
        unsigned = copy.deepcopy([first, second])
        unsigned[0][member].pop()
        cut_with(
            f"an introduction without one of its {member}",
            "missing_signature",
            introductions=unsigned,
        )

    def introduced(
        name: str, error: str, *place: str | int, new: Keys = HYBRID, **changes: Any
    ) -> None:
        """One introduction after the first batches, told otherwise, and signed."""
        journal = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, A, B).introduce(new, **changes)
        refuses(name, journal.batch(ORDINARY, committed(A), C).seal(), error, *place)

    other = Journal(deployment="other")
    introduced(
        "an introduction of another deployment", "deployment", deployment=other.named["deployment"]
    )
    introduced("an introduction of another generation", "generation", generation=2)
    introduced("an introduction of a later version", "version", format="mendari.recovery-key/2")
    introduced("an introduction by a stranger", "signature", by=Keys("thief"))
    introduced("a key its holder did not accept", "signature", accepted=Keys("first", "thief"))
    introduced("an introduction that passes over an epoch", "introduction", epoch=3)
    introduced("an introduction of the same epoch", "introduction", epoch=1)
    introduced("an introduction after another entry", "introduction", after="0" * 64)
    introduced("an introduction of the same key", "introduction", new=FIRST)
    start = one_key().lanes[ORDINARY].start
    introduced(
        "an introduction for another history",
        "introduction",
        ORDINARY,
        2,
        at={ORDINARY: {"predecessor": start}},
    )
    introduced(
        "an introduction inside a batch already signed",
        "key_epoch",
        ORDINARY,
        0,
        at={ORDINARY: {"first": 1}},
    )
    introduced(
        "an introduction inside a later batch",
        "key_epoch",
        ORDINARY,
        2,
        at={ORDINARY: {"first": 3}},
    )
    introduced(
        "an introduction past the seal", "key_epoch", EMERGENCY, 1, at={EMERGENCY: {"first": 9}}
    )

    unused = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, A, B).seal()
    unused.introduce(HYBRID)
    refuses("an introduction after the seals", unused, "introduction", EMERGENCY, 2)

    def then(name: str, new: Keys, error: str, **changes: Any) -> None:
        """A second introduction, after `HYBRID`'s."""
        journal = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, A, B).introduce(HYBRID)
        journal.batch(ORDINARY, committed(A), C).introduce(new, **changes)
        refuses(name, journal.seal(), error)

    one = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, A, B).introduce(Keys("second"))
    one.introductions *= 17
    cases.refuses("17 introductions", ONE, one.seal().given(), "bound")

    then("an introduction that drops the ML-DSA key", Keys("second"), "introduction")
    back = {ORDINARY: {"first": 1}}
    then("an introduction before the last one", ROTATED, "introduction", at=back)
    then("an introduction of an earlier epoch", ROTATED, "introduction", epoch=1)
    journal = Journal().batch(EMERGENCY, HOLD).introduce(Keys("second"))
    journal.batch(ORDINARY, A, B).introduce(FIRST).batch(ORDINARY, committed(A))
    refuses("a key that comes back", journal.seal(), "introduction")
    old = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, A, B).introduce(HYBRID)
    old.batch(ORDINARY, committed(A), C, keys=FIRST, key_epoch=1)
    refuses("a batch under the keys before", old.seal(), "key_epoch", ORDINARY, 2)


def trusted_cases(cases: Cases) -> None:
    one = one_key().seal()

    def refuses(name: str, error: str, *place: str | int, **changes: Any) -> None:
        cases.refuses(name, ONE, one.given(trusted=one.trusted(**changes)), error, *place)

    other = Journal(deployment="other").named
    refuses("a journal of another deployment", "deployment", deployment=other["deployment"])
    refuses("a journal of other stores", "deployment", stores=other["stores"])
    refuses("a cut of an older generation", "stale", generation=2)
    refuses("a cut under an older fence", "stale", fence=3)
    head = one.lanes[ORDINARY].head
    refuses(
        "a cut before the custodian's mark", "stale", marks={ORDINARY: {"entries": 7, "head": head}}
    )
    refuses("another root key", "signature", root={"epoch": 1, "keys": Keys("thief").public()})
    refuses("a root of two keys", "missing_signature", root={"epoch": 1, "keys": HYBRID.public()})
    refuses("a later root epoch", "introduction", root={"epoch": 2, "keys": FIRST.public()})
    refuses(
        "a mark of another history",
        "fork",
        ORDINARY,
        2,
        marks={ORDINARY: {"entries": 4, "head": head}},
    )
    refuses(
        "a mark inside a batch", "fork", ORDINARY, 2, marks={ORDINARY: {"entries": 3, "head": head}}
    )
    refuses(
        "a mark of another start",
        "fork",
        ORDINARY,
        0,
        marks={ORDINARY: {"entries": 0, "head": head}},
    )
    refuses("trust of a later version", "version", format="mendari.recovery-trusted/2")


def shape_cases(cases: Cases) -> None:
    one = one_key().seal()

    def entry(name: str, change: Callable[[Entry], Any]) -> None:
        """An intent changed and signed, in the first batch of `ordinary`."""
        made = copy.deepcopy(A)
        change(made)
        journal = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, made, B).seal()
        cases.refuses(name, ONE, journal.given(), "malformed", ORDINARY, 0)

    def payload(**changes: Any) -> Callable[[Entry], Any]:
        return lambda made: made["payload"].update(changes)

    two = sorted([target("a"), target("b")])
    entry("an unknown type", lambda made: made.update(type="grant"))
    entry("an unknown restriction", payload(restriction="lift"))
    entry("a store out of scope", payload(store="log"))
    entry("a member too many", payload(reason="synthetic free text"))
    entry("a member too few", lambda made: made["payload"].pop("store"))
    entry("no target", payload(targets=[]))
    entry("targets out of order", payload(targets=two[::-1]))
    entry("a target twice", payload(targets=[two[0], two[0]]))
    entry("a target that is no tag", payload(targets=["d-synthetic-1"]))
    entry("a tag with no key epoch", payload(targets=[target("a").replace(":1:", ":0:")]))
    entry("an upper-case operation", lambda made: made.update(operation="A" * 32))
    entry("an operation with a line's end", lambda made: made.update(operation="a" * 32 + "\n"))
    entry("an operation that is a number", lambda made: made.update(operation=1))
    entry("a restriction that is a list", payload(restriction=["erase"]))
    entry("a payload that is no object", lambda made: made.update(payload=None))

    def batch(name: str, **changes: Any) -> None:
        journal = Journal().batch(EMERGENCY, HOLD).batch(ORDINARY, A, B, **changes).seal()
        cases.refuses(name, ONE, journal.given(), "malformed", ORDINARY, 0)

    batch("a batch with no entry", entries=[])
    batch("a number that is true", fence=True)
    batch("a number with a fraction", fence=1.0)
    batch("a fence of 0", fence=0)
    batch("an index below 0", first=-1)
    batch("a number past 2^53 - 1", fence=2**53)
    batch("a store there is none of", stores={"log": made_id("log")})
    batch("no store", stores={})
    batch("a member the batch has not", note="synthetic free text")

    def signatures(name: str, change: Callable[[list[dict[str, Any]]], Any]) -> None:
        def told(statement: Any) -> Any:
            made: list[dict[str, Any]] = [*FIRST.sign(statement)]
            return change(made) or made

        batch(name, signatures=told)

    signatures("a signature twice", lambda made: [*made, *made])
    signatures("a signature cut", lambda made: made[0].update(signature="AAAA"))
    signatures(
        "a signature with no padding",
        lambda made: made[0].update(signature=made[0]["signature"].rstrip("=")),
    )
    signatures(
        "a signature in another base64 of the same bytes",
        lambda made: made[0].update(signature=spare_bits(made[0]["signature"])),
    )
    signatures("a signature that is a number", lambda made: made[0].update(signature=1))
    signatures("a signature that is not ASCII", lambda made: made[0].update(signature="é"))
    signatures("an unknown algorithm", lambda made: made[0].update(algorithm="rsa"))

    def ordinary(name: str, change: Callable[[str], str]) -> None:
        text = change(one.lanes[ORDINARY].text)
        cases.refuses(name, ONE, one.given(ordinary=text), "malformed", ORDINARY, 0)

    ordinary("a space in the text", lambda text: text.replace(":", ": ", 1))
    ordinary("a member twice", lambda text: replaced(text, '"count":2', '"count":2,"count":2'))
    count = '"count":2,'
    ordinary(
        "members out of order",
        lambda text: replaced(replaced(text, count, ""), '"entries"', count + '"entries"'),
    )
    ordinary("an escape that is not needed", lambda text: replaced(text, "erase", "\\u0065rase"))
    ordinary("a byte order mark", lambda text: "\N{ZERO WIDTH NO-BREAK SPACE}" + text)
    ordinary("a carriage return", lambda text: text.replace("\n", "\r\n", 1))
    ordinary("a line that is no object", lambda text: "[]\n" + text)
    ordinary("nested 100,000 deep", lambda text: "[" * 100_000 + "\n" + text)

    for name, changed in (
        ("a cut with no lane", {"lanes": {}}),
        ("a cut with no introductions' list", {"introductions": None}),
    ):
        text = canonical(
            {"statement": {**json.loads(one.cut())["statement"], **changed}, "signatures": []}
        )
        cases.refuses(name, ONE, one.given(cut=text), "malformed")
    unnamed = json.loads(one.cut())
    del unnamed["statement"]["format"]
    cases.refuses("a cut with no format", ONE, one.given(cut=canonical(unnamed)), "malformed")
    cases.refuses("a cut that is cut", ONE, one.given(cut=one.cut()[:-9]), "malformed")
    cases.refuses("trust that is cut", ONE, one.given(trusted=one.trusted()[:-9]), "malformed")
    reversed_keys = {"epoch": 1, "keys": HYBRID.public()[::-1]}
    cases.refuses(
        "keys out of order", ONE, one.given(trusted=one.trusted(root=reversed_keys)), "malformed"
    )
    # The last of the two is the right one, so that only their number is wrong.
    twice = {"epoch": 1, "keys": [*Keys("thief").public(), *FIRST.public()]}
    cases.refuses(
        "two keys of one algorithm", ONE, one.given(trusted=one.trusted(root=twice)), "malformed"
    )
    alone = {"epoch": 1, "keys": HYBRID.public()[1:]}
    cases.refuses(
        "an ML-DSA key alone", ONE, one.given(trusted=one.trusted(root=alone)), "malformed"
    )

    # Every document of one scope, so that the scope itself is all that is wrong.
    for name, stores in (("a scope of an unknown store", ["log"]), ("a scope of no store", [])):
        cases.refuses(name, ONE, Journal(stores=stores).seal().given(), "malformed")


# -- writing and checking -------------------------------------------------------------------------


def vectors() -> dict[str, bytes]:
    return {f"{cases.file}.json": cases.text() for cases in (digest_cases(), cut_cases())}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The recovery journal's test vectors (a draft).")
    parser.add_argument("--check", action="store_true", help="compare, do not write")
    check = parser.parse_args(argv).check
    made = vectors()
    found = {path.name: path for path in OUT.glob("*") if path.name not in MADE_APART}
    stray = sorted(found.keys() - made.keys())
    if check:
        differs = [
            name
            for name, data in made.items()
            if name not in found or found[name].read_bytes() != data
        ]
        for name in sorted([*differs, *stray]):
            print(f"{name} is not what scripts/journal_vectors.py makes")
        return 1 if differs or stray else 0
    OUT.mkdir(parents=True, exist_ok=True)
    for name in stray:
        found[name].unlink()
    for name, data in made.items():
        (OUT / name).write_bytes(data)
    print(f"wrote {len(made)} files, {sum(map(len, made.values())):,} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
