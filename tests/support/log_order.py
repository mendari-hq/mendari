# SPDX-License-Identifier: Apache-2.0
"""A reader that follows the chain as the log's integrator will (ADR-0039, points 1 and 4): it
reads the events past the last `seq` it read, again and again, and says whenever an event became
visible out of `seq` order. `tests/test_log_order.py` runs it beside eight writers, and
`notes/plans/e5-trials/order_trial.py` beside a writer that is killed."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from mendari.core.audit import AuditStore
from mendari.core.audit._schema import GENESIS

# How far below the last `seq` each read looks again for one that was not there before. A read of
# `seq > last` alone never shows an event that became visible late: it passes over it. One further
# below than this is found at the end (`missed`), which reads the whole chain.
BACK = 256


@dataclass
class OrderReader:
    """What one reader of `store` saw of the chain, and what was wrong with it (`faults`: empty
    while every event became visible in the order of its `seq`, each following the one before)."""

    store: AuditStore
    last: int = 0
    head: str = GENESIS
    seen: dict[int, str] = field(default_factory=dict)  # each event's subject, by its `seq`
    reads: int = 0
    grew: int = 0  # the reads that found an event past the last
    faults: list[str] = field(default_factory=list)

    def read(self) -> list[dict[str, Any]]:
        """Read once, in one statement (one snapshot): the events past the last read, which are
        kept as seen. One at or below the last that no read saw before is a fault, and so is one
        past it that does not follow the event read before it."""
        with self.store._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT seq, decision_id, prev_hash, hash FROM audit_events WHERE seq > ? "
                "ORDER BY seq",
                (self.last - BACK,),
            )
        self.reads += 1
        before = self.last
        new = []
        for row in rows:
            seq = int(row["seq"])
            if seq in self.seen:
                continue
            if seq <= before:
                self.faults.append(f"seq {seq} became visible after seq {before} was read")
            else:
                if row["prev_hash"] != self.head:
                    self.faults.append(f"seq {seq} does not follow seq {self.last}")
                self.last, self.head = seq, str(row["hash"])
                new.append(row)
            self.seen[seq] = str(row["decision_id"])
        self.grew += bool(new)
        return new

    def missed(self) -> list[int]:
        """The `seq`s in the chain now that no read saw, and those a read saw that are not there
        now: none, once the writers are done and `read` ran after them."""
        with self.store._db.session(exclusive=False) as db:
            rows = db.all("SELECT seq FROM audit_events")
        return sorted({int(row["seq"]) for row in rows} ^ set(self.seen))
