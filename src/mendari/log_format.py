# SPDX-License-Identifier: Apache-2.0
"""`mendari.log/1`: the log's format and its verifier (ADR-0039, `docs/spec/log.md`).

Every algorithm of the specification's sections 3 to 10, and only those: canonical JSON, the
chain's event hash, leaves, the Merkle tree and its proofs, signed heads, keys and their
introductions, tiles and bundles, receipts, a client's state, a whole log from an export
directory, an organization's stream, and a registry pull. The page is normative: where this
module and it disagree, one of them has a bug, and the vectors (`tests/vectors/log/`) say which.

- **A failure is one code.** Each check raises `LogRefused` with a code of section 11 and, where
  the specification names a place, the leaf's index or the head's size (`at`). It never repeats
  what it was given. The checks run in the order the page writes them, so one input gives one
  code. What a client is served (`client_head`, `client_export`, `verify_pull`) gives an
  `Outcome` instead: the state after it, and the code where something was wrong.
- **What a verifier requires comes from its trust entry, never from what it is sent**: every key
  of the entry in force signs, and a line by one of them that fails is refused beside a good one.
- **It opens no path or address and reads no clock.** A caller gives the time, the bytes
  (or opens the export's files) and the proofs.
- **It stands alone**, as `release_format.py` does: the standard library and pyca/cryptography,
  nothing of Mendari (an import contract holds it to that).

It keeps the shape of the gate code, so that its tests are measured by mutation
(`scripts/check_mutants.py`).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from typing import IO, Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey, MLDSA65PublicKey

# The codes (section 11), each the lower case of its name.
MALFORMED = "malformed"
TOO_LARGE = "too_large"
ORIGIN = "origin"
MISSING_SIGNATURE = "missing_signature"
SIGNATURE = "signature"
KEYS = "keys"
LEAF = "leaf"
EVENT_HASH = "event_hash"
ANSWER = "answer"
ARTIFACT = "artifact"
INCLUSION = "inclusion"
CONSISTENCY = "consistency"
FORK = "fork"
ROLLED_BACK = "rolled_back"
STALE_EXPORT = "stale_export"
TIME = "time"
STALE = "stale"
BRIDGE = "bridge"
CHAIN = "chain"
ORDER = "order"
ORG_WALK = "org_walk"
TILES = "tiles"
RECALLS = "recalls"
RECALLED = "recalled"
PENDING = "pending"

# The kinds of log, and the label of each one's event leaves (section 5).
ENGINE_LOG = "engine"
REGISTRY_LOG = "registry"
EVENT_LABELS = {ENGINE_LOG: "mendari.log-leaf/1", REGISTRY_LOG: "mendari.registry-log-leaf/1"}
BRIDGE_LABEL = "mendari.log-bridge/1"
KEY_LEAF_LABEL = "mendari.log-key-leaf/1"
ENTRY_LABEL = "mendari.log-entry/1"  # of a trust entry's hash (7.4)

KEYS_FORMAT = "mendari.log-keys/1"
INTRODUCTION_FORMAT = "mendari.log-key/1"
ROOT_FORMAT = "mendari.log-root/1"
RECEIPT_FORMAT = "mendari.log-receipt/1"
RECALLS_FORMAT = "mendari.registry-recalls/1"
ANSWER_LABEL = "mendari.answer/1"
RECALLS_LABEL = "mendari.recalls/1"

# A key's algorithm, as Mendari's key ids name it (ADR-0035), and what its C2SP key id and its
# verifier key hold for it (sections 7.2 and 7.3).
ED25519_KEY = "ed25519"
ML_DSA_65_KEY = "mldsa65"
ED25519_TYPE = b"\x01"
ML_DSA_65_TYPE = b"mendari-mldsa65\n"
ML_DSA_65_PREFIX = "mendari-mldsa65:"
PUBLIC_BYTES = {ED25519_KEY: 32, ML_DSA_65_KEY: 1952}
HINT_BYTES = 4

# The caps (section 11).
MAX_TEXT_BYTES = 255
MAX_ENTRY_BYTES = 1024
MAX_KEY_LEAF_BYTES = 16_448
MAX_INCLUSION_HASHES = 63
MAX_CONSISTENCY_HASHES = 64
MAX_NOTE_BYTES = 16 * 1024
MAX_HEAD_LINE_BYTES = 128 * 1024  # of `heads.jsonl`: a note each of whose bytes is escaped fits
MAX_SIGNATURES = 4
MAX_RECEIPT_BYTES = 32 * 1024
MAX_KEYS_BYTES = 4 * 1024 * 1024
MAX_ENTRY_KEYS = 2
MAX_INTRODUCTIONS = 256  # in a log's life (7.4)
MAX_RECALLS_BYTES = 16 * 1024 * 1024
MAX_DEPTH = 256  # how deep JSON's arrays and objects nest (section 3)
MAX_WHOLE = 2**63 - 1

HASH_BYTES = 32
NONCE_BYTES = 16
SALT_BYTES = 32
TILE_WIDTH = 256
TILE_HEIGHT = 8

# Milliseconds: how far ahead of its own clock a signer signs (section 7.1) and a verifier
# accepts (10.3), how often a client checks the export, and how old a registry's head may be: the
# most, which is the default, and the least a site may set (10.6).
SIGNER_AHEAD_MS = 300_000
CLOCK_AHEAD_MS = 600_000
EXPORT_EVERY_MS = 3_600_000
MAX_HEAD_AGE_MS = 21_600_000
MIN_HEAD_AGE_MS = 300_000

# The answers a caller can check (section 9.3), the first of them the decision itself.
ROUTES = (
    "POST /api/agents/{namespace}/{name}/decide",
    "POST /api/agents/{namespace}/{name}/fhir/decide",
    "POST /api/smart/decide",
)
NOT_DECIDED = frozenset({"outputs", "notice", "receipt", "replay"})

DECISION_CREATED = "decision.created"
AGENT_PUBLISHED = "agent.published"
AGENT_YANKED = "agent.yanked"

_UNIT = "\x1f"
_NO_HASH = "0" * 64  # a chain's, before its first event
# Ed25519 (7.2): the field's prime, and `y` of each of the 8 points whose order divides 8, two of
# which share each of the last three. A test derives them from the curve's arithmetic.
_FIELD = 2**255 - 19
_SMALL_ORDER = frozenset(
    {
        1,
        _FIELD - 1,
        0,
        0x7A03AC9277FDC74EC6CC392CFA53202A0F67100D760B3CBA4FD84D3D706A17C7,
        0x05FC536D880238B13933C6D305ACDFD5F098EFF289F4C345B027B2C28F95E826,
    }
)
_MONTH_DAYS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_DAYS_TO_1970 = 719_162  # from 0001-01-01, in the proleptic Gregorian calendar
_TIME = re.compile(
    r"\A([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})\.([0-9]{3})\+00:00\Z"
)
_WHOLE = re.compile(r"\A(?:0|[1-9][0-9]{0,18})\Z")
_HEX_HASH = re.compile(r"\A[0-9a-f]{64}\Z")
_ORIGIN = re.compile(r"\A(?!mendari\.)[!-*,-~]+\Z")
_SIGNATURE_LINE = re.compile("\\A\N{EM DASH} ([^\x00-\x20+\x7f]+) ([A-Za-z0-9+/=]+)\\Z")
_VERSION = re.compile(
    r"\A[a-z0-9][a-z0-9-]{0,62}/[a-z0-9][a-z0-9-]{0,62}"
    r"@(?=.{1,64}\Z)[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?\Z"
)

_KEYS_MEMBERS = frozenset({"format", "origin", "kind", "root", "introductions"})
_ROOT_MEMBERS = frozenset({"from", "keys"})
_RECEIPT_MEMBERS = frozenset({"format", "origin", "index", "leaf", "proof", "head"})
_RECEIPT_MAY_HOLD = frozenset({"event", "answer"})
_PENDING_MEMBERS = frozenset({"format", "status", "origin", "subject", "event_hash", "url"})
_PENDING_MAY_HOLD = frozenset({"answer"})
_EVENT_MEMBERS = frozenset({"payload"})
_ANSWER_MEMBERS = frozenset({"salt"})
_HEAD_MEMBERS = frozenset({"note"})
_RECALLS_MEMBERS = frozenset({"format", "origin", "size", "recalls"})
_RECALL_MEMBERS = frozenset({"version", "index", "event_hash"})
_NONE_MORE: frozenset[str] = frozenset()


class LogRefused(ValueError):
    """What was given is not what the log's format allows, or not what its trusted keys, its tree
    or its chain hold: `code` is one of section 11's, `at` the leaf's index or the head's size
    where it applies. The message repeats nothing that was given."""

    def __init__(self, code: str, at: int | None = None):
        super().__init__(code if at is None else f"{code} at {at}")
        self.code = code
        self.at = at


# -- canonical JSON (section 3) -------------------------------------------------------------------


@dataclass(frozen=True)
class Number:
    """A JSON number as it was received: its lexeme, never parsed and printed again."""

    lexeme: str


def _utf8(text: str, code: str) -> bytes:
    """`text(s)` of section 2: UTF-8 with no U+0000, or `code`."""
    try:
        data = text.encode()
    except UnicodeEncodeError:
        raise LogRefused(code) from None
    if b"\0" in data:
        raise LogRefused(code)
    return data


def _capped(text: str, cap: int) -> None:
    """`text(s)` of at most `cap` bytes: `too_large` past them, whatever it holds."""
    if _well_formed(text) and len(text.encode()) > cap:
        raise LogRefused(TOO_LARGE)
    _utf8(text, MALFORMED)


def _not_json() -> Any:
    """`NaN` and the infinities, which Python's parser would take: `parsed` says `malformed`."""
    raise ValueError


def _members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object's members, each key once: `parsed` says `malformed`."""
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError
    return members


def _check_json(value: Any) -> None:
    """No text of `value` holds a lone surrogate, and it nests no deeper than `MAX_DEPTH`."""
    level, depth = [value], 0
    while level:
        if depth == MAX_DEPTH and any(isinstance(held, dict | list) for held in level):
            raise LogRefused(MALFORMED)
        inner: list[Any] = []
        for held in level:
            if isinstance(held, str) and not _well_formed(held):
                raise LogRefused(MALFORMED)
            if isinstance(held, dict):
                inner.extend(held)
                inner.extend(held.values())
            if isinstance(held, list):
                inner.extend(held)
        level, depth = inner, depth + 1


def leaf_text(text: str) -> bool:
    """Whether a leaf's text field (section 5.1: a subject, a kind, an organization) can hold
    `text`: UTF-8 with no U+0000 (`text(s)` of section 2), at most `MAX_TEXT_BYTES` bytes. Where
    an id comes in, the engine refuses one that is not (`tenancy.fits`): no leaf of it could be
    made, and the log would stop for good at its event."""
    try:
        data = text.encode()
    except UnicodeEncodeError:  # a lone surrogate: no UTF-8 holds it
        return False
    return b"\0" not in data and len(data) <= MAX_TEXT_BYTES


def _well_formed(text: str) -> bool:
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True


def parsed(data: bytes) -> Any:
    """The JSON value `data` holds, each number a `Number`."""
    try:
        value = json.loads(
            data.decode(),
            parse_int=Number,
            parse_float=Number,
            parse_constant=lambda _: _not_json(),
            object_pairs_hook=lambda pairs: _members(pairs),
        )
    except (ValueError, RecursionError):
        raise LogRefused(MALFORMED) from None
    _check_json(value)
    return value


def written(value: Any) -> str:
    """The canonical text of a value `parsed` gave."""
    if isinstance(value, Number):
        return value.lexeme
    parts = []
    if isinstance(value, dict):
        for key in sorted(value):
            parts.append(json.dumps(key) + ":" + written(value[key]))
        return "{" + ",".join(parts) + "}"
    if isinstance(value, list):
        for item in value:
            parts.append(written(item))
        return "[" + ",".join(parts) + "]"
    return json.dumps(value)


def canonical(data: bytes) -> str:
    """The canonical text of the JSON text `data`."""
    return written(parsed(data))


# What the formats' members hold, each refused as `malformed` in another form.


def _object(value: Any, must: frozenset[str], may: frozenset[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or not must <= set(value) <= must | may:
        raise LogRefused(MALFORMED)
    return value


def _member(value: Any, name: str) -> Any:
    """One member of an object, where each is read in its turn."""
    if not isinstance(value, dict) or name not in value:
        raise LogRefused(MALFORMED)
    return value[name]


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise LogRefused(MALFORMED)
    return value


def _list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise LogRefused(MALFORMED)
    return value


def _whole(text: str, least: int) -> int:
    """A whole number in decimal: no sign, no leading zero, from `least` to 2^63 - 1."""
    if _WHOLE.match(text) is None or not least <= int(text) <= MAX_WHOLE:
        raise LogRefused(MALFORMED)
    return int(text)


def _count(value: Any, least: int) -> int:
    """A whole number written as a JSON number."""
    if not isinstance(value, Number):
        raise LogRefused(MALFORMED)
    return _whole(value.lexeme, least)


def _hex_hash(value: Any) -> str:
    if _HEX_HASH.match(_text(value)) is None:
        raise LogRefused(MALFORMED)
    return str(value)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _unb64(value: Any) -> bytes:
    """The bytes `value` writes in base64, only as an encoder writes them."""
    text = _text(value)
    try:
        data = base64.b64decode(text)
    except ValueError:
        raise LogRefused(MALFORMED) from None
    if _b64(data) != text:
        raise LogRefused(MALFORMED)
    return data


def _hash(value: Any) -> bytes:
    data = _unb64(value)
    if len(data) != HASH_BYTES:
        raise LogRefused(MALFORMED)
    return data


def read_salt(value: Any) -> bytes:
    """An answer's salt: 32 bytes in base64url with no padding."""
    text = _text(value)
    try:
        salt = base64.urlsafe_b64decode(text + "=")
    except ValueError:
        raise LogRefused(MALFORMED) from None
    if len(salt) != SALT_BYTES or base64.urlsafe_b64encode(salt).decode() != text + "=":
        raise LogRefused(MALFORMED)
    return salt


# -- the chain (section 4) ------------------------------------------------------------------------


def event_hash(prev_hash: str, subject: str, kind: str, payload: str, time: str) -> str:
    """The chain's hash of an event, in hex."""
    joined = _UNIT.join((prev_hash, subject, kind, payload, time))
    return hashlib.sha256(_utf8(joined, MALFORMED)).hexdigest()


def stream_key(log: str, payload: Any, subject: str) -> str:
    """The stream an event is in, from its payload (as `parsed` gave it) and its subject: on an
    engine's log its organization, on a registry's the namespace it is about; the empty string
    for the deployment's, or the registry's, own."""
    if not isinstance(payload, dict):
        raise LogRefused(MALFORMED)
    if log == ENGINE_LOG:
        org = payload.get("org")
        return "" if org is None else _text(org)
    namespace, agent = payload.get("namespace"), payload.get("agent")
    if isinstance(namespace, str):
        return namespace
    if isinstance(agent, str):
        return agent.partition("/")[0]
    if subject.startswith("namespace:"):
        return subject.removeprefix("namespace:")
    return ""


def _month_days(year: int, month: int) -> int:
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    return 29 if leap and month == 2 else _MONTH_DAYS[month - 1]


def ms(time: str) -> int:
    """A leaf's time as Unix milliseconds (section 7.1), or `time` in any other form."""
    found = _TIME.match(time)
    if found is None:
        raise LogRefused(TIME)
    year, month, day, hour, minute, second, milli = [int(part) for part in found.groups()]
    if year < 1 or not 1 <= month <= 12 or not 1 <= day <= _month_days(year, month):
        raise LogRefused(TIME)
    if hour > 23 or minute > 59 or second > 59:
        raise LogRefused(TIME)
    before = year - 1
    days = before * 365 + before // 4 - before // 100 + before // 400 - _DAYS_TO_1970
    days += sum(_month_days(year, earlier) for earlier in range(1, month)) + day - 1
    return (((days * 24 + hour) * 60 + minute) * 60 + second) * 1000 + milli


# -- leaves (section 5) ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EventLeaf:
    """An event of the chain, as a leaf of the log of kind `log` (5.1, 5.4): the hashes in hex."""

    log: str
    seq: int
    time: str
    org: str
    subject: str
    kind: str
    org_prev: int
    prev_hash: str
    event_hash: str
    nonce: bytes


@dataclass(frozen=True)
class Bridge:
    """Leaf 0: the chain's last event when the log was opened (5.2), its hash in hex."""

    origin: str
    seq: int
    time: str
    head_hash: str


@dataclass(frozen=True)
class KeyLeaf:
    """A key's introduction, the whole signed note, as a leaf (5.3)."""

    introduction: str


def _framed(data: bytes) -> bytes:
    return len(data).to_bytes(4) + data


def _leaf_text(text: str) -> bytes:
    data = _utf8(text, LEAF)
    if len(data) > MAX_TEXT_BYTES:
        raise LogRefused(LEAF)
    return _framed(data)


def _leaf_u64(number: int) -> bytes:
    if not 0 <= number < 2**64:
        raise LogRefused(LEAF)
    return number.to_bytes(8)


def _leaf_hash(text: str) -> bytes:
    if _HEX_HASH.match(text) is None:
        raise LogRefused(LEAF)
    return bytes.fromhex(text)


def _check_unsplit(leaf: EventLeaf) -> None:
    """Neither the subject nor the kind holds U+001F, which the chain's hash puts between them: one
    `event_hash` would fit two events."""
    if _UNIT in leaf.subject or _UNIT in leaf.kind:
        raise LogRefused(LEAF)


def encoded(leaf: EventLeaf | Bridge | KeyLeaf) -> bytes:
    """A leaf's entry, or `leaf` where a field has another form or is past its cap."""
    if isinstance(leaf, KeyLeaf):
        entry = _leaf_text(KEY_LEAF_LABEL) + _framed(_utf8(leaf.introduction, LEAF))
        if len(entry) > MAX_KEY_LEAF_BYTES:
            raise LogRefused(LEAF)
        return entry
    if isinstance(leaf, Bridge):
        return (
            _leaf_text(BRIDGE_LABEL)
            + _leaf_text(leaf.origin)
            + _leaf_u64(leaf.seq)
            + _leaf_text(leaf.time)
            + _leaf_hash(leaf.head_hash)
        )
    _check_unsplit(leaf)
    entry = (
        _leaf_text(EVENT_LABELS[leaf.log])
        + _leaf_u64(leaf.seq)
        + _leaf_text(leaf.time)
        + _leaf_text(leaf.org)
        + _leaf_text(leaf.subject)
        + _leaf_text(leaf.kind)
        + _leaf_u64(leaf.org_prev)
        + _leaf_hash(leaf.prev_hash)
        + _leaf_hash(leaf.event_hash)
        + leaf.nonce
    )
    if len(leaf.nonce) != NONCE_BYTES or len(entry) > MAX_ENTRY_BYTES:
        raise LogRefused(LEAF)
    return entry


def _taken(data: bytes, start: int, length: int) -> tuple[bytes, int]:
    """`length` bytes of an entry from `start`, and where the next field starts."""
    end = start + length
    if end > len(data):
        raise LogRefused(LEAF)
    return data[start:end], end


def _taken_text(data: bytes, start: int, cap: int) -> tuple[str, int]:
    length, start = _taken(data, start, 4)
    if int.from_bytes(length) > cap:
        raise LogRefused(LEAF)
    held, end = _taken(data, start, int.from_bytes(length))
    try:
        text = held.decode()
    except UnicodeDecodeError:
        raise LogRefused(LEAF) from None
    if "\0" in text:
        raise LogRefused(LEAF)
    return text, end


def _taken_u64(data: bytes, start: int) -> tuple[int, int]:
    held, end = _taken(data, start, 8)
    return int.from_bytes(held), end


def decoded(entry: bytes, log: str) -> EventLeaf | Bridge | KeyLeaf:
    """The leaf `entry` holds in a log of kind `log`, or `leaf`: another label, a field past its
    cap or cut short, U+001F in a subject or a kind, or bytes left over."""
    label, at = _taken_text(entry, 0, MAX_TEXT_BYTES)
    leaf: EventLeaf | Bridge | KeyLeaf
    cap = MAX_ENTRY_BYTES
    if label == KEY_LEAF_LABEL:
        cap = MAX_KEY_LEAF_BYTES
        introduction, at = _taken_text(entry, at, cap)
        leaf = KeyLeaf(introduction)
    elif label == BRIDGE_LABEL:
        origin, at = _taken_text(entry, at, MAX_TEXT_BYTES)
        seq, at = _taken_u64(entry, at)
        time, at = _taken_text(entry, at, MAX_TEXT_BYTES)
        head_hash, at = _taken(entry, at, HASH_BYTES)
        leaf = Bridge(origin, seq, time, head_hash.hex())
    elif label == EVENT_LABELS[log]:
        seq, at = _taken_u64(entry, at)
        time, at = _taken_text(entry, at, MAX_TEXT_BYTES)
        org, at = _taken_text(entry, at, MAX_TEXT_BYTES)
        subject, at = _taken_text(entry, at, MAX_TEXT_BYTES)
        kind, at = _taken_text(entry, at, MAX_TEXT_BYTES)
        org_prev, at = _taken_u64(entry, at)
        prev_hash, at = _taken(entry, at, HASH_BYTES)
        hashed, at = _taken(entry, at, HASH_BYTES)
        nonce, at = _taken(entry, at, NONCE_BYTES)
        leaf = EventLeaf(
            log, seq, time, org, subject, kind, org_prev, prev_hash.hex(), hashed.hex(), nonce
        )
        _check_unsplit(leaf)
    else:
        raise LogRefused(LEAF)
    if at != len(entry) or at > cap:
        raise LogRefused(LEAF)
    return leaf


# -- the tree (section 6) -------------------------------------------------------------------------


def leaf_hash(entry: bytes) -> bytes:
    return hashlib.sha256(b"\x00" + entry).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + left + right).digest()


def tree_levels(hashes: Sequence[bytes]) -> list[list[bytes]]:
    """The complete subtrees over the leaf hashes: level 0 the hashes, and each level above the
    nodes over two whole nodes of the one below."""
    levels = [list(hashes)]
    while len(levels[-1]) > 1:
        below = levels[-1]
        pairs = range(0, len(below) - 1, 2)
        levels.append([node_hash(below[left], below[left + 1]) for left in pairs])
    return levels


def _subtree(levels: Sequence[Sequence[bytes]], start: int, size: int) -> bytes:
    """`MTH` of the `size` leaves from `start`, where a subtree of the tree starts at `start`: its
    whole subtrees, one for each bit of `size`, the smallest (the last) first."""
    end = start + size
    heights = [height for height in range(size.bit_length()) if size >> height & 1]
    nodes = [levels[height][(end >> height) - 1] for height in heights]
    root = nodes[0]
    for node in nodes[1:]:
        root = node_hash(node, root)
    return root


def _trailing_zeros(number: int) -> int:
    """How many times a whole number from 1 halves before it is odd."""
    return (number ^ (number - 1)).bit_length() - 1


def _split(size: int) -> int:
    """The largest power of two smaller than `size`."""
    return 1 << ((size - 1).bit_length() - 1)


def root_at(levels: Sequence[Sequence[bytes]], size: int) -> bytes:
    """The root of the tree's first `size` leaves."""
    return _subtree(levels, 0, size)


def inclusion_proof(levels: Sequence[Sequence[bytes]], index: int, size: int) -> list[bytes]:
    """RFC 9162 section 2.1.3.1: the proof that leaf `index` is in the tree of `size`."""
    start, end = 0, size
    proof: list[bytes] = []
    while end - start > 1:
        middle = start + _split(end - start)
        if index < middle:
            proof.append(_subtree(levels, middle, end - middle))
            end = middle
        else:
            proof.append(_subtree(levels, start, middle - start))
            start = middle
    return proof[::-1]


def consistency_proof(levels: Sequence[Sequence[bytes]], first: int, second: int) -> list[bytes]:
    """RFC 9162 section 2.1.4.1: the proof that the tree of `first` starts the one of `second`."""
    start, end = 0, second
    proof: list[bytes] = []
    while end != first:
        middle = start + _split(end - start)
        if first <= middle:
            proof.append(_subtree(levels, middle, end - middle))
            end = middle
        else:
            proof.append(_subtree(levels, start, middle - start))
            start = middle
    if start:
        proof.append(_subtree(levels, start, end - start))
    return proof[::-1]


def verify_inclusion(
    index: int, size: int, leaf: bytes, proof: Sequence[bytes], root: bytes
) -> None:
    """Leaf hash `leaf` is at `index` of the tree of `size` with that root (6.3), or
    `inclusion`."""
    if len(proof) > MAX_INCLUSION_HASHES:
        raise LogRefused(TOO_LARGE, index)
    if not 0 <= index < size or any([len(held) != HASH_BYTES for held in proof]):
        raise LogRefused(INCLUSION, index)
    fn, sn, r = index, size - 1, leaf
    for p in proof:
        if sn == 0:
            raise LogRefused(INCLUSION, index)
        if fn % 2 == 1 or fn == sn:
            r = node_hash(p, r)
            shift = _trailing_zeros(fn)  # until `fn` is odd: it is not 0, as `sn` is not
            fn, sn = fn >> shift, sn >> shift
        else:
            r = node_hash(r, p)
        fn, sn = fn >> 1, sn >> 1
    if sn != 0 or r != root:
        raise LogRefused(INCLUSION, index)


def _roots_shown(
    first: int, second: int, proof: Sequence[bytes], first_root: bytes
) -> tuple[bytes, ...]:
    """The roots of the trees of `first` and of `second` leaves that a proof between them leads to
    (6.4, steps 2 to 6), or nothing where it is of another length than such a proof. A hash of
    another length is refused: a byte moved between two that are hashed side by side would lead
    to the larger root from another smaller one, and so make a fork of nothing."""
    if not 0 < first < second or not proof:
        return ()
    if any([len(held) != HASH_BYTES for held in proof]):
        return ()
    hashes = list(proof)
    if first & (first - 1) == 0:
        hashes.insert(0, first_root)
    shift = _trailing_zeros(first)  # while `fn`, which is `first - 1`, is odd
    fn, sn = (first - 1) >> shift, (second - 1) >> shift
    fr = sr = hashes[0]
    for c in hashes[1:]:
        if sn == 0:
            return ()
        if fn % 2 == 1 or fn == sn:
            fr, sr = node_hash(c, fr), node_hash(c, sr)
            shift = _trailing_zeros(fn)  # until `fn` is odd: it is not 0, as `sn` is not
            fn, sn = fn >> shift, sn >> shift
        else:
            sr = node_hash(sr, c)
        fn, sn = fn >> 1, sn >> 1
    return (fr, sr) if sn == 0 else ()


def verify_consistency(
    first: int, second: int, proof: Sequence[bytes], first_root: bytes, second_root: bytes
) -> None:
    """The tree of `first` leaves starts the tree of `second` (6.4), or `consistency`."""
    if len(proof) > MAX_CONSISTENCY_HASHES:
        raise LogRefused(TOO_LARGE, second)
    if first == second and not proof and first_root == second_root:
        return
    if _roots_shown(first, second, proof, first_root) != (first_root, second_root):
        raise LogRefused(CONSISTENCY, second)


# -- keys and notes (sections 7.2 and 7.3) --------------------------------------------------------


@dataclass(frozen=True)
class VerifierKey:
    """A public key under its name, which is the origin it signs for."""

    name: str
    algorithm: str
    public: bytes


@dataclass(frozen=True)
class Signature:
    """One signature line of a note: the key's name, its key id (a hint) and the signature."""

    name: str
    hint: bytes
    signature: bytes


@dataclass(frozen=True)
class Note:
    """A signed note: its text, the bytes signed, and its signature lines."""

    text: str
    signatures: tuple[Signature, ...]


def _checked_origin(origin: str) -> str:
    """An origin within its cap (`too_large`) and in its form (7.1), or `malformed`."""
    _capped(origin, MAX_TEXT_BYTES)
    if _ORIGIN.match(origin) is None:
        raise LogRefused(MALFORMED)
    return origin


def key_hint(key: VerifierKey) -> bytes:
    """A key's C2SP key id: 4 bytes that say which key a line is by, and prove nothing."""
    named = ED25519_TYPE if key.algorithm == ED25519_KEY else ML_DSA_65_TYPE
    return hashlib.sha256(key.name.encode() + b"\n" + named + key.public).digest()[:HINT_BYTES]


def key_text(key: VerifierKey) -> str:
    """A verifier key as a string (7.3)."""
    if key.algorithm == ED25519_KEY:
        return f"{key.name}+{key_hint(key).hex()}+{_b64(ED25519_TYPE + key.public)}"
    return f"{key.name}+{key_hint(key).hex()}+{ML_DSA_65_PREFIX}{_b64(key.public)}"


def read_key(value: Any) -> VerifierKey:
    """The verifier key a string writes: only as `key_text` writes it."""
    text = _text(value)
    parts = text.split("+", 2)
    if len(parts) != 3:
        raise LogRefused(MALFORMED)
    name, held = _checked_origin(parts[0]), parts[2]
    if held.startswith(ML_DSA_65_PREFIX):
        public = _unb64(held.removeprefix(ML_DSA_65_PREFIX))
        key = VerifierKey(name, ML_DSA_65_KEY, public)
    else:
        key = VerifierKey(name, ED25519_KEY, _unb64(held).removeprefix(ED25519_TYPE))
    if len(key.public) != PUBLIC_BYTES[key.algorithm] or key_text(key) != text:
        raise LogRefused(MALFORMED)
    return key


def mendari_key_id(key: VerifierKey) -> str:
    """Mendari's id of a key, which names its algorithm (ADR-0035)."""
    return f"{key.algorithm}:{hashlib.sha256(key.public).hexdigest()[:16]}"


def public_of(name: str, private: Ed25519PrivateKey | MLDSA65PrivateKey) -> VerifierKey:
    """The verifier key of a signer's key, under `name`."""
    algorithm = ED25519_KEY if isinstance(private, Ed25519PrivateKey) else ML_DSA_65_KEY
    return VerifierKey(name, algorithm, private.public_key().public_bytes_raw())


def read_note(note: str) -> Note:
    """A note's text and its signature lines, or `malformed`; `too_large` past a cap, the lines
    counted before the last is seen to be ended."""
    _capped(note, MAX_NOTE_BYTES)
    text, blank, signed_by = note.rpartition("\n\n")
    if not blank:
        raise LogRefused(MALFORMED)
    lines = signed_by.removesuffix("\n").split("\n")
    if len(lines) > MAX_SIGNATURES:
        raise LogRefused(TOO_LARGE)
    if not signed_by.endswith("\n"):
        raise LogRefused(MALFORMED)
    return Note(text + "\n", tuple([_read_signature(line) for line in lines]))


def _read_signature(line: str) -> Signature:
    found = _SIGNATURE_LINE.match(line)
    if found is None:
        raise LogRefused(MALFORMED)
    held = _unb64(found[2])
    if len(held) <= HINT_BYTES:
        raise LogRefused(MALFORMED)
    return Signature(found[1], held[:HINT_BYTES], held[HINT_BYTES:])


def signature_line(key: VerifierKey, signature: bytes) -> str:
    return f"\N{EM DASH} {key.name} {_b64(key_hint(key) + signature)}\n"


def signed(text: str, name: str, signers: Iterable[Ed25519PrivateKey | MLDSA65PrivateKey]) -> str:
    """The note of `text` with a line by each signer, under the key name `name`."""
    lines = [signature_line(public_of(name, key), key.sign(text.encode())) for key in signers]
    return text + "\n" + "".join(lines)


def _sound(data: bytes) -> bool:
    """Whether the first 32 bytes, a key's or a signature's, are a point's canonical encoding and
    the point is not of small order (7.2). `x` is 0 only where `y` is 1 or -1, so the sign bit of
    an `x` of 0 needs no look of its own. Whether there is such a point is OpenSSL's to say."""
    y = int.from_bytes(data, "little") % 2**255
    return y < _FIELD and y not in _SMALL_ORDER


def _verifies(key: VerifierKey, signature: bytes, text: str) -> bool:
    """Whether the signature is the key's. OpenSSL checks Ed25519's equation without the cofactor,
    the bytes of `R` and `S < L`; it takes the points that `_sound` refuses."""
    if key.algorithm == ED25519_KEY and not (_sound(key.public) and _sound(signature)):
        return False
    try:
        if key.algorithm == ED25519_KEY:
            Ed25519PublicKey.from_public_bytes(key.public).verify(signature, text.encode())
        else:
            MLDSA65PublicKey.from_public_bytes(key.public).verify(signature, text.encode())
    except InvalidSignature:
        return False
    return True


def _check_signed(note: Note, keys: Sequence[VerifierKey], at: int | None) -> None:
    """Every one of `keys` signed the note (`missing_signature`), and no line by one of them
    fails (`signature`); a line by any other key is ignored (7.5)."""
    lines = [
        (key, line.signature)
        for key in keys
        for line in note.signatures
        if (line.name, line.hint) == (key.name, key_hint(key))
    ]
    if {key for key, _ in lines} != set(keys):
        raise LogRefused(MISSING_SIGNATURE, at)
    if not all(_verifies(key, signature, note.text) for key, signature in lines):
        raise LogRefused(SIGNATURE, at)


# -- heads (section 7.1) --------------------------------------------------------------------------


@dataclass(frozen=True)
class Head:
    """What a head says: the tree's size and root, its time, and on a registry's log the hash of
    its recalled versions."""

    origin: str
    size: int
    root: bytes
    time: int
    recalls: bytes | None = None


def head_text(head: Head) -> str:
    text = f"{head.origin}\n{head.size}\n{_b64(head.root)}\ntime {head.time}\n"
    return text if head.recalls is None else f"{text}recalls {_b64(head.recalls)}\n"


def _lines(text: str, count: int) -> list[str]:
    """The `count` lines of a note's text, each ended, or `malformed`."""
    lines = text.split("\n")
    if len(lines) != count + 1:
        raise LogRefused(MALFORMED)
    return lines


def _named(line: str, name: str) -> str:
    """What a line `<name> <value>` says, or `malformed`."""
    if not line.startswith(name + " "):
        raise LogRefused(MALFORMED)
    return line.removeprefix(name + " ")


def read_head(text: str, log: str) -> Head:
    """The head a note's text says, on a log of kind `log`."""
    registry = log == REGISTRY_LOG
    lines = _lines(text, 5 if registry else 4)
    return Head(
        _checked_origin(lines[0]),
        _whole(lines[1], 1),
        _hash(lines[2]),
        _whole(_named(lines[3], "time"), 0),
        _hash(_named(lines[4], "recalls")) if registry else None,
    )


def head_time(clock: int, newest: int | None, previous: int | None) -> int:
    """The time a signer gives a head: the latest of its clock, the newest event leaf the head
    covers and the previous committed head (`None`: there is none)."""
    return max(time for time in (clock, newest, previous) if time is not None)


def signer_holds(time: int, clock: int) -> bool:
    """Whether a signer signs nothing: the head's time is too far past its own clock."""
    return time > clock + SIGNER_AHEAD_MS


def heartbeat_allowed(time: int, previous: int) -> bool:
    """Whether a head of the previous one's size may be signed: only at a later time."""
    return time > previous


# -- trust (section 7.4) --------------------------------------------------------------------------


@dataclass(frozen=True)
class TrustEntry:
    """What a verifier holds of an origin: the kind of its log, the tree size the entry governs
    from, and its keys, one an algorithm, in the order of their algorithms' names."""

    origin: str
    kind: str
    start: int
    keys: tuple[VerifierKey, ...]


@dataclass(frozen=True)
class Introduction:
    """A new key of an origin, from a tree size on, the hash of the trust entry it was made against,
    and the note that introduces it: its text, which is what was signed, and the whole of it."""

    origin: str
    start: int
    after: bytes
    key: VerifierKey
    time: int
    text: str
    note: str


@dataclass(frozen=True)
class LogKeys:
    """A `mendari.log-keys/1` document, checked against a trust entry."""

    origin: str
    kind: str
    root: TrustEntry
    introductions: tuple[Introduction, ...]


def _sorted_keys(keys: Iterable[VerifierKey]) -> tuple[VerifierKey, ...]:
    return tuple(sorted(keys, key=lambda key: key.algorithm))


def _key_of(origin: str, value: Any) -> VerifierKey:
    """A verifier key written as a string, whose name is the origin."""
    key = read_key(value)
    if key.name != origin:
        raise LogRefused(MALFORMED)
    return key


def _entry_read(origin: str, kind: str, start: int, keys: Sequence[Any]) -> TrustEntry:
    """The root entry something served says, its verifier keys written as strings."""
    if kind not in EVENT_LABELS or not 1 <= start <= MAX_WHOLE:
        raise LogRefused(MALFORMED)
    if len(keys) > MAX_ENTRY_KEYS:
        raise LogRefused(TOO_LARGE)
    held = _sorted_keys([_key_of(origin, key) for key in keys])
    if not held or len({key.algorithm for key in held}) != len(held):
        raise LogRefused(MALFORMED)
    return TrustEntry(origin, kind, start, held)


def trust_entry(origin: str, kind: str, start: int, keys: Sequence[Any]) -> TrustEntry:
    """The trust entry a verifier is configured with, its verifier keys written as strings. One in
    another form is a mistake of the configuration, with no code (7.4): `ValueError`."""
    try:
        return _entry_read(origin, kind, start, keys)
    except LogRefused:
        raise ValueError("a trust entry that is not in its form") from None


def entry_hash(entry: TrustEntry) -> bytes:
    """The hash of a trust entry, by which an introduction says which one it was made against."""
    named = [ENTRY_LABEL, entry.origin, entry.kind]
    said = b"".join([_framed(text.encode()) for text in named])
    counted = entry.start.to_bytes(8) + len(entry.keys).to_bytes(4)
    keys = b"".join([_framed(key_text(key).encode()) for key in entry.keys])
    return hashlib.sha256(said + counted + keys).digest()


def introduction_text(entry: TrustEntry, start: int, key: VerifierKey, time: int) -> str:
    """What the introduction of `key` from `start` on says, made against `entry`."""
    made = f"{INTRODUCTION_FORMAT}\n{entry.origin}\nfrom {start}\nafter {_b64(entry_hash(entry))}\n"
    return f"{made}{key_text(key)}\ntime {time}\n"


def read_introduction(note: str) -> Introduction:
    """What an introduction's note says; its signatures are `introduced`'s to check."""
    text = read_note(note).text
    lines = _lines(text, 6)
    if lines[0] != INTRODUCTION_FORMAT:
        raise LogRefused(MALFORMED)
    origin, start = _checked_origin(lines[1]), _whole(_named(lines[2], "from"), 1)
    after = _hash(_named(lines[3], "after"))
    key, time = _key_of(origin, lines[4]), _whole(_named(lines[5], "time"), 0)
    return Introduction(origin, start, after, key, time, text, note)


def _entry_made(entry: TrustEntry, introduction: Introduction) -> TrustEntry:
    """The entry with the new key in place of its key of that algorithm, or beside the other."""
    new = introduction.key
    others = [key for key in entry.keys if key.algorithm != new.algorithm]
    return replace(entry, start=introduction.start, keys=_sorted_keys([*others, new]))


def introduced(entry: TrustEntry, introduction: Introduction) -> TrustEntry:
    """The entry an introduction makes of the one in force before it, where it is valid: later
    than it (`keys`), of its origin, made against it (`keys`), signed by every key of it and by the
    new key. So of one signer's introductions only the first ones, all of them and in their order,
    hold from its root: a list with one left out is refused, and shows no fork."""
    if introduction.start <= entry.start:
        raise LogRefused(KEYS)
    if introduction.origin != entry.origin:
        raise LogRefused(ORIGIN)
    if introduction.after != entry_hash(entry):
        raise LogRefused(KEYS)
    note = read_note(introduction.note)
    _check_signed(note, entry.keys, None)
    _check_signed(note, (introduction.key,), None)
    return _entry_made(entry, introduction)


def entry_in_force(
    entry: TrustEntry, introductions: Iterable[Introduction], size: int
) -> TrustEntry:
    """The entry that governs a head of `size`: `entry` with each accepted introduction whose
    `from` is at most that applied. Below its own `from` no entry is held (`missing_signature`, at
    the size). Where `entry` is later than the root, the introductions up to its own `from` change
    nothing of it: `checked_keys` holds that they make it."""
    if size < entry.start:
        raise LogRefused(MISSING_SIGNATURE, size)
    for introduction in introductions:
        if introduction.start <= size:
            entry = _entry_made(entry, introduction)
    return entry


def checked_keys(data: bytes, entry: TrustEntry) -> LogKeys:
    """A `mendari.log-keys/1` document whose introductions each hold against the entry before
    it, and whose root is the trust entry, or one of whose introductions makes it where it is
    later than the root (10.4, step 1). Its members are read in the page's order, and the others
    an object holds are refused after its own: of two faults the first read gives the code."""
    if len(data) > MAX_KEYS_BYTES:
        raise LogRefused(TOO_LARGE)
    document = parsed(data)
    if _member(document, "format") != KEYS_FORMAT:
        raise LogRefused(MALFORMED)
    origin = _checked_origin(_text(_member(document, "origin")))
    kind, held = _text(_member(document, "kind")), _member(document, "root")
    start, keys = _count(_member(held, "from"), 1), _list(_member(held, "keys"))
    root = _entry_read(origin, kind, start, keys)
    _object(held, _ROOT_MEMBERS, _NONE_MORE)
    notes = _list(_member(document, "introductions"))
    if len(notes) > MAX_INTRODUCTIONS:
        raise LogRefused(TOO_LARGE)
    introductions = tuple([read_introduction(_text(note)) for note in notes])
    _object(document, _KEYS_MEMBERS, _NONE_MORE)
    if (origin, kind) != (entry.origin, entry.kind):
        raise LogRefused(ORIGIN)
    if entry.start <= root.start and root != entry:
        raise LogRefused(KEYS)
    made = [root]
    for introduction in introductions:
        made.append(introduced(made[-1], introduction))
    if entry not in made:
        raise LogRefused(KEYS)
    return LogKeys(origin, kind, root, introductions)


def root_text(origin: str, key: VerifierKey, time: int) -> str:
    return f"{ROOT_FORMAT}\n{origin}\nkind {REGISTRY_LOG}\n{key_text(key)}\ntime {time}\n"


def root_entry(note: str, acceptance: bytes) -> TrustEntry:
    """The root entry of a registry's log, from its root introduction, signed by the registry's
    acceptance key (the 32 bytes of an Ed25519 public key) a client already holds."""
    held = read_note(note)
    lines = _lines(held.text, 5)
    if lines[0] != ROOT_FORMAT:
        raise LogRefused(MALFORMED)
    origin = _checked_origin(lines[1])
    if _named(lines[2], "kind") != REGISTRY_LOG:
        raise LogRefused(MALFORMED)
    entry = _entry_read(origin, REGISTRY_LOG, 1, [lines[3]])
    _whole(_named(lines[4], "time"), 0)
    _check_signed(held, (VerifierKey(origin, ED25519_KEY, acceptance),), None)
    return entry


def verify_head(note: str, entry: TrustEntry, introductions: Sequence[Introduction] = ()) -> Head:
    """The head a note holds, accepted against the entry in force at its size (10.1)."""
    held = read_note(note)
    head = read_head(held.text, entry.kind)
    if head.origin != entry.origin:
        raise LogRefused(ORIGIN, head.size)
    _check_signed(held, entry_in_force(entry, introductions, head.size).keys, head.size)
    return head


def check_clock(head: Head, clock: int) -> None:
    """A head is at most 600,000 ms ahead of the verifier's clock (10.3, step 2)."""
    if head.time > clock + CLOCK_AHEAD_MS:
        raise LogRefused(TIME, head.size)


# -- tiles and bundles (section 8) ----------------------------------------------------------------


def _numbered(number: int, width: int) -> str:
    """A tile's number in groups of three digits, and its width where it is partial."""
    digits = str(number)
    digits = "0" * (-len(digits) % 3) + digits
    groups = ["x" + digits[at : at + 3] for at in range(0, len(digits), 3)]
    named = "/".join([*groups[:-1], groups[-1].removeprefix("x")])
    return named if width == TILE_WIDTH else f"{named}.p/{width}"


def tile_path(level: int, number: int, width: int) -> str:
    return f"tile/{level}/{_numbered(number, width)}"


def entries_path(number: int, width: int) -> str:
    return f"tile/entries/{_numbered(number, width)}"


def org_path(bundle: str, number: int, width: int) -> str:
    return f"org/{bundle}/{_numbered(number, width)}"


def tile_spans(count: int) -> Iterator[tuple[int, int]]:
    """The tiles that hold `count` things: each one's number and width, the last one partial
    where they do not fill it."""
    return (
        (start // TILE_WIDTH, min(TILE_WIDTH, count - start))
        for start in range(0, count, TILE_WIDTH)
    )


def entries_bundle(entries: Iterable[bytes]) -> bytes:
    return b"".join([len(entry).to_bytes(2) + entry for entry in entries])


def read_entries(data: bytes, first: int, hashes: Sequence[bytes]) -> list[bytes]:
    """The entries a bundle holds from leaf `first` on, each the one its leaf hash is of, or
    `tiles` at the first that is not; at `first` where bytes are left over after them all."""
    return list(_bundle(io.BytesIO(data), first, hashes))


def _read_up_to(source: IO[bytes], limit: int) -> bytes:
    """Read up to the limit or EOF. A short nonempty read can still have bytes after it."""
    data = bytearray()
    while len(data) < limit:
        chunk = source.read(limit - len(data))
        if len(chunk) == limit:  # A complete field needs no copy.
            return chunk
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def _bundle(data: IO[bytes], first: int, hashes: Iterable[bytes]) -> Iterator[bytes]:
    """Read only the entries a tile calls for. Even a bad length is bounded by the u16
    framing, and a leaf's own cap is checked only after all bundles hold (10.4, step 6)."""
    for index, expected in enumerate(hashes, first):
        prefix = _read_up_to(data, 2)
        if len(prefix) != 2:
            raise LogRefused(TILES, index)
        size = int.from_bytes(prefix)
        entry = _read_up_to(data, size)
        if len(entry) != size or leaf_hash(entry) != expected:
            raise LogRefused(TILES, index)
        yield entry
    if data.read(1):
        raise LogRefused(TILES, first)


def org_bundle(records: Iterable[tuple[int, bytes]]) -> bytes:
    return b"".join(
        [index.to_bytes(8) + len(entry).to_bytes(2) + entry for index, entry in records]
    )


def read_org_bundle(data: bytes, count: int) -> list[tuple[int, bytes]]:
    """The `count` records an organization's bundle holds, each a leaf's index and entry."""
    records: list[tuple[int, bytes]] = []
    at = 0
    for _ in range(count):
        sized, start = at + 8, at + 10
        index = int.from_bytes(data[at:sized])
        at = start + int.from_bytes(data[sized:start])
        if at > len(data):
            raise LogRefused(TILES)
        records.append((index, data[start:at]))
    if at != len(data):
        raise LogRefused(TILES)
    return records


# -- receipts and answers (sections 9 and 10.2) ---------------------------------------------------


@dataclass(frozen=True)
class Answer:
    """A caller's own answer: the route that gave it, its bytes as received, and the salt where
    the caller kept or sent one (else the receipt's, else the pending receipt's)."""

    route: str
    body: bytes
    salt: bytes | None = None


@dataclass(frozen=True)
class Receipt:
    """A receipt's members in their form, nothing of them verified."""

    origin: str
    index: int
    entry: bytes
    proof: tuple[bytes, ...]
    note: str
    payload: str | None
    salt: bytes | None


@dataclass(frozen=True)
class PendingReceipt:
    """What a pending receipt names: the event, and the answer's salt where it holds it."""

    subject: str
    event_hash: str
    salt: bytes | None


@dataclass(frozen=True)
class Proved:
    """What a valid receipt proves: the leaf at its index of the tree its head signs, and the
    event's payload (as `parsed` gives it) where the receipt carried one."""

    index: int
    head: Head
    note: str
    leaf: EventLeaf
    payload: dict[str, Any] | None


def answer_view(route: str, body: bytes) -> dict[str, Any]:
    """What of an answer its decision committed to (9.3): the decision, with no action's release
    token, and the outputs."""
    if route not in ROUTES:
        raise ValueError("no route whose answer can be checked")
    answer = parsed(body)
    decision = answer
    if isinstance(answer, dict) and route != ROUTES[0]:
        decision = answer.get("decision")
    if not isinstance(decision, dict):
        raise LogRefused(MALFORMED)
    outputs = answer.get("outputs", {})
    if route == ROUTES[0]:
        decision = {name: held for name, held in decision.items() if name not in NOT_DECIDED}
    if isinstance(decision.get("actions"), list):
        decision = {**decision, "actions": [_unreleased(held) for held in decision["actions"]]}
    return {"decision": decision, "outputs": outputs}


def _unreleased(action: Any) -> Any:
    if not isinstance(action, dict):
        return action
    return {name: held for name, held in action.items() if name != "release"}


def answer_commitment(salt: bytes, view: dict[str, Any]) -> str:
    """`answer_sha256`: the view's canonical text under the salt, in hex."""
    framed = _framed(ANSWER_LABEL.encode()) + _framed(salt) + _framed(written(view).encode())
    return hashlib.sha256(framed).hexdigest()


def _salt_in(document: dict[str, Any]) -> bytes | None:
    if "answer" not in document:
        return None
    return read_salt(_object(document["answer"], _ANSWER_MEMBERS, _NONE_MORE)["salt"])


def _receipt_document(data: bytes) -> dict[str, Any]:
    if len(data) > MAX_RECEIPT_BYTES:
        raise LogRefused(TOO_LARGE)
    document = parsed(data)
    if not isinstance(document, dict) or document.get("format") != RECEIPT_FORMAT:
        raise LogRefused(MALFORMED)
    return document


def read_receipt(data: bytes) -> Receipt:
    """A receipt in its form (10.2, step 1); `pending` for one that is pending."""
    document = _receipt_document(data)
    if document.get("status") == PENDING:
        raise LogRefused(PENDING)
    _object(document, _RECEIPT_MEMBERS, _RECEIPT_MAY_HOLD)
    payload = None
    if "event" in document:
        payload = _text(_object(document["event"], _EVENT_MEMBERS, _NONE_MORE)["payload"])
    return Receipt(
        _text(document["origin"]),
        _count(document["index"], 0),
        _unb64(document["leaf"]),
        tuple([_hash(held) for held in _list(document["proof"])]),
        _text(document["head"]),
        payload,
        _salt_in(document),
    )


def read_pending(data: bytes) -> PendingReceipt:
    """A pending receipt (9.2) in its form."""
    document = _object(_receipt_document(data), _PENDING_MEMBERS, _PENDING_MAY_HOLD)
    if document["status"] != PENDING:
        raise LogRefused(MALFORMED)
    _text(document["origin"])
    _text(document["url"])
    subject, hashed = _text(document["subject"]), _hex_hash(document["event_hash"])
    return PendingReceipt(subject, hashed, _salt_in(document))


def _event_at(entry: bytes, log: str, index: int) -> EventLeaf:
    """The event leaf an entry holds, or `leaf` at its index."""
    leaf = _leaf_at(entry, log, index)
    if not isinstance(leaf, EventLeaf):
        raise LogRefused(LEAF, index)
    return leaf


def _leaf_at(entry: bytes, log: str, index: int) -> EventLeaf | Bridge | KeyLeaf:
    try:
        return decoded(entry, log)
    except LogRefused:
        raise LogRefused(LEAF, index) from None


def _check_event(leaf: EventLeaf, payload: str, index: int) -> None:
    """The event recomputed from its payload and its leaf is the leaf's."""
    recomputed = event_hash(leaf.prev_hash, leaf.subject, leaf.kind, payload, leaf.time)
    if recomputed != leaf.event_hash:
        raise LogRefused(EVENT_HASH, index)


def _check_answer(
    answer: Answer, salts: Sequence[bytes | None], leaf: EventLeaf, payload: Any, index: int
) -> None:
    """The answer is the one the decision's event committed to, under the first salt there is."""
    if payload is None or leaf.kind != DECISION_CREATED:
        raise LogRefused(ANSWER, index)
    view = answer_view(answer.route, answer.body)
    salt = next((held for held in salts if held is not None), None)
    if salt is None or view["decision"].get("id") != leaf.subject:
        raise LogRefused(ANSWER, index)
    if answer_commitment(salt, view) != payload.get("answer_sha256"):
        raise LogRefused(ANSWER, index)


def _proved(
    receipt: Receipt,
    entry: TrustEntry,
    introductions: Sequence[Introduction],
    pending: bytes | None,
    answer: Answer | None,
) -> Proved:
    """Steps 2 to 8 of 10.2, for a receipt in its form."""
    index = receipt.index
    head = verify_head(receipt.note, entry, introductions)
    if head.origin != receipt.origin:
        raise LogRefused(ORIGIN, head.size)
    if index >= head.size:
        raise LogRefused(INCLUSION, index)
    leaf = _event_at(receipt.entry, entry.kind, index)
    kept = None if pending is None else read_pending(pending)
    if kept is not None and (leaf.subject, leaf.event_hash) != (kept.subject, kept.event_hash):
        raise LogRefused(EVENT_HASH, index)
    payload = None
    if receipt.payload is not None:
        _check_event(leaf, receipt.payload, index)
        payload = parsed(receipt.payload.encode())
        if stream_key(entry.kind, payload, leaf.subject) != leaf.org:
            raise LogRefused(EVENT_HASH, index)
    if answer is not None:
        salts = (answer.salt, receipt.salt, None if kept is None else kept.salt)
        _check_answer(answer, salts, leaf, payload, index)
    verify_inclusion(index, head.size, leaf_hash(receipt.entry), receipt.proof, head.root)
    return Proved(index, head, receipt.note, leaf, payload)


def verify_receipt(
    data: bytes,
    entry: TrustEntry,
    introductions: Sequence[Introduction] = (),
    *,
    pending: bytes | None = None,
    answer: Answer | None = None,
) -> Proved:
    """A receipt alone, steps 1 to 8 of 10.2, with the pending receipt and the answer where a
    caller has them. Who keeps a state for the origin gives it to `client_receipt` instead."""
    return _proved(read_receipt(data), entry, introductions, pending, answer)


# -- a client's state (section 10.3) --------------------------------------------------------------


@dataclass(frozen=True)
class ForkEvidence:
    """What shows two histories of one origin, the client's own side first: two heads' notes,
    where their sizes differ the consistency proof that shows the fork, and the notes of the
    introductions the client held then, by which and its trust entry anyone verifies the two
    heads; or the notes of two lists of introductions past the client's trust entry."""

    heads: tuple[str, ...] = ()
    proof: tuple[bytes, ...] = ()
    held: tuple[str, ...] = ()
    lists: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class Client:
    """What a client keeps of an origin: its trust entry; the last head it accepted and its note
    (`K`; `None` and the empty string before any); the introductions it accepted (`I`); each head
    it accepted that no export it checked covers, as its size and the client's clock then (`U`);
    the evidence of a fork, which refuses everything after it until a person clears it; and whether
    it reported a roll back since it kept a head of this size."""

    entry: TrustEntry
    note: str = ""
    head: Head | None = None
    introductions: tuple[Introduction, ...] = ()
    uncovered: tuple[tuple[int, int], ...] = ()
    evidence: ForkEvidence | None = None
    rolled_back: bool = False


@dataclass(frozen=True)
class Outcome:
    """A client's state after a step, and the code of what was wrong, with its place."""

    client: Client
    code: str | None = None
    at: int | None = None


def _with_keys(client: Client, log_keys: bytes) -> Outcome:
    """The client with the introductions of a key document it checked, or `fork` where they and
    its own are two histories. Only those past its trust entry count: the keys it trusts signed no
    other. They are compared as what was signed, their texts, since anyone can add a line to a
    note, and one it holds stays in the form it has."""
    try:
        listed = checked_keys(log_keys, client.entry).introductions
    except LogRefused as refused:
        return Outcome(client, refused.code)
    ours = client.introductions
    theirs = tuple([held for held in listed if held.start > client.entry.start])
    both = min(len(ours), len(theirs))
    if [held.text for held in ours[:both]] != [held.text for held in theirs[:both]]:
        sides = tuple([tuple([held.note for held in side]) for side in (ours, theirs)])
        return Outcome(replace(client, evidence=ForkEvidence(lists=sides)), FORK)
    return Outcome(replace(client, introductions=ours + theirs[len(ours) :]))


def _prepared(client: Client, log_keys: bytes | None) -> Outcome:
    """The client before a head: refused since a fork, or with the introductions served."""
    if client.evidence is not None:
        return Outcome(client, FORK)
    return Outcome(client) if log_keys is None else _with_keys(client, log_keys)


def _apart(kept: Head, other: Head, proof: Sequence[bytes]) -> str | None:
    """Why two heads of one origin are not one history, or `None` where they are. A proof is not
    signed, so one that fails shows no fork, but one that leads to the larger head's own root from
    another smaller tree than the one signed (6.4)."""
    if kept.size == other.size:
        return None if (kept.root, kept.recalls) == (other.root, other.recalls) else FORK
    first, second = sorted((kept, other), key=lambda head: head.size)
    try:
        verify_consistency(first.size, second.size, proof, first.root, second.root)
    except LogRefused as refused:
        shown = _roots_shown(first.size, second.size, proof, first.root)
        forked = refused.code == CONSISTENCY and shown[1:] == (second.root,)
        return FORK if forked else refused.code
    return None


def _compared(client: Client, note: str, head: Head, proof: Sequence[bytes]) -> Outcome | None:
    """What a verified head gives where it and the one the client keeps are not shown to be one
    history, with the evidence where they are shown to be two; `None` where they are one, or where
    it keeps none."""
    kept = client.head
    code = None if kept is None else _apart(kept, head, proof)
    if kept is None or code is None:
        return None
    if code == FORK:
        between = () if kept.size == head.size else tuple(proof)
        held = tuple([introduction.note for introduction in client.introductions])
        client = replace(client, evidence=ForkEvidence((client.note, note), between, held))
    return Outcome(client, code, head.size)


def _updated(
    client: Client,
    note: str,
    head: Head,
    clock: int,
    proof: Sequence[bytes],
    newest: bool = False,
) -> Outcome:
    """Steps 3 to 6 of 10.3, for a head verified and within the clock's bound."""
    apart = _compared(client, note, head, proof)
    if apart is not None:
        return apart
    kept = client.head
    if kept is not None and head.size < kept.size:
        if client.rolled_back or not newest:
            return Outcome(client)
        return Outcome(replace(client, rolled_back=True), ROLLED_BACK, head.size)
    if kept is not None and head.size == kept.size:
        later = head.time > kept.time
        return Outcome(replace(client, note=note, head=head) if later else client)
    if kept is not None and head.time < kept.time:
        return Outcome(client, TIME, head.size)
    waiting = (*client.uncovered, (head.size, clock))
    return Outcome(
        replace(client, note=note, head=head, uncovered=waiting, rolled_back=False),
    )


def client_head(
    client: Client,
    note: str,
    clock: int,
    *,
    proof: Sequence[bytes] = (),
    log_keys: bytes | None = None,
    newest: bool = False,
) -> Outcome:
    """The client given a head: the engine's key document where it was fetched with it, the
    consistency proof between it and the head kept, and whether the server offers it as its
    newest."""
    prepared = _prepared(client, log_keys)
    if prepared.code is not None:
        return prepared
    client = prepared.client
    try:
        head = verify_head(note, client.entry, client.introductions)
        check_clock(head, clock)
    except LogRefused as refused:
        return Outcome(client, refused.code, refused.at)
    return _updated(client, note, head, clock, proof, newest)


def client_receipt(
    client: Client,
    data: bytes,
    clock: int,
    *,
    proof: Sequence[bytes] = (),
    log_keys: bytes | None = None,
    pending: bytes | None = None,
    answer: Answer | None = None,
) -> tuple[Outcome, Proved | None]:
    """The client given a receipt, and what the receipt proves where there is no code: refused
    since a fork, or with the introductions served, then 10.2 whole. The head of a receipt refused
    in steps 1 to 8 is not kept, and one a receipt holds is never offered as the newest."""
    prepared = _prepared(client, log_keys)
    if prepared.code is not None:
        return prepared, None
    client = prepared.client
    try:
        proved = verify_receipt(
            data, client.entry, client.introductions, pending=pending, answer=answer
        )
        check_clock(proved.head, clock)
    except LogRefused as refused:
        return Outcome(client, refused.code, refused.at), None
    updated = _updated(client, proved.note, proved.head, clock, proof)
    return updated, proved if updated.code is None else None


def client_export(
    client: Client,
    note: str,
    log_keys: bytes,
    clock: int,
    *,
    proof: Sequence[bytes] = (),
    every: int = EXPORT_EVERY_MS,
) -> Outcome:
    """The client's export check, steps 7 to 10: the export's newest head and its key document,
    from one snapshot, and the consistency proof between that head and the one kept. `every` is
    `T`. Every head that waits is looked at: the client's own clock may have been set back between
    two. Where the proof fails the export covers nothing, and a head that has waited longer than
    `T` is still said: the engine, which serves the proof, cannot put that off."""
    prepared = _prepared(client, log_keys)
    if prepared.code is not None:
        return prepared
    client = prepared.client
    try:
        head = verify_head(note, client.entry, client.introductions)
        check_clock(head, clock)
    except LogRefused as refused:
        return Outcome(client, refused.code, refused.at)
    apart = _compared(client, note, head, proof)
    if apart is None:
        waiting = tuple([held for held in client.uncovered if held[0] > head.size])
        apart = Outcome(replace(client, uncovered=waiting))
    late = [size for size, received in apart.client.uncovered if clock - received > every]
    if apart.code != FORK and late:
        return Outcome(apart.client, STALE_EXPORT, late[0])
    return apart


# -- a whole log, from an export directory alone (section 10.4) -----------------------------------


@dataclass(frozen=True)
class LogReport:
    """What a valid log holds: its leaves (the bridge and the key leaves among them), its heads,
    and its organizations' streams, counted and never named."""

    leaves: int
    heads: int
    streams: int


def _opened(read: Callable[[str], IO[bytes]], path: str, code: str, at: int | None) -> IO[bytes]:
    """A missing file is refused where its step first asks for it."""
    try:
        return read(path)
    except (KeyError, FileNotFoundError):
        raise LogRefused(code, at) from None


def _exported_notes(source: IO[bytes], update: Callable[[bytes], None]) -> Iterator[str]:
    """Step 2: at most one byte past the cap, either the newline or enough to refuse.
    Check the cap even on a torn line, before checking whether it ended."""
    while line := source.readline(MAX_HEAD_LINE_BYTES + 1):
        body = line.removesuffix(b"\n")
        if len(body) > MAX_HEAD_LINE_BYTES:
            raise LogRefused(TOO_LARGE)
        if not line.endswith(b"\n"):
            raise LogRefused(MALFORMED)
        update(line)
        yield _text(_object(parsed(body), _HEAD_MEMBERS, _NONE_MORE)["note"])


def _exported_heads(
    source: IO[bytes], entry: TrustEntry, introductions: Sequence[Introduction]
) -> tuple[Head, bytes, int, bytes]:
    """Step 2. Keep the last head and a digest for replay. Every line must parse before a
    signature or order failure counts, even one already found at the start of the file."""
    digest = hashlib.sha256()
    notes = _exported_notes(source, digest.update)
    before = None
    count = 0
    try:
        for note in notes:
            count += 1
            head = verify_head(note, entry, introductions)
            if before is not None:
                if head.size < before.size:
                    raise LogRefused(ROLLED_BACK, head.size)
                said = (head.root, head.recalls)
                if head.size == before.size and said != (before.root, before.recalls):
                    raise LogRefused(FORK, head.size)
                if head.time < before.time:
                    raise LogRefused(TIME, head.size)
            before = head
    except LogRefused:
        for _ in notes:
            pass
        raise
    if before is None:
        raise LogRefused(MALFORMED)
    return before, note.encode(), count, digest.digest()


def _replayed(source: IO[bytes], kind: str, verified: bytes) -> Iterator[Head]:
    """Only the heads whose signatures and order step 2 checked may give a valid log.
    Rewind the same open file, and hold every byte to that reading before accepting."""
    source.seek(0)
    digest = hashlib.sha256()
    for note in _exported_notes(source, digest.update):
        yield read_head(read_note(note).text, kind)
    if digest.digest() != verified:
        raise LogRefused(MALFORMED)


def _tile(read: Callable[[str], IO[bytes]], level: int, number: int, width: int) -> bytes:
    length = width * HASH_BYTES
    with _opened(read, tile_path(level, number, width), TILES, None) as source:
        data = _read_up_to(source, length + 1)
    if len(data) != length:
        raise LogRefused(TILES)
    return data


def _hashes(tile: bytes) -> Iterator[bytes]:
    return (tile[at : at + HASH_BYTES] for at in range(0, len(tile), HASH_BYTES))


def _upper_hashes(read: Callable[[str], IO[bytes]], height: int, size: int) -> Iterator[bytes]:
    """One tile in memory at this height, and only the width the final size calls for."""
    for number, width in tile_spans(size >> height):
        yield from _hashes(_tile(read, height // TILE_HEIGHT, number, width))


def _edge_root(edge: Sequence[bytes]) -> bytes:
    """The complete subtrees of a prefix, largest first. As in _subtree, fold from the right."""
    root = edge[-1]
    for node in reversed(edge[:-1]):
        root = node_hash(node, root)
    return root


def _checked_tree(read: Callable[[str], IO[bytes]], last: Head, heads: Iterator[Head]) -> bytes:
    """Steps 3 and 4. Carry one subtree per set bit of the size so far. Each carry to a
    multiple of the tile height also checks one hash of the corresponding upper tile.
    Compare earlier heads as we pass them, but a bad tile or last root takes precedence."""
    edge: list[bytes] = []
    upper: dict[int, Iterator[bytes]] = {}
    digest = hashlib.sha256()
    head: Head | None = next(heads)  # step 2 requires at least one
    fork = None
    for number, width in tile_spans(last.size):
        tile = _tile(read, 0, number, width)
        digest.update(tile)
        for size, node in enumerate(_hashes(tile), number * TILE_WIDTH + 1):
            for height in range(1, _trailing_zeros(size) + 1):
                node = node_hash(edge.pop(), node)
                if height % TILE_HEIGHT == 0:
                    if height not in upper:
                        upper[height] = _upper_hashes(read, height, last.size)
                    if next(upper[height]) != node:
                        raise LogRefused(TILES)
            edge.append(node)
            while head is not None and head.size == size:
                if fork is None and _edge_root(edge) != head.root:
                    fork = size
                head = next(heads, None)
    if head is not None:  # a head past the end or out of order on replay
        raise LogRefused(MALFORMED)
    if _edge_root(edge) != last.root:
        raise LogRefused(TILES)
    if fork is not None:
        raise LogRefused(FORK, fork)
    return digest.digest()


def _exported_entries(
    read: Callable[[str], IO[bytes]], size: int, verified: bytes
) -> Generator[bytes, None, None]:
    """Step 5. Only now read the bundles. Hold their level-0 hashes to the exact sequence
    checked in step 3, even if the directory changed between the two reads."""
    digest = hashlib.sha256()
    for number, width in tile_spans(size):
        first = number * TILE_WIDTH
        tile = _tile(read, 0, number, width)
        digest.update(tile)
        with _opened(read, entries_path(number, width), TILES, first) as source:
            yield from _bundle(source, first, _hashes(tile))
    if digest.digest() != verified:
        raise LogRefused(TILES)


def _bridge_of(entry: bytes, trusted: TrustEntry) -> tuple[Bridge, int | None]:
    """Leaf 0, and its time in milliseconds where the log was opened on a chain that had an event:
    a bridge has a `seq`, a time and a hash, or none of them (5.2)."""
    try:
        leaf = decoded(entry, trusted.kind)
        time = ms(leaf.time) if isinstance(leaf, Bridge) and leaf.time else None
    except LogRefused:
        raise LogRefused(BRIDGE, 0) from None
    if not isinstance(leaf, Bridge) or leaf.origin != trusted.origin:
        raise LogRefused(BRIDGE, 0)
    if len({leaf.seq != 0, time is not None, leaf.head_hash != _NO_HASH}) != 1:
        raise LogRefused(BRIDGE, 0)
    return leaf, time


def _ms_at(time: str, index: int) -> int:
    try:
        return ms(time)
    except LogRefused:
        raise LogRefused(TIME, index) from None


def _walked(
    entries: Iterator[bytes],
    trusted: TrustEntry,
    introductions: Sequence[Introduction],
    size: int,
    streams: dict[str, int],
) -> Iterator[tuple[int | None, dict[str, Recall]]]:
    """Step 6. Yield the newest event time and the current recalls at each leaf. The bridge
    constrains the following event's time but is itself no event. Key leaves change neither."""
    notes = {introduction.start - 1: introduction.note for introduction in introductions}
    bridge, latest = _bridge_of(next(entries), trusted)
    chained, seq = bridge.head_hash, bridge.seq
    newest = None
    recalled: dict[str, Recall] = {}
    yield newest, recalled
    for index, entry in enumerate(entries, 1):
        leaf = _leaf_at(entry, trusted.kind, index)
        if isinstance(leaf, Bridge):
            raise LogRefused(LEAF, index)
        if isinstance(leaf, KeyLeaf):
            if notes.pop(index, None) != leaf.introduction:
                raise LogRefused(KEYS, index)
            yield newest, recalled
            continue
        if leaf.prev_hash != chained:
            raise LogRefused(CHAIN, index)
        if leaf.seq <= seq:
            raise LogRefused(ORDER, index)
        time = _ms_at(leaf.time, index)
        if latest is not None and time < latest:
            raise LogRefused(TIME, index)
        if leaf.org_prev != streams.get(leaf.org, 0):
            raise LogRefused(ORG_WALK, index)
        if (trusted.kind, leaf.kind) == (REGISTRY_LOG, AGENT_YANKED):
            if _VERSION.match(leaf.subject) is None or leaf.subject in recalled:
                raise LogRefused(LEAF, index)
            recalled[leaf.subject] = Recall(leaf.subject, index, leaf.event_hash)
        chained, seq, latest, streams[leaf.org] = leaf.event_hash, leaf.seq, time, index
        newest = time
        yield newest, recalled
    for index in notes:
        if index < size:
            raise LogRefused(KEYS, index)


def _check_heads(
    heads: Iterator[Head], walked: Iterator[tuple[int | None, dict[str, Recall]]]
) -> None:
    """Step 7. Check each head as the walk reaches its size, hashing recalls again only
    where the set grew. Finish step 6 before reporting a failure here."""
    head: Head | None = next(heads)
    count, said = 0, recalls_hash(())
    try:
        for size, (time, recalled) in enumerate(walked, 1):
            while head is not None and head.size == size:
                if time is not None and head.time < time:
                    raise LogRefused(TIME, size)
                if len(recalled) != count:
                    count = len(recalled)
                    said = recalls_hash(sorted(recalled.values(), key=_recall_line))
                if head.recalls not in (None, said):
                    raise LogRefused(RECALLS, size)
                head = next(heads, None)
    except LogRefused:
        for _ in walked:
            pass
        raise
    if head is not None:
        raise LogRefused(MALFORMED)


def _verify_export(read: Callable[[str], IO[bytes]], entry: TrustEntry) -> LogReport:
    with _opened(read, "log-keys.json", MALFORMED, None) as keys:
        introductions = checked_keys(_read_up_to(keys, MAX_KEYS_BYTES + 1), entry).introductions
    with _opened(read, "heads.jsonl", MALFORMED, None) as source:
        last, note, count, verified = _exported_heads(source, entry, introductions)
        with _opened(read, "checkpoint", MALFORMED, None) as checkpoint:
            if _read_up_to(checkpoint, len(note) + 1) != note:
                raise LogRefused(MALFORMED)
        hashes = _checked_tree(read, last, _replayed(source, entry.kind, verified))
        streams: dict[str, int] = {}
        with closing(_exported_entries(read, last.size, hashes)) as entries:
            walked = _walked(entries, entry, introductions, last.size, streams)
            try:
                _check_heads(_replayed(source, entry.kind, verified), walked)
            except LogRefused:
                # Finish checking every bundle (step 5) before reporting a bad leaf or head.
                for _ in entries:
                    pass
                raise
    streams.pop("", None)
    return LogReport(last.size, count, len(streams))


def _mapped(files: Mapping[str, bytes], name: str) -> io.BytesIO:
    """A missing file must stay missing, even in a mapping with a default factory."""
    data = files.get(name)
    if data is None:
        raise KeyError
    return io.BytesIO(data)


def verify_log(
    files: Mapping[str, bytes] | Callable[[str], IO[bytes]], entry: TrustEntry
) -> LogReport:
    """Check an export directory (10.4) against a trust entry. Give its files by path, or a
    function opening a binary file by path (KeyError or FileNotFoundError if missing).
    Only heads.jsonl needs to be seekable. The verifier closes each file. It keeps a tile
    per level, one entry at a time, the keys and one place per stream and recalled version."""
    if isinstance(files, Mapping):
        return _verify_export(lambda name: _mapped(files, name), entry)
    return _verify_export(files, entry)


# -- an organization's events, complete (section 10.5) --------------------------------------------


@dataclass(frozen=True)
class StreamLeaf:
    """A leaf of an organization's stream as it is served: its index, its entry, its event's
    payload, and its inclusion proof in the head served with it."""

    index: int
    entry: bytes
    payload: str
    proof: tuple[bytes, ...]


def verify_stream(
    note: str,
    entry: TrustEntry,
    org: str,
    served: Sequence[StreamLeaf],
    *,
    asked: int | None = None,
    introductions: Sequence[Introduction] = (),
) -> int:
    """The number of leaves served of an organization's stream (on a registry's log, of a
    namespace's), where none between the first and the last is missing. `asked` is the index of
    the first leaf asked for, where the stream was not asked for from its start."""
    head = verify_head(note, entry, introductions)
    for held in served:
        hashed = leaf_hash(held.entry)
        verify_inclusion(held.index, head.size, hashed, held.proof, head.root)
    leaves = [(held, _event_at(held.entry, entry.kind, held.index)) for held in served]
    for held, leaf in leaves:
        _check_event(leaf, held.payload, held.index)
    for held, leaf in leaves:
        if leaf.org != org:
            raise LogRefused(ORG_WALK, held.index)
        if stream_key(entry.kind, parsed(held.payload.encode()), leaf.subject) != org:
            raise LogRefused(ORG_WALK, held.index)
    before = None
    for held, leaf in leaves:
        if leaf.org_prev >= held.index or before not in (None, leaf.org_prev):
            raise LogRefused(ORG_WALK, held.index)
        before = held.index
    if leaves:
        _check_start(leaves[0][0].index, leaves[0][1].org_prev, asked)
    elif asked is not None:
        raise LogRefused(ORG_WALK)
    return len(served)


def _check_start(first: int, org_prev: int, asked: int | None) -> None:
    """The stream served starts at its own first leaf or at the first one asked for."""
    before = asked is not None and first < asked
    if before or (first != asked and org_prev != 0):
        raise LogRefused(ORG_WALK, first)


# -- a registry pull (section 10.6) ---------------------------------------------------------------


@dataclass(frozen=True)
class Recall:
    """A recalled version, and the leaf and the event that recalled it."""

    version: str
    index: int
    event_hash: str


@dataclass(frozen=True)
class RecallList:
    """A `mendari.registry-recalls/1` document in its form."""

    origin: str
    size: int
    recalls: tuple[Recall, ...]


@dataclass(frozen=True)
class Pull:
    """What a client fetched to pull `version` (`<namespace>/<name>@<version>`): the newest head
    and the consistency proof between it and the one kept, the recalled list and the published
    event's receipt for that head, the archive's bytes and the agent digest computed from them,
    and the log's key document where it was fetched."""

    version: str
    note: str
    proof: tuple[bytes, ...]
    recalls: bytes
    receipt: bytes
    archive: bytes
    digest: str
    log_keys: bytes | None = None


def _read_recall(value: Any) -> Recall:
    held = _object(value, _RECALL_MEMBERS, _NONE_MORE)
    version = _text(held["version"])
    if _VERSION.match(version) is None:
        raise LogRefused(MALFORMED)
    return Recall(version, _count(held["index"], 0), _hex_hash(held["event_hash"]))


def read_recalls(data: bytes) -> RecallList:
    """A recalled list in its form, each version once."""
    if len(data) > MAX_RECALLS_BYTES:
        raise LogRefused(TOO_LARGE)
    document = _object(parsed(data), _RECALLS_MEMBERS, _NONE_MORE)
    if document["format"] != RECALLS_FORMAT:
        raise LogRefused(MALFORMED)
    recalls = tuple([_read_recall(held) for held in _list(document["recalls"])])
    if len({recall.version for recall in recalls}) != len(recalls):
        raise LogRefused(MALFORMED)
    return RecallList(_text(document["origin"]), _count(document["size"], 1), recalls)


def _recall_line(recall: Recall) -> bytes:
    return f"{recall.version} {recall.event_hash}".encode()


def recalls_hash(recalls: Sequence[Recall]) -> bytes:
    """What a registry's head says of its recalled versions, listed in the order given."""
    lines = [_framed(_recall_line(held)) for held in recalls]
    counted = _framed(RECALLS_LABEL.encode()) + len(lines).to_bytes(4)
    return hashlib.sha256(counted + b"".join(lines)).digest()


def _check_not_recalled(pull: Pull, head: Head) -> None:
    """Step 4: the list is the one the head commits to, and the version is not in it."""
    listed = read_recalls(pull.recalls)
    if (listed.origin, listed.size) != (head.origin, head.size):
        raise LogRefused(RECALLS, head.size)
    if recalls_hash(listed.recalls) != head.recalls:
        raise LogRefused(RECALLS, head.size)
    if pull.version in {recall.version for recall in listed.recalls}:
        raise LogRefused(RECALLED)


def _check_published(client: Client, pull: Pull) -> None:
    """Steps 5 and 6: the version's published event, in this head, names the archive."""
    receipt = read_receipt(pull.receipt)
    if receipt.payload is None:
        raise LogRefused(MALFORMED)
    if receipt.note != pull.note:
        raise LogRefused(INCLUSION, receipt.index)
    proved = _proved(receipt, client.entry, client.introductions, None, None)
    agent, version = pull.version.split("@")
    named = {
        "agent": agent,
        "version": version,
        "archive_sha256": hashlib.sha256(pull.archive).hexdigest(),
        "digest": pull.digest,
    }
    held = proved.payload or {}
    if (proved.leaf.kind, proved.leaf.subject) != (AGENT_PUBLISHED, pull.version):
        raise LogRefused(ARTIFACT, proved.index)
    if {name: held.get(name) for name in named} != named:
        raise LogRefused(ARTIFACT, proved.index)


def verify_pull(
    client: Client, pull: Pull, clock: int, *, max_age: int = MAX_HEAD_AGE_MS
) -> Outcome:
    """The client after a pull, and the code of why the version is refused. A registry whose
    newest head is smaller than the one kept is refused every time (`rolled_back`): its list
    could leave out a recall the client's head covers. A `max_age` past the page's bounds, a version
    in no form of one and a trust entry of an engine's log are the caller's mistakes, not the
    registry's: `ValueError`, before anything else, evidence held included."""
    if not MIN_HEAD_AGE_MS <= max_age <= MAX_HEAD_AGE_MS:
        raise ValueError("a maximum head age is from 300,000 to 21,600,000 ms")
    if _VERSION.match(pull.version) is None:
        raise ValueError("a version to pull is <namespace>/<name>@<version>")
    if client.entry.kind != REGISTRY_LOG:
        raise ValueError("a pull is checked against the trust entry of a registry's log")
    prepared = _prepared(client, pull.log_keys)
    if prepared.code is not None:
        return prepared
    client = prepared.client
    try:
        head = verify_head(pull.note, client.entry, client.introductions)
        check_clock(head, clock)
        if clock - head.time > max_age:
            raise LogRefused(STALE, head.size)
        updated = _updated(client, pull.note, head, clock, pull.proof, True)
        client = updated.client
        if updated.code is not None:
            return updated
        if client.head is not None and head.size < client.head.size:
            raise LogRefused(ROLLED_BACK, head.size)
        _check_not_recalled(pull, head)
        _check_published(client, pull)
    except LogRefused as refused:
        return Outcome(client, refused.code, refused.at)
    return Outcome(client)
