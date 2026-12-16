# SPDX-License-Identifier: Apache-2.0
"""The HTTP protocol between the engine (`providers/agent.py`) and an agent's service
(`agent_kit.py`), as exchanges to replay between two versions of Mendari (ADR-0040, section 2).

`matrix()` is the fixtures: each `Wire` is one case, what its service replies and what the engine
must make of it. `exchange` replays them all between an engine and a kit, each in an interpreter
of its own and over loopback HTTP (`agent_wire_driver.py`), and `differences` says where two runs
do not agree. `tests/test_agent_compatibility.py` crosses the released versions with this tree;
`tests/test_agent_wire_schema.py` holds the same fixtures to this tree's validator and to the
published schemas, without a process. Every text here is synthetic."""

from __future__ import annotations

import contextlib
import functools
import json
import subprocess
import threading
from collections.abc import Iterator, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from mendari.core import actions as proposals
from mendari.core.agent import load_agent
from mendari.core.spec import MAX_ACTIONS, MAX_OUTPUT_CHARS
from mendari.providers import agent as provider
from tests.support.older import ROOT, STEP_SECONDS, child_environment

DRIVER = Path(__file__).with_name("agent_wire_driver.py")
TOKEN = "synthetic-wire-token"
KEPT_IN = "what the manifest does not send"

Document = dict[str, Any]

# -- the agents ----------------------------------------------------------------------------------

QUESTIONS: Document = {
    # Declared out of alphabetical order, so an order that changes is seen (a tie takes the
    # first), and the levels out of score order: they are asked lowest first.
    "route": {"instructions": "Which queue?", "criteria": {"z": "Last", "a": "First", "m": "Mid"}},
    "urgent": {"type": "boolean", "instructions": "Is it urgent?"},
    "rank": {
        "type": "score",
        "instructions": "Which level?",
        "levels": {
            "high": {"score": 2, "criterion": "High"},
            "low": {"score": 0, "criterion": "Low"},
            "mid": {"score": 0.5, "criterion": "Middle"},
        },
    },
}
ACTIONS: Document = {
    "assign": {
        "description": "Choose a queue.",
        "effect": "write",
        "schema": {
            "type": "object",
            "properties": {"queue": {"type": "string", "enum": ["z", "a"]}},
            "required": ["queue"],
            "additionalProperties": False,
        },
    },
    "nudge": {"description": "Remind the desk.", "effect": "contact", "allow_auto": False},
}
OUTPUTS: Document = {
    "draft": {"description": "Draft.", "slot": "reader", "max_chars": MAX_OUTPUT_CHARS},
    "line": {"description": "One line.", "slot": "reader", "max_chars": 40},
}
WIDE: Document = {
    f"q{number}": {"instructions": f"Question {number}?", "criteria": {"b": "B", "a": "A"}}
    for number in range(provider.MAX_QUESTIONS)
}


def _manifest(name: str, questions: Document, slots: Document, **more: Any) -> Document:
    return {
        "spec_version": "0.4",
        "id": f"mendari-test/wire-{name}",
        "version": "0.1.0",
        "name": f"Wire {name} (test fixture)",
        "summary": "Synthetic agent for the protocol's compatibility tests.",
        "publisher": {"name": "Mendari tests", "type": "community"},
        "license": "Apache-2.0",
        "risk": {"level": 0, "category": "administrative", "rationale": "Test fixture."},
        "card": {
            "intended_use": "Test fixture only.",
            "intended_users": ["Mendari developers"],
            "patient_population": "Synthetic.",
            "provenance": "synthetic",
        },
        "inputs": {"schema": "input.schema.json"},
        "questions": questions,
        "providers": {
            slot: {
                "answers": answers,
                "use": "live",
                "variants": {"live": {"type": "agent", **config}},
            }
            for slot, (answers, config) in slots.items()
        },
        "policy": {
            "primary": next(iter(questions)),
            "thresholds": {"auto": 0.9, "review": 0.5},
            "fallback": "A person reads it.",
        },
        **more,
    }


AGENTS: dict[str, Document] = {
    # Everything the manifest may add to a request, and two slots.
    "full": _manifest(
        "full",
        QUESTIONS,
        {
            "reader": (
                ["route", "rank"],
                {
                    "service_id": "router",
                    "system_prompt": "You sort synthetic notes.",
                    "instructions": "Answer each question.",
                    "state_fields": ["case", "note.text"],
                },
            ),
            "screen": (["urgent"], {"service_id": "screener", "state_fields": ["case"]}),
        },
        actions=ACTIONS,
        outputs=OUTPUTS,
    ),
    # Nothing it may leave out.
    "plain": _manifest("plain", QUESTIONS, {"reader": (["route", "urgent", "rank"], {})}),
    "wide": _manifest("wide", WIDE, {"reader": (list(WIDE), {})}),
    "repeated": _manifest(
        "repeated",
        QUESTIONS,
        {"reader": (["route"], {"repeat": 3}), "rest": (["urgent", "rank"], {})},
    ),
    "hasty": _manifest(
        "hasty", QUESTIONS, {"reader": (["route", "urgent", "rank"], {"timeout_seconds": 0.5})}
    ),
}


def write_agents(folder: Path) -> Path:
    """Each agent's files under `folder`, as any version loads them."""
    for name, manifest in AGENTS.items():
        (folder / name).mkdir(parents=True)
        (folder / name / "agent.yaml").write_text(json.dumps(manifest))
        (folder / name / "input.schema.json").write_text(json.dumps({"type": "object"}))
    return folder


# -- the cases -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Wire:
    """One case: what `agent`'s `slot` is asked, how its service replies (the driver's
    `Scripted`), and what the engine must make of it."""

    name: str
    reply: Document
    agent: str = "full"
    slot: str = "reader"
    input: Document = field(default_factory=dict)
    # One ask in one scope unless given: each scope is a decision, each draw in it an ask.
    scopes: tuple[Document, ...] = ()
    token: str | None = None
    # The codes its asks give, None for an answer.
    codes: tuple[str | None, ...] = (None,)
    # For a raw reply that breaks the contract: the rule of `response.schema.json` it breaks that
    # JSON Schema cannot say (`x-mendari-rules`); None when the schema itself refuses it.
    rule: str | None = None
    sent: int = 1  # the calls whose request the service reads

    def asked(self, agents: Path) -> Document:
        """As the driver's plan has it."""
        scopes = self.scopes or ({"name": self.name, "draws": ["answer"]},)
        said = {"token": self.token} if self.token is not None else {}
        return {
            "name": self.name,
            "agent": str(agents / self.agent),
            "slot": self.slot,
            "input": {"case": self.name, **self.input},
            "scopes": list(scopes),
            **said,
        }


# A reply to the `full` agent's reader with everything it may hold: what `respond` builds.
BODY: Document = {
    "answers": {
        "route": {"value": "a", "probabilities": {"z": 0.2, "a": 0.7, "m": 0.1}},
        "rank": {"value": "mid", "confidence": 0.75, "rationale": "Synthetic reason."},
    },
    "model": "synthetic/model-1",
    "service_version": "r1",
    "usage": {"input_tokens": 12, "output_tokens": 3, "cost_usd": 0.25},
    "tool_calls": ["look_up", {"name": "count", "found": 2}],
    "actions": [{"name": "assign", "arguments": {"queue": "z"}}, {"name": "nudge"}],
    "outputs": {"draft": "Synthetic draft.", "line": "One line."},
}
ANSWERS: Document = {"route": {"z": 2, "a": 7, "m": 1}, "rank": ["mid", 0.75]}
PLAIN: Document = {"route": ["a", 0.8], "urgent": ["no", 0.95], "rank": ["low", 0.6]}
PLAIN_BODY: Document = {
    "answers": {key: {"value": label, "confidence": sure} for key, (label, sure) in PLAIN.items()},
    "service_version": "r1",
}


def body(path: str = "", value: Any = None) -> Document:
    """`BODY` with the value at `path` (dotted) set, or left out when `value` is `LEFT_OUT`."""
    made = deepcopy(BODY)
    if path:
        *parents, leaf = path.split(".")
        at = functools.reduce(lambda node, key: node[key], parents, made)
        if value is LEFT_OUT:
            del at[leaf]
        else:
            at[leaf] = value
    return made


LEFT_OUT = object()
LONG_REASON = "r" * (provider.MAX_RATIONALE_CHARS + 1)
LONG_TOOL = "t" * (provider.MAX_TOOL_NAME_CHARS + 1)
UNSEEN_DRAFT = "Take\N{RIGHT-TO-LEFT OVERRIDE}01 \N{LATIN SMALL LETTER E WITH ACUTE}"


def _arguments(chars: int) -> Document:
    """Arguments that are exactly `chars` characters as the engine counts them."""
    return {"t": "x" * (chars - len(proposals.canonical({"t": ""})))}


def _nested(depth: int) -> Document:
    made: Document = {}
    for _ in range(depth - 1):
        made = {"in": made}
    return made


def _bytes(size: int) -> Document:
    """A reply of exactly `size` bytes as the kit's service sends it."""
    made = body("tool_calls", [{"name": "look_up", "found": ""}])
    sent = len(json.dumps(made, separators=(",", ":"), ensure_ascii=False).encode())
    made["tool_calls"][0]["found"] = "x" * (size - sent)
    return made


def _request_of(chars: int, name: str, agents: Path) -> Document:
    """The input that makes the `plain` agent's request exactly `chars` characters."""
    agent = load_agent(agents / "plain")
    asked = {"case": name, "note": ""}
    empty = provider.request_body(agent.id, "reader", agent.manifest.questions, asked)
    return {"note": "x" * (chars - len(json.dumps(empty)))}


def _valid(agents: Path) -> list[Wire]:
    draws = ["answer", "answer", "1", "check"]
    limit = provider.MAX_REQUEST_CHARS
    many = [["nudge", {}]] * (MAX_ACTIONS - 1)
    return [
        Wire("nothing optional", {"answers": PLAIN}, agent="plain"),
        Wire("actions and outputs left out", {"answers": ANSWERS}),
        Wire("actions and outputs empty", {"raw": {**BODY, "actions": [], "outputs": {}}}),
        Wire(
            "optional keys null",
            {"raw": {"answers": BODY["answers"], **dict.fromkeys(set(BODY) - {"answers"})}},
        ),
        Wire(
            "everything declared",
            {
                "answers": ANSWERS,
                "with": {
                    **{key: BODY[key] for key in set(BODY) - {"answers"}},
                    "rationales": {"rank": "Synthetic \n reason."},
                },
            },
            input={"note": {"text": "Synthetic note.", "kept": KEPT_IN}, "other": KEPT_IN},
        ),
        Wire("the other slot", {"answers": {"urgent": ["yes", 0.9]}}, slot="screen"),
        Wire(
            "a boolean as JSON has it",
            {"raw": {"answers": {"urgent": {"value": True, "confidence": 1}}}},
            slot="screen",
        ),
        Wire(
            "ties",
            {
                "answers": {
                    "route": dict.fromkeys("amz", 1),
                    "rank": dict.fromkeys(("mid", "low"), 1),
                }
            },
        ),
        Wire(
            "weights a float cannot sum",
            {"answers": {"route": {"z": 0.1, "a": 0.1, "m": 0.1}, "rank": {"high": 1}}},
        ),
        Wire("confidence at chance", {"answers": {"route": ["m", 1 / 3], "rank": ["high", 1]}}),
        Wire(
            "probabilities within the tolerance",
            {"raw": body("answers.route.probabilities", {"z": 0.2, "a": 0.7, "m": 0.109})},
        ),
        Wire(
            "a value less probable within the tolerance",
            {"raw": body("answers.route.probabilities", {"z": 0.499999, "a": 0.499995, "m": 6e-6})},
        ),
        Wire(
            "a confidence at chance within the tolerance",
            {"raw": body("answers.rank.confidence", 1 / 3 - 5e-7)},
        ),
        # The model a decision records: the service's id and version when the reply names none.
        Wire("a version and no model", {"raw": body("model", LEFT_OUT)}),
        Wire(
            "a version too long to join",
            {"raw": {**body("model", LEFT_OUT), "service_version": "r" * 128}},
        ),
        Wire("a version without a service", {"raw": PLAIN_BODY}, agent="plain"),
        # Evidence is cut at its limits: by the engine as it arrives, by the kit as it is sent.
        Wire(
            "evidence past its limits",
            {
                "raw": {
                    **body("answers.rank.rationale", LONG_REASON),
                    "tool_calls": [LONG_TOOL, {"name": LONG_TOOL}, {"tool": "look_up"}],
                }
            },
        ),
        Wire(
            "evidence past its limits, from the kit",
            {
                "answers": ANSWERS,
                "with": {
                    "rationales": {"rank": LONG_REASON},
                    "tool_calls": [LONG_TOOL, {"name": LONG_TOOL}, {"tool": "look_up"}],
                },
            },
        ),
        Wire(
            "usage by its other names",
            {"raw": body("usage", {"prompt_tokens": 5, "completion_tokens": 6, "cost": 1})},
        ),
        Wire("a key nobody knows", {"raw": body("later", {"any": ["thing"]})}),
        Wire(
            "an action nobody declared",
            {"raw": body("actions", [{"name": "other", "arguments": {"queue": "q"}}])},
        ),
        Wire(
            "characters nobody sees",
            {
                "answers": ANSWERS,
                "with": {
                    "outputs": {
                        "draft": UNSEEN_DRAFT,
                        "line": "  ",
                    }
                },
            },
        ),
        Wire(
            "the most questions", {"answers": {key: {"a": 1, "b": 1} for key in WIDE}}, agent="wide"
        ),
        Wire(
            "the most actions and text",
            {
                "answers": ANSWERS,
                "with": {
                    "actions": [["assign", _arguments(proposals.MAX_ARGUMENT_CHARS)], *many],
                    "outputs": {"draft": "x" * MAX_OUTPUT_CHARS, "line": "x" * 40},
                    "tool_calls": ["t"] * provider.MAX_TOOL_CALLS,
                },
            },
        ),
        Wire(
            "the deepest arguments",
            {
                "raw": body(
                    "actions",
                    [{"name": "nudge", "arguments": _nested(proposals.MAX_ARGUMENT_DEPTH)}],
                )
            },
        ),
        Wire("the largest reply", {"raw": _bytes(provider.MAX_RESPONSE_BYTES)}),
        Wire(
            "the largest request",
            {"answers": PLAIN},
            agent="plain",
            input=_request_of(limit, "the largest request", agents),
        ),
        # Four asks of one decision, each with a key of its own.
        Wire(
            "independent draws",
            {"answers": ANSWERS},
            scopes=({"name": "draws", "draws": draws},),
            codes=(None,) * 4,
            sent=4,
        ),
        Wire("repeated runs", {"answers": {"route": ["a", 0.8]}}, agent="repeated", sent=3),
        # The same decision again: the same key, answered from the first answer.
        Wire(
            "asked again",
            {"answers": ANSWERS},
            scopes=({"name": "again", "draws": ["answer"]},) * 2,
            codes=(None,) * 2,
            sent=2,
        ),
        Wire("turned away once", {"first": {"status": 429}, "answers": ANSWERS}, sent=2),
        Wire("overloaded once", {"first": {"status": 529}, "answers": ANSWERS}, sent=2),
    ]


def _broken() -> list[Wire]:
    """Replies that break the contract, from a service the kit does not hold to it."""
    route, rank = "answers.route", "answers.rank"
    cases: list[tuple[str, Document, str | None]] = [
        ("no answers", body("answers", LEFT_OUT), None),
        ("answers are a list", body("answers", []), None),
        ("a question unanswered", body(rank, LEFT_OUT), "answers-match-questions"),
        (
            "a question nobody asked",
            body("answers.other", {"value": "a", "confidence": 1}),
            "answers-match-questions",
        ),
        ("an answer is a string", body(rank, "mid"), None),
        ("no value", body(f"{rank}.value", LEFT_OUT), None),
        ("a label nobody declared", body(f"{rank}.value", "top"), "value-declared"),
        ("a score in place of its level", body(f"{rank}.value", 0.5), None),
        ("a boolean for a choice", body(f"{rank}.value", True), "value-declared"),
        (
            "a probability above 1",
            body(f"{route}.probabilities", {"z": 0, "a": 1.25, "m": 0}),
            None,
        ),
        (
            "a probability below 0",
            body(f"{route}.probabilities", {"z": -0.25, "a": 1, "m": 0.25}),
            None,
        ),
        ("a probability is a string", body(f"{route}.probabilities.a", "0.7"), None),
        (
            "a label without a probability",
            body(f"{route}.probabilities", {"a": 1}),
            "probabilities-every-label",
        ),
        (
            "a probability of no label",
            body(f"{route}.probabilities.q", 0),
            "probabilities-every-label",
        ),
        (
            "probabilities past the tolerance",
            body(f"{route}.probabilities.a", 0.72),
            "probabilities-sum",
        ),
        ("a value less probable", body(f"{route}.value", "z"), "value-most-probable"),
        (
            "a value less probable past the tolerance",
            body(f"{route}.probabilities", {"z": 0.49999, "a": 0.49997, "m": 4e-5}),
            "value-most-probable",
        ),
        (
            "confidence unlike its share",  # 0.009 from what it is beside, 0.017 from its share
            body(
                route,
                {
                    "value": "a",
                    "probabilities": {"z": 0.05, "a": 0.909, "m": 0.05},
                    "confidence": 0.918,
                },
            ),
            "confidence-matches",
        ),
        (
            "confidence unlike its probability",
            body(f"{route}.confidence", 0.5),
            "confidence-matches",
        ),
        ("no confidence at all", body(f"{rank}.confidence", LEFT_OUT), None),
        ("a confidence above 1", body(f"{rank}.confidence", 1.5), None),
        ("a confidence that is true", body(f"{rank}.confidence", True), None),
        ("a confidence below chance", body(f"{rank}.confidence", 0.3), "confidence-above-chance"),
        (
            "a confidence below chance past the tolerance",
            body(f"{rank}.confidence", 1 / 3 - 2e-6),
            "confidence-above-chance",
        ),
        ("a rationale that is a number", body(f"{rank}.rationale", 3), None),
        ("a model that is an address", body("model", "https://model.test"), None),
        ("a version with a space", body("service_version", "r 1"), None),
        ("a model that ends in a newline", body("model", "abc\n"), None),
        ("a version that ends in a newline", body("service_version", "r1\n"), None),
        ("too many tool calls", body("tool_calls", ["t"] * (provider.MAX_TOOL_CALLS + 1)), None),
        ("a tool call that is a number", body("tool_calls", [1]), None),
        ("a blank tool call", body("tool_calls", [" "]), None),
        ("tokens below 0", body("usage.output_tokens", -1), None),
        ("tokens as a string", body("usage.output_tokens", "3"), None),
        ("tokens with a fraction", body("usage.output_tokens", 3.5), None),
        ("tokens written 3.0", body("usage.output_tokens", 3.0), "tokens-written-as-integers"),
        (
            "tokens by another name written 3.0",
            body("usage", {"prompt_tokens": 3.0}),
            "tokens-written-as-integers",
        ),
        (
            "too many tokens",
            body("usage", {"input_tokens": provider.MAX_CALL_TOKENS, "output_tokens": 1}),
            "tokens-total",
        ),
        ("too high a cost", body("usage.cost_usd", provider.MAX_CALL_COST_USD + 1), None),
        ("a cost no float holds", body("usage.cost_usd", 10**400), None),
        ("actions are an object", body("actions", {"assign": {}}), None),
        ("too many actions", body("actions", [{"name": "nudge"}] * (MAX_ACTIONS + 1)), None),
        ("arguments are a list", body("actions", [{"name": "assign", "arguments": []}]), None),
        ("arguments are null", body("actions", [{"name": "assign", "arguments": None}]), None),
        ("an action without a name", body("actions", [{"arguments": {}}]), None),
        ("an action with another key", body("actions", [{"name": "nudge", "why": "x"}]), None),
        ("an action's name in capitals", body("actions", [{"name": "Nudge"}]), None),
        ("an action's name ends in a newline", body("actions", [{"name": "nudge\n"}]), None),
        (
            "arguments too large",
            body(
                "actions",
                [{"name": "nudge", "arguments": _arguments(proposals.MAX_ARGUMENT_CHARS + 1)}],
            ),
            "action-arguments-chars",
        ),
        (
            "arguments too deep",
            body(
                "actions",
                [{"name": "nudge", "arguments": _nested(proposals.MAX_ARGUMENT_DEPTH + 1)}],
            ),
            "action-arguments-depth",
        ),
        ("outputs are a list", body("outputs", ["x"]), None),
        ("an output nobody asked for", body("outputs.other", "x"), "outputs-declared"),
        ("an output that is a number", body("outputs.line", 3), None),
        ("an output past its length", body("outputs.line", "x" * 41), "output-max-chars"),
        ("an output past any length", body("outputs.draft", "x" * (MAX_OUTPUT_CHARS + 1)), None),
        ("too large a reply", _bytes(provider.MAX_RESPONSE_BYTES + 1), "reply-bytes"),
    ]
    return [
        Wire(name, {"raw": raw}, codes=("invalid_response",), rule=rule)
        for name, raw, rule in cases
    ]


def _refused_by_the_kit() -> list[Wire]:
    """What a handler may not give `respond`: the kit answers 502, and nothing is decided."""
    given: list[tuple[str, Document]] = [
        ("respond: an answer missing", {"answers": {"route": ["a", 0.8]}}),
        ("respond: a label nobody declared", {"answers": {**ANSWERS, "rank": ["top", 1]}}),
        ("respond: a weight that is a string", {"answers": {**ANSWERS, "route": {"a": "1"}}}),
        ("respond: a confidence below chance", {"answers": {**ANSWERS, "rank": ["mid", 0.3]}}),
        ("respond: an action not offered", {"answers": ANSWERS, "with": {"actions": [["x", {}]]}}),
        (
            "respond: arguments are a list",
            {"answers": ANSWERS, "with": {"actions": [["nudge", []]]}},
        ),
        ("respond: an output not asked for", {"answers": ANSWERS, "with": {"outputs": {"x": "y"}}}),
        ("respond: tokens below 0", {"answers": ANSWERS, "with": {"usage": {"input_tokens": -1}}}),
    ]
    return [Wire(name, reply, codes=("provider_unavailable",)) for name, reply in given]


def _failed(agents: Path) -> list[Wire]:
    """Calls that fail without an answer, each by its code."""
    over = provider.MAX_REQUEST_CHARS + 1
    other = {"name": "reused", "draws": ["answer"], "input": {"note": {"text": "Another."}}}
    return [
        Wire("the service refuses", {"status": 400}, codes=("provider_unavailable",)),
        Wire("the service forbids", {"status": 403}, codes=("credential_unavailable",)),
        Wire("the service wants paying", {"status": 402}, codes=("insufficient_credit",)),
        Wire("the service fails", {"status": 500}, codes=("provider_unavailable",)),
        Wire("the handler raises", {"raises": "synthetic"}, codes=("provider_unavailable",)),
        Wire("turned away twice", {"status": 429}, codes=("rate_limited",), sent=2),
        Wire("overloaded twice", {"status": 529}, codes=("provider_unavailable",), sent=2),
        Wire("too slow", {"sleep": 1.5, "answers": PLAIN}, agent="hasty", codes=("timeout",)),
        Wire(
            "another's token",
            {"answers": ANSWERS},
            token="not-the-token",
            codes=("credential_unavailable",),
            sent=0,
        ),
        # A key that answered one request is not answered for another (422).
        Wire(
            "a key used for another request",
            {"answers": ANSWERS},
            scopes=({"name": "reused", "draws": ["answer"]}, other),
            codes=(None, "provider_unavailable"),
            sent=2,
        ),
        Wire(
            "too large a request",
            {"answers": PLAIN},
            agent="plain",
            input=_request_of(over, "too large a request", agents),
            codes=("invalid_input",),
            sent=0,
        ),
    ]


def matrix(agents: Path) -> list[Wire]:
    """Every case, for the agents `write_agents` wrote in `agents`."""
    found = [*_valid(agents), *_broken(), *_refused_by_the_kit(), *_failed(agents)]
    assert len({wire.name for wire in found}) == len(found)
    return found


# -- replayed between two versions ---------------------------------------------------------------


@dataclass(frozen=True)
class Side:
    """One version of Mendari, by the interpreter it is installed in."""

    name: str
    python: Path


@dataclass(frozen=True)
class Service:
    """A service of one side, up on loopback."""

    url: str

    def seen(self) -> list[Document]:
        found: list[Document] = httpx.get(f"{self.url}/seen", timeout=STEP_SECONDS).json()
        return found


@contextlib.contextmanager
def served(side: Side, home: Path, *arguments: str) -> Iterator[Service]:
    """`side`'s service (the driver's `serve` or `starter`), until the block ends."""
    home.mkdir(parents=True)
    log = home / "service.log"
    with (
        log.open("w") as errors,
        subprocess.Popen(
            [str(side.python), "-I", str(DRIVER), *arguments],
            stdout=subprocess.PIPE,
            stderr=errors,
            text=True,
            cwd=home,
            env=child_environment(home, AGENT_TOKEN=TOKEN),
        ) as process,
    ):
        late = threading.Timer(STEP_SECONDS, process.kill)
        late.start()
        try:
            assert process.stdout is not None
            port = process.stdout.readline().strip()  # printed once it listens
            late.cancel()
            assert port.isdecimal(), f"{side.name}'s service did not start:\n{log.read_text()}"
            yield Service(f"http://127.0.0.1:{port}")
        finally:
            late.cancel()
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()


def asked(
    side: Side, service: Service, home: Path, plan: Sequence[Document], *broken: str
) -> dict[str, list[Document]]:
    """What `side`'s provider makes of each case of `plan`, asked of `service`."""
    home.mkdir(parents=True)
    (home / "plan.json").write_text(json.dumps(plan))
    done = subprocess.run(
        [str(side.python), "-I", str(DRIVER), "ask", str(home / "plan.json"), *broken],
        capture_output=True,
        text=True,
        cwd=home,
        env=child_environment(
            home, MENDARI_AGENT_URL=f"{service.url}/decide", MENDARI_AGENT_TOKEN=TOKEN
        ),
        timeout=STEP_SECONDS * 2,
        check=False,
    )
    assert done.returncode == 0, f"{side.name}'s provider failed:\n{done.stderr}"
    return {case["name"]: case["asks"] for case in json.loads(done.stdout)}


@dataclass(frozen=True)
class Exchanged:
    """One run of the matrix: for each case what its asks gave, and the calls its service saw."""

    gave: dict[str, list[Document]]
    seen: dict[str, list[Document]]


def exchange(
    engine: Side,
    kit: Side,
    home: Path,
    wires: Sequence[Wire],
    agents: Path,
    *,
    engine_break: str | None = None,
    kit_break: str | None = None,
) -> Exchanged:
    """`wires` asked by `engine`'s provider of `kit`'s service."""
    home.mkdir(parents=True)
    script = home / "script.json"
    script.write_text(json.dumps({wire.name: wire.reply for wire in wires}))
    kit_arguments = [kit_break] if kit_break else []
    engine_arguments = [engine_break] if engine_break else []
    with served(kit, home / "kit", "serve", str(script), *kit_arguments) as service:
        plan = [wire.asked(agents) for wire in wires]
        gave = asked(engine, service, home / "engine", plan, *engine_arguments)
        calls = service.seen()
    seen: dict[str, list[Document]] = {wire.name: [] for wire in wires}
    for call in calls:
        if not call["body"]:  # refused at its token: the kit reads nothing of it
            continue
        seen[json.loads(call["body"])["input"]["case"]].append(call)
    # Repeated runs may overlap, and arrive in any order.
    seen.get("repeated runs", []).sort(key=lambda call: str(call["key"]))
    return Exchanged(gave, seen)


# What the latest published release's `Case` holds. A later kit may read more of a request, never
# less.
CASE_FIELDS = (
    "agent_id",
    "slot",
    "service_id",
    "questions",
    "input",
    "instructions",
    "actions",
    "outputs",
)


def _handled(call: Document) -> Document:
    """What a call means to its service: its key, and the `Case` its handler was given."""
    case = call["case"]
    return {
        "key": call["key"],
        "case": None if case is None else {name: case[name] for name in CASE_FIELDS},
    }


def differences(one: Exchanged, other: Exchanged) -> dict[str, str]:
    """Each case the two runs do not agree on, and on what: what the engine made of the replies
    (`gave`), or what the service was asked (`asked`). Texts are compared in order, so a label
    that moves is a difference."""
    found = {}
    for name in one.gave.keys() | other.gave.keys():
        if json.dumps(one.gave.get(name)) != json.dumps(other.gave.get(name)):
            found[name] = "gave"
        else:
            handled = [
                json.dumps([_handled(call) for call in run.seen.get(name, [])])
                for run in (one, other)
            ]
            if handled[0] != handled[1]:
                found[name] = "asked"
    return found


STARTER = ROOT / "examples" / "http-agent"
