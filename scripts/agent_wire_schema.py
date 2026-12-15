# SPDX-License-Identifier: Apache-2.0
"""Write tests/contracts/agent-wire/request.schema.json and response.schema.json: the JSON Schemas
of what the engine POSTs to an agent's service (`providers/agent.py` `request_body`) and of what it
accepts back (`validate_response`), from the limits and patterns that code reads (ADR-0040,
section 2).

Some rules tie a reply to its request, or count what JSON Schema does not (bytes, a sum). Each is
in the schema's `x-mendari-rules`, by name, with its limit where it has one.
`tests/test_agent_wire_schema.py` holds both files to the code: what the engine accepts and refuses
is what the schema and those rules say.

Usage:

    uv run python scripts/agent_wire_schema.py          # write both
    uv run python scripts/agent_wire_schema.py --check  # the files are what the code says
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, get_args

from mendari.core import actions as proposals
from mendari.core import spec
from mendari.providers import agent
from mendari.providers.base import MAX_CALL_COST_USD, MAX_CALL_TOKENS

ROOT = Path(__file__).resolve().parent.parent
FOLDER = ROOT / "tests" / "contracts" / "agent-wire"
DIALECT = "https://json-schema.org/draft/2020-12/schema"
# The labels a question may have: `spec._checked_labels` states the two numbers in place.
MIN_LABELS, MAX_LABELS = 2, 255

Schema = dict[str, Any]


def _or_null(schema: Schema) -> Schema:
    return {"anyOf": [schema, {"type": "null"}]}


def _matching(pattern: str, *never: str) -> Schema:
    """A string the whole of which matches `pattern`, and no part of which matches one of `never`.
    A newline is refused by itself: in some dialects, Python's among them, `$` also matches before
    a last one, and no one way to write the end of a text is in every dialect."""
    return {"type": "string", "pattern": pattern, "not": {"pattern": "|".join((r"\n", *never))}}


def _id() -> Schema:
    """A model or version id: never an address."""
    return _matching(agent.SERVICE_ID_PATTERN, "://")


def _named() -> Schema:
    return _matching(proposals.NAME_PATTERN)


def _rule(text: str, limit: float | None = None) -> Schema:
    return {"rule": text} if limit is None else {"rule": text, "limit": limit}


def _question() -> Schema:
    described = {"type": "string", "minLength": 1}
    level = {
        "type": "object",
        "required": ["score", "criterion"],
        "properties": {"score": {"type": "number"}, "criterion": described},
    }
    return {
        "type": "object",
        "required": ["key", "type", "instructions", "choices", "criteria"],
        "properties": {
            "key": described,
            "type": {"enum": list(get_args(spec.Question.model_fields["type"].annotation))},
            "instructions": described,
            "choices": {
                "type": "array",
                "items": described,
                "minItems": MIN_LABELS,
                "maxItems": MAX_LABELS,
                "uniqueItems": True,
            },
            "criteria": {
                "type": "object",
                "additionalProperties": described,
                "minProperties": MIN_LABELS,
                "maxProperties": MAX_LABELS,
            },
            "levels": {"type": "object", "additionalProperties": level},
        },
        "allOf": [
            {
                "if": {"properties": {"type": {"const": "boolean"}}},
                "then": {"properties": {"choices": {"const": ["yes", "no"]}}},
            },
            {
                "if": {"properties": {"type": {"const": "score"}}},
                "then": {"required": ["levels"]},
                "else": {"not": {"required": ["levels"]}},
            },
        ],
    }


def request_schema() -> Schema:
    """What the engine sends."""
    prompt = {"type": "string", "maxLength": agent.MAX_PROMPT_CHARS}
    action = {
        "type": "object",
        "required": ["name", "description", "effect"],
        "properties": {
            "name": _named(),
            "description": {
                "type": "string",
                "minLength": 1,
                "maxLength": spec.MAX_ACTION_DESCRIPTION,
            },
            "effect": {"enum": [effect.value for effect in spec.Effect]},
            "schema": {"type": "object"},
        },
    }
    output = {
        "type": "object",
        "required": ["name", "description", "max_chars"],
        "properties": {
            "name": _named(),
            "description": {
                "type": "string",
                "minLength": 1,
                "maxLength": spec.MAX_OUTPUT_DESCRIPTION,
            },
            "max_chars": {"type": "integer", "minimum": 1, "maximum": spec.MAX_OUTPUT_CHARS},
        },
    }
    return {
        "$schema": DIALECT,
        "title": "What Mendari POSTs to an agent's service",
        "description": (
            "`actions` and `outputs` are left out, never empty, when the manifest declares none; "
            "`system_prompt` and `instructions` when it has none. A service ignores a key it does "
            "not know. Generated by scripts/agent_wire_schema.py; do not edit."
        ),
        "type": "object",
        "required": ["agent_id", "slot", "service_id", "questions", "input"],
        "properties": {
            "agent_id": {"type": "string", "minLength": 1},
            "slot": {"type": "string", "minLength": 1},
            "service_id": _or_null(_matching(agent.SERVICE_ID_PATTERN)),
            "questions": {
                "type": "array",
                "items": _question(),
                "minItems": 1,
                "maxItems": agent.MAX_QUESTIONS,
            },
            "input": {"type": "object"},
            "system_prompt": prompt,
            "instructions": prompt,
            "actions": {
                "type": "array",
                "items": action,
                "minItems": 1,
                "maxItems": spec.MAX_ACTIONS,
            },
            "outputs": {
                "type": "array",
                "items": output,
                "minItems": 1,
                "maxItems": spec.MAX_OUTPUTS,
            },
        },
        "x-mendari-rules": {
            "request-chars": _rule(
                "The whole request is at most this many characters as JSON.",
                agent.MAX_REQUEST_CHARS,
            ),
            "actions-chars": _rule(
                "The declared actions together are at most this many characters as JSON.",
                spec.MAX_ACTIONS_CHARS,
            ),
            "question-keys-differ": _rule("No two questions have one key."),
            "criteria-match-choices": _rule(
                "`criteria`, and a score question's `levels`, have the choices and no other key."
            ),
            "choices-in-order": _rule(
                "Choices are in the manifest's order, a score question's by score, lowest first."
            ),
            "names-differ": _rule("No two actions have one name, and no two outputs."),
        },
    }


def _answer() -> Schema:
    probability = {"type": "number", "minimum": 0, "maximum": 1}
    return {
        "type": "object",
        "required": ["value"],
        "properties": {
            "value": {"type": ["string", "boolean"]},
            "probabilities": _or_null({"type": "object", "additionalProperties": probability}),
            "confidence": _or_null(probability),
            "rationale": {"type": ["string", "null"]},
        },
        # Without a distribution, the confidence is what there is to go on.
        "if": {"required": ["probabilities"], "properties": {"probabilities": {"type": "object"}}},
        "else": {"required": ["confidence"], "properties": {"confidence": probability}},
    }


def _usage() -> Schema:
    tokens = {"type": "integer", "minimum": 0, "maximum": MAX_CALL_TOKENS}
    cost = _or_null({"type": "number", "minimum": 0, "maximum": MAX_CALL_COST_USD})
    names = (
        ("input_tokens", "prompt_tokens", tokens),
        ("output_tokens", "completion_tokens", tokens),
        ("cost_usd", "cost", cost),
    )
    return {
        "type": "object",
        "properties": {name: schema for name, _, schema in names},
        # The other name is read only where the first is left out.
        "allOf": [
            {"if": {"not": {"required": [name]}}, "then": {"properties": {other: schema}}}
            for name, other, schema in names
        ],
    }


def response_schema() -> Schema:
    """What the engine accepts."""
    action = {
        "type": "object",
        "required": ["name"],
        "properties": {"name": _named(), "arguments": {"type": "object"}},
        "additionalProperties": False,
    }
    text = {"type": "string", "maxLength": spec.MAX_OUTPUT_CHARS}
    call = {"anyOf": [{"type": "string", "pattern": r"\S"}, {"type": "object"}]}
    return {
        "$schema": DIALECT,
        "title": "What Mendari accepts from an agent's service",
        "description": (
            "A key that is not named here is ignored at the top, in an answer and in `usage`. "
            "`outputs` is read only when the request asked for some. A reply that breaks this or a "
            "rule of `x-mendari-rules` is `invalid_response`, and nothing of it is used. Generated "
            "by scripts/agent_wire_schema.py; do not edit."
        ),
        "type": "object",
        "required": ["answers"],
        "properties": {
            "answers": {
                "type": "object",
                "additionalProperties": _answer(),
                "minProperties": 1,
                "maxProperties": agent.MAX_QUESTIONS,
            },
            "model": _or_null(_id()),
            "service_version": _or_null(_id()),
            "usage": _or_null(_usage()),
            "tool_calls": _or_null(
                {"type": "array", "items": call, "maxItems": agent.MAX_TOOL_CALLS}
            ),
            "actions": _or_null(
                {"type": "array", "items": action, "maxItems": proposals.MAX_PROPOSED}
            ),
            "outputs": _or_null({"type": "object", "additionalProperties": text}),
        },
        "x-mendari-rules": {
            "reply-bytes": _rule(
                "The whole reply is at most this many bytes.", agent.MAX_RESPONSE_BYTES
            ),
            "answers-match-questions": _rule(
                "`answers` has each question of the request, by its key, and no other."
            ),
            "value-declared": _rule(
                "`value` is one of the question's choices; for a boolean question, true and false "
                "are yes and no."
            ),
            "probabilities-every-label": _rule(
                "`probabilities` has each of the question's choices and no other."
            ),
            "probabilities-sum": _rule(
                "`probabilities` sum to 1, within this.", agent.PROBABILITY_SUM_TOLERANCE
            ),
            "value-most-probable": _rule(
                "No choice is more probable than `value` by more than this, each probability "
                "divided by their sum.",
                agent.MOST_PROBABLE_TOLERANCE,
            ),
            "confidence-matches": _rule(
                "`confidence` beside `probabilities` is the probability of `value` divided by "
                "their sum, within this.",
                agent.PROBABILITY_SUM_TOLERANCE,
            ),
            "confidence-above-chance": _rule(
                "`confidence` without `probabilities` is at least 1 / the number of choices, less "
                "this.",
                agent.CHANCE_TOLERANCE,
            ),
            "tokens-written-as-integers": _rule(
                "A token count is written without a fraction or an exponent: 3, never 3.0 or 3e0, "
                "which JSON Schema takes for the same integer."
            ),
            "tokens-total": _rule(
                "Input and output tokens together are at most this.", MAX_CALL_TOKENS
            ),
            "action-arguments-chars": _rule(
                "An action's `arguments` are at most this many characters as JSON with sorted "
                "keys and no spaces.",
                proposals.MAX_ARGUMENT_CHARS,
            ),
            "action-arguments-depth": _rule(
                "An action's `arguments` nest at most this deep, themselves counted.",
                proposals.MAX_ARGUMENT_DEPTH,
            ),
            "outputs-declared": _rule("`outputs` names only outputs the request asked for."),
            "output-max-chars": _rule("A text is no longer than its output's `max_chars`."),
        },
    }


def rendered() -> dict[Path, str]:
    """Both files as committed: sorted keys, two-space indent, one trailing newline."""
    made = {"request": request_schema(), "response": response_schema()}
    return {
        FOLDER / f"{name}.schema.json": json.dumps(schema, indent=2, sort_keys=True) + "\n"
        for name, schema in made.items()
    }


def main(argv: list[str]) -> int:
    if argv not in ([], ["--check"]):
        print(__doc__, file=sys.stderr)
        return 2
    stale = 0
    for path, text in rendered().items():
        if not argv:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        elif not path.is_file() or path.read_text(encoding="utf-8") != text:
            print(
                f"{path.relative_to(ROOT)} is not what the code says: run "
                "scripts/agent_wire_schema.py",
                file=sys.stderr,
            )
            stale = 1
    return stale


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
