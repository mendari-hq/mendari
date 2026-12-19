# SPDX-License-Identifier: Apache-2.0
"""An erasure a restored store lacks, as the store makes it again (ADR-0042). Ids and the closed
facts of the first erasure's event, never a text. Below the audit store, which takes these."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

# Who an erasure made again names: a person is refused it (`AuditStore.erase_note`,
# `erase_input`, `WrittenStore.close`). Releases through 0.6.0 take it as a person's.
RESTORE_ID = "mendari:restore"

# The `settings` row that marks a round whose close could not be made again (+ its id, and when):
# the round stays `closing`, so no grader is shown a text of it, and the restore may go on.
WITHHELD = "recovery.round_withheld:"

What = Literal["input", "note", "written_item"]

INPUT_ERASED = "input.erased"
INPUT_PURGED = "input.purged"
NOTE_ERASED = "note.erased"
WRITTEN_ERASED = "written.erased"
ROUND_CLOSED = "written.round_closed"
# The kinds an erasure is chained under. `retention.purged` only counts them.
ERASURE_KINDS = (INPUT_ERASED, INPUT_PURGED, NOTE_ERASED, WRITTEN_ERASED, ROUND_CLOSED)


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
