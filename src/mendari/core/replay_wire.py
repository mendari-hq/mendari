# SPDX-License-Identifier: Apache-2.0
"""The closed, text-free input to offline policy evaluation (ADR-0040)."""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from mendari.core import replay_arithmetic as math64
from mendari.core.actions import Disposition, Reason
from mendari.core.canonical import canonical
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
# Reviewed input revisions. Bumping the package version by itself neither drops
# an old reader nor attests compatibility with a future writer.
ENGINES = frozenset({"0.5.1"})
_ATOM = re.compile(r"true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")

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
        "provider_cap",
        "action_cap",
        "workflow",
        "refused",
        "unreadable",
    ]
    at: Ordinal | None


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


class Member(Record):
    format: Literal["mendari.policy-replay/1"]
    policy: Literal["mendari.policy/1"]
    engine: str
    arithmetic: Literal["left64/1", "compensated64/1"]
    spec: Literal["0.4"]
    agent_digest: Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
    branch: Branch
    facts: Facts
    observed: Observed


class Omitted(Record):
    format: Literal["mendari.policy-replay/1"]
    branch: Literal["unavailable"]
    code: Literal["bounds", "no_basis"]


def schema() -> dict[str, Any]:
    """Wire structure. Aggregate sizes, equality references and arithmetic need the reader."""
    result = TypeAdapter(Member | Omitted).json_schema()
    result["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    result["$defs"]["Member"]["properties"]["engine"]["enum"] = sorted(ENGINES)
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
    answers: dict[str, dict[str, Any]]
    reasons: list[str]
    rule: str | None
    fallback: str | None
    errors: dict[str, str]
    latency_ms: float
    cost_usd: float | None
    usage: Usage
    input_hash: str
    governance: dict[str, Any] | None
    input_issues: list[dict[str, Any]]
    data_coverage: dict[str, Any] | None
    site_codes: dict[str, str] | None
    ehr_declaration: dict[str, str] | None
    input: dict[str, Any] | None
    promotion: str | None = None
    written: dict[str, dict[Literal["state"], Literal["held", "not_released"]]] | None = None
    workflow_run: dict[str, Any] | None = None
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
            and len(self.written or {}) == len(observed.outputs)
            and sorted(entry.get("state", "") for entry in (self.written or {}).values())
            == sorted(item.state for item in observed.outputs)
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
    if bool(facts.after) != bool(facts.upstream) or not set(facts.after) <= {
        x.position for x in facts.upstream
    }:
        raise ValueError("after")
    if any(p >= 8 for p in facts.outputs) or len(facts.limits) > 2048:
        raise ValueError("limits")
    _unique([x.output for x in observed.outputs])
    if observed.actions is not None and any(
        action.position != i for i, action in enumerate(observed.actions)
    ):
        raise ValueError("action order")
    policy = facts.evaluation
    if policy is None:
        if facts.outputs or observed.rule is not None or observed.recommendation is not None:
            raise ValueError("no policy")
        return
    primary = _question(policy, policy.primary)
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


def bounds(text: str, *, member: bool) -> bool:
    """Count values and detect both embedded and standalone members before JSON loading.

    Only an outer document can contain a replay member. Its exact span can be
    checked with the smaller limits while the rest of the record is still text.
    """
    decoder = json.JSONDecoder()
    offset = count = depth = 0
    projection: int | None = None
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
                raise ValueError("depth")
        elif char == '"':
            word, offset = decoder.raw_decode(text, offset - 1)
            # The encoder refuses lone surrogate escapes even outside a member.
            if len(word.encode()) > 256 and member:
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
            raise ValueError("values")
    if depth or projection is not None:
        raise ValueError("unfinished")
    return standalone


def read(data: bytes) -> Member:
    """Only canonical UTF-8 documents. A duplicate member cannot round-trip."""
    if len(data) > MAX_BYTES or text_too_deep(data, MAX_DEPTH):
        raise ValueError("size")
    text = data.decode()
    bounds(text, member=True)
    raw = json.loads(text)
    if not isinstance(raw, dict) or canonical(raw) != text:
        raise ValueError("canonical")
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
        or raw["engine"] not in ENGINES
        or raw.get("arithmetic") not in (math64.LEFT, math64.COMPENSATED)
        or raw.get("spec") != "0.4"
    ):
        raise Unsupported
    result = Member.model_validate(raw)
    _constraints(result)
    return result
