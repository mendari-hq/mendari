# SPDX-License-Identifier: Apache-2.0
"""What a manifest's field types hold, as behaviour: a value of another kind anywhere in an
agent's manifest is refused, or the manifest loads, its providers are checked and it decides, and
nothing is ever raised; a word a field of choices does not list is refused at that field. A
field's type is code at class level, which mutmut never mutates (`tests/test_gate_constants.py`
holds each as written): typed `Any`, `allow_auto: "false"` automated, a threshold written `"0.5"`
raised as the manifest loaded, a score bound written as a word raised in every decision of its
rule (the second re-check of the tests' measures, finding 1).

Not among the tests `[tool.mutmut]` selects: it holds what mutmut does not mutate, and its
thousands of manifests, run for each mutant of nearly every function they reach, made the job
`mutation` twice as long (4.3 to 9.2 minutes on CI) and every mutant's tests longer, which the
budget for running mutants again is sized from (`scripts/check_mutants.py`)."""

from __future__ import annotations

import copy
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from mendari.core.agent import Agent
from mendari.core.policy import apply_policy, gate_words, matches
from mendari.core.spec import AgentManifest
from mendari.providers import Answer, ProviderInfo, config_problems
from tests.conftest import ROOT, TRIAGE_DIR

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


def test_this_file_is_not_among_the_tests_mutmut_runs() -> None:
    """What it holds mutmut never mutates, and what it costs would be paid for each mutant (the
    module's docstring): it runs in the job `test-run`, never in the job `mutation`."""
    mutmut = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mutmut"]
    assert "tests/test_manifest_kinds.py" not in mutmut["pytest_add_cli_args_test_selection"]
