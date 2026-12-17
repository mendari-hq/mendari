# SPDX-License-Identifier: Apache-2.0
"""Project a checked decision into an immutable detached replay member (ADR-0040).

For a live attempt or the offline corpus. No database access, writer switch or
reconstruction from a stored /5 record. The projection is restricted metadata even though
it omits names and text. Only the original policy operands and the final attempt's checked
proposals and stops suffice. Observations come from that attempt, never from replay.evaluate.
"""

from __future__ import annotations

import math
import struct
from collections.abc import Iterable, Sequence
from typing import Any

from mendari import __version__
from mendari.core import replay_arithmetic as math64
from mendari.core import replay_wire as wire
from mendari.core import telemetry, workflow_runs
from mendari.core.actions import Checked
from mendari.core.agent import Agent
from mendari.core.canonical import canonical, text_keyed
from mendari.core.decision import DecisionResult
from mendari.core.policy import PolicyInputs, PolicyResult, action_stops, check_of
from mendari.core.policy_view import CheckedView, PolicyView, Proposal
from mendari.core.replay_basis import Basis as Basis
from mendari.core.spec import AgentManifest, Outcome
from mendari.providers.signals import KINDS

# Why a decision's record holds no member a scan can replay, as the counter and the log line say
# it (one closed cause each, never an exception's words; notes/plans/e6-engine-6.md, section 3).
# The record keeps `bounds` in place of a member for the first four: `size`, a limit of the
# member's format; `arithmetic_profile`, an interpreter whose addition the reader has no profile
# for (Python 3.14's `native`); `inconsistent`, facts that do not agree with the decision made;
# `internal`, a defect. The last, `envelope`, keeps its member, in a record the reader cannot
# hold whole (found and counted by the store).
CAUSES = telemetry.REPLAY_CAUSES
# The reader's refusals that are a limit of the format, not a disagreement (`replay_wire.read`).
_LIMITS = frozenset({"size", "member size", "string", "depth", "values", "unicode"})


_SEAL = object()


class Kept:
    """What a decision's record keeps of its replay (record /2), as only `recorded` makes it: the
    member's canonical bytes, which its reader took, or the omission `bounds` with its cause (one
    of `CAUSES` but `envelope`, which the store finds). `AuditStore.record` takes nothing else as
    `replay`: no caller of the store puts bytes capture did not check in a chained record, which
    no erasure removes, nor a cause in its own words in a log line or a count."""

    __slots__ = ("cause", "data")
    data: bytes
    cause: str | None

    def __init__(self, data: bytes, cause: str | None, *, seal: object) -> None:
        if seal is not _SEAL:
            raise TypeError("a decision's replay member is made by replay_capture.recorded")
        object.__setattr__(self, "data", data)
        object.__setattr__(self, "cause", cause)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"a replay member is kept as made: {name}")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"a replay member is kept as made: {name}")


class Omission(ValueError):
    """Capture stopped: `cause` is one of `CAUSES`."""

    def __init__(self, cause: str):
        super().__init__(cause)
        self.cause = cause


def _require(condition: bool, cause: str = "inconsistent") -> None:
    if not condition:
        raise Omission(cause)


def _positions(names: Sequence[str]) -> dict[str, int]:
    """Each name's first position in `names`, as `names.index` finds it, found at once: a
    question may have 255 labels, each looked up several times (a `KeyError` where `index`
    raises a `ValueError`, and both say the basis is incomplete)."""
    found: dict[str, int] = {}
    for i, name in enumerate(names):
        found.setdefault(name, i)
    return found


def _number(value: float | None) -> str | None:
    """The value's binary64 bits as hex (`replay_arithmetic.bits`), or None."""
    if value is None:
        return None
    _require(type(value) in (int, float) and math.isfinite(value))
    return struct.pack(">d", value).hex()


def _numbers(values: Iterable[float]) -> list[str]:
    """`_number` of each value, written at once: an answer may hold 255 probabilities."""
    floats = list(values)
    _require({*map(type, floats)} <= {int, float})
    floats = list(map(float, floats))
    _require(all(map(math.isfinite, floats)))
    written = struct.pack(f">{len(floats)}d", *floats).hex()  # each as `_number` writes it
    return [written[at : at + 16] for at in range(0, len(written), 16)]


def _links(result: DecisionResult, trace: PolicyView) -> tuple[list[dict[str, Any]], list[int]]:
    linked = result.workflow_run
    if linked is None:
        _require(result.policy_inputs is None or not result.policy_inputs.workflow_run)
        return [], []
    _require(1 <= len(linked.upstream) <= 199 and 1 <= len(linked.after) <= 16)
    _require(linked.id == linked.upstream[0].id)
    positions = {entry.id: i for i, entry in enumerate(linked.upstream)}
    _require(len(positions) == len(linked.upstream) and result.id not in positions)
    _require(all(workflow_runs.DECISION_ID.fullmatch(name) for name in positions))
    reasons: dict[str, tuple[str, int]] = {}
    caps = workflow_runs.caps(linked, trace=reasons)
    if result.policy_inputs is not None:
        _require(tuple(result.policy_inputs.workflow_run) == caps)
    for text, (kind, ref) in reasons.items():
        trace.bind("workflow", text, kind, ref)
    prefixes: dict[str, int] = {}
    upstream = []
    for i, entry in enumerate(linked.upstream):
        first = prefixes.setdefault(entry.id[:8], i)
        item: dict[str, Any] = {"position": i, "state": entry.state, "version": entry.version}
        if first != i:
            item["prefix"] = first
        upstream.append(item)
    return upstream, [positions[name] for name in linked.after]


def _variants(m: AgentManifest, inputs: PolicyInputs) -> list[dict[str, Any]]:
    slots = list(m.providers)
    entries = []
    for slot, allowed in m.policy.automation_requires.items():
        variants = list(m.providers[slot].variants)
        running = (inputs.variants or {}).get(slot)
        entries.append(
            {
                "slot": slots.index(slot),
                "allowed": [variants.index(name) for name in allowed],
                "running": None if running is None else variants.index(running),
            }
        )
    return entries


def _caps(result: DecisionResult, trace: PolicyView) -> list[dict[str, Any]]:
    """Keep a single equality group for equal reasons, even across cap kinds."""
    groups: dict[str, int] = {}
    entries = []
    for kind in KINDS:
        for message in result.signals.reasons((kind,)):
            index = groups.setdefault(message, len(groups))
            trace.bind("provider_cap", message, kind + "_cap", index)
            entries.append({"kind": kind, "group": index})
    return entries


def _steps(
    trace: PolicyView,
    basis: Basis,
    questions: list[str],
    primary: list[str],
    slots: list[str],
) -> list[dict[str, Any]]:
    reasons = []
    for index, (code, ref) in enumerate(trace.passes[0]):
        if isinstance(ref, str):
            refs = primary if code == "label" else slots if code == "variant" else questions
            ref = refs.index(ref)
        step: dict[str, Any] = {"code": code, "at": ref}
        if trace.changed_at[0] == index:
            step["changed"] = True
        if code in ("hold", "unapproved_block"):
            causes = ["origin_" + kind for kind in basis.origin]
            if code == "hold":
                causes = [*(["quota"] if basis.quota else []), *causes, *basis.holds]
                if basis.shadow:
                    causes.append("shadow")
            step["causes"] = causes
        reasons.append(step)
    return reasons


def _before(result: DecisionResult, trace: PolicyView, limits: list[int]) -> list[dict[str, Any]]:
    _require(result.rejected or bool(result.unreadable))
    steps: list[dict[str, Any]] = []
    if result.rejected:
        steps.append({"code": "refused", "at": None})
    if result.unreadable:
        steps.append({"code": "unreadable", "at": None})
    steps.extend({"code": "limit", "at": n} for n in limits)
    steps.extend({"code": kind, "at": n} for kind, n in trace.causes.values())
    return steps


def _failure(code: str) -> str:
    return {
        "provider_unavailable": "unavailable",
        "timeout": "timeout",
        "invalid_response": "invalid",
        "quota_exhausted": "quota",
    }.get(code, "other")


def _policy(
    m: AgentManifest,
    result: DecisionResult,
    inputs: PolicyInputs,
    basis: Basis,
    checked: Sequence[Checked | CheckedView],
    trace: PolicyView,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    p = m.policy
    questions = list(m.questions)
    labels = {q: m.questions[q].labels for q in questions}
    primary = labels[p.primary]
    question_at = _positions(questions)
    label_at = {q: _positions(names) for q, names in labels.items()}
    primary_at = label_at[p.primary]
    _require(result.answers == inputs.answers and result.errors == inputs.failures)
    _require(result.governance == (inputs.governance.to_dict() if inputs.governance else None))
    _require(len(inputs.answers) <= 256 and len(inputs.failures) <= 256)
    _require(all(len(a.probabilities) <= 255 for a in inputs.answers.values()))
    _require(len(inputs.site_code) <= 2048 and len(inputs.not_offered) <= 2048)
    translated = sorted(set(inputs.site_code))
    for i, text in enumerate(translated):
        trace.bind("translated", text, "translated", i)
    for i, text in enumerate(result.limitations):
        trace.bind("limit", text, "limit", i)
    caps = _caps(result, trace)
    _require(tuple(inputs.caps) == result.signals.reasons())
    _require(tuple(dict.fromkeys(inputs.not_offered)) == result.limitations)
    _require(bool(inputs.blocks_to_person) == bool(basis.origin))
    _require(bool(inputs.hold) == bool(basis.quota or basis.holds or basis.origin or basis.shadow))
    _require((inputs.governance is None) == (basis.governance is None))
    _require(action_stops(checked, vouched=not basis.origin, trace=trace) == tuple(inputs.actions))
    # Obtain structural references from the live kernel on the original operands. Check
    # the entire rendered decision before allowing those references into the projection.
    native = inputs.apply(trace)
    _require(
        native
        == PolicyResult(
            result.outcome, result.recommendation, result.priority, result.reasons, result.rule
        )
    )
    reasons = _steps(trace, basis, questions, primary, list(m.providers))
    linked = []
    for question in sorted({p.primary, *result.answers, *result.errors}):
        names: set[str] = set()
        if question in result.answers:
            displayed = result.answers[question]
            names = {displayed.label, *displayed.probabilities}
        if question == p.primary and result.recommendation is not None:
            names.add(result.recommendation)
        linked.append(
            {
                "question": question_at[question],
                "labels": [label_at[question][k] for k in sorted(names)],
            }
        )
    rules = []
    for rule in p.rules:
        cond = rule.when
        answer = inputs.answers.get(cond.question)
        order = list(frozenset(cond.labels)) if cond.min_probability is not None and answer else []
        mass = None
        if order and answer:
            mass = sum(answer.probabilities.get(name, 0.0) for name in order)
        at = label_at[cond.question]
        rules.append(
            {
                "question": question_at[cond.question],
                "labels": [at[n] for n in cond.labels],
                "min_confidence": _number(cond.min_confidence),
                "min_probability": _number(cond.min_probability),
                "min_score": _number(cond.min_score),
                "max_score": _number(cond.max_score),
                "order": [at[n] for n in order],
                "mass": _number(mass),
                "outcome": rule.outcome,
                "recommendation": primary_at[rule.recommendation]
                if rule.recommendation is not None
                else None,
                "priority": rule.priority,
            }
        )
    answers = []
    for name, answer in inputs.answers.items():
        choices = label_at[name]
        answers.append(
            {
                "question": question_at[name],
                "label": choices[answer.label],
                "confidence": _number(answer.confidence),
                "score": _number(answer.value),
                "probabilities": [
                    {"label": choices[label], "p": p}
                    for label, p in zip(
                        answer.probabilities, _numbers(answer.probabilities.values()), strict=True
                    )
                ],
            }
        )
    actions = list(m.actions)
    proposals = []
    for proposal, act in zip(checked, result.actions or (), strict=True):
        spec = proposal.spec
        _require(proposal.proposed.name == act.name and act.declared == (spec is not None))
        proposals.append(
            {
                "action": actions.index(act.name) if spec is not None else None,
                "effect": spec.effect if spec is not None else None,
                "allow_auto": spec.allow_auto if spec is not None else False,
                "refusal": proposal.refusal,
                "disputed": proposal.proposed.disputed,
                "free_text": spec.free_text if spec is not None else False,
            }
        )
    evaluation = {
        "primary": question_at[p.primary],
        "risk": int(m.risk.level),
        "questions": [len(labels[q]) for q in questions],
        "labels": [
            {
                "label": primary_at[k],
                "allow_auto": lp.allow_auto,
                "threshold": _number(lp.auto_threshold),
            }
            for k, lp in p.labels.items()
        ],
        "review": _number(p.thresholds.review),
        "auto": _number(p.thresholds.auto),
        "rules": rules,
        "answers": answers,
        "failures": [
            {"question": question_at[q], "category": _failure(reason)}
            for q, reason in inputs.failures.items()
        ],
        "variants": _variants(m, inputs),
        "governance": None
        if inputs.governance is None
        else {"source": basis.governance, "allow_auto": inputs.governance.allow_auto},
        "holds": list(basis.holds),
        "origin": list(basis.origin),
        "quota": basis.quota,
        "translated": list(range(len(translated))),
        "canned": inputs.canned is not None,
        "caps": caps,
        "proposals": proposals,
    }
    return evaluation, linked, reasons


def _capture(
    agent: Agent, result: DecisionResult, basis: Basis, checked: Sequence[Checked | CheckedView]
) -> bytes:
    m = agent.manifest
    p = m.policy
    _require(agent.digest == result.agent_digest and p.primary == result.primary)
    _require(basis.shadow == (result.held_from is not None))
    _require(bool(basis.rejections) == result.rejected)
    _require((result.actions is not None) == bool(m.actions or checked))
    _require(math64.native_profile() in (math64.LEFT, math64.COMPENSATED), "arithmetic_profile")
    _require(len(checked) <= 512 and len(m.questions) <= 256 and len(p.rules) <= 512, "size")
    _require(len(result.limitations) + len(result.signals.caps) <= 2048, "size")
    _require(sum(len(r.when.labels) for r in p.rules) <= 8192, "size")
    _require(all(len(q.labels) <= 255 for q in m.questions.values()), "size")
    _require(sum(len(q.labels) for q in m.questions.values()) <= 16_384, "size")
    _require(len(m.providers) <= 256 and len(result.outputs) <= 8, "size")
    _require(len(result.actions or ()) == len(checked))
    _require(sum(len(v) for v in p.automation_requires.values()) <= 4096, "size")
    trace = PolicyView(p, m.risk)
    upstream, after = _links(result, trace)
    limits = list(range(len(result.limitations)))
    names = list(m.outputs)
    outputs = [names.index(name) for name in result.outputs]
    bindings = None
    evaluation = None
    if result.policy_inputs is None:
        _require(not checked and not result.answers and not result.errors)
        _require(not (basis.holds or basis.origin or basis.quota or basis.governance))
        branch = "refused" if result.rejected else "unreadable"
        reasons = _before(result, trace, limits)
    else:
        _require(not result.rejected and not result.unreadable)
        branch = "policy"
        evaluation, linked, reasons = _policy(
            m, result, result.policy_inputs, basis, checked, trace
        )
        bindings = {
            "questions": linked,
            "outputs": [names.index(name) for name in sorted(result.outputs)],
        }
    selected = next((step["at"] for step in reasons if step["code"] == "rule"), None)
    _require((selected is not None) == (result.rule is not None))
    observed = [
        {
            "position": i,
            "disposition": act.disposition,
            "reason": act.reason,
            "check": None if act.effect is None or not act.declared else check_of(act.effect),
        }
        for i, act in enumerate(result.actions or ())
    ]
    review = result.outcome in (Outcome.ABSTAIN, Outcome.HUMAN_REVIEW)
    written = result.written
    doc = {
        "format": wire.FORMAT,
        "policy": wire.POLICY,
        "engine": __version__,
        "arithmetic": math64.native_profile(),
        "spec": m.spec_version,
        "agent_digest": agent.digest,
        "branch": branch,
        "bindings": bindings,
        "facts": {
            "shadow": basis.shadow,
            "priority": p.default_priority,
            "fallback": p.fallback is not None,
            "rejections": basis.rejections,
            "unreadable": len(result.unreadable),
            "limits": limits,
            "upstream": upstream,
            "after": after,
            "declares_actions": bool(m.actions),
            "outputs": outputs,
            "evaluation": evaluation,
        },
        "observed": {
            "outcome": result.outcome,
            "priority": result.priority,
            "recommendation": None
            if result.recommendation is None
            else m.questions[p.primary].labels.index(result.recommendation),
            "rule": selected,
            "fallback": result.fallback is not None,
            "held_from": result.held_from,
            "review": "pending" if review else "not_required",
            "reasons": reasons,
            "outputs": [{"output": n, "state": written[names[n]]["state"]} for n in outputs],
            "actions": observed if result.actions is not None else None,
        },
    }
    data = text_keyed(doc).encode()  # every key above is written here: as `canonical(doc)`
    try:
        wire.read(data)  # The reader checks the exact arithmetic and every allowed field and bound.
    except wire.Unsupported:
        raise Omission("inconsistent") from None
    except ValueError as refused:
        raise Omission("size" if str(refused) in _LIMITS else "inconsistent") from None
    return data


def from_attempt(agent: Agent, result: DecisionResult) -> bytes:
    """Project only this attempt, without re-reading the current stops or a mutable callback.

    Names are used transiently by the policy kernel. Undeclared names have no position and
    never enter the private snapshot or the wire representation.
    """
    if result._replay is None:
        return _unavailable("no_basis")
    return recorded(agent, result).data


def recorded(agent: Agent, result: DecisionResult) -> Kept:
    """The member a decision's record keeps (`Decision._record`, once for each result made or
    rebuilt), and why it is the omission `bounds`, if it is: one of `CAUSES`. No error here
    loses or changes a decision whose model calls were paid for: whatever capture meets becomes
    a cause, and an exception's words go nowhere."""
    try:
        return Kept(_attempted(agent, result), None, seal=_SEAL)
    except Omission as stopped:
        cause = stopped.cause
    except (KeyError, IndexError):
        cause = "inconsistent"  # a name or position the decision's facts do not hold
    except (OverflowError, RecursionError):
        cause = "size"
    except Exception:
        cause = "internal"
    return Kept(_unavailable("bounds"), cause, seal=_SEAL)


def _attempted(agent: Agent, result: DecisionResult) -> bytes:
    saved = result._replay
    _require(saved is not None and saved.checks is not None)
    assert saved is not None and saved.checks is not None
    _require(len(saved.checks) == len(result.actions or ()))
    checked = []
    names = tuple(agent.manifest.actions)
    for check, act in zip(saved.checks, result.actions or (), strict=True):
        index = check.position
        if index is None:
            _require(check.declared is None and not act.declared)
        else:
            _require(
                0 <= index < len(names)
                and names[index] == act.name
                and check.declared is not None
                and check.declared.effect == act.effect
                and check.declared.free_text == act.free_text
            )
        checked.append(
            CheckedView(Proposal(act.name, check.disputed), check.declared, check.refusal)
        )
    return _capture(agent, result, saved.basis, checked)


def _unavailable(code: str) -> bytes:
    return canonical({"format": wire.FORMAT, "branch": "unavailable", "code": code}).encode()


def capture(
    agent: Agent,
    result: DecisionResult,
    *,
    basis: Basis | None,
    checked: Sequence[Checked | CheckedView],
) -> bytes:
    """Project the original in-memory decision. Never include a failed input in the omission."""
    if basis is None:
        code = "no_basis"
    else:
        try:
            return _capture(agent, result, basis, checked)
        except (ValueError, KeyError, IndexError, TypeError, OverflowError, RecursionError):
            code = "bounds"
    return _unavailable(code)
