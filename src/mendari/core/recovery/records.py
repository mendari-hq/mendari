# SPDX-License-Identifier: Apache-2.0
"""An erasure a restored store lacks, as the store makes it again (ADR-0042). Ids and the closed
facts of the first erasure's event, never a text. Below the audit store, which takes these."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from mendari.core import clock
from mendari.core.db import Read
from mendari.errors import JournalUnreachable

# Who an erasure made again names: a person is refused it (`AuditStore.erase_note`,
# `erase_input`, `WrittenStore.close`). Releases through 0.6.0 take it as a person's.
RESTORE_ID = "mendari:restore"

# The reason the one-machine install's restore gives for its hold and its sign-out
# (`deploy/site/restore.py` `REASON`): a chain that has one was put back there.
RESTORED = "restored from a backup"

# The `settings` row that marks a round whose close could not be made again (+ its id, and when):
# the round stays `closing`, so no grader is shown a text of it, and the restore may go on.
WITHHELD = "recovery.round_withheld:"

# The `settings` row of a store whose erasures a recovery journal keeps: the deployment's id and
# the journal's generation (`lane.py`). A store that has it is refused without its journal.
ENROLMENT = "recovery.enrolment"

# The `settings` row of an erasure that was refused while the journal could not be told, or did not
# answer whether it had taken it (+ its operation, and when): it is never made later. Gone once
# the journal has its end, or can have no intent of it any more.
REFUSED = "recovery.refused:"

What = Literal["input", "note", "written_item"]

INPUT_ERASED = "input.erased"
INPUT_PURGED = "input.purged"
NOTE_ERASED = "note.erased"
WRITTEN_ERASED = "written.erased"
ROUND_CLOSED = "written.round_closed"
# The kinds an erasure is chained under. `retention.purged` only counts them.
ERASURE_KINDS = (INPUT_ERASED, INPUT_PURGED, NOTE_ERASED, WRITTEN_ERASED, ROUND_CLOSED)


Kind = Literal["input", "note", "round", "written_item"]
Target = tuple[Kind, str]  # what the recovery journal names by a tag
Fact = tuple[str, str]  # how it was asked: all the journal says of it, and only to its tag key
Asked = tuple[Fact, Sequence[Target]]


def requested(reason: str) -> Fact:
    return "reason", reason


def aged(days: int) -> Fact:
    return "retention_days", str(days)


CLOSING_A_ROUND: Fact = ("round_closed", "")


_ENROLLED = Read("SELECT name FROM settings WHERE name = ?", (ENROLMENT,))
NO_SETTINGS = (
    "this store is enrolled in a recovery journal, and MENDARI_RECOVERY_CUSTODIAN is not set here"
)


class Recorded:
    """What an erasure under way may take, as the journal took it, until when (an instant of the
    engine's clock), and the last event it chained. With no journal: everything the store
    finds, whenever, unless (`unheard`) the store's own row says that one keeps its erasures."""

    def __init__(
        self,
        targets: Iterable[Target] | None = None,
        until: float | None = None,
        *,
        unheard: bool = False,
    ):
        self._targets = None if targets is None else frozenset(targets)
        self._until = until
        self.after: str | None = None  # the hash before the last event it chained
        # What the erasure's opening reads besides its own, last (`opened`).
        self.reads = (_ENROLLED,) if unheard else ()

    def opened(self, found: Sequence[Sequence[Mapping[str, Any]]]) -> None:
        """Under the chain's lock: refuse an erasure no journal would hear of. A process with no
        journal's settings cannot know before that another enrolled the store under it."""
        if self.reads and found[-1]:
            raise JournalUnreachable(NO_SETTINGS)

    def covers(self, kind: Kind, key: object) -> bool:
        return self._targets is None or (kind, str(key)) in self._targets

    def chained(self, events: Sequence[Mapping[str, Any]]) -> None:
        """Its events, under the chain's lock and before its `COMMIT`. Past its time it is refused
        there, so that none is ever made that the journal reckons as ended, or as older."""
        if events:
            if self._until is not None and clock.epoch_s() > self._until:
                raise JournalUnreachable("too long passed since it was recorded")
            self.after = str(events[-1]["prev_hash"])


@dataclass(frozen=True)
class Erasure:
    """One item to erase again: what it is, its id, the subject its event is chained on, the
    first event's kind, and that event's reason or retention days."""

    what: What
    id: str
    subject: str
    kind: str
    reason: str | None = None
    retention_days: int | None = None

    @property
    def round_id(self) -> str:
        return self.subject.removeprefix("written:")
