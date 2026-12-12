# SPDX-License-Identifier: Apache-2.0
"""A registry pull's log (docs/spec/log.md sections 7.4, 10.3 and 10.6).

The verifier takes a whole pull. The network can stop between any two steps. Keep the
introductions before asking for the head and the head before asking for the recalled list.
Keep the entire authenticated set with that registry's pin before any cache work, including
on a refusal. Check the entire transcript with the original state, the original
archive bytes and the locally computed digest before returning anything. Compare the saved
state again at that point, even on an unchanged head or a registry with no log.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from mendari import log_format as fmt
from mendari.core import clock
from mendari.errors import HubError
from mendari.hub import acceptance

if TYPE_CHECKING:
    from mendari.hub.client import RegistryClient

_LOG = logging.getLogger(__name__)
PIN = "@log"  # never a namespace
AGE_ENV = "MENDARI_REGISTRY_MAX_HEAD_AGE_S"
_NOTE_CAP = fmt.MAX_HEAD_LINE_BYTES + 1024  # note, origin and JSON wrapping
_PROOF_CAP = (fmt.MAX_CONSISTENCY_HASHES + 1) * 64 + 64
Compare = Callable[[str, Mapping[str, Any], Mapping[str, Any]], bool]


class Withdrawn(HubError):
    """The head commits to a list that withdraws this version."""

    def __init__(self, message: str) -> None:
        super().__init__(message, 409)


class LogChange(dict[str, Any]):
    """A verified change. Only a machine's interrupted-write journal needs its proof."""

    def __init__(self, shown: dict[str, Any], proof: tuple[bytes, ...]) -> None:
        super().__init__({PIN: shown})
        self.proof = proof


class Moved(Exception):
    """Another pull changed the snapshot. Retry, but never discard proof of a fork."""

    def __init__(
        self,
        outcome: fmt.Outcome | None = None,
        keys: bytes | None = None,
        verified: _Withdrawals | None = None,
    ) -> None:
        self.outcome, self.keys, self.verified = outcome, keys, verified


def unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A duplicate member must not hide a log, a pinned key or a revocation."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def max_age_ms() -> int:
    seconds = os.environ.get(AGE_ENV)
    if seconds is None:
        return fmt.MAX_HEAD_AGE_MS
    value = seconds.strip()
    if value.isascii() and value.isdigit() and len(value) <= 5:
        age = int(value) * 1000
        if fmt.MIN_HEAD_AGE_MS <= age <= fmt.MAX_HEAD_AGE_MS:
            return age
    raise HubError(f"{AGE_ENV} is a whole number of seconds from 300 to 21600")


@dataclass(frozen=True)
class _Withdrawals:
    """One cumulative set, in the order committed to by the signed note. Section 10.6
    commits to the version and event hash, never the index, reason or severity."""

    note: str
    commitment: bytes
    versions: dict[str, str]


_EMPTY = _Withdrawals("", fmt.recalls_hash(()), {})


def _shown(state: fmt.Client, known: _Withdrawals) -> dict[str, Any]:
    evidence = state.evidence
    # No export on a pull. Section 10.3 permits keeping the ends of U in this case.
    waiting = state.uncovered
    if len(waiting) > 2:
        waiting = (waiting[0], waiting[-1])
    saved: dict[str, Any] = {
        "root": {
            "origin": state.entry.origin,
            "keys": [fmt.key_text(key) for key in state.entry.keys],
        },
        "note": state.note,
        "introductions": [intro.note for intro in state.introductions],
        "rolled_back": state.rolled_back,
        "uncovered": [list(item) for item in waiting],
        "evidence": None
        if evidence is None
        else {
            "heads": list(evidence.heads),
            "proof": [base64.b64encode(value).decode() for value in evidence.proof],
            "held": list(evidence.held),
            "lists": [list(side) for side in evidence.lists],
        },
    }
    if known.versions:
        # JSON object keys may be sorted when saving pins. Preserve the signed order.
        saved["withdrawals"] = {
            "note": known.note,
            "entries": [list(pair) for pair in known.versions.items()],
        }
    return saved


def _kept_head(note: str, entries: list[fmt.TrustEntry]) -> fmt.Head:
    # A kept note may predate introductions accepted alongside a subsequently refused
    # head. Section 10.3 permits verifying our own notes under a prefix of I.
    for entry in reversed(entries):
        try:
            return fmt.verify_head(note, entry)
        except fmt.LogRefused:
            continue
    raise ValueError


def _withdrawals(saved: Any, head: fmt.Head | None, entries: list[fmt.TrustEntry]) -> _Withdrawals:
    """Recheck the signed set, even while a later accepted head awaits its own list."""
    note, pairs = saved["note"], saved["entries"]
    if (
        not isinstance(note, str)
        or not isinstance(pairs, list)
        or len(pairs) > fmt.MAX_RECALLS_BYTES // 64
    ):
        raise ValueError
    signed = _kept_head(note, entries)
    # Use the verifier's field checks. The index is deliberately absent from the pin.
    recalls = [
        fmt._read_recall({"version": version, "event_hash": event, "index": fmt.Number("0")})
        for version, event in pairs
    ]
    commitment = fmt.recalls_hash(recalls)
    if (
        head is None
        or signed.size > head.size
        or (signed.size == head.size and (signed.root, signed.recalls) != (head.root, head.recalls))
        or signed.recalls != commitment
    ):
        raise ValueError
    return _Withdrawals(note, commitment, dict(pairs))


def _kept(saved: Any) -> tuple[fmt.Client, _Withdrawals]:
    """Never read a broken pin as an empty log. A kept fork preempts every network call."""
    try:
        root = acceptance.log_root(saved["root"])
        if saved["evidence"] is not None:
            raise HubError("registry log refused: fork")
        note = saved["note"]
        notes = saved["introductions"]
        if (
            not isinstance(note, str)
            or not isinstance(notes, list)
            or len(notes) > fmt.MAX_INTRODUCTIONS
        ):
            raise ValueError
        introductions = tuple(fmt.read_introduction(value) for value in notes)
        entries = [root]
        for introduction in introductions:
            entries.append(fmt.introduced(entries[-1], introduction))
        head = _kept_head(note, entries) if note else None
        waiting = tuple((size, when) for size, when in saved["uncovered"])
        if (
            type(saved["rolled_back"]) is not bool
            or any(type(n) is not int for item in waiting for n in item)
            or (head is None and (waiting or saved["rolled_back"]))
            or (head and (not waiting or waiting[-1][0] != head.size))
            or (waiting and waiting[0][0] < 1)
            or (len(waiting) > 1 and waiting[0][0] >= waiting[-1][0])
        ):
            raise ValueError
        state = fmt.Client(
            root, note, head, introductions, waiting, rolled_back=saved["rolled_back"]
        )
        known = (
            _withdrawals(saved["withdrawals"], head, entries) if "withdrawals" in saved else _EMPTY
        )
        if _shown(state, known) != saved:
            raise ValueError
        return state, known
    except (AttributeError, KeyError, TypeError, ValueError):
        raise HubError("the registry log's pinned state cannot be read") from None


def withdrawn(saved: Any, subject: str, root: object) -> bool:
    """A local decision uses the same authenticated state as a pull. An interrupted
    update cannot turn a missing list into clearance, or erase the previous set."""
    if saved is None and root is None:
        return False  # no log known for a legacy copy
    state, known = _kept(saved)
    if state.head is None or (root is not None and fmt.entry_hash(state.entry).hex() != root):
        raise HubError("the agent's registry log pin is missing or changed")
    if subject in known.versions:
        return True
    if state.rolled_back or state.head.recalls != known.commitment:
        raise HubError("the registry's signed withdrawal list is unavailable")
    return False


def _digest(registry: str, value: Any) -> str:
    data = json.dumps([registry, value], sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def checkpoint(registry: str, saved: dict[str, Any]) -> dict[str, str]:
    """An independent binding to this registry, original root and exact accepted state."""
    entry = acceptance.log_root(saved["root"])
    return {
        "format": "mendari.registry-pin/1",
        "registry": hashlib.sha256(registry.encode()).hexdigest(),
        "root": fmt.entry_hash(entry).hex(),
        "digest": _digest(registry, saved),
    }


def prepared(registry: str, before: Any, change: LogChange) -> dict[str, Any]:
    """The verified successor, recoverable even after losing power between replacements."""
    after = change[PIN]
    result: dict[str, Any] = checkpoint(registry, after)
    previous = _digest(registry, before)
    proof = [digest.hex() for digest in change.proof]
    result["pending"] = {
        "previous": previous,
        "state": after,
        "proof": proof,
        "binding": _digest(registry, [previous, result["digest"], proof]),
    }
    return result


def _extends(before: Any, after: dict[str, Any], proof: list[bytes]) -> None:
    # A fork record must survive a crash too. Only strip the evidence to validate
    # the frozen state. The actual committed state still refuses every future use.
    successor, known = _kept(
        {**after, "evidence": None} if after["evidence"] is not None else after
    )
    if before is None:
        if proof or successor.head is not None:
            raise ValueError
        return
    prior, earlier = _kept(before)
    if (
        prior.entry != successor.entry
        or prior.introductions != successor.introductions[: len(prior.introductions)]
        or not earlier.versions.items() <= known.versions.items()
    ):
        raise ValueError
    old, new = prior.head, successor.head
    if old is None:
        if proof:
            raise ValueError
        return
    if new is None or new.size < old.size or new.time < old.time:
        raise ValueError
    if new.size == old.size and (
        new.recalls != old.recalls or (prior.rolled_back and not successor.rolled_back)
    ):
        raise ValueError
    if old.recalls != earlier.commitment and old.recalls != new.recalls:
        raise ValueError
    fmt.verify_consistency(old.size, new.size, proof, old.root, new.root)


def recover(
    registry: str, pins: Mapping[str, Any], witness: Any, *, locked: bool
) -> dict[str, Any] | None:
    """Check the two files, returning the exact next log pin only for a pending commit.
    The caller must hold the machine lock to finish a write. An offline decision never does."""
    try:
        if witness is None:
            if PIN in pins:
                raise ValueError
            return None
        if not isinstance(witness, dict):
            raise ValueError
        current = pins.get(PIN)
        if PIN in pins and not isinstance(current, dict):
            raise ValueError
        if "pending" not in witness:
            if current is None or witness != checkpoint(registry, current):
                raise ValueError
            return None
        if not locked:
            raise ValueError
        pending = witness["pending"]
        if not isinstance(pending, dict) or set(pending) != {
            "previous",
            "state",
            "proof",
            "binding",
        }:
            raise ValueError
        state = pending["state"]
        if not isinstance(state, dict):
            raise ValueError
        final = checkpoint(registry, state)
        if witness != {**final, "pending": pending}:
            raise ValueError
        previous, hashes = pending["previous"], pending["proof"]
        if (
            not isinstance(hashes, list)
            or len(hashes) > fmt.MAX_CONSISTENCY_HASHES
            or any(not isinstance(h, str) or len(h) != 64 for h in hashes)
            or pending["binding"] != _digest(registry, [previous, final["digest"], hashes])
        ):
            raise ValueError
        if current != state:
            if previous != _digest(registry, current):
                raise ValueError
            _extends(current, state, [bytes.fromhex(h) for h in hashes])
        return state
    except (AttributeError, KeyError, ValueError, TypeError, RecursionError, fmt.LogRefused):
        raise HubError("the registry log's pinned state cannot be read") from None


def _note(data: bytes, *, origin: str | None = None) -> str:
    value = fmt.parsed(data)
    fields = {"note"} if origin is None else {"origin", "note"}
    if not isinstance(value, dict) or set(value) != fields or not isinstance(value["note"], str):
        raise fmt.LogRefused(fmt.MALFORMED)
    if origin is not None and value["origin"] != origin:
        raise fmt.LogRefused(fmt.ORIGIN)
    return value["note"]


def _proof(data: bytes, size: int) -> tuple[bytes, ...]:
    """A bad unsigned proof cannot be evidence. Only canonical, 32-byte hashes reach the
    verifier, which distinguishes a proven fork from a proof that simply fails."""
    try:
        body = fmt.parsed(data)
        if (
            not isinstance(body, dict)
            or set(body) != {"proof"}
            or not isinstance(body["proof"], list)
        ):
            raise ValueError
        if len(body["proof"]) > fmt.MAX_CONSISTENCY_HASHES:
            raise fmt.LogRefused(fmt.TOO_LARGE, size)
        result = []
        for text in body["proof"]:
            value = base64.b64decode(text, validate=True)
            if len(value) != fmt.HASH_BYTES or base64.b64encode(value).decode() != text:
                raise ValueError
            result.append(value)
        return tuple(result)
    except fmt.LogRefused as error:
        if error.code == fmt.TOO_LARGE:
            raise
        raise fmt.LogRefused(fmt.CONSISTENCY, size) from None
    except (ValueError, TypeError):
        raise fmt.LogRefused(fmt.CONSISTENCY, size) from None


class PullLog:
    """One attempt, at the pin snapshot taken before its first HTTP request."""

    def __init__(
        self, registry: RegistryClient, pins: Mapping[str, Any], compare: Compare, max_age: int
    ) -> None:
        self.registry = registry
        self.compare = compare
        self.max_age = max_age
        self.before: fmt.Client | None = None
        self.known = _EMPTY
        if PIN in pins:
            self.before, self.known = _kept(pins[PIN])
        self.current = self.before
        self.expected = {PIN: pins.get(PIN)}
        self.transcript: fmt.Pull | None = None
        self.publication: fmt.Proved | None = None

    def _get(self, name: str, cap: int, **params: str | int) -> bytes:
        status, data = self.registry.log_read(name, cap, **params)
        if status != 200:
            raise HubError(f"the registry log's {name} answered HTTP {status}")
        return data

    def _save(
        self,
        outcome: fmt.Outcome,
        keys: bytes | None = None,
        verified: _Withdrawals | None = None,
        proof: tuple[bytes, ...] = (),
    ) -> None:
        known = verified or self.known
        shown = _shown(outcome.client, known)
        if shown != self.expected[PIN]:
            if not self.compare(self.registry.url, self.expected, LogChange(shown, proof)):
                raise Moved(outcome, keys, verified)
            self.expected[PIN] = shown
        self.current, self.known = outcome.client, known

    def _keep(
        self, outcome: fmt.Outcome, keys: bytes | None = None, *, proof: tuple[bytes, ...] = ()
    ) -> fmt.Client:
        head = outcome.client.head
        if (
            outcome.code is None
            and self.current is not None
            and self.current.head is not None
            and head is not None
            and self.current.head.recalls != head.recalls
            and self.current.head.recalls != self.known.commitment
        ):
            # Another process may still be reading the list of the head we started
            # from. Resolve that one outstanding commitment before superseding it.
            self._recalls(self.current)
        prior = self.current.head if self.current else None
        advancing = prior is not None and head is not None and prior.size < head.size
        self._save(outcome, keys, proof=proof if advancing else ())
        if outcome.code is not None:
            raise HubError(f"registry log refused: {fmt.LogRefused(outcome.code, outcome.at)}")
        return outcome.client

    def _recalls(self, state: fmt.Client) -> bytes:
        """Section 10.6 step 4, for every version, before the requested one is used.
        A new commitment may only add withdrawals. A failed write leaves the signed
        head pending and the previous set intact, never an empty replacement."""
        head = state.head
        assert head is not None
        data = self._get("recalls", fmt.MAX_RECALLS_BYTES, size=head.size)
        listed = fmt.read_recalls(data)
        commitment = fmt.recalls_hash(listed.recalls)
        if (listed.origin, listed.size, commitment) != (head.origin, head.size, head.recalls):
            raise fmt.LogRefused(fmt.RECALLS, head.size)
        if commitment != self.known.commitment:
            versions = {recall.version: recall.event_hash for recall in listed.recalls}
            self._remember(state, _Withdrawals(state.note, commitment, versions))
        return data

    def _remember(self, state: fmt.Client, verified: _Withdrawals) -> None:
        assert state.head is not None and state.head.recalls == verified.commitment
        if not self.known.versions.items() <= verified.versions.items():
            raise fmt.LogRefused(fmt.RECALLS, state.head.size)
        self._save(fmt.Outcome(state), verified=verified)

    @property
    def root(self) -> str | None:
        """Stable through signing-key introductions, specific to this log and origin."""
        return fmt.entry_hash(self.before.entry).hex() if self.before is not None else None

    def _between(self, state: fmt.Client, head: fmt.Head) -> tuple[bytes, ...]:
        if state.head is None or head.size == state.head.size:
            return ()
        start, end = sorted((state.head.size, head.size))
        data = self._get("proof/consistency", _PROOF_CAP, **{"from": start, "to": end})
        return _proof(data, head.size)

    def _resume(self, moved: Moved) -> None:
        """Compare a losing writer's signed material against the winner before re-fetching.
        The registry need never show it again. A head read earlier is no longer the newest,
        so compare it as such, with a new proof if needed, without reporting rollback."""
        outcome = moved.outcome
        if outcome is None:
            return  # the last, read-only comparison lost: the state had already been saved
        previous = outcome.client
        if self.before is None or self.before.entry != previous.entry:
            raise HubError("the registry log's pinned root changed during verification")
        if moved.verified is not None:
            # The head was already pinned. Only the list write lost. A different
            # commitment had to resolve ours first (_keep). For the same commitment
            # keep the authenticated contents under the winner's note before any HTTP.
            if (
                self.before.head is not None
                and self.before.head.recalls == moved.verified.commitment
                and self.known.commitment != moved.verified.commitment
            ):
                self._remember(self.before, replace(moved.verified, note=self.before.note))
            return
        if previous.evidence is not None:
            state = replace(self.before, evidence=previous.evidence)
            self._keep(fmt.Outcome(state, fmt.FORK, outcome.at))
        elif moved.keys is not None:
            self.before = self._keep(fmt._prepared(self.before, moved.keys), moved.keys)
        elif previous.head is not None:
            proof = self._between(self.before, previous.head)
            self.before = self._keep(
                fmt.client_head(self.before, previous.note, clock.epoch_ms(), proof=proof),
                proof=proof,
            )

    def resume(self, moved: Moved) -> None:
        try:
            self._resume(moved)
        except fmt.LogRefused as error:
            raise HubError(f"registry log refused: {error}") from None

    def read(self, subject: str | None, authority: acceptance.Authority | None) -> None:
        """Verify the signed list, then the publication if a version is available."""
        try:
            self._read(subject, authority)
        except fmt.LogRefused as error:
            if error.code == fmt.RECALLED:
                raise Withdrawn("registry log refused: recalled") from None
            raise HubError(f"registry log refused: {error}") from None

    def _read(self, subject: str | None, authority: acceptance.Authority | None) -> None:
        shipped = authority.log if authority else None
        status, keys = self.registry.log_read("keys", fmt.MAX_KEYS_BYTES)
        if status == 404:
            head_status, _ = self.registry.log_read("head", _NOTE_CAP)
            if head_status == 404 and self.before is None and shipped is None:
                if authority is None:
                    self.expected["@registry"] = None
                _LOG.warning("This registry serves no log. Its withdrawals cannot be verified.")
                return
            raise HubError(f"registry log unavailable (keys HTTP 404, head HTTP {head_status})")
        if status != 200:
            raise HubError(f"the registry log's keys answered HTTP {status}")
        if authority is None:
            raise HubError("a registry log needs a trusted registry signing key")
        if self.before is None:
            root = shipped or fmt.root_entry(
                _note(self._get("root", _NOTE_CAP)), authority.key.public_bytes_raw()
            )
            self.before = fmt.Client(root)
        elif shipped is not None and shipped != self.before.entry:
            raise HubError("the shipped registry log root differs from the pinned one")

        # These are the verifier's own intermediate steps. A later HTTP failure cannot
        # undo a key rotation, a fork or a larger tree that already covers a recall.
        state = self._keep(fmt._prepared(self.before, keys), keys)
        note = _note(self._get("head", _NOTE_CAP), origin=state.entry.origin)
        head = fmt.verify_head(note, state.entry, state.introductions)
        now = clock.epoch_ms()
        fmt.check_clock(head, now)
        if now - head.time > self.max_age:
            raise fmt.LogRefused(fmt.STALE, head.size)
        proof = self._between(state, head)
        kept = self._keep(fmt.client_head(state, note, now, proof=proof, newest=True), proof=proof)
        if kept.head is not None and head.size < kept.head.size:
            raise fmt.LogRefused(fmt.ROLLED_BACK, head.size)
        recalls = self._recalls(kept)
        if subject is None:
            return
        pull = fmt.Pull(subject, note, proof, recalls, b"", b"", "", keys)
        if subject in self.known.versions:
            raise fmt.LogRefused(fmt.RECALLED)
        receipt = self._get(
            "receipts", fmt.MAX_RECEIPT_BYTES, version=subject, size=head.size, time=head.time
        )
        # Section 10.6 step 5 precedes the download. Reject even if the archive endpoint
        # is down or the publisher listing that follows would otherwise be pinned.
        held = fmt.read_receipt(receipt)
        if held.payload is None:
            raise fmt.LogRefused(fmt.MALFORMED)
        if held.note != note:
            raise fmt.LogRefused(fmt.INCLUSION, held.index)
        self.publication = fmt.verify_receipt(receipt, state.entry, state.introductions)
        self.transcript = replace(pull, receipt=receipt)

    def check_archive(self, downloaded: str) -> None:
        """A download already refused by its metadata is never unpacked. Say when it also
        differs from the signed publication, before any local digest can be computed."""
        if self.publication is not None:
            payload = self.publication.payload
            if payload is None or payload.get("archive_sha256") != downloaded:
                raise HubError(f"registry log refused: artifact at {self.publication.index}")

    def finish(self, data: bytes, digest: str) -> None:
        """The complete pull, checked at the time the archive is ready. Also compare a
        no-op with durable state: another pull may have learned of a log, fork or withdrawal."""
        if self.transcript is not None:
            assert self.before is not None
            outcome = fmt.verify_pull(
                self.before,
                replace(self.transcript, archive=data, digest=digest),
                clock.epoch_ms(),
                max_age=self.max_age,
            )
            if outcome.code is not None:
                raise HubError(f"registry log refused: {fmt.LogRefused(outcome.code, outcome.at)}")
        self.recheck()

    def recheck(self) -> None:
        """The snapshot is current even for a legacy cache hit or deletion."""
        if not self.compare(self.registry.url, self.expected, {}):
            raise Moved
