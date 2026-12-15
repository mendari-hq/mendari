# SPDX-License-Identifier: Apache-2.0
"""The published schemas of the agent protocol (`tests/contracts/agent-wire/`, written by
`scripts/agent_wire_schema.py`) say what this tree's engine and kit do, and what the latest
published release was observed to do. The cases are the ones `tests/test_agent_compatibility.py`
replays between that release and this tree (`tests/support/agent_wire.py`)."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError
from scripts import agent_wire_schema as script

from mendari import agent_kit
from mendari.core.agent import load_agent
from mendari.core.spec import Question
from mendari.errors import ProviderError
from mendari.providers import agent as provider
from tests.support import agent_wire as wire
from tests.support.older import LATEST

OBSERVED = wire.ROOT / "tests" / "contracts" / "releases" / LATEST.version / "agent.json"


def _held(name: str) -> Draft202012Validator:
    schema = json.loads((script.FOLDER / f"{name}.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


REQUEST, RESPONSE = _held("request"), _held("response")


@pytest.fixture(scope="module")
def agents(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return wire.write_agents(tmp_path_factory.mktemp("wire") / "agents")


@pytest.fixture(scope="module")
def matrix(agents: Path) -> list[wire.Wire]:
    return wire.matrix(agents)


def _request(agents: Path, case: wire.Wire) -> tuple[dict[str, Any], dict[str, Any], Any]:
    """The request the engine makes for `case`, with the questions and the outputs it asks for."""
    agent = load_agent(agents / case.agent)
    manifest = agent.manifest
    slot = manifest.providers[case.slot]
    config = slot.variants["live"].model_extra or {}
    questions = {key: manifest.questions[key] for key in slot.answers}
    outputs = provider.slot_outputs(manifest, case.slot, "live")
    body = provider.request_body(
        agent.id,
        case.slot,
        questions,
        {"case": case.name, **case.input},
        service_id=config.get("service_id"),
        system_prompt=config.get("system_prompt"),
        instructions=config.get("instructions"),
        state_fields=config.get("state_fields"),
        actions=manifest.actions,
        outputs=outputs,
    )
    return body, questions, outputs


def _broken(validator: Draft202012Validator, instance: Any) -> list[str]:
    return [f"{list(error.path)}: {error.validator}" for error in validator.iter_errors(instance)]


def test_the_schemas_are_what_the_code_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert script.main(["--check"]) == 0, "run scripts/agent_wire_schema.py"
    monkeypatch.setattr(script, "ROOT", tmp_path)
    monkeypatch.setattr(script, "FOLDER", tmp_path / "agent-wire")
    assert script.main(["--check"]) == 1  # no file yet
    assert script.main([]) == 0
    assert script.main(["--check"]) == 0
    monkeypatch.setattr(script.agent, "MAX_TOOL_CALLS", 65)
    assert script.main(["--check"]) == 1  # a limit that moved
    assert "response.schema.json is not what the code says" in capsys.readouterr().err
    assert script.main(["--other"]) == 2


def test_the_labels_a_question_may_have_are_the_schemas() -> None:
    def question(labels: int) -> Question:
        return Question(instructions="Which?", criteria={f"c{n}": "One." for n in range(labels)})

    for labels in (script.MIN_LABELS, script.MAX_LABELS):
        assert len(question(labels).labels) == labels
    for labels in (script.MIN_LABELS - 1, script.MAX_LABELS + 1):
        with pytest.raises(ValidationError, match="between 2 and 255"):
            question(labels)


@pytest.mark.parametrize("mode", ["minimal", "declared"])
def test_what_the_latest_release_was_observed_to_exchange_is_valid(mode: str) -> None:
    observed = json.loads(OBSERVED.read_text())[mode]
    assert _broken(REQUEST, observed["request"]) == []
    assert _broken(RESPONSE, observed["response"]) == []
    # And this tree's kit reads the request as the release's did.
    parsed = json.loads(json.dumps(asdict(agent_kit.Case.parse(observed["request"]))))
    assert {name: parsed[name] for name in observed["parsed"]} == observed["parsed"]


def test_every_request_the_engine_sends_is_valid(agents: Path, matrix: list[wire.Wire]) -> None:
    for case in matrix:
        body, _, _ = _request(agents, case)
        assert _broken(REQUEST, body) == [], case.name


@pytest.mark.parametrize(
    "change",
    [
        {"service_id": "https://service.test/x y"},
        {"service_id": "router\n"},
        {"questions": []},
        {"input": []},
        {"actions": []},
        {"outputs": []},
        {"system_prompt": None},
    ],
    ids=lambda change: repr(change),
)
def test_a_request_the_engine_would_not_send_is_not(agents: Path, change: dict[str, Any]) -> None:
    body, _, _ = _request(agents, wire.Wire("any", {}))
    assert _broken(REQUEST, {**body, **change})


def test_a_question_s_choices_and_levels_follow_its_type(agents: Path) -> None:
    body, _, _ = _request(agents, wire.Wire("any", {}, agent="plain"))
    route, urgent, rank = body["questions"]
    for question in (
        {**urgent, "choices": ["no", "yes"]},
        {**route, "levels": rank["levels"]},
        {key: value for key, value in rank.items() if key != "levels"},
    ):
        assert _broken(REQUEST, {**body, "questions": [question]})


def test_a_reply_is_accepted_exactly_when_the_schema_and_its_rules_say(
    agents: Path, matrix: list[wire.Wire]
) -> None:
    """Each reply of the matrix a service sent as it is: the engine accepts it and the schema does;
    or the engine refuses it, and either the schema does too or the case names the rule it breaks,
    one the schema states. Every rule stated is broken by some case."""
    rules = set(script.response_schema()["x-mendari-rules"])
    broken = set()
    for case in matrix:
        raw = case.reply.get("raw")
        if raw is None:
            continue
        _, questions, outputs = _request(agents, case)
        found = _broken(RESPONSE, raw)
        if case.codes == (None,):
            provider.validate_response(raw, questions, actions=True, outputs=outputs)
            assert found == [], case.name
            continue
        assert bool(found) == (case.rule is None), (case.name, found)
        if case.rule is not None:
            broken.add(case.rule)
        if case.rule == "reply-bytes":  # counted as it arrives, before it is read
            continue
        with pytest.raises(ProviderError) as refused:
            provider.validate_response(raw, questions, actions=True, outputs=outputs)
        assert refused.value.code == "invalid_response", case.name
    assert broken == rules


def test_what_the_kit_builds_is_valid(agents: Path, matrix: list[wire.Wire]) -> None:
    built = 0
    for case in matrix:
        if "answers" not in case.reply or case.codes[0] is not None:
            continue
        body, questions, outputs = _request(agents, case)
        given = case.reply.get("with", {})
        reply = agent_kit.respond(agent_kit.Case.parse(body), case.reply["answers"], **given)
        assert _broken(RESPONSE, reply) == [], case.name
        provider.validate_response(reply, questions, actions=True, outputs=outputs)
        built += 1
    assert built > 10
