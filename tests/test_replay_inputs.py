# SPDX-License-Identifier: Apache-2.0
"""What a decision's outcome is decided from, and which of it the stored record keeps
(statement 7 of docs/engineering-standard.md: a decision can be replayed from its record alone;
ADR-0040, notes/plans/e6-replay-trial.md).

Persisting the replay inputs on the final decision path is a schema change, still to be made.
This file keeps it achievable: it lists, by introspection, every input a decision's outcome is
decided from: `apply_policy`'s parameters, the manifest fields its `PolicyView` carries, what
`_policed` folds into them on the live path, each kind of cap a provider finds, and
`pre_policy`'s parameters (the outcome of an input that was refused or could not be read). It
records decisions through a real store that exercise each, and reads back what is stored.

Every input has a reader of the stored record alone, and is persisted when that reader gives it
back on every decision recorded here that the input applies to: exactly what the policy was
given (`READ`), or, once the record carries a replay member that replays the decision, the
fields of that member that carry it (`WIRE`, `core/replay_wire.py`). Every other input is in
`NOT_YET_PERSISTED`, with why.

`NOT_YET_PERSISTED` only shrinks, as `STILL_TO_HOLD` does in tests/test_engineering_standard.py:
a new input that is neither persisted nor recorded fails, and so does an entry whose input the
record now carries (remove it). A key the stored record gains, or anything new inside one it
has, fails until it is classified."""

from __future__ import annotations

import inspect
import json
import math
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, fields, replace
from functools import cache
from pathlib import Path
from typing import Any, get_type_hints
from unittest.mock import patch

import pytest
from pydantic import BaseModel

from mendari import Agent, AuditStore, CallBudget, Decision, load_agent
from mendari.core import decision as decision_module
from mendari.core import replay, replay_arithmetic, replay_wire, workflow_runs
from mendari.core.actions import Proposed
from mendari.core.canonical import canonical
from mendari.core.decision import DecisionResult
from mendari.core.phi import PhiPolicy
from mendari.core.policy import GovernanceOverride, PolicyInputs, apply_policy
from mendari.core.policy_view import PolicyView
from mendari.core.replay_capture import Basis, capture, from_attempt
from mendari.core.spec import AgentManifest
from mendari.errors import ProviderError
from mendari.evals.harness import load_dataset
from mendari.providers import PROVIDER_TYPES, Provider, ProviderOutput
from mendari.providers.signals import KINDS, Cap, Signals
from tests.conftest import DEMO_AGENT_DIR
from tests.support.replay_demo import projection

ROOT = Path(__file__).resolve().parents[1]
STANDARD = ROOT / "docs" / "engineering-standard.md"

# The inputs the stored record does not yet carry, and why. Only shrinks: remove an entry when
# its input is persisted (this file then says so), and never add one but for a new input.
NOT_YET_PERSISTED: dict[str, str] = {
    "answers": "kept rounded to 6 places (Answer.to_dict), not as the exact binary64 compared",
    "variants": "only a slot that answered names its variant (answers[*].provider)",
    "hold": "only in the reasons' words: the operator's hold, the quota and shadow mode",
    "blocks_to_person": "why nobody vouches for an agent from a registry is only in the reasons",
    "site_code": "the record keeps the site code map's stamp (site_codes), not the sets translated",
    "not_offered": "the record keeps the EHR declaration's stamp, not the lists read without one",
    "canned": "that the answers were canned is only in the reasons' words",
    "caps": "the caps a provider found (Signals) are only in the reasons' words",
    "actions": "not in the record; an action.proposed event keeps no allow_auto or disputed",
    "policy.thresholds": "the manifest is named by its digest only, not kept in the record",
    "policy.rules": "the manifest is named by its digest only, not kept in the record",
    "policy.labels": "the manifest is named by its digest only, not kept in the record",
    "policy.automation_requires": "the manifest is named by its digest only, not kept",
    "policy.default_priority": "the record keeps the decided priority, not the policy's default",
    "policy.fallback": "the record names it only when the outcome falls back (ABSTAIN, BLOCK)",
    "risk.level": "the manifest is named by its digest only, not kept in the record",
    "checked": "the proposals as checked are not in the record; their events lack allow_auto",
    "hold_read": "the hold read from the store is only in the reasons' words",
    "origin_holds": "why nobody vouches for the agent is only in the reasons' words",
    "over_quota": "that the organization's quota was used up is only in the reasons' words",
    "caps.calibration": "the version cap (calibration against the service version) is in reasons",
    "caps.repeat": "the repeated runs' second signal is only in the reasons' words",
    "caps.check": "the second model's signal is only in the reasons' words",
    "pre_policy.problems": "why the input was refused is only in the reasons' words",
    "pre_policy.unread_reasons": "what could not be read is only in the reasons' words",
    "pre_policy.not_offered": "the record keeps the EHR declaration's stamp, not the lists",
}
# The fields of the replay member (`replay_wire.Facts`; `evaluation.` for
# `replay_wire.Evaluation`) that carry each input with no exact reader in `READ`. The input is
# persisted once every record here holds a member that replays its decision (`replay.document`
# says `same` or `no_policy`), each field is there, and one of them holds something wherever the
# policy was given something.
WIRE: dict[str, tuple[str, ...]] = {
    "answers": ("evaluation.answers",),
    "variants": ("evaluation.variants",),
    "hold": ("evaluation.holds", "evaluation.quota", "evaluation.origin", "shadow"),
    "blocks_to_person": ("evaluation.origin",),
    "site_code": ("evaluation.translated",),
    "not_offered": ("limits",),
    "canned": ("evaluation.canned",),
    "caps": ("evaluation.caps",),
    "actions": ("evaluation.proposals",),
    "policy.thresholds": ("evaluation.auto", "evaluation.review"),
    "policy.rules": ("evaluation.rules",),
    "policy.labels": ("evaluation.labels",),
    "policy.automation_requires": ("evaluation.variants",),
    "policy.default_priority": ("priority",),
    "policy.fallback": ("fallback",),
    "risk.level": ("evaluation.risk",),
    "checked": ("evaluation.proposals",),
    "hold_read": ("evaluation.holds",),
    "origin_holds": ("evaluation.origin",),
    "over_quota": ("evaluation.quota",),
    "caps.calibration": ("evaluation.caps",),
    "caps.repeat": ("evaluation.caps",),
    "caps.check": ("evaluation.caps",),
    "pre_policy.problems": ("rejections",),
    "pre_policy.unread_reasons": ("unreadable",),
    "pre_policy.not_offered": ("limits",),
}
# Fields a `PolicyView` carries that no policy step reads: a replay may leave them out
# (`core/replay.py` fills them with placeholders). Shown below by changing them.
NOT_READ: dict[str, str] = {
    "risk.category": "a label for people; the policy reads only the risk level",
    "risk.rationale": "a label for people; the policy reads only the risk level",
}


def _answers(record: Mapping[str, Any]) -> dict[str, tuple[Any, ...]]:
    return {
        question: (a["label"], a["confidence"], a["probabilities"], a.get("value"))
        for question, a in record["answers"].items()
    }


def _run_caps(record: Mapping[str, Any]) -> tuple[str, ...]:
    link = record.get("workflow_run")
    if link is None:
        return ()
    upstream = tuple(workflow_runs.Upstream(**item) for item in link["upstream"])
    return workflow_runs.caps(workflow_runs.RunLink(link["id"], tuple(link["after"]), upstream))


def _governance(record: Mapping[str, Any]) -> GovernanceOverride | None:
    found = record["governance"]
    return None if found is None else GovernanceOverride(**found)


# The best exact reading of an input from a stored record alone. An input with none here is in
# no key of the record, and is read from the replay member (`WIRE`) once there is one.
READ: dict[str, Callable[[Mapping[str, Any]], Any]] = {
    "answers": _answers,
    "failures": lambda record: record["errors"],
    "governance": _governance,
    "variants": lambda record: {
        answer["provider"]["slot"]: answer["provider"]["variant"]
        for answer in record["answers"].values()
    },
    "workflow_run": _run_caps,
    "policy.primary": lambda record: record["primary"],
    "policy.fallback": lambda record: record["fallback"],
    "shadow": lambda record: "shadow" in record,
    "pre_policy.priority": lambda record: record["priority"],
    "pre_policy.run_caps": _run_caps,
}
# The replay member's keys (ADR-0040): no input of their own. What the member carries is read
# from it by `WIRE`, whatever is said here, and its shape is the wire's (`replay_wire.read`).
MEMBER_KEYS = ("record_format", "policy_replay")
# Every key a stored record has, and the input it carries (None: none the policy reads).
RECORD_KEYS: dict[str, str | None] = {
    "id": None,
    "created_at": None,
    "agent": None,  # names the manifest by id, version and digest: not its policy
    "outcome": None,
    "recommendation": None,
    "priority": "pre_policy.priority",
    "confidence": None,
    "primary": "policy.primary",
    "answers": "answers",
    "reasons": None,  # the policy's words: what it decided, not what it decided from
    "rule": None,
    "fallback": "policy.fallback",
    "errors": "failures",
    "latency_ms": None,
    "cost_usd": None,
    "usage": None,
    "input_hash": None,
    "governance": "governance",
    "input_issues": None,
    "data_coverage": None,
    "site_codes": None,
    "ehr_declaration": None,
    "promotion": None,
    "written": None,
    "workflow_run": "workflow_run",
    "shadow": "shadow",
    "input": None,  # the agent's input: its answers need the model again
    **dict.fromkeys(MEMBER_KEYS),
}
# Everything inside the stored records here, as paths (`*` for a name that is the agent's: a
# question or a label, `[]` for a list's items). Anything new inside a key fails until it is
# classified above: a reader in READ, or the input it would carry noted against its entry.
RECORD_SHAPE = frozenset(
    {
        "agent",
        "agent.digest",
        "agent.id",
        "agent.version",
        "answers",
        "answers.*",
        "answers.*.confidence",
        "answers.*.evidence",
        "answers.*.label",
        "answers.*.probabilities",
        "answers.*.probabilities.*",
        "answers.*.provider",
        "answers.*.provider.model",
        "answers.*.provider.slot",
        "answers.*.provider.type",
        "answers.*.provider.variant",
        "confidence",
        "cost_usd",
        "created_at",
        "data_coverage",
        "ehr_declaration",
        "errors",
        "errors.*",
        "fallback",
        "governance",
        "governance.allow_auto",
        "governance.approved_by",
        "governance.reference",
        "id",
        "input",
        "input_hash",
        "input_issues",
        "latency_ms",
        "outcome",
        "primary",
        "priority",
        "reasons",
        "reasons[]",
        "recommendation",
        "rule",
        "shadow",
        "shadow.held_from",
        "site_codes",
        "usage",
        "usage.input_tokens",
        "usage.output_tokens",
        "workflow_run",
        "workflow_run.after",
        "workflow_run.after[]",
        "workflow_run.id",
        "workflow_run.upstream",
        "workflow_run.upstream[]",
        "workflow_run.upstream[].id",
        "workflow_run.upstream[].state",
        "workflow_run.upstream[].version",
    }
)
AGENT_NAMED = ("answers", "errors", "answers.*.probabilities")


def inputs() -> set[str]:
    """Every input a decision's outcome is decided from on the live path, by introspection."""
    found = {name for name in inspect.signature(apply_policy).parameters if name != "manifest"}
    # A decision keeps them as `PolicyInputs`: the same names.
    assert found == {field.name for field in fields(PolicyInputs)}
    hints = get_type_hints(PolicyView)
    for field in fields(PolicyView):
        if field.compare:  # the rest are the observer's, never read by the policy
            model = hints[field.name]
            assert issubclass(model, BaseModel), field.name
            found |= {f"{field.name}.{name}" for name in model.model_fields}
    policed = inspect.signature(decision_module._policed).parameters
    found |= {name for name in policed if name not in ("manifest", "base")}
    found |= {f"caps.{kind}" for kind in KINDS}
    # A refused input's BLOCK, or an ABSTAIN over what could not be read: no policy runs.
    found |= {
        f"pre_policy.{name}" for name in inspect.signature(decision_module.pre_policy).parameters
    }
    return found


PRIVATE = "SYNTHETIC-"


@cache
def _agent() -> Agent:
    """The demo's manifest under a fixture id, with a synthetic identity: risk level 1 and a
    variant automation requires, so that each manifest field the policy reads holds something."""
    demo = load_agent(ROOT / "agents/portal-message-agent")
    raw = demo.manifest.model_dump()
    raw.update(id="mendari-test/replay-inputs", evaluation={}, rubrics={}, cds_hooks=None)
    raw["risk"]["level"] = 1
    raw["policy"]["automation_requires"] = {"reader": ["agent"]}
    return replace(demo, manifest=AgentManifest.model_validate(raw), digest="sha256:" + "5" * 64)


class _Reader(Provider):
    """Stands in for the agent's service only: what each synthetic case answers."""

    type = "agent"
    proposes = True

    def answer(self, inputs: Mapping[str, Any]) -> ProviderOutput:
        case = inputs["message"]["body"].removeprefix(PRIVATE)
        if case == "failed":
            raise ProviderError("provider_unavailable", "synthetic")
        # The binary64 next to 0.95 and to 0.05: no decimal rounding short of the 17 significant
        # digits that tell every binary64 apart keeps it, so a record that rounds loses it.
        request = {
            "refill": math.nextafter(0.95, 1.0),
            "appointment": math.nextafter(0.05, 0.0),
            "other": 0.0,
        }
        answers = {
            "request": self.make_answer("request", request, (PRIVATE + "evidence",)),
            "urgent_symptoms": self.make_answer("urgent_symptoms", {"no": 1.0, "yes": 0.0}),
        }
        if case == "plain":
            return ProviderOutput(answers)
        return ProviderOutput(
            answers,
            canned="synthetic answers read from a file",
            actions=(Proposed("send_acknowledgement", {"template": "received"}, slot="reader"),),
            signals=Signals(caps=tuple(Cap(kind, f"synthetic {kind} cap") for kind in KINDS)),
        )


@dataclass(frozen=True)
class Recorded:
    case: str
    result: DecisionResult
    stored: str  # the record's row, as kept
    record: dict[str, Any]
    policed: dict[str, Any] | None  # `_policed`'s arguments, when the policy ran
    pre: dict[str, Any] | None  # `pre_policy`'s, when it did not (a refused or unread input)
    sealed: Any  # its `decision_inputs` row, opened: (input, details)


def _spy(real: Callable[..., Any], calls: list[dict[str, Any]]) -> Callable[..., Any]:
    def spy(*args: Any, **kwargs: Any) -> Any:
        bound = inspect.signature(real).bind(*args, **kwargs)
        bound.apply_defaults()
        calls.append(dict(bound.arguments))
        return real(*args, **kwargs)

    return spy


@pytest.fixture(scope="module")
def recorded() -> Iterator[list[Recorded]]:
    """Synthetic decisions through a real store (PHI mode `encrypt`, so `decision_inputs` is
    written), that between them give every input that a case can give a value."""
    agent = _agent()
    phi = PhiPolicy("encrypt", bytes(range(32)), bytes(range(32, 64)))
    policed: list[dict[str, Any]] = []
    pre: list[dict[str, Any]] = []

    found: list[Recorded] = []
    with (
        AuditStore(":memory:", phi=phi) as store,
        patch.dict(PROVIDER_TYPES, agent=_Reader),
        patch.object(decision_module, "_policed", _spy(decision_module._policed, policed)),
        patch.object(decision_module, "pre_policy", _spy(decision_module.pre_policy, pre)),
    ):
        plain = Decision(agent, store=store)
        loaded = Decision(
            agent,
            store=store,
            governance=GovernanceOverride("synthetic approver", "synthetic reference"),
            hold_source=lambda _: "synthetic hold",
            canned_cap=True,
        )

        def decide(engine: Decision, case: str, **kwargs: Any) -> DecisionResult:
            given = {"message": {"subject": "synthetic", "body": PRIVATE + case}}
            before = len(policed), len(pre)
            result = engine.decide(given, **kwargs)
            # Exactly one word on this decision: the policy's, or the one before any policy.
            new_policed, new_pre = policed[before[0] :], pre[before[1] :]
            assert len(new_policed) + len(new_pre) == 1, (case, len(new_policed), len(new_pre))
            with store._db.snapshot() as db:
                row = db.one("SELECT record FROM decisions WHERE id = ?", (result.id,))
                sealed = db.one(
                    "SELECT ciphertext, details FROM decision_inputs WHERE decision_id = ?",
                    (result.id,),
                )
            assert row is not None and sealed is not None
            opened = (
                phi.decrypt(result.id, sealed["ciphertext"]),
                sealed["details"] and phi.open_details(result.id, sealed["details"]),
            )
            assert opened[0] == given
            found.append(
                Recorded(
                    case,
                    result,
                    row["record"],
                    json.loads(row["record"]),
                    new_policed[0] if new_policed else None,
                    new_pre[0] if new_pre else None,
                    opened,
                )
            )
            return result

        decide(plain, "plain")
        exhausted = CallBudget(store, {}, org_limits={"decisions": 0})
        decide(Decision(agent, store=store, budget=exhausted), "quota")
        failed = decide(plain, "failed")
        decide(plain, "refused", rejected=("synthetic refusal",), after=[failed.id])
        decide(
            plain,
            "unread",
            unreadable=(("synthetic", "not_fetched"),),
            not_offered=("synthetic list read without a source",),
        )

        def held(_self: Decision, sources: list[str]) -> list[str]:
            sources.append("unknown")
            return ["synthetic origin hold"]

        with patch.object(Decision, "_origin_holds", held):
            first = decide(
                loaded,
                "loaded",
                shadow=True,
                translated=("http://loinc.org",),
                not_offered=("synthetic list read without a source",),
            )
            decide(loaded, "linked", shadow=True, after=[first.id])
    yield found


class _NotGiven:
    """An input a decision was not decided from: the policy's when none ran, or `pre_policy`'s
    when the policy did."""


NOT_GIVEN = _NotGiven()


def live(item: Recorded, name: str) -> Any:
    """What the decision was given as input `name`, or NOT_GIVEN."""
    head, _, part = name.partition(".")
    if head == "pre_policy":
        if item.pre is None:
            return NOT_GIVEN
        value = item.pre[part]
        return tuple(value) if isinstance(value, tuple | list) else value
    if item.policed is None:
        return NOT_GIVEN
    result, inputs_given = item.result, item.result.policy_inputs
    if head in ("policy", "risk"):
        return getattr(getattr(_agent().manifest, head), part)
    if head == "caps" and part:
        return result.signals.reasons([kind for kind in KINDS if kind == part])
    if name in item.policed:
        return item.policed[name]
    assert inputs_given is not None, f"no policy ran on {result.id}"
    value = getattr(inputs_given, name)
    if name == "answers":
        return {
            question: (answer.label, answer.confidence, answer.probabilities, answer.value)
            for question, answer in value.items()
        }
    return tuple(value) if isinstance(value, tuple | list) else value


def given(name: str, items: list[Recorded]) -> list[tuple[Recorded, Any]]:
    """Each decision here that was decided from input `name`, with what it was given."""
    return [(item, value) for item in items if (value := live(item, name)) is not NOT_GIVEN]


def _member(item: Recorded) -> replay_wire.Member | None:
    """The replay member the stored record carries, if it replays its decision."""
    member = item.record.get("policy_replay")
    if member is None:
        return None
    if replay.document(item.stored.encode()).status not in ("same", "no_policy"):
        return None
    return replay_wire.read(canonical(member).encode())


_ABSENT = object()


def _field(member: replay_wire.Member, path: str) -> Any:
    head, _, part = path.partition(".")
    if not part:
        return getattr(member.facts, head)
    evaluation = member.facts.evaluation
    return _ABSENT if evaluation is None else getattr(evaluation, part)


def exact(name: str, items: list[Recorded]) -> bool:
    read = READ.get(name)
    found = given(name, items)
    return read is not None and bool(found) and all(read(i.record) == v for i, v in found)


def carried(name: str, items: list[Recorded]) -> bool:
    paths = WIRE.get(name)
    found = given(name, items)
    if not paths or not found:
        return False
    for item, value in found:
        member = _member(item)
        if member is None:
            return False
        values = [_field(member, path) for path in paths]
        if any(v is _ABSENT for v in values) or (value and not any(values)):
            return False
    return True


def persisted(name: str, items: list[Recorded]) -> bool:
    return exact(name, items) or carried(name, items)


def test_every_input_is_classified() -> None:
    found = inputs()
    for name in sorted(found):
        assert name in READ or name in WIRE or name in NOT_READ, (
            f"{name!r} is a new input: persist it in the decision record and read it in READ "
            "here, or record it in NOT_YET_PERSISTED with why and in WIRE with the replay "
            "member's fields that would carry it"
        )
    known = set(READ) | set(WIRE) | set(NOT_YET_PERSISTED) | set(NOT_READ)
    stale = sorted(known - found)
    assert stale == [], f"no longer an input: remove {stale} here"
    assert not set(NOT_READ) & (set(READ) | set(WIRE) | set(NOT_YET_PERSISTED))


def test_every_entry_can_be_found_persisted() -> None:
    """Each input not yet persisted has a reader that would find it persisted: an exact one in
    READ, or the replay member's fields in WIRE."""
    for name in NOT_YET_PERSISTED:
        assert name in READ or name in WIRE, name
    for name, reason in NOT_YET_PERSISTED.items():
        assert reason and "\n" not in reason and len(reason) <= 100, name


def test_every_input_is_given_by_a_case(recorded: list[Recorded]) -> None:
    """Each input is one a decision recorded here was decided from, so that whether it is
    persisted is asked of a record, never of none."""
    unreached = sorted(name for name in inputs() - set(NOT_READ) if not given(name, recorded))
    assert unreached == []


def test_not_yet_persisted_only_shrinks(recorded: list[Recorded]) -> None:
    """The ratchet: each input is persisted (read back from every stored record here it applies
    to) or recorded as not yet; an entry whose input became persisted is to be removed."""
    for name in sorted(inputs() - set(NOT_READ)):
        if persisted(name, recorded):
            assert name not in NOT_YET_PERSISTED, (
                f"{name!r} is now read back from the stored record: remove it from "
                "NOT_YET_PERSISTED"
            )
        else:
            assert name in NOT_YET_PERSISTED, (
                f"{name!r} is not read back from the stored record: persist it, or record it in "
                "NOT_YET_PERSISTED with why"
            )


def test_what_is_persisted_was_given_a_value(recorded: list[Recorded]) -> None:
    """A persisted input agrees on a decision that gave it something, not only on empty ones."""
    for name in sorted(inputs()):
        if name not in NOT_YET_PERSISTED and name not in NOT_READ:
            assert any(value for _, value in given(name, recorded)), f"no case gives {name!r}"


def test_the_cases_give_what_is_not_yet_persisted(recorded: list[Recorded]) -> None:
    """Every missing input is exercised, including an exhausted daily quota."""
    empty = sorted(
        name for name in NOT_YET_PERSISTED if not any(value for _, value in given(name, recorded))
    )
    assert empty == []


def test_a_detached_projection_carries_every_missing_input(recorded: list[Recorded]) -> None:
    """Apply the existing ratchet to a second, in-memory copy only. The originals stay /5."""
    projected = []
    for item in recorded:
        policy = item.policed or {}
        basis = Basis(
            shadow=item.result.held_from is not None,
            rejections=len(item.pre["problems"]) if item.pre else 0,
            holds=("operator",) if policy.get("hold_read") else (),
            origin=("unknown",) if policy.get("origin_holds") else (),
            quota=policy.get("over_quota", False),
            governance="fixed" if policy.get("governance") is not None else None,
        )
        data = capture(_agent(), item.result, basis=basis, checked=policy.get("checked", ()))
        assert from_attempt(_agent(), item.result) == data
        assert not any(word in data for word in (b"SYNTHETIC-", b"synthetic", b"loinc", b"refill"))
        assert _member(item) is None
        trial = dict(item.record, record_format=replay_wire.RECORD, policy_replay=json.loads(data))
        document = canonical(trial)
        report = replay.document(document.encode(), candidate=True)
        assert report.status == ("no_policy" if item.pre else "same") and report.exit_code == 0
        projected.append(replace(item, record=trial, stored=document))
    assert sorted(name for name in NOT_YET_PERSISTED if not carried(name, projected)) == []
    values = {
        item.case: replay_wire.read(canonical(item.record["policy_replay"]).encode())
        for item in projected
    }
    quota = values["quota"].facts.evaluation
    assert quota and quota.quota and not quota.holds
    loaded = values["loaded"].facts.evaluation
    assert loaded and loaded.canned and loaded.governance and loaded.governance.source == "fixed"
    assert [(c.kind, c.group) for c in loaded.caps] == [(kind, i) for i, kind in enumerate(KINDS)]
    assert replay_arithmetic.real(loaded.answers[0].confidence) == math.nextafter(0.95, 1.0)


def test_the_cases_reach_both_paths(recorded: list[Recorded]) -> None:
    """A refused input, an unread one and the policy's path each make a decision here."""
    assert {item.case for item in recorded if item.pre is not None} == {"refused", "unread"}
    outcomes = {item.case: item.result.outcome.value for item in recorded}
    assert (outcomes["refused"], outcomes["unread"]) == ("BLOCK", "ABSTAIN")
    assert all(item.result.policy_inputs is None for item in recorded if item.pre is not None)


def test_the_record_carries_no_unclassified_key(recorded: list[Recorded]) -> None:
    keys = {key for item in recorded for key in item.record}
    new = sorted(keys - set(RECORD_KEYS))
    assert new == [], (
        f"the stored decision record has new keys {new}: say in RECORD_KEYS which input each "
        "carries, read it in READ, and remove what it persists from NOT_YET_PERSISTED"
    )
    for key, name in RECORD_KEYS.items():
        assert name is None or name in READ, key


def _paths(value: Any, at: str = "") -> set[str]:
    if isinstance(value, dict):
        found = {at} if at else set()
        for key, inner in value.items():
            if not at and key in MEMBER_KEYS:
                continue  # the member's shape is the wire's, which `_member` checks
            step = "*" if at in AGENT_NAMED else key
            found |= _paths(inner, f"{at}.{step}" if at else step)
        return found
    if isinstance(value, list):
        found = {at}
        for inner in value:
            found |= _paths(inner, at + "[]")
        return found
    return {at}


def test_the_record_keeps_its_shape(recorded: list[Recorded]) -> None:
    """Nothing is added inside a key the record has (exact numbers beside the rounded ones, a
    hold kept under `shadow`) without this file being told."""
    found = set().union(*(_paths(item.record) for item in recorded))
    assert sorted(found - RECORD_SHAPE) == [], (
        "the stored decision record keeps something new: if it carries an input, read it in READ "
        "and remove that input from NOT_YET_PERSISTED; then add its path to RECORD_SHAPE"
    )
    assert sorted(RECORD_SHAPE - found) == [], "no longer in the stored record: remove it"


def test_a_replay_member_replays_its_decision(recorded: list[Recorded]) -> None:
    """No replay member yet: the live path writes none (ADR-0040), so a stored record is
    `legacy` to the replay reader. A member written later must replay its decision, or none of
    the inputs WIRE reads from it can be found persisted."""
    for item in recorded:
        report = replay.document(item.stored.encode())
        if MEMBER_KEYS[1] in item.record:
            assert report.status in ("same", "no_policy"), (item.case, report)
        else:
            assert report == replay.Report("legacy"), item.case


def test_a_member_that_replays_its_decision_persists_what_it_carries() -> None:
    """The member readers find an input persisted once a record carries a member that replays
    its decision (the synthetic demo's projection, `tests/support/replay_demo.py`), and not
    without it: so an entry carried that way fails the ratchet, asking to be removed."""
    agent = load_agent(DEMO_AGENT_DIR)
    case = load_dataset(agent.path("data/test.jsonl"), name="test").records[0]["input"]
    calls: list[dict[str, Any]] = []
    with patch.object(decision_module, "_policed", _spy(decision_module._policed, calls)):
        result = Decision(agent, origin_cap=False).decide(case, shadow=True)
    assert len(calls) == 1
    record = {
        **result.to_record(),
        "input": None,
        "record_format": replay_wire.RECORD,
        "policy_replay": json.loads(projection(agent, result)),
    }
    stored = canonical(record)
    item = Recorded("demo", result, stored, json.loads(stored), calls[0], None, (None, None))
    legacy = {key: value for key, value in record.items() if key not in MEMBER_KEYS}
    without = replace(item, stored=canonical(legacy), record=legacy)
    assert replay.document(stored.encode()).status == "same"
    for name in ("answers", "hold", "policy.thresholds", "policy.rules", "policy.default_priority"):
        assert carried(name, [item]), name
        assert not carried(name, [without]), name
    assert not carried("pre_policy.problems", [item])  # a decision the policy made gives none


def test_decision_inputs_carry_no_policy_input(recorded: list[Recorded]) -> None:
    """The sealed row keeps the agent's input (asked of the model again, never replayed) and each
    answer's evidence, and nothing the policy reads."""
    with_details = 0
    for item in recorded:
        _, details = item.sealed
        # Evidence only where the agent answered: none on a failure, a refusal or an unread input.
        assert bool(details) == bool(item.result.answers), item.case
        if details:
            with_details += 1
            assert set(details) == {"evidence"}
            assert set(details["evidence"]) <= set(item.result.answers)
            assert all(
                isinstance(text, str) for given in details["evidence"].values() for text in given
            )
    assert with_details


def test_what_no_policy_step_reads(recorded: list[Recorded]) -> None:
    manifest = _agent().manifest
    other = manifest.risk.model_copy(update={"category": "other", "rationale": "other"})
    for item in recorded:
        if item.result.policy_inputs is None:
            continue
        changed = manifest.model_copy(update={"risk": other})
        given = item.result.policy_inputs
        decided = given.apply(manifest)
        assert decided == given.apply(changed)
        assert (decided.outcome, decided.reasons) == (item.result.outcome, item.result.reasons)
    for name in NOT_READ:
        head, _, part = name.partition(".")
        assert head == "risk" and part in ("category", "rationale")


def test_every_wire_path_is_a_field_of_the_replay_member() -> None:
    """What persisting an input would fill is already in the replay member's closed shape."""
    for name, paths in WIRE.items():
        assert paths, name
        for path in paths:
            model: type[BaseModel] = replay_wire.Facts
            head, _, part = path.partition(".")
            if part:
                assert head == "evaluation", path
                model, head = replay_wire.Evaluation, part
            assert head in model.model_fields, f"{name}: {path} is no field of the replay member"


def test_statement_7_names_this_file() -> None:
    for line in STANDARD.read_text().splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 4 and cells[0] == "7":
            assert f"`tests/{Path(__file__).name}`" in cells[2]
            assert cells[3], "statement 7 still has its replay inputs to persist"
            return
    raise AssertionError("statement 7 is missing")
