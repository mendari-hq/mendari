# SPDX-License-Identifier: Apache-2.0
"""Hostile or malformed manifests are refused as the agent's problem, named so its author can act,
never with a raw error or a stall (`core/agent.py`, `core/spec.py`, `core/patterns.py`)."""

from __future__ import annotations

import copy
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from mendari import load_agent
from mendari.core import patterns, re2_syntax
from mendari.core.agent import Agent
from mendari.core.policy import apply_policy, gate_words, matches
from mendari.core.spec import AgentManifest
from mendari.errors import AgentValidationError
from mendari.providers import Answer, ProviderInfo, config_problems
from tests.conftest import ROOT, TRIAGE_DIR

SCHEMA_LINE = "schema: schemas/input.schema.json"


def _copy(tmp_path: Path) -> Path:
    root = tmp_path / "agent"
    shutil.copytree(TRIAGE_DIR, root)
    return root


def _replace(root: Path, old: str, new: str) -> None:
    manifest = root / "agent.yaml"
    text = manifest.read_text()
    assert old in text
    manifest.write_text(text.replace(old, new, 1))


def _edit_manifest(root: Path, edit: Callable[[dict[str, Any]], None]) -> None:
    manifest = root / "agent.yaml"
    raw = yaml.safe_load(manifest.read_text())
    edit(raw)
    manifest.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True))


def _refused(root: Path) -> list[str]:
    with pytest.raises(AgentValidationError) as caught:
        load_agent(root)
    return caught.value.problems


# -- a value of another kind, anywhere -------------------------------------------------------------

# A value of each kind JSON and YAML can give, and the words and numbers a field may be handed in
# place of another kind.
OTHER_KINDS: list[Any] = [
    None, True, False, 0, -1, 1.5, "x", "0.5", "false", [], ["x"], [1], {}, {"x": "y"}, [{}],
    {"x": {}},
]  # fmt: skip
AGENTS = {
    "triage": TRIAGE_DIR,
    "clinical-review": ROOT / "tests" / "fixtures" / "agents" / "clinical-review",
    "chart-summary": ROOT / "tests" / "fixtures" / "agents" / "chart-summary",
    "actions-mini": ROOT / "tests" / "fixtures" / "mini-agents" / "actions-mini",
    "written-mini": ROOT / "tests" / "fixtures" / "mini-agents" / "written-mini",
    "portal-message-agent": ROOT / "agents" / "portal-message-agent",
}
INFO = ProviderInfo(slot="test", variant="test", type="test")


def _every_path(node: Any, at: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """The path of each value a manifest holds, at any depth: each key of a mapping, each item
    of a list."""
    found = [at] if at else []
    if isinstance(node, dict):
        for key, value in node.items():
            found += _every_path(value, (*at, key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found += _every_path(value, (*at, index))
    return found


def _decided(manifest: AgentManifest) -> None:
    """`manifest`'s policy, applied to a sure answer to each of its questions (its first label,
    and a score question's level's score as its value), every rule's condition matched, and each
    action's gate said: what a decision reads of the manifest, read."""
    answers = {}
    for name, question in manifest.questions.items():
        label = question.labels[0]
        value = question.levels[label].score if question.levels else None
        answers[name] = Answer(name, label, 0.95, {label: 0.95}, INFO, value=value)
    running = {name: slot.use for name, slot in manifest.providers.items()}
    apply_policy(manifest, answers, {}, None, running)
    for rule in manifest.policy.rules:
        matches(rule.when, answers.get(rule.when.question))
    for spec in manifest.actions.values():
        gate_words(spec.effect, allow_auto=spec.allow_auto, free_text=spec.free_text)


def _providers_checked(manifest: AgentManifest, folder: Path) -> None:
    """What `load_agent` checks of `manifest`'s providers once its model has loaded
    (`providers.config_problems`): problems, said, and nothing raised."""
    config_problems(Agent(manifest, folder, "a digest", {}))


@pytest.mark.parametrize("agent", AGENTS)
def test_a_value_of_another_kind_anywhere_is_refused_or_decided_never_a_crash(agent: str) -> None:
    """A manifest is another party's file: whatever kind of value stands anywhere in it, it is
    refused, as a validation error that names where, or it loads and a decision reads it; nothing
    else is raised, as it loads or as it decides. A field's type holds this wherever code reads
    the value: typed `Any`, a threshold written `"0.5"` raised a TypeError as the manifest
    loaded, a list for `policy.primary` or a rule's recommendation an unhashable one, and a score
    bound written as a word loaded and then raised in every decision of its rule (the second
    re-check's finding 1). Once it loads, its providers are checked as `load_agent` checks them.
    Every agent the tests and the product hold, the clinical-review fixture's rule given its
    upper score bound too and the triage fixture its tolerance written out, so that each field a
    condition and an evaluation hold is there to replace."""
    raw = yaml.safe_load((AGENTS[agent] / "agent.yaml").read_text())
    if agent == "clinical-review":
        raw["policy"]["rules"][0]["when"]["max_score"] = 3.0  # the highest level's score
    if agent == "triage":
        raw["evaluation"]["degradation_tolerance"] = 0.03  # its default, written out
    _providers_checked(AgentManifest.model_validate(raw), AGENTS[agent])
    _decided(AgentManifest.model_validate(raw))
    crashed = []
    for path in _every_path(raw):
        for value in OTHER_KINDS:
            edited = copy.deepcopy(raw)
            node = edited
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = value
            try:
                manifest = AgentManifest.model_validate(edited)
            except ValidationError:
                continue
            except Exception as error:  # anything but a refusal is what fails
                crashed.append(
                    f"{'.'.join(map(str, path))} = {value!r}, as it loads: {error!r}"[:200]
                )
                continue
            try:
                _providers_checked(manifest, AGENTS[agent])
                _decided(manifest)
            except Exception as error:  # a manifest that loads is checked and decided by
                crashed.append(
                    f"{'.'.join(map(str, path))} = {value!r}, after it loads: {error!r}"[:200]
                )
    assert crashed == []


# A word a field of choices (a `Literal`) does not list, in place of one it does, as a person might
# mistype it: each manifest, the path to the field (made where the manifest leaves it out), and the
# word.
WRONG_WORDS = [
    ("triage", ("questions", "urgency", "type"), "Boolean"),
    ("clinical-review", ("questions", "severity", "type"), "Score"),
    ("written-mini", ("rubrics", "reply_quality", "criteria", "safe_to_send", "type"), "Boolean"),
    ("triage", ("audit", "store_input"), "HASH"),
    ("triage", ("publisher", "type"), "Verified"),
    ("triage", ("card", "provenance"), "Synthetic"),
    ("triage", ("cds_hooks", "card", "indicators", "billing"), "Info"),
    ("triage", ("cds_hooks", "card", "also_show", "possible-emergency", "indicator"), "Critical"),
    (
        "portal-message-agent",
        ("rubrics", "acknowledgement_quality", "judge", "reasoning_effort"),
        "Low",
    ),
]


@pytest.mark.parametrize(("agent", "path", "word"), WRONG_WORDS, ids=lambda item: str(item))
def test_a_word_a_field_of_choices_does_not_list_is_refused_there(
    agent: str, path: tuple[str, ...], word: str
) -> None:
    """What a field of choices does with a word it does not list is its type's: a `Literal`
    refuses it, where a `str` would load it and read it as none of them, a question of type
    `"Boolean"` as a choice and an `audit.store_input` of `"HASH"` as not `full` (the second
    re-check's finding 1, probed over every field a decision, a held text, a judge's figure or
    the evaluation reads). Each such word is refused, at its field."""
    raw = yaml.safe_load((AGENTS[agent] / "agent.yaml").read_text())
    node = raw
    for key in path[:-1]:
        node = node.setdefault(key, {})
    node[path[-1]] = word
    with pytest.raises(ValidationError) as refused:
        AgentManifest.model_validate(raw)
    assert any(
        error["type"] == "literal_error" and tuple(error["loc"]) == path
        for error in refused.value.errors()
    ), refused.value.errors()


# -- paths a file cannot have -----------------------------------------------------------------


def test_a_manifest_path_holding_a_nul_is_refused_naming_its_field(tmp_path: Path) -> None:
    root = _copy(tmp_path)
    _replace(root, SCHEMA_LINE, 'schema: "schemas/in\\0put.schema.json"')
    assert _refused(root) == [
        "inputs.schema: path 'schemas/in\\x00put.schema.json' is not a path a file can have "
        "(ValueError)"
    ]


def test_a_manifest_path_too_long_for_the_filesystem_is_refused_shortened(
    tmp_path: Path,
) -> None:
    root = _copy(tmp_path)
    _replace(root, SCHEMA_LINE, f"schema: {'a' * 5_000}.json")
    (problem,) = _refused(root)
    assert problem.startswith(f"inputs.schema: path '{'a' * 80}'... (5,005 characters) cannot")
    assert len(problem) < 300  # the path is cut, never written out whole


# -- question shapes -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "field"),
    [
        ({"type": "boolean", "instructions": "Is it?", "criteria": ["yes"]}, "criteria"),
        ({"type": "boolean", "instructions": "Is it?", "criteria": 5}, "criteria"),
        ({"type": "score", "instructions": "How bad?", "levels": ["mild"]}, "levels"),
    ],
)
def test_a_question_whose_criteria_or_levels_are_not_a_mapping_is_named(
    tmp_path: Path, question: dict[str, Any], field: str
) -> None:
    root = _copy(tmp_path)

    def edit(raw: dict[str, Any]) -> None:
        raw["questions"]["extra"] = question
        raw["providers"]["router"]["answers"].append("extra")

    _edit_manifest(root, edit)
    problems = _refused(root)
    assert any(
        f"questions.extra.{field}: Input should be a valid dictionary" in p for p in problems
    )


# -- a pattern RE2 would be handed as gigabytes ------------------------------------------------


@pytest.mark.parametrize(
    "pattern", ["a{4294967294}", "(?:(?:(?:a{99999}){99999}){99999}){99999}", "a{1000001}"]
)
def test_a_bounded_pattern_past_re2s_size_is_refused_before_it_is_written_out(
    monkeypatch: pytest.MonkeyPatch, pattern: str
) -> None:
    """A count over RE2's 1,000 is written out as counts one after another, so these few
    characters would be written out as gigabytes (or, for the first, 2 s and 60 MB each)."""

    def never(*args: object) -> str:
        raise AssertionError("written out for RE2")

    monkeypatch.setattr(re2_syntax, "translate", never)
    patterns._re2.cache_clear()
    try:
        problem = patterns.problem(pattern, bounded=True)
    finally:
        patterns._re2.cache_clear()
    assert problem is not None and problem.startswith("too large for RE2")


def test_a_bounded_pattern_within_re2s_size_still_compiles() -> None:
    assert patterns.problem("a{500000}", bounded=True) is None
    assert re2_syntax.size("a{500000}") <= patterns.MAX_RE2_SIZE
