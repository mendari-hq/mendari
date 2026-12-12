# SPDX-License-Identifier: Apache-2.0
"""The provider contract: answer an agent's questions with a probability distribution per
question."""

from __future__ import annotations

import hashlib
import math
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Any, ClassVar, TypeVar

from pydantic import BaseModel, ConfigDict, ValidationError

from mendari.core.actions import Proposed
from mendari.core.agent import Agent
from mendari.core.spec import Question
from mendari.core.text import plain
from mendari.errors import (
    AccountRefused,
    AgentValidationError,
    EvaluationChanged,
    EvaluationDeadline,
    Exhausted,
    ProviderError,
    Stopping,
    TurnedAway,
    Unavailable,
    cut_refusal,
)
from mendari.parallel import parallel_map
from mendari.providers import deadline
from mendari.providers.deadline import stopping
from mendari.providers.signals import Signals

T = TypeVar("T")


class FileConfig(BaseModel):
    """A `rules` variant: its type and the file of the agent its config is in, and nothing else
    (`Provider.config_problems`)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: str
    config: str


@dataclass(frozen=True)
class ProviderInfo:
    slot: str
    variant: str
    type: str
    model: str | None = None


@dataclass(frozen=True)
class Answer:
    question: str
    label: str
    confidence: float
    probabilities: dict[str, float]
    provider: ProviderInfo
    evidence: tuple[str, ...] = ()
    # Score questions: the expected score (probability-weighted average of the levels).
    value: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data = {
            "label": self.label,
            "confidence": round(self.confidence, 6),
            "probabilities": {k: round(v, 6) for k, v in self.probabilities.items()},
            "provider": asdict(self.provider),
            "evidence": list(self.evidence),
        }
        if self.value is not None:
            data["value"] = round(self.value, 6)
        return data


@dataclass(frozen=True)
class ProviderOutput:
    answers: dict[str, Answer]
    input_tokens: int = 0
    output_tokens: int = 0
    # None means "not known" (e.g. a remote provider without configured pricing), not free.
    cost_usd: float | None = 0.0
    extra: dict[str, Any] = field(default_factory=dict)
    # Questions answered despite a partial failure (e.g. one member of a composite screen was
    # down). The policy treats them like failures: no AUTO when a check ran incomplete.
    failures: dict[str, str] = field(default_factory=dict)
    # Why the answers are canned rather than a live call's (an agent's `mock_file`, read while
    # `MENDARI_AGENT_URL` is unset), or None. A server with sign-in never automates on them.
    canned: str | None = None
    # The actions an agent proposed with its answers (spec §13): asked for, never run. Only an
    # `agent` variant proposes any.
    actions: tuple[Proposed, ...] = ()
    # What the agent wrote with its answers (spec section 15.2), by the output's name: only
    # the outputs the manifest declares for its slot, each within its length. In memory only.
    outputs: dict[str, str] = field(default_factory=dict)
    # What can only lower the decision's automation (`providers/signals.py`): the agent changed
    # since its confidence was calibrated, or a second signal disagreed.
    signals: Signals = field(default_factory=Signals)


# A decision over its organization's daily quota (`CallBudget.admit_decision`): its remote
# calls fail with it before anything is fetched or called, so local providers still answer and
# composites keep their local members; the policy then holds the decision.
OVER_QUOTA: ContextVar[ProviderError | None] = ContextVar("over_quota", default=None)


def refuse_if_over_quota() -> None:
    """Raise the decision's quota error (remote providers call this first)."""
    refused = OVER_QUOTA.get()
    if refused is not None:
        raise refused


@dataclass
class Patience:
    """How long a model account may be closed, in all, to work that waits for it (`total_s`), and
    how long it has been (`used_s`): a request's, which a platform may end
    (`harness.REQUEST_PATIENCE_S`). One for the whole of the work, whichever of its runs waits:
    a request that is several runs (a draft's tests: its behaviour tests, then one run for each
    dataset of accepted proposals) waits that long once, where each run had the whole of it
    (re-check 5, n5)."""

    total_s: float
    used_s: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def take(self, seconds: float) -> bool:
        """Whether `seconds` more of waiting fit what is left; counted when they do."""
        with self._lock:
            if self.used_s + seconds > self.total_s:
                return False
            self.used_s += seconds
            return True


@dataclass
class Run:
    """A run whose figures are an agent's (ADR-0029, point 4): an evaluation, an evaluation job's
    slice, the check of a connection. Its figures count a call not made, or cut, as an answer
    that failed, and a case that does not automate as no automated miss, so a run some of whose
    calls the deployment, rather than the agent, refused or cut would read safer than the agent
    is. Such a run is marked (`cut`) where the deployment stops the call, makes no call from
    then on (`refuse_if_cut`), and is never kept (`cut_short`).

    The line is a rule: a failure Mendari knows for certain arose on its own side marks the
    run; one it cannot tell from the service's own is the agent's. Its own side is its state at
    that moment (its store too busy to say what the call needs, `store_busy`; the process told
    to stop, `refuse_if_cut`; a daily count it keeps run out, `count_ran_out`), what a call goes
    out through (every connection of its pools in use, its host short of what a connection
    needs, its own egress proxy or outbound settings: `not_made`, `providers/http.py`), and
    its own account at a party that is not the agent (an `llm` variant's model provider), and its
    own credentials, told apart before any call (`account_refused`, `unreadable_token`). What a
    call meets beyond it, as a live decision of the same case would, is the agent's: every
    answer of the agent's own service, whatever its status and whoever holds its token (else a
    service could void the runs it does badly in), every other failure of reaching it, its time
    under the bounds it is served with (its own timeout, the decision's deadline), and how it is
    set up here.

    **A run that waits** (`waits`: an evaluation, a job's slice; never the check of a
    connection, which a person waits on). Nobody waits on one of its cases, so what is Mendari's
    own to wait for, it waits for, and none of that time is the service's: the deadline of each
    of its decisions counts the agent's side only (`deadline.agents_side_only`: a slow store
    before a call takes nothing from the call), and a call its own model account turns away at
    the rate limit waits the account's own time out and asks again, in turn
    (`providers/pace.py`), where a live decision waits 2 s once. `patience` is how long such an
    account may be closed to the run in all (None: as long as it takes; a request's run has a
    bound, since a platform may end the request, which it shares with the request's other
    runs: `Patience`), and `fits` a job's slice's own word on one
    wait (the seconds, and whether the case being decided has had a call sent before it:
    `paid_before`). `paces` holds each account's pace in this run, and in no other."""

    cut: Unavailable | None = None
    waits: bool = False
    patience: Patience | None = None
    fits: Callable[[float, bool], bool] | None = None
    paces: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    abandoned: bool = False  # given up from outside (`abandon`): its waits end, no call is made
    # Whether the call the first mark stopped had been counted as sent by its case's meter
    # (`Provider.sending`): a call that was not made, or that the account refused, which the
    # case's meter counts all the same, and which is no call the case paid for (`paid_calls`).
    cut_counted: bool = False
    # A keyed evaluation can lose a whole worker's result to an exception.
    # Capture its sends on the deciding thread, before that result is needed.
    measured: Meter | None = field(default=None, repr=False, compare=False)
    current: Callable[[], bool] | None = field(default=None, repr=False, compare=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def mark(self, cause: Unavailable) -> None:
        """The deployment cut one of the run's calls: the first cause is kept, and whether that
        call had been counted as sent (`cut_counted`), as the call's own context says it
        (`Provider.sending`)."""
        with self._lock:
            if self.cut is None:
                self.cut = cause
                self.cut_counted = _SENDING.get()

    def paid_calls(self, usage: Mapping[str, Metered]) -> int:
        """The calls a case of the run paid for, or may have, where `usage` is what its meter
        counted (`DecisionResult.usage`) and it is the case under way when the run was cut: every
        call it counted as sent but the one the cut stopped, where that one was counted
        (`cut_counted`). A job's slice that drops the case makes those calls again when it is
        advanced again (`evals/store_jobs.py`)."""
        sent = sum(metered.calls for metered in usage.values())
        return max(0, sent - (1 if self.cut is not None and self.cut_counted else 0))

    def abandon(self) -> None:
        """The run was given up from outside its calls: an error, or Ctrl-C, ended it on another
        thread (`parallel_map`'s `cancelled`), and it is raised in the run's place, so nothing of
        the run is kept or read. Its threads still waiting for their model account stop waiting
        and make no call (`refuse_if_cut`), where each sat out the minute it was told. Not a
        mark: nothing here says the deployment cut a call."""
        self.abandoned = True

    def pace(self, account: str, make: Callable[[], T]) -> T:
        """This run's pace on `account`, the setting that holds the deployment's key there
        (`providers/pace.py`): made at the run's first call on it, and no other run's."""
        with self._lock:
            if account not in self.paces:
                self.paces[account] = make()
            found: T = self.paces[account]
            return found

    def cut_short(self) -> Unavailable | None:
        """Why the run is not kept, once it ended: what cut one of its calls, else the stop when
        the process was told to stop before the run ended (a call under way at the signal is
        cut at the drain's end, which no failure tells from the agent's own time), else None:
        its figures are the agent's."""
        if self.cut is None and stopping():
            self.mark(Stopping())
        if self.cut is None and deadline.work_past():
            self.mark(EvaluationDeadline())
        if self.cut is None and self.current is not None and not self.current():
            self.mark(EvaluationChanged())
        return self.cut


# The run the decisions being made belong to (`measuring`), None for a live decision: every
# thread of the run sees it (`parallel_map` copies the context it is set in).
RUN: ContextVar[Run | None] = ContextVar("mendari_run", default=None)
# Whether the call being made was counted as sent by its case's meter (`Provider.sending`), from
# that count until the call returns or fails: what a mark made meanwhile records of it
# (`Run.cut_counted`).
_SENDING: ContextVar[bool] = ContextVar("mendari_call_sending", default=False)
# What each call of a run the deployment cut fails with, from then on.
RUN_CUT = "an earlier call of this run was cut short by the deployment: it makes no other"


@contextmanager
def measuring(
    *,
    waits: bool = False,
    patience_s: float | None = None,
    patience: Patience | None = None,
    fits: Callable[[float, bool], bool] | None = None,
) -> Iterator[Run]:
    """The decisions made in the block are one run's (`Run`): a call the deployment stops marks
    it, and from then on none of them makes a call. The caller reads `cut_short()` once the
    block ends, and keeps nothing of a run that has a cause. `waits`: nobody waits on one of its
    cases (`Run`: its deadlines count the agent's side only, and it waits its model account's
    rate limit out, as `fits` says and within a patience: its own, of `patience_s` seconds, or
    one it shares with the other runs of its request, `patience`)."""
    if patience is None and patience_s is not None:
        patience = Patience(patience_s)
    run = Run(waits=waits, patience=patience, fits=fits)
    token = RUN.set(run)
    try:
        if waits:
            with deadline.agents_side_only():
                yield run
        else:
            yield run
    finally:
        RUN.reset(token)


def waiting_run() -> Run | None:
    """The run the decision being made belongs to, when it is one that waits (`Run.waits`)."""
    run = RUN.get()
    return run if run is not None and run.waits else None


def _marked(cause: Unavailable, failure: ProviderError) -> ProviderError:
    """`failure`, a remote call's failure for a reason of the deployment's own (`cause`), as a
    live decision records it; the run the call belongs to (`measuring`), if any, is marked with
    `cause`. Every mark a call's failure makes is made here (`tests/test_cut_evaluations.py`)."""
    run = RUN.get()
    if run is not None:
        run.mark(cause)
    return failure


def not_made(cause: Unavailable, detail: str) -> ProviderError:
    """The failure of a remote call the deployment did not make (ADR-0029, point 4), because
    what it needs of Mendari's own could not be had now: its store too busy to say what the
    call needs (`store_busy`), a free connection to the service, every one in use
    (`ConnectionsFull`), what its host gives a connection (`OutOfResources`), or its own way out
    (`OutboundFailed`: `providers/http.py`). Its code is `unavailable`, which nothing else
    makes but a run's refusal of its later calls (`refuse_if_cut`). A live decision so failed
    goes to a person, recorded; a run (`measuring`) is marked, makes no other call, and is never
    kept."""
    return _marked(cause, ProviderError("unavailable", detail))


def store_busy(busy: Unavailable, detail: str) -> ProviderError:
    """The failure of a remote call that a busy store stopped (ADR-0029): what the call needs
    from the store (its daily budget counted, its organization's connection read, the
    deployment's allow-list) could not be had, so it is not made (`not_made`). Every place a
    busy store stops a call makes its failure here (`tests/test_unavailable.py`)."""
    return not_made(busy, detail)


def count_ran_out(refused: ProviderError, metric: str) -> ProviderError:
    """`refused`, the failure of a remote call that a daily count this deployment keeps refused
    (ADR-0029, point 4: `budget_exhausted`, its budget of `metric` calls, or `quota_exhausted`,
    an organization's `metric` quota), as a live decision records it; a run (`measuring`) is
    marked, makes no other call, and is never kept, since the calls it had left would read as
    answers that failed. The budget's count (`CallBudget.acquire`) makes every such failure
    here (`tests/test_cut_evaluations.py`)."""
    code = refused.code
    if code == "budget_exhausted" or code == "quota_exhausted":
        return _marked(Exhausted(code, metric), refused)
    return refused


def account_refused(
    refused: ProviderError, setting: str, *, turned: TurnedAway | None = None
) -> ProviderError:
    """`refused`, the failure of a remote call this deployment makes on its own account at a party
    that is not the agent under evaluation (an `llm` variant's model provider, with the key
    `setting` names), as a live decision records it; or of one it does not make, its credential
    told apart before any call (a key it has not, a token of its settings no header can carry,
    `MENDARI_AGENT_TOKEN`'s among them). Where that account or its credential was refused
    (`credential_unavailable`, `insufficient_credit`, `rate_limited`: ADR-0029, point 4), which
    says nothing of the agent and which an evaluation's own calls at once may be what reached,
    a run (`measuring`) is marked (`AccountRefused`), makes no other call, and is never kept.
    Any other failure is returned as it is. Never an answer of the agent's own service: that is
    the agent's, whatever its status, or a service could void the runs it does badly in.
    `turned` is what a run that waits met at the rate limit when it gave a wait up
    (`providers/pace.py`): the provider's own time among it, which the refusal carries."""
    code = refused.code
    if code == "credential_unavailable" or code == "insufficient_credit" or code == "rate_limited":
        return _marked(AccountRefused(code, setting, turned=turned), refused)
    return refused


def unreadable_token(detail: str) -> ProviderError:
    """The failure of a call whose organization's connection holds a token this deployment's own
    keys cannot open (`credential_unavailable`, as a live decision records it): Mendari's own
    state, told apart before any call is made, so a run (`measuring`) is marked
    (`AccountRefused`, `unreadable`) and never kept."""
    return _marked(AccountRefused("unreadable"), ProviderError("credential_unavailable", detail))


def fitted_from(ask: Callable[[T], Any], records: list[T], workers: int) -> list[Any]:
    """`ask(record)` for each of `records`, on up to `workers` threads, as one run that waits
    (`Run`): the answers a figure is fitted from (a calibration's temperatures, ADR-0029, point
    4). A fit that left out the cases whose calls the deployment stopped would be a temperature
    of other cases than these, and nothing tells which way it moves a confidence: so a run the
    deployment cut short is refused (`errors.cut_refusal`, with the calls it made), and nobody
    waiting on one of its cases, it waits its model account's rate limit out
    (`providers/pace.py`). Each record is a case with a meter of its own, as a decision has one:
    what `paid_before` says of a record's call is whether that record had one sent before it,
    never whether the fit had (re-check 5, n6)."""
    spent = Meter()  # every call of the fit, for its refusal

    def a_case(record: T) -> Any:
        meter = Meter()
        metering = METER.set(meter)
        try:
            return ask(record)
        finally:
            METER.reset(metering)
            spent.add(meter)

    with measuring(waits=True) as run:
        answers = parallel_map(a_case, records, workers, cancelled=run.abandon)
    cut = run.cut_short()
    if cut is not None:
        calls = sum(metered.calls for metered in spent.totals().values())
        raise cut_refusal(cut, calls_unkept=calls, work="calibration")
    return answers


def refuse_if_cut() -> None:
    """Raise when the run the decision belongs to was cut short by the deployment (`Run.cut`),
    given up from outside (`Run.abandon`), or the process was told to stop (a stop refuses or
    cuts every call, so a run marks itself cut and makes none from the signal on; a live
    decision's calls go on within the drain):
    called before each provider is asked (`Decision.decide`), so that it reads nothing more of
    the store, and before each billable call (`Provider.charge`), so that a case another
    thread had begun makes no call either."""
    run = RUN.get()
    if run is None:
        return
    if run.cut_short() is not None or run.abandoned:
        raise ProviderError("unavailable", RUN_CUT)


# The most one call may report (the usage ledger, LP-21g): above, a figure is not believed. A
# provider's own parser bounds what it accepts (the LLM's); these keep a
# figure that got through from ever failing a decision's record.
MAX_CALL_TOKENS = 10_000_000
MAX_CALL_COST_USD = 1_000.0


def finite_number(value: Any) -> float | None:
    """A JSON number as a finite float, or None for anything else: not a number (a boolean is
    not one), NaN or an infinity, or an integer too large for a float (Python's `json` reads a
    few hundred digits as an `int`, which `float` and `math.isfinite` refuse with
    `OverflowError`). The numbers an answer gives (an agent service's or a model's, or a mock
    file's canned one) are checked through this, so such a number makes the answer malformed,
    never a raw error."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


@dataclass
class Metered:
    """One provider type's remote calls: how many were sent (`sending`), how many answered with
    a price (`priced`), the tokens the answered ones reported, and the cost of the priced ones.
    Valid usage counts even if its answer cannot be used. A send without a validated price
    makes the total unknown, even when its token counts are known (the usage ledger, LP-21g)."""

    calls: int = 0
    priced: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, other: Metered) -> None:
        self.calls += other.calls
        self.priced += other.priced
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cost_usd += other.cost_usd


class DecisionUsage:
    """A live decision's amounts, independent of which answers make it through the reducers.

    Keep prices in their original groups: sum runs, sum members, then add slots in order.
    The ledger adds each price as it arrives, which need not give the same float. A shared
    call has one owner even if that leaf's answer is never read. No answers are held here.
    """

    def __init__(self, providers: Iterable[Provider]) -> None:
        self._slots = [tuple(provider.leaves()) for provider in providers]
        self._prices: dict[Provider, list[float]] = {
            leaf: [] for slot in self._slots for leaf in slot
        }
        self.input_tokens = self.output_tokens = 0
        self._unknown = False

    def add(
        self, owner: Provider, input_tokens: int, output_tokens: int, cost_usd: float | None
    ) -> None:
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        if cost_usd is None:
            self._unknown = True
        else:
            self._prices[owner].append(cost_usd)

    def local(self, provider: Provider, output: ProviderOutput) -> None:
        """A local or canned leaf can report usage without a send, even after live runs.
        A composite's output includes its members, and a batch hit has already been metered."""
        if provider in self._prices and (not provider.remote or output.canned is not None):
            self.add(provider, output.input_tokens, output.output_tokens, output.cost_usd)

    def cost(self) -> float | None:
        if self._unknown:
            return None
        total = 0.0
        for slot in self._slots:
            total += sum(sum(self._prices[leaf]) for leaf in slot)
        return total


class Meter:
    """A decision's remote calls by provider type, as its providers make them (`sending`, then
    `metered` once the call answers). Safe across threads; providers never write anywhere:
    the decision's record takes it (`AuditStore.record`)."""

    def __init__(self, decision: DecisionUsage | None = None) -> None:
        self._lock = threading.Lock()
        self._types: dict[str, Metered] = {}
        self.decision = decision

    def call(self, provider_type: str) -> None:
        with self._lock:
            self._types.setdefault(provider_type, Metered()).calls += 1

    def calls(self) -> int:
        """The calls sent so far, of every provider type."""
        with self._lock:
            return sum(metered.calls for metered in self._types.values())

    def add(self, other: Meter) -> None:
        """Count what `other` counted, too (a fit's whole, of each record's own meter)."""
        for kind, metered in other.totals().items():
            with self._lock:
                self._types.setdefault(kind, Metered()).add(metered)

    def answered(
        self,
        provider_type: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float | None,
        *,
        group: Provider | None = None,
    ) -> None:
        if not all(0 <= tokens <= MAX_CALL_TOKENS for tokens in (input_tokens, output_tokens)):
            input_tokens = output_tokens = 0  # not believed: reported as none
        if cost_usd is not None and not (
            math.isfinite(cost_usd) and 0 <= cost_usd <= MAX_CALL_COST_USD
        ):
            cost_usd = None  # not believed: unpriced
        with self._lock:
            metered = self._types.setdefault(provider_type, Metered())
            metered.input_tokens += input_tokens
            metered.output_tokens += output_tokens
            if cost_usd is not None:
                metered.priced += 1
                metered.cost_usd += cost_usd
            if self.decision is not None:
                assert group is not None  # Provider.metered supplies the leaf on a decision
                self.decision.add(group, input_tokens, output_tokens, cost_usd)

    def totals(self) -> dict[str, Metered]:
        with self._lock:
            return {kind: Metered(**asdict(m)) for kind, m in sorted(self._types.items())}


# The meter of the case being decided (`Decision.decide`; a record of a calibration's fit,
# `fitted_from`): None outside one, where calls are counted nowhere.
METER: ContextVar[Meter | None] = ContextVar("meter", default=None)


def paid_before() -> bool:
    """Whether the case being decided had a remote call sent before the one under way (which its
    meter counted as it was sent, `Provider.sending`): calls that are paid for, or may be, so a
    case dropped now and decided again later would pay for them twice (a job's slice,
    `evals/store_jobs.py`). A case is a decision, or a record a fit asks about
    (`fitted_from`); outside one, never."""
    meter = METER.get()
    return meter is not None and meter.calls() > 1


class Provider(ABC):
    type: ClassVar[str]
    # Remote providers make network calls: they are metered, rate-limited and parallelised.
    remote: bool = False
    # Only leaves that can separate request preparation, transport and parsing opt in.
    can_overlap: bool = False
    # Whether its output may propose actions (spec §13.6): an `agent` variant's may.
    proposes: bool = False

    def __init__(
        self,
        agent: Agent,
        info: ProviderInfo,
        questions: Mapping[str, Question],
        config: Mapping[str, Any],
    ):
        self.agent = agent
        self.info = info
        self.questions = dict(questions)
        self.config = dict(config)
        self._budget: Callable[[str], object] | None = None

    @classmethod
    def config_problems(
        cls,
        agent: Agent,
        where: str,
        config: Mapping[str, Any],
        questions: Mapping[str, Question],
        *,
        bounded: bool,
    ) -> list[str]:
        """Why `config` (a variant's or a composite member's, with its `type`) cannot answer
        `questions` in `agent`, or nothing: every check that reads neither the environment nor
        the network, each problem naming `where` (the variant, or the member) or the agent file
        it is about. Its closed config model refuses any key it does not read. `bounded`: the
        agent is one the deployment does not own (`Agent.bounded`), held to more.
        `load_agent` runs it on every variant (`providers.config_problems`:
        an agent the deployment does not own is refused, an owned one warned) and so does
        `mendari validate`; each constructor raises on the checks a variant was refused for
        before (an owned agent's unread key only warns, so it still serves)."""
        return []

    def use_budget(self, acquire: Callable[[str], object]) -> None:
        """Metered providers call `charge()` before each billable call; the runtime wires the
        daily budget in here (`CallBudget.acquire`, which answers what it counted)."""
        self._budget = acquire

    def charge(self) -> object:
        """Before each billable call, once it can be made: none in a run the deployment cut
        short (`refuse_if_cut`), then the daily budget, which may refuse it; and none in a run
        cut, or told to stop, while its budget was counted: a run makes no new call from the
        signal, and the count is a wait of its own, during which the signal may come.

        All the budget's hook does is Mendari's own, a block of it (`deadline.ours`): the
        count, the alert a quota it reaches sends on the call's path (a webhook's round trip
        and a record in the store: `server/app.py` `quota_alert`), and whatever the hook comes
        to do. So in a run that waits none of it is taken from the call it is for, by
        construction (ADR-0029, point 4; re-check 5, R5-2: the alert was sent after the
        count's own block, inside the deadline of the call that reached the quota).

        Answers what the budget counted for the call (None: nothing counts it), which a call
        on the deployment's own account hands on with it (`http.post_json`'s `counted`): a
        job's slice that gives the call up at the account's rate limit gives that count back
        (`evals/store_jobs.py`)."""
        refuse_if_cut()
        if self._budget is None:
            return None
        with deadline.ours():
            counted = self._budget(self.info.type)
        refuse_if_cut()
        return counted

    @contextmanager
    def sending(self) -> Iterator[None]:
        """Around a charged call, from right before it is sent until it returns or fails: the
        decision's meter counts it as it begins. A call refused before (a budget, a quota, the
        deadline, a request too large) is never counted. While the block runs, a mark of the
        call's run (`Run.mark`) knows that the call it stops was counted (`Run.cut_counted`): one
        the deployment did not make, or its account refused, which its case did not pay for."""
        meter = METER.get()
        if meter is not None:
            meter.call(self.info.type)
        token = _SENDING.set(True)
        try:
            yield
        finally:
            _SENDING.reset(token)

    def metered(
        self,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float | None,
        *,
        group: Provider | None = None,
    ) -> None:
        """The sender reports its call once. For a shared batch, only the grouping of its
        price in the decision follows the first valid share (`group`), if there is one."""
        meter = METER.get()
        if meter is not None:
            meter.answered(
                self.info.type, input_tokens, output_tokens, cost_usd, group=group or self
            )

    @property
    def call_timeout_s(self) -> float | None:
        """How long one remote call of this provider may wait, its own timeout; None: it makes
        none. A call under way when the server is told to stop keeps it (ADR-0029), so the
        server's drain is to cover the longest (`server/serving.py` `longest_call`)."""
        return None

    def preflight(self) -> None:  # noqa: B027 - optional hook
        """Raise ProviderError if the provider cannot be called at all (e.g. not configured).

        Runs before any call is counted against a budget."""

    # Batching (see `providers.batch`): providers of one type with equal keys may share a call.
    max_batch_questions: ClassVar[int] = 0

    def leaves(self) -> Iterator[Provider]:
        """The providers that make calls: this one, or a composite's members."""
        yield self

    def eager_leaves(self) -> Iterator[Provider]:
        """Leaves guaranteed to run on every decision (used to group eager batch calls)."""
        yield from self.leaves()

    def batch_key(self) -> Hashable | None:
        """A key shared by providers that can be asked in one call, or None (never batched)."""
        return None

    def answer_batch(
        self, providers: list[Provider], inputs: Mapping[str, Any]
    ) -> list[ProviderOutput | ProviderError]:
        """Answer for `providers` (this one first) in one call: one output each, or an error in
        place of the output of a provider whose own answers were unusable."""
        raise NotImplementedError(f"{self.type} providers do not batch")

    @abstractmethod
    def answer(self, inputs: Mapping[str, Any]) -> ProviderOutput:
        """Answer every question in `self.questions`, or raise ProviderError."""

    def make_answer(
        self, question: str, probabilities: dict[str, float], evidence: tuple[str, ...] = ()
    ) -> Answer:
        label = max(probabilities, key=lambda key: probabilities[key])
        return Answer(
            question=question,
            label=label,
            confidence=probabilities[label],
            probabilities=probabilities,
            provider=self.info,
            evidence=evidence,
        )


def closed_problems(model: type[BaseModel], where: str, config: Mapping[str, Any]) -> list[str]:
    """Why `config` is not one its closed config `model` accepts (a key it does not read, a value
    out of range), or nothing."""
    try:
        model.model_validate(config)
    except ValidationError as error:
        return [f"{where}: {error}"]
    return []


def read_problems(read: Callable[[], Any]) -> tuple[Any, list[str]]:
    """(what `read` returns, []), or (None, the problems) when the agent file it reads is missing,
    unreadable, changed since load or malformed (`Agent.read_*` raise `AgentValidationError`)."""
    try:
        return read(), []
    except AgentValidationError as error:
        return None, list(error.problems)


def state_fields_problem(kind: str) -> str:
    """Why a model variant of an agent the deployment does not own is refused without
    `state_fields`: it would send the whole input."""
    return (
        f"a registry or store agent's {kind} variant must name its state_fields: the input "
        "fields it sends"
    )


def prefixed(where: str, problems: list[str]) -> list[str]:
    """`problems`, each naming `where` (the variant or member they are about) first: one about an
    agent file names the file only."""
    return [
        problem if problem.startswith((f"{where}: ", f"{where}.")) else f"{where}: {problem}"
        for problem in problems
    ]


def fingerprint(agent: Agent, relative: str) -> str:
    """Short content hash of an agent file, recorded as the provider's model version."""
    return hashlib.sha256(agent.read_bytes(relative)).hexdigest()[:12]


def softmax(scores: Mapping[str, float], temperature: float = 1.0) -> dict[str, float]:
    if not math.isfinite(temperature) or temperature <= 0:
        raise ValueError("temperature must be positive and finite")
    if not scores:
        raise ValueError("scores must not be empty")
    if not all(math.isfinite(score) for score in scores.values()):
        raise ValueError("scores must be finite")
    top = max(scores.values())
    exps = {label: math.exp((score - top) / temperature) for label, score in scores.items()}
    total = sum(exps.values())
    return {label: value / total for label, value in exps.items()}


def scored(scores: Mapping[str, float], temperature: float) -> dict[str, float]:
    """The softmax of a local model's scores, or ProviderError when they are not finite: finite
    weights can still add up past a float (two of 1e308), and the decision then fails closed
    for that slot instead of raising out of it."""
    if not all(math.isfinite(score) for score in scores.values()):
        raise ProviderError("invalid_response", "the model's scores are not finite numbers")
    return softmax(scores, temperature)


def get_path(data: Any, dotted: str) -> Any:
    """Read `a.b.c` from nested mappings; missing keys yield None."""
    current = data
    for part in dotted.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return None
        current = current[part]
    return current


def select_fields(inputs: Mapping[str, Any], fields: list[str]) -> dict[str, Any]:
    """Only the named (dotted) fields of `inputs`, nested as in the input: the minimum
    necessary that a remote provider receives."""
    state: dict[str, Any] = {}
    for dotted in fields:
        value = get_path(inputs, dotted)
        if value is None:
            continue
        *parents, leaf = dotted.split(".")
        node = state
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = value
    return state


def batch_state(inputs: Mapping[str, Any], selections: list[list[str] | None]) -> dict[str, Any]:
    """What one (possibly batched) remote call sends: the union of the providers'
    `state_fields`, or the whole input if any of them sends everything."""
    if any(fields is None for fields in selections):
        return dict(inputs)
    return select_fields(
        inputs, list(dict.fromkeys(f for fields in selections for f in fields or []))
    )


def text_from(inputs: Mapping[str, Any], fields: list[str]) -> str:
    """The text of the named (dotted) fields, one to a line, each in its plain form
    (`core/text.py`): what a provider that decides on this machine reads. A field that is not
    text, or holds nothing to read, is left out."""
    parts = [plain(part) for name in fields if isinstance(part := get_path(inputs, name), str)]
    return "\n".join(part for part in parts if part.strip())
