# SPDX-License-Identifier: Apache-2.0
"""The closed, text-free input to offline policy evaluation (ADR-0040)."""

from __future__ import annotations

import json
import re
from itertools import accumulate
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from mendari.core import replay_arithmetic as math64
from mendari.core import workflow_runs
from mendari.core.actions import Disposition, Reason
from mendari.core.canonical import text_keyed
from mendari.core.nesting import text_too_deep
from mendari.core.spec import MAX_ACTIONS, RiskLevel
from mendari.providers.signals import KINDS, CapKind

FORMAT = "mendari.policy-replay/1"
POLICY = "mendari.policy/1"
RECORD = "mendari.decision-record/2"
MAX_BYTES = 1_048_576
MAX_RECORD = 32 * MAX_BYTES
MAX_VALUES = 100_000
MAX_DEPTH = 16
# Who wrote the member: every version a release can be tagged with (`scripts/check_release.py`),
# and nothing else. It is provenance, never a gate: what a reader supports is decided by the
# format, the policy, the arithmetic and the manifest's spec, and a change of meaning raises one
# of those.
ENGINE = r"^[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)[0-9]+)?$"
_ATOM = re.compile(r"true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
# What `_parsed` reads of a member's text outside its strings: its brackets, as steps of depth.
_NOT_BRACKETS = bytes(sorted(set(range(256)) - set(b"[]{}")))
# An opening bracket as +1 and a closing one as -1 (a byte read as signed).
_STEPS = bytes.maketrans(b"[{]}", b"\x01\x01\xff\xff")
# What canonical JSON writes outside its strings but `NaN` and `Infinity`, which `_ATOM` refuses.
_LEXICON = b"[]{},:0123456789+-.eEtruefalsn"

Ordinal = Annotated[int, Field(ge=0, le=16_383)]
Index = Annotated[int, Field(ge=0, le=255)]
Count = Annotated[int, Field(ge=0, le=100_000)]
Number = Annotated[str, Field(pattern=r"^[a-f0-9]{16}$")]
Priority = Literal["routine", "urgent", "asap", "stat"]
Outcome = Literal["BLOCK", "HUMAN_REVIEW", "AUTO", "ABSTAIN"]
Effect = Literal["read", "draft", "write", "contact", "order"]
Branch = Literal["policy", "refused", "unreadable"]


class Unsupported(ValueError):
    """The installed evaluator has no revision for this document."""


class Unavailable(ValueError):
    """A valid omission explicitly reported by the original writer."""


class Outside(ValueError):
    """A whole text whose record is past a limit of this reader's, its member (if it holds one)
    within its own. The message is the first limit met: `depth`, `values` or `unicode`."""


class Record(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, hide_input_in_errors=True, allow_inf_nan=False
    )


class Condition(Record):
    question: Index
    labels: list[Index]
    min_confidence: Number
    min_probability: Number | None
    min_score: Number | None
    max_score: Number | None
    order: list[Index]
    mass: Number | None
    outcome: Outcome
    recommendation: Index | None
    priority: Priority | None


class Label(Record):
    label: Index
    allow_auto: bool
    threshold: Number | None


class Probability(Record):
    label: Index
    p: Number


class Answer(Record):
    question: Index
    label: Index
    confidence: Number
    score: Number | None
    probabilities: list[Probability]


class Failure(Record):
    question: Index
    category: Literal["unavailable", "timeout", "invalid", "quota", "other"]


class Variant(Record):
    slot: Index
    allowed: list[Ordinal]
    running: Ordinal | None


class Proposal(Record):
    action: Annotated[int, Field(ge=0, lt=MAX_ACTIONS)] | None
    effect: Effect | None
    allow_auto: bool
    refusal: Literal["undeclared", "invalid_arguments", "composite_member"] | None
    disputed: bool
    free_text: bool


class Upstream(Record):
    position: Index
    prefix: Index | None = None
    state: Literal["settled", "waits", "blocked"]
    version: Literal["same", "other"]


class Override(Record):
    source: Literal["fixed", "stored", "external"]
    allow_auto: bool


class Cap(Record):
    kind: CapKind
    group: Ordinal


class Evaluation(Record):
    primary: Index
    risk: Annotated[int, Field(ge=0, le=4)]
    questions: Annotated[
        list[Annotated[int, Field(ge=2, le=255)]], Field(min_length=1, max_length=256)
    ]
    labels: list[Label]
    review: Number
    auto: Number
    rules: Annotated[list[Condition], Field(max_length=512)]
    answers: list[Answer]
    failures: list[Failure]
    variants: Annotated[list[Variant], Field(max_length=256)]
    governance: Override | None
    holds: list[Literal["operator", "unavailable"]]
    origin: list[Literal["unapproved", "unavailable", "withdrawn", "untrusted", "unknown"]]
    quota: bool
    translated: list[Ordinal]
    canned: bool
    caps: Annotated[list[Cap], Field(max_length=2048)]
    proposals: Annotated[list[Proposal], Field(max_length=512)]


class Facts(Record):
    shadow: bool
    priority: Priority
    fallback: bool
    rejections: Count
    unreadable: Count
    limits: list[Ordinal]
    upstream: Annotated[list[Upstream], Field(max_length=199)]
    after: Annotated[list[Index], Field(max_length=16)]
    declares_actions: bool
    outputs: Annotated[list[Index], Field(max_length=8)]
    evaluation: Evaluation | None


class Step(Record):
    code: Literal[
        "rule",
        "absent",
        "below_review",
        "auto",
        "review",
        "unapproved_block",
        "translated_block",
        "limited_block",
        "canned_block",
        "recommendation",
        "label",
        "provider",
        "variant",
        "governance",
        "risk",
        "translated",
        "limit",
        "canned",
        "hold",
        "calibration_cap",
        "repeat_cap",
        "check_cap",
        "action_invalid",
        "action_undeclared",
        "action_composite",
        "action_disabled",
        "action_effect",
        "action_free_text",
        "workflow_waits",
        "workflow_blocked",
        "workflow_other",
        "workflow_waits_more",
        "workflow_blocked_more",
        "workflow_other_more",
        "refused",
        "unreadable",
    ]
    at: Ordinal | None
    changed: bool = False
    causes: Annotated[
        list[
            Literal[
                "quota",
                "origin_unapproved",
                "origin_unavailable",
                "origin_withdrawn",
                "origin_untrusted",
                "origin_unknown",
                "operator",
                "unavailable",
                "shadow",
            ]
        ],
        Field(max_length=9),
    ] = Field(default_factory=list)


class Output(Record):
    output: Index
    state: Literal["held", "not_released"]


class Action(Record):
    position: Ordinal
    disposition: Disposition
    reason: Reason
    check: Literal["online", "offline"] | None


class Observed(Record):
    outcome: Outcome
    recommendation: Index | None
    priority: Priority
    rule: Ordinal | None
    fallback: bool
    held_from: Outcome | None
    review: Literal["pending", "not_required"]
    reasons: Annotated[list[Step], Field(max_length=4096)]
    outputs: Annotated[list[Output], Field(max_length=8)]
    actions: Annotated[list[Action], Field(max_length=512)] | None


class Binding(Record):
    """References for names already present in a record, in sorted name order."""

    question: Index
    labels: Annotated[list[Index], Field(max_length=255)]


class Bindings(Record):
    questions: Annotated[list[Binding], Field(max_length=256)]
    outputs: Annotated[list[Index], Field(max_length=8)]


class Member(Record):
    format: Literal["mendari.policy-replay/1"]
    policy: Literal["mendari.policy/1"]
    engine: Annotated[str, Field(max_length=32, pattern=ENGINE)]
    arithmetic: Literal["left64/1", "compensated64/1"]
    spec: Literal["0.4"]
    agent_digest: Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
    branch: Branch
    facts: Facts
    observed: Observed
    bindings: Bindings | None = None


class Omitted(Record):
    format: Literal["mendari.policy-replay/1"]
    branch: Literal["unavailable"]
    code: Literal["bounds", "no_basis"]


def schema() -> dict[str, Any]:
    """Wire structure. Aggregate sizes, equality references and arithmetic need the reader."""
    result = TypeAdapter(Member | Omitted).json_schema()
    result["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    return result


class AgentRef(Record):
    id: str
    version: str
    digest: Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]


class Shadow(Record):
    held_from: Outcome


class Usage(Record):
    input_tokens: Annotated[int, Field(ge=0)]
    output_tokens: Annotated[int, Field(ge=0)]


class Provider(Record):
    slot: str
    variant: str
    type: str
    model: str | None


class DisplayAnswer(Record):
    label: str
    confidence: Annotated[float, Field(ge=0, le=1)]
    probabilities: dict[str, Annotated[float, Field(ge=0, le=1)]]
    provider: Provider
    evidence: list[str]
    value: float | None = None

    def agrees(self, answer: Answer, labels: dict[str, int]) -> bool:
        probabilities = {v.label: _shown(v.p) for v in answer.probabilities}
        shown = {labels[key]: value for key, value in self.probabilities.items()}
        return (
            labels[self.label] == answer.label
            and self.confidence == _shown(answer.confidence)
            and shown == probabilities
            and ("value" in self.model_fields_set) == (answer.score is not None)
            and self.value == (None if answer.score is None else _shown(answer.score))
        )


def _shown(number: str) -> float:
    return round(math64.real(number), 6)


class Previous(Record):
    id: str
    state: Literal["settled", "waits", "blocked"]
    version: Literal["same", "other"]


class Link(Record):
    id: str
    after: Annotated[list[str], Field(min_length=1, max_length=16)]
    upstream: Annotated[list[Previous], Field(min_length=1, max_length=199)]

    def agrees(self, facts: Facts, current_id: str) -> bool:
        names = [entry.id for entry in self.upstream]
        _unique(names)
        if (
            self.id != names[0]
            or not workflow_runs.DECISION_ID.fullmatch(current_id)
            or current_id in names
        ):
            return False
        if any(not workflow_runs.DECISION_ID.fullmatch(name) for name in names):
            return False
        if len(self.upstream) != len(facts.upstream):
            return False
        if self.after != [names[position] for position in facts.after]:
            return False
        prefixes: dict[str, int] = {}
        for i, (old, current) in enumerate(zip(self.upstream, facts.upstream, strict=True)):
            first = prefixes.setdefault(old.id[:8], i)
            if (
                first != (i if current.prefix is None else current.prefix)
                or old.state != current.state
                or old.version != current.version
            ):
                return False
        return True


class StoredOverride(Record):
    approved_by: str
    reference: str
    allow_auto: bool


class Stored(Record):
    """Outer envelope only. Its application values are never used to execute a policy."""

    record_format: Literal["mendari.decision-record/2"]
    policy_replay: dict[str, Any]
    id: str
    created_at: str
    agent: AgentRef
    outcome: Outcome
    recommendation: str | None
    priority: Priority
    confidence: float | None
    primary: str
    answers: dict[str, DisplayAnswer]
    reasons: list[str]
    rule: str | None
    fallback: str | None
    errors: dict[str, str]
    latency_ms: float
    cost_usd: float | None
    usage: Usage
    input_hash: str
    governance: StoredOverride | None
    input_issues: list[dict[str, Any]]
    data_coverage: dict[str, Any] | None
    site_codes: dict[str, str] | None
    ehr_declaration: dict[str, str] | None
    input: dict[str, Any] | None
    promotion: str | None = None
    written: dict[str, dict[Literal["state"], Literal["held", "not_released"]]] | None = None
    workflow_run: Link | None = None
    shadow: Shadow | None = None

    def agrees(self, member: Member) -> bool:
        """Check common fields without inferring names absent from a detached projection."""
        observed = member.observed
        return (
            self.agent.digest == member.agent_digest
            and self.outcome == observed.outcome
            and self.priority == observed.priority
            and (self.rule is None) == (observed.rule is None)
            and (self.recommendation is None) == (observed.recommendation is None)
            and (self.fallback is not None) == observed.fallback
            and (self.shadow is not None) == member.facts.shadow
            and (self.shadow.held_from if self.shadow is not None else None) == observed.held_from
            and (self.workflow_run is not None) == bool(member.facts.upstream)
            and (self.workflow_run is None or self.workflow_run.agrees(member.facts, self.id))
            and self._answers_agree(member)
        )

    def _answers_agree(self, member: Member) -> bool:
        policy, bindings = member.facts.evaluation, member.bindings
        if self.governance is not None and (
            not self.governance.approved_by.strip() or not self.governance.reference.strip()
        ):
            return False
        if policy is None:
            return (
                not self.answers
                and not self.errors
                and not self.written
                and self.confidence is None
            )
        if self.governance is None:
            if policy.governance is not None:
                return False
        elif (
            policy.governance is None
            or self.governance.allow_auto is not policy.governance.allow_auto
        ):
            return False
        if bindings is None:
            return False
        primary = self.answers.get(self.primary)
        if self.confidence != (None if primary is None else primary.confidence):
            return False
        names = sorted({self.primary, *self.answers, *self.errors})
        if len(names) != len(bindings.questions):
            return False
        answers = {a.question: a for a in policy.answers}
        failures = {f.question for f in policy.failures}
        if len(self.answers) != len(answers) or len(self.errors) != len(failures):
            return False
        for name, binding in zip(names, bindings.questions, strict=True):
            pos = binding.question
            if (name == self.primary) != (pos == policy.primary):
                return False
            if (name in self.errors) != (pos in failures):
                return False
            displayed = self.answers.get(name)
            if (displayed is not None) != (pos in answers):
                return False
            labels: set[str] = set()
            if displayed is not None:
                labels = {displayed.label, *displayed.probabilities}
            if pos == policy.primary and self.recommendation is not None:
                labels.add(self.recommendation)
            if len(labels) != len(binding.labels):
                return False
            bound = dict(zip(sorted(labels), binding.labels, strict=True))
            if displayed is not None and not displayed.agrees(answers[pos], bound):
                return False
            if (
                pos == policy.primary
                and self.recommendation is not None
                and bound[self.recommendation] != member.observed.recommendation
            ):
                return False
        written = self.written or {}
        if len(written) != len(bindings.outputs):
            return False
        states = {item.output: item.state for item in member.observed.outputs}
        return all(
            written[name] == {"state": states.get(index)}
            for name, index in zip(sorted(written), bindings.outputs, strict=True)
        )


def _unique(values: list[Any]) -> None:
    if len(values) != len(set(values)):
        raise ValueError("duplicate")


def _question(policy: Evaluation, question: int) -> int:
    if question >= len(policy.questions):
        raise ValueError("question")
    return policy.questions[question]


def _constraints(data: Member) -> None:
    facts, observed = data.facts, data.observed
    expected = "refused" if facts.rejections else "unreadable" if facts.unreadable else "policy"
    if data.branch != expected or (facts.evaluation is None) != (expected != "policy"):
        raise ValueError("branch")
    _unique(facts.limits)
    _unique(facts.outputs)
    _unique(facts.after)
    _unique([x.position for x in facts.upstream])
    for pos, upstream in enumerate(facts.upstream):
        if pos != upstream.position:
            raise ValueError("upstream order")
        if upstream.prefix is not None and (
            upstream.prefix > pos
            or facts.upstream[upstream.prefix].prefix not in (None, upstream.prefix)
        ):
            raise ValueError("upstream prefix")
    if bool(facts.after) != bool(facts.upstream) or not set(facts.after) <= {
        x.position for x in facts.upstream
    }:
        raise ValueError("after")
    # The ancestry is topologically ordered. Its final element has no
    # descendant in the list, so the current decision must name it directly.
    if facts.upstream and len(facts.upstream) - 1 not in facts.after:
        raise ValueError("unlinked ancestor")
    if any(p >= 8 for p in facts.outputs) or len(facts.limits) > 2048:
        raise ValueError("limits")
    _unique([x.output for x in observed.outputs])
    if observed.actions is not None and any(
        action.position != i for i, action in enumerate(observed.actions)
    ):
        raise ValueError("action order")
    policy = facts.evaluation
    if policy is None:
        if (
            data.bindings is not None
            or facts.outputs
            or observed.rule is not None
            or observed.recommendation is not None
        ):
            raise ValueError("no policy")
        return
    primary = _question(policy, policy.primary)
    if data.bindings is not None:
        _unique([item.question for item in data.bindings.questions])
        _unique(data.bindings.outputs)
        if set(data.bindings.outputs) != set(facts.outputs):
            raise ValueError("output binding")
        visible = {policy.primary: set[int]()}
        if observed.recommendation is not None:
            visible[policy.primary].add(observed.recommendation)
        for failure in policy.failures:
            visible.setdefault(failure.question, set())
        for answer in policy.answers:
            shown = visible.setdefault(answer.question, set())
            shown.add(answer.label)
            shown.update(point.label for point in answer.probabilities)
        if set(visible) != {item.question for item in data.bindings.questions}:
            raise ValueError("question binding")
        for binding in data.bindings.questions:
            size = _question(policy, binding.question)
            _unique(binding.labels)
            if set(binding.labels) != visible[binding.question] or any(
                index >= size for index in binding.labels
            ):
                raise ValueError("label binding")
    if (
        sum(policy.questions) > 16_384
        or sum(len(r.labels) for r in policy.rules) > 8192
        or sum(len(slot.allowed) for slot in policy.variants) > 4096
        or len(policy.translated) + len(facts.limits) + len(policy.caps) > 2048
    ):
        raise ValueError("limit")
    if observed.rule is not None and observed.rule >= len(policy.rules):
        raise ValueError("rule")
    if observed.recommendation is not None and observed.recommendation >= primary:
        raise ValueError("recommendation")
    for names in (policy.holds, policy.origin, policy.translated):
        _unique(list(names))
    _unique([lp.label for lp in policy.labels])
    _unique([item.question for item in policy.answers])
    _unique([failure.question for failure in policy.failures])
    _unique([slot.slot for slot in policy.variants])
    _unique([(cap.kind, cap.group) for cap in policy.caps])
    order = [KINDS.index(cap.kind) for cap in policy.caps]
    if order != sorted(order):
        raise ValueError("cap order")
    review = math64.probability(policy.review)
    if review > math64.probability(policy.auto):
        raise ValueError("threshold")
    for lp in policy.labels:
        if lp.label >= primary or (
            lp.threshold is not None and math64.probability(lp.threshold) < review
        ):
            raise ValueError("label")
    for failure in policy.failures:
        _question(policy, failure.question)
    for slot in policy.variants:
        if not slot.allowed:
            raise ValueError("variants")
    declarations: dict[int, tuple[str, bool, bool]] = {}
    for item in policy.proposals:
        if item.action is None:
            if item.effect is not None or item.refusal not in ("undeclared", "composite_member"):
                raise ValueError("undeclared")
        else:
            if not facts.declares_actions or item.effect is None or item.refusal == "undeclared":
                raise ValueError("declaration")
            shape = item.effect, item.allow_auto, item.free_text
            if declarations.setdefault(item.action, shape) != shape:
                raise ValueError("inconsistent action")
    vectors = {}
    for answer in policy.answers:
        size = _question(policy, answer.question)
        math64.probability(answer.confidence)
        if answer.score is not None:
            math64.real(answer.score)
        _unique([p.label for p in answer.probabilities])
        if answer.label >= size or any(p.label >= size for p in answer.probabilities):
            raise ValueError("answer")
        vectors[answer.question] = {p.label: math64.probability(p.p) for p in answer.probabilities}
    for r in policy.rules:
        size = _question(policy, r.question)
        if r.outcome == "AUTO" and policy.risk >= RiskLevel.CLINICAL_SUPPORT:
            raise ValueError("risk")
        if any(k >= size for k in r.labels) or (
            r.recommendation is not None and r.recommendation >= primary
        ):
            raise ValueError("condition")
        if not r.labels and r.min_score is None and r.max_score is None:
            raise ValueError("empty")
        for bound in (r.min_score, r.max_score):
            if bound is not None:
                math64.real(bound)
        minimum = math64.probability(r.min_confidence)
        if r.min_probability is not None and (
            not r.labels or minimum or math64.probability(r.min_probability) <= 0
        ):
            raise ValueError("probability")
        if r.min_probability is None or r.question not in vectors:
            if r.order or r.mass is not None:
                raise ValueError("unexpected mass")
        else:
            mass = math64.mass(r.labels, r.order, vectors[r.question], data.arithmetic)
            if math64.bits(mass) != r.mass:
                raise ValueError("mass")


def _past(limit: str, member: bool) -> str:
    """A limit passed: a member's refuses it at once, a record's is named once all is read."""
    if member:
        raise ValueError(limit)
    return limit


def _encodes(word: str) -> bool:
    """False for a lone surrogate, which the encoder refuses wherever it is escaped."""
    try:
        word.encode()
    except UnicodeEncodeError:
        return False
    return True


def bounds(text: str, *, member: bool) -> bool:
    """Count values and detect both embedded and standalone members before JSON loading.

    Only an outer document can contain a replay member. Its exact span can be
    checked with the smaller limits while the rest of the record is still text.
    A record past its own limits is read to its end all the same: `Outside` says that this
    reader cannot hold it, any other `ValueError` that it is malformed.
    """
    decoder = json.JSONDecoder()
    offset = count = depth = 0
    projection: int | None = None
    outside: str | None = None
    standalone = False
    while offset < len(text):
        char = text[offset]
        offset += 1
        if char in "]}":
            depth -= 1
            if depth < 0:
                raise ValueError("delimiter")
            if depth == 1 and projection is not None:
                raw = text[projection:offset]
                if len(raw.encode()) > MAX_BYTES:
                    raise ValueError("member size")
                bounds(raw, member=True)
                projection = None
            continue
        if char in ",:":
            continue
        if char in "[{":
            depth += 1
            if depth > (MAX_DEPTH if member else 65):
                outside = outside or _past("depth", member)
        elif char == '"':
            word, offset = decoder.raw_decode(text, offset - 1)
            if not _encodes(word):
                outside = outside or _past("unicode", member)
            elif member and len(word.encode()) > 256:
                raise ValueError("string")
            if text[offset : offset + 1] == ":":
                if depth == 1 and not member:
                    if word == "format":
                        standalone = True
                    elif word == "policy_replay":
                        projection = offset + 1
                        if text[projection : projection + 1] != "{":
                            raise ValueError("member")
                continue
        else:
            atom = _ATOM.match(text, offset - 1)
            if atom is None or (atom.end() < len(text) and text[atom.end()] not in ",]}"):
                raise ValueError("atom")
            offset = atom.end()
        count += 1
        if count > (MAX_VALUES if member else 1_000_000):
            outside = outside or _past("values", member)
    if depth or projection is not None:
        raise ValueError("unfinished")
    if outside is not None:
        raise Outside(outside)
    return standalone


def _parsed(data: bytes) -> dict[str, Any] | None:
    """A member as its writer makes it, parsed, where its text shows that every check of
    `read` before the tree holds. Canonical JSON is ASCII, and with no escape a quote always
    opens or closes a string and a string's characters are its bytes; so its text, once parsed
    and written again the same, nests as deep as its brackets outside its strings (counted before
    the parser meets them), holds each string at its length and no more values than its commas
    and opening brackets with one (a comma before each value but the first of each object or
    list), and has no `NaN` or `Infinity` if no letter of theirs is outside a string. None says
    only that this cannot tell: those checks then decide, and say why."""
    if b"\\" in data:
        return None
    parts = data.split(b'"')
    strings = parts[1::2]
    if not strings:  # no key, so no member
        return None
    outside = b"".join(parts[::2])
    steps = outside.translate(None, _NOT_BRACKETS).translate(_STEPS)
    if (
        outside.translate(None, _LEXICON)
        or max(map(len, strings)) > 256
        or max(accumulate(memoryview(steps).cast("b"), initial=0)) > MAX_DEPTH
        or 1 + outside.count(b",") + steps.count(1) > MAX_VALUES
    ):
        return None
    try:
        text = data.decode()
        raw = json.loads(text)
    except ValueError:
        return None
    # Parsed JSON: every key a string.
    return raw if isinstance(raw, dict) and text_keyed(raw) == text else None


def _checked(data: bytes) -> Any:
    """`data` parsed after every check before the tree, each refusal named."""
    if text_too_deep(data, MAX_DEPTH):
        raise ValueError("size")
    text = data.decode()
    bounds(text, member=True)
    raw = json.loads(text)
    if not isinstance(raw, dict) or text_keyed(raw) != text:
        raise ValueError("canonical")
    return raw


def read(data: bytes) -> Member:
    """Only canonical UTF-8 documents. A duplicate member cannot round-trip."""
    if len(data) > MAX_BYTES:
        raise ValueError("size")
    raw = _parsed(data)
    if raw is None:
        raw = _checked(data)
    if not isinstance(raw.get("format"), str):
        raise ValueError("format")
    if raw["format"] != FORMAT:
        raise Unsupported
    if raw.get("branch") == "unavailable":
        Omitted.model_validate(raw)
        raise Unavailable
    if any(not isinstance(raw.get(k), str) for k in ("policy", "engine", "arithmetic", "spec")):
        raise ValueError("revision")
    if (
        raw.get("policy") != POLICY
        or raw.get("arithmetic") not in (math64.LEFT, math64.COMPENSATED)
        or raw.get("spec") != "0.4"
    ):
        raise Unsupported
    result = Member.model_validate(raw)
    _constraints(result)
    return result
