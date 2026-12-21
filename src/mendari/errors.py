# SPDX-License-Identifier: Apache-2.0
"""Exception hierarchy. Every error raised on purpose by Mendari derives from MendariError."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, get_args

# Every code a provider error may carry: a closed set, held by its type (mypy refuses any other
# code), so what a decision records, and a shared report counts, is one of these.
ProviderErrorCode = Literal[
    "budget_exhausted",
    "credential_unavailable",
    "insufficient_credit",
    "invalid_endpoint",
    "invalid_input",
    "invalid_response",
    "not_configured",
    "provider_unavailable",
    "quota_exhausted",
    "rate_limited",
    "time_budget",
    "timeout",
    "unavailable",
]
# Every code a decision may record a question's failure under.
FAILURE_CODES = frozenset(get_args(ProviderErrorCode))
# Why part of a FHIR record could not be read (LP-23d): a closed set, held by its type, so a
# decision's reasons and its data-coverage record (`standards/data_coverage.py`) name one of
# these and never a URL, a query or what a server answered.
ReadReason = Literal[
    "cap",  # more than the reads or pages a decision may make
    "http_status",  # the server answered with an error status, or redirected
    "network",  # the server could not be reached
    "not_fetched",  # data held only by a link (a note's `url`), not read
    "not_json",  # the answer was not a JSON object
    "not_r4",  # a resource Mendari read failed the structural R4 check
    "off_server",  # a request or link that left the server's base URL
    "operation_outcome",  # an OperationOutcome where the data belongs
    "timeout",  # the answer did not arrive in time
    "too_large",  # the answer was over the size cap, or notes' text over the input's (LP-23k)
    "unauthorized",  # the server refused the token (401 or 403)
    "undecodable",  # data present that does not decode (a note's base64 that is not text)
    "unsupported_type",  # a resource of another type (or id) than the one asked for
]


class MendariError(Exception):
    """Base class for Mendari errors."""


class AgentValidationError(MendariError):
    """An agent is malformed, inconsistent, or violates its risk-level rules."""

    def __init__(self, agent: str, problems: list[str]):
        self.agent = agent
        self.problems = problems
        detail = "\n".join(f"  - {problem}" for problem in problems)
        super().__init__(f"Agent {agent!r} is invalid:\n{detail}")


class DatasetError(MendariError):
    """A dataset's file does not read (`evals/harness.py` `load_dataset`): names the file and the
    line, and what is wrong there, never the line's text. `said` is that sentence."""

    def __init__(self, message: str):
        self.said = message
        super().__init__(message)


class NotComparable(MendariError):
    """Two evaluation runs are not paired (`evals/paired.py` `compare`): another dataset, another
    agent, other questions, or no case in common. `said` is one of its fixed sentences."""

    def __init__(self, message: str):
        self.said = message
        super().__init__(message)


class AgentNotFoundError(MendariError):
    """An agent reference could not be resolved from any search path."""


class ProviderError(MendariError):
    """A provider could not answer. `code` is a stable, audit-safe identifier."""

    def __init__(self, code: ProviderErrorCode, detail: str = ""):
        self.code: ProviderErrorCode = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class ReviewError(MendariError):
    """A human-review action is not allowed (unknown item, already resolved, bad label)."""


class EffectRefused(MendariError):
    """An action's start or receipt refused (ADR-0037, section 5), with a fixed `reason`:
    `offline` (a start is never required for it), `not_released`, `not_automated` (a stop covers
    what automation released), `agent_changed` (what automation released for a decision another
    version of the agent made), `started` (`start_id`: the one start taken), or
    `receipt_given` (another outcome after a runner's `done` or `failed`). A `409`."""

    def __init__(self, message: str, reason: str, *, start_id: str | None = None):
        self.reason = reason
        self.start_id = start_id
        super().__init__(message)


class TokenRefused(MendariError):
    """A release token a start was sent that this deployment did not sign for this caller and
    action, live now (ADR-0037, section 4): `reason` is the verifier's code (`expired`,
    `signature`, ...), or `missing`, `other_action`. A `422`; another principal's is a `403`."""

    def __init__(self, message: str, reason: str):
        self.reason = reason
        super().__init__(message)


class WorkflowRunConflict(MendariError):
    """A decision cannot join the workflow run named: `after` names decisions of two workflow
    runs, or a live decision follows a shadow decision or the reverse (a `409`)."""


class WorkflowRunRefused(MendariError):
    """Workflow-run links or shadow mode were malformed, over a limit (`MAX_AFTER`, `MAX_RUN`),
    or sent to a route that takes neither (a `422`)."""


class InputRefused(MendariError):
    """An input Mendari does not decide as sent, and keeps nothing of: it nests deeper than
    anything that reads it is held to (`core/nesting.py`). A `422`: the caller sends it again
    within the bound."""


class NoteError(MendariError):
    """A note cannot be kept here (PHI mode `hash` keeps no free text), or a note or a decision's
    kept input cannot be erased (unknown, already erased, or inside a record kept under PHI mode
    `off`). A `422`: the request is well formed, but not here."""


class NoAssignment(MendariError):
    """Grades for an assignment that is unknown, another grader's, another organization's or
    closed (graded, withdrawn, in a round no longer open, or on a membership no longer a
    labeller's): one refusal for them all (`core/written.py` `NO_ASSIGNMENT`), a `404` on a
    grader's route, as an id that names nothing is."""


class LabelError(MendariError):
    """Grades that do not answer a rubric's criteria, each with one of its levels: names the
    criterion, never a value given (a `422` on a grader's route)."""


class FhirError(MendariError):
    """FHIR input is missing required resources or cannot be mapped to the agent input, or a
    FHIR server could not be read. `status` is the HTTP status the server answered with, when
    it answered with one (a `401`: the token it was sent no longer works); `reason` why a read
    failed, when it is one (`standards/fhir_client.py` sets it at each raise)."""

    def __init__(self, *args: object, status: int | None = None, reason: ReadReason | None = None):
        self.status = status
        self.reason: ReadReason | None = reason
        super().__init__(*args)


class PrefetchRequired(FhirError):
    """A CDS Hooks request that leaves out prefetch the service needs, with no `fhirServer` to
    read it from: a `412`, as CDS Hooks 2.0 says (the client sends the prefetch, or a server to
    read it from). A read that fails from a server that is given is no error: the decision
    abstains (LP-23d)."""


class FhirStructureError(FhirError):
    """FHIR input is not FHIR R4 JSON: an element has the wrong JSON type (a string where an
    object belongs, say), is not an R4 element, or a primitive does not have its format.
    `issues` are OperationOutcome-shaped ({code, expression, diagnostics}; code `structure` or
    `value`), paths only, never values."""

    def __init__(self, issues: list[dict[str, str]]):
        self.issues = issues
        shown = "; ".join(f"{i['expression']}: {i['diagnostics']}" for i in issues[:5])
        more = f" (and {len(issues) - 5} more)" if len(issues) > 5 else ""
        super().__init__(f"not valid FHIR JSON: {shown}{more}")


class FhirRequestError(FhirStructureError):
    """A FHIR operation's request is malformed: a missing, repeated or unknown parameter, or a
    parameter of the wrong type (a `400`, like the structure errors it extends)."""


class CdsHooksError(MendariError):
    """A CDS Hooks request Mendari will not answer as sent: more draft orders to decide than
    one request may hold (a `400`; the EHR can send them in several requests)."""


class UnknownCard(MendariError):
    """CDS Hooks card feedback naming a card that is not a decision of the service's agent in the
    caller's organization, or, when the caller is named (sign-in on, or a CDS client's token),
    one another caller asked for: one refusal for them all (a `404`), whichever it is, and
    nothing is recorded (`AuditStore.record_card_feedback`, LP-23f)."""


class SmartError(MendariError):
    """A SMART on FHIR launch cannot continue: not configured, a bad or expired state, a token
    the authorization server should not have issued, or no session. `reason` is the fixed code
    the security log gives a refused launch (`smart.launch.refused`)."""

    def __init__(self, message: str, status: int = 400, *, reason: str = "launch"):
        self.status = status
        self.reason = reason
        super().__init__(message)


class HubError(MendariError):
    """An agent archive, signature, registry request or pull failed a check. `status` is the HTTP
    status the registry answers with (404 unknown, 409 conflict, 410 deleted, 422 invalid)."""

    def __init__(self, message: str, status: int = 422):
        self.status = status
        super().__init__(message)


class NoticeNotAcknowledged(MendariError):
    """A signed-in person has not acknowledged the current notice (`mendari.notices`): answered
    with 403 on every route that takes data in until they do (`POST /api/notice/acknowledge`,
    which the dashboard asks for when it opens)."""


class AuthError(MendariError):
    """Signing in or an API key failed a check, or the principal may not do this. `status` is the
    HTTP status (401 not signed in, 403 not allowed, 400 a bad login); `challenge` the
    `WWW-Authenticate` value the answer carries, if any (RFC 6750)."""

    def __init__(self, message: str, status: int = 400, *, challenge: str | None = None):
        self.status = status
        self.challenge = challenge
        super().__init__(message)


class NoOrganization(AuthError):
    """A signed-in principal acting for no organization (memberships mode, LP-12) reached
    organization data through `tenancy.current()`: refused, never widened to all of them."""

    def __init__(self, message: str = "you have no organization here"):
        super().__init__(message, 403)


class OrganizationChanged(AuthError):
    """A request from a window showing another organization than the one its person has chosen
    since (memberships mode: the dashboard sends the one it shows, `X-Mendari-Org`): refused, so
    nothing meant for one organization lands in another (a `409`)."""

    def __init__(
        self,
        message: str = "this window shows another organization than the one you chose since: "
        "reload it",
    ):
        super().__init__(message, 409)


class InvitationRefused(AuthError):
    """An invitation not accepted (memberships mode, LP-12f), with the fixed `reason` the
    security log gives it: `unverified` (403), `invalid` (404: unknown, used, revoked or expired,
    one answer), `other_address` (403, it stays open) or `member` (409, already a member of its
    organization: it stays open)."""

    def __init__(self, message: str, status: int, reason: str):
        self.reason = reason
        super().__init__(message, status)


class ScopeError(MendariError):
    """A scope that Mendari does not grant: unknown, for something not served (a write, a
    resource type, a granular or patient scope), or beyond the credential's role (a `422`)."""


class ClientError(MendariError):
    """A SMART Backend Services client that cannot be registered: a JWK Set holding a private or
    symmetric key, a weak or unsupported key, or one Mendari cannot verify with (a `422`)."""


# Which wait on the store's database ran out (`StoreBusy`, ADR-0029). `row`: a row an exclusive
# session's opening locks (`FOR UPDATE NOWAIT`, ADR-0038) was held by another transaction, and
# was refused at once rather than waited for under the chain's lock.
StoreWait = Literal["lock", "statement", "idle", "connection", "row"]
_WAITED = {
    "lock": "a lock another transaction held",
    "row": "a row another transaction held",
    "statement": "a statement that ran past its bound",
    "idle": "a transaction left idle past its bound, which the database ended",
    "connection": "a free connection to it",
}


class Unavailable(MendariError):
    """The work cannot be done here now, and nothing of it was done: the store's database is
    busy (`StoreBusy`), writes nothing (`WritesRefused`) or holds a chain nothing can be added
    to (`ChainHeadUnreadable`), or this process runs as much as it may (`Overloaded`), or the
    deployment cut short work whose figures are an agent's (`Cut`, `EvaluationCut`). A route
    answers `503` (`status`; a daily count that ran out, or a rate
    limit, `429`). It is never a failure of the work itself: code
    that catches `MendariError` to make an answer of its own (a 404, a 422, a job failed, a
    provider's error, an agent listed as broken) lets it through first, with `except
    Unavailable: raise` ahead of its own clause, or answers it on purpose
    (`tests/test_unavailable.py` holds every such `try` in the package to that)."""

    status: int = 503


class StoreBusy(Unavailable):
    """A wait on the store's database ran out (ADR-0029): for a lock another transaction held
    (`lock`, the chain's lock included), for a statement past its bound (`statement`), for this
    transaction itself, left idle past its bound and ended by the database (`idle`), or for a
    free connection of the process's pool (`connection`). Nothing of its transaction was
    committed. A route answers `503` with a `Retry-After`, so that its caller sends it again,
    when nothing of the request was kept either; one whose work had kept something is answered
    `PartlyDone`. `wait` is the fixed code the security log gives it (`store.busy`); the
    message names no table, row or value."""

    def __init__(self, wait: StoreWait, detail: str | None = None, *, message: str | None = None):
        self.wait: StoreWait = wait
        said = detail or f"the database is busy: waited too long for {_WAITED[wait]}"
        super().__init__(message or f"{said}. Nothing was changed: try again in a moment.")


class OutOfTime(StoreBusy):
    """A wait on the store's database that the time of the work it was part of ended, before the
    store's own bound for it would have (`core/db.py` `within(..., own=True)`: a job's slice,
    whose claim covers its time). Not a busy store: the store may well have answered inside its
    own bound, where the work had not that long left. A `StoreBusy` all the same to every place
    a wait that ran out stops a call (`providers.base.store_busy` marks the run with it), so
    that the work it was part of tells it apart where it ends, and says what it means there in
    its own words (`evals/store_jobs.py`: the slice ends at the case under way, every case
    before it kept; re-check 8, R8-1). Its own words are for anything else that meets it."""

    def __init__(self, wait: StoreWait):
        super().__init__(
            wait,
            message="The time of the work this was part of ran out while it waited for "
            f"{_WAITED[wait]}, before the database's own bound for that wait: nothing of that "
            "wait's transaction was changed.",
        )


def usage_said(calls_unkept: int, its: str = "its") -> str:
    """What the refusal of paid work that was not kept says of its remote calls' usage: written
    to the usage ledger, or how many calls it could not be written for either. `its` is the
    work's own word (`_FIGURE_WORK`: "their" for an agent's tests)."""
    if not calls_unkept:
        return f"What {its} model calls used is counted."
    calls = "call" if calls_unkept == 1 else "calls"
    return f"What {its} model calls used could not be counted either ({calls_unkept} {calls})."


class DecisionUnrecorded(StoreBusy):
    """A decision was made, its model calls paid for, and could not be recorded: its record met a
    busy store and was tried again for as long as the decision's deadline allowed (ADR-0029).
    It is kept nowhere and has no effect; what its remote calls used is in the usage ledger
    (`calls_unkept` counts the calls whose usage the ledger could not keep either). A route
    answers `503`, and the security log says `decide.unrecorded`."""

    def __init__(self, decision_id: str, wait: StoreWait, *, calls_unkept: int = 0):
        self.decision_id = decision_id
        self.calls_unkept = calls_unkept
        super().__init__(
            wait,
            message="The decision was made but could not be recorded, so it is kept nowhere "
            f"and has no effect: the database stayed busy. {usage_said(calls_unkept)} Try again "
            "in a moment.",
        )


# Work whose figures are an agent's (`providers.base.Run`, ADR-0029, point 4), as a refusal
# speaks of it from its first sentence to its last (`_Work`), and what keeping it would say wrong
# once the deployment, not the agent, stopped one of its calls: why nothing of it is kept
# (`EvaluationCut`). `slice` is an evaluation job's: a refusal's words belong to the road, and a
# job keeps the cases its earlier slices decided and is advanced again, never sent again.
FigureWork = Literal["evaluation", "tests", "written", "probe", "calibration", "slice"]


@dataclass(frozen=True)
class _Work:
    """How a refusal speaks of one kind of work: its name with its verb ("The tests were"), the
    words that stand for it after that (`it`, `they`, `its`: "them", "they", "their"; `s` ends a
    verb that follows `they`: "it starts", "they start"), what of it is not kept (`nothing`),
    what asking for it again is (`again`), and what keeping it would say wrong (`wrong`). Every
    sentence of a refusal takes its words from here, wherever the refusal is put together (the
    cause's advice, the usage's line, the road's: `voiced`), so that it reads as one."""

    named: str
    wrong: str
    was: str = "was"
    it: str = "it"
    they: str = "it"
    its: str = "its"
    s: str = "s"
    nothing: str = "nothing of it was saved"
    again: str = "send it again"

    def words(self) -> dict[str, str]:
        """What a sentence about this work is written with (`voiced`)."""
        again = self.again
        return {
            "it": self.it,
            "they": self.they,
            "its": self.its,
            "s": self.s,
            "again": again,
            "Again": again[0].upper() + again[1:],
        }


_FIGURE_WORK: dict[str, _Work] = {
    "evaluation": _Work(
        "The evaluation",
        "its report would count the calls it had left as answers that failed, which reads safer "
        "than the agent is",
    ),
    "tests": _Work(
        "The tests",
        "a test whose call was not made would pass or fail by what this deployment did, not by "
        "what the agent does: one that expects no automation would pass",
        was="were",
        it="them",
        they="they",
        its="their",
        s="",
        nothing="nothing of them was saved",
        again="send them again",
    ),
    "written": _Work(
        "The written evaluation",
        "its report would count the texts the agent was not asked for as texts it could not write",
    ),
    "probe": _Work(
        "The probe",
        "a case or a variant the agent was not asked would read as one it leaves to a person, "
        "and a failure not found reads safer than the agent is",
    ),
    "calibration": _Work(
        "The calibration",
        "a temperature fitted without the cases whose calls were not made is not the one these "
        "cases give",
    ),
    "slice": _Work(
        "This slice of the job",
        "its cases would count the calls it had left as answers that failed, which reads safer "
        "than the agent is",
        nothing="the case it was deciding was not kept",
        again="advance the job again",
    ),
}


def voiced(template: str, work: FigureWork = "evaluation", **more: str) -> str:
    """`template`, a sentence about work a run is, in the words of `work` (`_Work.words`: `{it}`,
    `{they}`, `{its}`, `{s}`, `{again}`, `{Again}`), with whatever else it names (`more`)."""
    return template.format(**_FIGURE_WORK[work].words(), **more)


class EvaluationUnrecorded(StoreBusy):
    """An evaluation was run, its model calls paid for, and it could not be kept (ADR-0029): a
    remote call's daily budget could not be counted while it ran (a busy store), so the call was
    not made and the run's figures would count it as an answer that failed, which reads safer
    than the agent is; or its report met a busy store and was tried again for as long as its
    deadline allowed. No report is saved; what its remote calls used is in the usage ledger
    (`calls_unkept` counts the calls whose usage the ledger could not keep either). A route
    answers `503`, and the security log says `eval.unrecorded`.

    A job's slice (`work` "slice") says it in the job's own words (`said`: `slice_cut`,
    `slice_unkept`): a slice so cut keeps the cases it decided whole before the case under way,
    and one whose save met the busy store keeps none of its own. `paid_again`: advancing the
    job again would pay again for calls already paid (a case under way part-way through, cases
    a save could not keep), so the route answers with no `Retry-After` and nothing sends it
    again by itself (re-check 8, R8-2)."""

    def __init__(
        self,
        wait: StoreWait,
        *,
        calls_unkept: int = 0,
        work: FigureWork = "evaluation",
        kept: str | None = None,
        said: str | None = None,
        paid_again: bool = False,
    ):
        self.calls_unkept = calls_unkept
        self.work = work
        self.paid_again = paid_again
        spoken = _FIGURE_WORK[work]
        super().__init__(
            wait,
            message=said
            or f"{spoken.named} ran but could not be kept, so {spoken.nothing}: the "
            f"database was busy. {usage_said(calls_unkept, spoken.its)} Try again in a moment."
            + (f" {kept}" if kept else ""),
        )


class PartlyDone(Unavailable):
    """A request whose work met a busy store after it had kept something (ADR-0029, `core/db.py`
    `kept`), or that the deployment cut short then (`Stopping`, `Exhausted`): what it kept
    stays, and the rest of its work, or the read that answers it, was not done. Not a `503` to
    send again as it is: it carries no `Retry-After`, since a request sent twice could do twice
    what was kept, so its caller looks at what it was to change first. `reason` is what stopped
    it (the busy store's wait, or the cut's reason); the security log says `store.partial`. A
    route that can say what was done says it in its own shape instead (a CDS hook: the cards it
    made), and one that reads to answer tries that read again first (`core/db.py`
    `read_back`)."""

    def __init__(self, reason: str, *, busy: bool = True):
        self.reason = reason
        stopped = "the database became busy" if busy else "it was cut short"
        super().__init__(
            f"This request changed something before {stopped}: what it changed stays, and it "
            "may not all be done. Look at what it was to change before you send it again."
        )


# What cuts short work whose figures are an agent's, other than a busy store (ADR-0029, point 4):
# a failure Mendari knows for certain arose on its own side.
CutReason = Literal[
    "stop",
    "evaluation_deadline",
    "evaluation_changed",
    "budget_exhausted",
    "quota_exhausted",
    "connections",
    "resources",
    "outbound",
    "credential_unavailable",
    "insufficient_credit",
    "rate_limited",
    "unreadable",
]
# What a service this deployment calls on its own account refused (`AccountRefused`).
AccountReason = Literal[
    "credential_unavailable", "insufficient_credit", "rate_limited", "unreadable"
]


def span(seconds: float) -> str:
    """`seconds` as a person reads a wait or a bound, never less than it is: whole seconds,
    rounded up, in seconds under two minutes, then in minutes and seconds; from two hours in
    hours and minutes, the minutes rounded up. Every time Mendari names to a person (when to ask
    again, how long a claim runs at the latest, how long a run waits at the most) is one a
    person should not undercut: rounded to the nearest minute, "at the latest" named a time a
    minute too soon (re-check 7, n2)."""
    whole = max(1, -int(-seconds // 1))
    if whole < 120:
        return f"{whole} s"
    if whole < 7200:
        minutes, rest = divmod(whole, 60)
        return f"{minutes} min" if not rest else f"{minutes} min {rest} s"
    hours, rest = divmod(-(-whole // 60), 60)
    return f"{hours} h" if not rest else f"{hours} h {rest} min"


@dataclass(frozen=True)
class TurnedAway:
    """What a run that waits met at its own model account's rate limit when it gave a wait up
    (`providers/pace.py`): which bound the wait was past (`past`: one wait's, `wait`; one call's
    waits in all, `call`; the run's own, `run`: a request's bound on its waiting in all, or what
    a job's slice lets a wait take) and that bound in seconds (`bound_s`; 0 for a slice's); the
    time the provider's last refusal named (`named_s`; None: it named none), which the refusal
    carries; how many of the run's calls the account had answered, and in how long (`answered`,
    `in_s`), so that a person can size what to ask for; whether the case under way had a call
    sent before the one turned away (`mid_case`: a job's slice drops such a case with what it
    paid counted); and what the deployment's budget counted for the call given up (`counted`,
    as `CallBudget.acquire` answered it; None: nothing did), which a job's slice gives back,
    since it makes the call again."""

    past: Literal["wait", "call", "run"]
    bound_s: float
    named_s: float | None
    answered: int
    in_s: float
    mid_case: bool = False
    counted: object = field(default=None, compare=False, repr=False)

    def said(self, work: FigureWork = "evaluation") -> str:
        """What happened, in a person's words and the work's own (`AccountRefused.advice_of`
        for a rate limit)."""
        met = "this deployment's model provider turned a call away at the account's rate limit"
        again = "" if self.named_s is None else f" and said to ask again in {span(self.named_s)}"
        if self.past == "wait":
            return voiced(
                f"{met}{again}: longer than a run waits for one refusal "
                f"({span(self.bound_s)}, what a limit counted by the minute can name), so a limit "
                "counted by the hour or the day. {Again} then, or raise the account's limit",
                work,
            )
        if self.past == "call":
            last = "" if self.named_s is None else f", the last time naming {span(self.named_s)}"
            return voiced(
                f"{met} again and again, for {span(self.bound_s)} in all{last}: something else "
                "is using the account's limit, or it is not one counted by the minute. {Again} "
                "later, or raise the account's limit",
                work,
            )
        if not self.bound_s:
            return f"{met}{again}"
        # "of its calls", however many of them the account answered: they are the work's.
        return voiced(
            "this deployment's model provider turned {its} calls away at the account's rate "
            f"limit, and {{they}} waited for the account as long as {{they}} may "
            f"({span(self.bound_s)} in all): the account answered {self.answered} of {{its}} "
            f"calls in {span(self.in_s)}",
            work,
        )


# Which setting sets the deployment's daily budget of a provider type's calls
# (`settings.daily_limits`).
_BUDGET_SETTING = {"llm": "MENDARI_LLM_DAILY_LIMIT"}


class Cut(Unavailable):
    """The deployment, not the agent, cut short work whose figures are an agent's (ADR-0029,
    point 4: an evaluation, an evaluation job's slice, a connection's check, each a
    `providers.base.Run`), for a reason Mendari knows for certain arose on its own side, which
    says nothing of the agent: this process was told to stop (`Stopping`), a daily count it keeps
    ran out (`Exhausted`), every connection it keeps to the services it calls was in use
    (`ConnectionsFull`), its host refused what a connection needs (`OutOfResources`), its own way
    out failed (`OutboundFailed`: its egress proxy, its outbound settings), or a service it calls
    on its own account refused that account (`AccountRefused`). The calls the work had left were
    not made, so nothing of it is kept: a missing answer would count as one that failed, and its
    figures read safer than the agent is. `reason` is the fixed code the security log gives it
    (`eval.unrecorded`), `advice` what to do, in a person's words: of an evaluation, and of any
    other work a run is in that work's own (`advice_of`; `_advice` is the sentence, written with
    the work's words, `voiced`)."""

    reason: CutReason
    _advice: str

    @property
    def advice(self) -> str:
        return self.advice_of("evaluation")

    def advice_of(self, work: FigureWork) -> str:
        """What to do, said of `work`."""
        return voiced(self._advice, work)


class EvaluationDeadline(Cut):
    """The synchronous evaluation ran out of time across cases, including local waits."""

    reason: CutReason = "evaluation_deadline"
    _advice = "the evaluation reached its time limit. Ask for fewer cases with `limit`"


class EvaluationChanged(Cut):
    """An endpoint changed while the synchronous evaluation was running."""

    status = 409
    reason: CutReason = "evaluation_changed"
    _advice = "a provider setting changed. Reconcile earlier calls before starting a new run"


class Stopping(Cut):
    """This process was told to stop (ADR-0029, point 8) while work whose figures are an agent's
    ran (an evaluation, a job's slice, a connection's check: `providers.base.Run`): from the
    signal on, the drain refuses or cuts every call, which says nothing of the agent, so such
    work makes no call from then on and nothing of it is kept. A route answers `503` with a
    `Retry-After`: sent again, another instance takes it, or this one once it is back."""

    status = 503
    reason: CutReason = "stop"
    _advice = (
        "this server was told to stop while {they} ran: {again}, and another instance takes "
        "{it}, or this one once it is back"
    )

    def __init__(self) -> None:
        super().__init__(
            "This server was told to stop while this ran, so the calls it had left were not made "
            "and nothing of it was kept. Send it again: another instance takes it, or this one "
            "once it is back."
        )


class Exhausted(Cut):
    """A daily count this deployment keeps ran out while work whose figures are an agent's ran
    (ADR-0029, point 4): its budget of a provider type's calls (`budget_exhausted`; `metric` is
    the provider type) or an organization's quota (`quota_exhausted`; `metric` is the quota's,
    `eval_llm` for an evaluation's calls). The calls it had left were not made, which says
    nothing of the agent, so nothing of it is kept. A route answers `429` with a `Retry-After`
    until local midnight, when the counts start over."""

    status = 429
    reason: CutReason

    def __init__(self, reason: Literal["budget_exhausted", "quota_exhausted"], metric: str):
        self.reason = reason
        self.metric = metric
        if reason == "budget_exhausted":
            setting = _BUDGET_SETTING.get(metric)
            raise_it = f"raise the budget ({setting})" if setting else "raise the budget"
            self._advice = (
                f"this deployment's daily budget of {metric} calls ran out while {{they}} ran: "
                f"{raise_it}, or {{again}} tomorrow, when the counts start over"
            )
        else:
            self._advice = (
                f"this organization's daily {metric} quota ran out while {{they}} ran: raise it "
                f"({metric} in MENDARI_ORG_DAILY_LIMITS), or {{again}} tomorrow, when the "
                "counts start over"
            )
        said = self.advice[0].upper() + self.advice[1:]
        super().__init__(
            f"{said}. The calls it had left were not made, and nothing of it was kept."
        )


class ConnectionsFull(Cut):
    """Every connection this process keeps to the services it calls was in use when a remote
    call of work whose figures are an agent's asked for one (ADR-0029, point 4): the call was not
    made, which says nothing of the agent its service would have answered for. A call waits for
    no connection, since each pool holds one for every call the process's slots admit at once
    (`server/capacity.py` `most_calls`): this is the backstop of a bound that should hold. A
    route answers `503` with a `Retry-After`."""

    status = 503
    reason: CutReason = "connections"
    _advice = (
        "this server's connections to the services it calls, or its lookups of their names, were "
        "all in use when a call asked for one: {again} in a moment"
    )

    def __init__(self) -> None:
        super().__init__(
            "This server's connections to the services it calls, or its lookups of their names, "
            "were all in use, so a call this needed was not made and nothing of it was kept. Send "
            "it again in a moment."
        )


class OutOfResources(Cut):
    """This process's host refused a remote call of work whose figures are an agent's what a
    connection needs, at every address of the service's name (ADR-0029, point 4): a file
    descriptor (`EMFILE`, `ENFILE`), buffer space or memory (`ENOBUFS`, `ENOMEM`), a thread for
    its name's lookup (`EAGAIN`), none of which a service's choices can lead the host to give
    (`providers/http.py` `LOCAL_ERRNOS`). The call was not made, which says nothing of the agent.
    A route answers `503` with a `Retry-After`."""

    status = 503
    reason: CutReason = "resources"
    _advice = (
        "this server's host refused it what a connection needs (open files, buffers, memory or "
        "a thread): {again} in a moment, and if it recurs, whoever runs this deployment "
        "raises the host's limits (open files, above all)"
    )

    def __init__(self) -> None:
        super().__init__(
            "This server's host refused it what a connection to the service needs (open files, "
            "buffers, memory or a thread), so a call this needed was not made and nothing of it "
            "was kept. Send it again in a moment."
        )


class OutboundFailed(Cut):
    """This deployment's own way out to the services it calls failed a remote call of work whose
    figures are an agent's (ADR-0029, point 4): its egress proxy (the deployment's client reads
    `HTTPS_PROXY`, `HTTP_PROXY` and `ALL_PROXY`) could not be reached, before the destination was
    named to it, or its outbound settings make no call (a proxy's address of a kind the client
    does not speak, a CA bundle it cannot read). The call never reached the service. An answer of
    the proxy to the tunnel, whatever its status, is its verdict on where the call was going, and
    the agent's. A route answers `503` with no `Retry-After`: asked again soon, it fails the same
    until whoever runs the deployment sets it right."""

    status = 503
    reason: CutReason = "outbound"
    _advice = (
        "this deployment's way out to the services it calls failed: its egress proxy could not "
        "be reached, or its outbound settings make no call (HTTPS_PROXY, SSL_CERT_FILE): "
        "whoever runs this deployment sets them right, then {again}"
    )

    def __init__(self) -> None:
        super().__init__(
            "This deployment's way out to the services it calls failed (its egress proxy, or "
            "its outbound settings), so a call this needed never reached the service and nothing "
            "of it was kept. Whoever runs this deployment sets them right; then send it again."
        )


# What a refusal of the deployment's own account tells a person to do, by what was refused: each
# written with the words of the work it cut (`voiced`), and the setting it names.
_ACCOUNT_ADVICE: dict[str, str] = {
    "credential_unavailable": (
        "this deployment's key or token for a service it calls was refused, or it has none that "
        "can be sent ({setting}): whoever runs this deployment sets it, then {again}"
    ),
    "insufficient_credit": (
        "this deployment's account at its model provider is out of credit: whoever runs this "
        "deployment adds to it, then {again}"
    ),
    "rate_limited": (
        "this deployment's model provider turned {its} calls away at the account's rate limit: "
        "{again} in a minute, with the account's limit raised if it recurs"
    ),
    "unreadable": (
        "the token this organization saved for the agent's connection could not be opened with "
        "this deployment's keys: an administrator sets it again (or whoever runs this "
        "deployment restores the key it was sealed with), then {again}"
    ),
}


class AccountRefused(Cut):
    """This deployment's own account or credential failed a remote call of work whose figures are
    an agent's (ADR-0029, point 4): its model provider, a party that is not the agent under
    evaluation, refused the key (`credential_unavailable`; `setting` names it), found its credit
    spent (`insufficient_credit`) or its rate limit reached (`rate_limited`); or, told apart
    before any call, a key of its settings is missing or no header can carry it
    (`credential_unavailable`, `MENDARI_AGENT_TOKEN`'s among them), or its keys could not open
    the token an organization saved for the agent's connection (`unreadable`). Never an answer of
    the agent's own service, which is the agent's. None says anything of the agent: nothing of
    the work is kept. A route answers `503` with no `Retry-After` (asked again soon, it fails the
    same until someone acts: the words say who), or, for a rate limit, `429` with one.

    A run that waits (`providers.base.Run.waits`) waits its account's rate limit out
    (`providers/pace.py`) and is refused so only where a wait did not fit: `turned` says which
    bound it was past, the provider's own time, which the `Retry-After` carries (a minute where
    it named none: providers count their limits by the minute), and what the account had
    answered. A run that does not wait has none (`turned` is None)."""

    def __init__(
        self,
        reason: AccountReason,
        setting: str | None = None,
        *,
        turned: TurnedAway | None = None,
    ):
        self.reason = reason
        self.setting = setting
        self.turned = turned
        self.status = 429 if reason == "rate_limited" else 503
        said = self.advice[0].upper() + self.advice[1:]
        super().__init__(
            f"{said}. The calls it had left were not made, and nothing of it was kept."
        )

    def advice_of(self, work: FigureWork) -> str:
        if self.turned is not None:
            return self.turned.said(work)
        setting = self.setting or "its key or token"
        return voiced(_ACCOUNT_ADVICE[self.reason], work, setting=setting)


class EvaluationCut(Unavailable):
    """An evaluation, or an evaluation job's slice, that the deployment cut short (ADR-0029,
    point 4), `cause` saying how (`Cut`): this process was told to stop, a daily count it keeps
    ran out, every connection to the services it calls was in use, its host refused what a
    connection needs, its own way out failed, or a service it calls on its own account refused
    that account. The calls it had left were not made, or were cut, and an evaluation counts a
    missing answer as wrong and a case that does not automate as no automated miss, so its
    report would read safer than the agent is: no report is saved (a job's slice keeps the cases
    it decided whole before the case it was cut at, and gives its claim back), and what its
    remote calls used is in the usage ledger
    (`calls_unkept` counts the calls whose usage the ledger could not keep either). A route
    answers as its cause does (`503`, or `429` for a count or a rate limit, with a `Retry-After`
    where asking again can work), and the security log says `eval.unrecorded` with the
    reason. `road` is what the road it was asked by adds, in a sentence of its own: only that
    road knows how many cases it asked at once, and what asking again does there.

    The same holds for every other figure computed from an agent's answers, each a run too
    (`work`: an agent's behaviour tests, a written evaluation's texts, a probe, a calibration's
    fit): the refusal names the work and says what keeping it would have said wrong.

    A job's slice (`work` "slice") is cut at the case under way: the cases it decided whole
    before that one are kept, and it says so in the job's own words (`said`: `slice_cut`).
    `paid_again`: that case had calls paid for, which advancing the job again pays for again,
    so the route answers with no `Retry-After` and nothing sends it again by itself (re-check
    8, R8-2)."""

    def __init__(
        self,
        cause: Cut,
        *,
        calls_unkept: int = 0,
        road: str | None = None,
        work: FigureWork = "evaluation",
        said: str | None = None,
        paid_again: bool = False,
    ):
        self.cause = cause
        self.reason: CutReason = cause.reason
        self.status = cause.status
        self.calls_unkept = calls_unkept
        self.work = work
        self.paid_again = paid_again
        spoken, advice = _FIGURE_WORK[work], cause.advice_of(work)
        super().__init__(
            said
            or f"{spoken.named} {spoken.was} cut short, so {spoken.nothing}: {spoken.wrong}. "
            f"{usage_said(calls_unkept, spoken.its)} {advice[0].upper()}{advice[1:]}."
            + (f" {road}" if road else "")
        )


def starts_over(work: FigureWork = "evaluation") -> str:
    """What every road that runs such work whole says of one its model account's rate limit
    cut, unless it has more to say (the evaluation route: `server/agent_routes.py`): true of
    the route, of `mendari eval` and of every other command, and never said to a job, which
    keeps what it decided."""
    return voiced(
        "Asked again, {they} start{s} over, and the calls the account answers then are paid "
        "for again.",
        work,
    )


def cut_refusal(
    refused: Unavailable,
    *,
    calls_unkept: int = 0,
    road: str | None = None,
    work: FigureWork = "evaluation",
    kept: str | None = None,
    said: str | None = None,
    paid_again: bool = False,
) -> Unavailable:
    """The refusal of work whose figures are an agent's, which the deployment cut short
    (`refused`: what marked its run, `providers.base.Run.cut_short`): `EvaluationUnrecorded` for
    a busy store, `EvaluationCut` for any other cut of the deployment's (`Cut`), else `refused`
    itself (a store that writes nothing). `calls_unkept`: the calls it made whose usage no ledger
    kept. `road` is said only of a run that waited for its model account and gave a wait up
    (`AccountRefused.turned`), by the road that asked for it (None: that asking again starts
    the work over, `starts_over`). `kept` is said whatever cut the work: what stays all the
    same. A job's slice says all of it in its own words instead (`said`, `slice_cut`), and
    whether advancing again pays again for calls already paid (`paid_again`)."""
    if isinstance(refused, StoreBusy):
        return EvaluationUnrecorded(
            refused.wait,
            calls_unkept=calls_unkept,
            work=work,
            kept=kept,
            said=said,
            paid_again=paid_again,
        )
    if isinstance(refused, Cut):
        waited = isinstance(refused, AccountRefused) and refused.turned is not None
        spoken = [road or starts_over(work)] if waited else []
        return EvaluationCut(
            refused,
            calls_unkept=calls_unkept,
            road=" ".join([*spoken, *([kept] if kept else [])]) or None,
            work=work,
            said=said,
            paid_again=paid_again,
        )
    return refused


def _cases(count: int) -> str:
    return "1 case" if count == 1 else f"{count} cases"


def slice_cut(
    refused: Unavailable,
    *,
    under_way: bool,
    paid: bool,
    kept: int,
    done: int,
    total: int,
    calls_unkept: int,
) -> str:
    """What a job's slice the deployment cut short says (`evals/store_jobs.py`; re-check 8,
    R8-2), in a person's words: where it was cut (at the case it was deciding, `under_way`, or
    before its next case), what cut it (`refused`: a busy store, or a `Cut` and its advice), the
    `kept` cases it decided whole before that and kept, whether the case under way had calls
    paid for (`paid`: advanced again, the job pays for them again, so nothing advances it by
    itself), what its calls used, and what the job keeps (`done` of `total`)."""
    busy = isinstance(refused, StoreBusy)
    if under_way:
        why = (
            "the database was busy, so a call that case needed was not made"
            if busy
            else "the deployment stopped a call that case needed"
        )
        said = [
            f"This slice of the job was cut short at the case it was deciding, which is not "
            f"kept: {why}, and its figures would count the calls it had left as answers that "
            "failed, which reads safer than the agent is."
        ]
    else:
        said = ["This slice of the job was cut short before its next case."]
    if kept:
        before = " before that one" if under_way else ""
        said.append(f"The {_cases(kept)} it decided{before} {'is' if kept == 1 else 'are'} kept.")
    elif under_way:
        said.append("It had decided no case before that one.")
    if under_way and paid:
        said.append(
            "That case had calls paid for: advanced again, the job decides it again from its "
            "first call and pays for those calls again, so nothing advances it by itself."
        )
    elif under_way:
        said.append("Nothing of that case was paid for.")
    said.append(usage_said(calls_unkept))
    if busy:
        said.append("Advance the job again in a moment.")
    else:
        advice = refused.advice_of("slice") if isinstance(refused, Cut) else ""
        if advice:
            said.append(f"{advice[0].upper()}{advice[1:]}.")
    said.append(
        f"The job keeps the {done} of {total} cases it has decided: advanced again, it goes on "
        "from them."
    )
    return " ".join(said)


def slice_unkept(
    *, decided: int, paid: bool, done: int, total: int, calls_unkept: int, uncertain: bool = False
) -> str:
    """What a job's slice says whose save could not complete (`evals/store_jobs.py`; re-check 8,
    R8-2): it decided `decided` cases whole and could not keep them, the database busy for as
    long as its time allowed; whether their calls were paid for (`paid`: advanced again, the job
    pays for them again, so nothing advances it by itself); what they used; what the job keeps
    (`done` of `total`)."""
    if uncertain:
        missing = f" {usage_said(calls_unkept)}" if calls_unkept else ""
        return (
            f"A decision ended without a complete usage report.{missing} "
            f"The job has kept {done} of {total} cases. Advancing again may repeat paid work. "
            "Check the job and confirm before trying again."
        )
    them, their = ("it", "its") if decided == 1 else ("them", "their")
    cases = "that case" if decided == 1 else "those cases"
    said = [
        f"This slice of the job decided {_cases(decided)} and could not keep {them}: the "
        f"database was busy while it saved {them}, for as long as its time allowed.",
        usage_said(calls_unkept),
    ]
    if paid:
        said.append(
            f"{their.capitalize()} calls were paid for: advanced again, the job decides {cases} "
            f"again and pays for {their} calls again, so nothing advances it by itself."
        )
    else:
        said.append(f"Nothing of {them} was paid for: advance the job again in a moment.")
    said.append(
        f"The job keeps the {done} of {total} cases it has decided: advanced again, it goes on "
        "from them."
    )
    return " ".join(said)


def job_waits(turned: TurnedAway, *, done: int, total: int) -> str:
    """What a job that waits at its model account's rate limit says of itself, in a person's
    words: the provider turned its next case's first call away (`turned`), nothing was paid for
    that case, the job keeps the `done` of `total` cases it has decided, and when to advance it
    again. One sentence by either road: `JobWaiting`'s, for a slice that kept no case, and the
    answer of a slice that kept some, beside the job's progress (`server/store_routes.py`)."""
    named = turned.named_s
    said = "" if named is None else f" and said to ask again in {span(named)}"
    return (
        "This job is waiting at this deployment's model account's rate limit: the provider "
        f"turned its next case's first call away{said}. Nothing was paid for that case, and "
        f"the job keeps the {done} of {total} cases it has decided. Advance it again in "
        f"{span(named) if named else 'a minute'}: it goes on from there."
    )


def job_held(
    *, done: int, total: int, claim_s: float | None, again_s: float, lost: int | None = None
) -> str:
    """What a job left to another call says to the call that asked for it, in a person's words
    (`evals/store_jobs.py` `_left_to`; re-check 6, R6-1): what this call did, who holds the
    slice and until when at the latest (`claim_s`: None where the call that took it has ended
    it since), what the job keeps, and when to advance it again (`again_s`:
    `server/store_routes.py` `HELD_RETRY_S`). What this call did is said as it was (re-check 7,
    n1): `lost` None, its first look found the slice held and it did nothing; else it took the
    slice and lost it, having decided `lost` cases it could not keep (their calls made, paid
    for and counted, and made again as the job goes on), or none."""
    keeps = f"The job keeps the {done} of {total} cases it has decided."
    if claim_s is None:
        taken = "another call took the slice meanwhile, and has ended it since"
        again = "Advance it again: the slice is free."
    else:
        taken = (
            "another call took the slice meanwhile, and that call's claim ends in "
            f"{span(claim_s)} at the latest"
        )
        again = f"Advance it again in {span(again_s)}: it goes on once the slice is free."
    if lost is None:
        return (
            "Another call holds this job's slice, so this one did nothing: it is running the "
            "slice now, or ended without giving it back, and its claim ends in "
            f"{span(claim_s or 0.0)} at the latest. {keeps} {again}"
        )
    if not lost:
        return f"This call took the job's slice and decided no case: {taken}. {keeps} {again}"
    cases, them = ("case", "it") if lost == 1 else ("cases", "them")
    return (
        f"This call decided {lost} {cases} of the job and could not keep {them}: its slice ran "
        f"past its claim, and {taken}. What their calls used is counted, and those cases are "
        f"decided again, their calls paid for again, as the job goes on. {keeps} {again}"
    )


def job_short(
    *,
    done: int,
    total: int,
    case_s: float,
    again_s: float,
    ran_out: bool = False,
    kept: int = 0,
) -> str:
    """What a job's slice that had not the time for its next case says (`evals/store_jobs.py`
    `_Slice.short_s`): what it read first left less of its time than one case may take with its
    first waits and the slice's last steps (`case_s`), so it started none (re-check 7, R7-1); or
    (`ran_out`) its time ran out while its next case waited for the database, before any call of
    that case was made, after it kept `kept` cases (re-check 8, R8-1). Either way nothing of
    that case was decided or paid for; the job keeps what it decided, and goes on when advanced
    again."""
    if ran_out:
        took = (
            f"This call's slice kept {_cases(kept)}, and its"
            if kept
            else "This call took the job's slice, and its"
        )
        return (
            f"{took} time ran out while its next case waited for the database, before any call "
            "of that case was made (the database was slow to answer, and a slice is one "
            "request). Nothing of that case was decided or paid for, and the slice is free "
            f"again. The job keeps the {done} of {total} cases it has decided. Advance it again "
            f"in {span(again_s)}: it goes on from them."
        )
    return (
        "This call took the job's slice and started no case: a case may take "
        f"{span(case_s)} with its first waits and the slice's last steps, and what the slice "
        "read first had left it less of its time than that (the server, or its database, was "
        "slow to answer). Nothing was decided or paid for, and the slice is free again. The job "
        f"keeps the {done} of {total} cases it has decided. Advance it again in "
        f"{span(again_s)}: it goes on from them."
    )


class JobWaiting(Unavailable):
    """An evaluation job's slice that ended at this deployment's own model account's rate limit
    with nothing of its own to keep (ADR-0029, point 4; `evals/store_jobs.py`): the provider
    turned away the first call of the job's next case, with a wait the slice has not the time
    left for, before any call of that case was answered. Nothing was paid for and nothing is
    lost: the cases the job decided before are kept, and advanced again once the provider's time
    has passed, the job goes on from there. A route answers `429` with that time as
    `Retry-After` (a minute where the provider named none), and the console waits it out and
    advances the job again."""

    status = 429

    def __init__(self, turned: TurnedAway, *, done: int, total: int):
        self.turned = turned
        super().__init__(job_waits(turned, done=done, total=total))


class JobCaseUnfinished(Unavailable):
    """An evaluation job's slice that dropped a case it had paid calls for (ADR-0029, point 4;
    `evals/store_jobs.py`): a wait part-way through the case that the slice could not make, or
    that its own time ended.

    Most often this deployment's own model account's rate limit turned a call away (`turned`).
    `why` says which bound the wait was past: the provider named a time longer than a run waits
    for one refusal (`refusal`: a limit counted by the hour or the day); the waits the slice
    made past its first 20 s, with this one, pass what a request waits in all (`patience`); or
    the case, this wait made, would end past the slice's own time, which its claim on the job
    covers (`time`: a slice is one request, and a case may take its agent's whole deadline
    after the wait). A route answers it `429`.

    Or (`turned` None, `why` "time") the slice's own time ran out while the case waited for the
    database (`core/db.py` `OutOfTime`): not a busy store, whose own bound had not run out, and
    not the account's. A route answers it `503` (re-check 8, R8-1).

    The calls the case had made are in the usage ledger (`calls_unkept` counts those it could
    not keep either) and the case is not kept; the cases decided before it are. Advanced again,
    the job decides that case again from its first call and pays for those calls again: so a
    route answers with no `Retry-After`, the provider's time in its words, and nothing advances
    the job again by itself: a person decides to. `kept` is how many cases this slice kept: with
    none, and the slice's patience or its time spent at the account's limit, one case of the
    job makes more calls than the account answers in the time a slice may wait, and advancing
    again would pay the same and stop at the same place. `slice_s` is a slice's own time
    (`store_jobs.SLICE_REQUEST_S`). `command`: the job runs an agent this deployment serves
    from disk, which `mendari eval` can run too."""

    status = 429
    paid_again: bool = True

    def __init__(
        self,
        turned: TurnedAway | None,
        *,
        done: int,
        total: int,
        kept: int,
        why: Literal["refusal", "patience", "time"],
        patience_s: float,
        slice_s: float,
        calls_unkept: int = 0,
        command: bool = False,
    ):
        self.turned = turned
        self.kept = kept
        self.why = why
        self.calls_unkept = calls_unkept
        if turned is None:
            # The slice's own time, at a wait on its database (`OutOfTime`).
            self.status = 503
            kept_said = (
                f"The {_cases(kept)} this slice decided before it "
                f"{'is' if kept == 1 else 'are'} kept."
                if kept
                else "This slice had decided no case before it."
            )
            super().__init__(
                "This job could not finish a case: the slice's own time ran out while the case "
                f"waited for the database part-way through it (a slice is one request, of "
                f"{span(slice_s)}, and the database did not answer in what was left of it). The "
                f"case is not kept. {kept_said} {usage_said(calls_unkept)} Advanced again, the "
                "job decides that case again from its first call and pays for those calls "
                "again, so nothing advances it by itself. The job keeps the "
                f"{done} of {total} cases it has decided. Advance it again when the database "
                "answers in time: waits for the model account part-way through a case use up a "
                "slice's time too, and a shorter decision deadline "
                "(`MENDARI_DECISION_DEADLINE_S`) leaves a slice more of its time to wait in."
            )
            return
        named = turned.named_s
        said = "" if named is None else f" and said to ask again in {span(named)}"
        limit = "the account's limit"
        if why == "refusal":
            waits = (
                f"a slice waits no more than {span(turned.bound_s)} for one refusal, what a "
                "limit counted by the minute can name"
            )
            to_do = (
                "That is a limit counted by the hour or the day: advance the job again once it "
                f"allows, or raise {limit}."
            )
        else:
            if why == "time":
                waits = (
                    f"a slice is one request, of {span(slice_s)}, and the case, this wait made, "
                    "would have run past it with its agent's deadline still to come"
                )
                to_do = (
                    f"Advance it again once {limit} allows, or raise the limit: a shorter "
                    "decision deadline (`MENDARI_DECISION_DEADLINE_S`) leaves a slice more of "
                    "its time to wait in."
                )
            else:
                waits = (
                    "a slice waits for the account part-way through a case no more than "
                    f"{span(patience_s)} in all"
                )
                to_do = f"Advance it again once {limit} allows, or raise the limit."
            if not kept:
                elsewhere = (
                    ", or evaluate with `mendari eval`, which waits as long as a limit counted "
                    "by the minute takes"
                    if command
                    else ""
                )
                shorter = (
                    ", or set a shorter decision deadline (`MENDARI_DECISION_DEADLINE_S`)"
                    if why == "time"
                    else ""
                )
                to_do = (
                    "This slice kept no case: one case of this job makes more calls than the "
                    "account answers in the time a slice may wait, so advancing it again would "
                    f"pay for the same calls and stop at the same place. Raise {limit}"
                    f"{shorter}{elsewhere}."
                )
        super().__init__(
            "This job could not finish a case at this deployment's model account's rate limit: "
            f"the provider turned a call away part-way through it{said}, and {waits}. The case "
            f"is not kept. {usage_said(calls_unkept)} Advanced again, the job decides that case "
            "again from its first call and pays for those calls again, so nothing advances it "
            f"by itself. The job keeps the {done} of {total} cases it has decided. {to_do}"
        )


class JobPaused(Unavailable):
    """An evaluation job paused because an earlier slice dropped a case with paid calls (or
    could not save its paid cases; re-check 9, R9-1). Every advance without `pay_again=True`
    (a held caller's own ask, a second window, a reload, a resend) answers the stored refusal
    with its exact HTTP status, error code, words, `paid_again: true`, and no `Retry-After`,
    deciding nothing and leaving the pause marker in place."""

    paid_again: bool = True

    def __init__(self, message: str, *, status: int, error: str):
        self.status = status
        self.error = error
        super().__init__(message)


class LookupUnavailable(Unavailable):
    """An address's name could not be looked up now, where a connection to it is set (ADR-0029,
    point 4; `providers/reach.py` `check_public`): every lookup this process may make at once
    was under way, or its resolver did not answer in time, or said to try again. Not a verdict on
    the address, which may well be one: a route answers `503` with a `Retry-After`."""

    def __init__(self) -> None:
        super().__init__(
            "This server could not look the address's name up now: its lookups were all under "
            "way, or its resolver did not answer in time. Nothing was changed: try again in a "
            "moment."
        )


class Overloaded(Unavailable):
    """This process runs as much work that calls a model as it may at once (ADR-0029,
    `server/capacity.py`), or the caller's organization holds its share of it: refused at once,
    before the rate limit and the daily cap, so that it spends neither. Not queued: the caller
    tries again, here or elsewhere (a `503` with a `Retry-After`)."""

    def __init__(self) -> None:
        super().__init__(
            "This server is running as many decisions at once as it can: nothing was done, "
            "and nothing of your rate or your day was spent. Try again in a moment."
        )


class ChainHeadUnreadable(Unavailable):
    """The newest event of a chain (`table`, `seq`) holds a time that cannot be compared with
    the database's own: it is not a time, or it has no offset (`why`). Only an altered database
    holds such a row. Each event is stamped no earlier than the one before it (ADR-0031), so
    none can be chained after that row: every chained write raises this, having written nothing,
    until the row is set right. It says which row and never what the row holds."""

    def __init__(self, table: str, seq: int, why: str):
        self.table, self.seq, self.why = table, seq, why
        super().__init__(
            f"The newest event of {table} (seq {seq}) holds a time that {why}, so no event can "
            "be chained after it: nothing was written. Only an altered database holds such a "
            "row: verify the chain, and restore the row or the database from a backup."
        )


class ChainWriteDiverged(RuntimeError):
    """A write sent as the last step of a session (`core/db.py` `Session.commit_with`, ADR-0038)
    wrote other row counts than the ones its session expected from what it read, and was
    rolled back before `COMMIT`: an invariant broken elsewhere (a read under the chain's lock
    that missed a row, a row changed by a transaction the locks did not exclude). A bug, so a
    `500`, never retried. It names the writes' tables and their counts, never a value."""

    def __init__(self, counts: str):
        self.counts = counts
        super().__init__(f"a write's row counts were not the ones expected: {counts}")


class ChainWriteRefused(RuntimeError):
    """A write conditioned on a refusal's predicate (`core/db.py` `Refusal`, ADR-0038 point 2)
    found it false: every write conditioned on it wrote nothing, and the write was rolled back
    before `COMMIT`, nothing kept. `fact` names the predicate (`stop`, `phi`, `epoch`,
    `head_time`), which the caller answers as its own refusal."""

    def __init__(self, fact: str):
        self.fact = fact
        super().__init__(f"the write was refused by its predicate {fact!r}: nothing was kept")


class WritesRefused(Unavailable):
    """This process writes nothing to the store's database (ADR-0028), and says why: its schema
    is older than this release's and nobody told this process to migrate it (`NotMigrated`), or
    a newer release migrated it under this process (`WriterFenced`). Every write raises it. A
    read answers only where it writes nothing: with sign-in on, signing in, a session's refresh
    and a rate-limit bucket are writes, and so is an agent's first use in a process (its
    deployment's record), so most requests answer `503` then; in open mode with the rate
    limits off, reads answer. The server answers a write with a `503`, a scheduled job with a
    `503` before any work, and readiness with `code`: the state is read there and in the log."""

    code = "refused"


class NotMigrated(WritesRefused):
    """The store's database holds an older schema, and this process was not told to migrate it
    (`mendari migrate` does, no server does): it reads what that schema holds and writes
    nothing, not even a table this release would add."""

    code = "not_migrated"

    def __init__(self, store: str, found: int, current: int):
        self.store, self.found, self.current = store, found, current
        super().__init__(
            f"This database's {store} schema is /{found}, older than this release's "
            f"/{current}: it is open to read only, and nothing is written to it. Stop every "
            "engine of an older release that serves it, then run `mendari migrate --db "
            "<the database>` with this release (docs/operations/upgrades.md)."
        )


class WriterFenced(WritesRefused):
    """A newer release migrated the database under this process, and its chain's table now takes
    only that release's writer: met when the database refused a chained write, or when a read
    of the mark found the newer one (readiness, a scheduled job's first read). Nothing more is
    written from here; the process keeps running, reading what writes nothing, and does not exit
    (a restart would meet the newer schema at open)."""

    code = "fenced"

    def __init__(self, store: str):
        self.store = store
        super().__init__(
            f"A newer Mendari migrated this database's {store} schema under this process, and "
            "the database refuses what it writes: nothing more is written from here. Run the "
            "release that migrated it (docs/operations/upgrades.md)."
        )


class ErasuresUnproven(MendariError):
    """Which erasures a restored store lacks cannot be established from the database given
    (ADR-0042): `unknown`, the two are not one store's history, or `incomplete`, they disagree on
    an item. Never read as "nothing was erased"."""

    def __init__(self, code: Literal["unknown", "incomplete"], message: str):
        self.code = f"erasures_{code}"
        super().__init__(message)


class JournalUnreachable(Unavailable):
    """The recovery journal did not take an erasure's intent (ADR-0042), so nothing was erased:
    its custodian did not answer, or what it holds is not this deployment's. `detail` is for the
    log and the command line; it names no address and no credential. `why`: `unreachable`, or
    `token` (it answers, and refuses ours), or `contended` (others were always first)."""

    code = "erasure_not_recorded"

    def __init__(self, detail: str, why: str = "unreachable"):
        self.detail, self.why = detail, why
        super().__init__(
            "The erasure was not made: the recovery journal, which keeps it past a restore, "
            f"could not record it first ({detail}). Nothing was erased. Try again once it can."
        )


class ErasureUnconfirmed(Unavailable):
    """An erasure was made and chained, and the recovery journal did not take its confirmation.
    Its intent is there, so a restore makes it again; the confirmation is finished later
    (`core/recovery/lane.py` `settle`). Not to be sent again: it is done."""

    code = "committed_unconfirmed"

    def __init__(self, operation: str):
        self.operation = operation
        super().__init__(
            "The erasure was made, and the recovery journal has not confirmed it yet (operation "
            f"{operation}). It is confirmed on its own once the journal answers: do not send it "
            "again."
        )


class ErasuresWaiting(Unavailable):
    """The store answers nothing (ADR-0042): a restore may have brought back what was erased
    since its backup (`erasures_pending`), or whether it did cannot be established
    (`erasures_unknown`). Lifts once the erasures are made again, or a person acknowledges."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(
            "This deployment is refusing requests: its database may hold what was erased after "
            f"the backup it was restored from ({code}). An operator runs mendari recovery "
            "erasures."
        )
