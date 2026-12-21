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
  day's allowance (`server/guard.py`). Work sent with an API key the process has seen sign in
  (`Seen`) reserves its slot before sign-in (`reserve`), on the event loop, and claims it for
  its organization once sign-in says which (`claim`), so that one refused for want of a slot
  waits for no thread and no reader's connection for its credential's look-up, which the work
  in the slots keeps busy: at twice the capacity such a refusal took 90 ms at the median behind
  them (the load job, E3's batch 8). A replay (an idempotency key's, ADR-0037) gives its
  reservation back after sign-in and is answered uncharged. Any other credential takes its slot
  after sign-in (`take`): one that signs in as nobody holds none meanwhile.
  It is not queued: a queue hides overload from the caller and holds what the caller would
  retry elsewhere. The security log says `decide.shed`, and a
  deployment that listens for metrics counts it (`mendari.decide.shed`, `core/telemetry.py`).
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
- **What the slots admit is what the outbound pools hold** (`most_calls`): a piece of work makes
  one remote call at a time but an evaluation, which makes `EVAL_WORKERS`, so each pool of
  connections the calls go out through (`providers/http.py` `size_pools`) holds one for every
  call the slots admit at once, and no call waits for one: a call that did would fail for the
  deployment's own reason, not its agent's.
"""

from __future__ import annotations

import hashlib
import re
import threading
from dataclasses import dataclass
from typing import Literal

from mendari.core.telemetry import count_shed

# The slots CDS Hooks keep for themselves, at most.
CDS_SLOTS = 4
# The credentials whose last organization a process keeps (`Seen`) before it forgets them all.
SEEN_MOST = 4096
# The remote calls an evaluation makes at once (`server/agent_routes.py`, its decisions on as
# many threads): the most of any piece of work. Every other makes one at a time (a job's slice,
# a hook's orders, a check's variants and a composite's members are asked in turn).
EVAL_WORKERS = 8

Kind = Literal["work", "cds"]
# Why a piece of work was refused (`decide.shed`): every slot it may take is taken, or its
# organization holds its share.
Shed = Literal["slots", "org_share"]

_WORK = re.compile(
    r"^/(api/agents/[^/]+/[^/]+/(decide|fhir/decide|evals)"
    r"|fhir/\$decide|api/smart/decide"
    r"|api/store/jobs/[^/]+/advance|api/store/versions/[^/]+/tests"
    r"|api/connections/[^/]+/[^/]+/check)\Z"
)
_DECIDES = re.compile(
    r"^/(api/agents/[^/]+/[^/]+/(decide|fhir/decide)|fhir/\$decide|api/smart/decide)\Z"
)
_PROPOSED = re.compile(r"^/api/store/versions/[^/]+/proposed-tests\Z")
_HOOK = re.compile(r"^/cds-services/[^/]+\Z")


def model_work(method: str, path: str) -> Kind | None:
    """Whether a request is work that calls a model (a CDS hook's apart), or None. A route that
    runs an agent or calls an agent's service is listed here, or `tests/test_capacity.py` says
    which is not."""
    if method == "POST" and _HOOK.match(path):
        return "cds"
    if (method == "POST" and _WORK.match(path)) or (method == "GET" and _PROPOSED.match(path)):
        return "work"
    return None


def takes_turn(kind: Kind, path: str) -> bool:
    """Whether work that calls a model is a request for a decision, which takes a turn where
    `MENDARI_DECISIONS_AT_WORK` (8 by default) or `MENDARI_TURNS` is on (`core/turns.py`). An
    evaluation, a job's slice, a draft's tests and a connection's check do not."""
    return kind == "cds" or _DECIDES.match(path) is not None


def cds_slots(total: int) -> int:
    """The slots kept for CDS Hooks of `total`: four, or a quarter where that is less."""
    return min(CDS_SLOTS, total // 4)


def most_calls(total: int, threads: int, width: int = 1) -> int:
    """The most remote calls a process's work makes at once, as its slots admit it (ADR-0029,
    point 4): each slot every route shares held by an evaluation, with its `EVAL_WORKERS` calls
    under way, and each CDS slot by a hook, with up to `width` repeat calls. With no slot
    bound (`total` 0), each thread can run an evaluation. Each pool of connections the calls go
    out through holds this many (`providers/http.py` `size_pools`)."""
    if total == 0:
        return threads * max(EVAL_WORKERS, width)
    kept = cds_slots(total)
    return (total - kept) * max(EVAL_WORKERS, width) + kept * width


@dataclass(frozen=True)
class Reserved:
    """A slot taken before sign-in says whose work it is (`ModelWork.reserve`)."""

    kept: bool  # one of the slots CDS Hooks keep
    likely: str | None = None  # the organization it counts against until claimed (`Seen`)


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
        self._pending: dict[str, int] = {}  # reservations, by the organization each counts against
        self._several = several
        self._first: str | None = None  # the one organization that has asked, until a second

    def take(self, org: str, *, kind: Kind) -> Slot | Shed:
        """A slot for `org`'s work, or why there is none: at once, never waited for. Work
        refused is counted where a deployment listens (`mendari.decide.shed`, by why)."""
        taken = self._take(org, kind=kind)
        if not isinstance(taken, Slot):
            count_shed(taken)
        return taken

    def _take(self, org: str, *, kind: Kind) -> Slot | Shed:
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

    def reserve(self, kind: Kind, likely: str | None = None) -> Reserved | Shed:
        """One of the slots `kind` may take, for work whose organization sign-in has not said
        yet, or `slots` when every one is taken: at once, never waited for, counted where a
        deployment listens as `take`'s refusals are. The guard reserves before sign-in
        (`server/guard.py`), so that work refused for want of a slot waits for no credential's
        look-up; `claim` then holds the reservation for its organization, or `cancel` gives it
        back. The guard reserves only for an API key it has seen sign in, so that every
        reservation it makes counts against an organization's share (an unknown credential
        holds none while it is looked up). `likely`: the organization that key signed in as
        (`Seen`), whose
        share, if it holds it with its reservations, refuses the work here (`org_share`), so
        that one organization's work beyond its share holds none of the slots the others need
        while it signs in; the reservation counts against it until claimed. It only ever
        refuses: `claim` holds the organization sign-in names to its share all the same."""
        with self._lock:
            if likely is not None and self._full(likely, self._pending.get(likely, 0)):
                reserved: Reserved | Shed = "org_share"
            elif self.total == 0:
                reserved = Reserved(kept=False, likely=likely)
            elif kind == "cds" and self._hooks < self.kept:
                self._hooks += 1
                reserved = Reserved(kept=True, likely=likely)
            elif self._shared < self.total - self.kept:
                self._shared += 1
                reserved = Reserved(kept=False, likely=likely)
            else:
                reserved = "slots"
            if isinstance(reserved, Reserved) and likely is not None:
                self._pending[likely] = self._pending.get(likely, 0) + 1
        if not isinstance(reserved, Reserved):
            count_shed(reserved)
        return reserved

    def claim(self, reserved: Reserved, org: str) -> Slot | Shed:
        """A reservation held as `org`'s slot, or `org_share` when that organization holds its
        share (the reservation given back), as `take` decides it."""
        with self._lock:
            if not self._several:
                if self._first is None:
                    self._first = org
                elif self._first != org:
                    self._several = True
            self._unpend(reserved)
            if self._full(org):
                self._unreserve(reserved)
                shed: Shed | None = "org_share"
            else:
                self._by_org[org] = self._by_org.get(org, 0) + 1
                shed = None
        if shed is not None:
            count_shed(shed)
            return shed
        return Slot(org, reserved.kept)

    def cancel(self, reserved: Reserved) -> None:
        """A reservation no work claimed (sign-in refused it, or it was answered first) given
        back."""
        with self._lock:
            self._unpend(reserved)
            self._unreserve(reserved)

    def _full(self, org: str, pending: int = 0) -> bool:
        """Whether `org` holds its share, with `pending` reservations counted against it (the
        lock held)."""
        held = self._by_org.get(org, 0) + pending
        return self.per_org is not None and self._several and held >= self.per_org

    def _unpend(self, reserved: Reserved) -> None:
        if reserved.likely is None:
            return
        left = self._pending[reserved.likely] - 1
        if left:
            self._pending[reserved.likely] = left
        else:
            del self._pending[reserved.likely]

    def _unreserve(self, reserved: Reserved) -> None:
        if self.total and reserved.kept:
            self._hooks -= 1
        elif self.total:
            self._shared -= 1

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


class Seen:
    """The organization each API key signed in as, for `ModelWork.reserve`: a hint that may
    only refuse, keyed by a digest of the key (never the key), and forgotten whole past
    `SEEN_MOST` keys. The guard keeps only keys (`server/guard.py`, `credential_of`), whose
    organization is fixed when the key is made, so the hint never goes stale: a session's
    organization changes with its person's choice, and the hint, which refuses before sign-in,
    would never learn the new one. A key revoked since is still signed in, and refused there."""

    def __init__(self, most: int = SEEN_MOST) -> None:
        self.most = most
        self._lock = threading.Lock()
        self._orgs: dict[bytes, str] = {}

    @staticmethod
    def key(credential: str) -> bytes:
        return hashlib.blake2b(credential.encode(), digest_size=16).digest()

    def of(self, credential: str | None) -> str | None:
        if not credential:
            return None
        with self._lock:
            return self._orgs.get(self.key(credential))

    def saw(self, credential: str | None, org: str) -> None:
        if not credential:
            return
        key = self.key(credential)
        with self._lock:
            if key not in self._orgs and len(self._orgs) >= self.most:
                self._orgs.clear()
            self._orgs[key] = org
