# SPDX-License-Identifier: Apache-2.0
"""Evaluation as a stored job, and draft against current (LP-20g, ADR-0016 Proposed).

There is no worker (owner decision 9): a job is a row that advances in slices, each slice one
request an author (or the command line) makes, and nothing runs when nobody asks.

- **A job** evaluates one version (a store version of the organization, by digest, or an agent this
  deployment serves from disk, by id: the "current" a draft is compared with) on one dataset
  (one the version declares, by name, or one of the organization's uploaded datasets). It is
  chained `store_job.created`.
- **A slice** is claimed in one transaction (`claimed_until`), runs as many cases as fit
  `SLICE_SECONDS`, each decision under the bounded engine's budget and the deployment's
  deadline, and keeps its ledger lines with the job. A slice asked for while another holds the
  claim does nothing, and its call is answered how long that claim still runs (`held_s`:
  `_left_to`), so that its caller waits before it asks again (re-check 6, R6-1: answered the
  job alone, a console advanced it again at once, 2,000 times, and then started another); a
  claim that outlived its function expires. A new claim protects the case
  before dispatch. After an unconfirmed exit the next caller must decide
  whether to repeat possible paid work.
- **The claim covers the slice, always** (re-check 7, R7-1: a slice whose last case ran past a
  claim of two minutes was taken over by a second caller and its cases paid for twice). A slice
  is one request, and has `SLICE_REQUEST_S` of its own from its call's first look at the job,
  what a platform lets one request take less what the request does around the slice; its claim
  holds the job for exactly that, and is never renewed. Every wait the slice makes ends inside
  it, leaving the agent of the case under way its whole deadline and the slice's last steps
  their room (`SAVE_ROOM_S`): its database's waits (`within`, by what is left: `_slice`), a
  wait for its model account (`fits`), the post of a quota's alert on a call's path
  (`server/app.py` `quota_alert`, `db.time_left`); and a case is started only where the agent's
  whole deadline still ends inside it, a first try of a wait kept for the case's own first
  waits (`WAIT_ROOM_S`; re-check 8, R8-1). A deadline counts the agent's side only in a run,
  so a case's own time is its agent's deadline and Mendari's waits, each bounded but not in
  all: what bounds them in all is the slice's time, which is the claim's. So the longest one
  call holds a job is `SLICE_REQUEST_S`, and a call told that another holds the slice is told
  when that claim ends: it ends the slice at the latest. A wait on its database whose bound was
  the slice's time, not the store's own, and which ran out, is that time's (`OutOfTime`),
  never a busy store's: the slice ends at the case under way (below).
- **A slice never throws away a case it decided whole** (re-check 8, R8-2). Whatever ends it
  before its time and its first 20 s (its model account's rate limit, its own time, a store
  busy past its own bound, a stop's drain, connections all in use, a host short of what a
  connection needs, a daily count, its way out, its own account refused), it keeps every case
  it decided whole before the case under way and drops that one only, what its calls used
  counted in the usage ledger (`_slice`, `advance`): the figures of a case the deployment cut
  would count the call it stopped as an answer that failed, and those of the cases before it
  are the agent's own. A save that cannot complete keeps none, as it cannot. No answer invites
  a resend that would pay again: where advancing again pays again for calls already paid (a
  case dropped part-way through, cases a save could not keep), the refusal carries no
  `Retry-After` (`paid_again`) and says what advancing again pays for; one that paid for
  nothing it cannot keep keeps its `Retry-After` where its cause has one. The slice's own time
  ends it with a wait to ask again at a case's first call (`short_s`), `JobCaseUnfinished`
  part-way through. A single run's report (the evaluation route, `mendari eval`) is one whole,
  and stays unkept when the deployment cuts it.
  The lines are those `ledger.build` writes, with each model named instead of numbered, so the
  joined ledger is byte for byte the one a single run would write.
- **At its model account's rate limit** (ADR-0029, point 4; `providers/pace.py`) a slice goes at
  the account's pace and pays for no call twice unasked. A wait the provider asks for that ends
  inside the slice's own time is waited. One that does not, at the **first** call of a case,
  ends the slice there: nothing of that case is paid for, the cases before it are kept, and
  the slice says the provider's own time: beside the job's progress where it kept cases
  (`turned` in what `advance` answers), as `JobWaiting` where it kept none (a `429`). Either
  way the job goes on after that time, and a caller that waits it out has its next call
  answered. One **part-way through** a case, which has calls paid for, is waited out
  under a run's bounds and `REQUEST_PATIENCE_S` in all for the slice (a slice is a request, which
  a platform may end), where the case, its wait made, still ends inside the slice's time.
  Where it does not fit, the case is dropped with what it paid counted, the cases before it
  kept, and the answer is `JobCaseUnfinished`, which nothing advances the job from by itself:
  decided again, the case's calls are paid for again. So a job pays for no call twice unasked,
  whatever ends a slice (above).
- **A job counts each of its calls once**, as one run does, however its slices fall. A call is
  counted against the day's budget and its organization's quota before it is sent. The one the
  account turned away, which ended the slice and which the slice did not wait for, was never
  answered, and the job makes it again in a later slice, counted then: so its count is given
  back when the slice ends (`_give_back`). A quota sized to the job's own calls carries it
  through a rate limit (re-check 5, R5-4: it spent two counts a window on calls never
  answered).
- **Finished**, the job writes one `eval_reports` row with its ledger through `save_report`
  (chained `eval.recorded`), and names it. Whichever call finds every case kept writes it
  (`_report`): the one that kept the last of them, or, where that one met a busy store at the
  report, the next, which has nothing to decide and runs no slice.
- **A call answers from what it wrote.** A slice that kept cases answers the job as that save
  left it, and the call that wrote the report the job as that write left it: no read stands
  between kept work and its answer for a busy store to refuse. A busy store met once a call
  has the job's step (its slice claimed, or every case kept and the report due) is refused in
  the job's own words (`_busy_step`): what the job keeps, and what advancing it again does.
  "Nothing was changed", any request's word, is said only where the claim itself was refused:
  it is false of the call that kept the job's last cases and then met the busy store at the
  report (re-check 6, n4), and not the job's word for a slice that was claimed and did not
  run.
- **The comparison** is `paired.compare` over two finished jobs on the same dataset SHA-256, with
  each side's figures (`figures.report`: k of n with exact intervals) and the changed cases by
  the dataset's own ids. A figure under the method's floor reads "insufficient evidence".
"""

from __future__ import annotations

import json
import uuid
from asyncio import CancelledError
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Literal

from mendari.core import _improvement, idempotency, store_admin, tenancy
from mendari.core import clock as engine_clock
from mendari.core.agent import Agent
from mendari.core.agent_store import (
    WITHDRAWN,
    AgentStore,
    CheckedDataset,
    DatasetMoved,
    StoreError,
    _dataset_evidence,
    _dataset_org,
)
from mendari.core.audit import AuditStore, Counted, _canonical, _now, _sha, usage_insert
from mendari.core.db import (
    CHECK_FLOOR_S,
    FIRST_TRY_S,
    LOCK_WRITE_BYTES,
    WAIT_ROOM_S,
    Insert,
    Read,
    Session,
    Update,
    Write,
    WriteAttempt,
    Writes,
    last_step,
    retried,
    within,
)
from mendari.core.decision import RECORD_FIRST_S, Decision, DecisionResult
from mendari.errors import (
    AccountRefused,
    AgentValidationError,
    EvaluationUnrecorded,
    JobCaseUnfinished,
    JobPaused,
    JobWaiting,
    MendariError,
    OutOfTime,
    PartlyDone,
    ProviderError,
    StoreBusy,
    TurnedAway,
    Unavailable,
    cut_refusal,
    slice_cut,
    slice_unkept,
    usage_said,
)
from mendari.evals import _job_evidence, _job_steps, figures, paired
from mendari.evals import ledger as ledgers
from mendari.evals.harness import (
    REQUEST_PATIENCE_S,
    Dataset,
    counted,
    record_problems,
    usage_of,
)
from mendari.evals.result import result_from_ledger, result_of, result_sha256
from mendari.providers import deadline, upstream
from mendari.providers.base import Meter, Metered, measuring
from mendari.providers.deadline import within_stop
from mendari.settings import REQUEST_LIMIT_S

QUEUED, RUNNING, DONE, FAILED = "queued", "running", "done", "failed"
# Prefix stored in `store_jobs.claim` (with `claimed_until` NULL) when a slice dropped a case
# with paid calls or could not save paid cases (re-check 9, R9-1). Disjoint from active claims
# (a prefixed UUID, plain on older jobs), requires no schema change, and is never
# exposed by `_shown()`.
_PAUSED = "paused:"
_REVIEWED = "reviewed:"
SLICE_SECONDS = 20.0  # a slice starts a case only while it has run less than this
# A slice's own time, from its call's first look at the job until its cases are kept: one
# request's, what the platform lets a request take (`REQUEST_LIMIT_S`: Vercel ends a function at
# its `maxDuration`, 300 s) less 10 s for what the request does around the slice (sign-in, its
# rate limit and its slot before the first look; its answer after). The claim holds the job for
# exactly this, never renewed, and every wait of the slice ends inside it (the module's
# docstring): the longest one call can hold a job's slice.
SLICE_REQUEST_S = REQUEST_LIMIT_S - 10.0
# What a slice's time keeps for its last steps once its cases are decided: the count of a call
# it gave up given back, the reads of its cases' inputs chained, and its cases kept, each a first
# try of a wait (`WAIT_ROOM_S`: `FIRST_TRY_S` at the least, and the pool's check of a connection
# half a second more at worst), and a second for the work between its waits.
SAVE_ROOM_S = 3 * WAIT_ROOM_S + 1.0
REMOTE_LIMIT = 200  # a remote arm's cases, as the evaluation route caps them
MAX_CASES = 5000


def _lines(built: ledgers.Ledger) -> list[dict[str, Any]]:
    """A slice's ledger case lines, each model named instead of numbered."""
    models = built.header["models"]
    named = []
    for case in built.cases:
        q = {
            question: [*answer[:4], None if answer[4] is None else models[answer[4]], answer[5]]
            for question, answer in case["q"].items()
        }
        named.append({**case, "q": q})
    return named


def _joined(
    header: dict[str, Any],
    lines: list[dict[str, Any]],
    n: int,
    limit: int | None,
    order: Sequence[str],
) -> ledgers.Ledger:
    """The ledger a single run over every case writes: the slices' lines in order, models
    numbered in the order they first appear, reading each case's answers in the manifest's
    question order (`order`), as a single run does. The job keeps its lines and header with
    sorted keys, which would number models in another order when the questions are not in
    alphabetical order."""
    models: list[str] = []
    cases = []
    for line in lines:
        q = {}
        for question in [question for question in order if question in line["q"]]:
            answer = line["q"][question]
            model = answer[4]
            if model is not None and model not in models:
                models.append(model)
            q[question] = [*answer[:4], None if model is None else models.index(model), answer[5]]
        cases.append({**line, "q": q})
    joined = {
        **header,
        "dataset": {**header["dataset"], "n": n, "limit": limit},
        "cases": {**header["cases"], "n": len(cases)},
        "models": models,
    }
    return ledgers.Ledger(joined, cases)


def _job_inputs(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """The exact job and accumulated results a slice or report was prepared from.

    The claim and the job's state are checked separately in the locked opening.
    """
    return tuple(
        row[name]
        for name in (
            "id",
            "org",
            "created_by",
            "target",
            "config",
            "dataset",
            "dataset_sha256",
            "dataset_cases",
            "done",
            "total",
            "lines",
            "header",
            "latencies",
        )
    )


def _progress(
    row: Mapping[str, Any],
    lines: list[dict[str, Any]],
    latencies: list[int],
    header: dict[str, Any],
) -> tuple[str, str, str]:
    return (
        _canonical(json.loads(row["lines"]) + lines),
        _canonical(json.loads(row["latencies"] or "[]") + latencies),
        row["header"] or _canonical(header),
    )


@dataclass(frozen=True, repr=False)
class _Prepared:
    """The source evidence and serialized progress prepared before taking the chain lock."""

    source: CheckedDataset
    inputs: tuple[Any, ...]
    progress: tuple[str, str, str]


@dataclass(frozen=True)
class _Whole:
    """The cases a slice decided whole, one at least: their ledger lines (models named), the
    ledger's header, each decision's latency, and the cases' own ids."""

    lines: list[dict[str, Any]]
    header: dict[str, Any]
    latencies: list[int]
    cases: list[str]
    prepared: _Prepared | None = field(default=None, repr=False)


class _CaseMeter(Meter):
    """Receiving the decision's tally is distinct from allocating a blank meter."""

    reported = False

    def add(self, other: Meter) -> None:
        # Decision transfers its usage in the provider loop's finally block,
        # including a local refusal that made no calls.
        super().add(other)
        self.reported = True


@dataclass
class _Attempts:
    """Per-call evidence that survives a failure to construct the slice."""

    results: list[DecisionResult] = field(default_factory=list, repr=False)
    reads: list[str] = field(default_factory=list, repr=False)
    current: _CaseMeter | None = None
    remote: bool = False
    under_way: DecisionResult | None = field(default=None, repr=False)

    @property
    def uncertain(self) -> bool:
        return self.current is not None and (self.remote or not self.current.reported)

    def usage(self) -> dict[str, Metered]:
        # A returned result already includes its meter. Only an interrupted
        # decision needs its independent tally of sends and prices.
        total = usage_of(
            self.results if self.under_way is None else [*self.results, self.under_way]
        )
        if self.current is not None:
            for name, calls in self.current.totals().items():
                total.setdefault(name, Metered()).add(calls)
        return total

    def interrupted(self, store: AuditStore, org: str, reader: str | None) -> tuple[bool, int]:
        """Settle only work before any progress write. A returned slice owns its own usage."""
        return _interrupted(store, org, reader, self.usage(), self.reads)


def _interrupted(
    store: AuditStore,
    org: str,
    reader: str | None,
    known: Mapping[str, Metered],
    reads: Sequence[str],
) -> tuple[bool, int]:
    billed = any(m.calls for m in known.values())
    with last_step(), tenancy.acting_for(org):
        unkept = counted(store, known) if billed else 0
        if reads:
            assert reader is not None
            with suppress(Unavailable):
                store.chain_input_reads(org, reads, reader=reader)
    return billed, unkept


@contextmanager
def _retriable_write(attempt: WriteAttempt) -> Iterator[None]:
    """Forget a confirmed abort before the retry wait, never an uncertain result.

    StoreBusy is a retryable refusal after the database context has closed.
    SQLite can return it from COMMIT itself. A later exception during
    backoff or validation must not inherit that aborted session.
    """
    try:
        yield
    except StoreBusy:
        if attempt.writer is not None and attempt.writer.committed:
            raise PartlyDone("connection") from None
        attempt.writer = None
        raise


@dataclass
class _ProgressOwner(WriteAttempt):
    """Remember where the measured calls went before an unexpected exit.

    The job writer owns them from the point it may have sent COMMIT. An
    independent ledger write takes ownership at the same boundary. Neither
    a lost acknowledgement nor a later report failure permits a second write.
    """

    separate: bool = False
    reads_submitted: int = 0

    def unsubmitted(self, error: BaseException) -> bool:
        return not self.separate and super().unsubmitted(error)

    def count(
        self, store: AuditStore, usage: Mapping[str, Metered], until: Callable[[], float]
    ) -> int:
        # This is a fresh transaction after a known refusal. A cut before
        # its submission still belongs to the worker. Once it returns the
        # caller has either kept the usage or reported its exact loss.
        self.writer = None
        unkept = counted(store, usage, until, attempt=self)
        self.separate = True
        return unkept

    def record_reads(self, store: AuditStore, org: str, batch: list[str], *, reader: str) -> int:
        attempt = WriteAttempt()
        try:
            with _retriable_write(attempt):
                n = store.chain_input_reads(org, batch, reader=reader, _attempt=attempt)
        except (Exception, CancelledError) as failure:
            if not attempt.unsubmitted(failure):
                self.reads_submitted += len(batch)
            raise
        self.reads_submitted += len(batch)
        return n


@dataclass(frozen=True)
class _Slice:
    """What a slice did: the cases it decided whole (`whole`; None: not one, so there is no
    line, no header and nothing to keep, which the type says to every reader), what its remote
    calls used (the case under way's too), and the deadline its decisions ran under (how long
    its cases' save is tried, `JobStore._keep`).

    `ended`: what ended it before its time, its first 20 s or its cases did, the first cause
    its run was cut by (`providers.base.Run.cut_short`): its model account's rate limit
    (`AccountRefused` with `turned`), its own time at a wait on its database (`OutOfTime`), a
    store busy past its own bound (`StoreBusy`), or the deployment (a `Cut`: a stop, connections
    all in use, a host short of resources, a daily count, its way out, its account refused).
    Whatever ended it, every case it decided whole before is in `whole` (re-check 8, R8-2).
    `under_way`: it ended at a case it was deciding, which is not among its cases, and whose
    calls are in `usage` all the same; `paid`: that case had calls paid for, which deciding it
    again pays for again. `gave_up`: why the slice did not make the wait for its account that
    ended it (`JobCaseUnfinished.why`). `short_s`: where it started no case at all, because what
    it did first left less of its time than one case may take (its agent's whole deadline, its
    first waits and the last steps' room), how long a case may take: the slice is free again at
    once."""

    whole: _Whole | None
    usage: dict[str, Metered]
    deadline_s: float | None
    ended: Unavailable | None = None
    under_way: bool = False
    paid: bool = False
    gave_up: Literal["refusal", "patience", "time"] = "refusal"
    short_s: float | None = None
    denied: StoreError | None = None
    attempted: tuple[str, ...] = ()
    discarded: int = 0
    uncertain: bool = False
    refused_send: bool = False

    @property
    def paid_if_unsaved(self) -> bool:
        """A failed save discards completed cases as well as the case under way.

        Keep every send in the ledger. Only the interrupted case can have
        a counted send that Run established was refused without payment.
        A missing classification leaves all known calls in scope.
        """
        return (
            self.uncertain
            or self.paid
            or sum(m.calls for m in self.usage.values()) > int(self.refused_send)
        )

    @property
    def turned(self) -> TurnedAway | None:
        """What its model account's rate limit said, where that ended it."""
        ended = self.ended
        return ended.turned if isinstance(ended, AccountRefused) else None

    @property
    def case_s(self) -> float:
        """What one case may take of a slice's time to begin: its agent's whole deadline, its
        first waits (`WAIT_ROOM_S`) and the slice's last steps (`SAVE_ROOM_S`)."""
        return (self.deadline_s or 0.0) + WAIT_ROOM_S + SAVE_ROOM_S


class _Finished(Exception):
    """Leave the writer and verify the other caller's report on the reader pool."""


class JobStore:
    """Evaluation jobs over an `AgentStore` (its database and chain). `served()` is what this
    deployment serves from disk, a job's "current" when nothing is promoted; `decision_for` builds
    a version's `Decision` (its variants, the deployment's deadline and budget)."""

    def __init__(
        self,
        agents: AgentStore,
        *,
        served: Callable[[], Mapping[str, Agent]],
        decision_for: Callable[[Agent, Mapping[str, str]], Decision],
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.agents = agents
        self.store: AuditStore = agents.store
        self.served = served
        self.decision_for = decision_for
        self.clock = engine_clock.monotonic if clock is None else clock

    # -- what a job runs ---------------------------------------------------------------------

    def _target(
        self, org: str, digest: str | None, agent: str | None
    ) -> tuple[Agent, dict[str, Any]]:
        """The agent a job evaluates, and how the job names it."""
        if (digest is None) == (agent is None):
            raise StoreError("a job names a version (its digest) or an agent served here, not both")
        if digest is not None:
            row = self.agents.version(org, digest)
            if row["state"] == WITHDRAWN:
                raise StoreError(f"version {digest} is {row['state']}", 409)
            return self.agents.load(org, digest), {"digest": digest}
        found = self.served().get(str(agent))
        if found is None:
            raise StoreError("no such agent served here", 404)
        return found, {"agent": found.id, "digest": found.digest}

    def _dataset(
        self, org: str, agent: Agent, ref: Mapping[str, str], *, before: int | None = None
    ) -> tuple[Dataset, CheckedDataset | None]:
        """A job's dataset: one the agent declares (`{"name": ...}`) or one of the organization's
        stored datasets (`{"id": ...}`), loaded with its case key. 0.3.1 could keep unrelated
        extra keys. Two competing selectors are ambiguous at this writer mark."""
        from mendari.evals.harness import load_dataset

        if ("name" in ref) == ("id" in ref):
            raise StoreError("the job's dataset reference is ambiguous", 409)
        if "name" in ref:
            name = ref["name"]
            declared = agent.manifest.evaluation.datasets
            if name not in declared:
                raise StoreError(
                    f"{agent.id} declares no dataset of that name (it has {sorted(declared)})"
                )
            path = declared[name]
            raw = agent.read_bytes(path)
            # Also covers an agent served from disk, and a job made by an older process.
            with _dataset_evidence():
                _improvement.check_agent_file(raw)
            return load_dataset(agent.path(path), name=name, raw=raw, label=path), None
        source = self.agents.checked_dataset(org, ref["id"])
        if (source.org, source.dataset_id) != (org, ref["id"]) or (
            before is not None and source.created_seq >= before
        ):
            raise StoreError("the job's dataset changed since it was created", 409)
        name = source.name
        data = load_dataset(f"{name}.jsonl", name=name, raw=source.raw, label=name)
        return data, source if source.head is not None else None

    def _job_dataset(
        self,
        org: str,
        row: Mapping[str, Any],
        target: Agent,
        *,
        report: Mapping[str, Any] | None = None,
    ) -> tuple[Dataset, CheckedDataset | None]:
        """A name and a stored id both have to resolve to the verified job input.

        Verify the original creation commitment independently of the mutable
        reference. The progress and comparison checks use this same target
        and dataset to verify the saved header and case lines.
        """
        with _dataset_evidence():
            job = self._shown(row)
            recorded = self.store.report_record(report, org) if report is not None else None
            with self.store._db.snapshot() as db, db.text_as_found():
                created = _improvement.job_commitment(db, org, job, recorded)
            data, source = self._dataset(org, target, job["dataset"], before=created)
            if (
                target.digest != job["digest"]
                or job.get("agent", target.id) != target.id
                or data.sha256 != job["dataset_sha256"]
                or type(row["dataset_cases"]) is not int
                or row["dataset_cases"] != len(data.records)
                or type(row["done"]) is not int
                or type(row["total"]) is not int
                or not 0 <= row["done"] <= row["total"] <= len(data.records)
                or row["total"] == 0
            ):
                raise StoreError("the job's dataset changed since it was created", 409)
        return data, source

    # -- writes ------------------------------------------------------------------------------

    def create(
        self,
        org: str,
        *,
        by: str,
        digest: str | None = None,
        agent: str | None = None,
        dataset: Mapping[str, str],
        variants: Mapping[str, str] | None = None,
        limits: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        """A queued job of `org` evaluating a version (or an agent served here) on a dataset, with
        `variants` (default: the version's own). A remote variant needs the organization's
        evaluation quota for its provider type (`eval_llm`) to be set, and runs on
        `REMOTE_LIMIT` cases at most. Chained `store_job.created`. The job names its dataset by
        one key, and keeps the reference as it is given and answers with it."""
        org = _dataset_org(org)
        if set(dataset) not in ({"name"}, {"id"}):
            raise StoreError(
                'a job names its dataset by one key: {"name": ...} for one the agent declares, '
                'or {"id": ...} for one of the organization\'s'
            )
        target, named = self._target(org, digest, agent)
        data, source = self._dataset(org, target, dataset)
        claim = idempotency.claimed(store_admin.JOB)
        if claim is not None:
            metadata = (
                (data.sha256, len(data.records), source is not None) if "id" in dataset else None
            )
            if (
                claim.scope.org != org
                or claim.scope.principal != by
                or len(claim.ids) != 3
                or claim.ids[1] != store_admin.job_target(named, dataset, variants, metadata)
            ):
                raise StoreError("the reserved job's version or dataset changed", 409)
        problems = record_problems(target.manifest, data)
        if problems:
            raise StoreError(f"the dataset does not fit the agent: {problems[0]}")
        slots = target.manifest.providers
        for slot, variant in (variants or {}).items():
            if slot not in slots or variant not in slots[slot].variants:
                has = {name: sorted(slots[name].variants) for name in sorted(slots)}
                raise StoreError(f"{target.id} has no such variant in such a slot (it has {has})")
        decision = self.decision_for(target, variants or {})
        total = min(len(data.records), MAX_CASES)
        if decision.is_remote:
            types = {info.type for info in decision.provider_info.values()} & {"llm"}
            unset = sorted(t for t in types if f"eval_{t}" not in (limits or {}))
            if unset:
                raise StoreError(
                    "a remote variant needs this organization's evaluation quota "
                    f"({', '.join('eval_' + t for t in unset)} in MENDARI_ORG_DAILY_LIMITS)"
                )
            total = min(total, REMOTE_LIMIT)
        job_id, now = claim.ids[0] if claim else str(uuid.uuid4()), _now()
        config = {"variants": dict(sorted((variants or {}).items()))}
        quota = (limits or {}).get("store_jobs")
        day = engine_clock.today().isoformat()
        reads = [
            _locked(org, job_id),  # none yet: its id is new
            Read("SELECT jobs FROM store_usage WHERE org = ? AND day = ?", (org, day)),
        ]
        # The job's row (locked, `NOWAIT`) and the day's usage in the opening; the day's usage,
        # the job and its event in one write sent with its COMMIT (ADR-0038).
        with self.store._db.session(exclusive=True, reads=reads) as db:
            existing, used = db.found
            if existing:
                raise StoreError("a job with this identifier already exists", 409)
            if source is not None:
                self.agents.check_dataset_head(db, source.head)
            if quota is not None and (int(used[0]["jobs"]) if used else 0) >= quota:
                raise StoreError(f"this organization has made its {quota} jobs for today", 429)
            payload = {"job": job_id, **named, "dataset_sha256": data.sha256, "by": by}
            chained = self.store._bound(payload, org)
            (event,) = self.store._append_many(
                db, "store_job.created", [(f"store_job:{job_id}", chained)]
            )
            columns = (
                "id",
                "org",
                "target",
                "dataset",
                "dataset_sha256",
                "dataset_cases",
                "config",
                "state",
                "done",
                "total",
                "lines",
                "created_by",
                "created_at",
            )
            values = (
                job_id,
                org,
                _canonical(named),
                _canonical(dict(dataset)),
                data.sha256,
                len(data.records),
                _canonical(config),
                QUEUED,
                0,
                total,
                "[]",
                by,
                now,
            )
            answer = store_admin.queued_job(dict(zip(columns, values, strict=True)))
            store_admin.commit_job(
                db,
                claim,
                event,
                [
                    Insert(
                        "store_usage",
                        ("org", "day", "uploads", "bytes", "jobs"),
                        ((org, day, 0, 0, 1),),
                        "ON CONFLICT (org, day) DO UPDATE SET jobs = store_usage.jobs + 1",
                    ),
                    Insert("store_jobs", columns, (values,)),
                ],
                answer,
                len(data.records),
                improvement=source is not None,
            )
        return answer

    def advance(
        self,
        org: str,
        job_id: str,
        *,
        reader: str | None = None,
        pay_again: bool = False,
        step: _job_steps.Step | None = None,
    ) -> dict[str, Any]:
        """Take the job's next step, if no other call holds it. While it has cases to decide,
        that is a slice: claimed in one transaction, as many cases decided as fit
        `SLICE_SECONDS`, their ledger lines kept, and, on the last slice, the report written
        with its ledger (`save_report`, chained `eval.recorded`). Called twice at once, the
        second does nothing; each case is decided once. On reviewed inputs, chain every
        attempted case for the scoped requester. A library call without one supplies its
        own `reader`. The creator of a job need not be the person running it.

        Once a slice drops a case with paid calls (or a save cannot complete after paid calls),
        the job records a pause marker in `claim` (with `claimed_until` NULL) atomically as it
        releases its claim (re-check 9, R9-1). Any later advance without `pay_again=True` (a held
        caller's own ask, a second window, a reload, a resend) is refused with that stored
        refusal (`JobPaused`: exact status, error code, words, `paid_again=True`, no
        `Retry-After`), deciding nothing and leaving the pause marker intact. Passing
        `pay_again=True` overwrites the pause marker with a new active claim and runs the next
        slice (unless another call actively holds the claim, in which case `held` is answered
        without clearing anything).

        A job with every case kept and no report (the call that kept its last cases met a busy
        store at the report, or ended before it) has nothing to decide: its step is the report,
        with no slice claimed or run (`_report`), never blocked by a pause marker.

        Answers the job as its step left it: as the save of a slice's cases left it, or the
        report's write, never from a read made after, which a busy store could refuse a call
        that had kept something. A slice its model account's rate limit ended at a case's
        first call, with cases kept, adds what it met there (`turned`, a `TurnedAway`: the
        provider's own time among it): the job goes on after that time, and advanced before it,
        its next call is turned away again. A call that took no step because another holds the
        job's slice adds how long that call's claim still runs (`held_s`, `_left_to`): asked
        again at once, it is answered the same. A call whose own slice lost the job to another
        call adds how many cases it decided and did not keep (`lost`); one whose slice had not
        the time for one case adds how long a case may take (`short_s`)."""
        org = _dataset_org(org)
        claim, now, claimed = uuid.uuid4().hex, engine_clock.utc_now(), engine_clock.monotonic()
        ends = self.clock() + SLICE_REQUEST_S
        observed: dict[str, Any] | None = None
        claim_confirmed = True
        with _job_steps.settling(step), self.store._db.unchained([_locked(org, job_id)]) as db:
            row = _found(db)
            done, total = int(row["done"]), int(row["total"])
            until = row["claimed_until"]
            terminal = row["state"] not in (QUEUED, RUNNING)
            held = not terminal and until is not None and datetime.fromisoformat(str(until)) > now
            if step is None and (terminal or held):
                return self._shown(row) if terminal else self._left_to(row, now)

            # The locked reference decides whether this person needs to be a reader.
            # The full source check before dispatch must agree.
            reviewed = _reviewed_source(db, org, row)
            if reviewed:
                reader = _input_reader(reader)
            if step is not None:
                step.witness = self._step_witness
                step.check_member(db, reviewed or _job_steps.needs_reader(step.key))
                step.begin(row, reviewed, pay_again)
            # A custom provider may disclose its first charge only in a
            # returned result. Protect every new claim in the claim write
            # itself. Neither a second marker write nor a final pause is
            # required to protect an interrupted send through lease expiry.
            claim = _job_steps.ACTIVE + claim
            if reviewed:
                claim = _REVIEWED + claim

            previous = step.binding.phase if step else None
            if previous == "report":
                if not terminal and (done != total or not step or not step.matches(row)):
                    raise StoreError("the saved job changed before its report", 409)
            elif previous == "working":
                # A crash could have paid for this slice. The old consent (if any)
                # was used in the claim. A replacement may observe, never dispatch.
                assert step is not None
                if (
                    row["state"] == RUNNING
                    and done == int(step.binding.start)
                    and until
                    and not held
                ):
                    step.end = _job_steps.End("unknown", paid=True)
                    step.refusal = _refusal(step.end, row, done)
                    observed = self._shown(row)
                elif not terminal:
                    observed = self._left_to(row, now, lost=0)
            elif held:
                observed = self._left_to(row, now)
            elif not terminal and done < total:
                if (
                    step
                    and step.expected_pause is not None
                    and (
                        not pay_again
                        or not row["claim"]
                        or step.expected_pause != _job_steps.pause_id(job_id, row["claim"])
                    )
                ):
                    raise StoreError(
                        "That pause changed. Check the job before confirming again.", 409
                    )
                paused = None
                end = None
                if not pay_again:
                    if until is not None and (
                        reviewed or str(row["claim"]).startswith((_REVIEWED, _job_steps.ACTIVE))
                    ):
                        end = _job_steps.End("unknown", paid=True)
                        paused = _refusal(end, row, done)
                    else:
                        # A spent lease cannot clear a stored pause.
                        paused = _paused(row["claim"])
                        if paused is not None and step is not None:
                            end = _pause_end(row, paused)
                if paused is not None:
                    if step is None:
                        raise paused
                    observed, step.end, step.refusal = self._shown(row), end, paused
                else:
                    expiry = (now + timedelta(seconds=SLICE_REQUEST_S)).isoformat()
                    take = Update(
                        "store_jobs",
                        ("id",),
                        ("state", "claim", "claimed_until"),
                        ((job_id, RUNNING, claim, expiry, row["claim"], until),),
                        compared=("claim", "claimed_until"),
                    )
                    if step is None:
                        _commit_progress(db, [take])
                        claim_confirmed = db.counts == [1]
                    else:
                        running = {**row, "state": RUNNING, "claim": claim, "claimed_until": expiry}
                        step.write(db, _job_steps.effects(step.resume(running, "working"), [take]))
            elif not terminal and step is not None:
                step.write(db, step.resume(row, "report"))

            if observed is not None and step is not None:
                if step.refusal is not None:
                    step.pause = _job_steps.pause_id(job_id, row["claim"])
                step.write(db, step.settle(observed, end=step.end, refused=step.refusal))
        if observed is not None:
            if step is not None and step.refusal is not None:
                raise step.refusal
            return observed
        if terminal:
            assert step is not None
            return self._attach(org, job_id, step)
        if done >= total:
            return self._report(org, job_id, total, step=step)
        attempts = _Attempts()
        # An unkeyed confirmation can encounter a short slice or a first-call
        # rate limit as well. Preserve its pause unless progress actually commits.
        prior = (
            (row["claim"], row["claimed_until"])
            if step is None
            and pay_again
            and (
                (reviewed and row["claimed_until"] is not None)
                or str(row["claim"]).startswith((_PAUSED, _REVIEWED, _job_steps.ACTIVE))
            )
            else None
        )
        if not claim_confirmed:
            # No dispatch yet. The release reads the exact marker under the
            # job lock, restores any prior consent requirement and never
            # overwrites a successor that won while the reply was missing.
            self._release(org, job_id, claim, prior=prior)
            raise _busy_step(StoreBusy("connection"), done, total)
        try:
            part = self._slice(
                org, row, done, total, ends, reviewed=reviewed, step=step, attempts=attempts
            )
        except Unavailable as refused:
            # A local decision can be interrupted before making any call.
            # Only a local decision that handed back its meter establishes
            # a zero-send result. A missing report leaves the claim active.
            billed, unkept = attempts.interrupted(self.store, org, reader)
            if billed or attempts.uncertain:
                if step is not None:
                    step.claim.unconfirmed = True
                if step is None and billed:
                    failed = _job_steps.End(
                        "unsaved", len(attempts.results), paid=True, unkept=unkept
                    )
                    lost_payment = _refusal(failed, row, done)
                    self._release(org, job_id, claim, pause=_pause(lost_payment, failed))
                    raise lost_payment from None
                if unkept:
                    raise EvaluationUnrecorded(
                        "connection",
                        calls_unkept=unkept,
                        work="slice",
                        paid_again=True,
                        said=(
                            f"The job stopped during a case. {usage_said(unkept)} "
                            "Check its progress before authorizing another payment."
                        ),
                    ) from None
                raise PartlyDone("connection") from None
            # Nothing of the slice was kept: the next call takes it again at once, rather than
            # when its claim expires (when the store can say so now). A busy store met as the
            # slice read what it runs (a refusal of its own has its own words) is the job's to
            # say.
            lost = self._release(org, job_id, claim, step=step, prior=prior)
            if lost is not None:
                return lost
            if type(refused) is StoreBusy:
                raise _busy_step(refused, done, total) from None
            raise
        except MendariError as error:
            if attempts.results or attempts.current is not None or attempts.under_way is not None:
                # Take the same guarded terminal path as a source denial.
                # Losing that write must preserve the charge and paid pause.
                part = _Slice(
                    None,
                    attempts.usage(),
                    None,
                    denied=StoreError(_reason(error), 409),
                    attempted=tuple(attempts.reads),
                    discarded=len(attempts.results),
                    uncertain=attempts.uncertain,
                )
            else:
                try:
                    return self._fail(org, job_id, claim, _reason(error), step=step)
                except Unavailable as refused:
                    if step is None or not step.claim.unconfirmed:
                        lost = self._release(org, job_id, claim, step=step, prior=prior)
                        if lost is not None:
                            return lost
                    if type(refused) is StoreBusy:
                        raise _busy_step(refused, done, total, cannot=_reason(error)) from None
                    raise
        except (Exception, CancelledError) as error:
            # Unexpected provider errors and cancellation can interrupt a
            # partially metered case. Nothing has tried to save this slice.
            # Keep its claim through expiry and preserve the underlying error.
            if step is not None:
                step.claim.unconfirmed = True
            _, unkept = attempts.interrupted(self.store, org, reader)
            if unkept:
                if isinstance(error, CancelledError):
                    error.add_note(usage_said(unkept))
                else:
                    failed = _job_steps.End(
                        "unsaved", len(attempts.results), paid=True, unkept=unkept
                    )
                    raise _refusal(failed, row, done) from None
            raise
        # The slice now owns all calls, including the interrupted case.
        # Do not keep its individual decisions alive through a report retry.
        del attempts
        owner = _ProgressOwner()
        try:
            return self._publish_slice(
                org, job_id, row, claim, claimed, part, reader, step, prior, owner
            )
        except (Exception, CancelledError) as error:
            if not owner.unsubmitted(error):
                raise
            if step is not None:
                step.claim.unconfirmed = True
            _, unkept = _interrupted(
                self.store, org, reader, part.usage, part.attempted[owner.reads_submitted :]
            )
            if unkept:
                if isinstance(error, CancelledError):
                    error.add_note(usage_said(unkept))
                else:
                    lost_cases = len(part.whole.lines) if part.whole else part.discarded
                    failed = _job_steps.End(
                        "unsaved", lost_cases, paid=part.paid_if_unsaved, unkept=unkept
                    )
                    raise _refusal(failed, row, done) from None
            raise

    def _publish_slice(
        self,
        org: str,
        job_id: str,
        row: Mapping[str, Any],
        claim: str,
        claimed: float,
        part: _Slice,
        reader: str | None,
        step: _job_steps.Step | None,
        prior: tuple[str, str | None] | None,
        owner: _ProgressOwner,
    ) -> dict[str, Any]:
        done, total = int(row["done"]), int(row["total"])
        if part.short_s is not None:
            # It had not the time for one case: nothing decided, nothing paid for, and the
            # slice free again at once. The job as its claim left it, with why.
            short = {**self._shown(row), "state": RUNNING, "short_s": part.short_s}
            if step is not None:
                step.shown = short
            return self._release(org, job_id, claim, step=step, prior=prior) or short
        self._give_back(part)
        # Its cases are paid for: what is written of them meets a busy store and is tried again
        # while the claim holds, every wait ending by its end (the pool's check of a connection
        # half a second at worst past what it is given: `CHECK_FLOOR_S`), and the deadline its
        # decisions ran under allows (ADR-0029). The cases left the room for it (`SAVE_ROOM_S`).
        # A slice ended before its time keeps them all the same: whatever ended it, the cases it
        # decided whole before the case under way are the agent's own (re-check 8, R8-2).
        until = claimed + SLICE_REQUEST_S - CHECK_FLOOR_S
        if part.deadline_s is not None:
            until = min(until, engine_clock.monotonic() + part.deadline_s)
        instant = partial(within_stop, until)

        def end_refusal(*, kept: int, kept_now: int, unkept: int) -> Unavailable:
            """The refusal for a slice that ended early (either part-way through a paid case,
            or at a case's first call / before its next case for a store busy or deployment
            `Cut`)."""
            ended, turned = part.ended, part.turned
            assert ended is not None
            if turned is not None:
                return JobCaseUnfinished(
                    turned,
                    done=kept,
                    total=total,
                    kept=kept_now,
                    why=part.gave_up,
                    patience_s=REQUEST_PATIENCE_S,
                    slice_s=SLICE_REQUEST_S,
                    calls_unkept=unkept,
                    command="agent" in json.loads(row["target"]),  # an agent served here
                )
            if isinstance(ended, OutOfTime):
                return JobCaseUnfinished(
                    None,
                    done=kept,
                    total=total,
                    kept=kept_now,
                    why="time",
                    patience_s=REQUEST_PATIENCE_S,
                    slice_s=SLICE_REQUEST_S,
                    calls_unkept=unkept,
                )
            return cut_refusal(
                ended,
                calls_unkept=unkept,
                work="slice",
                said=slice_cut(
                    ended,
                    under_way=part.under_way,
                    paid=part.paid,
                    kept=kept_now,
                    done=kept,
                    total=total,
                    calls_unkept=unkept,
                ),
                paid_again=part.paid,
            )

        whole = part.whole
        kept_now = len(whole.lines) if whole else 0
        kept = done + kept_now
        progress = {**self._shown(row), "state": RUNNING, "done": kept}
        refusal: Unavailable | None = None
        facts: _job_steps.End | None = None
        ended, turned = part.ended, part.turned
        if ended is not None and (part.under_way or kept < total):
            if turned is not None and not part.paid and whole:
                progress["turned"] = turned
            elif isinstance(ended, OutOfTime) and not part.paid:
                progress.update(short_s=part.case_s, ran_out=True, kept_now=kept_now)
            else:
                if part.paid or step:
                    facts = _job_steps.End.cut(
                        ended,
                        kept=kept_now,
                        paid=part.paid,
                        under_way=part.under_way,
                        why=part.gave_up,
                    )
                if turned is not None and not part.paid:
                    refusal = JobWaiting(turned, done=kept, total=total)
                else:
                    refusal = end_refusal(kept=kept, kept_now=kept_now, unkept=0)
        pause = _pause(refusal, facts) if refusal and part.paid else None
        if step is not None:
            step.end, step.refusal, step.shown = facts, refusal, progress
            if pause:
                step.pause = _job_steps.pause_id(job_id, pause)
        if whole is not None or part.attempted or part.denied is not None:
            decided_now = kept_now + part.discarded
            try:
                try:
                    if part.attempted:
                        assert reader is not None
                        # Each batch commits separately. A refusal of a later batch
                        # may retry only that batch, within the one save deadline.
                        for i, batch in enumerate(self.store.input_read_batches(part.attempted)):
                            chained = retried(
                                partial(owner.record_reads, self.store, org, batch, reader=reader),
                                until=instant,
                                first_s=0.0 if i else RECORD_FIRST_S,
                            )
                            if chained != len(batch):
                                raise StoreError("the job's input reads could not be verified", 409)
                    if part.denied is not None:
                        raise part.denied
                    if whole is not None:

                        def save() -> tuple[bool, dict[str, Any]]:
                            with _retriable_write(owner):
                                return self._keep(
                                    org,
                                    job_id,
                                    claim,
                                    done,
                                    whole,
                                    part.usage,
                                    pause=pause,
                                    step=step,
                                    owner=owner,
                                )

                        saved, shown = retried(save, until=instant, first_s=RECORD_FIRST_S)
                        if not saved:
                            return shown
                except StoreError as invalid:
                    # A fenced save may already have paid usage. Do not count it twice.
                    if (step is not None and step.claim.unconfirmed) or not owner.unsubmitted(
                        invalid
                    ):
                        raise
                    return self._fail(
                        org,
                        job_id,
                        claim,
                        invalid.said,
                        usage=part.usage,
                        lost=decided_now,
                        step=step,
                        owner=owner,
                    )
            except StoreBusy as busy:
                # No progress committed. Settle the pause and its receipt together.
                if (step is not None and step.claim.unconfirmed) or (
                    owner.writer is not None and owner.writer.committed
                ):
                    raise
                paid = part.paid_if_unsaved
                with tenancy.acting_for(org):
                    unkept = owner.count(self.store, part.usage, instant)
                unrecorded = EvaluationUnrecorded(
                    busy.wait,
                    calls_unkept=unkept,
                    work="slice",
                    said=slice_unkept(
                        decided=decided_now,
                        paid=paid,
                        done=done,
                        total=total,
                        calls_unkept=unkept,
                        uncertain=part.uncertain,
                    ),
                    paid_again=paid,
                )
                failed = _job_steps.End(
                    "unsaved", decided_now, under_way=part.uncertain, paid=paid, unkept=unkept
                )
                if step is not None:
                    step.end, step.refusal = failed, unrecorded
                    step.shown = {**self._shown(row), "state": RUNNING}
                lost = self._release(
                    org,
                    job_id,
                    claim,
                    pause=_pause(unrecorded, failed) if paid else None,
                    step=step,
                    prior=prior,
                )
                if lost is not None:
                    return lost
                raise unrecorded from None
        if whole is None:
            if step is None:
                with tenancy.acting_for(org):
                    unkept = owner.count(self.store, part.usage, instant)
                if unkept and facts:
                    facts = replace(facts, unkept=unkept)
                    refusal = end_refusal(kept=kept, kept_now=0, unkept=unkept)
                    pause = _pause(refusal, facts)
            lost = self._release(
                org,
                job_id,
                claim,
                pause=pause,
                step=step,
                usage=part.usage,
                prior=prior,
                owner=owner,
            )
            if lost is not None:
                return lost
        if refusal is not None:
            raise refusal
        if kept >= total:
            return self._report(org, job_id, total, step=step)
        return progress

    def _give_back(self, part: _Slice) -> None:
        """Give back the count of the call a slice's model account turned away and the slice
        did not wait for (`_Slice.turned`): counted before it was sent, as every call is, and
        never answered, and the job makes it again in a later slice, counted then (the module's
        docstring). In a transaction of its own, outside the chain's lock, as it was counted
        (`AuditStore.give_back_call`), before the slice's cases are saved: once the slice's
        run has ended that count is no call's, whatever becomes of the slice. Its waits end as
        a first try's do (`FIRST_TRY_S`), so it takes next to nothing of the time the cases'
        save has; a store too busy for it leaves the count spent."""
        turned = part.turned
        counted = None if turned is None else turned.counted
        if not isinstance(counted, Counted):
            return
        with suppress(Unavailable), within(engine_clock.monotonic() + FIRST_TRY_S):
            self.store.give_back_call(counted)

    def _keep(
        self,
        org: str,
        job_id: str,
        claim: str,
        done: int,
        whole: _Whole,
        usage: Mapping[str, Metered],
        *,
        pause: str | None = None,
        step: _job_steps.Step | None = None,
        owner: _ProgressOwner | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Keep a slice's cases with the job, and what its remote calls used in the usage
        ledger, in one transaction. Whether they were kept, and the job to answer with: as this
        write left it once kept, read from no later transaction (what it changes of what a job
        shows is its count of cases decided); as it is when the slice outlived its claim
        (`_left_to`: another call's now, if that call holds it still), where its calls are
        counted all the same (they were made), and the answer says how many cases it decided
        and could not keep (`lost`: never "did nothing", re-check 7, n1). Its claim covers its
        time and every wait of it ends inside it, so this is only reached where something past
        Mendari's own waits held the slice (a machine too loaded to run it). Where `pause` is set
        (the slice dropped a case with paid calls), `claim` is updated to `pause` atomically as
        `claimed_until` is cleared, leaving no window for an unconfirmed caller."""
        # Its waits, each given its share of the slice's time left (`after`): the job's row in
        # the opening, then each of the organization's `usage_ledger` rows (one a provider type
        # its calls used), which its COMMIT trip's upsert may wait for behind another writer of
        # it (`add_usage`, a report's).
        plan = None
        proposed = None
        opening = [_locked(org, job_id)]
        if whole.prepared is not None or step is not None:
            # The serialized prefix, guard and charge all count against the
            # same cap. Prepare them before an improvement job takes the lock.
            if whole.prepared is not None:
                progress = whole.prepared.progress
            else:
                assert step is not None and step.original is not None
                progress = _progress(step.original, whole.lines, whole.latencies, whole.header)
            charges = usage_insert(org, "evaluation", usage)
            kept = done + len(whole.lines)
            update = _save_cases(job_id, kept, progress, pause, claim)
            if step is not None:
                if (whole.prepared is not None) != _job_steps.needs_reader(step.key) or (
                    whole.prepared is not None
                    and (
                        step.original is None or _job_inputs(step.original) != whole.prepared.inputs
                    )
                ):
                    raise StoreError("the job changed before its cases could be saved", 409)
                plan = _job_steps.effects(step.progress(kept, progress), [update], charges)
                proposed = plan.writes
            else:
                proposed = Writes((update,) if charges is None else (charges, update))
        if whole.prepared is not None:
            assert proposed is not None
            if proposed.bytes > LOCK_WRITE_BYTES:
                raise StoreError("the improvement job's progress exceeds the storage limit", 409)
            source = whole.prepared.source
            fresh = self.agents.refresh_dataset(org, source.dataset_id, source)
            with (
                _job_steps.settling(step),
                self.store._db.session(exclusive=True, reads=opening) as db,
            ):
                if owner is not None:
                    owner.writer = db
                self._source_current(db, fresh)
                return self._write_slice(
                    db,
                    org,
                    job_id,
                    claim,
                    done,
                    whole,
                    usage,
                    pause,
                    protected=proposed,
                    step=step,
                    plan=plan,
                )
        after = sum(1 for metered in usage.values() if metered.calls)
        with _job_steps.settling(step), self.store._db.unchained(opening, after=after) as db:
            if owner is not None:
                owner.writer = db
            return self._write_slice(
                db, org, job_id, claim, done, whole, usage, pause, step=step, plan=plan
            )

    def _lost(
        self,
        db: Session,
        step: _job_steps.Step,
        row: Mapping[str, Any],
        lost: int,
        charges: Insert | None,
    ) -> dict[str, Any]:
        """This claimant can record its own observation and usage, never the job."""
        if (
            step.binding.metadata != _job_steps.immutable(row)
            or row["state"] not in (RUNNING, QUEUED, DONE, FAILED)
            or type(row["done"]) is not int
            or not int(step.binding.start) <= row["done"] <= row["total"]
        ):
            # A different job is no source for a response. Only the known
            # charges can be settled, and the dispatch must never be repeated.
            step.claim.unconfirmed = True
            if charges is not None:
                _commit_progress(db, [charges])
            raise StoreError("the original job can no longer be verified", 409)
        shown = self._left_to(row, lost=lost)
        # If the winner has already finished, verify the actual report after
        # this lock closes. Even then only our lost count belongs to this key.
        step.verify_finish = row["state"] in (DONE, FAILED)
        proof = _sha(self._shown(row)) if step.verify_finish else "-"
        step.write(db, _job_steps.effects(step.settle(shown, terminal=proof), [], charges))
        return shown

    def _release_step(
        self,
        org: str,
        job_id: str,
        claim: str,
        step: _job_steps.Step,
        usage: Mapping[str, Metered] | None,
        pause: str | None,
        owner: _ProgressOwner | None = None,
    ) -> dict[str, Any] | None:
        """Release a no-progress claim only together with the exact outcome.

        A known abort before dispatch restores the original position and
        reservation. A paid refusal keeps its marker even if the reply is lost.
        """
        charges = usage_insert(org, "evaluation", usage or {})
        try:
            with (
                _job_steps.settling(step),
                last_step(),
                self.store._db.unchained(
                    [_locked(org, job_id)], after=len(charges.rows) if charges else 0
                ) as db,
            ):
                if owner is not None:
                    owner.writer = db
                row = _found(db)
                if not _owns_step(step, row, claim):
                    # A busy save can reach release after deciding whole cases.
                    lost = step.end.kept if step.end is not None else 0
                    return self._lost(db, step, row, lost, charges)
                changed: tuple[str, ...]
                if step.shown is None:
                    original = step.original
                    assert original is not None
                    plan = step.restore(original)
                    changed = ("state", "claim", "claimed_until")
                    values = tuple(original[name] for name in changed)
                else:
                    if pause:
                        step.pause = _job_steps.pause_id(job_id, pause)
                    plan = step.settle(step.shown, end=step.end, refused=step.refusal)
                    changed = ("claim", "claimed_until")
                    # Releasing an unpaid, empty attempt cannot spend consent
                    # on a future poll. Keep the earlier pause in that case.
                    if (
                        not pause
                        and step.original
                        and step.original["claim"]
                        and (
                            str(step.original["claim"]).startswith(
                                (_PAUSED, _REVIEWED, _job_steps.ACTIVE)
                            )
                            or _job_steps.needs_reader(step.key)
                        )
                    ):
                        values = (step.original["claim"], step.original["claimed_until"])
                    else:
                        values = (pause, None)
                release = Update(
                    "store_jobs", ("id",), changed, ((job_id, *values, claim),), compared=("claim",)
                )
                step.write(db, _job_steps.effects(plan, [release], charges))
        except StoreBusy:
            # A confirmed abort can still account for a call independently.
            # Leave the working reservation and claim in force if we cannot
            # save the paid pause. Expiry then requires new consent.
            if step.claim.unconfirmed:
                raise PartlyDone("connection") from None
            if usage:
                assert owner is not None
                with tenancy.acting_for(org):
                    unkept = owner.count(self.store, usage, engine_clock.monotonic)
                if unkept and step.end is not None and step.original is not None:
                    facts = replace(step.end, unkept=unkept)
                    raise _refusal(facts, step.original, int(step.original["done"])) from None
            if step.refusal is not None and getattr(step.refusal, "paid_again", False):
                raise step.refusal from None
            raise
        return None

    def _source_current(self, db: Session, source: CheckedDataset) -> None:
        try:
            self.agents.check_dataset_head(db, source.head)
        except DatasetMoved:
            # A concurrent, unrelated append can move the head. Retry validation
            # within the existing persistence budget, never the provider calls.
            raise StoreBusy("lock") from None

    def _write_slice(
        self,
        db: Session,
        org: str,
        job_id: str,
        claim: str,
        done: int,
        whole: _Whole,
        usage: Mapping[str, Metered],
        pause: str | None,
        *,
        protected: Writes | None = None,
        step: _job_steps.Step | None = None,
        plan: _job_steps.Plan | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        row = _found(db)
        if step is not None:
            assert plan is not None and step.shown is not None
            if not _owns_step(step, row, claim):
                return False, self._lost(
                    db, step, row, len(whole.lines), usage_insert(org, "evaluation", usage)
                )
            step.write(db, plan)
            return True, step.shown
        if protected is not None:
            # The final update is the only claim-dependent change. Every
            # earlier row in this exact bounded statement counts actual calls.
            writes = list(protected.writes[:-1])
        else:
            used = usage_insert(org, "evaluation", usage)
            writes = [] if used is None else [used]
        if row["claim"] != claim:
            _commit_progress(db, writes)
            return False, self._left_to(row, lost=len(whole.lines))
        if whole.prepared is None:
            progress = _progress(row, whole.lines, whole.latencies, whole.header)
            writes.append(_save_cases(job_id, done + len(whole.lines), progress, pause, claim))
            _commit_progress(db, writes)
        else:
            assert protected is not None
            if (
                row["state"] != RUNNING
                or row["done"] != done
                or _job_inputs(row) != whole.prepared.inputs
            ):
                raise StoreError("the job changed before its cases could be saved", 409)
            _commit_progress(db, protected)
        return True, {**self._shown(row), "done": done + len(whole.lines)}

    def _release(
        self,
        org: str,
        job_id: str,
        claim: str,
        *,
        pause: str | None = None,
        step: _job_steps.Step | None = None,
        usage: Mapping[str, Metered] | None = None,
        prior: tuple[str, str | None] | None = None,
        owner: _ProgressOwner | None = None,
    ) -> dict[str, Any] | None:
        """Give back the claim of a slice that kept nothing, so that the next call takes it at
        once (another instance's, when a stop cut it: a last step, given 2 s at the least past
        the drain, `db.last_step`); a store too busy for that lets the claim expire instead, and
        as the claim was written active, the next call then waits for a person to confirm
        (`JobPaused`): nothing stored says the slice sent no call. Where `pause` is set,
        atomically replaces the active claim with the pause marker while clearing
        `claimed_until`, only if this slice still owns `claim`."""
        if step is not None:
            return self._release_step(org, job_id, claim, step, usage, pause, owner)
        read = Read(
            "SELECT claim FROM store_jobs WHERE id = ? AND org = ?", (job_id, org), lock=True
        )
        with (
            suppress(Unavailable),
            last_step(),
            self.store._db.unchained([read]) as db,
        ):
            (rows,) = db.found
            if rows and rows[0]["claim"] == claim:
                marker = prior if prior is not None and pause is None else (pause, None)
                db.commit_with(
                    [
                        Update(
                            "store_jobs",
                            ("id",),
                            ("claim", "claimed_until"),
                            ((job_id, *marker, claim),),
                            compared=("claim",),
                        )
                    ],
                    "",
                )

        return None

    def _slice(
        self,
        org: str,
        row: Mapping[str, Any],
        done: int,
        total: int,
        ends: float,
        *,
        reviewed: bool,
        step: _job_steps.Step | None = None,
        attempts: _Attempts | None = None,
    ) -> _Slice:
        """Decide the next cases within `SLICE_SECONDS`, inside the slice's own time, which ends at
        `ends` (the job's clock) and which its claim covers whole (the module's docstring).

        **A slice never throws away a case it decided whole** (re-check 8, R8-2). Whatever ends
        it before its time (`_Slice.ended`: its model account's rate limit, its own time at a
        wait on its database, a store busy past its own bound, a stop, connections all in use, a
        host short of what a connection needs, a daily count it keeps run out, its way out or its
        own account refused), it decides no case after the one under way, and that case only is
        not among its cases (`_Slice.under_way`), what its calls used counted all the same: its
        figures would count the call the deployment stopped as an answer that failed. Every case
        before it was decided whole, one after another, with no call of it stopped, and is
        kept (`advance`). A case is decided whole when its decision returns with its run not
        cut: where the process was told to stop meanwhile, only if it returned before the
        stop's drain ended, since a call under way at the signal is cut at the drain's end,
        which no failure tells from the agent's own time.

        Its time holds every wait of it (re-check 7, R7-1). A case is started only where its
        agent's whole deadline, a first try of a wait for its own first waits (`WAIT_ROOM_S`)
        and the room its last steps keep (`SAVE_ROOM_S`) still end inside it (re-check 8,
        R8-1): where not even the first fits, the slice decides none (`_Slice.short_s`). Each of
        its waits of Mendari's own ends early enough that the case under way, its agent's side
        whole after it, still does (`room`): the database's, which `within` ends by then, and a
        quota's alert's (`db.time_left`). A wait on the database that the slice's time ends
        before the store's own bound would have is that time's, `OutOfTime`, never a busy
        store's: the slice ends at the case under way (`advance`). A wait for its model account
        is made where it fits and leaves the case a first try of a wait after it (`fits`):
        where it does not, the slice ends at the case that was turned away.

        Before its first case, its reads have the slice's whole time less its last steps: the
        slice's time can end one only once the store has kept the slice waiting for over four
        and a half minutes, which is a busy store's, said as one (`advance`, `_busy_step`)."""
        case_s = 0.0  # what a case may take: its agent's whole deadline, once that is known

        def room() -> float:
            """What the slice's waits of Mendari's own may still take now: its time, less its
            last steps' room, less what the decision under way still owes its agent
            (`deadline.agents_left`; between two cases, a whole deadline)."""
            owed = deadline.agents_left()
            agents = case_s if owed is None else max(owed, 0.0)
            return ends - self.clock() - SAVE_ROOM_S - agents

        # What it reads first: whether a case then still fits is asked after (`fits_a_case`).
        with within(lambda: engine_clock.monotonic() + room()):
            target = self._agent(org, row)
            data, source = self._job_dataset(org, row, target)
            if reviewed != (source is not None):
                raise StoreError("the job's dataset changed before its slice", 409)
            previous, _ = _checked_progress(row, data, target, list(target.manifest.questions))
            variants = _job_evidence.variants(row, target)
            decision = self.decision_for(target, variants)
            with _dataset_evidence():
                _job_evidence.check_dispatch(decision, target, data, variants, previous)
        case_s = decision.deadline_s or 0.0
        started = self.clock()
        attempts = attempts or _Attempts()
        results = attempts.results
        attempted = attempts.reads
        under_way: DecisionResult | None = None  # the case it ended at, which is not kept
        held_s = 0.0  # the waits it made part-way through a case past its first 20 s
        gave_up: Literal["refusal", "patience", "time"] = "refusal"

        def fits(seconds: float, mid_case: bool) -> bool:
            """Whether the slice waits `seconds` for its model account now (`Run.fits`): the
            case, its wait made, keeps a first try of a wait for the waits it makes after it."""
            nonlocal held_s, gave_up
            inside = self.clock() + seconds <= started + SLICE_SECONDS
            if not inside and not mid_case:
                return False  # nothing of the case is paid for: the slice ends here
            if not inside and held_s + seconds > REQUEST_PATIENCE_S:
                gave_up = "patience"  # as long as a request may wait in all (`harness.py`)
                return False
            if seconds + WAIT_ROOM_S > room():
                gave_up = "time"  # the case, its wait made, would end past the slice's time
                return False
            if not inside:
                held_s += seconds
            return True

        def fits_a_case() -> bool:
            """Whether a case begun now ends inside the slice's time, its first waits, its
            agent's whole deadline and the last steps' room after it."""
            return ends - self.clock() - SAVE_ROOM_S - WAIT_ROOM_S >= case_s

        if not fits_a_case():
            return _Slice(None, {}, decision.deadline_s, short_s=case_s + WAIT_ROOM_S + SAVE_ROOM_S)
        denied: StoreError | None = None
        stopped: Unavailable | None = None
        with (
            measuring(waits=True, fits=fits) as run,
            within(lambda: engine_clock.monotonic() + room(), own=True),
        ):
            for record in data.records[done:total]:
                if run.cut_short() is not None:  # told to stop since the case before
                    break
                if results and self.clock() - started > SLICE_SECONDS:
                    break
                if results and not fits_a_case():
                    break
                try:
                    if step is not None and (
                        not results or source is not None or decision.is_remote
                    ):
                        step.check_dispatch()
                    if source is not None:
                        source = self.agents.refresh_dataset(org, source.dataset_id, source)
                        attempted.append(str(record["id"]))
                except Unavailable as unavailable:
                    if not results:
                        raise
                    stopped = unavailable
                    break
                except StoreError as unavailable_source:
                    if not results:
                        raise
                    denied = unavailable_source
                    break
                # Its upstream keys are the case's, the same when a later slice decides it
                # again (ADR-0037, section 3): a service that deduplicates does it once.
                with upstream.scoped(upstream.case_scope(str(row["id"]), done + len(results))):
                    attempts.remote = decision.is_remote
                    attempts.current = run.measured = _CaseMeter()
                    result = attempts.under_way = decision.decide(record["input"])
                    attempts.current = run.measured = None
                if run.cut is not None or _drained():
                    under_way = result  # not among the completed cases
                    break
                results.append(result)
                attempts.under_way = None
        ended = stopped or run.cut_short()
        usage = usage_of([*results, *([] if under_way is None else [under_way])])
        whole = None
        if results:
            part = replace(data, records=data.records[done : done + len(results)])
            built = ledgers.build(decision, part, results)
            ids = [str(record.get("id")) for record in part.records]
            latencies = [int(r.latency_ms) for r in results]
            lines = _lines(built)
            prepared = None
            if source is not None:
                prepared = _Prepared(
                    source, _job_inputs(row), _progress(row, lines, latencies, built.header)
                )
            whole = _Whole(lines, built.header, latencies, ids, prepared)
        paid = under_way is not None and run.paid_calls(under_way.usage) > 0
        return _Slice(
            whole,
            usage,
            decision.deadline_s,
            ended=ended,
            under_way=under_way is not None,
            paid=paid,
            refused_send=under_way is not None
            and not paid
            and any(m.calls for m in under_way.usage.values()),
            gave_up=gave_up,
            denied=denied,
            attempted=tuple(attempted),
        )

    def _agent(self, org: str, row: Mapping[str, Any]) -> Agent:
        """The agent a job runs, when it is still the one the job was made for: each slice
        decides with it, and the report reads its manifest's question order. One that is gone
        (a draft withdrawn, an agent no longer served here) or changed since is a `StoreError`,
        the job's own reason to fail (`_fail`)."""
        named = _job_target(row)
        target, _ = self._target(org, *_named(named))
        if target.digest != named["digest"]:
            raise StoreError("the agent this job runs is no longer the one it was created for")
        return target

    def step_target(self, org: str, job_id: str) -> str:
        """Pin the position before reservation, including a particular pause.

        A known no-work abort can therefore never resubmit consent for a new pause.
        """
        try:
            with self.store._db.session(exclusive=False) as db:
                return _job_steps.position(self._row(db, _dataset_org(org), job_id))
        except StoreError:
            return _sha(["missing-job", org, job_id])

    def _verified_job(
        self,
        org: str,
        job_id: str,
        *,
        terminal: bool,
        reviewed: bool,
    ) -> tuple[dict[str, Any], str, ledgers.Ledger | None]:
        """Verify the original creation link, eligibility and any claimed finish.

        A job may have advanced since a historical observation. Only completion
        depends on its report or on fields which become immutable on failure.
        All potentially large reads are outside a writer.
        """
        with _dataset_evidence():
            with self.store._db.snapshot() as db, db.text_as_found():
                row = self._row(db, org, job_id)
                shown = self._shown(row)
                if reviewed != _reviewed_source(db, org, row):
                    raise StoreError("the job's dataset kind changed", 409)
                created = _improvement.job_commitment(db, org, shown)
                saved = None
                if terminal and row["state"] == DONE:
                    saved = db.one(
                        "SELECT r.created_at,r.agent_id,r.dataset,r.report,r.ledger,e.hash "
                        "FROM eval_reports r JOIN audit_events e "
                        "ON e.decision_id=? AND e.event='eval.recorded' WHERE r.id=? AND r.org=?",
                        (f"eval:{row['report_id']}", row["report_id"], org),
                    )
                    if not saved:
                        raise StoreError("the job's report is unavailable", 409)
                elif terminal and (row["state"] != FAILED or not row["error"] or row["report_id"]):
                    raise StoreError("the job has no verified finish", 409)
            if saved is not None:
                report, ledger = _saved_report(row, saved)
                target = self._agent(org, row)
                data, source = self._job_dataset(org, row, target, report=report)
                _job_evidence.check_report(row, data, target, report, ledger)
                run = report["run"]
                if (
                    row["lines"] != "[]"
                    or row["error"] is not None
                    or not row["finished_at"]
                    or not isinstance(run["engine"], str)
                    or not run["engine"]
                    or set(run) != {"job", "id", "created_at", "latency_ms", "engine"}
                    or _canonical(report) != saved["report"]
                    or set(report) != {*result_of(report), "run", "result_sha256"}
                    or reviewed != (source is not None)
                ):
                    raise StoreError("the job's report has changed", 409)
                if source is not None:
                    self.agents.refresh_dataset(org, source.dataset_id, source)
                digest = _sha([shown, saved["report"], saved["ledger"]])
                return row, _sha([digest, saved["hash"]]), ledger
            if not terminal and "id" in shown["dataset"]:
                source = self.agents.checked_dataset(org, shown["dataset"]["id"])
                if (
                    reviewed != (source.head is not None)
                    or len(source.records) != row["dataset_cases"]
                    or source.created_seq >= created
                    or source.dataset_id != shown["dataset"]["id"]
                    or source.org != org
                ):
                    raise StoreError("the job's dataset changed", 409)
            return row, _sha(shown) if terminal else "-", None

    def _attach(self, org: str, job_id: str, step: _job_steps.Step) -> dict[str, Any]:
        """No report write here. Attach only to a verified finish of this exact job."""
        row, proof, ledger = self._verified_job(
            org, job_id, terminal=True, reviewed=step.binding.reviewed
        )
        if step.binding.metadata != _job_steps.immutable(row):
            raise StoreError("the completed job changed", 409)
        if step.binding.phase == "report":
            # _finish clears the lines. Recover that precise prefix from the
            # verified ledger when a different caller won the report race.
            ready = {**row, "state": RUNNING, "finished_at": None, "report_id": None, "error": None}
            if ledger is not None:
                ready["lines"] = _canonical(_lines(ledger))
            if ledger is None and row["lines"] == "[]":
                # _fail cleared them and kept no copy, so the step's digest cannot be made
                # again. The job is the one above, its finish verified, and a job with every
                # case kept (what a report step is bound to) has no other step to have failed.
                same = row["done"] == row["total"]
            else:
                same = step.matches(ready)
            if not same:
                raise StoreError("the report does not match the saved job step", 409)
        answer = self._shown(row)
        with (
            _job_steps.settling(step),
            self.store._db.unchained([_locked(org, job_id)]) as db,
        ):
            if _job_steps.without_swept(_found(db)) != _job_steps.without_swept(row):
                raise StoreError("the completed job changed", 409)
            step.write(db, step.settle(answer, terminal=proof))
        return answer

    def _step_witness(self, key: idempotency.KeyRow) -> bool:
        """After a cut, the exact key must also identify durable business evidence."""
        if len(key.ids) == 3:
            return True  # a confirmed pre-dispatch abort restored the initial reservation
        bound = _job_steps.Binding.of(key)
        if key.state == "committed":
            return self.replay_step(key, bound.job) is not None
        if bound.phase == "working":
            # A cut at claim must never start a slice using stale authority.
            with self.store._db.snapshot() as db:
                row = db.one("SELECT * FROM store_jobs WHERE org=? AND id=?", (key.org, bound.job))
            return row is not None and _job_steps.position(row) == bound.work
        # _report checks the precise handoff or verifies a concurrent finish.
        return True

    def replay_step(
        self,
        key: idempotency.KeyRow,
        job_id: str,
    ) -> tuple[dict[str, Any], Unavailable | None, int, str] | None:
        """Read a historical job step. No decisions, usage, input reads or reports are written."""
        if tenancy.current() != key.org or not _job_steps.valid(key) or key.state != "committed":
            return None
        bound = _job_steps.Binding.of(key)
        if bound.job != job_id:
            return None
        try:
            receipt = _job_steps.Receipt.read(key)
            row, proof, _ = self._verified_job(
                key.org,
                job_id,
                terminal=receipt.state in (DONE, FAILED),
                reviewed=_job_steps.needs_reader(key),
            )
            if receipt.lost is not None and receipt.state in (DONE, FAILED):
                proof = _sha(self._shown(row))
            if (
                bound.metadata != _job_steps.immutable(row)
                or receipt.terminal != proof
                or receipt.done > row["done"]
            ):
                return None
            shown = receipt.show(self._shown(row), int(bound.start))
            if receipt.end is not None and receipt.end.code == "legacy":
                # An old writer kept no typed facts. The exact pause is evidence
                # only while present. Never copy arbitrary words into the key.
                if _job_steps.pause_id(job_id, row["claim"]) != receipt.pause:
                    return None
                error: Unavailable | None = _paused(row["claim"])
            else:
                error = _refusal(receipt.end, row, receipt.done) if receipt.end else None
            if key.status != (error.status if error else 200):
                return None
            return shown, error, receipt.wait, receipt.pause
        except (StoreError, ValueError, TypeError, LookupError, OverflowError, RecursionError):
            return None

    def _report(
        self, org: str, job_id: str, total: int, *, step: _job_steps.Step | None = None
    ) -> dict[str, Any]:
        """The step of a job whose every case is kept: its report (`_finish`), whichever call
        finds it so. The call that kept the last cases comes here, and so does any later one
        when that call met a busy store at the report, or ended before it: it has nothing to
        decide, so it claims and runs no slice (re-check 5, R5-1: such a call asked a slice
        that had decided nothing for the report's question order, and failed for good).

        The models of the report's ledger are numbered reading each case's answers in the
        manifest's question order, which is the job's own agent's (`_agent`): never what a
        slice happened to decide. A job whose agent is gone or changed by then cannot be
        reported as what it was made for: it is failed with that reason, as a slice that finds
        the same fails it, where a refusal would be met again by every later call and the job
        never end.

        A busy store met here is the job's to say, in its own words (`_busy_step`): the call
        may be the one that kept the last cases, of which "nothing was changed" is false, and
        whichever call it is, the job keeps its `total` cases and takes this step when it is
        advanced again (re-check 6, n4)."""
        cannot: str | None = None  # why the job cannot be reported, once that is known
        try:
            with self.store._db.session(exclusive=False) as db:
                row = self._row(db, org, job_id)
            if row["state"] != RUNNING or row["report_id"] is not None:
                return self._attach(org, job_id, step) if step else self._shown(row)
            if step and not step.matches(row):
                raise StoreError("the saved job changed before its report", 409)
            try:
                order = list(self._agent(org, row).manifest.questions)
            except Unavailable:
                raise
            except MendariError as error:
                cannot = _reason(error)
                return self._fail(org, job_id, None, cannot, step=step)
            try:
                return self._finish(org, row, order, step=step)
            except StoreError as invalid:
                if step and step.claim.unconfirmed:
                    raise
                cannot = invalid.said
                return self._fail(org, job_id, None, cannot, step=step)
        except _Finished:
            assert step is not None
            return self._attach(org, job_id, step)
        except StoreBusy as busy:
            raise _busy_step(busy, total, total, cannot=cannot) from None

    def _finish(
        self,
        org: str,
        row: Mapping[str, Any],
        order: Sequence[str],
        *,
        step: _job_steps.Step | None = None,
    ) -> dict[str, Any]:
        """Write the report of a job whose every case is decided (`row`, as just read), once,
        in one transaction with the job's own state, and answer the job as that write left it
        (`RETURNING`, as `_fail` does: no later read, which a busy store could refuse a call
        whose job is done). `order` is the manifest's question order."""
        from mendari.evals import metrics

        inputs = _job_inputs(row)
        job_id = str(row["id"])
        target = self._agent(org, row)
        data, source = self._job_dataset(org, row, target)
        joined, latencies = _checked_progress(row, data, target, order)
        if joined is None or row["done"] != row["total"]:
            raise StoreError("the job's ledger cases have changed", 409)
        with _dataset_evidence():
            found = result_from_ledger(joined)
            digest = result_sha256(found)
        run = {
            "id": str(uuid.uuid4()),
            "created_at": engine_clock.utc_iso("seconds"),
            "latency_ms": metrics.percentiles(latencies),
            "engine": _engine(),
            "job": job_id,
        }
        report = {**found, "run": run, "result_sha256": digest}
        # Hash the potentially large ledger and report before the chain lock.
        raw = joined.dumps()
        done = {
            **row,
            "state": DONE,
            "report_id": run["id"],
            "finished_at": _now(),
            "lines": "[]",
            "claim": None,
            "claimed_until": None,
        }
        answer = self._shown(done)
        proof = _sha([answer, _canonical(report), raw.decode("ascii")]) if step else "-"
        if step and (
            not step.matches(row) or _job_steps.needs_reader(step.key) != (source is not None)
        ):
            raise StoreError("the saved job changed before its report", 409)
        # The report, ledger, staged event, terminal job and receipt are all
        # conditional on the same live report reservation, in one held trip.
        with (
            _job_steps.settling(step),
            tenancy.acting_for(org),
            self.store._db.session(exclusive=True, reads=[_locked(org, job_id)]) as db,
        ):
            current = _found(db)
            if current["state"] != RUNNING or current["report_id"] is not None:
                if step is not None:
                    raise _Finished
                return self._shown(current)
            if (
                _job_inputs(current) != inputs
                or current["done"] != current["total"]
                or (step is not None and current != row)
            ):
                raise StoreError("the job changed before its report could be saved", 409)
            if source is not None and source.head is not None:
                self._source_current(db, source)
            recorded = self.store.report_record(report, org)
            writes = self.store._insert_report(db, report, run, recorded, org, raw, None)
            changed = ("state", "report_id", "finished_at", "lines", "claim", "claimed_until")
            ended = Update("store_jobs", ("id",), changed, ((job_id, *(done[c] for c in changed)),))
            if step is None:
                db.commit_with([*writes, ended], "")
            else:
                # _insert_report staged eval.recorded and advanced this session's
                # head. Include that exact link without any late query.
                event = db.heads["audit_events"][0]
                plan = step.settle(answer, terminal=_sha([proof, event]))
                step.write(db, _job_steps.effects(plan, [*writes, ended]))
        return answer

    def _fail(
        self,
        org: str,
        job_id: str,
        claim: str | None,
        why: str,
        *,
        usage: Mapping[str, Metered] | None = None,
        lost: int = 0,
        step: _job_steps.Step | None = None,
        owner: _ProgressOwner | None = None,
    ) -> dict[str, Any]:
        """Write the job failed, for a reason of its own (`why`: its agent or its dataset changed
        since it was made), unless another call holds its slice now or ended the job meanwhile,
        and answer from that transaction: the row as its write left it (`RETURNING`), which is
        what every later read of the job answers. `claim` is the failing slice's own; None for the
        report's step (`_report`), which holds none and needs none: a job with every case kept
        has no slice to hold, so a claim still on its row is one nobody gave back, never
        another call's work. The same write empties the cases' ledger lines, as the report's does:
        nothing reads a failed job's, and they hold subgroup values in clear. Every answer before
        it keeps them, since the job can still go on. A last step (`db.last_step`), as a claim
        given back is: a slice
        that fails as a stop's drain ends still writes it, where it was given a millisecond and
        the claim held the slice for its whole time."""
        used = usage_insert(org, "evaluation", usage) if usage else None
        writes: list[Write] = [] if used is None else [used]
        with (
            _job_steps.settling(step),
            last_step(),
            self.store._db.unchained(
                [_locked(org, job_id)], after=len(used.rows) if used else 0
            ) as db,
        ):
            if owner is not None:
                owner.writer = db
            row = _found(db)
            if claim is None:
                its_step = int(row["done"]) >= int(row["total"])
            else:
                its_step = row["claim"] == claim
            if step is not None:
                if claim is None:
                    if row["state"] in (DONE, FAILED):
                        raise _Finished
                    if not its_step or not step.matches(row):
                        raise StoreError("the saved job changed before its report", 409)
                elif not _owns_step(step, row, claim):
                    return self._lost(db, step, row, lost, used)
            if not its_step or row["state"] != RUNNING:
                if writes:
                    _commit_progress(db, writes)
                # A denial can follow whole cases. Count those even if a successor
                # owns the job now. A report-only step took no slice.
                return self._left_to(row, lost=None if claim is None else lost)
            failed = {
                **row,
                "state": FAILED,
                "error": why[:300],
                "finished_at": _now(),
                "lines": "[]",
                "claim": None,
                "claimed_until": None,
            }
            changed = ("state", "error", "finished_at", "lines", "claim", "claimed_until")
            change = Update(
                "store_jobs",
                ("id",),
                changed,
                ((job_id, *(failed[name] for name in changed), row["claim"]),),
                compared=("claim",),
            )
            if step is None:
                _commit_progress(db, [*writes, change])
            else:
                shown = self._shown(failed)
                plan = step.settle(shown, terminal=_sha(shown))
                step.write(db, _job_steps.effects(plan, [change], used))
        # The row as its write left it: what every later read of the job answers.
        return self._shown(failed)

    # -- reads -------------------------------------------------------------------------------

    def _row(self, db: Any, org: str, job_id: str) -> Any:
        found = db.one("SELECT * FROM store_jobs WHERE id = ? AND org = ?", (job_id, org))
        if found is None:
            raise StoreError("no such job in this organization", 404)
        return found

    def _left_to(
        self, row: Mapping[str, Any], now: datetime | None = None, *, lost: int | None = None
    ) -> dict[str, Any]:
        """The job as `row` holds it, as a call answers that leaves the job to whichever call has
        it: with how long that call's claim on the job's slice still runs (`held_s`, seconds),
        where the job has not ended and a claim holds it at `now`. A claim covers its slice
        whole and is never renewed, so that is how long the slice can be held at the most. Said
        by the call, never kept with the job: a claim is given back long before it ends.

        Three answers of `advance` that leave a running job to another call are made here, each
        with what this call did (re-check 7, n1). Its first look found the slice held: it took
        no step (`lost` None). Or it took the slice and lost it to another call: its slice ran
        past its claim and decided `lost` cases it could not keep, their calls paid for and
        counted (`_keep` or a denial in `_fail`), or it decided none (`lost` 0).
        Every other answer that leaves such a job as it was says why in
        words of its own: a slice that had not the time for a case (`short_s`), a refusal."""
        shown = self._shown(row)
        if lost is not None:
            shown["lost"] = lost
        until = row["claimed_until"]
        if until is not None and shown["state"] in (QUEUED, RUNNING):
            held = datetime.fromisoformat(str(until)) - (now or engine_clock.utc_now())
            if held.total_seconds() > 0:
                shown["held_s"] = held.total_seconds()
        return shown

    def _shown(self, row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            **_job_target(row),
            "dataset": _reference(row),
            "dataset_sha256": row["dataset_sha256"],
            "config": _job_evidence.config(row),
            "state": row["state"],
            "done": int(row["done"]),
            "total": int(row["total"]),
            "report_id": row["report_id"],
            "error": row["error"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
        }

    def job(self, org: str, job_id: str) -> dict[str, Any]:
        """One of `org`'s jobs: its state and progress as counts; never a case."""
        org = _dataset_org(org)
        with self.store._db.session(exclusive=False) as db:
            return self._shown(self._row(db, org, job_id))

    def jobs(self, org: str) -> list[dict[str, Any]]:
        org = _dataset_org(org)
        with self.store._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT * FROM store_jobs WHERE org = ? ORDER BY created_at DESC, id", (org,)
            )
        return [self._shown(row) for row in rows]


def _owns_step(step: _job_steps.Step, row: Mapping[str, Any], claim: str) -> bool:
    return (
        row["state"] == RUNNING
        and row["claim"] == claim
        and row["claimed_until"] is not None
        and datetime.fromisoformat(row["claimed_until"]) > engine_clock.utc_now()
        and row["done"] == int(step.binding.start)
        and step.matches(row)
    )


def _job_target(row: Mapping[str, Any]) -> dict[str, Any]:
    """The target cannot substitute projection fields such as the job's own id."""
    with _dataset_evidence():
        target = _improvement.evidence_object(row["target"])
        if set(target) not in ({"digest"}, {"agent", "digest"}):
            raise StoreError("the job's target is ambiguous", 409)
        return target


def _reference(row: Mapping[str, Any]) -> dict[str, Any]:
    with _dataset_evidence():
        ref = _improvement.evidence_object(row["dataset"])
        if any(not isinstance(ref[key], str) for key in ("name", "id") if key in ref):
            raise StoreError("the job's dataset reference is invalid", 409)
        return ref


def _reviewed_source(db: Session, org: str, row: Mapping[str, Any]) -> bool:
    """Read just the kind of this job's source, while the unchained claim holds its row."""
    ref = _reference(row)
    if "name" in ref or "id" not in ref:
        return False
    source = db.one("SELECT kind FROM store_datasets WHERE id = ? AND org = ?", (ref["id"], org))
    return source is not None and source["kind"] == "improvement"


def _input_reader(reader: str | None) -> str:
    """Never attribute a run to its creator or let a caller replace a scoped requester."""
    requester = tenancy.requester()
    actor = requester if reader is None else reader
    if (
        not isinstance(actor, str)
        or not actor.strip()
        or len(actor) > 200
        or not actor.isprintable()
        or (requester is not None and actor != requester)
    ):
        raise StoreError("running a job on reviewed inputs requires a named input reader", 403)
    return actor


def _commit_progress(db: Session, writes: list[Write] | Writes) -> None:
    """A confirmed commit is final even if the caller's deadline just elapsed.
    Retrying the usage rows after that point would charge the calls twice."""
    try:
        db.commit_with(writes, "")
    except StoreBusy:
        if not db.committed:
            raise


def _save_cases(
    job: str, done: int, progress: tuple[str, str, str], pause: str | None, claim: str
) -> Update:
    return Update(
        "store_jobs",
        ("id",),
        ("done", "lines", "latencies", "header", "claim", "claimed_until"),
        ((job, done, *progress, pause, None, claim),),
        compared=("claim",),
    )


def _locked(org: str, job_id: str) -> Read:
    """A job's row, read in its session's opening and locked there (ADR-0038, point 5). Under
    the chain's lock (`create`, an improvement slice's `_keep`, the report's `_finish`)
    `FOR UPDATE NOWAIT`, so a row another
    transaction holds ends the session at once (`StoreBusy("row")`) and never makes it wait
    while it holds the chain's lock; in the unchained transactions of a slice (`advance`,
    ordinary `_keep`, `_release`, `_fail`, release N+1) waited for, the lock's bound at most.
    Its writes are then the session's last step, sent with its `COMMIT`, each but the report's
    conditioned on the claim it read (a claim's predicate)."""
    return Read("SELECT * FROM store_jobs WHERE id = ? AND org = ?", (job_id, org), lock=True)


def _found(db: Session) -> Any:
    """The job's row its session's opening read (`_locked`): `StoreError` (404) without one."""
    (rows,) = db.found
    if not rows:
        raise StoreError("no such job in this organization", 404)
    return rows[0]


def _reason(error: MendariError) -> str:
    """Why a job ended, as its row keeps it and everyone who may read the job is shown it: the
    words of a store's refusal, or of an agent's (what is wrong in its files). Of anything else
    only its type, and a provider's fixed code: its words were written for another reader, and
    may quote what a library or a service said."""
    if isinstance(error, StoreError):
        return error.said
    if isinstance(error, AgentValidationError):
        return str(AgentValidationError(error.agent, error.problems))
    code = f": {error.code}" if isinstance(error, ProviderError) else ""
    return f"the job could not go on ({type(error).__name__}{code})"


def _refusal(facts: _job_steps.End, row: Mapping[str, Any], done: int) -> Unavailable:
    return facts.refusal(
        done,
        row["total"],
        command="agent" in _job_target(row),
        patience=REQUEST_PATIENCE_S,
        duration=SLICE_REQUEST_S,
    )


def _pause_end(row: Mapping[str, Any], paused: JobPaused) -> _job_steps.End:
    """A paid marker's typed facts must regenerate the exact original refusal."""
    with _dataset_evidence():
        data = _improvement.evidence_object(row["claim"][len(_PAUSED) :])
        if "facts" not in data:
            return _job_steps.End("legacy", paid=True)
        facts = _job_steps.End.read(data["facts"])
        refusal = _refusal(facts, row, row["done"])
        if (
            not facts.paid
            or not getattr(refusal, "paid_again", False)
            or (refusal.status, type(refusal).__name__, str(refusal))
            != (paused.status, paused.error, str(paused))
        ):
            raise StoreError("the job's pause cannot be verified", 409)
        return facts


def _pause(refused: Unavailable, facts: _job_steps.End | None) -> str:
    """The pause marker kept in `store_jobs.claim` (with `claimed_until` NULL) when a slice
    dropped a case with paid calls or could not save paid cases: the refusal's HTTP status,
    error code, and words."""
    return _PAUSED + _canonical(
        {
            "status": refused.status,
            "error": type(refused).__name__,
            "detail": str(refused),
            "id": uuid.uuid4().hex,
            **({"facts": facts.fields()} if facts else {}),
        }
    )


def _paused(claim: Any) -> JobPaused | None:
    """The refusal stored in a paused job's `claim`, or None where `claim` is not a pause
    marker."""
    if not isinstance(claim, str) or not claim.startswith(_PAUSED):
        return None
    with _dataset_evidence():
        data = _improvement.evidence_object(claim[len(_PAUSED) :])
        if (
            type(data["status"]) is not int
            or data["status"] not in (429, 503)
            or data["error"] not in ("EvaluationCut", "EvaluationUnrecorded", "JobCaseUnfinished")
            or not isinstance(data["detail"], str)
        ):
            raise StoreError("the job's pause cannot be verified", 409)
        return JobPaused(data["detail"], status=data["status"], error=data["error"])


def _drained() -> bool:
    """Whether the process was told to stop and its drain has ended: a case decided after that
    may have had a call cut at the drain's end, which no failure tells from the agent's own time
    (`providers.base.Run.cut_short`), so it is not decided whole."""
    stops = deadline.stops_at()
    return stops is not None and engine_clock.monotonic() >= stops


def _keeps(done: int, total: int) -> str:
    """What a job keeps when one of its slices is not kept, as that slice's refusal says it: a
    refusal's words belong to the road, and a job is advanced again from what it decided, where
    an evaluation by any other road starts over (re-check 5, n4)."""
    return (
        f"The job keeps the {done} of {total} cases it has decided: advanced again, it goes on "
        "from them."
    )


def _busy_step(busy: StoreBusy, done: int, total: int, *, cannot: str | None = None) -> StoreBusy:
    """A busy store met by a call that has the job's step, as the job says it: what it keeps
    (`done` of `total` cases) and what advancing it again does. The step is a slice it claimed
    and could not run (the store refused what the slice reads), or, with every case kept, the
    report (`JobStore._report`). The same wait, the same `503` to send again (a job's step is
    repeated harmlessly), and none of any request's words ("Nothing was changed"), which are
    false of the call that kept the job's last cases before it came to the report (re-check 6,
    n4). `cannot`: why the job cannot go on, or be reported (its agent or its dataset is gone
    or changed), where what the store refused was the write that ends it. Each sentence says
    what this call did and what the next one finds, so it holds whatever another call does
    meanwhile: the report's step holds no claim, and two calls may be at it together."""
    kept = f"The job keeps the {done} of {total} cases it has decided"
    reported = done >= total
    if cannot is not None:
        said = (
            f"{kept} and cannot {'be reported' if reported else 'go on'} ({cannot}), and the "
            "database was too busy to end it. Advanced again, it is ended, with that reason."
        )
    elif reported:
        said = (
            f"{kept}, and this call did not write its report: the database was busy. Advanced "
            "again, it writes its report, or answers the one another call wrote meanwhile."
        )
    else:
        said = f"The database was busy, so this slice of the job did not run. {_keeps(done, total)}"
    return StoreBusy(busy.wait, message=said)


def _named(target: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """(digest, agent) as `_target` takes them, from how a job names what it runs."""
    if "agent" in target:
        return None, str(target["agent"])
    return str(target["digest"]), None


def _engine() -> str:
    from mendari import __version__

    return __version__


def _checked_progress(
    row: Mapping[str, Any], data: Dataset, target: Agent, order: Sequence[str]
) -> tuple[ledgers.Ledger | None, list[int]]:
    """Before any further dispatch or report, validate the saved prefix as a ledger."""
    with _dataset_evidence():
        latencies = _job_evidence.latencies(row)
        lines = _job_evidence.lines(row, order)
        if not lines:
            return None, latencies
        first = _improvement.evidence_object(row["header"])
        n = len(data.records)
        joined = _joined(first, lines, n, None if len(lines) == n else len(lines), order)
        ledgers.Ledger.loads(joined.dumps())
        _job_evidence.check_ledger(row, data, target, first, joined)
        return joined, latencies


def _saved_report(
    row: Mapping[str, Any], saved: Mapping[str, Any]
) -> tuple[dict[str, Any], ledgers.Ledger]:
    """Check the original report and ledger before using either side's figures.

    The result digest omits the run, so check the run's links to its job and report
    separately. Do not recompute an older writer's figures with today's algorithms.
    """
    report = _improvement.evidence_object(saved["report"])
    if not isinstance(saved["ledger"], str):
        raise StoreError("the job's ledger is unreadable", 409)
    raw = saved["ledger"].encode("ascii")
    ledger = ledgers.Ledger.loads(raw)
    if (
        report["run"]["job"] != row["id"]
        or report["run"]["id"] != row["report_id"]
        or report["run"]["created_at"] != saved["created_at"]
        or report["agent"]["id"] != saved["agent_id"]
        or report["dataset"]["name"] != saved["dataset"]
        or report["agent"] != ledger.header["agent"]
        or _canonical(report["dataset"]) != _canonical(ledger.header["dataset"])
        or ledger.dumps() != raw
        or report["ledger"]["id"] != ledger.id
        or type(report["ledger"]["cases"]) is not int
        or report["ledger"]["cases"] != len(ledger.cases)
        or report["result_sha256"] != result_sha256(result_of(report))
    ):
        raise StoreError("the job's report has changed", 409)
    return report, ledger


def compare_jobs(jobs: JobStore, org: str, draft: str, current: str) -> dict[str, Any]:
    """Draft against current: `paired.compare` of two of `org`'s finished jobs on the same
    dataset (by its SHA-256), each side's figures as k of n with exact intervals
    (`figures.report`), and the cases that changed by the dataset's own ids. A figure on too few
    cases reads "insufficient evidence" (the method's floor)."""
    org = _dataset_org(org)
    reports = {}
    with jobs.store._db.snapshot() as db, _dataset_evidence():
        a, b = jobs._row(db, org, draft), jobs._row(db, org, current)
        for name, job in (("draft", a), ("current", b)):
            if job["state"] != DONE:
                raise StoreError(f"the {name} job has not finished ({job['state']})", 409)
        if a["dataset_sha256"] != b["dataset_sha256"]:
            raise StoreError(
                "the two jobs ran on different datasets: compare runs on the same cases", 422
            )
        for side, job in (("draft", a), ("current", b)):
            row = db.one(
                "SELECT created_at, agent_id, dataset, report, ledger FROM eval_reports "
                "WHERE id = ? AND org = ?",
                (job["report_id"], org),
            )
            if row is None or row["ledger"] is None:
                raise StoreError(f"the {side} job's report is not kept", 409)
            reports[side] = _saved_report(job, row)
    validated = {}
    for side, job in (("draft", a), ("current", b)):
        with _dataset_evidence():
            target = jobs._agent(org, job)
            report, ledger = reports[side]
            data, source = jobs._job_dataset(org, job, target, report=report)
            _job_evidence.check_report(job, data, target, report, ledger)
            validated[side] = data, source
    data = validated["draft"][0]
    compared = paired.compare(
        reports["draft"][1],
        reports["current"][1],
        dataset_sha256=a["dataset_sha256"],
        lineage=True,
    )
    ids = {
        ledgers.case_hash(data.case_key, record["id"]): str(record["id"]) for record in data.records
    }
    compared["changed"] = [
        {"case": ids.get(item["case"], item["case"]), "changes": item["changes"]}
        for item in compared["changed"]
    ]
    for _, source in validated.values():
        if source is not None:
            jobs.agents.refresh_dataset(org, source.dataset_id, source)
    return {
        **compared,
        "draft_job": a["id"],
        "current_job": b["id"],
        "figures_draft": figures.report(result_of(reports["draft"][0])),
        "figures_current": figures.report(result_of(reports["current"][0])),
    }
