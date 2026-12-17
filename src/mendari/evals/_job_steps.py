# SPDX-License-Identifier: Apache-2.0
"""A reservation for exactly one store job advance (ADR-0037).

The first id is the operation UUID, independent of the replaceable owner.
Bind the locked job's immutable metadata, predecessor and precise progress
by digest. A working reservation cannot authorize a second dispatch. The
last save instead leaves a report reservation, which needs no more calls.

A receipt keeps only fixed codes, counters, ids and commitments. Reconstruct
the job from its original metadata and these counters, never today's progress.
All comparisons with a committed key include its actual writer.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Literal, NamedTuple, cast, get_args

from mendari.core import clock, idempotency, store_admin
from mendari.core.agent_store import StoreError
from mendari.core.audit import _sha
from mendari.core.db import GUARD, Insert, Session, Update, Write, Writes
from mendari.core.idempotency import Claim, ClaimFenced, KeyRow
from mendari.errors import (
    AccountReason,
    AccountRefused,
    ConnectionsFull,
    Cut,
    EvaluationUnrecorded,
    Exhausted,
    JobCaseUnfinished,
    JobPaused,
    JobWaiting,
    OutboundFailed,
    OutOfResources,
    OutOfTime,
    PartlyDone,
    Stopping,
    StoreBusy,
    TurnedAway,
    Unavailable,
    cut_refusal,
    slice_cut,
    slice_unkept,
)

KIND = "store_job.advance/1"
PATH = "/api/store/jobs/{job_id}/advance"
ACTIVE = "step:"
PAUSE_HEADER = "X-Mendari-Job-Pause"
_CHANGED = "This job changed during the advance. Check its progress before asking again."
_UUID = re.compile("[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_HASH = re.compile("[0-9a-f]{64}")
_COUNT = re.compile("0|[1-9][0-9]{0,15}")
# These are indices in a versioned receipt, never values from the provider.
_SETTINGS = (None, "AI_GATEWAY_API_KEY", "LLM_API_KEY", "MENDARI_AGENT_TOKEN")
_METRICS = ("llm", "eval_llm", "agent", "eval_agent")
_CAUSES: dict[str, Callable[[], Cut]] = {
    "stop": Stopping,
    "connections": ConnectionsFull,
    "resources": OutOfResources,
    "outbound": OutboundFailed,
}
_UNCONFIRMED = (
    "The previous step ended without confirmation. Advancing may repeat paid calls. "
    "Check the job and confirm before trying again."
)


def pause_id(job: str, marker: str | None) -> str:
    return _sha(["job-pause/1", job, marker])


def valid_pause(value: str) -> bool:
    return _HASH.fullmatch(value) is not None


def _number(value: str) -> int:
    if not _COUNT.fullmatch(value):
        raise ValueError("invalid job step count")
    return int(value)


def _seconds(value: float | None) -> int:
    return 0 if value is None else max(1, math.ceil(value))


def _provider_wait(value: float | None) -> int:
    # Keep an explicit zero distinct from no named wait. Both default to
    # a minute but the original wording distinguishes them.
    return 0 if value is None else 1 + max(0, math.ceil(value))


def _turned(bound: int, named: int) -> TurnedAway:
    return TurnedAway("run", bound, named - 1 if named else None, 0, 0)


@dataclass(frozen=True)
class End:
    """The fixed facts needed to reconstruct a slice refusal, including a paid pause.

    An earlier pause can outlive this operation. Its number kept refers to
    the slice that dropped the case, even when this request observed it later.
    """

    code: str
    kept: int = 0
    under_way: bool = False
    paid: bool = False
    unkept: int = 0
    value: int = 0
    named: int = 0

    def fields(self) -> tuple[str, ...]:
        return (
            self.code,
            *(
                str(int(n))
                for n in (self.kept, self.under_way, self.paid, self.unkept, self.value, self.named)
            ),
        )

    @classmethod
    def read(cls, values: Sequence[str]) -> End:
        code, *numbers = values
        kept, under_way, paid, unkept, value, named = map(_number, numbers)
        if (
            under_way > 1
            or paid > 1
            or code
            not in {
                "waiting",
                "unknown",
                "legacy",
                "unsaved",
                "time",
                "patience",
                "refusal",
                "deadline",
                "busy",
                "quota_exhausted",
                "budget_exhausted",
                *_CAUSES,
                *get_args(AccountReason),
            }
        ):
            raise ValueError("invalid job step refusal")
        return cls(code, kept, bool(under_way), bool(paid), unkept, value, named)

    @classmethod
    def cut(
        cls,
        ended: Unavailable,
        *,
        kept: int,
        paid: bool,
        under_way: bool,
        why: str,
        unkept: int = 0,
    ) -> End:
        if isinstance(ended, AccountRefused) and ended.turned is not None:
            return cls(
                why if paid else "waiting",
                kept,
                under_way,
                paid,
                unkept,
                _seconds(ended.turned.bound_s),
                _provider_wait(ended.turned.named_s),
            )
        if isinstance(ended, OutOfTime):
            return cls("deadline", kept, under_way, paid, unkept)
        if isinstance(ended, StoreBusy):
            return cls("busy", kept, under_way, paid, unkept)
        if not isinstance(ended, Cut):
            raise ended
        value = 0
        if isinstance(ended, AccountRefused) and ended.setting in _SETTINGS:
            value = _SETTINGS.index(ended.setting)
        if isinstance(ended, Exhausted):
            value = _METRICS.index(ended.metric)
        return cls(ended.reason, kept, under_way, paid, unkept, value)

    def refusal(
        self, done: int, total: int, *, command: bool, patience: float, duration: float
    ) -> Unavailable:
        """Use the same constructors as the first request. No provider text is retained."""
        code = self.code
        if code == "unknown":
            return JobPaused(_UNCONFIRMED, status=503, error="EvaluationUnrecorded")
        if code == "unsaved":
            return EvaluationUnrecorded(
                "row",
                work="slice",
                calls_unkept=self.unkept,
                paid_again=self.paid,
                said=slice_unkept(
                    decided=self.kept,
                    paid=self.paid,
                    done=done,
                    total=total,
                    calls_unkept=self.unkept,
                    uncertain=self.under_way,
                ),
            )
        if code in ("waiting", "deadline", "time", "patience", "refusal"):
            turned = _turned(self.value, self.named)
            if code == "waiting":
                return JobWaiting(turned, done=done, total=total)
            return JobCaseUnfinished(
                None if code == "deadline" else turned,
                done=done,
                total=total,
                kept=self.kept,
                why="refusal"
                if code == "refusal"
                else "patience"
                if code == "patience"
                else "time",
                patience_s=patience,
                slice_s=duration,
                calls_unkept=self.unkept,
                command=command,
            )
        cause: Unavailable
        if code == "busy":
            cause = StoreBusy("row")
        elif code in ("quota_exhausted", "budget_exhausted"):
            cause = Exhausted(
                "quota_exhausted" if code == "quota_exhausted" else "budget_exhausted",
                _METRICS[self.value],
            )
        elif code in get_args(AccountReason):
            cause = AccountRefused(cast(AccountReason, code), _SETTINGS[self.value])
        else:
            cause = _CAUSES[code]()
        return cut_refusal(
            cause,
            calls_unkept=self.unkept,
            work="slice",
            paid_again=self.paid,
            said=slice_cut(
                cause,
                under_way=self.under_way,
                paid=self.paid,
                kept=self.kept,
                done=done,
                total=total,
                calls_unkept=self.unkept,
            ),
        )


def immutable(row: Mapping[str, Any]) -> str:
    """Commit to the exact creation metadata, including a legacy selector's extra fields."""
    return _sha(
        [
            row[k]
            for k in (
                "org",
                "id",
                "target",
                "dataset",
                "dataset_sha256",
                "dataset_cases",
                "config",
                "total",
                "created_by",
                "created_at",
            )
        ]
    )


def without_swept(row: Mapping[str, Any]) -> dict[str, Any]:
    """The row as no sweep can change it. A failed job's ledger lines are no part of its end:
    the upload sweep empties those an earlier release left (`AgentStore.purge_uploads`), and
    may do so during an advance. Any other job's lines are its work, and stay."""
    return {**row, "lines": "[]"} if row["state"] == "failed" else dict(row)


def position(row: Mapping[str, Any]) -> str:
    """The precise work a retry may resume, including the identity of a paid pause."""
    row = without_swept(row)
    return _sha(
        [
            immutable(row),
            row["state"],
            row["claim"],
            row["claimed_until"],
            row["done"],
            row["lines"],
            row["latencies"],
            row["header"],
            row["report_id"],
            row["error"],
            row["finished_at"],
        ]
    )


def _proof(key: KeyRow, fields: tuple[str, ...]) -> str:
    # Work can be taken over. A committed outcome cannot change writers.
    writer = (
        (key.generation, key.claim, key.status, key.lease_until) if key.state == "committed" else ()
    )
    return _sha(
        [
            KIND,
            key.org,
            key.principal,
            key.key_hash,
            key.route,
            key.fingerprint,
            key.created_at,
            key.expires_at,
            writer,
            fields,
        ]
    )


class Binding(NamedTuple):
    """The common, ordered prefix of each bound job reservation and receipt."""

    operation: str
    phase: str
    job: str
    start: str
    total: str
    mode: str
    consent: str
    metadata: str
    work: str

    @property
    def reviewed(self) -> bool:
        return self.mode == "reviewed"

    @classmethod
    def of(cls, key: KeyRow) -> Binding:
        return cls(*key.ids[: len(cls._fields)])


def valid(key: KeyRow) -> bool:
    """Only this method's scoped, single-part, typed references permit recovery."""
    if (
        key.result_kind != KIND
        or key.route != "POST " + PATH
        or key.parts != 1
        or key.part_rows
        or not key.ids
        or not _UUID.fullmatch(key.ids[0])
    ):
        return False
    if len(key.ids) == 3:
        return store_admin.reserved_work(key, kind=KIND, targeted=True, source=None)
    if len(key.ids) <= len(Binding._fields) or key.ids[-1] != _proof(key, key.ids[:-1]):
        return False
    bound = Binding.of(key)
    return bool(
        _UUID.fullmatch(bound.job)
        and _COUNT.fullmatch(bound.start)
        and _COUNT.fullmatch(bound.total)
        and 0 <= int(bound.start) <= int(bound.total)
        and int(bound.total) > 0
        and bound.mode in ("ordinary", "reviewed")
        and bound.consent in ("0", "1")
        and _HASH.fullmatch(bound.metadata)
        and _HASH.fullmatch(bound.work)
        and (
            (
                bound.phase in ("working", "report")
                and len(key.ids) == len(bound) + 1
                and (
                    key.state == "reserved" or (bound.phase == "report" and key.state == "released")
                )
                and key.status is None
            )
            or (
                bound.phase == "settled"
                and key.state == "committed"
                and key.status in (200, 429, 503)
            )
        )
    )


def needs_reader(key: KeyRow) -> bool:
    return len(key.ids) >= len(Binding._fields) and Binding.of(key).reviewed


@dataclass(frozen=True)
class Receipt:
    """A step's end. Only one of a wait, lost work, or a refusal can explain it."""

    state: str
    done: int
    wait: int = 0
    held: int = 0
    lost: int | None = None
    short: int = 0
    ran_out: bool = False
    turned: int | None = None
    end: End | None = None
    terminal: str = "-"
    pause: str = "-"

    @classmethod
    def read(cls, key: KeyRow) -> Receipt:
        bound = Binding.of(key)
        state, done, wait, held, lost, short, ran, turned, terminal, pause, *end = key.ids[
            len(bound) : -1
        ]
        if (
            state not in ("queued", "running", "done", "failed")
            or ran not in ("0", "1")
            or (terminal != "-" and not _HASH.fullmatch(terminal))
            or (pause != "-" and not valid_pause(pause))
            or bool(end) != (key.status != 200)
            or not int(bound.start) <= _number(done) <= int(bound.total)
        ):
            raise ValueError("invalid receipt")
        return cls(
            state,
            int(done),
            _number(wait),
            _number(held),
            None if lost == "-" else _number(lost),
            _number(short),
            ran == "1",
            None if turned == "-" else _number(turned),
            End.read(end) if end else None,
            terminal,
            pause,
        )

    def fields(self) -> tuple[str, ...]:
        return (
            self.state,
            str(self.done),
            str(self.wait),
            str(self.held),
            "-" if self.lost is None else str(self.lost),
            str(self.short),
            str(int(self.ran_out)),
            "-" if self.turned is None else str(self.turned),
            self.terminal,
            self.pause,
            *(self.end.fields() if self.end else ()),
        )

    def show(self, shown: dict[str, Any], start: int) -> dict[str, Any]:
        if self.state in ("queued", "running"):
            shown.update(
                state=self.state, done=self.done, error=None, finished_at=None, report_id=None
            )
        if self.lost is not None:
            shown["lost"] = self.lost
        if self.held:
            shown["held_s"] = self.held
        if self.short:
            shown.update(short_s=self.short, ran_out=self.ran_out, kept_now=self.done - start)
        if self.turned is not None:
            shown["turned"] = _turned(0, self.turned)
        return shown


@dataclass(frozen=True)
class Plan:
    key: KeyRow
    writes: Writes


@dataclass
class Step:
    """The HTTP caller's reservation. The job row is locked only for its transitions."""

    claim: Claim
    membership: str
    authorized: Callable[[frozenset[str], bool], bool]
    retry_s: Callable[[Unavailable], int]
    held_wait: int
    expected_pause: str | None = None
    pause: str = "-"
    roles: str = ""
    binding: Binding = field(init=False, repr=False)
    original: Mapping[str, Any] | None = field(default=None, repr=False)
    active: Mapping[str, Any] | None = field(default=None, repr=False)
    shown: dict[str, Any] | None = None
    end: End | None = None
    refusal: Unavailable | None = None
    wait: int = 0
    witness: Callable[[KeyRow], bool] | None = None
    pending: tuple[Session, KeyRow] | None = None
    verify_finish: bool = False

    @property
    def key(self) -> KeyRow:
        assert self.claim.bound is not None
        return self.claim.bound

    def check_member(self, db: Session, reviewed: bool) -> None:
        scope = self.claim.scope
        member = db.one(
            "SELECT roles FROM memberships WHERE id=? AND user_id=? AND org=? "
            "AND removed_at IS NULL",
            (self.membership, scope.principal, scope.org),
        )
        if not member or not self.authorized(frozenset(json.loads(member["roles"])), reviewed):
            raise StoreError("The current membership no longer permits this job step.", 403)
        self.roles = member["roles"]

    def begin(self, row: Mapping[str, Any], read: bool, pay: bool) -> None:
        self.original = row
        key = self.key
        if not valid(key) or row["org"] != key.org or not _UUID.fullmatch(row["id"]):
            raise StoreError(_CHANGED, 409)
        if len(key.ids) == 3:
            if key.ids[1] != position(row):
                raise StoreError(_CHANGED, 409)
            self.binding = Binding(
                key.ids[0],
                "",
                row["id"],
                str(row["done"]),
                str(row["total"]),
                "reviewed" if read else "ordinary",
                str(int(pay)),
                immutable(row),
                key.ids[1],
            )
        else:
            self.binding = Binding.of(key)
            if (
                self.binding.job != row["id"]
                or read != self.binding.reviewed
                or self.binding.consent != str(int(pay))
                or self.binding.metadata != immutable(row)
            ):
                raise StoreError(_CHANGED, 409)

    def matches(self, row: Mapping[str, Any]) -> bool:
        # Compare the exact opening directly during the dispatching request.
        # In particular, don't hash the entire prefix under the chain lock.
        if self.active is not None and self.binding.phase == "working":
            return self.active == row
        return self.binding.work == position(row)

    def check_dispatch(self) -> None:
        """No further paid call or reviewed input once the work has moved.

        The same predicate as publication, plus the slice in the job row.
        Never hold a lock or database connection across a provider call.
        """
        row = self.active
        assert row is not None
        guard = self._guard(self.key.ids, finished=False)
        with self.claim.keys._db.session(exclusive=False) as db:
            held = db.one(
                "SELECT 1 AS held FROM idempotency_keys WHERE org=? AND principal=? "
                f"AND key_hash=? AND {guard.where} AND EXISTS (SELECT 1 FROM store_jobs j "
                "WHERE j.id=? AND j.org=? AND j.state='running' AND j.done=? AND j.claim=? "
                "AND j.claimed_until=? AND j.claimed_until>?)",
                (
                    self.key.org,
                    self.key.principal,
                    self.key.key_hash,
                    *guard.where_params,
                    row["id"],
                    row["org"],
                    row["done"],
                    row["claim"],
                    row["claimed_until"],
                    clock.utc_now().isoformat(),
                ),
            )
        if not held:
            raise StoreError(_CHANGED, 409)

    def resume(self, row: Mapping[str, Any], phase: Literal["working", "report"]) -> Plan:
        if phase == "working":
            self.active = row
        return self._plan(self.binding._replace(phase=phase, work=position(row)))

    def settle(
        self,
        shown: Mapping[str, Any],
        *,
        terminal: str = "-",
        end: End | None = None,
        refused: Unavailable | None = None,
    ) -> Plan:
        self.wait = self.retry_s(refused) if refused else 0
        self.refusal = refused
        turned = shown.get("turned")
        receipt = Receipt(
            shown["state"],
            shown["done"],
            self.wait if refused else self.held_wait,
            _seconds(shown.get("held_s")),
            shown.get("lost"),
            _seconds(shown.get("short_s")),
            bool(shown.get("ran_out")),
            _provider_wait(turned.named_s) if turned else None,
            end,
            terminal,
            self.pause if refused and getattr(refused, "paid_again", False) else "-",
        )
        fields = (*self.binding._replace(phase="settled"), *receipt.fields())
        return self._plan(fields, status=refused.status if refused else 200)

    def progress(self, kept: int, progress: tuple[str, str, str]) -> Plan:
        assert self.original is not None and self.shown is not None
        if kept != self.original["total"] or self.refusal is not None:
            return self.settle(self.shown, end=self.end, refused=self.refusal)
        # The last save cannot be mistaken for another slice, even if this
        # process dies before it begins the report.
        ready = {
            **self.original,
            "state": "running",
            "done": kept,
            "lines": progress[0],
            "latencies": progress[1],
            "header": progress[2],
            "claim": None,
            "claimed_until": None,
        }
        return self.resume(ready, "report")

    def restore(self, original: Mapping[str, Any]) -> Plan:
        key = self.key
        work = (key.ids[0], position(original))
        refs = (*work, store_admin._work_hash(KIND, key.key_hash, key.fingerprint, work))
        return self._plan(refs, initial=True)

    def _plan(
        self, fields: tuple[str, ...], status: int | None = None, initial: bool = False
    ) -> Plan:
        # Never condition actual usage on the job or the reservation. The only
        # guard conditions every other sibling and the implicitly staged event.
        prior = self.key
        updated = replace(prior, state="committed" if status else "reserved", status=status)
        refs = fields if initial else (*fields, _proof(updated, fields))
        self.claim.status = status or 200
        guard = self._guard(refs, finished=status is not None)
        return Plan(replace(updated, ids=refs), Writes((guard,)))

    def _guard(self, refs: tuple[str, ...], *, finished: bool) -> Update:
        prior = self.key
        # bound_guard already includes the prior references and live lease.
        # Keep the full KeyRow for release and recovery, without sending that
        # vector twice in the locked progress statement.
        guard = replace(self.claim, bound=None).bound_guard(refs, finished=finished)
        return replace(
            guard,
            where=(
                guard.where + " AND lease_until=? AND created_at=? AND expires_at=? "
                "AND EXISTS (SELECT 1 FROM memberships m WHERE m.id=? AND m.org=? "
                "AND m.user_id=? AND m.roles=? AND m.removed_at IS NULL)"
            ),
            where_params=(
                *guard.where_params,
                prior.lease_until,
                prior.created_at,
                prior.expires_at,
                self.membership,
                prior.org,
                prior.principal,
                self.roles,
            ),
        )

    def write(self, db: Session, plan: Plan) -> None:
        self.claim.unconfirmed = True
        try:
            db.commit_with(plan.writes, "")
        except StoreBusy:
            if not db.committed:
                self.claim.unconfirmed = False
                raise
        self.pending = db, plan.key

    def confirm(self) -> None:
        """Only after leaving the writer. A committed transaction can be usage alone."""
        if self.pending is None:
            return
        db, expected = self.pending
        self.pending = None
        fenced = db.fenced
        if db.counts is None:
            try:
                read = self.claim.keys.look_up(self.claim.scope, self.claim.key_hash)
            except Unavailable:
                raise PartlyDone("connection") from None
            if read is None:
                raise PartlyDone("connection")
            fenced = fenced or not expected.confirmed_by(read)
        if fenced:
            # Distinguish a revoked membership from a replacement key. No
            # mutation or release is safe in either case.
            try:
                with self.claim.keys._db.session(exclusive=False) as check:
                    self.check_member(check, needs_reader(expected))
            except Unavailable:
                raise PartlyDone("connection") from None
            self.claim.fenced = True
            raise ClaimFenced("the job step changed ownership")
        if (db.counts is None or self.verify_finish) and self.witness is not None:
            try:
                if not self.witness(expected):
                    raise PartlyDone("connection")
            except Unavailable:
                raise PartlyDone("connection") from None
        self.claim.bound, self.claim.ids = expected, expected.ids
        self.claim.committed = expected.state == "committed"
        self.claim.unconfirmed = False
        if len(expected.ids) != 3:
            self.binding = Binding.of(expected)


def effects(plan: Plan, changes: Sequence[Write], usage: Insert | None = None) -> Plan:
    guarded = tuple(replace(change, when=GUARD) for change in changes)
    return replace(
        plan, writes=Writes((*plan.writes.writes, *guarded, *((usage,) if usage else ())))
    )


@contextmanager
def settling(step: Step | None) -> Iterator[None]:
    """Enter before the writer so even a return settles outside its lock."""
    yield
    if step is not None:
        step.confirm()


@dataclass
class StepReplay(idempotency.Replay):
    """Only a settled refusal has an HTTP retry delay for a *new* step."""

    wait: int = 0
