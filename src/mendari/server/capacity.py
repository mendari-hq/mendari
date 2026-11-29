# SPDX-License-Identifier: Apache-2.0
"""How much work that calls a model a process runs at once (ADR-0029, point 6).

Every route is a blocking function on the thread pool, and so is the admission check before
each, so slow model calls could take every thread: liveness, the review queue and a hold would
then wait behind them. So the pool's size is set, not inherited (`MENDARI_THREADS`, 40), and at
most `MENDARI_MAX_DECISIONS` pieces of work that call a model run at once (32 by default, never
more than the threads less the 8 kept for the rest, `settings.THREADS_KEPT`): every route that
runs an agent or calls an agent's service (`model_work`): the decide routes, the FHIR ones, CDS
Hooks, a SMART launch's decide, `$decide`, an evaluation and an evaluation job's slice, a
draft's tests and the proposed results, and the connection check.

- **One more is refused at once** (`Overloaded`: a `503` with a `Retry-After`), before the
  rate limit and the daily cap, so that a refusal spends none of the caller's rate or of its
  day's allowance (`server/guard.py`). It is not queued: a queue hides overload from the caller
  and holds what the caller would retry elsewhere. The security log says `decide.shed`.
- **CDS Hooks keep slots of their own** (`CDS_SLOTS`, four; a quarter of the slots where there
  are fewer than sixteen): an EHR does not retry a hook. The other routes share the rest, and a
  hook takes one of the rest when its own are taken.
- **Where there is more than one organization, each holds a share at most**
  (`MENDARI_MAX_DECISIONS_PER_ORG`; half the slots unless set, 0 for no share): one
  organization whose own service hangs would otherwise hold them all for a deadline's length.
  With no bound on the slots (`MENDARI_MAX_DECISIONS=0`) there is no share unless one is set,
  and one that is set holds all the same. "More than one" is what this process knows: more
  than one organization's record when it started (memberships mode), or work asked for by more
  than one since.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Literal

# The slots CDS Hooks keep for themselves, at most.
CDS_SLOTS = 4

Kind = Literal["work", "cds"]
# Why a piece of work was refused (`decide.shed`): every slot it may take is taken, or its
# organization holds its share.
Shed = Literal["slots", "org_share"]

_WORK = re.compile(
    r"^/(api/agents/[^/]+/[^/]+/(decide|fhir/decide|evals)"
    r"|fhir/\$decide|api/smart/decide"
    r"|api/store/jobs/[^/]+/advance|api/store/versions/[^/]+/tests"
    r"|api/connections/[^/]+/[^/]+/check)$"
)
_PROPOSED = re.compile(r"^/api/store/versions/[^/]+/proposed-tests$")
_HOOK = re.compile(r"^/cds-services/[^/]+$")


def model_work(method: str, path: str) -> Kind | None:
    """Whether a request is work that calls a model (a CDS hook's apart), or None. A route that
    runs an agent or calls an agent's service is listed here, or `tests/test_capacity.py` says
    which is not."""
    if method == "POST" and _HOOK.match(path):
        return "cds"
    if (method == "POST" and _WORK.match(path)) or (method == "GET" and _PROPOSED.match(path)):
        return "work"
    return None


def cds_slots(total: int) -> int:
    """The slots kept for CDS Hooks of `total`: four, or a quarter where that is less."""
    return min(CDS_SLOTS, total // 4)


@dataclass(frozen=True)
class Slot:
    """One piece of work's place, given back when it ends (`ModelWork.release`)."""

    org: str
    kept: bool  # one of the slots CDS Hooks keep


class ModelWork:
    """The slots of one process. `total` 0 is no bound on all the work together; `per_org`
    None is no share, and a share holds with a bound on the total or without one; `several` says
    there is more than one organization from the start (their records, in memberships mode)."""

    def __init__(self, total: int, *, per_org: int | None, several: bool = False):
        self.total = total
        self.per_org = per_org
        self.kept = cds_slots(total)
        self._lock = threading.Lock()
        self._shared = 0  # held in the slots every route shares
        self._hooks = 0  # held in the slots CDS Hooks keep
        self._by_org: dict[str, int] = {}
        self._several = several
        self._first: str | None = None  # the one organization that has asked, until a second

    def take(self, org: str, *, kind: Kind) -> Slot | Shed:
        """A slot for `org`'s work, or why there is none: at once, never waited for."""
        with self._lock:
            if not self._several:
                if self._first is None:
                    self._first = org
                elif self._first != org:
                    self._several = True
            held = self._by_org.get(org, 0)
            if self.per_org is not None and self._several and held >= self.per_org:
                return "org_share"  # with a bound on all the work at once or without one
            if self.total == 0:
                kept = False
            elif kind == "cds" and self._hooks < self.kept:
                kept = True
                self._hooks += 1
            elif self._shared < self.total - self.kept:
                kept = False
                self._shared += 1
            else:
                return "slots"
            self._by_org[org] = held + 1
            return Slot(org, kept)

    def release(self, slot: Slot) -> None:
        with self._lock:
            if self.total and slot.kept:
                self._hooks -= 1
            elif self.total:
                self._shared -= 1
            left = self._by_org[slot.org] - 1
            if left:
                self._by_org[slot.org] = left
            else:
                del self._by_org[slot.org]

    def held(self) -> int:
        """The slots held now."""
        with self._lock:
            return sum(self._by_org.values())
