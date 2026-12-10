# SPDX-License-Identifier: Apache-2.0
"""What a manifest is refused for, word for word and at each bound (`core/spec.py`): the problem
an author reads for each rule the spec holds a manifest to, the bounds where a value stops being
accepted, and the small functions those rules are built on (names, versions, licences, code
system OIDs, argument menus, card summaries, prefetch templates). Each test pins what a mutant of
the gate code changed and no other test noticed (`scripts/check_mutants.py`)."""

from __future__ import annotations

import copy
import json
import re
from typing import Any

import pytest
import yaml
from pydantic import BaseModel, ValidationError

from mendari.core import spec
from mendari.core.spec import (
    MAX_ACTION_ENUM_CHARS,
    MAX_ACTION_SCHEMA_CHARS,
    MAX_ACTIONS_CHARS,
    MAX_OUTPUTS,
    MAX_RUBRICS,
    MAX_VERSION_CHARS,
    SUMMARY_CHARS,
    ActionSpec,
    AgentManifest,
    CdsCard,
    CdsHooksConfig,
    Condition,
    Question,
    Rubric,
    RubricCriterion,
    Thresholds,
    WrittenOutput,
    action_schema_problems,
    card_summary_problems,
    deployment_env_problem,
    is_spdx_expression,
    is_version,
    prefetch_problems,
    readable,
    variant_configs,
    version_key,
)
from tests.conftest import ROOT, TRIAGE_DIR

MINI = ROOT / "tests" / "fixtures" / "mini-agents" / "actions-mini"
WRITTEN = ROOT / "tests" / "fixtures" / "mini-agents" / "written-mini"
LONG = "a" * 50  # a valid key, longer than the 40 characters a problem shows of one


def raw(folder: Any = MINI) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((folder / "agent.yaml").read_text(encoding="utf-8"))
    return copy.deepcopy(loaded)


def refusal(manifest: dict[str, Any]) -> str:
    """The one problem a manifest is refused for, as its author reads it."""
    with pytest.raises(ValidationError) as refused:
        AgentManifest.model_validate(manifest)
    (error,) = refused.value.errors()
    return str(error["msg"]).removeprefix("Value error, ")


# -- the small functions the rules are built on ----------------------------------------------------


def test_a_key_reads_as_words() -> None:
    assert readable("medical_assistant") == "Medical assistant"
    assert readable("_x_") == "X"
    assert readable("") == ""


def test_a_question_names_a_label_as_its_manifest_says_or_as_words() -> None:
    question = Question.model_validate(
        {
            "instructions": "Who reads it?",
            "criteria": {"front_desk": "Admin.", "nurse": "Health."},
            "names": {"front_desk": "Reception"},
        }
    )
    assert question.name_of("front_desk") == "Reception"
    assert question.name_of("nurse") == "Nurse"


def test_versions_are_ordered_by_their_numbers_and_their_length_is_bounded() -> None:
    assert version_key("1.2.3") == ((1, "1"), (1, "2"), (1, "3"))
    assert version_key("1.2.3-rc.10") == version_key("1.2.3")  # a pre-release's numbers: none
    assert version_key("1.010.0") == version_key("1.10.0")
    assert version_key("1.10.0") > version_key("1.9.0") > version_key("1.1.0")
    longest = "1.2.3-" + "a" * (MAX_VERSION_CHARS - 6)
    assert len(longest) == MAX_VERSION_CHARS and is_version(longest)
    assert not is_version(longest + "a")
    assert not is_version("\u0661.2.3")  # ASCII digits only, as the registry and the log hold it


@pytest.mark.parametrize(
    ("text", "expression"),
    [
        # An exception after a parenthesis or an operator. (Not after `A AND`: a mutant that
        # steps back from WITH would loop on that one, and a hang decides nothing quickly.)
        ("(Apache-2.0 WITH LLVM-exception)", True),
        ("MIT OR (Apache-2.0 WITH LLVM-exception)", True),
        ("Apache-2.0 WITH LLVM-exception OR MIT", True),
        ("(MIT OR Apache-2.0) AND BSD-3-Clause", True),
        ("MIT) AND (Apache-2.0", False),  # a parenthesis closed before one was opened
        ("MIT WITH", False),
        ("MIT AND", False),
    ],
)
def test_an_spdx_expression_is_read_as_spdx_writes_it(text: str, expression: bool) -> None:
    assert is_spdx_expression(text) is expression


def test_an_oid_is_matched_whole_or_with_its_children_when_asked() -> None:
    bare = spec._oid("1.2.3")
    assert re.search(bare, "1.2.3") and re.search(bare, "urn:oid:1.2.3 next")
    for longer in ("1.2.3.4", "1.2.34", "11.2.3", "0.1.2.3"):
        assert re.search(bare, longer) is None, longer
    children = spec._oid("1.2.3", children=True)
    assert re.fullmatch(children, "1.2.3.4") and re.fullmatch(children, "1.2.3")
    assert re.search(children, "1.2.34") is None


def test_an_agent_may_not_choose_where_a_provider_reads_its_secrets() -> None:
    said = (
        "an agent may not choose the environment variables a provider reads its endpoint, model "
        "or key from; these are the deployment's. Remove: "
    )
    assert deployment_env_problem({"type": "llm", "model_env": "M", "api_key_env": "K"}) == (
        said + "api_key_env, model_env"
    )
    assert deployment_env_problem({"type": "agent", "token_env": "T"}) == said + "token_env"
    assert deployment_env_problem({"type": "rules", "api_key_env": "K"}) is None
    assert deployment_env_problem({"type": None, "api_key_env": "K"}) is None
    assert deployment_env_problem({"type": "llm"}) is None
    assert deployment_env_problem(["type", "llm", "api_key_env"]) is None


def test_each_variant_and_each_member_of_a_composite_is_listed_with_its_config() -> None:
    manifest = AgentManifest.model_validate(raw(TRIAGE_DIR))
    listed = {
        (slot, name, member): config for slot, name, member, config in variant_configs(manifest)
    }
    assert listed[("router", "agent", None)] == {
        "type": "agent",
        "service_id": "triage-router",
        "state_fields": ["message.subject", "message.body"],
        "mock_file": "fixtures/router.json",
    }
    assert listed[("screen", "checked", "second")] == {
        "type": "rules",
        "config": "logic/screen_rules.yaml",
    }
    assert listed[("screen", "checked", "agent")]["service_id"] == "triage-screen"
    assert ("screen", "checked", None) in listed
    assert len(listed) == 10  # 3 router variants, 5 screen variants, 2 members


def test_a_card_names_refused_input_in_any_of_its_three_places() -> None:
    assert CdsCard(summaries={"refill": "x"}, show=["refused"]).names_refused()
    assert CdsCard(summaries={"refill": "x"}, indicators={"refused": "info"}).names_refused()
    assert not CdsCard(summaries={"refill": "x"}).names_refused()


# -- an action's arguments schema ------------------------------------------------------------------


def string(**keywords: Any) -> dict[str, Any]:
    return {"type": "string", **keywords}


def obj(properties: dict[str, Any], *required: str) -> dict[str, Any]:
    made: dict[str, Any] = {"type": "object", "additionalProperties": False}
    made["properties"] = properties
    if required:
        made["required"] = list(required)
    return made


def test_an_arguments_schema_is_a_mapping_of_what_json_carries() -> None:
    assert action_schema_problems([]) == ["it must be a mapping"]
    assert action_schema_problems(string(title=float("nan"))) == [
        "it must hold only what JSON carries"
    ]


def test_an_arguments_schema_is_held_to_its_length_at_the_bound() -> None:
    padding = MAX_ACTION_SCHEMA_CHARS - len(json.dumps(string(description="")))
    longest = string(description="x" * padding)
    assert len(json.dumps(longest)) == MAX_ACTION_SCHEMA_CHARS
    assert action_schema_problems(longest) == []
    assert action_schema_problems(string(description="x" * (padding + 1))) == [
        f"it is longer than {MAX_ACTION_SCHEMA_CHARS:,} characters as JSON"
    ]


@pytest.mark.parametrize(
    ("other", "said"),
    [
        (5, "b: a schema is a mapping"),
        (string(pattern="x"), "b: keywords an arguments schema may not use: pattern"),
        (
            {"type": "date"},
            "b: `type` is one of object, array, string, integer, number, boolean",
        ),
        (
            obj({"c": obj({"d": obj({"e": obj({})})})}),
            "b.c.d.e: objects nest at most 4 deep",
        ),
        (
            {"type": "object", "additionalProperties": False, "properties": [1]},
            "b: `properties` is a mapping of at most 32",
        ),
        (
            obj({"no space": string()}),
            r"b: a property's name matches ^[A-Za-z_][A-Za-z0-9_]{0,63}\Z",
        ),
    ],
)
def test_a_schema_found_wrong_does_not_stop_the_rest_being_checked(other: Any, said: str) -> None:
    """Each problem that ends one schema's check is followed by the rest of the schema's: `b` is
    checked before `a`, the last property first."""
    schema = obj({"a": string(title=5), "b": other})
    assert action_schema_problems(schema) == [said, "a: `title` is a text"]


def test_unknown_keywords_are_named_five_at_most_each_cut_to_forty_characters() -> None:
    long_keyword = "z" * 45
    schema = string(**{key: 1 for key in ("pattern", "format", "anyOf", "oneOf", "$ref")})
    schema[long_keyword] = 1
    assert action_schema_problems(schema) == [
        "(root): keywords an arguments schema may not use: $ref, anyOf, format, oneOf, pattern"
    ]
    (said,) = action_schema_problems(string(**{long_keyword: 1}))
    assert said == f"(root): keywords an arguments schema may not use: {'z' * 40}"


def test_only_an_object_has_properties_required_or_additional_properties() -> None:
    for keyword, value in (("required", ["x"]), ("additionalProperties", False)):
        assert action_schema_problems(string(**{keyword: value})) == [
            "(root): only an object has properties"
        ]


def test_ten_problems_are_named_at_most() -> None:
    """Each property here has three problems, so the fourth checked makes twelve: ten are
    said."""
    bad = string(title=5, description=5, minLength=-1)
    found = action_schema_problems(obj({f"p{index}": bad for index in range(6)}))
    assert len(found) == 10
    assert found[:3] == ["p5: `title` is a text", "p5: `description` is a text",
                         "p5: `minLength` is a whole number, 0 or more"]  # fmt: skip


def test_an_enum_value_or_a_const_is_a_scalar_of_bounded_length() -> None:
    longest = "x" * MAX_ACTION_ENUM_CHARS
    assert action_schema_problems(string(enum=[longest])) == []
    assert action_schema_problems(string(enum=[longest + "x"])) == [
        f"(root): an `enum` value is no object or list, and a text of at most "
        f"{MAX_ACTION_ENUM_CHARS} characters"
    ]
    assert action_schema_problems(string(const=[1])) == ["(root): `const` is no object or list"]


def test_a_menu_counts_each_listed_value() -> None:
    """A `const` admits one value and a boolean two: the count the free-text rule holds to
    `MAX_ACTION_MENU` (ADR-0027)."""
    assert spec._menu(obj({"flag": {"type": "boolean"}}, "flag")) == 2
    assert spec._menu(obj({"kind": string(const="x")}, "kind")) == 1
    nineteen = obj({f"b{index}": {"type": "boolean"} for index in range(19)},
                   *(f"b{index}" for index in range(19)))  # fmt: skip
    assert spec._menu(nineteen) == 2**19 and not spec.holds_free_text(nineteen)
    twenty = obj({f"c{index}": string(const="x") for index in range(20)},
                 *(f"c{index}" for index in range(20)))  # fmt: skip
    assert spec._menu(twenty) == 1 and not spec.holds_free_text(twenty)


# -- the actions section ---------------------------------------------------------------------------


def test_an_action_name_out_of_bounds_is_shown_whole_up_to_its_bound_and_cut_after() -> None:
    manifest = raw()
    whole = "A" + "a" * 63  # 64 characters, and not lowercase
    manifest["actions"][whole] = {"description": "x", "effect": "read"}
    assert refusal(manifest) == (
        f"action name {whole!r} must match ^[a-z][a-z0-9_]*$, at most 64 characters"
    )
    manifest = raw()
    longer = "a" * 70
    manifest["actions"][longer] = {"description": "x", "effect": "read"}
    assert refusal(manifest) == (
        f"action name {('a' * 40 + '...')!r} must match ^[a-z][a-z0-9_]*$, at most 64 characters"
    )


def actions_of_length(total: int) -> dict[str, Any]:
    """Nine actions, named, whose request (spec section 13.5) is `total` characters as JSON."""
    actions = {
        f"action_{index}": {"description": "x", "effect": "read", "schema": string(description="")}
        for index in range(9)
    }
    sent = json.dumps(
        [{"name": name, "description": "x", "effect": "read", "schema": string(description="")}
         for name in actions]
    )  # fmt: skip
    room = total - len(sent)
    for action in actions.values():
        share = min(room, MAX_ACTION_SCHEMA_CHARS - 60)
        action["schema"] = string(description="d" * share)
        room -= share
    assert room == 0
    return actions


def test_the_actions_together_are_held_to_their_length_at_the_bound() -> None:
    manifest = raw()
    manifest["actions"] = actions_of_length(MAX_ACTIONS_CHARS)
    AgentManifest.model_validate(manifest)
    manifest["actions"] = actions_of_length(MAX_ACTIONS_CHARS + 1)
    assert refusal(manifest) == (
        f"actions are longer than {MAX_ACTIONS_CHARS:,} characters together, as a request "
        "sends them"
    )


# -- what a manifest refers to ---------------------------------------------------------------------


def test_a_question_answered_twice_names_both_slots() -> None:
    manifest = raw()
    manifest["providers"]["second"] = copy.deepcopy(manifest["providers"]["reader"])
    manifest["providers"]["second"]["answers"] = ["abusive"]
    assert refusal(manifest) == "question 'abusive' is answered by both 'reader' and 'second'"


def test_a_question_may_not_take_the_name_of_a_built_in_placeholder() -> None:
    manifest = raw()
    manifest["questions"]["priority"] = manifest["questions"].pop("abusive")
    manifest["providers"]["reader"]["answers"] = ["request", "priority"]
    manifest["policy"]["rules"][0]["when"]["question"] = "priority"
    assert refusal(manifest) == (
        "question key 'priority' is taken by the built-in placeholder {priority} (the decision's "
        "priority): rename the question"
    )


def test_a_rule_names_known_questions_and_labels() -> None:
    manifest = raw()
    manifest["policy"]["rules"][0]["when"]["question"] = "nope"
    assert refusal(manifest) == "rule 'abusive-message' references unknown question 'nope'"
    manifest = raw()
    manifest["policy"]["rules"][0]["when"]["labels"] = ["yes", "maybe", "never"]
    assert (
        refusal(manifest) == "rule 'abusive-message' references unknown labels ['maybe', 'never']"
    )


def test_policy_labels_and_automation_requirements_name_what_there_is() -> None:
    manifest = raw()
    manifest["policy"]["labels"] = {"elsewhere": {"allow_auto": False}}
    assert refusal(manifest) == "policy.labels has unknown label 'elsewhere'"
    manifest = raw()
    manifest["policy"]["automation_requires"] = {"reader": []}
    assert refusal(manifest) == "policy.automation_requires.reader must list variants of the slot"


def test_a_critical_label_and_a_benchmark_dataset_name_what_there_is() -> None:
    for critical in ({"question": "nope", "label": "yes"}, {"question": "abusive", "label": "x"}):
        manifest = raw()
        manifest["evaluation"] = {"critical": [critical]}
        name = f"{critical['question']}={critical['label']}"
        assert refusal(manifest) == f"evaluation.critical {name} is unknown"
    manifest = raw()
    manifest["evaluation"] = {"datasets": {"test": "data/test.jsonl"}, "benchmark_dataset": "x"}
    assert refusal(manifest) == "evaluation.benchmark_dataset must name one of evaluation.datasets"


def with_card(**card: Any) -> dict[str, Any]:
    manifest = raw()
    manifest["cds_hooks"] = {
        "hook": "patient-view",
        "title": "Mini",
        "description": "Mini.",
        "card": {"summaries": {"refill": "A refill"}, **card},
    }
    return manifest


def test_a_card_names_only_what_the_agent_has() -> None:
    assert refusal(with_card(indicators={"later": "info"})) == (
        "cds_hooks.card names unknown recommendations ['later']"
    )
    assert refusal(with_card(show=["refill", "later"])) == (
        "cds_hooks.card names unknown recommendations ['later']"
    )
    rule_card = {"summary": "Abusive", "indicator": "warning"}
    assert refusal(with_card(show=["refill"], also_show={"nope": rule_card})) == (
        "cds_hooks.card.also_show names unknown policy rules ['nope']"
    )
    assert refusal(with_card(also_show={"abusive-message": rule_card})) == (
        "cds_hooks.card.also_show needs a `show` list (every card shows)"
    )
    assert refusal(with_card(summaries={"refill": "For {whom}"})) == (
        "cds_hooks.card.summaries.refill uses unknown placeholders ['whom']"
    )


def test_refused_input_cannot_also_be_a_label_a_card_names() -> None:
    manifest = with_card(show=["refused"])
    manifest["questions"]["request"]["criteria"]["refused"] = "The patient refuses."
    assert refusal(manifest) == (
        "cds_hooks.card: 'refused' is a label of 'request' and the key of refused input"
    )


# -- written output --------------------------------------------------------------------------------


def test_each_written_output_and_rubric_is_checked_and_long_names_are_cut() -> None:
    manifest = raw(WRITTEN)
    output = manifest["outputs"].pop("reply_draft")
    manifest["outputs"]["given_draft"] = manifest["outputs"].pop("given_draft")  # first: no slot
    manifest["outputs"][LONG] = {**output, "slot": "z" * 45}
    manifest["rubrics"]["reply_quality"]["output"] = LONG
    assert refusal(manifest) == f"outputs.{'a' * 40}.slot names unknown slot {('z' * 40)!r}"


def test_a_written_output_comes_from_an_agent() -> None:
    manifest = raw(WRITTEN)
    output = manifest["outputs"].pop("reply_draft")
    manifest["outputs"][LONG] = output
    manifest["rubrics"]["reply_quality"]["output"] = LONG
    manifest["providers"]["reader"]["variants"]["agent"]["type"] = "rules"
    manifest["providers"]["reader"]["variants"]["agent"]["config"] = "x.yaml"
    assert refusal(manifest) == (
        f"outputs.{'a' * 40}.slot: slot 'reader' has no variant of type `agent`; only an agent "
        "writes an output (a composite's member does not count)"
    )


def test_a_rubric_alone_still_grades_a_declared_output() -> None:
    manifest = raw(WRITTEN)
    manifest.pop("outputs")
    manifest["rubrics"] = {LONG: {**manifest["rubrics"]["reply_quality"], "output": "o" * 45}}
    assert not manifest["evaluation"].get("grades")
    assert refusal(manifest) == f"rubrics.{'a' * 40}.output {('o' * 40)!r} is not a declared output"


def test_a_rubric_s_names_and_floors_are_checked_and_long_names_are_cut() -> None:
    manifest = raw(WRITTEN)
    rubric = manifest["rubrics"].pop("reply_quality")
    criteria = rubric["criteria"]
    criteria["Not_a_key"] = criteria.pop("plain_language")
    manifest["rubrics"][LONG] = rubric
    assert refusal(manifest) == (
        f"rubrics.{'a' * 40}: criterion key 'Not_a_key' must match ^[a-z][a-z0-9_]*$, at most 64 "
        "characters"
    )
    for floors, said in (
        ({"agreement": 0.5}, f"rubrics.{'a' * 40}.floors.agreement is below the engine's 0.6: a "
         "manifest may raise a floor, never lower it"),
        ({"max_judge_errors": 0.5}, f"rubrics.{'a' * 40}.floors.max_judge_errors is above the "
         "engine's 0.05: a manifest may lower this ceiling, never raise it"),
    ):  # fmt: skip
        manifest = raw(WRITTEN)
        manifest["rubrics"][LONG] = {**manifest["rubrics"].pop("reply_quality"), "floors": floors}
        assert refusal(manifest) == said


def test_an_output_s_name_is_held_to_its_bound() -> None:
    manifest = raw(WRITTEN)
    longest = "o" * 64
    manifest["outputs"][longest] = manifest["outputs"].pop("given_draft")
    manifest["rubrics"]["draft_check"]["output"] = longest
    AgentManifest.model_validate(manifest)
    manifest["outputs"][longest + "o"] = manifest["outputs"].pop(longest)
    manifest["rubrics"]["draft_check"]["output"] = longest + "o"
    assert refusal(manifest) == (
        f"output name {('o' * 40)!r} must match ^[a-z][a-z0-9_]*$, at most 64 characters"
    )


def test_grades_name_a_declared_rubric_and_dataset_and_long_names_are_cut() -> None:
    manifest = raw(WRITTEN)
    manifest["evaluation"]["grades"] = {LONG: {"dataset": "written", "file": "g.jsonl"}}
    assert refusal(manifest) == f"evaluation.grades.{'a' * 40} is not a declared rubric"
    manifest = raw(WRITTEN)
    manifest["rubrics"][LONG] = manifest["rubrics"].pop("reply_quality")
    manifest["evaluation"]["grades"] = {LONG: {"dataset": "nope", "file": "g.jsonl"}}
    assert refusal(manifest) == (
        f"evaluation.grades.{'a' * 40}.dataset must name one of evaluation.datasets"
    )


def test_outputs_and_rubrics_are_counted_at_their_bound() -> None:
    manifest = raw(WRITTEN)
    given = manifest["outputs"]["given_draft"]
    rubric = manifest["rubrics"]["reply_quality"]
    manifest["outputs"] = {f"out_{index}": given for index in range(MAX_OUTPUTS - 1)}
    manifest["outputs"]["reply_draft"] = {"description": "x", "slot": "reader"}
    manifest["rubrics"] = {f"rubric_{index}": rubric for index in range(MAX_RUBRICS)}
    AgentManifest.model_validate(manifest)
    manifest["outputs"]["one_more"] = given
    assert refusal(manifest) == f"an agent declares at most {MAX_OUTPUTS} outputs"
    manifest["outputs"].pop("one_more")
    manifest["rubrics"]["one_more"] = rubric
    assert refusal(manifest) == f"an agent declares at most {MAX_RUBRICS} rubrics"


# -- CDS Hooks: prefetch templates and card summaries ----------------------------------------------


def hooks(**prefetch: str) -> CdsHooksConfig:
    return CdsHooksConfig(hook="patient-view", title="t", description="d", prefetch=prefetch)


def test_a_prefetch_template_is_a_relative_read_or_search() -> None:
    valid = {
        "a": "Patient/{{context.patientId}}",
        "b": "Communication/abc-1.2",
        "c": "Observation?code=1234-5&_count=10",
        "d": "Patient",
    }
    assert prefetch_problems(hooks(**valid)) == []
    assert prefetch_problems(None) == []
    said = (
        " is not a read or search relative to the EHR's FHIR server (`Type/<id>`, "
        "`Type/{{context.<name>}}` or `Type?<query>`, with no `..`, `$` operation, `#` or "
        "whitespace)"
    )
    for template in (
        "Patient/.",  # a segment that is a dot
        "Patient/.?_count=1",
        "Patient?x=..",
        "http://ehr.example/Patient",
        "Patient/$everything",
    ):
        assert prefetch_problems(hooks(a="Patient", b=template)) == [
            f"cds_hooks.prefetch.b {template!r}{said}"
        ], template


def test_a_refused_prefetch_template_is_shown_whole_up_to_sixty_characters() -> None:
    exactly = "Patient/$" + "x" * 51
    longer = exactly + "y"
    assert len(exactly) == 60
    assert [
        problem.partition(" is not")[0] for problem in prefetch_problems(hooks(a=exactly, b=longer))
    ] == [
        f"cds_hooks.prefetch.a {exactly!r}",
        f"cds_hooks.prefetch.b {(exactly + '...')!r}",
    ]


def test_a_card_summary_is_measured_at_its_bound() -> None:
    def problems(**summaries: str) -> list[str]:
        manifest = with_card(summaries=summaries)
        return card_summary_problems(AgentManifest.model_validate(manifest))

    assert problems(refill="x" * SUMMARY_CHARS) == []
    assert problems(refill="{priority!r}", appointment="x" * (SUMMARY_CHARS + 1)) == [
        f"cds_hooks.card.summaries.appointment can read {SUMMARY_CHARS + 1} characters with "
        f"display names; a card's summary is at most {SUMMARY_CHARS} (CDS Hooks: under 140)"
    ]
    assert card_summary_problems(AgentManifest.model_validate(raw())) == []  # no card


# -- the refusals no other test reached ------------------------------------------------------------


def test_a_question_is_refused_for_each_shape_it_may_not_take() -> None:
    with pytest.raises(ValidationError, match="valid dictionary"):
        Question.model_validate("Who reads it?")
    with pytest.raises(ValidationError, match="label 'no' needs a non-empty criterion"):
        Question.model_validate({"instructions": "x", "criteria": {"yes": "Yes.", "no": " "}})
    levels = {"low": {"score": 0, "criterion": "Low."}, "high": {"score": 1, "criterion": "High."}}
    with pytest.raises(ValidationError, match="only score questions have `levels`"):
        Question.model_validate(
            {"instructions": "x", "criteria": {"low": "Low.", "high": "High."}, "levels": levels}
        )


def test_a_slot_s_default_variant_and_a_label_s_threshold_are_checked() -> None:
    manifest = raw()
    manifest["providers"]["reader"]["use"] = "elsewhere"
    assert refusal(manifest).startswith("default variant 'elsewhere' is not one of ['agent']")
    manifest = raw()
    manifest["policy"]["labels"] = {"refill": {"auto_threshold": 0.4}}
    assert refusal(manifest) == "policy.labels.refill.auto_threshold must be >= thresholds.review"


def test_a_composite_member_that_is_no_mapping_is_left_out_of_the_configs() -> None:
    manifest = raw()
    manifest["providers"]["reader"]["variants"]["checked"] = {
        "type": "check",
        "members": {"agent": {"type": "agent", "service_id": "x"}, "second": "rules"},
    }
    listed = [
        (name, member)
        for _, name, member, _ in variant_configs(AgentManifest.model_validate(manifest))
    ]
    assert listed == [("agent", None), ("checked", None), ("checked", "agent")]


def test_a_question_names_only_its_own_labels() -> None:
    with pytest.raises(
        ValidationError, match=r"`names` names labels the question does not have: \['maybe'\]"
    ):
        Question.model_validate(
            {"instructions": "x", "criteria": {"yes": "Yes.", "no": "No."}, "names": {"maybe": "M"}}
        )


def test_a_variant_naming_a_deployment_secret_is_refused_at_load() -> None:
    manifest = raw()
    manifest["providers"]["reader"]["variants"]["agent"]["token_env"] = "SOME_TOKEN"
    assert refusal(manifest) == (
        "an agent may not choose the environment variables a provider reads its endpoint, model "
        "or key from; these are the deployment's. Remove: token_env"
    )


# -- each model's own checks (its validators), word for word -------------------------------------


def refused(model: type[BaseModel], data: Any) -> list[tuple[tuple[Any, ...], str]]:
    """Every problem `model` refuses `data` for: where, and what its author reads."""
    with pytest.raises(ValidationError) as caught:
        model.model_validate(data)
    return [
        (tuple(error["loc"]), str(error["msg"]).removeprefix("Value error, "))
        for error in caught.value.errors()
    ]


LOW, MEDIUM, HIGH = (
    {"score": 0, "criterion": "Low."},
    {"score": 1, "criterion": "Medium."},
    {"score": 2, "criterion": "High."},
)
SECRETS = (
    "an agent may not choose the environment variables a provider reads its endpoint, model or "
    "key from; these are the deployment's. Remove: "
)


def test_a_question_has_between_two_and_255_labels() -> None:
    def labels(count: int) -> dict[str, Any]:
        return {"instructions": "x", "criteria": {f"l{i}": "x" for i in range(count)}}

    for count in (2, 255):
        assert len(Question.model_validate(labels(count)).labels) == count
    for count in (1, 256):
        assert refused(Question, labels(count)) == [
            (("criteria",), "a question needs between 2 and 255 labels")
        ]


def test_a_boolean_question_s_labels_are_yes_and_no_with_the_criteria_it_gives() -> None:
    def criteria(**given: str) -> dict[str, str]:
        data = {"instructions": "x", "type": "boolean", "criteria": given}
        return dict(Question.model_validate(data).criteria)

    assert criteria() == {"yes": "Yes.", "no": "No."}
    assert criteria(yes="It is.") == {"yes": "It is.", "no": "No."}
    assert criteria(no="It is not.") == {"yes": "Yes.", "no": "It is not."}


def test_a_score_question_s_labels_come_from_its_levels_ordered_by_score() -> None:
    question = Question.model_validate(
        {
            "instructions": "x",
            "type": "score",
            "levels": {"low": LOW, "high": HIGH, "medium": MEDIUM},
        }
    )
    assert question.criteria == {"low": "Low.", "high": "High.", "medium": "Medium."}
    assert question.labels == ["low", "medium", "high"]  # by score: not as written, nor by name


def test_a_score_level_s_criterion_is_read_only_from_a_level_that_is_a_mapping() -> None:
    """A level with no criterion, or one that is no mapping, gives its label an empty criterion:
    each field's own check names what is wrong, and nothing raises past the model."""
    data = {"instructions": "x", "type": "score", "levels": {"a": {"score": 0}, "b": HIGH}}
    assert refused(Question, data) == [
        (("criteria",), "label 'a' needs a non-empty criterion"),
        (("levels", "a", "criterion"), "Field required"),
    ]
    data["levels"] = {"a": "low", "b": HIGH}
    assert refused(Question, data) == [
        (("criteria",), "label 'a' needs a non-empty criterion"),
        (("levels", "a"), "Input should be a valid dictionary or instance of ScoreLevel"),
    ]


def test_a_question_has_levels_exactly_when_it_is_a_score_question() -> None:
    choice = {"instructions": "x", "criteria": {"low": "Low.", "high": "High."}}
    assert refused(Question, choice | {"levels": {"low": LOW, "high": HIGH}}) == [
        ((), "only score questions have `levels`")
    ]
    score = choice | {"type": "score", "levels": {"low": LOW}}
    assert refused(Question, score) == [
        ((), "a score question needs `levels` for exactly its labels")
    ]


def test_a_condition_names_what_it_matches_and_one_kind_of_confidence() -> None:
    assert refused(Condition, {"question": "q"}) == [
        ((), "a condition needs `labels`, `min_score` or `max_score`")
    ]
    assert refused(Condition, {"question": "q", "min_score": 1, "min_probability": 0.5}) == [
        ((), "`min_probability` needs the `labels` it applies to")
    ]
    both = {"question": "q", "labels": ["a"], "min_probability": 0.5, "min_confidence": 0.2}
    assert refused(Condition, both) == [((), "use `min_probability` or `min_confidence`, not both")]


def test_a_review_threshold_is_at_most_the_automation_thresholds_and_may_equal_them() -> None:
    assert refused(Thresholds, {"auto": 0.5, "review": 0.6}) == [
        ((), "thresholds.review must be <= thresholds.auto")
    ]
    assert Thresholds.model_validate({"auto": 0.5, "review": 0.5}).review == 0.5
    manifest = raw()  # thresholds.review is 0.5
    manifest["policy"]["labels"] = {"refill": {"auto_threshold": 0.5}}
    loaded = AgentManifest.model_validate(manifest)
    assert loaded.policy.labels["refill"].auto_threshold == loaded.policy.thresholds.review


def test_a_composite_variant_and_each_of_its_members_are_checked_for_secrets() -> None:
    """A variant that also carries a `members` key is checked itself, whatever its members, and
    so is each member that is a mapping. No test held the first until the validator was within
    mutmut's reach: a mutant that let an `llm` variant naming a secret load, beside an empty
    `members`, survived every test in the suite."""
    manifest = raw()
    variant = manifest["providers"]["reader"]["variants"]["agent"]
    variant |= {"api_key_env": "AWS_SECRET_ACCESS_KEY", "members": {}}
    assert refusal(manifest) == SECRETS + "api_key_env"
    manifest = raw()
    manifest["providers"]["reader"]["variants"]["checked"] = {
        "type": "check",
        "members": {"agent": {"type": "agent", "service_id": "x", "token_env": "T"}},
    }
    assert refusal(manifest) == SECRETS + "token_env"


def test_an_action_is_refused_word_for_word_for_its_description_and_its_schema() -> None:
    assert refused(ActionSpec, {"description": "   ", "effect": "read"}) == [
        (("description",), "an action needs a description a person can read")
    ]
    schema = {"type": "object", "additionalProperties": True, "properties": {"a": {"type": "x"}}}
    assert refused(ActionSpec, {"description": "x", "effect": "read", "schema": schema}) == [
        (
            ("schema",),
            "schema: (root): an object sets `additionalProperties: false`; a: `type` is one of "
            "object, array, string, integer, number, boolean",
        )
    ]


def test_a_written_output_is_refused_word_for_word() -> None:
    assert refused(WrittenOutput, {"description": "  ", "slot": "reader"}) == [
        ((), "an output needs a description a person can read")
    ]
    for both_or_neither in ({"slot": "reader", "input": "draft"}, {}):
        assert refused(WrittenOutput, {"description": "A reply.", **both_or_neither}) == [
            ((), "an output names exactly one of `slot` and `input`")
        ]
    assert refused(WrittenOutput, {"description": "A reply.", "input": "a..b"}) == [
        ((), "`input` is a dotted field of the input, such as `draft`")
    ]


def test_a_rubric_criterion_is_refused_word_for_word_and_two_levels_are_enough() -> None:
    def criterion(**given: Any) -> dict[str, Any]:
        return {"instructions": "x", **given}

    two = {"low": LOW, "high": HIGH}
    assert RubricCriterion.model_validate(criterion(type="score", levels=two, pass_from="high"))
    seven = {f"l{i}": {"score": i, "criterion": "x"} for i in range(7)}
    assert RubricCriterion.model_validate(criterion(type="score", levels=seven, pass_from="l1"))
    eight = seven | {"l7": {"score": 7, "criterion": "x"}}
    said = [
        (
            criterion(criteria={"a": "A.", "b": "B."}),
            "a criterion is `boolean` or `score`, never `choice`",
        ),
        (
            criterion(type="boolean", pass_from="yes"),
            "a yes/no criterion takes no `pass_from`: `yes` passes",
        ),
        (
            criterion(type="score", levels=eight, pass_from="l1"),
            "a score criterion has 2 to 7 levels",
        ),
        (
            criterion(type="score", levels={"a": LOW, "b": LOW}, pass_from="a"),
            "a score criterion's levels have distinct scores",
        ),
        (
            criterion(type="score", levels=two),
            "a score criterion names `pass_from`, the lowest level that passes",
        ),
    ]
    for data, problem in said:
        assert refused(RubricCriterion, data) == [((), problem)]


def test_a_rubric_s_context_fields_are_refused_word_for_word() -> None:
    rubric = {"output": "reply", "criteria": {"clear": {"type": "boolean", "instructions": "x"}}}
    assert refused(Rubric, rubric | {"context_fields": ["a", "a"]}) == [
        (("context_fields",), "`context_fields` names a field more than once")
    ]
    assert refused(Rubric, rubric | {"context_fields": ["a..b"]}) == [
        (("context_fields",), "`context_fields` are dotted fields of the input")
    ]


def test_an_agent_s_id_version_licence_and_code_systems_are_refused_word_for_word() -> None:
    said = {
        "id": ("Mendari/x", "id must look like 'namespace/name' (lowercase, digits, dashes)"),
        "version": (
            "1.0",
            f"version must be semantic (MAJOR.MINOR.PATCH), at most {MAX_VERSION_CHARS} characters",
        ),
        "license": (
            "MIT OR",
            "license must be an SPDX license expression, e.g. Apache-2.0 or MIT OR Apache-2.0",
        ),
        "code_systems": (
            [{"url": "http://snomed.info/sct", "name": "SNOMED CT"}],
            "code system http://snomed.info/sct is SNOMED CT (SNOMED International), whose codes "
            "are licensed: give a licence_note saying the terms the agent uses it under",
        ),
    }
    for key, (value, problem) in said.items():
        manifest = raw()
        manifest[key] = value
        assert refused(AgentManifest, manifest) == [((key,), problem)]


def test_every_problem_between_a_manifest_s_parts_is_named_in_its_one_refusal() -> None:
    manifest = raw()
    manifest["policy"]["labels"] = {"nope": {}}
    manifest["evaluation"] = {"benchmark_dataset": "elsewhere"}
    assert refusal(manifest) == (
        "policy.labels has unknown label 'nope'; evaluation.benchmark_dataset must name one of "
        "evaluation.datasets"
    )


# -- each problem an f-string writes, whole --------------------------------------------------------

# The job's mutmut changes an f-string's words too (`scripts/check_mutants.py`, `fstring_words`),
# and 45 of those changes, to 17 f-strings, survived every test it ran: each problem was matched by
# a piece of it, or by no test it selects (the fourth re-check's finding 2). Each is pinned whole
# here, as its author reads it. A change to the manifest, and the one problem it is refused for.


def question_renamed(manifest: dict[str, Any]) -> None:
    """The question `abusive` renamed `Bad`, everywhere the manifest names it."""
    manifest["questions"]["Bad"] = manifest["questions"].pop("abusive")
    manifest["providers"]["reader"]["answers"] = ["request", "Bad"]
    manifest["policy"]["rules"][0]["when"]["question"] = "Bad"


def automated_at_risk_level_2(manifest: dict[str, Any]) -> None:
    """The rule `abusive-message` automated, at a risk level that forbids it."""
    manifest["risk"]["level"] = 2
    manifest["policy"]["rules"][0]["outcome"] = "AUTO"


CROSS_REFERENCES = {
    "question key 'Bad' must match {key}": question_renamed,
    "provider slot 'reader' answers unknown question 'nope'": (
        lambda m: m["providers"]["reader"]["answers"].append("nope")
    ),
    "question 'abusive' is not answered by any provider slot": (
        lambda m: m["providers"]["reader"].update(answers=["request"])
    ),
    "policy.primary 'nope' is not a question": lambda m: m["policy"].update(primary="nope"),
    "rule 'abusive-message': score bounds need a score question": (
        lambda m: m["policy"]["rules"][0]["when"].update(min_score=1.0)
    ),
    "rule 'abusive-message' recommends 'nope', which is not a label of 'request'": (
        lambda m: m["policy"]["rules"][0].update(recommendation="nope")
    ),
    "rule 'abusive-message' requests AUTO, which risk level 2 forbids": automated_at_risk_level_2,
}


@pytest.mark.parametrize("problem", list(CROSS_REFERENCES))
def test_each_problem_between_a_manifest_s_parts_is_worded_whole(problem: str) -> None:
    manifest = raw()
    CROSS_REFERENCES[problem](manifest)
    assert refusal(manifest) == problem.format(key=spec._KEY.pattern)


def test_each_problem_of_a_question_a_schema_and_a_card_is_worded_whole() -> None:
    boolean = {"instructions": "x", "type": "boolean", "criteria": {"yes": "Y.", "maybe": "M."}}
    assert refused(Question, boolean) == [
        ((), "a boolean question only has labels yes/no, not ['maybe']")
    ]
    named = {"instructions": "x", "criteria": {"Bad Label": "x", "ok": "y"}}
    assert refused(Question, named) == [
        (("criteria",), f"label 'Bad Label' must match {spec._KEY.pattern}")
    ]
    assert action_schema_problems(obj({"a": string()}, "a", "b")) == [
        "(root): `required` names only the object's properties"
    ]
    assert action_schema_problems(string(items=string())) == ["(root): only an array has `items`"]
    assert action_schema_problems({"type": "integer", "minimum": "1"}) == [
        "(root): `minimum` is a number"
    ]
    assert action_schema_problems(string(enum=[])) == [
        f"(root): `enum` lists 1 to {spec.MAX_ACTION_ENUM} values"
    ]
    url = "http://example.org/fhir/CodeSystem/synthetic"
    manifest = raw()
    manifest["code_systems"] = [{"url": url, "name": "A"}, {"url": url, "name": "B"}]
    assert refused(AgentManifest, manifest) == [
        (("code_systems",), f"code_systems names ['{url}'] more than once")
    ]
    card = CdsCard.model_validate(
        {
            "summaries": {"refill": "A refill"},
            "show": ["refill"],
            "also_show": {"abusive-message": {"summary": "Abusive", "indicator": "warning"}},
        }
    )
    assert card.summary_templates() == {
        "summaries.refill": "A refill",
        "also_show.abusive-message.summary": "Abusive",
    }
