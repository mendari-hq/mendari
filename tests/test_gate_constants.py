# SPDX-License-Identifier: Apache-2.0
"""The gate code's values at module and class level, which mutmut never mutates
(`scripts/check_mutants.py`, "What the score covers"), each held here as written, and each bound
at its edge.

- Each field `core/spec.py`'s models declare: its bounds (`ge`, `gt`, `le`, `lt`, `min_length`,
  `max_length`, `pattern`, and those of what a list or a mapping holds), its choices (a
  `Literal`), its alias and its default; and each model's settings (`model_config`). Each bound
  is checked at its edge: the value at it (or just inside it) loads, and the next one past it is
  refused, for that bound.
- Each name the gate modules (`MODULES`, each file `[tool.mutmut]` mutates) bind at module level,
  wherever the binding sits (the limits, the risk levels a governance approval
  lifts, the judge's floors, each effect's gate, the patterns, the log's codes, labels and
  caps), and each enumeration's members.
- Each dataclass's fields, in order, and their defaults, and whether it is frozen (`core/
  policy.py`'s `PolicyResult` names no rule unless a rule decided: `rule = None`).
- Each default a function gives a parameter (mutmut changes `True`, `False`, a number or a
  string there, and leaves `None` and `()` as they are), and each decorator, which says which
  field a validator holds and when it runs.
- Each class whole, as written (`CLASS_BODIES`): its bases, and every statement of its body but
  its docstring and its methods, so each field's type and its `Field(...)` call, whatever kind
  of constraint it holds. A type decides what a manifest's word means: `allow_auto: "false"` is
  false only while the field is a `bool`.
- That every value a class's body binds is in one of these tables, and that every value at
  module level is plain data (`plain_data`), compared by what it holds: a function, a lambda or
  a `functools.partial` compares by identity, so a table naming it would hold nothing; each of
  exactly its kind, since a subclass may hold what `==` never compares (a `defaultdict`'s
  function); and each compared with the kind of everything in it (`typed`), since `==` takes a
  `StrEnum`'s member for its text, and the gate code tells them apart.

Each table is read from the code and compared whole: a value changed, or a bound, a field or a
name added or removed, fails here until this file says the same. A change to what the gate holds
an agent to is so made on purpose and seen in review, as a mutant of a function is killed by a
test. Where a type decides an outcome, a test of the behaviour holds it too: a label or an
action a manifest never automates, however it writes false (`tests/test_policy.py`,
`tests/test_action_decisions.py`); a risk level outside the five, refused, and a rule's score
bounds holding as the numbers they are written as (`tests/test_policy.py`); a value of another
kind anywhere in any agent's manifest, refused, or loaded, its providers checked and decided,
never a crash, and a word a field of choices does not list, refused there
(`tests/test_manifest_kinds.py`). Each field a decision, an action's gate, a held text, a
judge's figure or the evaluation reads was tried with its type loosened (to `Any`, or a choice
to `str`), alone, against the tests that read it: each that changed an outcome is held by one
of those tests, and the two no test holds, `Policy.labels`'s keys and an action's `schema`, let
in nothing the type as written refuses. The rest of a manifest, its words and its files' paths,
is held by `CLASS_BODIES` alone. A lambda anywhere but in a function's body, which nothing would
mutate, is refused by the shape rule (`tests/test_mutation_score.py`)."""

from __future__ import annotations

import ast
import copy
import dataclasses
import math
import re
import types
import typing
from enum import Enum
from typing import Annotated, Any, Literal, get_args, get_origin

import pytest
import yaml
from pydantic import AfterValidator, BaseModel, Field, ValidationError
from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined

from mendari import log_format
from mendari.core import (
    policy,
    policy_view,
    replay,
    replay_arithmetic,
    replay_wire,
    request_key,
    spec,
    workflow_runs,
)
from mendari.core.audit import _order
from mendari.core.policy import Gate
from mendari.core.spec import Effect, Priority, RiskLevel
from tests.conftest import ROOT

MODULES = (
    spec,
    policy,
    policy_view,
    replay_arithmetic,
    workflow_runs,
    log_format,
    _order,
    replay,
    replay_wire,
    request_key,
)
REQUIRED = "required"
BOUND_KEYS = ("ge", "gt", "le", "lt", "min_length", "max_length", "pattern")

# Each field's bounds, choices and alias, by `Model.field` (`Model.field[]`: what each item of a
# list, or each value of a mapping, is held to).
FIELDS: dict[str, dict[str, Any]] = {
    "Publisher.type": {"choices": ["community", "verified", "institutional"]},
    "CodeSystemUse.url": {
        "min_length": 1,
        "max_length": 500,
        "pattern": r"^(?:https?://|urn:)\S+$",
    },
    "CodeSystemUse.name": {"min_length": 1, "max_length": 200},
    "CodeSystemUse.licence_note": {"min_length": 1, "max_length": 1000},
    "Card.intended_users": {"min_length": 1},
    "Card.provenance": {"choices": ["synthetic", "de_identified", "site_records"]},
    "Inputs.json_schema": {"alias": "schema"},
    "ScoreLevel.criterion": {"min_length": 1},
    "Question.type": {"choices": ["choice", "boolean", "score"]},
    "Question.instructions": {"min_length": 1},
    "Question.display": {"min_length": 1, "max_length": 80},
    "Question.names[]": {"min_length": 1, "max_length": 80},
    "ProviderSlot.answers": {"min_length": 1},
    "ProviderSlot.variants": {"min_length": 1},
    "Condition.min_confidence": {"ge": 0.0, "le": 1.0},
    "Condition.min_probability": {"gt": 0.0, "le": 1.0},
    "Thresholds.auto": {"ge": 0.0, "le": 1.0},
    "Thresholds.review": {"ge": 0.0, "le": 1.0},
    "LabelPolicy.auto_threshold": {"ge": 0.0, "le": 1.0},
    "RubricGrades.file": {"min_length": 1, "max_length": 500},
    "Evaluation.degradation_tolerance": {"gt": 0.0, "lt": 1.0},
    "AuditConfig.store_input": {"choices": ["full", "hash"]},
    "ActionSpec.description": {"min_length": 1, "max_length": 300},
    "ActionSpec.json_schema": {"alias": "schema"},
    "WrittenOutput.description": {"min_length": 1, "max_length": 500},
    "WrittenOutput.max_chars": {"ge": 1, "le": 8000},
    "JudgeConfig.model": {"pattern": "^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$"},
    "JudgeConfig.timeout_ms": {"ge": 1000, "le": 120000},
    "JudgeConfig.max_tokens": {"ge": 64, "le": 32000},
    "JudgeConfig.temperature": {"ge": 0.0, "le": 2.0},
    "JudgeConfig.reasoning_effort": {"choices": ["none", "low", "medium", "high"]},
    "JudgeConfig.mock_file": {"min_length": 1, "max_length": 500},
    "RubricFloors.agreement": {"ge": 0.0, "lt": 1.0},
    "RubricFloors.must_pass_recall": {"ge": 0.0, "lt": 1.0},
    "RubricFloors.max_judge_errors": {"ge": 0.0, "le": 1.0},
    "Rubric.context_fields": {"max_length": 32},
    "Rubric.criteria": {"min_length": 1, "max_length": 16},
    "RuleCard.summary": {"min_length": 1},
    "RuleCard.indicator": {"choices": ["info", "warning", "critical"]},
    "CdsCard.summaries": {"min_length": 1},
    "CdsCard.indicators[]": {"choices": ["info", "warning", "critical"]},
    "AgentManifest.spec_version": {"choices": ["0.4"]},
    "AgentManifest.license": {"max_length": 200},
    "AgentManifest.questions": {"min_length": 1},
    "AgentManifest.providers": {"min_length": 1},
}
# Each field's default, by model: REQUIRED for a field a manifest must give.
DEFAULTS: dict[str, dict[str, Any]] = {
    "OrderedCondition": {"traversal": REQUIRED, "arithmetic": REQUIRED},
    "Publisher": {"name": REQUIRED, "type": "community", "url": None},
    "Risk": {"level": REQUIRED, "category": REQUIRED, "rationale": REQUIRED},
    "Evidence": {"title": REQUIRED, "url": None, "note": None},
    "CodeSystemUse": {"url": REQUIRED, "name": REQUIRED, "licence_note": None},
    "Card": {
        "intended_use": REQUIRED,
        "intended_users": REQUIRED,
        "patient_population": REQUIRED,
        "out_of_scope": [],
        "known_failure_modes": [],
        "evidence": [],
        "provenance": None,
    },
    "Inputs": {"json_schema": REQUIRED, "fhir": None},
    "ScoreLevel": {"score": REQUIRED, "criterion": REQUIRED},
    "Question": {
        "type": "choice",
        "instructions": REQUIRED,
        "criteria": REQUIRED,
        "levels": None,
        "display": None,
        "names": {},
    },
    "ProviderVariant": {"type": REQUIRED},
    "ProviderSlot": {"answers": REQUIRED, "use": REQUIRED, "variants": REQUIRED},
    "Condition": {
        "question": REQUIRED,
        "labels": [],
        "min_confidence": 0.0,
        "min_probability": None,
        "min_score": None,
        "max_score": None,
    },
    "PolicyRule": {
        "name": REQUIRED,
        "when": REQUIRED,
        "outcome": REQUIRED,
        "recommendation": None,
        "priority": None,
        "reason": REQUIRED,
    },
    "Thresholds": {"auto": REQUIRED, "review": REQUIRED},
    "LabelPolicy": {"allow_auto": True, "auto_threshold": None},
    "Policy": {
        "primary": REQUIRED,
        "thresholds": REQUIRED,
        "rules": [],
        "labels": {},
        "automation_requires": {},
        "fallback": REQUIRED,
        "default_priority": Priority.ROUTINE,
    },
    "CriticalLabel": {"question": REQUIRED, "label": REQUIRED},
    "RubricGrades": {"dataset": REQUIRED, "file": REQUIRED},
    "Evaluation": {
        "datasets": {},
        "benchmark": None,
        "benchmark_dataset": None,
        "critical": [],
        "subgroups": [],
        "degradation_tolerance": 0.03,
        "grades": {},
    },
    "AuditConfig": {"store_input": "full"},
    "ActionSpec": {
        "description": REQUIRED,
        "effect": REQUIRED,
        "allow_auto": True,
        "json_schema": None,
    },
    "WrittenOutput": {"description": REQUIRED, "slot": None, "input": None, "max_chars": 4000},
    "RubricCriterion": {"must_pass": False, "pass_from": None},
    "JudgeConfig": {
        "model": None,
        "timeout_ms": 30000,
        "max_tokens": 4096,
        "temperature": None,
        "reasoning_effort": None,
        "mock_file": None,
    },
    "RubricFloors": {"agreement": None, "must_pass_recall": None, "max_judge_errors": None},
    "Rubric": {
        "output": REQUIRED,
        "context_fields": [],
        "criteria": REQUIRED,
        "judge": {
            "model": None,
            "timeout_ms": 30000,
            "max_tokens": 4096,
            "temperature": None,
            "reasoning_effort": None,
            "mock_file": None,
        },
        "floors": {"agreement": None, "must_pass_recall": None, "max_judge_errors": None},
    },
    "RuleCard": {"summary": REQUIRED, "indicator": "warning"},
    "CdsCard": {
        "summaries": REQUIRED,
        "indicators": {},
        "show": None,
        "also_show": {},
        "suggestion": "Create a task",
    },
    "CdsHooksConfig": {
        "hook": REQUIRED,
        "title": REQUIRED,
        "description": REQUIRED,
        "prefetch": {},
        "card": None,
    },
    "AgentManifest": {
        "spec_version": REQUIRED,
        "id": REQUIRED,
        "version": REQUIRED,
        "name": REQUIRED,
        "summary": REQUIRED,
        "publisher": REQUIRED,
        "license": REQUIRED,
        "risk": REQUIRED,
        "card": REQUIRED,
        "inputs": REQUIRED,
        "code_systems": [],
        "questions": REQUIRED,
        "providers": REQUIRED,
        "policy": REQUIRED,
        "evaluation": {
            "datasets": {},
            "benchmark": None,
            "benchmark_dataset": None,
            "critical": [],
            "subgroups": [],
            "degradation_tolerance": 0.03,
            "grades": {},
        },
        "tests": None,
        "audit": {"store_input": "full"},
        "cds_hooks": None,
        "actions": {},
        "outputs": {},
        "rubrics": {},
    },
}
# Every model but the provider variant's: no key it does not name, frozen, no infinity or NaN.
STRICT = {"extra": "forbid", "frozen": True, "populate_by_name": True, "allow_inf_nan": False}
# A variant takes the keys of its provider's config, which `providers.config_problems` checks.
VARIANT = {"extra": "allow", "frozen": True}
# The offline replay's closed input (`core/replay_wire.py`, ADR-0040): each field's bounds and
# choices, by `Model.field`, as `FIELDS` holds a manifest's.
WIRE_FIELDS: dict[str, dict[str, Any]] = {
    "Condition.question": {"ge": 0, "le": 255},
    "Condition.labels[]": {"ge": 0, "le": 255},
    "Condition.min_confidence": {"pattern": "^[a-f0-9]{16}$"},
    "Condition.min_probability": {"pattern": "^[a-f0-9]{16}$"},
    "Condition.min_score": {"pattern": "^[a-f0-9]{16}$"},
    "Condition.max_score": {"pattern": "^[a-f0-9]{16}$"},
    "Condition.order[]": {"ge": 0, "le": 255},
    "Condition.mass": {"pattern": "^[a-f0-9]{16}$"},
    "Condition.outcome": {"choices": ["BLOCK", "HUMAN_REVIEW", "AUTO", "ABSTAIN"]},
    "Condition.recommendation": {"ge": 0, "le": 255},
    "Condition.priority": {"choices": ["routine", "urgent", "asap", "stat"]},
    "Label.label": {"ge": 0, "le": 255},
    "Label.threshold": {"pattern": "^[a-f0-9]{16}$"},
    "Probability.label": {"ge": 0, "le": 255},
    "Probability.p": {"pattern": "^[a-f0-9]{16}$"},
    "Answer.question": {"ge": 0, "le": 255},
    "Answer.label": {"ge": 0, "le": 255},
    "Answer.confidence": {"pattern": "^[a-f0-9]{16}$"},
    "Answer.score": {"pattern": "^[a-f0-9]{16}$"},
    "Failure.question": {"ge": 0, "le": 255},
    "Failure.category": {"choices": ["unavailable", "timeout", "invalid", "quota", "other"]},
    "Variant.slot": {"ge": 0, "le": 255},
    "Variant.allowed[]": {"ge": 0, "le": 16383},
    "Variant.running": {"ge": 0, "le": 16383},
    "Proposal.action": {"ge": 0, "lt": 16},
    "Proposal.effect": {"choices": ["read", "draft", "write", "contact", "order"]},
    "Proposal.refusal": {"choices": ["undeclared", "invalid_arguments", "composite_member"]},
    "Upstream.position": {"ge": 0, "le": 255},
    "Upstream.prefix": {"ge": 0, "le": 255},
    "Upstream.state": {"choices": ["settled", "waits", "blocked"]},
    "Upstream.version": {"choices": ["same", "other"]},
    "Override.source": {"choices": ["fixed", "stored", "external"]},
    "Cap.kind": {"choices": ["calibration", "repeat", "check"]},
    "Cap.group": {"ge": 0, "le": 16383},
    "Evaluation.primary": {"ge": 0, "le": 255},
    "Evaluation.risk": {"ge": 0, "le": 4},
    "Evaluation.questions": {"min_length": 1, "max_length": 256},
    "Evaluation.questions[]": {"ge": 2, "le": 255},
    "Evaluation.review": {"pattern": "^[a-f0-9]{16}$"},
    "Evaluation.auto": {"pattern": "^[a-f0-9]{16}$"},
    "Evaluation.rules": {"max_length": 512},
    "Evaluation.variants": {"max_length": 256},
    "Evaluation.holds[]": {"choices": ["operator", "unavailable"]},
    "Evaluation.origin[]": {
        "choices": ["unapproved", "unavailable", "withdrawn", "untrusted", "unknown"]
    },
    "Evaluation.translated[]": {"ge": 0, "le": 16383},
    "Evaluation.caps": {"max_length": 2048},
    "Evaluation.proposals": {"max_length": 512},
    "Facts.priority": {"choices": ["routine", "urgent", "asap", "stat"]},
    "Facts.rejections": {"ge": 0, "le": 100000},
    "Facts.unreadable": {"ge": 0, "le": 100000},
    "Facts.limits[]": {"ge": 0, "le": 16383},
    "Facts.upstream": {"max_length": 199},
    "Facts.after": {"max_length": 16},
    "Facts.after[]": {"ge": 0, "le": 255},
    "Facts.outputs": {"max_length": 8},
    "Facts.outputs[]": {"ge": 0, "le": 255},
    "Step.code": {
        "choices": [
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
    },
    "Step.at": {"ge": 0, "le": 16383},
    "Step.causes": {"max_length": 9},
    "Step.causes[]": {
        "choices": [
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
    },
    "Output.output": {"ge": 0, "le": 255},
    "Output.state": {"choices": ["held", "not_released"]},
    "Action.position": {"ge": 0, "le": 16383},
    "Action.disposition": {"choices": ["released", "held", "blocked", "denied"]},
    "Action.reason": {
        "choices": [
            "with_decision",
            "automated",
            "confirmed",
            "awaiting_review",
            "undeclared",
            "invalid_arguments",
            "composite_member",
            "agent_changed",
            "decision_blocked",
            "no_recommendation",
            "no_reviewer",
            "not_automated",
            "earlier_refusal",
            "review_closed",
            "overridden",
            "reviewer_denied",
            "text_erased",
            "not_named",
        ]
    },
    "Action.check": {"choices": ["online", "offline"]},
    "Observed.outcome": {"choices": ["BLOCK", "HUMAN_REVIEW", "AUTO", "ABSTAIN"]},
    "Observed.recommendation": {"ge": 0, "le": 255},
    "Observed.priority": {"choices": ["routine", "urgent", "asap", "stat"]},
    "Observed.rule": {"ge": 0, "le": 16383},
    "Observed.held_from": {"choices": ["BLOCK", "HUMAN_REVIEW", "AUTO", "ABSTAIN"]},
    "Observed.review": {"choices": ["pending", "not_required"]},
    "Observed.reasons": {"max_length": 4096},
    "Observed.outputs": {"max_length": 8},
    "Observed.actions": {"max_length": 512},
    "Binding.question": {"ge": 0, "le": 255},
    "Binding.labels": {"max_length": 255},
    "Binding.labels[]": {"ge": 0, "le": 255},
    "Bindings.questions": {"max_length": 256},
    "Bindings.outputs": {"max_length": 8},
    "Bindings.outputs[]": {"ge": 0, "le": 255},
    "Member.format": {"choices": ["mendari.policy-replay/1"]},
    "Member.policy": {"choices": ["mendari.policy/1"]},
    "Member.engine": {
        "max_length": 32,
        "pattern": r"^[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)[0-9]+)?$",
    },
    "Member.arithmetic": {"choices": ["left64/1", "compensated64/1"]},
    "Member.spec": {"choices": ["0.4"]},
    "Member.agent_digest": {"pattern": "^sha256:[a-f0-9]{64}$"},
    "Member.branch": {"choices": ["policy", "refused", "unreadable"]},
    "Omitted.format": {"choices": ["mendari.policy-replay/1"]},
    "Omitted.branch": {"choices": ["unavailable"]},
    "Omitted.code": {"choices": ["bounds", "no_basis"]},
    "AgentRef.digest": {"pattern": "^sha256:[a-f0-9]{64}$"},
    "Shadow.held_from": {"choices": ["BLOCK", "HUMAN_REVIEW", "AUTO", "ABSTAIN"]},
    "Usage.input_tokens": {"ge": 0},
    "Usage.output_tokens": {"ge": 0},
    "DisplayAnswer.confidence": {"ge": 0, "le": 1},
    "DisplayAnswer.probabilities[]": {"ge": 0, "le": 1},
    "Previous.state": {"choices": ["settled", "waits", "blocked"]},
    "Previous.version": {"choices": ["same", "other"]},
    "Link.after": {"min_length": 1, "max_length": 16},
    "Link.upstream": {"min_length": 1, "max_length": 199},
    "Stored.record_format": {"choices": ["mendari.decision-record/2"]},
    "Stored.outcome": {"choices": ["BLOCK", "HUMAN_REVIEW", "AUTO", "ABSTAIN"]},
    "Stored.priority": {"choices": ["routine", "urgent", "asap", "stat"]},
    "Stored.written[][]": {"choices": ["held", "not_released"]},
}
# Each wire model's fields' defaults (REQUIRED for a field each document gives).
WIRE_DEFAULTS: dict[str, dict[str, Any]] = {
    "Condition": {
        "question": REQUIRED,
        "labels": REQUIRED,
        "min_confidence": REQUIRED,
        "min_probability": REQUIRED,
        "min_score": REQUIRED,
        "max_score": REQUIRED,
        "order": REQUIRED,
        "mass": REQUIRED,
        "outcome": REQUIRED,
        "recommendation": REQUIRED,
        "priority": REQUIRED,
    },
    "Label": {"label": REQUIRED, "allow_auto": REQUIRED, "threshold": REQUIRED},
    "Probability": {"label": REQUIRED, "p": REQUIRED},
    "Answer": {
        "question": REQUIRED,
        "label": REQUIRED,
        "confidence": REQUIRED,
        "score": REQUIRED,
        "probabilities": REQUIRED,
    },
    "Failure": {"question": REQUIRED, "category": REQUIRED},
    "Variant": {"slot": REQUIRED, "allowed": REQUIRED, "running": REQUIRED},
    "Proposal": {
        "action": REQUIRED,
        "effect": REQUIRED,
        "allow_auto": REQUIRED,
        "refusal": REQUIRED,
        "disputed": REQUIRED,
        "free_text": REQUIRED,
    },
    "Upstream": {"position": REQUIRED, "prefix": None, "state": REQUIRED, "version": REQUIRED},
    "Override": {"source": REQUIRED, "allow_auto": REQUIRED},
    "Cap": {"kind": REQUIRED, "group": REQUIRED},
    "Evaluation": {
        "primary": REQUIRED,
        "risk": REQUIRED,
        "questions": REQUIRED,
        "labels": REQUIRED,
        "review": REQUIRED,
        "auto": REQUIRED,
        "rules": REQUIRED,
        "answers": REQUIRED,
        "failures": REQUIRED,
        "variants": REQUIRED,
        "governance": REQUIRED,
        "holds": REQUIRED,
        "origin": REQUIRED,
        "quota": REQUIRED,
        "translated": REQUIRED,
        "canned": REQUIRED,
        "caps": REQUIRED,
        "proposals": REQUIRED,
    },
    "Facts": {
        "shadow": REQUIRED,
        "priority": REQUIRED,
        "fallback": REQUIRED,
        "rejections": REQUIRED,
        "unreadable": REQUIRED,
        "limits": REQUIRED,
        "upstream": REQUIRED,
        "after": REQUIRED,
        "declares_actions": REQUIRED,
        "outputs": REQUIRED,
        "evaluation": REQUIRED,
    },
    "Step": {"code": REQUIRED, "at": REQUIRED, "changed": False, "causes": []},
    "Output": {"output": REQUIRED, "state": REQUIRED},
    "Action": {
        "position": REQUIRED,
        "disposition": REQUIRED,
        "reason": REQUIRED,
        "check": REQUIRED,
    },
    "Observed": {
        "outcome": REQUIRED,
        "recommendation": REQUIRED,
        "priority": REQUIRED,
        "rule": REQUIRED,
        "fallback": REQUIRED,
        "held_from": REQUIRED,
        "review": REQUIRED,
        "reasons": REQUIRED,
        "outputs": REQUIRED,
        "actions": REQUIRED,
    },
    "Binding": {"question": REQUIRED, "labels": REQUIRED},
    "Bindings": {"questions": REQUIRED, "outputs": REQUIRED},
    "Member": {
        "format": REQUIRED,
        "policy": REQUIRED,
        "engine": REQUIRED,
        "arithmetic": REQUIRED,
        "spec": REQUIRED,
        "agent_digest": REQUIRED,
        "branch": REQUIRED,
        "facts": REQUIRED,
        "observed": REQUIRED,
        "bindings": None,
    },
    "Omitted": {"format": REQUIRED, "branch": REQUIRED, "code": REQUIRED},
    "AgentRef": {"id": REQUIRED, "version": REQUIRED, "digest": REQUIRED},
    "Shadow": {"held_from": REQUIRED},
    "Usage": {"input_tokens": REQUIRED, "output_tokens": REQUIRED},
    "Provider": {"slot": REQUIRED, "variant": REQUIRED, "type": REQUIRED, "model": REQUIRED},
    "DisplayAnswer": {
        "label": REQUIRED,
        "confidence": REQUIRED,
        "probabilities": REQUIRED,
        "provider": REQUIRED,
        "evidence": REQUIRED,
        "value": None,
    },
    "Previous": {"id": REQUIRED, "state": REQUIRED, "version": REQUIRED},
    "Link": {"id": REQUIRED, "after": REQUIRED, "upstream": REQUIRED},
    "StoredOverride": {"approved_by": REQUIRED, "reference": REQUIRED, "allow_auto": REQUIRED},
    "Stored": {
        "record_format": REQUIRED,
        "policy_replay": REQUIRED,
        "id": REQUIRED,
        "created_at": REQUIRED,
        "agent": REQUIRED,
        "outcome": REQUIRED,
        "recommendation": REQUIRED,
        "priority": REQUIRED,
        "confidence": REQUIRED,
        "primary": REQUIRED,
        "answers": REQUIRED,
        "reasons": REQUIRED,
        "rule": REQUIRED,
        "fallback": REQUIRED,
        "errors": REQUIRED,
        "latency_ms": REQUIRED,
        "cost_usd": REQUIRED,
        "usage": REQUIRED,
        "input_hash": REQUIRED,
        "governance": REQUIRED,
        "input_issues": REQUIRED,
        "data_coverage": REQUIRED,
        "site_codes": REQUIRED,
        "ehr_declaration": REQUIRED,
        "input": REQUIRED,
        "promotion": None,
        "written": None,
        "workflow_run": None,
        "shadow": None,
    },
}
# Every wire model: no key it does not name, no value of another kind, frozen, no infinity or NaN,
# and no input repeated in an error.
WIRE = {
    "extra": "forbid",
    "strict": True,
    "frozen": True,
    "hide_input_in_errors": True,
    "allow_inf_nan": False,
}
# Each name assigned at module level, as the module gives it.
CONSTANTS: dict[str, Any] = {
    "mendari.core.replay_arithmetic.LEFT": "left64/1",
    "mendari.core.replay_arithmetic.COMPENSATED": "compensated64/1",
    "mendari.core.replay_arithmetic.NATIVE": "native",
    "mendari.core.replay_arithmetic._BITS": re.compile("[0-9a-f]{16}"),
    "mendari.core.replay_arithmetic._POSITIONS": frozenset(range(255)),
    "mendari.core.spec.SPEC_VERSION": "0.4",
    "mendari.core.spec.MAX_VERSION_CHARS": 64,
    "mendari.core.spec.MAX_ACTIONS": 16,
    "mendari.core.spec.MAX_ACTION_NAME_CHARS": 64,
    "mendari.core.spec.MAX_ACTION_DESCRIPTION": 300,
    "mendari.core.spec.MAX_ACTION_SCHEMA_CHARS": 4000,
    "mendari.core.spec.MAX_ACTION_SCHEMA_DEPTH": 4,
    "mendari.core.spec.MAX_ACTION_PROPERTIES": 32,
    "mendari.core.spec.MAX_ACTION_ENUM": 100,
    "mendari.core.spec.MAX_ACTION_ENUM_CHARS": 200,
    "mendari.core.spec.MAX_ACTION_MENU": 1000000,
    "mendari.core.spec.MAX_ACTIONS_CHARS": 32000,
    "mendari.core.spec.MAX_OUTPUTS": 8,
    "mendari.core.spec.MAX_OUTPUT_CHARS": 8000,
    "mendari.core.spec.DEFAULT_OUTPUT_CHARS": 4000,
    "mendari.core.spec.MAX_OUTPUT_DESCRIPTION": 500,
    "mendari.core.spec.MAX_RUBRICS": 8,
    "mendari.core.spec.MAX_CRITERIA": 16,
    "mendari.core.spec.MAX_LEVELS": 7,
    "mendari.core.spec.MAX_CONTEXT_FIELDS": 32,
    "mendari.core.spec.JUDGE_MODEL_PATTERN": "^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$",
    "mendari.core.spec.AGREEMENT_FLOOR": 0.6,
    "mendari.core.spec.MUST_PASS_RECALL_FLOOR": 0.8,
    "mendari.core.spec.MAX_JUDGE_ERRORS": 0.05,
    "mendari.core.spec._AGENT_ID": re.compile("^[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*$"),
    "mendari.core.spec._SEMVER": re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$"),
    "mendari.core.spec._KEY": re.compile("^[a-z][a-z0-9_]*$"),
    "mendari.core.spec.MAX_LICENSE_CHARS": 200,
    "mendari.core.spec._SPDX_TOKEN": re.compile(r"\(|\)|[^\s()]+"),
    "mendari.core.spec._SPDX_ID": re.compile(
        r"^(?:(?:DocumentRef-[A-Za-z0-9.-]+:)?LicenseRef-[A-Za-z0-9.-]+|[A-Za-z0-9][A-Za-z0-9.-]*\+?)$"
    ),
    "mendari.core.spec._SPDX_OPERATORS": frozenset({"AND", "OR", "WITH"}),
    "mendari.core.spec._THO": r"terminology\.hl7\.org/CodeSystem/",
    "mendari.core.spec.LICENSED_CODE_SYSTEMS": {
        "http://www.ama-assn.org/go/cpt": (
            "CPT (American Medical Association)",
            re.compile(
                r"ama-assn\.org/go/cpt|(?<![\d.])2\.16\.840\.1\.113883\.6\.12(?!\d|\.\d)",
                re.IGNORECASE,
            ),
        ),
        "http://snomed.info/sct": (
            "SNOMED CT (SNOMED International)",
            re.compile(
                r"snomed\.info/(?:x?sct|id/)|(?<![\d.])2\.16\.840\.1\.113883\.6\.96(?!\d|\.\d)",
                re.IGNORECASE,
            ),
        ),
        "http://terminology.hl7.org/CodeSystem/mdr": (
            "MedDRA (ICH)",
            re.compile(
                r"terminology\.hl7\.org/CodeSystem/(?:mdr|(?:MTH)?MDR[A-Z]*)(?![\w-])|meddra\.org|(?<![\d.])2\.16\.840\.1\.113883\.6\.163(?:\.\d+)?(?!\d|\.\d)|(?<![\d.])2\.16\.840\.1\.113883\.6\.164(?!\d|\.\d)|(?<![\d.])2\.16\.840\.1\.113883\.6\.165(?!\d|\.\d)",
                re.IGNORECASE,
            ),
        ),
        "https://codesystem.x12.org": (
            "X12 code lists (X12)",
            re.compile(
                r"(?:codesystem|valueset)\.x12\.org|x12\.org/codes/|terminology\.hl7\.org/CodeSystem/X12\.|(?<![\d.])2\.16\.840\.1\.113883\.6\.255(?!\d|\.\d)",
                re.IGNORECASE,
            ),
        ),
        "http://www.ada.org/cdt": (
            "CDT (American Dental Association)",
            re.compile(
                r"ada\.org/cdt|terminology\.hl7\.org/CodeSystem/CD2(?![\w-])|(?<![\d.])2\.16\.840\.1\.113883\.6\.13(?!\d|\.\d)",
                re.IGNORECASE,
            ),
        ),
    },
    "mendari.core.spec.LICENSED_HINTS": (
        b"ama-assn.org",
        b"snomed.info",
        b"113883.6.",
        b"terminology.hl7.org",
        b"meddra",
        b"x12.org",
        b"ada.org",
    ),
    "mendari.core.spec._ESCAPED_SLASH": re.compile(r"\\+/|%2[Ff]|&#(?:47|[xX]0*2[Ff]);"),
    "mendari.core.spec.DEPLOYMENT_ENV_KEYS": {
        "llm": frozenset({"api_key_env", "base_url_env", "local_key_env", "model_env"}),
        "agent": frozenset({"api_key_env", "endpoint_env", "token_env"}),
    },
    "mendari.core.spec.Provenance": Literal["synthetic", "de_identified", "site_records"],
    "mendari.core.spec.ACTION_SCHEMA_KEYWORDS": frozenset(
        {
            "additionalProperties",
            "const",
            "description",
            "enum",
            "exclusiveMaximum",
            "exclusiveMinimum",
            "items",
            "maxItems",
            "maxLength",
            "maximum",
            "minItems",
            "minLength",
            "minimum",
            "properties",
            "required",
            "title",
            "type",
        }
    ),
    "mendari.core.spec._ACTION_TYPES": (
        "object",
        "array",
        "string",
        "integer",
        "number",
        "boolean",
    ),
    "mendari.core.spec._ACTION_PROPERTY": re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}\Z"),
    "mendari.core.spec._ACTION_COUNTS": ("minLength", "maxLength", "minItems", "maxItems"),
    "mendari.core.spec._ACTION_BOUNDS": (
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
    ),
    "mendari.core.spec._FIELD": re.compile(
        r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}(?:\.[A-Za-z0-9_][A-Za-z0-9_-]{0,63}){0,7}\Z"
    ),
    "mendari.core.spec.SUMMARY_CHARS": 139,
    "mendari.core.spec.REFUSED": "refused",
    "mendari.core.spec.PREFETCH": re.compile(
        r"^[A-Z][A-Za-z]{0,63}(/(\{\{context\.[A-Za-z][A-Za-z0-9]*\}\}|[A-Za-z0-9.-]{1,64}))?(\?[^/?#\s\\\x00-\x1f\x7f]*)?$"
    ),
    "mendari.core.spec._PREFETCH_SHOWN": 60,
    "mendari.core.policy.MAX_AUTONOMOUS_RISK": RiskLevel.CLINICAL_INFORMATION,
    "mendari.core.policy.OVERRIDABLE_RISK": (
        RiskLevel.CLINICAL_SUPPORT,
        RiskLevel.PATIENT_PREDICTION,
    ),
    "mendari.core.policy._THRESHOLD_REASON": re.compile(r"confidence \S+ (?:>=|<|is below) "),
    "mendari.core.policy.PERSON_DECIDES": "; a person decides",
    "mendari.core.policy.GATES": (Gate.DECISION, Gate.AUTO, Gate.PERSON),
    "mendari.core.policy.EFFECT_GATES": {
        Effect.READ: Gate.DECISION,
        Effect.DRAFT: Gate.DECISION,
        Effect.WRITE: Gate.AUTO,
        Effect.CONTACT: Gate.AUTO,
        Effect.ORDER: Gate.PERSON,
    },
    "mendari.core.policy.GATE_TEXT": {
        Gate.DECISION: "With any decision that is not blocked.",
        Gate.AUTO: "Only with an automated decision; otherwise when a reviewer confirms it.",
        Gate.PERSON: "Never without a person: when a reviewer confirms the decision.",
    },
    "mendari.core.policy.FREE_TEXT_GATE": (
        "Never without a person: when a reviewer confirms the decision and names this action, "
        "since its arguments can hold free text."
    ),
    "mendari.core.policy.Review": Literal["none", "pending", "confirmed", "overridden"],
    # The effects checked online (ADR-0037, section 4, point 3): sent to someone, or placed.
    "mendari.core.policy.ONLINE_EFFECTS": frozenset({Effect.CONTACT, Effect.ORDER}),
    "mendari.core.policy.Check": Literal["online", "offline"],
    "mendari.core.workflow_runs.MAX_AFTER": 16,
    "mendari.core.workflow_runs.MAX_RUN": 200,
    "mendari.core.workflow_runs.MAX_SAID": 3,
    "mendari.core.workflow_runs.MAX_READ": 400,
    "mendari.core.workflow_runs.SETTLED": "settled",
    "mendari.core.workflow_runs.WAITS": "waits",
    "mendari.core.workflow_runs.BLOCKED": "blocked",
    "mendari.core.workflow_runs.SAME": "same",
    "mendari.core.workflow_runs.OTHER": "other",
    "mendari.core.workflow_runs.DECISION_ID": re.compile(
        r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z"
    ),
    # The log's format (`docs/spec/log.md`).
    "mendari.log_format.MALFORMED": "malformed",
    "mendari.log_format.TOO_LARGE": "too_large",
    "mendari.log_format.ORIGIN": "origin",
    "mendari.log_format.MISSING_SIGNATURE": "missing_signature",
    "mendari.log_format.SIGNATURE": "signature",
    "mendari.log_format.KEYS": "keys",
    "mendari.log_format.LEAF": "leaf",
    "mendari.log_format.EVENT_HASH": "event_hash",
    "mendari.log_format.ANSWER": "answer",
    "mendari.log_format.ARTIFACT": "artifact",
    "mendari.log_format.INCLUSION": "inclusion",
    "mendari.log_format.CONSISTENCY": "consistency",
    "mendari.log_format.FORK": "fork",
    "mendari.log_format.ROLLED_BACK": "rolled_back",
    "mendari.log_format.STALE_EXPORT": "stale_export",
    "mendari.log_format.TIME": "time",
    "mendari.log_format.STALE": "stale",
    "mendari.log_format.BRIDGE": "bridge",
    "mendari.log_format.CHAIN": "chain",
    "mendari.log_format.ORDER": "order",
    "mendari.log_format.ORG_WALK": "org_walk",
    "mendari.log_format.TILES": "tiles",
    "mendari.log_format.RECALLS": "recalls",
    "mendari.log_format.RECALLED": "recalled",
    "mendari.log_format.PENDING": "pending",
    "mendari.log_format.ENGINE_LOG": "engine",
    "mendari.log_format.REGISTRY_LOG": "registry",
    "mendari.log_format.EVENT_LABELS": {
        "engine": "mendari.log-leaf/1",
        "registry": "mendari.registry-log-leaf/1",
    },
    "mendari.log_format.BRIDGE_LABEL": "mendari.log-bridge/1",
    "mendari.log_format.KEY_LEAF_LABEL": "mendari.log-key-leaf/1",
    "mendari.log_format.ENTRY_LABEL": "mendari.log-entry/1",
    "mendari.log_format.KEYS_FORMAT": "mendari.log-keys/1",
    "mendari.log_format.INTRODUCTION_FORMAT": "mendari.log-key/1",
    "mendari.log_format.ROOT_FORMAT": "mendari.log-root/1",
    "mendari.log_format.RECEIPT_FORMAT": "mendari.log-receipt/1",
    "mendari.log_format.RECALLS_FORMAT": "mendari.registry-recalls/1",
    "mendari.log_format.ANSWER_LABEL": "mendari.answer/1",
    "mendari.log_format.RECALLS_LABEL": "mendari.recalls/1",
    "mendari.log_format.ED25519_KEY": "ed25519",
    "mendari.log_format.ML_DSA_65_KEY": "mldsa65",
    "mendari.log_format.ED25519_TYPE": b"\x01",
    "mendari.log_format.ML_DSA_65_TYPE": b"mendari-mldsa65\n",
    "mendari.log_format.ML_DSA_65_PREFIX": "mendari-mldsa65:",
    "mendari.log_format.PUBLIC_BYTES": {"ed25519": 32, "mldsa65": 1952},
    "mendari.log_format.HINT_BYTES": 4,
    "mendari.log_format.MAX_TEXT_BYTES": 255,
    "mendari.log_format.MAX_ENTRY_BYTES": 1024,
    "mendari.log_format.MAX_KEY_LEAF_BYTES": 16_448,
    "mendari.log_format.MAX_INCLUSION_HASHES": 63,
    "mendari.log_format.MAX_CONSISTENCY_HASHES": 64,
    "mendari.log_format.MAX_NOTE_BYTES": 16_384,
    "mendari.log_format.MAX_SIGNATURES": 4,
    "mendari.log_format.MAX_HEAD_LINE_BYTES": 131_072,
    "mendari.log_format.MAX_RECEIPT_BYTES": 32_768,
    "mendari.log_format.MAX_KEYS_BYTES": 4_194_304,
    "mendari.log_format.MAX_ENTRY_KEYS": 2,
    "mendari.log_format.MAX_INTRODUCTIONS": 256,
    "mendari.log_format.MAX_RECALLS_BYTES": 16_777_216,
    "mendari.log_format.MAX_DEPTH": 256,
    "mendari.log_format.MAX_WHOLE": 2**63 - 1,
    "mendari.log_format.HASH_BYTES": 32,
    "mendari.log_format.NONCE_BYTES": 16,
    "mendari.log_format.SALT_BYTES": 32,
    "mendari.log_format.TILE_WIDTH": 256,
    "mendari.log_format.TILE_HEIGHT": 8,
    "mendari.log_format.SIGNER_AHEAD_MS": 300_000,
    "mendari.log_format.CLOCK_AHEAD_MS": 600_000,
    "mendari.log_format.EXPORT_EVERY_MS": 3_600_000,
    "mendari.log_format.MAX_HEAD_AGE_MS": 21_600_000,
    "mendari.log_format.MIN_HEAD_AGE_MS": 300_000,
    "mendari.log_format.ROUTES": (
        "POST /api/agents/{namespace}/{name}/decide",
        "POST /api/agents/{namespace}/{name}/fhir/decide",
        "POST /api/smart/decide",
    ),
    "mendari.log_format.NOT_DECIDED": frozenset({"notice", "outputs", "receipt", "replay"}),
    "mendari.log_format.DECISION_CREATED": "decision.created",
    "mendari.log_format.AGENT_PUBLISHED": "agent.published",
    "mendari.log_format.AGENT_YANKED": "agent.yanked",
    "mendari.log_format._UNIT": "\x1f",
    "mendari.log_format._NO_HASH": "0" * 64,
    "mendari.log_format._FIELD": 2**255 - 19,
    "mendari.log_format._SMALL_ORDER": frozenset(  # derived in tests/test_log_format.py
        {
            0,
            1,
            2**255 - 20,
            2707385501144840649318225287225658788936804267575313519463743609750303402022,
            55188659117513257062467267217118295137698188065244968500265048394206261417927,
        }
    ),
    "mendari.log_format._MONTH_DAYS": (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31),
    "mendari.log_format._DAYS_TO_1970": 719_162,
    "mendari.log_format._TIME": re.compile(
        "\\A([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})\\.([0-9]{3})\\+00:00\\Z"
    ),
    "mendari.log_format._WHOLE": re.compile("\\A(?:0|[1-9][0-9]{0,18})\\Z"),
    "mendari.log_format._HEX_HASH": re.compile("\\A[0-9a-f]{64}\\Z"),
    "mendari.log_format._ORIGIN": re.compile("\\A(?!mendari\\.)[!-*,-~]+\\Z"),
    "mendari.log_format._SIGNATURE_LINE": re.compile("\\A— ([^\x00- +\x7f]+) ([A-Za-z0-9+/=]+)\\Z"),
    "mendari.log_format._VERSION": re.compile(
        "\\A[a-z0-9][a-z0-9-]{0,62}/[a-z0-9][a-z0-9-]{0,62}@(?=.{1,64}\\Z)[0-9]+\\.[0-9]+\\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?\\Z"
    ),
    "mendari.log_format._KEYS_MEMBERS": frozenset(
        {"format", "introductions", "kind", "origin", "root"}
    ),
    "mendari.log_format._ROOT_MEMBERS": frozenset({"from", "keys"}),
    "mendari.log_format._RECEIPT_MEMBERS": frozenset(
        {"format", "head", "index", "leaf", "origin", "proof"}
    ),
    "mendari.log_format._RECEIPT_MAY_HOLD": frozenset({"answer", "event"}),
    "mendari.log_format._PENDING_MEMBERS": frozenset(
        {"event_hash", "format", "origin", "status", "subject", "url"}
    ),
    "mendari.log_format._PENDING_MAY_HOLD": frozenset({"answer"}),
    "mendari.log_format._EVENT_MEMBERS": frozenset({"payload"}),
    "mendari.log_format._ANSWER_MEMBERS": frozenset({"salt"}),
    "mendari.log_format._HEAD_MEMBERS": frozenset({"note"}),
    "mendari.log_format._RECALLS_MEMBERS": frozenset({"format", "origin", "recalls", "size"}),
    "mendari.log_format._RECALL_MEMBERS": frozenset({"event_hash", "index", "version"}),
    "mendari.log_format._NONE_MORE": frozenset(),
    # The stops' order on a chain (ADR-0037, section 1, point 8).
    "mendari.core.audit._order.ORDERED_FROM": 4,
    "mendari.core.audit._order._MARK": re.compile(r"[0-9]{1,9}"),
    "mendari.core.audit._order.GATED": ("write", "contact", "order"),
    "mendari.core.audit._order.STARTED_EFFECTS": ("contact", "order"),
    "mendari.core.audit._order.Stop": Literal["hold", "registry", "approval"],
    "mendari.core.audit._order._KEYS": ("org", "agent_id", "agent_digest"),
    "mendari.core.audit._order.STOP_EVENTS": frozenset(
        {
            "automation.held",
            "automation.lifted",
            "registry_agent.approved",
            "registry_agent.revoked",
            "governance.approved",
            "governance.revoked",
        }
    ),
    "mendari.core.audit._order._READ": frozenset(
        {
            "automation.held",
            "automation.lifted",
            "registry_agent.approved",
            "registry_agent.revoked",
            "governance.approved",
            "governance.revoked",
            "decision.created",
            "action.proposed",
            "action.started",
        }
    ),
    # The offline replay's closed input (ADR-0040).
    "mendari.core.replay_wire.FORMAT": "mendari.policy-replay/1",
    "mendari.core.replay_wire.POLICY": "mendari.policy/1",
    "mendari.core.replay_wire.RECORD": "mendari.decision-record/2",
    "mendari.core.replay_wire.MAX_BYTES": 1_048_576,
    "mendari.core.replay_wire.MAX_RECORD": 33_554_432,
    "mendari.core.replay_wire.MAX_VALUES": 100_000,
    "mendari.core.replay_wire.MAX_DEPTH": 16,
    "mendari.core.replay_wire.ENGINE": r"^[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)[0-9]+)?$",
    "mendari.core.replay_wire._ATOM": re.compile(
        r"true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
    ),
    # Every byte but the four brackets ([ ] { }: 91, 93, 123, 125), in order.
    "mendari.core.replay_wire._NOT_BRACKETS": (
        bytes(range(91)) + b"\\" + bytes(range(94, 123)) + b"|" + bytes(range(126, 256))
    ),
    # Each byte itself, but an opening bracket 1 and a closing one 255 (-1 read as signed).
    "mendari.core.replay_wire._STEPS": (
        bytes(range(91))
        + b"\x01\\\xff"
        + bytes(range(94, 123))
        + b"\x01|\xff"
        + bytes(range(126, 256))
    ),
    "mendari.core.replay_wire._LEXICON": b"[]{},:0123456789+-.eEtruefalsn",
    "mendari.core.replay_wire.Priority": Literal["routine", "urgent", "asap", "stat"],
    "mendari.core.replay_wire.Outcome": Literal["BLOCK", "HUMAN_REVIEW", "AUTO", "ABSTAIN"],
    "mendari.core.replay_wire.Effect": Literal["read", "draft", "write", "contact", "order"],
    "mendari.core.replay_wire.Branch": Literal["policy", "refused", "unreadable"],
    # What a request sent again is known by (ADR-0037, section 2).
    "mendari.core.request_key.INFO": b"mendari-idempotency/1",
    "mendari.core.request_key.MOST_KEY_CHARS": 255,
    "mendari.core.request_key._REFUSED_KEY": (
        "an Idempotency-Key is a quoted string (or a bare token) of 1 to 255 printable ASCII "
        "characters"
    ),
}
# Each type alias at module level, a bounded whole number or text, as written (`ast.unparse` of
# what it is bound to): what it holds is a `Field(...)` of bounds alone (`alias_bounds`), which
# `==` compares by identity, so it is held by its text, as a class's fields are, and its bounds
# at their edges with the fields that name it (`WIRE_FIELDS`).
ALIASES: dict[str, str] = {
    "mendari.core.replay_wire.Ordinal": "Annotated[int, Field(ge=0, le=16383)]",
    "mendari.core.replay_wire.Index": "Annotated[int, Field(ge=0, le=255)]",
    "mendari.core.replay_wire.Count": "Annotated[int, Field(ge=0, le=100000)]",
    "mendari.core.replay_wire.Number": "Annotated[str, Field(pattern='^[a-f0-9]{16}$')]",
}
# Each enumeration's members, by name and value.
ENUMS: dict[str, dict[str, Any]] = {
    "mendari.core.spec.Outcome": {
        "AUTO": "AUTO",
        "HUMAN_REVIEW": "HUMAN_REVIEW",
        "ABSTAIN": "ABSTAIN",
        "BLOCK": "BLOCK",
    },
    "mendari.core.spec.RiskLevel": {
        "ADMINISTRATIVE": 0,
        "CLINICAL_INFORMATION": 1,
        "CLINICAL_SUPPORT": 2,
        "PATIENT_PREDICTION": 3,
        "TIME_CRITICAL": 4,
    },
    "mendari.core.spec.Priority": {
        "ROUTINE": "routine",
        "URGENT": "urgent",
        "ASAP": "asap",
        "STAT": "stat",
    },
    "mendari.core.spec.Effect": {
        "READ": "read",
        "DRAFT": "draft",
        "WRITE": "write",
        "CONTACT": "contact",
        "ORDER": "order",
    },
    "mendari.core.policy.Gate": {"DECISION": "decision", "AUTO": "auto", "PERSON": "person"},
}
# Each dataclass: whether it is frozen, and each field, in order, with its default (REQUIRED for
# one each instance is given).
DATACLASSES: dict[str, dict[str, Any]] = {
    "mendari.core.policy_view.PolicyView": {
        "frozen": True,
        "fields": {
            "policy": "required",
            "risk": "required",
            "passes": [],
            "changed_at": [],
            "causes": {},
        },
    },
    "mendari.core.policy_view.Proposal": {
        "frozen": True,
        "fields": {"name": "required", "disputed": "required"},
    },
    "mendari.core.policy_view.Declared": {
        "frozen": True,
        "fields": {"effect": "required", "allow_auto": "required", "free_text": "required"},
    },
    "mendari.core.policy_view.CheckedView": {
        "frozen": True,
        "fields": {"proposed": "required", "spec": "required", "refusal": "required"},
    },
    "mendari.core.policy.GovernanceOverride": {
        "frozen": True,
        "fields": {"approved_by": REQUIRED, "reference": REQUIRED, "allow_auto": True},
    },
    "mendari.core.policy.PolicyResult": {
        "frozen": True,
        "fields": {
            "outcome": REQUIRED,
            "recommendation": REQUIRED,
            "priority": REQUIRED,
            "reasons": REQUIRED,
            "rule": None,
        },
    },
    "mendari.core.policy.PolicyInputs": {
        "frozen": True,
        "fields": {
            "answers": REQUIRED,
            "failures": REQUIRED,
            "governance": None,
            "variants": None,
            "hold": None,
            "blocks_to_person": None,
            "site_code": (),
            "not_offered": (),
            "canned": None,
            "caps": (),
            "actions": (),
            "workflow_run": (),
        },
    },
    "mendari.core.workflow_runs.RunRow": {
        "frozen": True,
        "fields": {
            "id": REQUIRED,
            "created_at": REQUIRED,
            "outcome": REQUIRED,
            "review_status": REQUIRED,
            "digest": REQUIRED,
            "after": REQUIRED,
            "held_from": REQUIRED,
        },
    },
    "mendari.core.workflow_runs.Upstream": {
        "frozen": True,
        "fields": {
            "id": REQUIRED,
            "state": REQUIRED,
            "version": REQUIRED,
        },
    },
    "mendari.core.workflow_runs.RunLink": {
        "frozen": True,
        "fields": {
            "id": REQUIRED,
            "after": REQUIRED,
            "upstream": REQUIRED,
        },
    },
    # The log's format (`docs/spec/log.md`).
    "mendari.log_format.Number": {
        "frozen": True,
        "fields": {
            "lexeme": REQUIRED,
        },
    },
    "mendari.log_format.EventLeaf": {
        "frozen": True,
        "fields": {
            "log": REQUIRED,
            "seq": REQUIRED,
            "time": REQUIRED,
            "org": REQUIRED,
            "subject": REQUIRED,
            "kind": REQUIRED,
            "org_prev": REQUIRED,
            "prev_hash": REQUIRED,
            "event_hash": REQUIRED,
            "nonce": REQUIRED,
        },
    },
    "mendari.log_format.Bridge": {
        "frozen": True,
        "fields": {
            "origin": REQUIRED,
            "seq": REQUIRED,
            "time": REQUIRED,
            "head_hash": REQUIRED,
        },
    },
    "mendari.log_format.KeyLeaf": {
        "frozen": True,
        "fields": {
            "introduction": REQUIRED,
        },
    },
    "mendari.log_format.VerifierKey": {
        "frozen": True,
        "fields": {
            "name": REQUIRED,
            "algorithm": REQUIRED,
            "public": REQUIRED,
        },
    },
    "mendari.log_format.Signature": {
        "frozen": True,
        "fields": {
            "name": REQUIRED,
            "hint": REQUIRED,
            "signature": REQUIRED,
        },
    },
    "mendari.log_format.Note": {
        "frozen": True,
        "fields": {
            "text": REQUIRED,
            "signatures": REQUIRED,
        },
    },
    "mendari.log_format.Head": {
        "frozen": True,
        "fields": {
            "origin": REQUIRED,
            "size": REQUIRED,
            "root": REQUIRED,
            "time": REQUIRED,
            "recalls": None,
        },
    },
    "mendari.log_format.TrustEntry": {
        "frozen": True,
        "fields": {
            "origin": REQUIRED,
            "kind": REQUIRED,
            "start": REQUIRED,
            "keys": REQUIRED,
        },
    },
    "mendari.log_format.Introduction": {
        "frozen": True,
        "fields": {
            "origin": REQUIRED,
            "start": REQUIRED,
            "after": REQUIRED,
            "key": REQUIRED,
            "time": REQUIRED,
            "text": REQUIRED,
            "note": REQUIRED,
        },
    },
    "mendari.log_format.LogKeys": {
        "frozen": True,
        "fields": {
            "origin": REQUIRED,
            "kind": REQUIRED,
            "root": REQUIRED,
            "introductions": REQUIRED,
        },
    },
    "mendari.log_format.Answer": {
        "frozen": True,
        "fields": {
            "route": REQUIRED,
            "body": REQUIRED,
            "salt": None,
        },
    },
    "mendari.log_format.Receipt": {
        "frozen": True,
        "fields": {
            "origin": REQUIRED,
            "index": REQUIRED,
            "entry": REQUIRED,
            "proof": REQUIRED,
            "note": REQUIRED,
            "payload": REQUIRED,
            "salt": REQUIRED,
        },
    },
    "mendari.log_format.PendingReceipt": {
        "frozen": True,
        "fields": {
            "subject": REQUIRED,
            "event_hash": REQUIRED,
            "salt": REQUIRED,
        },
    },
    "mendari.log_format.Proved": {
        "frozen": True,
        "fields": {
            "index": REQUIRED,
            "head": REQUIRED,
            "note": REQUIRED,
            "leaf": REQUIRED,
            "payload": REQUIRED,
        },
    },
    "mendari.log_format.ForkEvidence": {
        "frozen": True,
        "fields": {"heads": (), "proof": (), "held": (), "lists": ()},
    },
    "mendari.log_format.Client": {
        "frozen": True,
        "fields": {
            "entry": REQUIRED,
            "note": "",
            "head": None,
            "introductions": (),
            "uncovered": (),
            "evidence": None,
            "rolled_back": False,
        },
    },
    "mendari.log_format.Outcome": {
        "frozen": True,
        "fields": {
            "client": REQUIRED,
            "code": None,
            "at": None,
        },
    },
    "mendari.log_format.LogReport": {
        "frozen": True,
        "fields": {
            "leaves": REQUIRED,
            "heads": REQUIRED,
            "streams": REQUIRED,
        },
    },
    "mendari.log_format.StreamLeaf": {
        "frozen": True,
        "fields": {
            "index": REQUIRED,
            "entry": REQUIRED,
            "payload": REQUIRED,
            "proof": REQUIRED,
        },
    },
    "mendari.log_format.Recall": {
        "frozen": True,
        "fields": {
            "version": REQUIRED,
            "index": REQUIRED,
            "event_hash": REQUIRED,
        },
    },
    "mendari.log_format.RecallList": {
        "frozen": True,
        "fields": {
            "origin": REQUIRED,
            "size": REQUIRED,
            "recalls": REQUIRED,
        },
    },
    "mendari.log_format.Pull": {
        "frozen": True,
        "fields": {
            "version": REQUIRED,
            "note": REQUIRED,
            "proof": REQUIRED,
            "recalls": REQUIRED,
            "receipt": REQUIRED,
            "archive": REQUIRED,
            "digest": REQUIRED,
            "log_keys": None,
        },
    },
    # The stops' order on a chain (ADR-0037) and the offline replay (ADR-0040).
    "mendari.core.audit._order.OrderFinding": {
        "frozen": True,
        "fields": {
            "seq": REQUIRED,
            "event": REQUIRED,
            "decision_id": REQUIRED,
            "stop": REQUIRED,
            "stop_id": REQUIRED,
            "legacy": REQUIRED,
        },
    },
    "mendari.core.audit._order.StopOrder": {
        "frozen": False,
        "fields": {
            "holds": {},
            "registry": {},
            "unvouched": {},
            "approvals": {},
            "automated_online": set(),
            "findings": [],
        },
    },
    "mendari.core.replay.Report": {
        "frozen": True,
        "fields": {
            "status": REQUIRED,
            "differences": (),
            "candidate": None,
            "candidate_differences": (),
            "runtime_differences": (),
            "source_profile": None,
            "target_profile": None,
            "authenticated": False,
            "branch": None,
        },
    },
}
# Each default a function gives a parameter, as written: mutmut changes `True`, `False`, a
# number or a string there, never `None` or `()`.
PARAMETER_DEFAULTS: dict[str, dict[str, str]] = {
    "mendari.core.spec._oid": {"children": "False"},
    "mendari.core.policy.apply_policy": {
        "governance": "None",
        "variants": "None",
        "hold": "None",
        "blocks_to_person": "None",
        "site_code": "()",
        "not_offered": "()",
        "canned": "None",
        "caps": "()",
        "actions": "()",
        "workflow_run": "()",
    },
    "mendari.core.policy.gate_of": {
        "allow_auto": "True",
        "vouched": "True",
        "agreed": "True",
        "free_text": "False",
    },
    "mendari.core.policy.gate_words": {
        "allow_auto": "True",
        "vouched": "True",
        "free_text": "False",
    },
    "mendari.core.policy.action_stops": {"vouched": "True", "trace": "None"},
    "mendari.core.workflow_runs.caps": {"trace": "None"},
    "mendari.core.policy_view.observed": {"ref": "None", "lowers": "False"},
    "mendari.core.policy_view.observed_caps": {"lowers": "False"},
    "mendari.core.policy_view.observed_inputs": {"lowers": "False"},
    "mendari.core.policy.disposition": {"automating": "True", "refused_before": "False"},
    "mendari.core.policy._cap": {
        "hold": "None",
        "site_code": "()",
        "not_offered": "()",
        "canned": "None",
    },
    # The log's format (`docs/spec/log.md`).
    "mendari.log_format.LogRefused.__init__": {"at": "None"},
    "mendari.log_format.verify_head": {"introductions": "()"},
    "mendari.log_format.verify_receipt": {
        "introductions": "()",
        "pending": "None",
        "answer": "None",
    },
    "mendari.log_format.client_head": {"proof": "()", "log_keys": "None", "newest": "False"},
    "mendari.log_format._updated": {"newest": "False"},
    "mendari.log_format.client_receipt": {
        "proof": "()",
        "log_keys": "None",
        "pending": "None",
        "answer": "None",
    },
    "mendari.log_format.client_export": {"proof": "()", "every": "EXPORT_EVERY_MS"},
    "mendari.log_format.verify_stream": {"asked": "None", "introductions": "()"},
    "mendari.log_format.verify_pull": {"max_age": "MAX_HEAD_AGE_MS"},
    # The offline replay (ADR-0040).
    "mendari.core.replay.verify": {"candidate": "False"},
    "mendari.core.replay.document": {"candidate": "False"},
    "mendari.core.request_key.fingerprint": {"binary": "False", "ordered_values": "False"},
}
# Each decorator, as written: which field a validator holds, and when it runs.
DECORATORS: dict[str, list[str]] = {
    "mendari.core.policy_view.PolicyView": ["dataclass(frozen=True)"],
    "mendari.core.policy_view.Proposal": ["dataclass(frozen=True)"],
    "mendari.core.policy_view.Declared": ["dataclass(frozen=True)"],
    "mendari.core.policy_view.CheckedView": ["dataclass(frozen=True)"],
    "mendari.core.spec.Question._implied_criteria": [
        "model_validator(mode='before')",
        "classmethod",
    ],
    "mendari.core.spec.Question._labels": ["field_validator('criteria')", "classmethod"],
    "mendari.core.spec.Question._named_labels": ["model_validator(mode='after')"],
    "mendari.core.spec.Question._levels": ["model_validator(mode='after')"],
    "mendari.core.spec.Question.labels": ["property"],
    "mendari.core.spec.ProviderVariant._no_deployment_env": ["model_validator(mode='after')"],
    "mendari.core.spec.ProviderSlot._default_exists": ["model_validator(mode='after')"],
    "mendari.core.spec.Condition._something_to_match": ["model_validator(mode='after')"],
    "mendari.core.spec.Thresholds._ordered": ["model_validator(mode='after')"],
    "mendari.core.spec.Policy._label_thresholds_ordered": ["model_validator(mode='after')"],
    "mendari.core.spec.ActionSpec._described": ["field_validator('description')", "classmethod"],
    "mendari.core.spec.ActionSpec._arguments_schema": [
        "field_validator('json_schema')",
        "classmethod",
    ],
    "mendari.core.spec.ActionSpec.free_text": ["property"],
    "mendari.core.spec.WrittenOutput._one_source": ["model_validator(mode='after')"],
    "mendari.core.spec.WrittenOutput.source": ["property"],
    "mendari.core.spec.RubricCriterion._scale": ["model_validator(mode='after')"],
    "mendari.core.spec.Rubric._fields": ["field_validator('context_fields')", "classmethod"],
    "mendari.core.spec.AgentManifest._spec_version": [
        "field_validator('spec_version', mode='before')",
        "classmethod",
    ],
    "mendari.core.spec.AgentManifest._id": ["field_validator('id')", "classmethod"],
    "mendari.core.spec.AgentManifest._license": ["field_validator('license')", "classmethod"],
    "mendari.core.spec.AgentManifest._code_systems": [
        "field_validator('code_systems')",
        "classmethod",
    ],
    "mendari.core.spec.AgentManifest._version": ["field_validator('version')", "classmethod"],
    "mendari.core.spec.AgentManifest._cross_references": ["model_validator(mode='after')"],
    "mendari.core.policy.GovernanceOverride": ["dataclass(frozen=True)"],
    "mendari.core.policy.PolicyResult": ["dataclass(frozen=True)"],
    "mendari.core.policy.PolicyInputs": ["dataclass(frozen=True)"],
    "mendari.core.workflow_runs.RunRow": ["dataclass(frozen=True)"],
    "mendari.core.workflow_runs.Upstream": ["dataclass(frozen=True)"],
    "mendari.core.workflow_runs.RunLink": ["dataclass(frozen=True)"],
    # The log's format (`docs/spec/log.md`).
    "mendari.log_format.Number": ["dataclass(frozen=True)"],
    "mendari.log_format.EventLeaf": ["dataclass(frozen=True)"],
    "mendari.log_format.Bridge": ["dataclass(frozen=True)"],
    "mendari.log_format.KeyLeaf": ["dataclass(frozen=True)"],
    "mendari.log_format.VerifierKey": ["dataclass(frozen=True)"],
    "mendari.log_format.Signature": ["dataclass(frozen=True)"],
    "mendari.log_format.Note": ["dataclass(frozen=True)"],
    "mendari.log_format.Head": ["dataclass(frozen=True)"],
    "mendari.log_format.TrustEntry": ["dataclass(frozen=True)"],
    "mendari.log_format.Introduction": ["dataclass(frozen=True)"],
    "mendari.log_format.LogKeys": ["dataclass(frozen=True)"],
    "mendari.log_format.Answer": ["dataclass(frozen=True)"],
    "mendari.log_format.Receipt": ["dataclass(frozen=True)"],
    "mendari.log_format.PendingReceipt": ["dataclass(frozen=True)"],
    "mendari.log_format.Proved": ["dataclass(frozen=True)"],
    "mendari.log_format.ForkEvidence": ["dataclass(frozen=True)"],
    "mendari.log_format.Client": ["dataclass(frozen=True)"],
    "mendari.log_format.Outcome": ["dataclass(frozen=True)"],
    "mendari.log_format.LogReport": ["dataclass(frozen=True)"],
    "mendari.log_format.StreamLeaf": ["dataclass(frozen=True)"],
    "mendari.log_format.Recall": ["dataclass(frozen=True)"],
    "mendari.log_format.RecallList": ["dataclass(frozen=True)"],
    "mendari.log_format.Pull": ["dataclass(frozen=True)"],
    # The stops' order on a chain (ADR-0037) and the offline replay (ADR-0040).
    "mendari.core.audit._order.OrderFinding": ["dataclass(frozen=True)"],
    "mendari.core.audit._order.StopOrder": ["dataclass"],
    "mendari.core.replay.Report": ["dataclass(frozen=True)"],
    "mendari.core.replay.Report.exit_code": ["property"],
}

# Each class of the gate code as written (`ast.unparse`), its methods' bodies aside: its name
# and bases, then each statement of its body but its docstring and its methods. So each field's
# type and its `Field(...)` call, each model's settings, each enumeration's member and each
# dataclass's field, whatever its kind: a type mutmut never mutates decides what a manifest's
# word means (`allow_auto: "false"` is false only while the field is a `bool`; the second
# re-check's finding 1). A method's decorators and its parameters' defaults are `DECORATORS`'
# and `PARAMETER_DEFAULTS`'; its body is mutmut's.
CLASS_BODIES: dict[str, list[str]] = {
    "mendari.core.request_key.KeyRefused": ["class KeyRefused(MendariError)"],
    "mendari.core.policy_view.OrderedCondition": [
        "class OrderedCondition(Condition)",
        "traversal: tuple[str, ...]",
        "arithmetic: str",
    ],
    "mendari.core.policy_view.PolicyView": [
        "class PolicyView",
        "policy: Policy",
        "risk: Risk",
        "passes: list[list[tuple[str, str | int | None]]] = "
        "field(default_factory=list, repr=False, compare=False)",
        "changed_at: list[int | None] = field(default_factory=list, repr=False, compare=False)",
        "causes: dict[tuple[str, str], tuple[str, int]] = "
        "field(default_factory=dict, repr=False, compare=False)",
    ],
    "mendari.core.policy_view.Proposal": ["class Proposal", "name: str", "disputed: bool"],
    "mendari.core.policy_view.Declared": [
        "class Declared",
        "effect: Effect",
        "allow_auto: bool",
        "free_text: bool",
    ],
    "mendari.core.policy_view.CheckedView": [
        "class CheckedView",
        "proposed: Proposal",
        "spec: Declared | None",
        "refusal: actions.Reason | None",
    ],
    "mendari.core.spec.Outcome": [
        "class Outcome(StrEnum)",
        "AUTO = 'AUTO'",
        "HUMAN_REVIEW = 'HUMAN_REVIEW'",
        "ABSTAIN = 'ABSTAIN'",
        "BLOCK = 'BLOCK'",
    ],
    "mendari.core.spec.RiskLevel": [
        "class RiskLevel(IntEnum)",
        "ADMINISTRATIVE = 0",
        "CLINICAL_INFORMATION = 1",
        "CLINICAL_SUPPORT = 2",
        "PATIENT_PREDICTION = 3",
        "TIME_CRITICAL = 4",
    ],
    "mendari.core.spec.Priority": [
        "class Priority(StrEnum)",
        "ROUTINE = 'routine'",
        "URGENT = 'urgent'",
        "ASAP = 'asap'",
        "STAT = 'stat'",
    ],
    "mendari.core.spec.Effect": [
        "class Effect(StrEnum)",
        "READ = 'read'",
        "DRAFT = 'draft'",
        "WRITE = 'write'",
        "CONTACT = 'contact'",
        "ORDER = 'order'",
    ],
    "mendari.core.spec._Strict": [
        "class _Strict(BaseModel)",
        "model_config = ConfigDict(extra='forbid', frozen=True, populate_by_name=True, "
        "allow_inf_nan=False)",
    ],
    "mendari.core.spec.Publisher": [
        "class Publisher(_Strict)",
        "name: str",
        "type: Literal['community', 'verified', 'institutional'] = 'community'",
        "url: str | None = None",
    ],
    "mendari.core.spec.Risk": [
        "class Risk(_Strict)",
        "level: RiskLevel",
        "category: str",
        "rationale: str",
    ],
    "mendari.core.spec.Evidence": [
        "class Evidence(_Strict)",
        "title: str",
        "url: str | None = None",
        "note: str | None = None",
    ],
    "mendari.core.spec.CodeSystemUse": [
        "class CodeSystemUse(_Strict)",
        "url: str = Field(min_length=1, max_length=500, pattern='^(?:https?://|urn:)\\\\S+$')",
        "name: str = Field(min_length=1, max_length=200)",
        "licence_note: str | None = Field(default=None, min_length=1, max_length=1000)",
    ],
    "mendari.core.spec.Card": [
        "class Card(_Strict)",
        "intended_use: str",
        "intended_users: list[str] = Field(min_length=1)",
        "patient_population: str",
        "out_of_scope: list[str] = []",
        "known_failure_modes: list[str] = []",
        "evidence: list[Evidence] = []",
        "provenance: Provenance | None = None",
    ],
    "mendari.core.spec.Inputs": [
        "class Inputs(_Strict)",
        "json_schema: str = Field(alias='schema')",
        "fhir: str | None = None",
    ],
    "mendari.core.spec.ScoreLevel": [
        "class ScoreLevel(_Strict)",
        "score: float",
        "criterion: str = Field(min_length=1)",
    ],
    "mendari.core.spec.Question": [
        "class Question(_Strict)",
        "type: Literal['choice', 'boolean', 'score'] = 'choice'",
        "instructions: str = Field(min_length=1)",
        "criteria: dict[str, str]",
        "levels: dict[str, ScoreLevel] | None = None",
        "display: str | None = Field(default=None, min_length=1, max_length=80)",
        "names: dict[str, Annotated[str, Field(min_length=1, max_length=80)]] = {}",
    ],
    "mendari.core.spec.ProviderVariant": [
        "class ProviderVariant(BaseModel)",
        "model_config = ConfigDict(extra='allow', frozen=True)",
        "type: str",
    ],
    "mendari.core.spec.ProviderSlot": [
        "class ProviderSlot(_Strict)",
        "answers: list[str] = Field(min_length=1)",
        "use: str",
        "variants: dict[str, ProviderVariant] = Field(min_length=1)",
    ],
    "mendari.core.spec.Condition": [
        "class Condition(_Strict)",
        "question: str",
        "labels: list[str] = []",
        "min_confidence: float = Field(default=0.0, ge=0.0, le=1.0)",
        "min_probability: float | None = Field(default=None, gt=0.0, le=1.0)",
        "min_score: float | None = None",
        "max_score: float | None = None",
    ],
    "mendari.core.spec.PolicyRule": [
        "class PolicyRule(_Strict)",
        "name: str",
        "when: Condition",
        "outcome: Outcome",
        "recommendation: str | None = None",
        "priority: Priority | None = None",
        "reason: str",
    ],
    "mendari.core.spec.Thresholds": [
        "class Thresholds(_Strict)",
        "auto: float = Field(ge=0.0, le=1.0)",
        "review: float = Field(ge=0.0, le=1.0)",
    ],
    "mendari.core.spec.LabelPolicy": [
        "class LabelPolicy(_Strict)",
        "allow_auto: bool = True",
        "auto_threshold: float | None = Field(default=None, ge=0.0, le=1.0)",
    ],
    "mendari.core.spec.Policy": [
        "class Policy(_Strict)",
        "primary: str",
        "thresholds: Thresholds",
        "rules: list[PolicyRule] = []",
        "labels: dict[str, LabelPolicy] = {}",
        "automation_requires: dict[str, list[str]] = {}",
        "fallback: str",
        "default_priority: Priority = Priority.ROUTINE",
    ],
    "mendari.core.spec.CriticalLabel": [
        "class CriticalLabel(_Strict)",
        "question: str",
        "label: str",
    ],
    "mendari.core.spec.RubricGrades": [
        "class RubricGrades(_Strict)",
        "dataset: str",
        "file: str = Field(min_length=1, max_length=500)",
    ],
    "mendari.core.spec.Evaluation": [
        "class Evaluation(_Strict)",
        "datasets: dict[str, str] = {}",
        "benchmark: str | None = None",
        "benchmark_dataset: str | None = None",
        "critical: list[CriticalLabel] = []",
        "subgroups: list[str] = []",
        "degradation_tolerance: float = Field(default=0.03, gt=0.0, lt=1.0)",
        "grades: dict[str, RubricGrades] = {}",
    ],
    "mendari.core.spec.AuditConfig": [
        "class AuditConfig(_Strict)",
        "store_input: Literal['full', 'hash'] = 'full'",
    ],
    "mendari.core.spec.ActionSpec": [
        "class ActionSpec(_Strict)",
        "description: str = Field(min_length=1, max_length=MAX_ACTION_DESCRIPTION)",
        "effect: Effect",
        "allow_auto: bool = True",
        "json_schema: dict[str, Any] | None = Field(default=None, alias='schema')",
    ],
    "mendari.core.spec.WrittenOutput": [
        "class WrittenOutput(_Strict)",
        "description: str = Field(min_length=1, max_length=MAX_OUTPUT_DESCRIPTION)",
        "slot: str | None = None",
        "input: str | None = None",
        "max_chars: int = Field(default=DEFAULT_OUTPUT_CHARS, ge=1, le=MAX_OUTPUT_CHARS)",
    ],
    "mendari.core.spec.RubricCriterion": [
        "class RubricCriterion(Question)",
        "must_pass: bool = False",
        "pass_from: str | None = None",
    ],
    "mendari.core.spec.JudgeConfig": [
        "class JudgeConfig(_Strict)",
        "model: str | None = Field(default=None, pattern=JUDGE_MODEL_PATTERN)",
        "timeout_ms: int = Field(default=30000, ge=1000, le=120000)",
        "max_tokens: int = Field(default=4096, ge=64, le=32000)",
        "temperature: float | None = Field(default=None, ge=0.0, le=2.0)",
        "reasoning_effort: Literal['none', 'low', 'medium', 'high'] | None = None",
        "mock_file: str | None = Field(default=None, min_length=1, max_length=500)",
    ],
    "mendari.core.spec.RubricFloors": [
        "class RubricFloors(_Strict)",
        "agreement: float | None = Field(default=None, ge=0.0, lt=1.0)",
        "must_pass_recall: float | None = Field(default=None, ge=0.0, lt=1.0)",
        "max_judge_errors: float | None = Field(default=None, ge=0.0, le=1.0)",
    ],
    "mendari.core.spec.Rubric": [
        "class Rubric(_Strict)",
        "output: str",
        "context_fields: list[str] = Field(default=[], max_length=MAX_CONTEXT_FIELDS)",
        "criteria: dict[str, RubricCriterion] = Field(min_length=1, max_length=MAX_CRITERIA)",
        "judge: JudgeConfig = JudgeConfig()",
        "floors: RubricFloors = RubricFloors()",
    ],
    "mendari.core.spec.RuleCard": [
        "class RuleCard(_Strict)",
        "summary: str = Field(min_length=1)",
        "indicator: Literal['info', 'warning', 'critical'] = 'warning'",
    ],
    "mendari.core.spec.CdsCard": [
        "class CdsCard(_Strict)",
        "summaries: dict[str, str] = Field(min_length=1)",
        "indicators: dict[str, Literal['info', 'warning', 'critical']] = {}",
        "show: list[str] | None = None",
        "also_show: dict[str, RuleCard] = {}",
        "suggestion: str = 'Create a task'",
    ],
    "mendari.core.spec.CdsHooksConfig": [
        "class CdsHooksConfig(_Strict)",
        "hook: str",
        "title: str",
        "description: str",
        "prefetch: dict[str, str] = {}",
        "card: CdsCard | None = None",
    ],
    "mendari.core.spec.AgentManifest": [
        "class AgentManifest(_Strict)",
        "spec_version: Literal['0.4']",
        "id: str",
        "version: str",
        "name: str",
        "summary: str",
        "publisher: Publisher",
        "license: str = Field(max_length=MAX_LICENSE_CHARS)",
        "risk: Risk",
        "card: Card",
        "inputs: Inputs",
        "code_systems: list[CodeSystemUse] = []",
        "questions: dict[str, Question] = Field(min_length=1)",
        "providers: dict[str, ProviderSlot] = Field(min_length=1)",
        "policy: Policy",
        "evaluation: Evaluation = Evaluation()",
        "tests: str | None = None",
        "audit: AuditConfig = AuditConfig()",
        "cds_hooks: CdsHooksConfig | None = None",
        "actions: dict[str, ActionSpec] = {}",
        "outputs: dict[str, WrittenOutput] = {}",
        "rubrics: dict[str, Rubric] = {}",
    ],
    "mendari.core.policy.GovernanceOverride": [
        "class GovernanceOverride",
        "approved_by: str",
        "reference: str",
        "allow_auto: bool = True",
    ],
    "mendari.core.policy.PolicyResult": [
        "class PolicyResult",
        "outcome: Outcome",
        "recommendation: str | None",
        "priority: Priority",
        "reasons: tuple[str, ...]",
        "rule: str | None = None",
    ],
    "mendari.core.policy.PolicyInputs": [
        "class PolicyInputs",
        "answers: Mapping[str, Answer]",
        "failures: Mapping[str, str]",
        "governance: GovernanceOverride | None = None",
        "variants: Mapping[str, str] | None = None",
        "hold: str | None = None",
        "blocks_to_person: str | None = None",
        "site_code: Sequence[str] = ()",
        "not_offered: Sequence[str] = ()",
        "canned: str | None = None",
        "caps: Sequence[str] = ()",
        "actions: Sequence[str] = ()",
        "workflow_run: Sequence[str] = ()",
    ],
    "mendari.core.policy.Gate": [
        "class Gate(StrEnum)",
        "DECISION = 'decision'",
        "AUTO = 'auto'",
        "PERSON = 'person'",
    ],
    "mendari.core.workflow_runs.RunRow": [
        "class RunRow",
        "id: str",
        "created_at: str",
        "outcome: Outcome",
        "review_status: str",
        "digest: str",
        "after: tuple[str, ...]",
        "held_from: Outcome | None",
    ],
    "mendari.core.workflow_runs.Upstream": [
        "class Upstream",
        "id: str",
        "state: str",
        "version: str",
    ],
    "mendari.core.workflow_runs.RunLink": [
        "class RunLink",
        "id: str",
        "after: tuple[str, ...]",
        "upstream: tuple[Upstream, ...]",
    ],
    # The log's format (`docs/spec/log.md`).
    "mendari.log_format.LogRefused": ["class LogRefused(ValueError)"],
    "mendari.log_format.Number": ["class Number", "lexeme: str"],
    "mendari.log_format.EventLeaf": [
        "class EventLeaf",
        "log: str",
        "seq: int",
        "time: str",
        "org: str",
        "subject: str",
        "kind: str",
        "org_prev: int",
        "prev_hash: str",
        "event_hash: str",
        "nonce: bytes",
    ],
    "mendari.log_format.Bridge": [
        "class Bridge",
        "origin: str",
        "seq: int",
        "time: str",
        "head_hash: str",
    ],
    "mendari.log_format.KeyLeaf": ["class KeyLeaf", "introduction: str"],
    "mendari.log_format.VerifierKey": [
        "class VerifierKey",
        "name: str",
        "algorithm: str",
        "public: bytes",
    ],
    "mendari.log_format.Signature": [
        "class Signature",
        "name: str",
        "hint: bytes",
        "signature: bytes",
    ],
    "mendari.log_format.Note": ["class Note", "text: str", "signatures: tuple[Signature, ...]"],
    "mendari.log_format.Head": [
        "class Head",
        "origin: str",
        "size: int",
        "root: bytes",
        "time: int",
        "recalls: bytes | None = None",
    ],
    "mendari.log_format.TrustEntry": [
        "class TrustEntry",
        "origin: str",
        "kind: str",
        "start: int",
        "keys: tuple[VerifierKey, ...]",
    ],
    "mendari.log_format.Introduction": [
        "class Introduction",
        "origin: str",
        "start: int",
        "after: bytes",
        "key: VerifierKey",
        "time: int",
        "text: str",
        "note: str",
    ],
    "mendari.log_format.LogKeys": [
        "class LogKeys",
        "origin: str",
        "kind: str",
        "root: TrustEntry",
        "introductions: tuple[Introduction, ...]",
    ],
    "mendari.log_format.Answer": [
        "class Answer",
        "route: str",
        "body: bytes",
        "salt: bytes | None = None",
    ],
    "mendari.log_format.Receipt": [
        "class Receipt",
        "origin: str",
        "index: int",
        "entry: bytes",
        "proof: tuple[bytes, ...]",
        "note: str",
        "payload: str | None",
        "salt: bytes | None",
    ],
    "mendari.log_format.PendingReceipt": [
        "class PendingReceipt",
        "subject: str",
        "event_hash: str",
        "salt: bytes | None",
    ],
    "mendari.log_format.Proved": [
        "class Proved",
        "index: int",
        "head: Head",
        "note: str",
        "leaf: EventLeaf",
        "payload: dict[str, Any] | None",
    ],
    "mendari.log_format.ForkEvidence": [
        "class ForkEvidence",
        "heads: tuple[str, ...] = ()",
        "proof: tuple[bytes, ...] = ()",
        "held: tuple[str, ...] = ()",
        "lists: tuple[tuple[str, ...], ...] = ()",
    ],
    "mendari.log_format.Client": [
        "class Client",
        "entry: TrustEntry",
        "note: str = ''",
        "head: Head | None = None",
        "introductions: tuple[Introduction, ...] = ()",
        "uncovered: tuple[tuple[int, int], ...] = ()",
        "evidence: ForkEvidence | None = None",
        "rolled_back: bool = False",
    ],
    "mendari.log_format.Outcome": [
        "class Outcome",
        "client: Client",
        "code: str | None = None",
        "at: int | None = None",
    ],
    "mendari.log_format.LogReport": [
        "class LogReport",
        "leaves: int",
        "heads: int",
        "streams: int",
    ],
    "mendari.log_format.StreamLeaf": [
        "class StreamLeaf",
        "index: int",
        "entry: bytes",
        "payload: str",
        "proof: tuple[bytes, ...]",
    ],
    "mendari.log_format.Recall": ["class Recall", "version: str", "index: int", "event_hash: str"],
    "mendari.log_format.RecallList": [
        "class RecallList",
        "origin: str",
        "size: int",
        "recalls: tuple[Recall, ...]",
    ],
    "mendari.log_format.Pull": [
        "class Pull",
        "version: str",
        "note: str",
        "proof: tuple[bytes, ...]",
        "recalls: bytes",
        "receipt: bytes",
        "archive: bytes",
        "digest: str",
        "log_keys: bytes | None = None",
    ],
    # The stops' order on a chain (ADR-0037) and the offline replay (ADR-0040).
    "mendari.core.audit._order.OrderFinding": [
        "class OrderFinding",
        "seq: int | None",
        "event: str",
        "decision_id: str",
        "stop: Stop",
        "stop_id: str",
        "legacy: bool",
    ],
    "mendari.core.audit._order.StopOrder": [
        "class StopOrder",
        "holds: dict[str, Mapping[str, Any]] = field(default_factory=dict)",
        "registry: dict[str, tuple[Any, Any, Any]] = field(default_factory=dict)",
        "unvouched: dict[tuple[Any, Any, Any], str] = field(default_factory=dict)",
        "approvals: dict[str, dict[str, Any]] = field(default_factory=dict)",
        "automated_online: set[str] = field(default_factory=set)",
        "findings: list[OrderFinding] = field(default_factory=list)",
    ],
    "mendari.core.replay.Report": [
        "class Report",
        "status: str",
        "differences: tuple[str, ...] = ()",
        "candidate: str | None = None",
        "candidate_differences: tuple[str, ...] = ()",
        "runtime_differences: tuple[str, ...] = ()",
        "source_profile: str | None = None",
        "target_profile: str | None = None",
        "authenticated: bool = False",
        "branch: wire.Branch | None = None",
    ],
    "mendari.core.replay_wire.Unsupported": [
        "class Unsupported(ValueError)",
    ],
    "mendari.core.replay_wire.Unavailable": [
        "class Unavailable(ValueError)",
    ],
    "mendari.core.replay_wire.Outside": [
        "class Outside(ValueError)",
    ],
    "mendari.core.replay_wire.Record": [
        "class Record(BaseModel)",
        "model_config = ConfigDict(extra='forbid', strict=True, frozen=True, "
        "hide_input_in_errors=True, allow_inf_nan=False)",
    ],
    "mendari.core.replay_wire.Condition": [
        "class Condition(Record)",
        "question: Index",
        "labels: list[Index]",
        "min_confidence: Number",
        "min_probability: Number | None",
        "min_score: Number | None",
        "max_score: Number | None",
        "order: list[Index]",
        "mass: Number | None",
        "outcome: Outcome",
        "recommendation: Index | None",
        "priority: Priority | None",
    ],
    "mendari.core.replay_wire.Label": [
        "class Label(Record)",
        "label: Index",
        "allow_auto: bool",
        "threshold: Number | None",
    ],
    "mendari.core.replay_wire.Probability": [
        "class Probability(Record)",
        "label: Index",
        "p: Number",
    ],
    "mendari.core.replay_wire.Answer": [
        "class Answer(Record)",
        "question: Index",
        "label: Index",
        "confidence: Number",
        "score: Number | None",
        "probabilities: list[Probability]",
    ],
    "mendari.core.replay_wire.Failure": [
        "class Failure(Record)",
        "question: Index",
        "category: Literal['unavailable', 'timeout', 'invalid', 'quota', 'other']",
    ],
    "mendari.core.replay_wire.Variant": [
        "class Variant(Record)",
        "slot: Index",
        "allowed: list[Ordinal]",
        "running: Ordinal | None",
    ],
    "mendari.core.replay_wire.Proposal": [
        "class Proposal(Record)",
        "action: Annotated[int, Field(ge=0, lt=MAX_ACTIONS)] | None",
        "effect: Effect | None",
        "allow_auto: bool",
        "refusal: Literal['undeclared', 'invalid_arguments', 'composite_member'] | None",
        "disputed: bool",
        "free_text: bool",
    ],
    "mendari.core.replay_wire.Upstream": [
        "class Upstream(Record)",
        "position: Index",
        "prefix: Index | None = None",
        "state: Literal['settled', 'waits', 'blocked']",
        "version: Literal['same', 'other']",
    ],
    "mendari.core.replay_wire.Override": [
        "class Override(Record)",
        "source: Literal['fixed', 'stored', 'external']",
        "allow_auto: bool",
    ],
    "mendari.core.replay_wire.Cap": [
        "class Cap(Record)",
        "kind: CapKind",
        "group: Ordinal",
    ],
    "mendari.core.replay_wire.Evaluation": [
        "class Evaluation(Record)",
        "primary: Index",
        "risk: Annotated[int, Field(ge=0, le=4)]",
        "questions: Annotated[list[Annotated[int, Field(ge=2, le=255)]], Field(min_length=1, "
        "max_length=256)]",
        "labels: list[Label]",
        "review: Number",
        "auto: Number",
        "rules: Annotated[list[Condition], Field(max_length=512)]",
        "answers: list[Answer]",
        "failures: list[Failure]",
        "variants: Annotated[list[Variant], Field(max_length=256)]",
        "governance: Override | None",
        "holds: list[Literal['operator', 'unavailable']]",
        "origin: list[Literal['unapproved', 'unavailable', 'withdrawn', 'untrusted', 'unknown']]",
        "quota: bool",
        "translated: list[Ordinal]",
        "canned: bool",
        "caps: Annotated[list[Cap], Field(max_length=2048)]",
        "proposals: Annotated[list[Proposal], Field(max_length=512)]",
    ],
    "mendari.core.replay_wire.Facts": [
        "class Facts(Record)",
        "shadow: bool",
        "priority: Priority",
        "fallback: bool",
        "rejections: Count",
        "unreadable: Count",
        "limits: list[Ordinal]",
        "upstream: Annotated[list[Upstream], Field(max_length=199)]",
        "after: Annotated[list[Index], Field(max_length=16)]",
        "declares_actions: bool",
        "outputs: Annotated[list[Index], Field(max_length=8)]",
        "evaluation: Evaluation | None",
    ],
    "mendari.core.replay_wire.Step": [
        "class Step(Record)",
        "code: Literal['rule', 'absent', 'below_review', 'auto', 'review', 'unapproved_block', "
        "'translated_block', 'limited_block', 'canned_block', 'recommendation', 'label', "
        "'provider', 'variant', 'governance', 'risk', 'translated', 'limit', 'canned', 'hold', "
        "'calibration_cap', 'repeat_cap', 'check_cap', 'action_invalid', 'action_undeclared', "
        "'action_composite', 'action_disabled', 'action_effect', 'action_free_text', "
        "'workflow_waits', 'workflow_blocked', 'workflow_other', 'workflow_waits_more', "
        "'workflow_blocked_more', 'workflow_other_more', 'refused', 'unreadable']",
        "at: Ordinal | None",
        "changed: bool = False",
        "causes: Annotated[list[Literal['quota', 'origin_unapproved', 'origin_unavailable', "
        "'origin_withdrawn', 'origin_untrusted', 'origin_unknown', 'operator', 'unavailable', "
        "'shadow']], Field(max_length=9)] = Field(default_factory=list)",
    ],
    "mendari.core.replay_wire.Output": [
        "class Output(Record)",
        "output: Index",
        "state: Literal['held', 'not_released']",
    ],
    "mendari.core.replay_wire.Action": [
        "class Action(Record)",
        "position: Ordinal",
        "disposition: Disposition",
        "reason: Reason",
        "check: Literal['online', 'offline'] | None",
    ],
    "mendari.core.replay_wire.Observed": [
        "class Observed(Record)",
        "outcome: Outcome",
        "recommendation: Index | None",
        "priority: Priority",
        "rule: Ordinal | None",
        "fallback: bool",
        "held_from: Outcome | None",
        "review: Literal['pending', 'not_required']",
        "reasons: Annotated[list[Step], Field(max_length=4096)]",
        "outputs: Annotated[list[Output], Field(max_length=8)]",
        "actions: Annotated[list[Action], Field(max_length=512)] | None",
    ],
    "mendari.core.replay_wire.Binding": [
        "class Binding(Record)",
        "question: Index",
        "labels: Annotated[list[Index], Field(max_length=255)]",
    ],
    "mendari.core.replay_wire.Bindings": [
        "class Bindings(Record)",
        "questions: Annotated[list[Binding], Field(max_length=256)]",
        "outputs: Annotated[list[Index], Field(max_length=8)]",
    ],
    "mendari.core.replay_wire.Member": [
        "class Member(Record)",
        "format: Literal['mendari.policy-replay/1']",
        "policy: Literal['mendari.policy/1']",
        "engine: Annotated[str, Field(max_length=32, pattern=ENGINE)]",
        "arithmetic: Literal['left64/1', 'compensated64/1']",
        "spec: Literal['0.4']",
        "agent_digest: Annotated[str, Field(pattern='^sha256:[a-f0-9]{64}$')]",
        "branch: Branch",
        "facts: Facts",
        "observed: Observed",
        "bindings: Bindings | None = None",
    ],
    "mendari.core.replay_wire.Omitted": [
        "class Omitted(Record)",
        "format: Literal['mendari.policy-replay/1']",
        "branch: Literal['unavailable']",
        "code: Literal['bounds', 'no_basis']",
    ],
    "mendari.core.replay_wire.AgentRef": [
        "class AgentRef(Record)",
        "id: str",
        "version: str",
        "digest: Annotated[str, Field(pattern='^sha256:[a-f0-9]{64}$')]",
    ],
    "mendari.core.replay_wire.Shadow": [
        "class Shadow(Record)",
        "held_from: Outcome",
    ],
    "mendari.core.replay_wire.Usage": [
        "class Usage(Record)",
        "input_tokens: Annotated[int, Field(ge=0)]",
        "output_tokens: Annotated[int, Field(ge=0)]",
    ],
    "mendari.core.replay_wire.Provider": [
        "class Provider(Record)",
        "slot: str",
        "variant: str",
        "type: str",
        "model: str | None",
    ],
    "mendari.core.replay_wire.DisplayAnswer": [
        "class DisplayAnswer(Record)",
        "label: str",
        "confidence: Annotated[float, Field(ge=0, le=1)]",
        "probabilities: dict[str, Annotated[float, Field(ge=0, le=1)]]",
        "provider: Provider",
        "evidence: list[str]",
        "value: float | None = None",
    ],
    "mendari.core.replay_wire.Previous": [
        "class Previous(Record)",
        "id: str",
        "state: Literal['settled', 'waits', 'blocked']",
        "version: Literal['same', 'other']",
    ],
    "mendari.core.replay_wire.Link": [
        "class Link(Record)",
        "id: str",
        "after: Annotated[list[str], Field(min_length=1, max_length=16)]",
        "upstream: Annotated[list[Previous], Field(min_length=1, max_length=199)]",
    ],
    "mendari.core.replay_wire.StoredOverride": [
        "class StoredOverride(Record)",
        "approved_by: str",
        "reference: str",
        "allow_auto: bool",
    ],
    "mendari.core.replay_wire.Stored": [
        "class Stored(Record)",
        "record_format: Literal['mendari.decision-record/2']",
        "policy_replay: dict[str, Any]",
        "id: str",
        "created_at: str",
        "agent: AgentRef",
        "outcome: Outcome",
        "recommendation: str | None",
        "priority: Priority",
        "confidence: float | None",
        "primary: str",
        "answers: dict[str, DisplayAnswer]",
        "reasons: list[str]",
        "rule: str | None",
        "fallback: str | None",
        "errors: dict[str, str]",
        "latency_ms: float",
        "cost_usd: float | None",
        "usage: Usage",
        "input_hash: str",
        "governance: StoredOverride | None",
        "input_issues: list[dict[str, Any]]",
        "data_coverage: dict[str, Any] | None",
        "site_codes: dict[str, str] | None",
        "ehr_declaration: dict[str, str] | None",
        "input: dict[str, Any] | None",
        "promotion: str | None = None",
        "written: dict[str, dict[Literal['state'], Literal['held', 'not_released']]] | None = None",
        "workflow_run: Link | None = None",
        "shadow: Shadow | None = None",
    ],
}


def models() -> list[type[BaseModel]]:
    """Public manifest models and the policy's checked-order replay condition."""
    return [
        value
        for module in (spec, policy_view)
        for name, value in vars(module).items()
        if isinstance(value, type)
        and issubclass(value, BaseModel)
        and value.__module__ == module.__name__
        and not name.startswith("_")
    ]


def own_fields(model: type[BaseModel]) -> dict[str, FieldInfo]:
    """The fields `model` declares itself, not those it inherits."""
    declared = vars(model).get("__annotations__", {})
    return {name: info for name, info in model.model_fields.items() if name in declared}


def bounds(items: list[Any]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for item in items:
        if isinstance(item, FieldInfo):
            found |= bounds(item.metadata)
            continue
        for key in BOUND_KEYS:
            value = getattr(item, key, None)
            if value is not None:
                found[key] = value
    return found


def held_by(annotation: Any, path: str, found: dict[str, dict[str, Any]]) -> None:
    """The bounds and choices an annotation holds a value to, and what its items are held to."""
    origin = get_origin(annotation)
    if origin is Annotated:
        inner, *metadata = get_args(annotation)
        if held := bounds(metadata):
            found.setdefault(path, {}).update(held)
        held_by(inner, path, found)
    elif origin is Literal:
        found.setdefault(path, {})["choices"] = list(get_args(annotation))
    elif origin in (typing.Union, types.UnionType):
        for argument in get_args(annotation):
            if argument is not type(None):
                held_by(argument, path, found)
    elif origin in (list, dict):
        held_by(get_args(annotation)[-1], f"{path}[]", found)


def read_fields() -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for model in models():
        for name, info in own_fields(model).items():
            path = f"{model.__name__}.{name}"
            if held := bounds(info.metadata):
                found.setdefault(path, {}).update(held)
            if info.alias:
                found.setdefault(path, {})["alias"] = info.alias
            held_by(info.annotation, path, found)
    return found


def default_of(info: FieldInfo) -> Any:
    if info.default is PydanticUndefined and info.default_factory is None:
        return REQUIRED
    value = info.get_default(call_default_factory=True)
    return value.model_dump() if isinstance(value, BaseModel) else value


def test_every_field_s_bounds_choices_and_alias_are_as_written() -> None:
    assert read_fields() == FIELDS


def test_every_field_s_default_is_as_written() -> None:
    found = {
        model.__name__: {name: default_of(info) for name, info in own_fields(model).items()}
        for model in models()
    }
    assert {model: held for model, held in found.items() if held} == DEFAULTS


def test_every_model_is_closed_and_frozen_and_takes_no_infinity_but_a_variant() -> None:
    for model in models():
        expected = VARIANT if model is spec.ProviderVariant else STRICT
        assert dict(model.model_config) == expected, model.__name__


# -- each bound at its edge ------------------------------------------------------------------------

CRITERION = {"type": "boolean", "instructions": "Is it clear?"}
MANIFEST = yaml.safe_load(
    (ROOT / "tests" / "fixtures" / "mini-agents" / "actions-mini" / "agent.yaml").read_text()
)
# A value of each model that loads, from which one field at a time is taken to its edge.
VALID: dict[str, dict[str, Any]] = {
    "CodeSystemUse": {"url": "urn:x", "name": "x"},
    "Card": {"intended_use": "x", "intended_users": ["x"], "patient_population": "x"},
    "ScoreLevel": {"score": 0, "criterion": "x"},
    "Question": {"instructions": "x", "criteria": {"a": "A.", "b": "B."}},
    "ProviderSlot": {"answers": ["q"], "use": "v0", "variants": {"v0": {"type": "rules"}}},
    "Condition": {"question": "q", "labels": ["a"]},
    "Thresholds": {"auto": 1.0, "review": 0.0},
    "LabelPolicy": {},
    "RubricGrades": {"dataset": "d", "file": "f"},
    "Evaluation": {},
    "ActionSpec": {"description": "x", "effect": "read"},
    "WrittenOutput": {"description": "x", "slot": "reader"},
    "JudgeConfig": {},
    "RubricFloors": {},
    "Rubric": {"output": "reply", "criteria": {"c0": CRITERION}},
    "RuleCard": {"summary": "x"},
    "CdsCard": {"summaries": {"a": "x"}},
    "AgentManifest": MANIFEST,
}
REFUSED_AS = {
    "ge": "greater_than_equal",
    "gt": "greater_than",
    "le": "less_than_equal",
    "lt": "less_than",
}
TOO_SHORT, TOO_LONG = {"string_too_short", "too_short"}, {"string_too_long", "too_long"}
EDGES = [
    (path, kind)
    for path, held in FIELDS.items()
    for kind in held
    if kind in (*REFUSED_AS, "min_length", "max_length")
]
# A bound another of the field's holds inside its own: a code system's url the pattern accepts
# has five characters at least (`urn:` and one), so no url of one loads, and only the refused
# side of the bound is checked.
SHADOWED = {("CodeSystemUse.url", "min_length")}


def step(bound: float, direction: float) -> float:
    """The next value past `bound`: a whole number's next, or a float's next float."""
    return (
        bound + direction if isinstance(bound, int) else math.nextafter(bound, direction * math.inf)
    )


def sized(path: str, size: int) -> dict[str, Any]:
    """A valid value of `path`'s model, but that field (or what it holds) of `size` characters,
    items or keys."""
    model, _, field = path.partition(".")
    data = copy.deepcopy(VALID[model])
    if path == "CodeSystemUse.url":
        data["url"] = "urn:" + "x" * (size - 4) if size >= 5 else "x" * size
    elif path == "AgentManifest.license":
        data["license"] = "LicenseRef-" + "x" * (size - 11)
    elif path == "Question.names[]":
        data["names"] = {"a": "x" * size}
    elif path in ("Card.intended_users", "ProviderSlot.answers"):
        data[field] = ["x"] * size if field != "answers" else ["q"] * size
    elif path == "Rubric.context_fields":
        data[field] = [f"f{i}" for i in range(size)]
    elif path == "ProviderSlot.variants":
        data[field] = {f"v{i}": {"type": "rules"} for i in range(size)}
    elif path == "Rubric.criteria":
        data[field] = {f"c{i}": CRITERION for i in range(size)}
    elif path == "CdsCard.summaries":
        data[field] = {f"s{i}": "x" for i in range(size)}
    elif path == "AgentManifest.questions" and size == 1:
        del data["questions"]["abusive"]  # the one question, answered, no rule on another
        data["providers"]["reader"]["answers"] = ["request"]
        data["policy"]["rules"] = []
    elif path == "AgentManifest.providers" and size == 1:
        assert len(data["providers"]) == 1  # the manifest's own slot
    elif path in ("AgentManifest.questions", "AgentManifest.providers"):
        data[field] = {f"k{i}": {} for i in range(size)}
    else:
        data[field] = "x" * size
    return data


def refused_for(model: type[BaseModel], data: dict[str, Any], field: str, kinds: set[str]) -> bool:
    with pytest.raises(ValidationError) as caught:
        model.model_validate(data)
    return any(e["loc"][0] == field and e["type"] in kinds for e in caught.value.errors())


@pytest.mark.parametrize(("path", "kind"), EDGES, ids=[f"{p}:{k}" for p, k in EDGES])
def test_each_bound_holds_at_its_edge(path: str, kind: str) -> None:
    """The value at a bound (or just inside one that excludes it) loads; the next past it is
    refused, for that bound and at that field."""
    name, _, field = path.partition(".")
    field = field.removesuffix("[]")
    model = getattr(spec, name)
    bound = FIELDS[path][kind]
    if kind in REFUSED_AS:
        inside = bound if kind in ("ge", "le") else step(bound, 1 if kind == "gt" else -1)
        outside = bound if kind in ("gt", "lt") else step(bound, -1 if kind == "ge" else 1)
        model.model_validate(copy.deepcopy(VALID[name]) | {field: inside})
        data = copy.deepcopy(VALID[name]) | {field: outside}
        assert refused_for(model, data, field, {REFUSED_AS[kind]}), (path, kind, outside)
    else:
        if (path, kind) not in SHADOWED:
            model.model_validate(sized(path, bound))
        past, kinds = (bound - 1, TOO_SHORT) if kind == "min_length" else (bound + 1, TOO_LONG)
        assert refused_for(model, sized(path, past), field, kinds), (path, kind, past)


def test_a_pattern_holds_at_its_edges() -> None:
    def loads(model: type[BaseModel], data: dict[str, Any]) -> bool:
        try:
            model.model_validate(data)
        except ValidationError as error:
            assert {e["type"] for e in error.errors()} == {"string_pattern_mismatch"}
            return False
        return True

    url = VALID["CodeSystemUse"]
    assert [
        loads(spec.CodeSystemUse, url | {"url": text})
        for text in ("urn:x", "http://x", "https://x", "x", "ftp://x", "urn: x", "http://")
    ] == [True, True, True, False, False, False, False]
    assert [
        loads(spec.JudgeConfig, {"model": text})
        for text in ("a", "a" * 128, "a0._:/-b", "a" * 129, "-a", "a b", ".a")
    ] == [True, True, True, False, False, False, False]


# -- the offline replay's closed input (`core/replay_wire.py`) -----------------------------------


def wire_models() -> list[type[BaseModel]]:
    """The replay wire's models (each a `Record`), which a detached document is read into."""
    return [
        value
        for name, value in vars(replay_wire).items()
        if isinstance(value, type)
        and issubclass(value, BaseModel)
        and value.__module__ == replay_wire.__name__
        and not name.startswith("_")
    ]


def test_every_wire_field_s_bounds_and_choices_are_as_written() -> None:
    found: dict[str, dict[str, Any]] = {}
    for model in wire_models():
        for name, info in own_fields(model).items():
            path = f"{model.__name__}.{name}"
            if held := bounds(info.metadata):
                found.setdefault(path, {}).update(held)
            assert not info.alias, path  # the wire's names are its fields'
            held_by(info.annotation, path, found)
    assert found == WIRE_FIELDS


def test_every_wire_field_s_default_is_as_written() -> None:
    found = {
        model.__name__: {name: default_of(info) for name, info in own_fields(model).items()}
        for model in wire_models()
    }
    assert {model: held for model, held in found.items() if held} == WIRE_DEFAULTS


def test_every_wire_model_is_closed_strict_and_frozen() -> None:
    for model in wire_models():
        assert dict(model.model_config) == WIRE, model.__name__


def sample(annotation: Any) -> Any:
    """A value `annotation` takes: the least its bounds allow, the first of its choices, a
    model's required fields each so."""
    origin = get_origin(annotation)
    if origin is Annotated:
        inner, *metadata = get_args(annotation)
        held = bounds(metadata)
        if "pattern" in held:
            return WIRE_PATTERNS[held["pattern"]][0][0]
        if "min_length" in held:
            return [sample(get_args(inner)[0])] * held["min_length"]
        if "ge" in held:
            return held["ge"]
        return sample(inner)
    if origin is Literal:
        return get_args(annotation)[0]
    if origin in (typing.Union, types.UnionType):
        return sample(next(a for a in get_args(annotation) if a is not type(None)))
    if origin is list:
        return []
    if origin is dict:
        return {}
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return {
            name: sample(
                Annotated[(info.annotation, *info.metadata)] if info.metadata else info.annotation
            )
            for name, info in annotation.model_fields.items()
            if info.is_required()
        }
    return {bool: False, int: 0, float: 0.0, str: "x"}.get(annotation, {})


def wire_valid(name: str) -> dict[str, Any]:
    """A valid value of the wire model `name`, its fields each at `sample`'s."""
    data = sample(getattr(replay_wire, name))
    getattr(replay_wire, name).model_validate(data)
    return dict(data)


WIRE_EDGES = [
    (path, kind)
    for path, held in WIRE_FIELDS.items()
    for kind in held
    if kind in (*REFUSED_AS, "min_length", "max_length")
]


@pytest.mark.parametrize(("path", "kind"), WIRE_EDGES, ids=[f"{p}:{k}" for p, k in WIRE_EDGES])
def test_each_wire_bound_holds_at_its_edge(path: str, kind: str) -> None:
    """The value at a bound (or just inside one that excludes it) loads; the next past it is
    refused, for that bound and at that field: of the field itself, each item of a list or each
    value of a mapping (`field[]`)."""
    name, _, field = path.partition(".")
    field, items = field.removesuffix("[]"), field.endswith("[]")
    model = getattr(replay_wire, name)
    info = model.model_fields[field]
    bound = WIRE_FIELDS[path][kind]

    held = info.annotation  # a list or a mapping, where it may be None too
    if get_origin(held) in (typing.Union, types.UnionType):
        (held,) = (a for a in get_args(held) if a is not type(None))
    if get_origin(held) is Annotated:
        held = get_args(held)[0]

    def placed(value: Any) -> dict[str, Any]:
        if not items:
            return wire_valid(name) | {field: value}
        return wire_valid(name) | {field: {"k": value} if get_origin(held) is dict else [value]}

    if kind in REFUSED_AS:
        floating = "float" in str(info.annotation)
        edge = float(bound) if floating else bound
        inside = edge if kind in ("ge", "le") else step(edge, 1 if kind == "gt" else -1)
        outside = edge if kind in ("gt", "lt") else step(edge, -1 if kind == "ge" else 1)
        model.model_validate(placed(inside))
        assert refused_for(model, placed(outside), field, {REFUSED_AS[kind]}), (path, outside)
    elif held is str:  # a text its pattern takes at every length
        longest = wire_valid(name)[field]
        longest += "0" * (bound - len(longest))
        model.model_validate(wire_valid(name) | {field: longest})
        data = wire_valid(name) | {field: longest + "0"}
        assert refused_for(model, data, field, TOO_LONG), (path, kind)
    else:
        item = sample(get_args(held)[0])
        model.model_validate(wire_valid(name) | {field: [item] * bound})
        past, kinds = (bound - 1, TOO_SHORT) if kind == "min_length" else (bound + 1, TOO_LONG)
        data = wire_valid(name) | {field: [item] * past}
        assert refused_for(model, data, field, kinds), (path, kind, past)


# Each pattern of the wire, with the texts it takes and those it refuses.
WIRE_PATTERNS: dict[str, tuple[list[str], list[str]]] = {
    "^[a-f0-9]{16}$": (
        ["0000000000000000", "0123456789abcdef", "ffffffffffffffff"],
        ["000000000000000", "00000000000000000", "000000000000000A", "000000000000000g",
         "0000000000000000\n", " 0000000000000000", ""],
    ),
    "^sha256:[a-f0-9]{64}$": (
        ["sha256:" + "0" * 64, "sha256:" + "f" * 64],
        ["sha256:" + "0" * 63, "sha256:" + "0" * 65, "SHA256:" + "0" * 64, "sha256:" + "A" * 64,
         "sha256:" + "0" * 64 + "\n", "sha512:" + "0" * 64, "0" * 64],
    ),
    r"^[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)[0-9]+)?$": (
        ["0.6.0", "12.345.6789", "0.6.0a1", "0.6.0b2", "1.0.0rc13"],
        ["", "0.6", "0.6.0.1", "v0.6.0", "0.6.0rc", "0.6.0c1", "0.6.0.rc1", "0.6.0-rc1",
         "0.6.0+local", "0.6.0\n", " 0.6.0", "0.x.0", "0.6.\N{ARABIC-INDIC DIGIT SIX}"],
    ),
}  # fmt: skip


def test_a_wire_pattern_holds_at_its_edges() -> None:
    patterns = {path: held["pattern"] for path, held in WIRE_FIELDS.items() if "pattern" in held}
    assert set(patterns.values()) == set(WIRE_PATTERNS)
    for path, pattern in patterns.items():
        name, _, field = path.partition(".")
        model = getattr(replay_wire, name)
        taken, refused = WIRE_PATTERNS[pattern]
        for text in taken:
            model.model_validate(wire_valid(name) | {field: text})
        for text in refused:
            data = wire_valid(name) | {field: text}
            assert refused_for(model, data, field, {"string_pattern_mismatch"}), (path, text)


def alias_bounds(value: Any) -> dict[str, Any] | None:
    """What an alias holds a value to, where it is a whole number or a text held by bounds alone
    (a `Field(...)` of `BOUND_KEYS`, nothing a function could do): None for anything else."""
    if get_origin(value) is not Annotated:
        return None
    inner, *metadata = get_args(value)
    if inner not in (int, str) or len(metadata) != 1 or not isinstance(metadata[0], FieldInfo):
        return None
    info = metadata[0]
    if not set(info._attributes_set) <= set(BOUND_KEYS) or info.default_factory is not None:
        return None
    return bounds([info]) or None


def test_every_type_alias_is_as_written_and_holds_bounds_alone() -> None:
    """A type alias is held by its text (`ALIASES`), and holds a whole number or a text to bounds
    alone; the fields that name it hold them at their edges (`WIRE_FIELDS`)."""
    for name, text in ALIASES.items():
        module_name, _, short = name.rpartition(".")
        module = next(m for m in MODULES if m.__name__ == module_name)
        (written,) = [
            node.value
            for node in ast.parse(source_of(module)).body
            if isinstance(node, ast.Assign)
            and [ast.unparse(target) for target in node.targets] == [short]
        ]
        assert ast.unparse(written) == text, name
        assert alias_bounds(getattr(module, short)) is not None, name
    assert alias_bounds(Annotated[int, Field(ge=0, default_factory=list)]) is None
    assert alias_bounds(Annotated[int, Field(ge=0), AfterValidator(abs)]) is None
    assert alias_bounds(Annotated[list[int], Field(max_length=2)]) is None
    assert alias_bounds(Annotated[int, Field(ge=0, le=3)]) == {"ge": 0, "le": 3}


# -- each value at module level, and each enumeration ---------------------------------------------


# Scopes of their own: a name bound in them is not the module's.
OWN_SCOPES = (
    ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, ast.ListComp, ast.SetComp,
    ast.DictComp, ast.GeneratorExp,
)  # fmt: skip


def names_bound(source: str) -> set[str]:
    """Each name a module's own scope binds, wherever the binding sits: inside an `if`, a
    `try`, a `with` or a loop too, each name an unpacking binds, a loop's or a `with`'s target.
    Read on its own, not with `scripts/check_mutants.py`'s walk, so that one blind spot is not
    both checks'."""
    return names_bound_in(ast.parse(source).body)


def names_bound_in(body: list[ast.stmt]) -> set[str]:
    """Each name a scope's body binds (a module's, or a class's), wherever it sits in it."""
    found = set()
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, OWN_SCOPES):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            found.add(node.id)
        stack.extend(ast.iter_child_nodes(node))
    return found


def module_names() -> set[str]:
    """Each name the gate modules bind at module level, wherever it sits, as `module.NAME`."""
    found = set()
    for module in MODULES:
        source = (ROOT / "src" / f"{module.__name__.replace('.', '/')}.py").read_text()
        found |= {f"{module.__name__}.{name}" for name in names_bound(source)}
    return found


def test_a_value_is_seen_wherever_the_module_binds_it() -> None:
    """A constant inside a module-level `if`, or bound by an unpacking, was not read, so no
    table had to hold it (the re-check's finding 3). Every name the module's scope binds is
    read; a function's, a class's or a comprehension's own are not."""
    source = (
        "LIMIT = 3\n"
        "if True:\n"
        "    MAX_EXTRA = 3\n"
        "MAX_A, (MAX_B, *REST) = 3, (4, 5)\n"
        "try:\n"
        "    TRIED: int = 1\n"
        "except ImportError:\n"
        "    HANDLED = 2\n"
        "with open(__file__) as HANDLE:\n"
        "    COUNT = 0\n"
        "for ITEM in ():\n"
        "    COUNT += 1\n"
        "SQUARES = [x * x for x in range(3)]\n"
        "def f():\n"
        "    LOCAL = 1\n"
        "class C:\n"
        "    FIELD = 2\n"
    )
    assert names_bound(source) == {
        "LIMIT", "MAX_EXTRA", "MAX_A", "MAX_B", "REST", "TRIED", "HANDLED", "HANDLE", "COUNT",
        "ITEM", "SQUARES",
    }  # fmt: skip


# The kinds `==` compares by what they hold, each exactly: a subclass of one may hold more than
# `==` compares (a `defaultdict`'s function), or compare otherwise.
PLAIN_KINDS = (str, bytes, int, float, bool)
PLAIN_COLLECTIONS = (tuple, list, frozenset, set)


def plain_data(value: Any) -> bool:
    """Whether `value` is compared by what it holds, never by what it is: text, a number, a
    truth value, None, an enumeration's member, a compiled pattern, a `Literal` of such, or a
    tuple, list, set or mapping of such, each of exactly that kind. A function, a lambda, a
    `functools.partial` or another object compares by identity, so a table that names it holds
    nothing of what it does; and a subclass of a plain kind may hold what `==` does not compare
    (a `defaultdict` gives a key it does not list a value, by a function `==` never reads)."""
    if value is None or type(value) in PLAIN_KINDS or type(value) is re.Pattern:
        return True
    if isinstance(value, Enum):  # a member: its enumeration is held whole (`CLASS_BODIES`)
        return True
    if get_origin(value) is Literal:
        return all(plain_data(choice) for choice in get_args(value))
    if type(value) in PLAIN_COLLECTIONS:
        return all(plain_data(item) for item in value)
    if type(value) is dict:
        return all(plain_data(key) and plain_data(item) for key, item in value.items())
    return False


def test_a_value_held_by_identity_holds_nothing_and_is_refused() -> None:
    """The second re-check's finding 7: a rule of `gate_of` moved into a table of lambdas at
    module level (`{True: lambda ..., False: lambda ...}`) was mutated by nothing, and held by
    nothing: `==` on a function is identity, so `CONSTANTS` naming the table itself passed. A
    value at module level is plain data (`plain_data`), and the shape rule refuses a lambda
    anywhere but in a function's body (`tests/test_mutation_score.py`)."""
    import collections
    import functools

    held = [3, "x", b"x", 0.5, True, None, RiskLevel.CLINICAL_SUPPORT, re.compile("x")]
    held += [Literal["a", "b"], (1, "x"), frozenset({"a"}), {"a": (1, re.compile("y"))}]
    assert all(plain_data(value) for value in held)
    by_identity = [lambda: 1, max, functools.partial(max, 1), object(), {True: lambda: 1}]
    by_identity += [(1, max), {"a": {"b": print}}, int]
    assert not any(plain_data(value) for value in by_identity)
    # A kind of its own holds what `==` does not compare (the third re-check's finding 4): a
    # `defaultdict` is a `dict` whose function gives a key it does not list a value, and `==`
    # never compares that function, so `EFFECT_GATES` written as one that gives an unlisted
    # effect a person's gate equals the same table giving it a decision's. A subclass of any
    # kind may compare otherwise. Each is refused: the exact kinds alone, never a subclass.

    def strictest() -> Gate:
        return Gate.PERSON

    def loosest() -> Gate:
        return Gate.DECISION

    listed = dict(policy.EFFECT_GATES)
    del listed[Effect.ORDER]
    one = collections.defaultdict(strictest, listed)
    other = collections.defaultdict(loosest, listed)
    assert one == other and one[Effect.ORDER] != other[Effect.ORDER]  # what `==` misses

    class Text(str):
        def __eq__(self, other: object) -> bool:
            return True

        __hash__ = str.__hash__

    class Number(int):
        pass

    Pair = collections.namedtuple("Pair", "a b")
    subclasses = [one, collections.OrderedDict(a=1), collections.Counter("ab"), Text("x")]
    subclasses += [Number(3), Pair(1, 2), {"a": [Text("y")]}, (Number(1),), frozenset({Text("z")})]
    assert not any(plain_data(value) for value in subclasses)


def typed(value: Any) -> Any:
    """`value` as plain data with the exact kind of each thing in it, so that comparing two of
    them compares kinds as well as what `==` compares: a `StrEnum`'s member equals its text,
    `True` equals `1`, and `1` equals `1.0`, though the gate code tells each from the other
    (`gate is Gate.AUTO`). A mapping or a set is compared whatever its order."""
    kind = type(value)
    if kind in (tuple, list):
        return (kind.__name__, [typed(item) for item in value])
    if kind in (set, frozenset):
        return (kind.__name__, sorted((typed(item) for item in value), key=repr))
    if kind is dict:
        return ("dict", sorted(((typed(k), typed(v)) for k, v in value.items()), key=repr))
    if get_origin(value) is Literal:
        return ("Literal", [typed(choice) for choice in get_args(value)])
    if isinstance(value, Enum):
        return (f"{kind.__module__}.{kind.__qualname__}", value.name)
    if kind is re.Pattern:
        return ("Pattern", value.pattern, value.flags)
    return (kind.__name__, value)


def test_a_value_of_another_kind_inside_a_table_is_not_as_written() -> None:
    """`==` compares what a value holds, not always its kind: `EFFECT_GATES` written with each
    gate's text in place of its member passed the table here (plain data, a `dict` equal to the
    one written), and `gate_of` then left an action whose arguments hold free text at `auto`,
    since it tells a gate by identity (`gate is Gate.AUTO`; fix 5, the third re-check's finding
    4's family). The tables compare each value's kind too, at every depth (`typed`)."""
    as_written = dict(policy.EFFECT_GATES)
    strings = {effect: gate.value for effect, gate in as_written.items()}
    assert strings == as_written  # what `==` misses
    assert typed(strings) != typed(as_written)
    same = [((1, "x"), (1, "x")), ({"a": frozenset({2, 1})}, {"a": frozenset({1, 2})})]
    assert all(typed(one) == typed(other) for one, other in same)
    other_kinds: list[tuple[Any, Any]] = [((1, True), (1.0, 1)), ({"a": 0}, {"a": False})]
    other_kinds += [(RiskLevel.CLINICAL_SUPPORT, int(RiskLevel.CLINICAL_SUPPORT))]
    assert all(one == other and typed(one) != typed(other) for one, other in other_kinds)


def test_every_value_the_gate_code_names_at_module_level_is_as_written() -> None:
    assert module_names() == set(CONSTANTS) | set(ALIASES)
    assert not set(CONSTANTS) & set(ALIASES)
    for name, expected in CONSTANTS.items():
        module, _, short = name.rpartition(".")
        held = getattr(next(m for m in MODULES if m.__name__ == module), short)
        assert plain_data(held), f"{name} is held by identity, which holds nothing"
        assert typed(held) == typed(expected), name


def test_every_enumeration_of_the_gate_code_is_as_written() -> None:
    found = {
        f"{module.__name__}.{name}": {member.name: member.value for member in value}
        for module in MODULES
        for name, value in vars(module).items()
        if isinstance(value, type)
        and issubclass(value, Enum)
        and value.__module__ == module.__name__
    }
    assert found == ENUMS


# -- each dataclass, each default, each decorator -------------------------------------------------


def source_of(module: types.ModuleType) -> str:
    return (ROOT / "src" / f"{module.__name__.replace('.', '/')}.py").read_text()


def definitions() -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef]:
    """Every function and class the gate modules define, wherever it sits, by its qualified
    name (`module.Class.method`); a function's own body holds none of them."""
    found: dict[str, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef] = {}

    def walk(nodes: list[ast.AST], prefix: str) -> None:
        for node in nodes:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                found[f"{prefix}.{node.name}"] = node
                if isinstance(node, ast.ClassDef):
                    walk(list(node.body), f"{prefix}.{node.name}")
            elif isinstance(node, ast.stmt):
                walk(list(ast.iter_child_nodes(node)), prefix)

    for module in MODULES:
        walk(list(ast.parse(source_of(module)).body), module.__name__)
    return found


def default_of_field(held: dataclasses.Field[Any]) -> Any:
    if held.default is not dataclasses.MISSING:
        return held.default
    if held.default_factory is not dataclasses.MISSING:
        return held.default_factory()
    return REQUIRED


def test_every_dataclass_field_and_default_is_as_written() -> None:
    """A dataclass's defaults are class-level values mutmut never mutates, and no test held
    them: `PolicyResult.rule = None` made `'XXXX'` survived every test it runs and the whole
    suite (the re-check's finding 4), so a refused input's decision would have named a rule that
    does not exist. Each field, in order, its default, and the class's being frozen."""
    found = {
        f"{module.__name__}.{name}": {
            "frozen": vars(value)["__dataclass_params__"].frozen,
            "fields": {held.name: default_of_field(held) for held in dataclasses.fields(value)},
        }
        for module in MODULES
        for name, value in vars(module).items()
        if isinstance(value, type)
        and dataclasses.is_dataclass(value)
        and value.__module__ == module.__name__
    }
    assert found == DATACLASSES
    for name, held in DATACLASSES.items():
        assert list(found[name]["fields"]) == list(held["fields"]), name  # in order


def test_every_default_a_function_gives_a_parameter_is_as_written() -> None:
    found: dict[str, dict[str, str]] = {}
    for name, node in definitions().items():
        if isinstance(node, ast.ClassDef):
            continue
        arguments = node.args
        positional = [*arguments.posonlyargs, *arguments.args]
        with_default = positional[len(positional) - len(arguments.defaults) :]
        given = list(zip(with_default, arguments.defaults, strict=True))
        given += [
            (argument, default)
            for argument, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True)
            if default is not None
        ]
        if given:
            found[name] = {argument.arg: ast.unparse(default) for argument, default in given}
    assert found == PARAMETER_DEFAULTS


def test_every_decorator_is_as_written() -> None:
    found = {
        name: [ast.unparse(decorator) for decorator in node.decorator_list]
        for name, node in definitions().items()
        if node.decorator_list
    }
    assert found == DECORATORS


def class_bodies() -> dict[str, list[str]]:
    """Each class the gate modules define, wherever it sits, as written: `class Name(bases)`,
    then each statement of its body but its docstring and its methods."""
    found: dict[str, list[str]] = {}
    for name, node in definitions().items():
        if not isinstance(node, ast.ClassDef):
            continue
        head = [*map(ast.unparse, node.bases), *map(ast.unparse, node.keywords)]
        body = node.body[1:] if docstring(node.body[0]) else node.body
        found[name] = [
            f"class {node.name}" + (f"({', '.join(head)})" if head else ""),
            *(
                ast.unparse(statement)
                for statement in body
                if not isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef)
            ),
        ]
    return found


def docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def test_every_statement_of_a_class_s_body_is_as_written() -> None:
    """A field's type is code at class level, which mutmut never mutates, and no table held it:
    `LabelPolicy.allow_auto: Any` passed every table and every test of the whole suite, and a
    manifest's `allow_auto: "false"` then automated that label (the second re-check's finding
    1). Each class is held whole, as written: its bases, and every statement of its body but its
    docstring and its methods, each field's annotation and `Field(...)` call among them. What a
    type decides is held by behaviour too (`tests/test_policy.py`,
    `tests/test_action_decisions.py`, `tests/test_manifest_kinds.py`)."""
    assert class_bodies() == CLASS_BODIES


def test_every_value_a_class_binds_is_held_by_a_table() -> None:
    """What a class's body binds is never mutated: an enumeration's members, a model's fields
    and settings, a dataclass's fields. Each is in a table here (`ENUMS`; `DEFAULTS`, with
    `FIELDS`; `STRICT` and `VARIANT`, a model's `model_config`; `DATACLASSES`). A value bound any
    other way, a constant on a class too, fails here until a table holds it."""
    unheld = []
    for name, node in definitions().items():
        if not isinstance(node, ast.ClassDef):
            continue
        value = getattr(next(m for m in MODULES if name.startswith(f"{m.__name__}.")), node.name)
        for bound in sorted(names_bound_in(node.body)):
            if isinstance(value, type) and issubclass(value, Enum):
                held = bound in ENUMS.get(name, {})
            elif isinstance(value, type) and issubclass(value, BaseModel):
                defaults = WIRE_DEFAULTS if value.__module__ == replay_wire.__name__ else DEFAULTS
                held = bound == "model_config" or bound in defaults.get(node.name, {})
            else:
                held = bound in DATACLASSES.get(name, {}).get("fields", {})
            if not held:
                unheld.append(f"{name}.{bound}")
    assert unheld == []
