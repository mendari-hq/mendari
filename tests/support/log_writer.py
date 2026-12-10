# SPDX-License-Identifier: Apache-2.0
"""A writer of logs for the test vectors (`scripts/log_vectors.py`), from `docs/spec/log.md`
alone: framing, entries, RFC 9162's tree by its recursive definition, notes, keys and export
directories.

It imports nothing of `mendari.log_format`, the verifier the vectors check: a mistake in one is
not made twice. It writes what it is told, right or wrong, so a case that must be refused is made
with it too. Keys, nonces and salts come from fixed seeds, so every byte is the same each time."""

from __future__ import annotations

import base64
import datetime
import functools
import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tests.support.mldsa65 import Signer

ZERO = "0" * 64
LABELS = {"engine": "mendari.log-leaf/1", "registry": "mendari.registry-log-leaf/1"}


def h(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def u64(number: int) -> bytes:
    return number.to_bytes(8, "big")


def framed(data: bytes | str) -> bytes:
    data = data.encode() if isinstance(data, str) else data
    return len(data).to_bytes(4, "big") + data


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def drawn(number: int, size: int) -> bytes:
    """A nonce or a salt: `H("mendari.log-vectors/1 nonce " || u64(number))`, cut to `size`."""
    return h(b"mendari.log-vectors/1 nonce " + u64(number))[:size]


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def stamp(ms: int) -> str:
    """Unix milliseconds as a leaf's `time`."""
    moment = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC) + datetime.timedelta(
        milliseconds=ms
    )
    return moment.isoformat(timespec="milliseconds")


# -- keys and notes -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Key:
    """A signing key made from its name: `H("mendari.log-vectors/1 key " || name)`, its seed."""

    name: str
    algorithm: str = "ed25519"

    @property
    def public(self) -> bytes:
        return signer(self.name, self.algorithm)[0]

    def sign(self, text: str) -> bytes:
        return signer(self.name, self.algorithm)[1](text.encode())

    def hint(self, origin: str) -> bytes:
        return key_hint(origin, self.algorithm, self.public)

    def text(self, origin: str) -> str:
        return key_text(origin, self.algorithm, self.public)


def key_hint(origin: str, algorithm: str, public: bytes) -> bytes:
    """A key's C2SP key id (§7.2), whatever the length of its public bytes."""
    kind = b"\x01" if algorithm == "ed25519" else b"mendari-mldsa65\n"
    return h(origin.encode() + b"\n" + kind + public)[:4]


def key_text(origin: str, algorithm: str, public: bytes) -> str:
    """A verifier key as a string (§7.3), likewise."""
    shown = b64(b"\x01" + public) if algorithm == "ed25519" else "mendari-mldsa65:" + b64(public)
    return f"{origin}+{key_hint(origin, algorithm, public).hex()}+{shown}"


@functools.cache
def signer(name: str, algorithm: str) -> tuple[bytes, Callable[[bytes], bytes]]:
    seed = h(b"mendari.log-vectors/1 key " + name.encode())
    if algorithm == "ed25519":
        key = Ed25519PrivateKey.from_private_bytes(seed)
        return key.public_key().public_bytes_raw(), key.sign
    made = Signer(seed)
    return made.public, made.sign


def line(origin: str, hint: bytes, signature: bytes) -> str:
    return f"\N{EM DASH} {origin} {b64(hint + signature)}\n"


def note(text: str, origin: str, *keys: Key) -> str:
    return text + "\n" + "".join(line(origin, key.hint(origin), key.sign(text)) for key in keys)


def head_text(origin: str, size: int, root: bytes, time: int, recalls: bytes | None = None) -> str:
    text = f"{origin}\n{size}\n{b64(root)}\ntime {time}\n"
    return text if recalls is None else text + f"recalls {b64(recalls)}\n"


def entry(origin: str, *keys: Key, kind: str = "engine", start: int = 1) -> dict[str, Any]:
    """A trust entry as the vectors write one."""
    texts = [key.text(origin) for key in keys]
    return {"origin": origin, "kind": kind, "from": start, "keys": texts}


def entry_hash(trusted: dict[str, Any]) -> bytes:
    """The hash of a trust entry (§7.4), its Ed25519 key first whatever order it lists them in."""
    keys = sorted(trusted["keys"], key=lambda key: "+mendari-mldsa65:" in key)
    named = framed("mendari.log-entry/1") + framed(trusted["origin"]) + framed(trusted["kind"])
    counted = u64(trusted["from"]) + len(keys).to_bytes(4, "big")
    return h(named + counted + b"".join(framed(key) for key in keys))


def introduction_text(trusted: dict[str, Any], start: int, new: Key, time: int) -> str:
    """What an introduction made against a trust entry says (§7.4)."""
    origin, after = trusted["origin"], b64(entry_hash(trusted))
    told = f"mendari.log-key/1\n{origin}\nfrom {start}\nafter {after}\n"
    return told + f"{new.text(origin)}\ntime {time}\n"


def introduction(trusted: dict[str, Any], start: int, new: Key, time: int, *signers: Key) -> str:
    return note(introduction_text(trusted, start, new, time), trusted["origin"], *signers)


def log_keys(trusted: dict[str, Any], *introductions: str) -> str:
    """The `mendari.log-keys/1` document whose root is a trust entry."""
    root = {"from": trusted["from"], "keys": trusted["keys"]}
    document = {"format": "mendari.log-keys/1", "origin": trusted["origin"]}
    return json.dumps(
        {**document, "kind": trusted["kind"], "root": root, "introductions": introductions}
    )


# -- the tree, as RFC 9162 section 2.1 defines it -------------------------------------------------


def leaf_hash(data: bytes) -> bytes:
    return h(b"\x00" + data)


def node(left: bytes, right: bytes) -> bytes:
    return h(b"\x01" + left + right)


class Tree:
    """`MTH`, `PATH` and `PROOF` over leaf hashes, each by its recursive definition."""

    def __init__(self, hashes: Sequence[bytes]):
        self.hashes = hashes
        self._kept: dict[tuple[int, int], bytes] = {}

    def mth(self, start: int, end: int) -> bytes:
        if end - start == 1:
            return self.hashes[start]
        if (start, end) in self._kept:
            return self._kept[start, end]
        k = split(end - start)
        root = node(self.mth(start, start + k), self.mth(start + k, end))
        if end - start >= 16:
            self._kept[start, end] = root
        return root

    def root(self, size: int) -> bytes:
        return self.mth(0, size)

    def inclusion(self, index: int, size: int) -> list[bytes]:
        return self._path(index, 0, size)

    def _path(self, m: int, start: int, end: int) -> list[bytes]:
        if end - start == 1:
            return []
        k = split(end - start)
        if m < k:
            return [*self._path(m, start, start + k), self.mth(start + k, end)]
        return [*self._path(m - k, start + k, end), self.mth(start, start + k)]

    def consistency(self, first: int, second: int) -> list[bytes]:
        return self._subproof(first, 0, second, True)

    def _subproof(self, m: int, start: int, end: int, whole: bool) -> list[bytes]:
        if m == end - start:
            return [] if whole else [self.mth(start, end)]
        k = split(end - start)
        if m <= k:
            return [*self._subproof(m, start, start + k, whole), self.mth(start + k, end)]
        return [*self._subproof(m - k, start + k, end, False), self.mth(start, start + k)]


def split(size: int) -> int:
    k = 1
    while 2 * k < size:
        k *= 2
    return k


# -- leaves and logs ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Event:
    """An event of the chain and its leaf's own fields: what it is told, right or wrong."""

    log: str
    seq: int
    time: str
    org: str
    subject: str
    kind: str
    payload: str
    org_prev: int = 0
    prev_hash: str = ZERO
    event_hash: str = ""
    nonce: bytes = bytes(16)

    def hashed(self) -> Event:
        """The event with the chain's hash of it (§4)."""
        held = (self.prev_hash, self.subject, self.kind, self.payload, self.time)
        return replace(self, event_hash=h("\x1f".join(held).encode()).hex())

    def entry(self) -> bytes:
        return (
            framed(LABELS[self.log])
            + u64(self.seq)
            + framed(self.time)
            + framed(self.org)
            + framed(self.subject)
            + framed(self.kind)
            + u64(self.org_prev)
            + bytes.fromhex(self.prev_hash)
            + bytes.fromhex(self.event_hash)
            + self.nonce
        )


@dataclass(frozen=True)
class Opened:
    """A log's bridge (§5.2)."""

    origin: str
    seq: int = 0
    time: str = ""
    head_hash: str = ZERO

    def entry(self) -> bytes:
        return (
            framed("mendari.log-bridge/1")
            + framed(self.origin)
            + u64(self.seq)
            + framed(self.time)
            + bytes.fromhex(self.head_hash)
        )


@dataclass(frozen=True)
class KeyMade:
    """A key leaf (§5.3)."""

    introduction: str

    def entry(self) -> bytes:
        return framed("mendari.log-key-leaf/1") + framed(self.introduction)


@dataclass(frozen=True)
class Raw:
    """Bytes that are no leaf, where one should be."""

    data: bytes

    def entry(self) -> bytes:
        return self.data


Leaf = Event | Opened | KeyMade | Raw


def laid(opened: Opened, rest: Sequence[Event | KeyMade]) -> list[Leaf]:
    """The leaves of a log: the bridge, then each event linked to the one before it and to the
    last of its stream, with the nonce of its place."""
    leaves: list[Leaf] = [opened]
    chained, last = opened.head_hash, dict[str, int]()
    for index, leaf in enumerate(rest, 1):
        if isinstance(leaf, Event):
            leaf = replace(
                leaf,
                prev_hash=chained,
                org_prev=last.get(leaf.org, 0),
                nonce=drawn(index, 16),
            ).hashed()
            chained, last[leaf.org] = leaf.event_hash, index
        leaves.append(leaf)
    return leaves


def tree_of(leaves: Sequence[Leaf]) -> Tree:
    return Tree([leaf_hash(leaf.entry()) for leaf in leaves])


def numbered(number: int, width: int) -> str:
    digits = f"{number:03d}"
    while len(digits) % 3:
        digits = "0" + digits
    groups = [digits[at : at + 3] for at in range(0, len(digits), 3)]
    named = "/".join([*(f"x{group}" for group in groups[:-1]), groups[-1]])
    return named if width == 256 else f"{named}.p/{width}"


def tiled(leaves: Sequence[Leaf]) -> dict[str, bytes]:
    """The tiles and entry bundles of a log's leaves (§8.1), by their path."""
    files: dict[str, bytes] = {}
    entries = [leaf.entry() for leaf in leaves]
    for at in range(0, len(entries), 256):
        held = entries[at : at + 256]
        bundle = b"".join(len(one).to_bytes(2, "big") + one for one in held)
        files[f"tile/entries/{numbered(at // 256, len(held))}"] = bundle
    tree, level, under = tree_of(leaves), 0, 1
    while len(entries) // under:
        count = len(entries) // under
        hashes = [tree.mth(n * under, (n + 1) * under) for n in range(count)]
        for at in range(0, count, 256):
            held = hashes[at : at + 256]
            files[f"tile/{level}/{numbered(at // 256, len(held))}"] = b"".join(held)
        level, under = level + 1, under * 256
    return files


def exported(
    leaves: Sequence[Leaf], keys: str, notes: Sequence[str], checkpoint: str | None = None
) -> dict[str, bytes]:
    """An export directory's files (§8.2): `checkpoint` the last head unless told another."""
    heads = "".join(json.dumps({"note": held}) + "\n" for held in notes)
    return {
        **tiled(leaves),
        "log-keys.json": keys.encode(),
        "heads.jsonl": heads.encode(),
        "checkpoint": (notes[-1] if checkpoint is None else checkpoint).encode(),
    }
