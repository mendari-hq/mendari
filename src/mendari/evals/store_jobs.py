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
  claim that outlived its function expires and the next call repeats it.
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
  a platform may end), the claim renewed for the wait first (`_hold`: it ends that much later,
  so no wait is spent from the claim, a slice outlives its claim no sooner for having waited,
  and no other call takes the slice meanwhile). Where even that does not fit, the case is
  dropped with what it paid counted, the cases before it kept, and the answer is
  `JobCaseUnfinished`, which nothing advances the job from by itself: decided again, the case's
  calls are paid for again.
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
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Literal

from mendari.core import clock, tenancy
from mendari.core.agent import Agent
from mendari.core.agent_store import WITHDRAWN, AgentStore, StoreError
from mendari.core.audit import AuditStore, Counted, _add_usage, _canonical, _now
from mendari.core.db import FIRST_TRY_S, last_step, read_back, retried, within
from mendari.core.decision import RECORD_FIRST_S, Decision, DecisionResult
from mendari.errors import (
    AccountRefused,
    JobCaseUnfinished,
    JobWaiting,
    MendariError,
    StoreBusy,
    Unavailable,
)
from mendari.evals import figures, paired
from mendari.evals import ledger as ledgers
from mendari.evals.harness import (
    REQUEST_PATIENCE_S,
    Dataset,
    counted,
    record_problems,
    unrecorded,
    usage_of,
)
from mendari.evals.result import result_from_ledger, result_sha256
from mendari.providers.base import Metered, measuring
from mendari.providers.deadline import within_stop

QUEUED, RUNNING, DONE, FAILED = "queued", "running", "done", "failed"
SLICE_SECONDS = 20.0  # well under a function's limit (vercel.json: 300 s)
CLAIM_SECONDS = 120  # a slice not finished by then is repeated by the next call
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


@dataclass(frozen=True)
class _Whole:
    """The cases a slice decided whole, one at least: their ledger lines (models named), the
    ledger's header, each decision's latency, and the cases' own ids."""

    lines: list[dict[str, Any]]
    header: dict[str, Any]
    latencies: list[int]
    cases: list[str]


@dataclass(frozen=True)
class _Slice:
    """What a slice did: the cases it decided whole (`whole`; None: not one, so there is no
    line, no header and nothing to keep, which the type says to every reader), what its remote
    calls used, and the deadline its decisions ran under (how long its cases' save is tried,
    `JobStore._keep`). `limited`: its model account's rate limit ended it at a case that is not
    among its cases, whose calls are in `usage` all the same (`AccountRefused.turned` says
    whether that case had paid for any). `gave_up`: why the slice did not make the wait that
    ended it (`JobCaseUnfinished.why`). `pushed_s`: by how much it renewed its claim (`_hold`)."""

    whole: _Whole | None
    usage: dict[str, Metered]
    deadline_s: float | None
    limited: AccountRefused | None = None
    gave_up: Literal["refusal", "patience", "claim"] = "refusal"
    pushed_s: float = 0.0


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
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.agents = agents
        self.store: AuditStore = agents.store
        self.served = served
        self.decision_for = decision_for
        self.clock = clock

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

    def _dataset(self, org: str, agent: Agent, ref: Mapping[str, str]) -> Dataset:
        """A job's dataset: one the agent declares (`{"name": ...}`) or one of the organization's
        uploaded datasets (`{"id": ...}`), loaded with its case key."""
        from mendari.evals.harness import declared_dataset, load_dataset

        if "name" in ref:
            if ref["name"] not in agent.manifest.evaluation.datasets:
                raise StoreError(f"{agent.id} declares no dataset {ref['name']!r}")
            return declared_dataset(agent, ref["name"])
        raw, name = self.agents.dataset_bytes(org, str(ref.get("id")))
        return load_dataset(f"{name}.jsonl", name=name, raw=raw, label=name)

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
        `REMOTE_LIMIT` cases at most. Chained `store_job.created`."""
        target, named = self._target(org, digest, agent)
        data = self._dataset(org, target, dataset)
        problems = record_problems(target.manifest, data)
        if problems:
            raise StoreError(f"the dataset does not fit the agent: {problems[0]}")
        slots = target.manifest.providers
        for slot, variant in (variants or {}).items():
            if slot not in slots or variant not in slots[slot].variants:
                raise StoreError(f"{target.id} has no variant {variant!r} in slot {slot!r}")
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
        job_id, now = str(uuid.uuid4()), _now()
        config = {"variants": dict(sorted((variants or {}).items()))}
        quota = (limits or {}).get("store_jobs")
        day = clock.today().isoformat()
        with self.store._db.session(exclusive=True) as db:
            used = db.one("SELECT jobs FROM store_usage WHERE org = ? AND day = ?", (org, day))
            if quota is not None and (int(used["jobs"]) if used else 0) >= quota:
                raise StoreError(f"this organization has made its {quota} jobs for today", 429)
            db.all(
                "INSERT INTO store_usage (org, day, uploads, bytes, jobs) VALUES (?, ?, 0, 0, 1) "
                "ON CONFLICT (org, day) DO UPDATE SET jobs = store_usage.jobs + 1",
                (org, day),
            )
            db.all(
                "INSERT INTO store_jobs (id, org, target, dataset, dataset_sha256, dataset_cases, "
                "config, state, done, total, lines, created_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
                (job_id, org, _canonical(named), _canonical(dict(dataset)), data.sha256,
                 len(data.records), _canonical(config), QUEUED, total, "[]", by, now),
            )  # fmt: skip
            payload = {"job": job_id, **named, "dataset_sha256": data.sha256, "by": by}
            chained = self.store._bound(payload, org)
            self.store._append(db, f"store_job:{job_id}", "store_job.created", chained)
        return read_back(lambda: self.job(org, job_id))

    def advance(self, org: str, job_id: str, *, reader: str | None = None) -> dict[str, Any]:
        """Take the job's next step, if no other call holds it. While it has cases to decide,
        that is a slice: claimed in one transaction, as many cases decided as fit
        `SLICE_SECONDS`, their ledger lines kept, and, on the last slice, the report written
        with its ledger (`save_report`, chained `eval.recorded`). Called twice at once, the
        second does nothing; each case is decided once. With a `reader` (a job on the
        improvement dataset, whose cases are decisions' inputs), each case decided is chained as
        their read of that decision's input (`chain_input_reads`).

        A job with every case kept and no report (the call that kept its last cases met a busy
        store at the report, or ended before it) has nothing to decide: its step is the report,
        with no slice claimed or run (`_report`).

        Answers the job as its step left it: as the save of a slice's cases left it, or the
        report's write, never from a read made after, which a busy store could refuse a call
        that had kept something. A slice its model account's rate limit ended at a case's
        first call, with cases kept, adds what it met there (`turned`, a `TurnedAway`: the
        provider's own time among it): the job goes on after that time, and advanced before it,
        its next call is turned away again. A call that took no step because another holds the
        job's slice adds how long that call's claim still runs (`held_s`, `_left_to`): asked
        again at once, it is answered the same."""
        claim, now, claimed = uuid.uuid4().hex, datetime.now(UTC), time.monotonic()
        with self.store._db.session(exclusive=True) as db:
            row = self._row(db, org, job_id)
            if row["state"] not in (QUEUED, RUNNING):
                return self._shown(row)
            until = row["claimed_until"]
            if until is not None and datetime.fromisoformat(str(until)) > now:
                return self._left_to(row, now)  # another call holds this slice
            done, total = int(row["done"]), int(row["total"])
            if done < total:
                db.all(
                    "UPDATE store_jobs SET state = ?, claim = ?, claimed_until = ? WHERE id = ?",
                    (RUNNING, claim, (now + timedelta(seconds=CLAIM_SECONDS)).isoformat(), job_id),
                )
        if done >= total:
            return self._report(org, job_id, total)
        try:
            part = self._slice(org, row, done, total, claim, now + timedelta(seconds=CLAIM_SECONDS))
        except Unavailable as refused:
            # Nothing of the slice was kept: the next call takes it again at once, rather than
            # when its claim expires (when the store can say so now). A busy store met as the
            # slice read what it runs (a refusal of its own has its own words) is the job's to
            # say.
            self._release(org, job_id, claim)
            if type(refused) is StoreBusy:
                raise _busy_step(refused, done, total) from None
            raise
        except (MendariError, StoreError) as error:
            try:
                return self._fail(org, job_id, claim, str(error))
            except Unavailable as refused:
                # Nor of this one, whose job could not be written failed: its claim is given
                # back all the same, and the next call ends the job.
                self._release(org, job_id, claim)
                if type(refused) is StoreBusy:
                    raise _busy_step(refused, done, total, cannot=str(error)) from None
                raise
        self._give_back(part)
        # Its cases are paid for: what is written of them meets a busy store and is tried again
        # while the claim holds (renewed by each wait it was held for), and the deadline its
        # decisions ran under allows (ADR-0029).
        until = claimed + CLAIM_SECONDS + part.pushed_s
        if part.deadline_s is not None:
            until = min(until, time.monotonic() + part.deadline_s)
        instant = partial(within_stop, until)
        whole, unkept = part.whole, 0
        shown: dict[str, Any] | None = None  # the job as this slice's save left it
        if whole is not None:
            try:
                if reader is not None:
                    retried(
                        lambda: self.store.chain_input_reads(org, whole.cases, reader=reader),
                        until=instant,
                        first_s=RECORD_FIRST_S,
                    )
                saved, shown = retried(
                    lambda: self._keep(org, job_id, claim, done, whole, part.usage),
                    until=instant,
                    first_s=RECORD_FIRST_S,
                )
            except StoreBusy as busy:
                self._release(org, job_id, claim)
                said = _keeps(done, total)
                with tenancy.acting_for(org):
                    raise unrecorded(
                        self.store, part.usage, busy, instant, work="slice", kept=said
                    ) from None
            if not saved:  # this slice outlived its claim: the next call has it
                return shown
        else:
            # Its model account's rate limit ended it at its first case: no case to keep. What
            # that case's calls used is counted, and the claim given back.
            with tenancy.acting_for(org):
                unkept = counted(self.store, part.usage, instant)
            self._release(org, job_id, claim)
        kept_now = 0 if whole is None else len(whole.lines)
        kept = done + kept_now
        if part.limited is not None and part.limited.turned is not None:
            turned = part.limited.turned
            if turned.mid_case:  # a case it had paid calls for: nothing goes on by itself
                raise JobCaseUnfinished(
                    turned,
                    done=kept,
                    total=total,
                    kept=kept_now,
                    why=part.gave_up,
                    patience_s=REQUEST_PATIENCE_S,
                    calls_unkept=unkept,
                    command="agent" in json.loads(row["target"]),  # an agent served here
                )
            if shown is None:  # nothing was paid for: after the provider's time, it goes on
                raise JobWaiting(turned, done=kept, total=total)
            # It kept cases: the same time, said beside the job's progress as its save left it.
            return {**shown, "turned": turned}
        if kept >= total:
            return self._report(org, job_id, total)
        assert shown is not None  # a slice with no case to keep is one its account's limit ended
        return shown

    def _give_back(self, part: _Slice) -> None:
        """Give back the count of the call a slice's model account turned away and the slice
        did not wait for (`_Slice.limited`): counted before it was sent, as every call is, and
        never answered, and the job makes it again in a later slice, counted then (the module's
        docstring). In a transaction of its own, outside the chain's lock, as it was counted
        (`AuditStore.give_back_call`), before the slice's cases are saved: once the slice's
        run has ended that count is no call's, whatever becomes of the slice. Its waits end as
        a first try's do (`FIRST_TRY_S`), so it takes next to nothing of the time the cases'
        save has; a store too busy for it leaves the count spent."""
        turned = None if part.limited is None else part.limited.turned
        counted = None if turned is None else turned.counted
        if not isinstance(counted, Counted):
            return
        with suppress(Unavailable), within(time.monotonic() + FIRST_TRY_S):
            self.store.give_back_call(counted)

    def _keep(
        self,
        org: str,
        job_id: str,
        claim: str,
        done: int,
        whole: _Whole,
        usage: Mapping[str, Metered],
    ) -> tuple[bool, dict[str, Any]]:
        """Keep a slice's cases with the job, and what its remote calls used in the usage
        ledger, in one transaction. Whether they were kept, and the job to answer with: as this
        write left it once kept, read from no later transaction (what it changes of what a job
        shows is its count of cases decided); as it is when the slice outlived its claim
        (`_left_to`: another call's now, if that call holds it still), where its calls are
        counted all the same (they were made)."""
        with self.store._db.session(exclusive=True) as db:
            row = self._row(db, org, job_id)
            _add_usage(db, org, "evaluation", usage)
            if row["claim"] != claim:
                return False, self._left_to(row)
            kept = json.loads(row["lines"]) + whole.lines
            timing = json.loads(row["latencies"] or "[]") + whole.latencies
            db.all(
                "UPDATE store_jobs SET done = ?, lines = ?, latencies = ?, header = ?, "
                "claim = NULL, claimed_until = NULL WHERE id = ?",
                (done + len(whole.lines), _canonical(kept), _canonical(timing),
                 row["header"] or _canonical(whole.header), job_id),
            )  # fmt: skip
        return True, {**self._shown(row), "done": done + len(whole.lines)}

    def _release(self, org: str, job_id: str, claim: str) -> None:
        """Give back the claim of a slice that kept nothing, so that the next call takes it at
        once (another instance's, when a stop cut it: a last step, given 2 s at the least past
        the drain, `db.last_step`); a store too busy for that lets the claim expire instead."""
        with suppress(Unavailable), last_step(), self.store._db.session(exclusive=True) as db:
            db.all(
                "UPDATE store_jobs SET claim = NULL, claimed_until = NULL "
                "WHERE id = ? AND org = ? AND claim = ?",
                (job_id, org, claim),
            )

    def _hold(self, org: str, job_id: str, claim: str, until: datetime) -> bool:
        """Renew a slice's claim to end at `until`: before a wait for its model account part-way
        through a case, by that wait, so the wait is not spent from the claim and no other call
        takes the slice while it waits. False where the claim is no longer this slice's, or the
        store is too busy to say: the wait is then not made."""
        try:
            with self.store._db.session(exclusive=True) as db:
                held = db.all(
                    "UPDATE store_jobs SET claimed_until = ? "
                    "WHERE id = ? AND org = ? AND claim = ? RETURNING id",
                    (until.isoformat(), job_id, org, claim),
                )
        except Unavailable:
            return False
        return bool(held)

    def _slice(
        self,
        org: str,
        row: Mapping[str, Any],
        done: int,
        total: int,
        claim: str,
        claimed_until: datetime,
    ) -> _Slice:
        """Decide the next cases (one at least) within `SLICE_SECONDS`. A slice the deployment
        cut short (`providers.base.Run`: one of its remote calls not made, or cut, because its
        store was busy, every connection to the services it calls was in use, the process was
        told to stop, or a daily count it keeps ran out) decides
        no case after it and keeps none of its cases, since its figures would count that call as
        an answer that failed: what its calls used is written to the usage ledger, and
        `EvaluationUnrecorded` (a busy store) or `EvaluationCut` is raised (ADR-0029, point 4),
        in the job's own words (a slice's: what the job keeps, and that it is advanced again),
        and `advance` gives the claim back.

        Its model account's rate limit is another matter (the module's docstring): the slice
        waits it out where the wait fits (`fits`), and where it does not, the slice ends at the
        case that was turned away, which is not among its cases: every case before it was
        decided whole, one case after another, and is kept (`_Slice.limited`). `claim` ends at
        `claimed_until`, which each wait part-way through a case moves on (`_hold`)."""
        target = self._agent(org, row)
        data = self._dataset(org, target, json.loads(row["dataset"]))
        if data.sha256 != row["dataset_sha256"]:
            raise StoreError("the job's dataset changed since it was created")
        decision = self.decision_for(target, json.loads(row["config"])["variants"])
        started = self.clock()
        results: list[DecisionResult] = []
        held_s = 0.0  # the waits it renewed its claim for, part-way through a case
        gave_up: Literal["refusal", "patience", "claim"] = "refusal"

        def fits(seconds: float, mid_case: bool) -> bool:
            """Whether the slice waits `seconds` for its model account now (`Run.fits`)."""
            nonlocal held_s, gave_up
            if self.clock() + seconds <= started + SLICE_SECONDS:
                return True  # it ends inside the slice's own time
            if not mid_case:
                return False  # nothing of the case is paid for: the slice ends here
            if held_s + seconds > REQUEST_PATIENCE_S:
                gave_up = "patience"  # as long as a request may wait in all (`harness.py`)
                return False
            until = claimed_until + timedelta(seconds=held_s + seconds)
            if not self._hold(org, str(row["id"]), claim, until):
                gave_up = "claim"
                return False
            held_s += seconds
            return True

        with measuring(waits=True, fits=fits) as run:
            for record in data.records[done:total]:
                if run.cut_short() is not None:
                    break
                if results and self.clock() - started > SLICE_SECONDS:
                    break
                results.append(decision.decide(record["input"]))
        usage = usage_of(results)
        cut = run.cut_short()
        limited = cut if isinstance(cut, AccountRefused) and cut.turned is not None else None
        if cut is not None and limited is None:
            with tenancy.acting_for(org):
                raise unrecorded(self.store, usage, cut, work="slice", kept=_keeps(done, total))
        # The case under way when the account's limit ended the slice is its last, and is not
        # kept: one case after another, each before it was decided whole.
        decided = results if limited is None else results[:-1]
        whole = None
        if decided:
            part = replace(data, records=data.records[done : done + len(decided)])
            built = ledgers.build(decision, part, decided)
            ids = [str(record.get("id")) for record in part.records]
            latencies = [int(r.latency_ms) for r in decided]
            whole = _Whole(_lines(built), built.header, latencies, ids)
        return _Slice(whole, usage, decision.deadline_s, limited, gave_up, held_s)

    def _agent(self, org: str, row: Mapping[str, Any]) -> Agent:
        """The agent a job runs, when it is still the one the job was made for: each slice
        decides with it, and the report reads its manifest's question order. One that is gone
        (a draft withdrawn, an agent no longer served here) or changed since is a `StoreError`,
        the job's own reason to fail (`_fail`)."""
        named = json.loads(row["target"])
        target, _ = self._target(org, *_named(named))
        if target.digest != named["digest"]:
            raise StoreError("the agent this job runs is no longer the one it was created for")
        return target

    def _report(self, org: str, job_id: str, total: int) -> dict[str, Any]:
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
                return self._shown(row)
            try:
                order = list(self._agent(org, row).manifest.questions)
            except Unavailable:
                raise
            except MendariError as error:
                cannot = str(error)
                return self._fail(org, job_id, None, cannot)
            return self._finish(org, row, order)
        except StoreBusy as busy:
            raise _busy_step(busy, total, total, cannot=cannot) from None

    def _finish(self, org: str, row: Mapping[str, Any], order: Sequence[str]) -> dict[str, Any]:
        """Write the report of a job whose every case is decided (`row`, as just read), once,
        in one transaction with the job's own state, and answer the job as that write left it
        (`RETURNING`, as `_fail` does: no later read, which a busy store could refuse a call
        whose job is done). `order` is the manifest's question order."""
        from mendari.evals import metrics

        job_id = str(row["id"])
        header, total = json.loads(row["header"]), int(row["total"])
        n = int(row["dataset_cases"])
        joined = _joined(header, json.loads(row["lines"]), n, None if total == n else total, order)
        found = result_from_ledger(joined)
        run = {
            "id": str(uuid.uuid4()),
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "latency_ms": metrics.percentiles(json.loads(row["latencies"] or "[]")),
            "engine": _engine(),
            "job": job_id,
        }
        report = {**found, "run": run, "result_sha256": result_sha256(found)}
        with tenancy.acting_for(org), self.store._db.session(exclusive=True) as db:
            row = self._row(db, org, job_id)
            if row["state"] != RUNNING or row["report_id"] is not None:
                return self._shown(row)
            recorded = self.store.report_record(report, org)
            self.store._insert_report(db, report, run, recorded, org, joined.dumps(), None)
            (done,) = db.all(
                "UPDATE store_jobs SET state = ?, report_id = ?, finished_at = ?, lines = ?, "
                "claim = NULL, claimed_until = NULL WHERE id = ? RETURNING *",
                (DONE, run["id"], _now(), "[]", job_id),
            )
        return self._shown(done)

    def _fail(self, org: str, job_id: str, claim: str | None, why: str) -> dict[str, Any]:
        """Write the job failed, for a reason of its own (`why`: its agent or its dataset changed
        since it was made), unless another call holds its slice now or ended the job meanwhile,
        and answer from that transaction: the row as its write left it (`RETURNING`), which is
        what every later read of the job answers. `claim` is the failing slice's own; None for the
        report's step (`_report`), which holds none and needs none: a job with every case kept
        has no slice to hold, so a claim still on its row is one nobody gave back, never
        another call's work. A last step (`db.last_step`), as a claim given back is: a slice
        that fails as a stop's drain ends still writes it, where it was given a millisecond and
        the claim held the slice for its two minutes."""
        with last_step(), self.store._db.session(exclusive=True) as db:
            row = self._row(db, org, job_id)
            if claim is None:
                its_step = int(row["done"]) >= int(row["total"])
            else:
                its_step = row["claim"] == claim
            if not its_step or row["state"] != RUNNING:
                return self._left_to(row)
            (failed,) = db.all(
                "UPDATE store_jobs SET state = ?, error = ?, finished_at = ?, claim = NULL, "
                "claimed_until = NULL WHERE id = ? RETURNING *",
                (FAILED, why[:300], _now(), job_id),
            )
        return self._shown(failed)

    # -- reads -------------------------------------------------------------------------------

    def _row(self, db: Any, org: str, job_id: str) -> Any:
        found = db.one("SELECT * FROM store_jobs WHERE id = ? AND org = ?", (job_id, org))
        if found is None:
            raise StoreError("no such job in this organization", 404)
        return found

    def _left_to(self, row: Mapping[str, Any], now: datetime | None = None) -> dict[str, Any]:
        """The job as `row` holds it, as a call answers that took no step of its own and leaves
        the job to whichever call has it: with how long that call's claim on the job's slice
        still runs (`held_s`, seconds), where the job has not ended and a claim holds it at
        `now`. Every answer of `advance` that leaves a job with cases to decide as it was is
        made here, so each says why and for how long at the most (re-check 6, R6-1). Said by the
        call, never kept with the job: a claim is given back long before it ends."""
        shown = self._shown(row)
        until = row["claimed_until"]
        if until is not None and shown["state"] in (QUEUED, RUNNING):
            held = datetime.fromisoformat(str(until)) - (now or datetime.now(UTC))
            if held.total_seconds() > 0:
                shown["held_s"] = held.total_seconds()
        return shown

    def _shown(self, row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            **json.loads(row["target"]),
            "dataset": json.loads(row["dataset"]),
            "dataset_sha256": row["dataset_sha256"],
            "config": json.loads(row["config"]),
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
        with self.store._db.session(exclusive=False) as db:
            return self._shown(self._row(db, org, job_id))

    def jobs(self, org: str) -> list[dict[str, Any]]:
        with self.store._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT * FROM store_jobs WHERE org = ? ORDER BY created_at DESC, id", (org,)
            )
        return [self._shown(row) for row in rows]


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


def compare_jobs(jobs: JobStore, org: str, draft: str, current: str) -> dict[str, Any]:
    """Draft against current: `paired.compare` of two of `org`'s finished jobs on the same
    dataset (by its SHA-256), each side's figures as k of n with exact intervals
    (`figures.report`), and the cases that changed by the dataset's own ids. A figure on too few
    cases reads "insufficient evidence" (the method's floor)."""
    a, b = jobs.job(org, draft), jobs.job(org, current)
    for name, job in (("draft", a), ("current", b)):
        if job["state"] != DONE:
            raise StoreError(f"the {name} job has not finished ({job['state']})", 409)
    if a["dataset_sha256"] != b["dataset_sha256"]:
        raise StoreError(
            "the two jobs ran on different datasets: compare runs on the same cases", 422
        )
    reports = {}
    with jobs.store._db.session(exclusive=False) as db:
        for side, job in (("draft", a), ("current", b)):
            row = db.one(
                "SELECT report, ledger FROM eval_reports WHERE id = ? AND org = ?",
                (job["report_id"], org),
            )
            if row is None or row["ledger"] is None:
                raise StoreError(f"the {side} job's report is not kept", 409)
            reports[side] = (
                json.loads(row["report"]),
                ledgers.Ledger.loads(row["ledger"].encode()),
            )
    compared = paired.compare(
        reports["draft"][1],
        reports["current"][1],
        dataset_sha256=a["dataset_sha256"],
        lineage=True,
    )
    target, _ = jobs._target(org, *_named({k: a[k] for k in ("digest", "agent") if k in a}))
    data = jobs._dataset(org, target, a["dataset"])
    ids = {
        ledgers.case_hash(data.case_key, record["id"]): str(record["id"]) for record in data.records
    }
    compared["changed"] = [
        {"case": ids.get(item["case"], item["case"]), "changes": item["changes"]}
        for item in compared["changed"]
    ]
    return {
        **compared,
        "draft_job": a["id"],
        "current_job": b["id"],
        "figures_draft": figures.report(reports["draft"][0]),
        "figures_current": figures.report(reports["current"][0]),
    }
