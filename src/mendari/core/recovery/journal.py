# SPDX-License-Identifier: Apache-2.0
"""The recovery journal's format (`mendari.recovery-journal/1`) and its verifier, as
`notes/plans/e6-recovery-journal-format.md` writes it. Its erasure entries are what keeps an
erasure past a restore (ADR-0042, `core/recovery/lane.py` writes them); the rest is a draft of
ADR-0040's.

It stands alone, on the standard library and pyca/cryptography: no import from Mendari, no
network, no clock, no credential. `verify` is given a cut, its two lanes and what the custodian
says of them, and returns what they hold; `follow` is given a generation that may still be open,
and returns what it holds up to the custodian's marks. Either raises `JournalRefused`, which says a
code of the specification's section 10 and a place, and never repeats what was read. Section
numbers below are the specification's."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import IO, Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey

JOURNAL = "mendari.recovery-journal/1"
KEY = "mendari.recovery-key/1"
CUT = "mendari.recovery-cut/1"
TRUSTED = "mendari.recovery-trusted/1"

MAX_BATCH_ENTRIES = 256
MAX_ENTRY_BYTES = 8 * 1024
MAX_BATCH_BYTES = 256 * 1024  # signatures included, the line's end not
MAX_CUT_BYTES = 256 * 1024
MAX_LANE_ENTRIES = 1 << 16
MAX_INTRODUCTIONS = 16

EMERGENCY, ORDINARY = "emergency", "ordinary"
LANES = (EMERGENCY, ORDINARY)
STORES = frozenset({"engine", "registry"})
RESTRICTIONS = frozenset({"consume", "deny", "erase", "hold", "revoke"})

ED25519, MLDSA65 = "ed25519", "mldsa65"
ALGORITHMS = (ED25519, MLDSA65)  # the order a document lists them in
PUBLIC_BYTES = {ED25519: 32, MLDSA65: 1952}
SIGNATURE_BYTES = {ED25519: 64, MLDSA65: 3309}

# The codes (section 10).
BOUND = "bound"
MALFORMED = "malformed"
VERSION = "version"
DEPLOYMENT = "deployment"
GENERATION = "generation"
LANE = "lane"
STALE = "stale"
FORK = "fork"
INTRODUCTION = "introduction"
KEY_EPOCH = "key_epoch"
MISSING_SIGNATURE = "missing_signature"
SIGNATURE = "signature"
ORDER = "order"
FENCE = "fence"
OPERATION = "operation"
INTENT = "intent"
SEAL = "seal"
SEALED = "sealed"
START = "start"
TRUNCATED = "truncated"
UNSEALED = "unsealed"
CUT_DIFFERS = "cut"
CHECKSUM = "checksum"

_ID = re.compile(r"[0-9a-f]{32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TAG = re.compile(r"hmac-sha256:[1-9][0-9]{0,15}:[0-9a-f]{64}")
_WITNESS = re.compile(r"(?:event|state):[0-9a-f]{64}")
_ANCHOR = re.compile(r"0:-|[1-9][0-9]{0,15}:[0-9a-f]{64}")
COMMITTED, ABORTED, ACKNOWLEDGED = "committed", "aborted", "acknowledged"
STATES = frozenset({"erasures_unknown", "erasures_incomplete"})
_MOST = 2**53 - 1

Object = dict[str, Any]


class JournalRefused(ValueError):
    """A journal that does not verify: a code, the lane and the entry's index where it has any."""

    def __init__(self, code: str, lane: str | None = None, at: int | None = None):
        self.code, self.lane, self.at = code, lane, at
        place = "" if lane is None else f" in {lane}" + ("" if at is None else f" at {at}")
        super().__init__(f"{code}{place}")


# -- values (section 2) ---------------------------------------------------------------------------


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def _read(data: bytes) -> Object:
    """An object from its canonical text, and from no other text of it."""
    try:
        value = json.loads(data.decode("ascii"))
        same = canonical(value) == data
    except (ValueError, RecursionError):
        same = False
    if not same:
        # Outside the handler: what the parser said may repeat what it read.
        raise JournalRefused(MALFORMED)
    return _object(value)


def _object(value: Any, *names: str) -> Object:
    """An object with exactly these members, where any are named."""
    if not isinstance(value, dict) or (names and value.keys() != set(names)):
        raise JournalRefused(MALFORMED)
    return value


def _list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise JournalRefused(MALFORMED)
    return value


def _number(value: Any, least: int = 0) -> int:
    if type(value) is not int or not least <= value <= _MOST:
        raise JournalRefused(MALFORMED)
    return value


def _text(value: Any, shape: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not shape.fullmatch(value):
        raise JournalRefused(MALFORMED)
    return value


def _one_of(value: Any, allowed: Sequence[str] | frozenset[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise JournalRefused(MALFORMED)
    return value


def _bytes(value: Any, size: int) -> bytes:
    """Canonical base64 of exactly `size` bytes."""
    if isinstance(value, str) and value.isascii():
        try:
            data = base64.b64decode(value, validate=True)
        except binascii.Error:
            data = b""
        if len(data) == size and base64.b64encode(data).decode() == value:
            return data
    raise JournalRefused(MALFORMED)


def _stores(value: Any) -> Object:
    stores = _object(value)
    if not stores or not stores.keys() <= STORES:
        raise JournalRefused(MALFORMED)
    for identity in stores.values():
        _text(identity, _ID)
    return stores


def framed(data: bytes) -> bytes:
    return len(data).to_bytes(4, "big") + data


def digest(label: str, data: bytes) -> str:
    return hashlib.sha256(framed(label.encode()) + framed(data)).hexdigest()


def lane_start(deployment: str, stores: Mapping[str, str], generation: int, lane: str) -> str:
    named = {"deployment": deployment, "generation": generation, "lane": lane}
    return digest("mendari.recovery-lane-start/1", canonical({**named, "stores": dict(stores)}))


def intent_digest(entry: Object) -> str:
    """What a confirmation names its intent by."""
    return digest("mendari.recovery-intent/1", canonical(entry))


def slot(predecessor: str) -> str:
    """The one name the successor of a batch, or of a lane's start, is published under."""
    return digest("mendari.recovery-slot/1", bytes.fromhex(_text(predecessor, _DIGEST)))


def tag(key: bytes, epoch: int, label: str, fields: Sequence[bytes]) -> str:
    """A subject's or a proposal's tag (section 8). For whoever holds the key: `verify` never
    does."""
    message = framed(label.encode()) + b"".join(framed(part) for part in fields)
    return f"hmac-sha256:{epoch}:{hmac.new(key, message, hashlib.sha256).hexdigest()}"


# -- keys and signatures (sections 3 and 6) -------------------------------------------------------


@dataclass(frozen=True)
class TrustEntry:
    epoch: int
    keys: Mapping[str, bytes]  # a public key for each algorithm


@dataclass(frozen=True)
class Position:
    """The first batch an entry signs in a lane: its first index, and its predecessor."""

    first: int
    predecessor: str


@dataclass(frozen=True)
class Introduced:
    entry: TrustEntry
    at: Mapping[str, Position]


def _keys(value: Any) -> dict[str, bytes]:
    keys = {}
    for item in _list(value):
        held = _object(item, "algorithm", "public")
        algorithm = _one_of(held["algorithm"], ALGORITHMS)
        if algorithm in keys:
            raise JournalRefused(MALFORMED)
        keys[algorithm] = _bytes(held["public"], PUBLIC_BYTES[algorithm])
    if tuple(keys) not in ((ED25519,), ALGORITHMS):
        raise JournalRefused(MALFORMED)
    return keys


def trust_digest(entry: TrustEntry) -> str:
    keys = [
        {"algorithm": name, "public": base64.b64encode(entry.keys[name]).decode()}
        for name in ALGORITHMS
        if name in entry.keys
    ]
    return digest("mendari.recovery-trust/1", canonical({"epoch": entry.epoch, "keys": keys}))


def _verifies(algorithm: str, public: bytes, signature: bytes, data: bytes, form: str) -> bool:
    try:
        if algorithm == ED25519:
            Ed25519PublicKey.from_public_bytes(public).verify(signature, data)
        else:
            MLDSA65PublicKey.from_public_bytes(public).verify(signature, data, form.encode())
    except InvalidSignature:
        return False
    return True


def _signatures(value: Any) -> dict[str, bytes]:
    found = {}
    for item in _list(value):
        held = _object(item, "algorithm", "signature")
        algorithm = _one_of(held["algorithm"], ALGORITHMS)
        if algorithm in found:
            raise JournalRefused(MALFORMED)
        found[algorithm] = _bytes(held["signature"], SIGNATURE_BYTES[algorithm])
    if list(found) != [name for name in ALGORITHMS if name in found]:
        raise JournalRefused(MALFORMED)
    return found


def _check_signed(signatures: Mapping[str, bytes], entry: TrustEntry, statement: Object) -> None:
    """Every key of the entry signed the statement, and nothing else is said to have."""
    if not entry.keys.keys() <= signatures.keys():
        raise JournalRefused(MISSING_SIGNATURE)
    data = canonical(statement)
    for algorithm, signature in signatures.items():
        public = entry.keys.get(algorithm)
        if public is None or not _verifies(algorithm, public, signature, data, statement["format"]):
            raise JournalRefused(SIGNATURE)


def _statement(value: Any, form: str, *names: str) -> Object:
    """A statement of this format, its members checked to be there and no others."""
    statement = _object(value)
    if "format" in statement and statement["format"] != form:
        raise JournalRefused(VERSION)
    return _object(statement, "format", *names)


# -- what is trusted, and the cut (section 7) -----------------------------------------------------


@dataclass(frozen=True)
class Mark:
    entries: int
    head: str


@dataclass(frozen=True)
class Trusted:
    """What the custodian says, read from somewhere else than the journal."""

    deployment: str
    stores: Mapping[str, str]
    generation: int
    fence: int
    root: TrustEntry
    marks: Mapping[str, Mark]


@dataclass(frozen=True)
class CutLane:
    batches: int
    entries: int
    bytes: int
    head: str
    sha256: str


@dataclass(frozen=True)
class Cut:
    fence: int
    recovery: str  # "" while there is no cut (`follow`): a seal is taken as it says
    lanes: Mapping[str, CutLane]
    introduced: Sequence[Introduced]  # the root first, in force from each lane's start


def read_trusted(data: bytes) -> Trusted:
    if len(data) > MAX_CUT_BYTES:
        raise JournalRefused(BOUND)
    names = ("deployment", "stores", "generation", "fence", "root", "marks")
    held = _statement(_read(data), TRUSTED, *names)
    root = _object(held["root"], "epoch", "keys")
    marks = _object(held["marks"], *LANES)
    for mark in marks.values():
        _object(mark, "entries", "head")
    return Trusted(
        _text(held["deployment"], _ID),
        _stores(held["stores"]),
        _number(held["generation"], 1),
        _number(held["fence"], 1),
        TrustEntry(_number(root["epoch"], 1), _keys(root["keys"])),
        {
            lane: Mark(_number(mark["entries"]), _text(mark["head"], _DIGEST))
            for lane, mark in marks.items()
        },
    )


def _cut_lane(value: Any) -> CutLane:
    held = _object(value, "batches", "entries", "bytes", "head", "sha256")
    lane = CutLane(
        _number(held["batches"], 1),
        _number(held["entries"], 1),
        _number(held["bytes"], 1),
        _text(held["head"], _DIGEST),
        _text(held["sha256"], _DIGEST),
    )
    if lane.entries > MAX_LANE_ENTRIES:
        raise JournalRefused(BOUND)
    return lane


def _position(value: Any) -> Position:
    held = _object(value, "first", "predecessor")
    return Position(_number(held["first"]), _text(held["predecessor"], _DIGEST))


def _introduction(value: Any) -> tuple[Object, Introduced, dict[str, bytes], dict[str, bytes]]:
    """An introduction's statement, what it introduces, and its two lists of signatures, read and
    not yet checked against anything."""
    signed = _object(value, "statement", "signatures", "accepted")
    names = ("deployment", "generation", "epoch", "after", "keys", "at")
    told = _statement(signed["statement"], KEY, *names)
    _text(told["deployment"], _ID)
    _number(told["generation"], 1)
    _text(told["after"], _DIGEST)
    at = _object(told["at"], *LANES)
    made = Introduced(
        TrustEntry(_number(told["epoch"], 1), _keys(told["keys"])),
        {lane: _position(place) for lane, place in at.items()},
    )
    return told, made, _signatures(signed["signatures"]), _signatures(signed["accepted"])


def _introductions(documents: Sequence[Any], trusted: Trusted) -> list[Introduced]:
    """Each trust entry from the root on, every introduction checked against the one before it."""
    read = [_introduction(document) for document in documents]
    starts = {
        lane: Position(0, lane_start(trusted.deployment, trusted.stores, trusted.generation, lane))
        for lane in LANES
    }
    entries = [Introduced(trusted.root, starts)]
    used = set(trusted.root.keys.values())
    for told, made, signatures, accepted in read:
        if told["deployment"] != trusted.deployment:
            raise JournalRefused(DEPLOYMENT)
        if told["generation"] != trusted.generation:
            raise JournalRefused(GENERATION)
        before, new = entries[-1], made.entry
        fresh = set(new.keys.values()) - set(before.entry.keys.values())
        if (
            new.epoch != before.entry.epoch + 1
            or told["after"] != trust_digest(before.entry)
            or not before.entry.keys.keys() <= new.keys.keys()
            or not fresh
            or fresh & used
            or any(made.at[lane].first < before.at[lane].first for lane in LANES)
        ):
            raise JournalRefused(INTRODUCTION)
        _check_signed(signatures, before.entry, told)
        _check_signed(accepted, new, told)
        used |= fresh
        entries.append(made)
    return entries


def _check_cut(data: bytes, trusted: Trusted) -> Cut:
    """Steps 2 to 5 of section 9."""
    if len(data) > MAX_CUT_BYTES:
        raise JournalRefused(BOUND)
    signed = _object(_read(data), "statement", "signatures")
    names = ("deployment", "stores", "generation", "fence", "recovery", "key_epoch")
    told = _statement(signed["statement"], CUT, *names, "introductions", "lanes")
    _text(told["deployment"], _ID)
    _stores(told["stores"])
    _number(told["generation"], 1)
    _number(told["key_epoch"], 1)
    recovery, fence = _text(told["recovery"], _ID), _number(told["fence"], 1)
    signatures = _signatures(signed["signatures"])
    documents = _list(told["introductions"])
    if len(documents) > MAX_INTRODUCTIONS:
        raise JournalRefused(BOUND)
    lanes = {lane: _cut_lane(held) for lane, held in _object(told["lanes"], *LANES).items()}

    if (told["deployment"], told["stores"]) != (trusted.deployment, trusted.stores):
        raise JournalRefused(DEPLOYMENT)
    if told["generation"] > trusted.generation:
        raise JournalRefused(GENERATION)
    if (
        told["generation"] < trusted.generation
        or fence < trusted.fence
        or any(lanes[lane].entries < trusted.marks[lane].entries for lane in LANES)
    ):
        raise JournalRefused(STALE)
    introduced = _introductions(documents, trusted)
    if told["key_epoch"] != introduced[-1].entry.epoch:
        raise JournalRefused(INTRODUCTION)
    _check_signed(signatures, introduced[-1].entry, told)
    return Cut(fence, recovery, lanes, introduced)


# -- entries (section 5) --------------------------------------------------------------------------


def _entry(value: Any, stores: Mapping[str, str]) -> Object:
    entry = _object(value, "type", "operation", "payload")
    _text(entry["operation"], _ID)
    kind = _one_of(entry["type"], (INTENT, COMMITTED, ABORTED, SEAL, START, ACKNOWLEDGED))
    if kind == INTENT:
        payload = _object(entry["payload"])
        # An erasure says when it was asked, and how, in a tag.
        more = ("at", "facts") if payload.get("restriction") == "erase" else ()
        _object(payload, "store", "restriction", "targets", *more)
        for name in more:
            _number(payload[name]) if name == "at" else _text(payload[name], _TAG)
        _one_of(payload["store"], frozenset(stores))
        _one_of(payload["restriction"], RESTRICTIONS)
        targets = [_text(target, _TAG) for target in _list(payload["targets"])]
        if not targets or targets != sorted(set(targets)):
            raise JournalRefused(MALFORMED)
    elif kind == SEAL:
        _text(_object(entry["payload"], "recovery")["recovery"], _ID)
    elif kind == START:
        names = ("anchor", "carried", "horizon", "journal", "previous", "tags")
        payload = _object(entry["payload"], *names)
        _text(payload["anchor"], _ANCHOR)
        _number(payload["carried"])
        _number(payload["horizon"])
        _text(payload["journal"], _ID)
        _text(payload["previous"], _DIGEST)
        _text(payload["tags"], _TAG)
    elif kind == ACKNOWLEDGED:
        payload = _object(entry["payload"], "state", "listed", "by")
        _one_of(payload["state"], STATES)
        _text(payload["listed"], _DIGEST)
        _text(payload["by"], _TAG)
    elif kind == ABORTED:
        _text(_object(entry["payload"], "intent")["intent"], _DIGEST)
    else:
        payload = _object(entry["payload"])
        # A chained event has a place in its chain.
        event = str(payload.get("witness")).startswith("event:")
        _object(payload, "intent", "witness", *(("seq",) if event else ()))
        _text(payload["intent"], _DIGEST)
        _text(payload["witness"], _WITNESS)
        if event:
            _number(payload["seq"], 1)
    return entry


@dataclass
class Operations:
    """What a cut's operations are, in both lanes: for each id its lane, its intent's digest and,
    once confirmed, its confirmation's. All that is kept of an entry once it is checked."""

    held: dict[bytes, tuple[str, bytes, bytes | None]] = field(default_factory=dict)

    def intent(self, lane: str, entry: Object) -> None:
        name = bytes.fromhex(entry["operation"])
        said = bytes.fromhex(digest("mendari.recovery-intent/1", canonical(entry)))
        if name in self.held:
            if self.held[name][:2] != (lane, said):
                raise JournalRefused(OPERATION)
            return
        self.held[name] = (lane, said, None)

    def committed(self, lane: str, entry: Object) -> None:
        name, payload = bytes.fromhex(entry["operation"]), entry["payload"]
        said, intended, before = self.held.get(name, ("", b"", None))
        if (said, intended.hex()) != (lane, payload["intent"]):
            raise JournalRefused(INTENT)
        told = {name: value for name, value in payload.items() if name != "intent"}
        confirmed = hashlib.sha256(canonical(told)).digest()
        if before is not None and before != confirmed:
            raise JournalRefused(OPERATION)
        self.held[name] = (lane, intended, confirmed)

    def alone(self, lane: str, entry: Object) -> None:
        """A seal, a start or an acknowledgement: an operation of its own, with no intent."""
        name = bytes.fromhex(entry["operation"])
        if name in self.held:
            raise JournalRefused(OPERATION)
        self.held[name] = (lane, b"", b"")

    def open(self, lane: str) -> tuple[str, ...]:
        return tuple(
            name.hex()
            for name, (said, _, confirmed) in self.held.items()
            if said == lane and confirmed is None
        )


# -- lanes (sections 4 and 9) ---------------------------------------------------------------------


@dataclass(frozen=True)
class VerifiedLane:
    entries: int
    batches: int
    head: str
    open: tuple[str, ...]  # operations with an intent and no confirmation, in journal order


def _batch(line: bytes, stores: Mapping[str, str]) -> tuple[Object, dict[str, bytes]]:
    """A batch's statement and signatures: steps 6.1 and 6.2."""
    if len(line.removesuffix(b"\n")) > MAX_BATCH_BYTES:
        raise JournalRefused(BOUND)
    if not line.endswith(b"\n"):
        raise JournalRefused(TRUNCATED if line else UNSEALED)
    signed = _object(_read(line[:-1]), "statement", "signatures")
    names = ("deployment", "stores", "generation", "fence", "lane", "first", "count")
    told = _statement(signed["statement"], JOURNAL, *names, "predecessor", "key_epoch", "entries")
    _text(told["deployment"], _ID)
    _stores(told["stores"])
    for name in ("generation", "fence", "count", "key_epoch"):
        _number(told[name], 1)
    _number(told["first"])
    _one_of(told["lane"], LANES)
    _text(told["predecessor"], _DIGEST)
    signatures = _signatures(signed["signatures"])
    entries = _list(told["entries"])
    if not entries:
        raise JournalRefused(MALFORMED)
    if len(entries) > MAX_BATCH_ENTRIES or any(
        len(canonical(entry)) > MAX_ENTRY_BYTES for entry in entries
    ):
        raise JournalRefused(BOUND)
    for entry in entries:
        _entry(entry, told["stores"])
    return told, signatures


@dataclass
class _Lane:
    """One lane as it is read: where it stands after the batches checked so far."""

    name: str
    trusted: Trusted
    cut: Cut
    operations: Operations
    head: str
    first: int = 0
    batches: int = 0
    fence: int = 0
    sealed: bool = False
    recovery: str = ""  # its seal's, once there is one

    def _in_force(self, told: Object) -> TrustEntry:
        """Step 6.5: the trust entry that signs the batch starting here."""
        first, end = self.first, self.first + told["count"]
        entry = self.cut.introduced[0].entry
        for made in self.cut.introduced:
            place = made.at[self.name]
            if place.first == first and place.predecessor != self.head:
                raise JournalRefused(INTRODUCTION)
            if place.first <= first:
                entry = made.entry
            elif place.first < end:
                raise JournalRefused(KEY_EPOCH)
        if told["key_epoch"] != entry.epoch:
            raise JournalRefused(KEY_EPOCH)
        return entry

    def check_mark(self, end: int, head: str) -> None:
        """Step 6.8: the custodian saw a batch end at its mark, with that digest."""
        mark = self.trusted.marks[self.name]
        if self.first < mark.entries < end or (end == mark.entries and head != mark.head):
            raise JournalRefused(FORK)

    def take(self, line: bytes) -> list[Object]:
        told, signatures = _batch(line, self.trusted.stores)
        if (told["deployment"], told["stores"]) != (
            self.trusted.deployment,
            self.trusted.stores,
        ):
            raise JournalRefused(DEPLOYMENT)
        if told["generation"] != self.trusted.generation:
            raise JournalRefused(GENERATION)
        if told["lane"] != self.name:
            raise JournalRefused(LANE)
        entries = told["entries"]
        if (told["first"], told["count"], told["predecessor"]) != (
            self.first,
            len(entries),
            self.head,
        ):
            raise JournalRefused(ORDER)
        _check_signed(signatures, self._in_force(told), told)
        alone = len(entries) == 1
        # A seal's fence is above the last one's.
        if told["fence"] < self.fence + (alone and entries[0]["type"] == SEAL):
            raise JournalRefused(FENCE)
        started, end = self.first, self.first + len(entries)
        head = digest("mendari.recovery-batch/1", canonical(told))
        self.check_mark(end, head)
        self.first, self.head = end, head
        self.fence, self.batches = told["fence"], self.batches + 1
        for at, entry in enumerate(entries, started):
            try:
                self._entry(entry, at, alone=alone)
            except JournalRefused as refused:
                raise JournalRefused(refused.code, self.name, at) from None
        return list(entries)

    def _entry(self, entry: Object, at: int, *, alone: bool) -> None:
        if entry["type"] == START and (self.name, at) != (ORDINARY, 0):
            raise JournalRefused(START)
        if entry["type"] == INTENT:
            self.operations.intent(self.name, entry)
        elif entry["type"] in (COMMITTED, ABORTED):
            self.operations.committed(self.name, entry)
        elif entry["type"] in (START, ACKNOWLEDGED):
            self.operations.alone(self.name, entry)
        elif not alone:
            raise JournalRefused(SEAL)
        else:
            self.operations.alone(self.name, entry)
            self.sealed = True
            self.recovery = entry["payload"]["recovery"]
            if self.cut.recovery not in ("", self.recovery):
                raise JournalRefused(SEAL)

    def finish(self, size: int, sha256: str) -> VerifiedLane:
        """Step 7, once nothing follows the seal."""
        said = self.cut.lanes[self.name]
        if self.fence != self.cut.fence:
            raise JournalRefused(FENCE)
        if any(made.at[self.name].first >= self.first for made in self.cut.introduced):
            raise JournalRefused(INTRODUCTION)
        if (self.batches, self.first, self.head) != (said.batches, said.entries, said.head):
            raise JournalRefused(CUT_DIFFERS)
        if (size, sha256) != (said.bytes, said.sha256):
            raise JournalRefused(CHECKSUM)
        return VerifiedLane(self.first, self.batches, self.head, self.operations.open(self.name))


def _check_lane(lane: _Lane, stream: IO[bytes]) -> VerifiedLane:
    """One batch in memory at a time, and never more of a line than a batch may have."""
    size, hashed = 0, hashlib.sha256()
    lane.check_mark(0, lane.head)
    while not lane.sealed:
        # The cut's own count bounds what is read of a lane that never ends.
        if lane.first >= lane.cut.lanes[lane.name].entries:
            raise JournalRefused(CUT_DIFFERS)
        line = stream.readline(MAX_BATCH_BYTES + 1)
        lane.take(line)
        size += len(line)
        hashed.update(line)
    if stream.read(1):
        raise JournalRefused(SEALED)
    return lane.finish(size, hashed.hexdigest())


@dataclass(frozen=True)
class Verified:
    generation: int
    recovery: str
    key_epoch: int
    lanes: Mapping[str, VerifiedLane]


def verify(cut: bytes, lanes: Mapping[str, IO[bytes]], trusted: bytes) -> Verified:
    """What a sealed generation holds, or `JournalRefused` (section 9). Each lane is read once
    from a binary stream. Nothing of them may be used until this returns, and then only the very
    bytes it read."""
    told = read_trusted(trusted)
    checked = _check_cut(cut, told)
    if lanes.keys() != set(LANES):
        raise JournalRefused(LANE)
    operations, found = Operations(), {}
    for name in LANES:
        start = checked.introduced[0].at[name].predecessor
        lane = _Lane(name, told, checked, operations, start)
        try:
            found[name] = _check_lane(lane, lanes[name])
        except JournalRefused as refused:
            if refused.lane is not None:
                raise
            raise JournalRefused(refused.code, name, lane.first) from None
    return Verified(told.generation, checked.recovery, checked.introduced[-1].entry.epoch, found)


@dataclass(frozen=True)
class Batch:
    """One batch as its custodian takes it: where it says it stands, and what it ends."""

    lane: str
    fence: int
    first: int
    end: int
    predecessor: str
    head: str
    entries: tuple[tuple[str, str], ...]  # each entry's type and operation


def check_batch(line: bytes, trusted: Trusted) -> Batch:
    """A batch alone, for the custodian that is asked to keep it: its shape, whose it is, its
    generation and the root's signature. Where it goes is the custodian's to hold, and what its
    entries mean in their lane is a reader's (`follow`)."""
    told, signatures = _batch(line, trusted.stores)
    if (told["deployment"], told["stores"]) != (trusted.deployment, trusted.stores):
        raise JournalRefused(DEPLOYMENT)
    if told["generation"] != trusted.generation:
        raise JournalRefused(GENERATION)
    if told["key_epoch"] != trusted.root.epoch:
        raise JournalRefused(KEY_EPOCH)
    if told["count"] != len(told["entries"]):
        raise JournalRefused(ORDER)
    _check_signed(signatures, trusted.root, told)
    return Batch(
        told["lane"],
        told["fence"],
        told["first"],
        told["first"] + told["count"],
        told["predecessor"],
        digest("mendari.recovery-batch/1", canonical(told)),
        tuple((entry["type"], entry["operation"]) for entry in told["entries"]),
    )


# -- a generation still open (section 9, "Reading an open generation") ----------------------------


@dataclass(frozen=True)
class Operation:
    """An intent, and how it ended: `committed` with its witness (and the event's place in its
    chain), `aborted`, or `open`."""

    operation: str
    intent: str  # the intent's digest
    payload: Object
    state: str = "open"
    witness: str = ""
    seq: int = 0


@dataclass(frozen=True)
class Followed:
    generation: int
    fence: int
    marks: Mapping[str, Mark]
    start: Object  # the start entry's payload
    operations: tuple[Operation, ...]  # `ordinary`'s, in journal order
    acknowledged: tuple[Object, ...]
    sealed: Mapping[str, str]  # each sealed lane's recovery


class Following:
    """A generation read as it grows: each `upto` goes on from where the last one ended, so that
    a batch is verified once. One that refuses has no further use."""

    def __init__(self, trusted: Trusted):
        self.generation = trusted.generation
        cut = Cut(0, "", {}, _introductions((), trusted))
        checked, self._held = Operations(), _Held()
        self._lanes = {
            name: _Lane(name, trusted, cut, checked, cut.introduced[0].at[name].predecessor)
            for name in LANES
        }

    def upto(self, lanes: Mapping[str, IO[bytes]], trusted: Trusted) -> Followed:
        """What the generation holds at the custodian's marks. Each stream begins where its lane
        was left, and is read to the mark and no further."""
        sealed = {}
        for name, lane in self._lanes.items():
            lane.trusted, mark = trusted, trusted.marks[name]
            try:
                lane.check_mark(lane.first, lane.head)
                if lane.first > mark.entries:
                    raise JournalRefused(FORK)
                while lane.first < mark.entries:
                    if lane.sealed:
                        raise JournalRefused(SEALED)
                    if lane.first >= MAX_LANE_ENTRIES:
                        raise JournalRefused(BOUND)
                    for entry in lane.take(lanes[name].readline(MAX_BATCH_BYTES + 1)):
                        self._held.take(entry)
                if lane.fence > trusted.fence:
                    raise JournalRefused(FENCE)
            except JournalRefused as refused:
                if refused.lane is not None:
                    raise
                raise JournalRefused(refused.code, name, lane.first) from None
            if lane.sealed:
                sealed[name] = lane.recovery
        if self._held.start is None:
            raise JournalRefused(START, ORDINARY, 0)
        return Followed(
            trusted.generation,
            trusted.fence,
            trusted.marks,
            self._held.start,
            tuple(self._held.operations.values()),
            tuple(self._held.acknowledged),
            sealed,
        )


def follow(lanes: Mapping[str, IO[bytes]], trusted: bytes) -> Followed:
    """What a generation holds up to the custodian's marks, sealed or not. Each lane ends exactly
    at its mark: one that is shorter was cut, and one that goes on was not confirmed. There is no
    cut to say which keys were introduced, so the root's alone are followed."""
    told = read_trusted(trusted)
    if lanes.keys() != set(LANES):
        raise JournalRefused(LANE)
    found = Following(told).upto(lanes, told)
    for name in LANES:
        if lanes[name].read(1):
            raise JournalRefused(FORK, name, told.marks[name].entries)
    return found


@dataclass
class _Held:
    """What `follow` gives back of the entries a lane's checks passed."""

    start: Object | None = None
    operations: dict[str, Operation] = field(default_factory=dict)
    acknowledged: list[Object] = field(default_factory=list)

    def take(self, entry: Object) -> None:
        kind, name, payload = entry["type"], entry["operation"], entry["payload"]
        if kind == START:
            self.start = payload
        elif kind == ACKNOWLEDGED:
            self.acknowledged.append(payload)
        elif kind == INTENT:
            self.operations.setdefault(name, Operation(name, intent_digest(entry), payload))
        elif kind != SEAL:
            before = self.operations[name]
            self.operations[name] = Operation(
                name,
                before.intent,
                before.payload,
                kind,
                payload.get("witness", ""),
                payload.get("seq", 0),
            )
