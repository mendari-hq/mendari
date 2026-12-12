# SPDX-License-Identifier: Apache-2.0
"""The log's keys and heads (docs/spec/log.md section 7; ADR-0039, point 4): which key is in force,
from the first key and the introductions the log holds; a head signed by it; the introduction of the
next key, refused where the log's key document has no room for it; and the newest head, as it is
served: read back from the database, where only a committed one is.

The keys are Ed25519 seeds (`settings.log_settings`). A signer holds the key in force and, for a
rotation, the one it introduces; every key before them is public, in the log itself."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import log_format
from mendari.core.log import ENGINE
from mendari.errors import MendariError
from mendari.log_format import ENGINE_LOG, Head, Introduction, LogRefused, TrustEntry, VerifierKey

if TYPE_CHECKING:  # the audit store reads the log's heads to verify it (`tiles.check_log`)
    from mendari.core.audit import AuditStore

NEWEST_HEAD = ENGINE.newest

# The registry serves individual heads to new clients with no prior checkpoint. The last
# event and the latest heartbeat at the preceding size are independent lower bounds. Both
# lookups seek backwards on an existing index. Check the same bounds before extending a head.
REGISTRY_HEAD = (
    "SELECT size, time, root, note, (SELECT e.created_at FROM hub_log_leaves l "
    "JOIN hub_events e ON e.seq = l.seq WHERE l.leaf > 0 AND l.leaf < h.size "
    "AND l.seq IS NOT NULL ORDER BY l.leaf DESC LIMIT 1) AS event_time, "
    "(SELECT p.time FROM hub_log_heads p WHERE p.size < h.size "
    "ORDER BY p.size DESC, p.time DESC LIMIT 1) AS previous_time FROM hub_log_heads h"
)


def check_registry_time(head: Head, row: Mapping[str, Any]) -> None:
    event, previous = row["event_time"], row["previous_time"]
    if (previous is not None and head.time < previous) or (
        event is not None and head.time < log_format.ms(event)
    ):
        raise LogRefused(log_format.TIME, head.size)


@dataclass(frozen=True)
class Anchor:
    """The independent root, its checked introductions and the last protected note."""

    root: TrustEntry
    introductions: tuple[Introduction, ...] = ()
    note: str | None = None


def newest_head(store: AuditStore) -> str | None:
    """The newest committed head's note, None while no head was signed: the only way a head leaves
    the log. A head is signed before its write commits, and one whose write did not is no head."""
    with store._db.session(exclusive=False) as db:
        row = db.one(NEWEST_HEAD)
    return None if row is None else str(row["note"])


def verifier_key(origin: str, seed: bytes) -> VerifierKey:
    return log_format.public_of(origin, Ed25519PrivateKey.from_private_bytes(seed))


@dataclass(frozen=True)
class Trusted:
    """What a log's heads are held to: its first entry, the introductions since, in their order,
    and the entry the last of them made, which signs the next head."""

    root: TrustEntry
    introductions: tuple[Introduction, ...]
    entry: TrustEntry

    @classmethod
    def read(
        cls, origin: str, root: str, leaves: Sequence[Mapping[str, Any]], *, kind: str = ENGINE_LOG
    ) -> Trusted:
        """From the first key's text and the key leaves' rows: each introduction is valid against
        the entry before it, and its leaf is where it says."""
        key = log_format.read_key(root)
        if key.name != origin:
            raise LogRefused(log_format.ORIGIN)
        trusted = cls.first(key, kind=kind)
        for leaf in leaves:
            introduction = log_format.read_introduction(str(leaf["introduction"]))
            if leaf["leaf"] != introduction.start - 1:
                raise LogRefused(log_format.KEYS, leaf["leaf"])
            trusted = trusted.then(introduction)
        return trusted

    @classmethod
    def first(cls, key: VerifierKey, *, kind: str = ENGINE_LOG) -> Trusted:
        entry = TrustEntry(key.name, kind, 1, (key,))
        return cls(entry, (), entry)

    def then(self, introduction: Introduction) -> Trusted:
        entry = log_format.introduced(self.entry, introduction)
        return Trusted(self.root, (*self.introductions, introduction), entry)

    def head(self, note: str) -> Head:
        """The head a note holds, verified against the entry in force at its size."""
        return log_format.verify_head(note, self.root, self.introductions)

    def document(self) -> bytes:
        """The log's keys as it publishes them (`mendari.log-keys/1`, section 7.4)."""
        keys = [log_format.key_text(key) for key in self.root.keys]
        said = {
            "format": log_format.KEYS_FORMAT,
            "origin": self.root.origin,
            "kind": self.root.kind,
            "root": {"from": self.root.start, "keys": keys},
            "introductions": [introduction.note for introduction in self.introductions],
        }
        return json.dumps(said, separators=(",", ":")).encode()

    def signers(self, seeds: Sequence[bytes]) -> list[Ed25519PrivateKey]:
        """The private keys of the entry in force, of those this deployment holds, or `keys`: a key
        the log was not rotated to signs nothing of it."""
        held = [Ed25519PrivateKey.from_private_bytes(seed) for seed in seeds]
        signs = {log_format.public_of(self.root.origin, key): key for key in held}
        if not set(self.entry.keys) <= set(signs):
            raise LogRefused(log_format.KEYS)
        return [signs[key] for key in self.entry.keys]

    def introducing(
        self, seeds: Sequence[bytes], following: bytes, start: int, time: int
    ) -> Trusted:
        """With the key of `following` introduced from the size `start` on, its introduction signed
        by the key in force and by itself. Refused (`MendariError`) where the key document would
        pass a cap: the key's leaf could not be taken back, and whoever holds the first key could
        never verify the log again."""
        new = Ed25519PrivateKey.from_private_bytes(following)
        key = log_format.public_of(self.root.origin, new)
        text = log_format.introduction_text(self.entry, start, key, time)
        note = log_format.signed(text, self.root.origin, [*self.signers(seeds), new])
        trusted = self.then(log_format.read_introduction(note))
        try:
            log_format.checked_keys(trusted.document(), self.root)
        except LogRefused as refused:
            if refused.code != log_format.TOO_LARGE:
                raise
            raise MendariError(
                "the log has no room for another key: its life holds at most "
                f"{log_format.MAX_INTRODUCTIONS} introductions, {log_format.MAX_KEYS_BYTES} bytes "
                "with its first key"
            ) from None
        return trusted

    def signed(self, head: Head, seeds: Sequence[bytes]) -> str:
        """A head's note, signed by the key in force: the last introduced."""
        return log_format.signed(log_format.head_text(head), head.origin, self.signers(seeds))
