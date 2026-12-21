# SPDX-License-Identifier: Apache-2.0
"""Run a Decision over a labelled dataset and produce a standard evaluation report.

Dataset format (JSON Lines), one case per line:

    {"id": "...", "input": {...agent input...},
     "labels": {"<question>": "<label>", ...},        # ground truth, any subset of questions
     "attributes": {"language": "es", "site": "..."}} # optional, for subgroup analysis

Two attributes mean something to Mendari itself: `exported_by`, which `mendari feedback export`
writes on every record, and `built_by`, which `mendari bulk dataset` does (`core/site_cases.py`).
Each says the case is a site's own, and an agent that holds one is not published.

Reports never contain case inputs or ids: a case is named by its ledger hash
(mendari.evals.ledger), so a report on local data can be shared without sharing the data. A
report's result is computed from its ledger (mendari.evals.result); `evaluation` keeps both.
Its `run` block also holds the run's operating point (mendari.evals.operating_point): what the
automation threshold lets through, and the threshold the cases support when the run is given
targets. That is worked out from what each decision kept in memory, so it is not in the result.
So are its calibration and second-signal blocks (mendari.evals.confidence), when the run
decided with a model variant or a second signal.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from asyncio import CancelledError
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mendari import __version__
from mendari.core import clock
from mendari.core.agent import Agent, not_json
from mendari.core.db import WriteAttempt, retried, within
from mendari.core.decision import RECORD_FIRST_S, Decision, DecisionResult
from mendari.core.idempotency import Claim
from mendari.core.nesting import TOO_DEEP, too_deep
from mendari.core.spec import AgentManifest
from mendari.errors import (
    AccountRefused,
    Cut,
    DatasetError,
    FigureWork,
    MendariError,
    PartlyDone,
    StoreBusy,
    Unavailable,
    cut_refusal,
)
from mendari.evals import confidence, metrics, operating_point
from mendari.evals import ledger as ledgers
from mendari.evals.ledger import Ledger
from mendari.evals.operating_point import Targets
from mendari.evals.result import result_from_ledger, result_sha256
from mendari.parallel import parallel_map
from mendari.providers import deadline, upstream
from mendari.providers.base import Meter, Metered, Run, measuring
from mendari.providers.deadline import due, within_stop
from mendari.providers.pace import TOLD_WAIT_S

if TYPE_CHECKING:
    from mendari.core.audit import AuditStore


# How long a request's run waits for its model account in all (`providers/pace.py`): two of the
# longest waits a limit counted by the minute can name. A request has a caller holding it open,
# and a platform that may end it with nothing saved and what was billed unwritten (Vercel's
# `maxDuration`, 300 s): past this the run is cut, its usage written, and the refusal says what
# the account answered. Not the decision's deadline: a deployment may set that to 270 s.
REQUEST_PATIENCE_S = 2 * TOLD_WAIT_S


@dataclass(frozen=True)
class Dataset:
    name: str
    path: Path
    records: list[dict[str, Any]]
    sha256: str  # of the whole file, even when only the first `limit` cases are used
    limit: int | None = None
    # What its cases' ledger hashes are keyed with: from the file's bytes (mendari.evals.ledger).
    case_key: bytes = field(default=b"", repr=False, compare=False)

    def head(self, limit: int) -> Dataset:
        """The first `limit` cases (e.g. to fit a metered provider's time or cost budget)."""
        if limit >= len(self.records):
            return self
        return replace(self, records=self.records[:limit], limit=limit)


def load_dataset(
    path: str | Path, name: str | None = None, *, raw: bytes | None = None, label: str | None = None
) -> Dataset:
    """A JSONL dataset: the file at `path`, or `raw` (an agent's dataset, as its digest covers
    it). A line that is not UTF-8 or not JSON (an integer over Python's 4,300 digits, nested too
    deep), or holds what a JSON report cannot (a lone surrogate, NaN), or a case whose input
    nests deeper than a decision takes (`core/nesting.py`), is a `DatasetError` naming the file
    (`label`, or `path`) and the line, never the line's text."""
    path = Path(path)
    where = label or str(path)
    if raw is None:
        raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        number = raw.count(b"\n", 0, error.start) + 1
        raise DatasetError(f"{where}:{number}: not UTF-8 text") from None
    records = []
    # Lines end at "\n" only: str.splitlines would also break one at U+2028, U+2029 or U+0085,
    # which a writer with ensure_ascii=False leaves raw inside a JSON string.
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as error:
            raise DatasetError(f"{where}:{number}: invalid JSON ({error.msg})") from None
        except (ValueError, RecursionError) as error:  # over 4,300 digits, nested too deep
            raise DatasetError(f"{where}:{number}: invalid JSON ({type(error).__name__})") from None
        if not isinstance(record, dict) or not isinstance(record.get("input"), dict):
            raise DatasetError(f"{where}:{number}: each case needs an 'input' object")
        if too_deep(record["input"]):  # as a decision refuses it: here, by the case's line
            raise DatasetError(f"{where}:{number}: its input {TOO_DEEP}")
        what = not_json(record)
        if what is not None:
            raise DatasetError(f"{where}:{number}: not JSON, it holds {what}")
        record.setdefault("id", f"{path.stem}-{number}")
        records.append(record)
    if not records:
        raise DatasetError(f"{where}: dataset is empty")
    return Dataset(
        name=name or path.stem,
        path=path,
        records=records,
        sha256=hashlib.sha256(raw).hexdigest(),
        case_key=ledgers.case_key(raw),
    )


def record_problems(manifest: AgentManifest, dataset: Dataset) -> list[str]:
    """What in a dataset's records the agent cannot evaluate, one line per record named by its id
    (never its text): a repeated id (its ledger hash would be too), `labels` that are not a
    mapping of the agent's questions to their labels, or `attributes` that are not a mapping.
    Other keys are kept as they are (`mendari feedback export` adds what the system decided and
    the ratings behind its labels)."""
    problems = []
    seen: set[str] = set()
    for record in dataset.records:
        where = f"{dataset.name} case {record['id']}"
        key = ledgers.canonical(record["id"])  # what its ledger hash is made from
        if key in seen:
            problems.append(f"{where}: another case has the same id")
            continue
        seen.add(key)
        labels = record.get("labels", {})
        if not isinstance(labels, dict):
            problems.append(f"{where}: `labels` must be a mapping of question to label")
        elif not isinstance(record.get("attributes", {}), dict):
            problems.append(f"{where}: `attributes` must be a mapping")
        else:
            for question, label in labels.items():
                # Only what the agent defines is named: a site's label can hold case text.
                if question not in manifest.questions:
                    problems.append(
                        f"{where}: labels name a question the agent does not have (its "
                        f"questions: {', '.join(manifest.questions)})"
                    )
                    break
                if label not in manifest.labels(question):
                    problems.append(
                        f"{where}: labels.{question} is not one of its labels "
                        f"({', '.join(manifest.labels(question))})"
                    )
                    break
    return problems


def declared_dataset(agent: Agent, name: str) -> Dataset:
    """A dataset the agent declares in `evaluation.datasets`, read from its own files: all a
    server, an agent store or a registry ever reads. A name it does not declare is refused,
    never read as a path."""
    named = agent.manifest.evaluation.datasets.get(name)
    if named is None:
        known = ", ".join(agent.manifest.evaluation.datasets) or "none"
        raise MendariError(f"dataset {name!r} is not one the agent declares ({known})")
    return load_dataset(agent.path(named), name=name, raw=agent.read_bytes(named), label=named)


def resolve_dataset(agent: Agent, ref: str) -> Dataset:
    """A dataset the agent declares (`declared_dataset`), or, on the command line, a path to a
    JSONL file."""
    if ref in agent.manifest.evaluation.datasets:
        return declared_dataset(agent, ref)
    if Path(ref).is_file():
        return load_dataset(ref)
    known = ", ".join(agent.manifest.evaluation.datasets) or "none"
    raise MendariError(f"dataset {ref!r} is neither a file nor an agent dataset ({known})")


def evaluate(
    decision: Decision, dataset: Dataset, *, workers: int = 1, targets: Targets | None = None
) -> dict[str, Any]:
    """Run every case. `workers > 1` overlaps network-bound providers; order is preserved. A
    dataset whose records the agent cannot evaluate (`record_problems`) is refused first.
    `targets` are what a recommended automation threshold must keep to (`operating_point`)."""
    return evaluation(decision, dataset, workers=workers, targets=targets).report


@dataclass(frozen=True)
class Evaluation:
    """A run's report, the ledger its result is computed from, and its remote calls by
    provider type (for the usage ledger, `AuditStore.save_report`)."""

    report: dict[str, Any]
    ledger: Ledger
    usage: dict[str, Metered] = field(default_factory=dict)


@dataclass
class ReservedRun:
    """One HTTP attempt, including sends of cases that never return a result."""

    claim: Claim
    until: float
    measured: Meter = field(default_factory=Meter)
    run: Run | None = None


@contextmanager
def evaluation_attempt(
    store: AuditStore, claim: Claim | None, *, road: str
) -> Iterator[ReservedRun | None]:
    """One fallback for the entire attempt, including exceptions in workers and reducers.

    Once the report transaction might have committed, it owns the usage, even
    if only the unconditional usage write succeeded. A new claimant has its own
    meter. Never infer which claimant paid from the shared report id.
    """
    if claim is None:
        yield None
        return
    assert claim.evaluation_deadline is not None
    attempt = ReservedRun(claim, claim.evaluation_deadline)
    try:
        yield attempt
    except (Exception, CancelledError) as error:
        if claim.committed or claim.fenced or claim.unconfirmed:
            raise
        usage = attempt.measured.totals()
        unkept = counted(store, usage)
        if isinstance(error, (StoreBusy, Cut)):
            # A call declined by the account is a measured send, but the
            # declined send itself is not a reason to warn of a second charge.
            paid = attempt.run is not None and attempt.run.paid_calls(usage) > 0
            waited = isinstance(error, AccountRefused) and error.turned is not None
            warning = "Asking again starts the evaluation over. Model calls may be paid for again."
            raise cut_refusal(
                error,
                calls_unkept=unkept,
                road=road,
                kept=warning if paid and not waited else None,
                paid_again=paid,
            ) from None
        raise


def evaluation(
    decision: Decision,
    dataset: Dataset,
    *,
    workers: int = 1,
    targets: Targets | None = None,
    store: AuditStore | None = None,
    patience_s: float | None = None,
    road: str | None = None,
    reserved: ReservedRun | None = None,
) -> Evaluation:
    """Run every case (as `evaluate`), keeping the ledger to store beside the report. A run the
    deployment cut short (`providers.base.Run`: one of its remote calls not made, or cut,
    because its store was busy, every connection to the services it calls was in use, the
    process was told to stop, or a daily count it keeps ran out) makes no call from then on, and
    no report is made of it: its figures would count each
    call not made as an answer that failed, an automated miss read as one that went to a person
    (ADR-0029, point 4). What its calls used is written to `store`'s usage ledger then, and
    `EvaluationUnrecorded` (a busy store) or `EvaluationCut` is raised.

    Nobody waits on one of its cases, so the run waits (`Run.waits`): its decisions' deadlines
    count the agent's side only, and it waits its model account's rate limit out, in turn
    (`providers/pace.py`), for `patience_s` in all at most (None: as long as a limit counted by
    the minute takes; a request passes `REQUEST_PATIENCE_S`). `road` is what the road that asked
    says of a run its account's rate limit cut (`EvaluationCut`; that asking again starts it
    over, unless it has more to say): how many cases it asked at once, and what asking again
    does there. An error or
    Ctrl-C ends the waits of the cases under way at once."""
    problems = record_problems(decision.agent.manifest, dataset)
    if problems:
        more = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
        raise MendariError(f"{problems[0]}{more}")
    operating_point.check(decision.agent.manifest, targets)  # before a provider is asked
    inputs = [record["input"] for record in dataset.records]
    with measuring(waits=True, patience_s=patience_s) as run:
        if reserved is None:
            results = parallel_map(decision.decide, inputs, workers, cancelled=run.abandon)
        else:
            run_id = reserved.claim.ids[0]
            reserved.run = run
            run.measured = reserved.measured
            run.current = reserved.claim.evaluation_current

            def one(case: tuple[int, dict[str, Any]]) -> DecisionResult:
                # A private draw counter per case, independent of scheduling.
                if cause := run.cut_short():
                    raise cause
                index, data = case
                with upstream.scoped(upstream.case_scope(run_id, index)):
                    return decision.decide(data)

            with (
                deadline.work_deadline(reserved.until),
                within(partial(within_stop, reserved.until), own=True),
            ):
                results = parallel_map(one, enumerate(inputs), workers, cancelled=run.abandon)
                if cause := run.cut_short():
                    raise cause
    if reserved is None:
        not_cut_short(run, store, usage_of(results), work="evaluation", road=road)
    return build_evaluation(
        decision,
        dataset,
        results,
        targets=targets,
        run_id=None if reserved is None else reserved.claim.ids[0],
    )


def usage_of(results: Sequence[DecisionResult]) -> dict[str, Metered]:
    """What the remote calls of `results` used, by provider type (for the usage ledger)."""
    usage: dict[str, Metered] = {}
    for res in results:
        for provider_type, metered in res.usage.items():
            usage.setdefault(provider_type, Metered()).add(metered)
    return dict(sorted(usage.items()))


def keep(
    store: AuditStore,
    run: Evaluation,
    *,
    deadline_s: float | None,
    reserved: ReservedRun | None = None,
) -> None:
    """Save an evaluation that was run, with its ledger and its usage (`save_report`), as a
    decision's record is kept (ADR-0029): its remote calls are paid for, so a save that meets a
    busy store is tried again, after a wait drawn at random, until `deadline_s` from now (the
    process's stop, when that comes first, read again before each try), every wait of a try
    ending by then too. Still refused: what its calls used is written to the usage ledger, and
    `EvaluationUnrecorded` is raised (the route answers `503`). Its first try, and that write,
    have `RECORD_FIRST_S` at least."""
    ends = due(deadline_s)
    instant = None if ends is None else partial(within_stop, ends)
    ledger = run.ledger.dumps()

    def save() -> None:
        try:
            store.save_report(run.report, ledger=ledger, usage=run.usage)
        except StoreBusy:
            if reserved is not None:
                if reserved.claim.committed:
                    return
                if reserved.claim.unconfirmed or reserved.claim.fenced:
                    raise PartlyDone("connection") from None
            raise

    try:
        retried(save, until=instant, first_s=RECORD_FIRST_S)
    except StoreBusy as busy:
        if reserved is not None:
            raise  # evaluation_attempt owns the fallback
        raise unrecorded(store, run.usage, busy, instant) from None


def counted(
    store: AuditStore | None,
    usage: Mapping[str, Metered],
    until: Callable[[], float] | None = None,
    *,
    attempt: WriteAttempt | None = None,
) -> int:
    """Write what the remote calls of a run that is not kept used (`usage`) to `store`'s usage
    ledger (None: none to write to), for the organization it runs for, its waits ending by
    `until` and `RECORD_FIRST_S` from now at the soonest: the calls were made and are paid for,
    whatever becomes of the run. How many calls the ledger could not keep either (0: all kept)."""
    unkept = sum(metered.calls for metered in usage.values())
    least = clock.monotonic() + RECORD_FIRST_S
    if store is not None:
        try:
            with within(least if until is None else max(until(), least)):
                if attempt is None:
                    store.add_usage("evaluation", usage)
                else:
                    store.add_usage("evaluation", usage, _attempt=attempt)
            unkept = 0
        except Unavailable:
            pass
    return unkept


def unrecorded(
    store: AuditStore | None,
    usage: Mapping[str, Metered],
    refused: Unavailable,
    until: Callable[[], float] | None = None,
    *,
    road: str | None = None,
    work: FigureWork = "evaluation",
    kept: str | None = None,
) -> Unavailable:
    """The refusal of an evaluation that was run and is not kept (ADR-0029), once what its
    remote calls used is written to the usage ledger (`counted`): `errors.cut_refusal`, whose
    `calls_unkept` counts the calls the ledger could not keep either. `road` is said of a run
    that waited for its model account and gave a wait up, by the road that asked for it (None:
    that asking again starts it over, `errors.starts_over`); `work` names any other figure of
    an agent's that is a run too (`not_cut_short`), or a job's slice, which says what the job
    keeps all the same (`kept`)."""
    unkept = counted(store, usage, until)
    return cut_refusal(refused, calls_unkept=unkept, road=road, work=work, kept=kept)


def not_cut_short(
    run: Run,
    store: AuditStore | None,
    usage: Mapping[str, Metered],
    *,
    work: FigureWork,
    road: str | None = None,
    more_calls: int = 0,
) -> None:
    """Once the decisions of a run are made: nothing where its figures are the agent's; the
    refusal (`errors.cut_refusal`) where the deployment cut it short (`Run.cut_short`), what its
    calls used written to `store`'s usage ledger first (`counted`), so that nothing is made of
    them. Every figure computed from an agent's answers ends here or in `evaluation`
    (`tests/test_figures_are_runs.py`): no figure about an agent may read safer, or other than
    the agent is, because the deployment stopped a call. `more_calls`: calls it made that no
    decision's usage holds (a probe's writer's), which nothing counted."""
    cut = run.cut_short()
    if cut is not None:
        unkept = counted(store, usage) + more_calls
        raise cut_refusal(cut, calls_unkept=unkept, road=road, work=work)


def build_evaluation(
    decision: Decision,
    dataset: Dataset,
    results: list[DecisionResult],
    *,
    targets: Targets | None = None,
    run_id: str | None = None,
) -> Evaluation:
    ledger = ledgers.build(decision, dataset, results)
    found = result_from_ledger(ledger)
    run = {
        "id": run_id if run_id is not None else str(uuid.uuid4()),
        "created_at": clock.utc_iso("seconds"),
        "latency_ms": metrics.percentiles([res.latency_ms for res in results]),
        "engine": __version__,
        # Advice on the automation threshold, from what each decision kept in memory: in the
        # run, never in the result, which is computed from the ledger alone.
        "operating_point": operating_point.build(decision.agent.manifest, ledger, results, targets),
    }
    if decision.governance is not None:  # who approved it: local, never in the result
        run["governance_override"] = decision.governance.to_dict()
    # Whether the confidence the policy cuts on is calibrated, and what a second signal did
    # (`evals/confidence.py`): in the run for the same reason, and only when there is one.
    calibration = confidence.calibration(decision, dataset, results)
    if calibration["variants"]:
        run["calibration"] = calibration
    primary = decision.agent.manifest.policy.primary
    truths = [(record.get("labels") or {}).get(primary) for record in dataset.records]
    second_signal = confidence.second_signal(decision, ledger.cases, results, truths)
    if second_signal["signals"]:
        run["second_signal"] = second_signal
    report = {**found, "run": run, "result_sha256": result_sha256(found)}
    return Evaluation(report, ledger, usage_of(results))
