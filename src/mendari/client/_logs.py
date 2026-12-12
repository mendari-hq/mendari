# SPDX-License-Identifier: Apache-2.0
"""What a client keeps of an engine's log, per origin, and checks (docs/spec/log.md section 10.3;
ADR-0039, point 6): `LogHeads`, the state in `~/.config/mendari/log-heads.json`, each step of it
`mendari.log_format`'s (`client_head`, `client_receipt`, `client_export`), read from the file
before the step and written back after it; and the pending receipts of the answers this client
was given, each kept until its full receipt is checked against it.

The file holds, per origin: the trust entry the state was kept under, the last head accepted (`K`,
its note), the introductions accepted (`I`, their notes), the heads no export has covered yet (`U`,
sizes and this client's clock then), the evidence of a fork, which refuses everything of the origin
until a person clears it (removes the origin's state), whether a roll back was said since a head
of this size was kept, the pending receipts by decision: the receipt and the answer's
commitment (`answer_sha256`), never the answer; and the decisions whose answers' receipts were
refused or dropped (`unchecked`, by decision, why), whose later checks refuse with that.

**Claimed by a step that learned something.** An origin's state is written once a step under the
entry kept something (a head, an introduction): a step that fails under a wrong entry writes
nothing, so it never claims the origin for that entry. Nothing is kept of answers before (`keep`
and `refuse` say `no_head`).

**One entry per origin.** Every client of the machine's user shares the file. A state kept under
another entry for the origin is refused (`another_entry`) and left as it is, the evidence of a fork
with it: a second tool configured with a wrong or a later entry never clears the first's. A person
who means to change the entry removes the origin's state.

**Bounded.** At most `MAX_PENDING` pending receipts are kept per origin, the oldest dropped first,
counted (`dropped`), named to the caller and kept as unchecked; at most `MAX_PENDING` decisions
unchecked, the oldest forgotten first; with no export to check, the heads that wait for one are
the first and the newest only (`exported=False`): the first still goes stale once an export is
configured, and a fork past it is said within `T` of that. It is its owner's alone (`0600`),
written whole or not at all, and one process at a time changes it where the system has `fcntl`,
a lock waited for `LOCK_WAIT_S` at most. A file that cannot be read, written or locked is
`state`."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import tempfile
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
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
ANOTHER_ENTRY = "another_entry"  # the file keeps this origin under another trust entry
STATE = "state"  # the file cannot be read, written or locked
NO_HEAD = "no_head"  # no head verified under the entry yet: nothing of the log is kept
DROPPED = "dropped"  # the decision's pending receipt was dropped past the cap, unchecked
TOO_SLOW = "too_slow"  # a read of the log did not end within the client's timeout
MAX_PENDING = 1_000  # pending receipts kept per origin, the oldest dropped past it
LOCK_WAIT_S = 10.0  # how long another process's hold on the file is waited for
_SCHEME = re.compile(r"\A[A-Za-z][A-Za-z0-9+.-]*://")
LOCK_STEP_S = 0.01  # the pause between two tries of the lock


def _monotonic() -> float:
    """The process's monotonic clock: the client imports nothing of the engine's (ADR-0037)."""
    return time.monotonic()


class LogCheckFailed(Exception):
    """A check of the log that did not pass: `code` the specification's (section 11), `at` its
    size or index where it has one."""

    def __init__(self, code: str, at: int | None = None, detail: str = ""):
        place = "" if at is None else f" at {at}"
        super().__init__(f"the log's check failed: {code}{place}{detail and f' ({detail})'}")
        self.code, self.at = code, at


class Moved(LogCheckFailed):
    """The head kept is no longer the one a step was asked against (another client of the file
    kept another meanwhile): the step wrote nothing, and is asked again with a fresh proof."""

    def __init__(self) -> None:
        super().__init__(STATE, detail="another client of the state file kept another head")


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

    def __post_init__(self) -> None:
        if self.export is not None and _SCHEME.match(self.export) and not _https(self.export):
            raise ValueError("an export is read from a folder or an https:// address")


def _https(where: str) -> bool:
    return where[:8].lower() == "https://"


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


def _unusable(detail: str) -> LogCheckFailed:
    return LogCheckFailed(STATE, detail=f"the log's state file {detail}")


def _another_entry() -> LogCheckFailed:
    return LogCheckFailed(
        ANOTHER_ENTRY,
        detail="the state file keeps this log under another trust entry; nothing was changed. "
        "Remove the log's state from the file to start anew, or give this client a file of its own",
    )


def _state_of(entry: TrustEntry, kept: dict[str, Any]) -> State:
    """The state kept for `entry`'s origin: `another_entry` where it was kept under another."""
    if kept.get("entry") != _entry_shown(entry):
        raise _another_entry()
    try:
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
    except (KeyError, TypeError, ValueError):  # LogRefused among them
        raise _unusable("holds a state that is not in its form") from None


def _ends(waiting: tuple[tuple[int, int], ...]) -> tuple[tuple[int, int], ...]:
    """The heads that wait for an export, cut to the first and the newest."""
    return waiting if len(waiting) <= 2 else (waiting[0], waiting[-1])


class LogHeads:
    """The client's state of each origin, in `path` (`~/.config/mendari/log-heads.json`)."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else default_path()

    # -- the file ---------------------------------------------------------------------------

    @contextlib.contextmanager
    def _held(self) -> Iterator[dict[str, Any]]:
        """The file's document, changed in the block and written back whole after it, one
        process at a time: nothing is written where the block raises."""
        lock = self.path.with_name(f".{self.path.name}.lock")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as error:
            raise _unusable(f"could not be opened ({type(error).__name__})") from None
        try:
            self._locked(descriptor)
            document = self._read()
            before = json.dumps(document, sort_keys=True)
            yield document
            if json.dumps(document, sort_keys=True) != before:
                try:
                    self._write(document)
                except OSError as error:
                    raise _unusable(f"could not be written ({type(error).__name__})") from None
        finally:
            os.close(descriptor)  # and its lock with it

    @staticmethod
    def _locked(descriptor: int) -> None:
        """The file's lock, waited for `LOCK_WAIT_S` at most (where the system has `fcntl`)."""
        if fcntl is None:  # pragma: no cover - Windows
            return
        deadline = _monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if _monotonic() >= deadline:
                    raise _unusable(f"was held by another process for {LOCK_WAIT_S:g} s") from None
                time.sleep(LOCK_STEP_S)
            except OSError as error:
                raise _unusable(f"could not be locked ({type(error).__name__})") from None

    def _read(self) -> dict[str, Any]:
        try:
            document = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            return {"format": STATE_FORMAT, "origins": {}}
        except OSError as error:
            raise _unusable(f"could not be read ({type(error).__name__})") from None
        except (ValueError, RecursionError):
            raise _unusable(f"is not a client's log state ({STATE_FORMAT})") from None
        if (
            not isinstance(document, dict)
            or document.get("format") != STATE_FORMAT
            or not isinstance(document.get("origins", {}), dict)
        ):
            raise _unusable(f"is not a client's log state ({STATE_FORMAT})")
        return document

    def _kept(self, entry: TrustEntry) -> dict[str, Any] | None:
        """What the file keeps of `entry`'s origin, read with no lock (None: nothing);
        `another_entry` where it is kept under another entry."""
        kept = self._read().get("origins", {}).get(entry.origin)
        if kept is None:
            return None
        if not isinstance(kept, dict):
            raise _unusable("holds a state that is not in its form")
        if kept.get("entry") != _entry_shown(entry):
            raise _another_entry()
        return kept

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
        """The origin's state in the document, a new one (not yet in it) where there is none:
        `another_entry` where it is kept under another entry, and nothing is changed."""
        kept = document.setdefault("origins", {}).get(entry.origin)
        if kept is None:
            return {**_shown(State(entry)), "pending": {}}
        if not isinstance(kept, dict):
            raise _unusable("holds a state that is not in its form")
        if kept.get("entry") != _entry_shown(entry):
            raise _another_entry()
        return kept

    def _claimed(self, document: dict[str, Any], entry: TrustEntry) -> dict[str, Any]:
        """The origin's state, where a step under `entry` kept something; `no_head` where none
        did (nothing is kept under an entry no head or introduction verified by), `fork` where it
        holds the evidence of one."""
        kept = self._origin(document, entry)
        if entry.origin not in document["origins"]:
            raise LogCheckFailed(NO_HEAD, detail="no head of the log is kept under its entry yet")
        _no_fork(entry, kept)
        return kept

    def _stepped(
        self,
        document: dict[str, Any],
        entry: TrustEntry,
        kept: dict[str, Any],
        outcome: Outcome,
        exported: bool,
    ) -> Outcome:
        """The step's outcome kept, its waiting heads cut to two where no export is checked. A
        new origin is written only where the step kept something under the entry: one that
        learned nothing (a wrong entry's, whose every check failed) claims nothing."""
        if not exported:
            outcome = replace(
                outcome, client=replace(outcome.client, uncovered=_ends(outcome.client.uncovered))
            )
        origins = document["origins"]
        if entry.origin not in origins:
            if outcome.client == State(entry):
                return outcome
            origins[entry.origin] = kept
        kept.update(_shown(outcome.client))
        return outcome

    def _asked(self, document: dict[str, Any], entry: TrustEntry, against: str | None) -> State:
        """The origin's state for a step: `Moved` where its head is not the one the step's proof
        was fetched against (`against`, the note of the head kept then; None: not compared)."""
        state = _state_of(entry, self._origin(document, entry))
        if against is not None and state.note != against:
            raise Moved()
        return state

    # -- the steps (section 10.3) ------------------------------------------------------------

    def state(self, entry: TrustEntry) -> State:
        """What is kept of `entry`'s origin."""
        kept = self._kept(entry)
        return State(entry) if kept is None else _state_of(entry, kept)

    def head(
        self,
        entry: TrustEntry,
        note: str,
        clock: int,
        *,
        proof: Sequence[bytes] = (),
        log_keys: bytes | None = None,
        newest: bool = False,
        exported: bool = True,
        against: str | None = None,
    ) -> Outcome:
        """A head the engine served (`client_head`). `exported`: whether an export is checked
        (with none, the heads that wait for one are cut to the first and the newest);
        `against`: the note of the head kept when the proof was fetched (`Moved` where another
        is kept now)."""
        with self._held() as document:
            state = self._asked(document, entry, against)
            outcome = log_format.client_head(
                state, note, clock, proof=proof, log_keys=log_keys, newest=newest
            )
            kept = self._origin(document, entry)
            return self._stepped(document, entry, kept, outcome, exported)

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
        exported: bool = True,
        against: str | None = None,
    ) -> tuple[Outcome, Proved | None]:
        """A full receipt (`client_receipt`), with the pending one and the answer where given."""
        with self._held() as document:
            state = self._asked(document, entry, against)
            outcome, proved = log_format.client_receipt(
                state, data, clock, proof=proof, log_keys=log_keys, pending=pending, answer=answer
            )
            kept = self._origin(document, entry)
            return self._stepped(document, entry, kept, outcome, exported), proved

    def export(
        self,
        entry: TrustEntry,
        note: str,
        log_keys: bytes,
        clock: int,
        *,
        proof: Sequence[bytes] = (),
        against: str | None = None,
    ) -> Outcome:
        """The export's newest head and key document, read as one snapshot (`client_export`)."""
        with self._held() as document:
            state = self._asked(document, entry, against)
            outcome = log_format.client_export(state, note, log_keys, clock, proof=proof)
            kept = self._origin(document, entry)
            return self._stepped(document, entry, kept, outcome, True)

    # -- pending receipts --------------------------------------------------------------------

    def keep(self, entry: TrustEntry, subject: str, pending: Pending) -> tuple[str, ...]:
        """A pending receipt kept until its full one is checked against it. One already kept for
        `subject` (an answer replayed, whose receipt carries no salt) stays with its commitment;
        one that names another event is refused (`event_hash`), another commitment (`answer`).
        Past `MAX_PENDING`, the oldest is dropped, counted (`dropped`) and kept as unchecked:
        the decisions dropped are returned. `no_head` where no step under the entry kept
        anything yet, `fork` where the origin holds the evidence of one."""
        named = log_format.read_pending(pending.receipt).event_hash
        with self._held() as document:
            kept = self._claimed(document, entry)
            held = _pendings(kept)
            before = _pending_of(held.get(subject))
            if before is not None:
                if log_format.read_pending(before.receipt).event_hash != named:
                    raise LogCheckFailed(
                        log_format.EVENT_HASH, detail="another pending receipt is kept for it"
                    )
                if before.answer_sha256 is not None:
                    if pending.answer_sha256 not in (None, before.answer_sha256):
                        raise LogCheckFailed(log_format.ANSWER, detail="another answer was kept")
                    return ()
                del held[subject]
            held[subject] = {
                "receipt": pending.receipt.decode(),
                "answer_sha256": pending.answer_sha256,
            }
            dropped = []
            while len(held) > MAX_PENDING:
                oldest = next(iter(held))
                del held[oldest]
                dropped.append(oldest)
                _unchecked(kept)[oldest] = DROPPED
                count = kept.get("dropped", 0)
                kept["dropped"] = (count if isinstance(count, int) else 0) + 1
            _bounded(_unchecked(kept))
            return tuple(dropped)

    def refuse(self, entry: TrustEntry, subject: str, code: str) -> None:
        """The decision `subject`'s answer carried a receipt this client refused (`code`), and
        none of it is kept: its later checks refuse with `code` (`unchecked`). Nothing changes
        where a pending receipt is kept for it (that is what its full one is checked against)."""
        with self._held() as document:
            kept = self._claimed(document, entry)
            if subject not in _pendings(kept):
                _unchecked(kept)[subject] = code
                _bounded(_unchecked(kept))

    def unchecked(self, entry: TrustEntry, subject: str) -> str | None:
        """Why the decision `subject` cannot be checked here (None: it can): its answer's receipt
        refused, or its pending receipt dropped (`dropped`); `fork` where the origin holds the
        evidence of one, before anything else."""
        kept = self._kept(entry)
        if kept is None:
            return None
        _no_fork(entry, kept)
        code = _unchecked(kept).get(subject)
        if code is not None and not isinstance(code, str):
            raise _unusable("holds an unchecked decision that is not in its form")
        return code

    def dropped(self, entry: TrustEntry) -> int:
        """How many pending receipts of the origin were dropped past `MAX_PENDING`."""
        kept = self._kept(entry)
        count = 0 if kept is None else kept.get("dropped", 0)
        return count if isinstance(count, int) else 0

    def holds(self, entry: TrustEntry) -> bool:
        """Whether a step under `entry` kept something of its origin (`another_entry` where
        another entry did)."""
        return self._kept(entry) is not None

    def pending(self, entry: TrustEntry, subject: str) -> Pending | None:
        kept = self._kept(entry)
        return None if kept is None else _pending_of(_pendings(kept).get(subject))

    def checked(self, entry: TrustEntry, subject: str) -> None:
        """A pending receipt whose full one was checked against it: no longer kept."""
        with self._held() as document:
            kept = self._origin(document, entry)
            if entry.origin in document["origins"]:
                _pendings(kept).pop(subject, None)


def _pendings(kept: dict[str, Any]) -> dict[str, Any]:
    """An origin's pending receipts by decision, as the file keeps them (made where none are)."""
    held = kept.setdefault("pending", {})
    if not isinstance(held, dict):
        raise _unusable("holds pending receipts that are not in their form")
    return held


def _no_fork(entry: TrustEntry, kept: dict[str, Any]) -> None:
    """`fork` where the origin's state holds the evidence of one (read only then)."""
    if kept.get("evidence") is not None:
        raise SplitView(_state_of(entry, kept).evidence)


def _unchecked(kept: dict[str, Any]) -> dict[str, Any]:
    """An origin's decisions whose checks refuse, by decision: why (made where none are)."""
    held = kept.setdefault("unchecked", {})
    if not isinstance(held, dict):
        raise _unusable("holds unchecked decisions that are not in their form")
    return held


def _bounded(held: dict[str, Any]) -> None:
    """At most `MAX_PENDING` kept, the oldest forgotten first."""
    while len(held) > MAX_PENDING:
        del held[next(iter(held))]


def _pending_of(held: Any) -> Pending | None:
    """A pending receipt as the file keeps it (None: none); `state` where it is not in its form."""
    if held is None:
        return None
    try:
        commitment = held.get("answer_sha256")
        if commitment is not None and not isinstance(commitment, str):
            raise TypeError
        return Pending(str(held["receipt"]).encode(), commitment)
    except (AttributeError, KeyError, TypeError):
        raise _unusable("holds a pending receipt that is not in its form") from None


def commitment_of(route: str, body: bytes, pending: bytes) -> str | None:
    """An answer's commitment under the salt its pending receipt gives (None: it gives none)."""
    salt = log_format.read_pending(pending).salt
    if salt is None:
        return None
    return log_format.answer_commitment(salt, log_format.answer_view(route, body))


__all__ = [
    "ANOTHER_ENTRY",
    "DROPPED",
    "LOCK_WAIT_S",
    "MAX_PENDING",
    "NO_EXPORT",
    "NO_HEAD",
    "NO_TRUST_ENTRY",
    "STATE",
    "STATE_FORMAT",
    "TOO_SLOW",
    "ExportChecked",
    "LogCheckFailed",
    "LogHeads",
    "LogTrust",
    "Moved",
    "Pending",
    "SplitView",
    "commitment_of",
    "raised",
]
