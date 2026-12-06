# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from mendari import Agent, AuditStore, Decision, Outcome, load_agent
from mendari.errors import AgentValidationError
from tests.conftest import message
from tests.support.engine import pulled, sorter


def test_from_hub(triage: Decision) -> None:
    decision = Decision.from_hub("mendari-test/triage")
    assert decision.agent.digest == triage.agent.digest
    assert decision.provider_info["router"].variant == "rules"


def test_result_matches_generated_output_schema(triage: Decision) -> None:
    result = triage(message("Can I get a refill on my atorvastatin?", channel="portal"))
    Draft202012Validator(triage.agent.output_schema).validate(result.to_dict())
    assert result.agent_digest == triage.agent.digest
    assert result.input_hash.startswith("sha256:")  # no store, so no input hash key


def test_invalid_input_is_blocked_without_calling_providers(triage: Decision) -> None:
    result = triage({"message": {"body": "hi"}, "unexpected": True})
    assert result.outcome is Outcome.BLOCK
    assert result.answers == {}
    assert result.fallback is not None
    assert any("unexpected" in reason for reason in result.reasons)
    # No rule of the agent's policy decided it, and the decision names none (its record and
    # its JSON say `rule: null`): `PolicyResult.rule` is None unless a rule decided.
    assert result.rule is None and result.to_dict()["rule"] is None


def test_unknown_provider_slot_is_rejected(triage_agent: Agent) -> None:
    with pytest.raises(AgentValidationError, match="unknown provider slot") as refused:
        Decision(triage_agent, providers={"nope": "rules"})
    # What the agent has, never what was asked for.
    assert "['router', 'screen']" in str(refused.value) and "nope" not in str(refused.value)


def test_swapping_providers_keeps_the_contract(triage_agent: Agent) -> None:
    """The router's keyword rules by default; its agent variant (canned answers) in their place
    answers the same question in the same shape."""
    decision = Decision(triage_agent, providers={"router": "agent"})
    result = decision(message("I got a bill for $120 and my insurance should have covered it"))
    assert result.answers["destination"].provider.type == "agent"
    assert result.recommendation == "billing"


def test_provider_failure_falls_back_safely(
    triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The router's LLM with a model and no credential (no gateway key, and the suite's Vercel
    OIDC token refused): the decision abstains and says what a person does instead."""
    monkeypatch.setenv("LLM_MODEL", "openai/gpt-oss-120b")
    monkeypatch.delenv("AI_GATEWAY_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    decision = Decision(triage_agent, providers={"router": "llm"})
    result = decision(message("I need a refill"))
    assert result.outcome is Outcome.ABSTAIN
    assert result.errors == {"destination": "credential_unavailable"}
    assert result.fallback and "front desk" in result.fallback


def test_decisions_are_recorded_when_a_store_is_attached(triage_agent: Agent) -> None:
    with AuditStore(":memory:") as store:
        decision = Decision(triage_agent, store=store)
        result = decision(message("My A1c came back at 7.8, what does that mean?"))
        stored = store.get(result.id)
    assert stored is not None
    assert stored["record"]["input"]["message"]["body"].startswith("My A1c")
    assert stored["events"][0]["event"] == "decision.created"


SECRET = "Synthetic secret: chest pain since noon"  # must never leave the input


@pytest.mark.parametrize(
    "bad_input",
    [
        {"message": {"body": SECRET * 300}},  # longer than maxLength
        {"message": {"body": SECRET, "channel": SECRET}},  # not in the enum
        {"message": {"body": SECRET, "subject": SECRET * 20}},  # longer than maxLength
        {"message": SECRET},  # an object the schema wants, given as text
        {"message": {"body": SECRET, SECRET: SECRET}},  # a key the schema does not allow
        {"message": {"body": 7, "subject": [SECRET]}},  # wrong types
    ],
)
def test_rejection_reasons_never_quote_the_input(
    triage: Decision, bad_input: dict[str, object]
) -> None:
    """jsonschema's messages quote the value; reasons are stored in the audit trail and copied
    into the FHIR Task, so they are built from the schema alone."""
    result = triage(bad_input)
    assert result.outcome is Outcome.BLOCK and result.reasons
    assert SECRET not in json.dumps(result.to_dict())


def test_rejection_reasons_still_say_where_and_why(triage: Decision) -> None:
    result = triage({"message": {"body": "", "channel": "fax"}, "unexpected": True})
    assert result.reasons == (
        "input rejected: (root): has fields the schema does not allow: unexpected",
        "input rejected: message/body: must have at least 1 characters",
        "input rejected: message/body: does not match the pattern the schema requires",
        "input rejected: message/channel: is not one of the values the schema allows",
    )


def test_a_reason_given_once_per_missing_name_is_listed_once(tmp_path: Path) -> None:
    """jsonschema gives one error per name a `required` misses, each worded the same (it lists
    every missing name). An agent the deployment owns listed that reason once per name: with
    ten or more missing, they filled the ten reasons and the input's other problems were not
    shown. Each reason is listed once, in the order found, as for an agent on the bounded
    engine (`tests/test_bounded_budget.py`)."""

    def many(schema: dict[str, Any]) -> None:
        schema["required"] += [f"f{i}" for i in range(12)]
        schema["properties"]["age"] = {"type": "integer"}

    decision = Decision(load_agent(sorter(tmp_path, schema=many, agent_id="local/sorter")))
    assert not decision.agent.bounded
    assert decision.validate({"message": "my bill", "age": "forty"}) == [
        f"(root): {', '.join(f'f{i}' for i in range(12))} is required",
        "age: must be of type integer",
    ]


NOT_FINITE = "must be a finite number, not NaN or an infinity"


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf], ids=["nan", "inf", "-inf"])
def test_a_number_json_cannot_carry_is_refused_as_an_input_problem(
    tmp_path: Path, value: float
) -> None:
    """Python's json reads NaN and the infinities, and so does the server, but no schema keyword
    bounds them (every comparison with NaN is false: 30 <= NaN <= 45 held) and an agent's
    service cannot be sent them (a decision crashed, a 500 with nothing recorded, or decided on
    canned answers). Such an input is refused before any provider runs, as an input the schema
    refuses, for an agent the deployment owns and one it does not, naming each place."""

    def measured(schema: dict[str, Any]) -> None:
        schema["properties"]["temperature"] = {"type": "number", "minimum": 30, "maximum": 45}
        schema["properties"]["readings"] = {"type": "array", "items": {"type": "object"}}

    folder = sorter(tmp_path, schema=measured)
    inputs = {
        "message": "my bill",
        "temperature": value,
        "readings": [{"pulse": 72.0, "oxygen": value}, {"Not A Field": value}],
    }
    places = ["readings/0/oxygen", "readings/1/*", "temperature"]
    for agent in (load_agent(folder), pulled(folder)):
        decision = Decision(agent)
        assert decision.validate(inputs) == [f"{place}: {NOT_FINITE}" for place in places]
        result = decision.decide(inputs)
        assert result.outcome is Outcome.BLOCK and result.answers == {}
        assert result.reasons == tuple(f"input rejected: {p}: {NOT_FINITE}" for p in places)
    assert Decision(load_agent(folder)).validate({**inputs, "temperature": 37.5}) == [
        f"{place}: {NOT_FINITE}" for place in places[:2]
    ]


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf], ids=["nan", "inf", "-inf"])
def test_an_input_refused_for_a_number_json_cannot_carry_is_kept_as_json(
    tmp_path: Path, value: float
) -> None:
    """The refused input was kept as Python writes it, a bare `NaN` token in the stored record,
    which no JSON reader but Python's parses: an auditor's tool could not read the record or
    recompute what the chain covers. It is kept with null in each such place (the reason names
    them), and the decision's input hash is of what is kept. A caller who records the input
    it holds itself (`AuditStore.record`) gets the same."""

    def measured(schema: dict[str, Any]) -> None:
        schema["properties"]["temperature"] = {"type": "number"}

    store = AuditStore(tmp_path / "a.db")
    agent = load_agent(sorter(tmp_path, schema=measured))
    inputs = {"message": "my bill", "temperature": value, "readings": [value, 37.5]}
    kept = {"message": "my bill", "temperature": None, "readings": [None, 37.5]}

    def strict(text: str) -> Any:
        def refused(token: str) -> Any:
            raise ValueError(f"not JSON: {token}")

        return json.loads(text, parse_constant=refused)

    decided = Decision(agent, store=store).decide(inputs)
    assert decided.outcome is Outcome.BLOCK
    by_hand = Decision(agent).decide(inputs)
    store.record(by_hand, inputs)
    for result in (decided, by_hand):
        with store._db.session(exclusive=False) as db:
            row = db.one("SELECT record FROM decisions WHERE id = ?", (result.id,))
        assert row is not None and strict(row["record"])["input"] == kept
    assert decided.input_hash == store.phi.input_hash(kept)
    assert store.verify()["ok"]
    store.close()
