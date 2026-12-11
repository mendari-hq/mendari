# SPDX-License-Identifier: Apache-2.0
"""What a client keeps of an engine's log, per origin, and checks (docs/spec/log.md section 10.3;
ADR-0039, point 6): `LogHeads`, the state in `~/.config/mendari/log-heads.json`, each step of it
`mendari.log_format`'s (`client_head`, `client_receipt`, `client_export`), read from the file
before the step and written back after it; and the pending receipts of the answers this client
was given, each kept until its full receipt is checked against it.

The file holds, per origin: the trust entry the state was kept under (a state kept under another
entry is not this one's: configured anew, it starts anew), the last head accepted (`K`, its note),
the introductions accepted (`I`, their notes), the heads no export has covered yet (`U`, sizes and
this client's clock then), the evidence of a fork, which refuses everything of the origin until a
person clears it (removes the origin's state), whether a roll back was said since a head of this
size was kept, and the pending receipts by decision: the receipt and the answer's commitment
(`answer_sha256`), never the answer. It is its owner's alone (`0600`), written whole or not at all,
and one process at a time changes it where the system has `fcntl`."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mendari import log_format
from mendari.log_format import Client as State
from mendari.log_format import ForkEvidence, Head, Outcome, Proved, TrustEntry

try:  # a lock between processes where the system has one
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

STATE_FORMAT = "mendari.client-log-heads/1"
NO_TRUST_ENTRY = "no_trust_entry"
NO_EXPORT = "no_export"


class LogCheckFailed(Exception):
    """A check of the log that did not pass: `code` the specification's (section 11), `at` its
    size or index where it has one."""

    def __init__(self, code: str, at: int | None = None, detail: str = ""):
        place = "" if at is None else f" at {at}"
        super().__init__(f"the log's check failed: {code}{place}{detail and f' ({detail})'}")
        self.code, self.at = code, at


class SplitView(LogCheckFailed):
    """Two histories of one origin (`fork`): `evidence` shows them, to anyone who holds the trust
    entry. Everything of the origin is refused from then on, until a person clears its state."""

    def __init__(self, evidence: ForkEvidence | None, at: int | None = None):
        super().__init__(log_format.FORK, at, "two histories of one log: keep the evidence")
        self.evidence = evidence


@dataclass(frozen=True)
class LogTrust:
    """How a client checks a log: its trust entry, from configuration only (never the engine's
    word), and where the log's export is published (a folder or an `https://` URL; None: no
    export is checked)."""

    entry: TrustEntry
    export: str | None = None


@dataclass(frozen=True)
class ExportChecked:
    """An export check that found nothing wrong: whether every head this client accepted is
    covered by an export it checked (`verified`), and the export's head."""

    verified: bool
    head: Head
    code: str | None = None


@dataclass(frozen=True)
class Pending:
    """A pending receipt this client was given with an answer, kept until its full receipt is
    checked: the receipt as served, and the answer's commitment where its salt was given."""

    receipt: bytes
    answer_sha256: str | None


def raised(outcome: Outcome) -> None:
    """The failure an outcome says, raised; nothing where it says none."""
    if outcome.code == log_format.FORK:
        raise SplitView(outcome.client.evidence, outcome.at)
    if outcome.code is not None:
        raise LogCheckFailed(outcome.code, outcome.at)


def default_path() -> Path:
    return Path.home() / ".config" / "mendari" / "log-heads.json"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _entry_shown(entry: TrustEntry) -> dict[str, Any]:
    keys = [log_format.key_text(key) for key in entry.keys]
    return {"origin": entry.origin, "kind": entry.kind, "from": entry.start, "keys": keys}


def _evidence_shown(evidence: ForkEvidence | None) -> dict[str, Any] | None:
    if evidence is None:
        return None
    return {
        "heads": list(evidence.heads),
        "proof": [_b64(hashed) for hashed in evidence.proof],
        "held": list(evidence.held),
        "lists": [list(side) for side in evidence.lists],
    }


def _evidence_of(shown: dict[str, Any] | None) -> ForkEvidence | None:
    if shown is None:
        return None
    return ForkEvidence(
        tuple(shown["heads"]),
        tuple(base64.b64decode(hashed) for hashed in shown["proof"]),
        tuple(shown["held"]),
        tuple(tuple(side) for side in shown["lists"]),
    )


def _shown(state: State) -> dict[str, Any]:
    return {
        "entry": _entry_shown(state.entry),
        "note": state.note,
        "introductions": [introduction.note for introduction in state.introductions],
        "uncovered": [list(waiting) for waiting in state.uncovered],
        "evidence": _evidence_shown(state.evidence),
        "rolled_back": state.rolled_back,
    }


def _state_of(entry: TrustEntry, kept: dict[str, Any]) -> State:
    """The state kept for `entry`'s origin; a fresh one where it was kept under another entry."""
    if kept.get("entry") != _entry_shown(entry):
        return State(entry)
    note = str(kept["note"])
    head = None
    if note:  # accepted when it was kept: read again, not verified again
        head = log_format.read_head(log_format.read_note(note).text, entry.kind)
    return State(
        entry,
        note,
        head,
        tuple(log_format.read_introduction(held) for held in kept["introductions"]),
        tuple((int(size), int(clock)) for size, clock in kept["uncovered"]),
        _evidence_of(kept["evidence"]),
        bool(kept["rolled_back"]),
    )


class LogHeads:
    """The client's state of each origin, in `path` (`~/.config/mendari/log-heads.json`)."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else default_path()

    # -- the file ---------------------------------------------------------------------------

    @contextlib.contextmanager
    def _held(self) -> Iterator[dict[str, Any]]:
        """The file's document, changed in the block and written back whole after it, one
        process at a time."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = self.path.with_name(f".{self.path.name}.lock")
        descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
            document = self._read()
            before = json.dumps(document, sort_keys=True)
            yield document
            if json.dumps(document, sort_keys=True) != before:
                self._write(document)
        finally:
            os.close(descriptor)  # and its lock with it

    def _read(self) -> dict[str, Any]:
        try:
            document = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            return {"format": STATE_FORMAT, "origins": {}}
        if not isinstance(document, dict) or document.get("format") != STATE_FORMAT:
            raise ValueError(f"{self.path} is not a client's log state ({STATE_FORMAT})")
        return document

    def _write(self, document: dict[str, Any]) -> None:
        descriptor, partial = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as written:
                json.dump(document, written, separators=(",", ":"))
                written.flush()
                os.fsync(written.fileno())
            os.chmod(partial, 0o600)
            os.replace(partial, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(partial)
            raise

    @staticmethod
    def _origin(document: dict[str, Any], entry: TrustEntry) -> dict[str, Any]:
        origins: dict[str, Any] = document.setdefault("origins", {})
        kept = origins.get(entry.origin)
        if not isinstance(kept, dict) or kept.get("entry") != _entry_shown(entry):
            kept = {**_shown(State(entry)), "pending": {}}
            origins[entry.origin] = kept
        return kept

    def _stepped(self, document: dict[str, Any], entry: TrustEntry, outcome: Outcome) -> None:
        kept = self._origin(document, entry)
        kept.update(_shown(outcome.client))

    # -- the steps (section 10.3) ------------------------------------------------------------

    def state(self, entry: TrustEntry) -> State:
        """What is kept of `entry`'s origin."""
        kept = self._read().get("origins", {}).get(entry.origin)
        return State(entry) if not isinstance(kept, dict) else _state_of(entry, kept)

    def head(
        self,
        entry: TrustEntry,
        note: str,
        clock: int,
        *,
        proof: Sequence[bytes] = (),
        log_keys: bytes | None = None,
        newest: bool = False,
    ) -> Outcome:
        """A head the engine served (`client_head`)."""
        with self._held() as document:
            state = _state_of(entry, self._origin(document, entry))
            outcome = log_format.client_head(
                state, note, clock, proof=proof, log_keys=log_keys, newest=newest
            )
            self._stepped(document, entry, outcome)
        return outcome

    def receipt(
        self,
        entry: TrustEntry,
        data: bytes,
        clock: int,
        *,
        proof: Sequence[bytes] = (),
        log_keys: bytes | None = None,
        pending: bytes | None = None,
        answer: log_format.Answer | None = None,
    ) -> tuple[Outcome, Proved | None]:
        """A full receipt (`client_receipt`), with the pending one and the answer where given."""
        with self._held() as document:
            state = _state_of(entry, self._origin(document, entry))
            outcome, proved = log_format.client_receipt(
                state, data, clock, proof=proof, log_keys=log_keys, pending=pending, answer=answer
            )
            self._stepped(document, entry, outcome)
        return outcome, proved

    def export(
        self,
        entry: TrustEntry,
        note: str,
        log_keys: bytes,
        clock: int,
        *,
        proof: Sequence[bytes] = (),
    ) -> Outcome:
        """The export's newest head and key document, read as one snapshot (`client_export`)."""
        with self._held() as document:
            state = _state_of(entry, self._origin(document, entry))
            outcome = log_format.client_export(state, note, log_keys, clock, proof=proof)
            self._stepped(document, entry, outcome)
        return outcome

    # -- pending receipts --------------------------------------------------------------------

    def keep(self, entry: TrustEntry, subject: str, pending: Pending) -> None:
        """A pending receipt kept until its full one is checked against it."""
        with self._held() as document:
            kept = self._origin(document, entry)
            kept.setdefault("pending", {})[subject] = {
                "receipt": pending.receipt.decode(),
                "answer_sha256": pending.answer_sha256,
            }

    def pending(self, entry: TrustEntry, subject: str) -> Pending | None:
        kept = self._read().get("origins", {}).get(entry.origin)
        if not isinstance(kept, dict) or kept.get("entry") != _entry_shown(entry):
            return None
        held = kept.get("pending", {}).get(subject)
        if not isinstance(held, dict):
            return None
        return Pending(str(held["receipt"]).encode(), held.get("answer_sha256"))

    def checked(self, entry: TrustEntry, subject: str) -> None:
        """A pending receipt whose full one was checked against it: no longer kept."""
        with self._held() as document:
            self._origin(document, entry).get("pending", {}).pop(subject, None)


def commitment_of(route: str, body: bytes, pending: bytes) -> str | None:
    """An answer's commitment under the salt its pending receipt gives (None: it gives none)."""
    salt = log_format.read_pending(pending).salt
    if salt is None:
        return None
    return log_format.answer_commitment(salt, log_format.answer_view(route, body))


__all__ = [
    "NO_EXPORT",
    "NO_TRUST_ENTRY",
    "STATE_FORMAT",
    "ExportChecked",
    "LogCheckFailed",
    "LogHeads",
    "LogTrust",
    "Pending",
    "SplitView",
    "commitment_of",
    "raised",
]
