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
from mendari.core.spec import AgentManifest
from mendari.errors import AgentValidationError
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
ACTIONS_MINI = ROOT / "tests" / "fixtures" / "mini-agents" / "actions-mini"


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


@pytest.mark.parametrize("folder", [TRIAGE_DIR, ACTIONS_MINI], ids=["triage", "actions-mini"])
def test_a_value_of_another_kind_anywhere_is_refused_never_a_crash(folder: Path) -> None:
    """A manifest is another party's file: whatever kind of value stands anywhere in it, it
    loads or it is refused, as a validation error that names where, and nothing else is raised.
    A field's type holds this wherever code reads the value: typed `Any`, a threshold written
    `"0.5"` raised a TypeError, and a list for `policy.primary` or a rule's recommendation an
    unhashable one (the second re-check's finding 1)."""
    raw = yaml.safe_load((folder / "agent.yaml").read_text())
    AgentManifest.model_validate(raw)
    crashed = []
    for path in _every_path(raw):
        for value in OTHER_KINDS:
            edited = copy.deepcopy(raw)
            node = edited
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = value
            try:
                AgentManifest.model_validate(edited)
            except ValidationError:
                continue
            except Exception as error:  # anything but a refusal is what fails
                crashed.append(f"{'.'.join(map(str, path))} = {value!r}: {type(error).__name__}")
    assert crashed == []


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
