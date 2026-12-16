# SPDX-License-Identifier: Apache-2.0
"""The HTTP protocol between the engine and an agent's service, across releases (ADR-0040,
section 2): an engine is upgraded on its own day, and its agents' services, each with the copy
of the kit it was built with, on theirs. So the latest release's kit, installed from PyPI, answers
this tree's provider, and this tree's kit answers the release's, each in an interpreter of its own
and over loopback HTTP, on the cases of `tests/support/agent_wire.py`. `uv run pytest -m older`:
it needs the network the first time.

What must hold: a valid exchange gives the engine the same answers whichever the pair; a reply that
breaks the contract is refused by both engines, with the same code; the service is asked the same
(the same key, the same `Case`). What a later version adds and an earlier one ignores is no
difference. The last test shows the comparison fails for a side changed so that the other cannot
live with it."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator
from scripts.agent_wire_schema import request_schema

from mendari import agent_kit
from mendari.providers import upstream
from tests.conftest import DEMO_AGENT_DIR, message
from tests.support import agent_wire as wire
from tests.support.agent_wire_driver import ASK_BREAKS, SERVE_BREAKS
from tests.support.older import LATEST, install

pytestmark = pytest.mark.older

RELEASED = LATEST.version
CANDIDATE = wire.Side("this tree", Path(sys.executable))
# (engine, kit): the two releases crossed, then this tree alone.
PAIRS = [(CANDIDATE.name, RELEASED), (RELEASED, CANDIDATE.name), (CANDIDATE.name,) * 2]
Run = Callable[[str, str], wire.Exchanged]


@pytest.fixture(scope="module")
def sides() -> dict[str, wire.Side]:
    installed = install(LATEST)
    return {RELEASED: wire.Side(RELEASED, installed.python), CANDIDATE.name: CANDIDATE}


@pytest.fixture(scope="module")
def agents(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return wire.write_agents(tmp_path_factory.mktemp("wire") / "agents")


@pytest.fixture(scope="module")
def matrix(agents: Path) -> list[wire.Wire]:
    return wire.matrix(agents)


@pytest.fixture(scope="module")
def run(
    sides: dict[str, wire.Side],
    agents: Path,
    matrix: list[wire.Wire],
    tmp_path_factory: pytest.TempPathFactory,
) -> Run:
    """The whole matrix between an engine and a kit, replayed once for each pair."""
    made: dict[tuple[str, str], wire.Exchanged] = {}

    def once(engine: str, kit: str) -> wire.Exchanged:
        if (engine, kit) not in made:
            home = tmp_path_factory.mktemp("pair") / "run"
            made[engine, kit] = wire.exchange(sides[engine], sides[kit], home, matrix, agents)
        return made[engine, kit]

    return once


@pytest.mark.parametrize(("engine", "kit"), [(RELEASED, RELEASED), *PAIRS])
def test_every_case_ends_as_the_contract_says(
    run: Run, matrix: list[wire.Wire], engine: str, kit: str
) -> None:
    """A valid reply is an answer; each other case is the code named for it, whoever asks; and
    nothing more or less than the named calls reached the service."""
    found = run(engine, kit)
    ended = {
        case.name: (
            tuple(ask.get("error") for ask in found.gave[case.name]),
            len(found.seen[case.name]),
        )
        for case in matrix
    }
    assert ended == {case.name: (case.codes, case.sent) for case in matrix}


@pytest.mark.parametrize(("engine", "kit"), PAIRS)
def test_the_pair_agrees_with_the_release_alone(run: Run, engine: str, kit: str) -> None:
    """Every field a decision reads, the keys sent and the `Case` each handler was given are what
    the release's engine and the release's kit make of the same cases."""
    assert wire.differences(run(RELEASED, RELEASED), run(engine, kit)) == {}


@pytest.mark.parametrize(("engine", "kit"), PAIRS)
def test_what_crosses_is_what_was_meant(run: Run, engine: str, kit: str) -> None:
    """Agreement alone would pass two sides that are wrong together: the facts the matrix turns
    on, stated."""
    found = run(engine, kit)

    def gave(name: str, ask: int = 0) -> wire.Document:
        answer: wire.Document = found.gave[name][ask]["gave"]
        return answer

    def labels(name: str) -> dict[str, str]:
        return {item["question"]: item["label"] for item in gave(name)["answers"]}

    # The service's identity and version, each in its place, and only the fields the manifest sends.
    case = found.seen["everything declared"][0]["case"]
    assert (case["agent_id"], case["slot"], case["service_id"]) == (
        "mendari-test/wire-full",
        "reader",
        "router",
    )
    assert case["input"] == {"case": "everything declared", "note": {"text": "Synthetic note."}}
    assert found.seen["the other slot"][0]["case"]["service_id"] == "screener"
    everything = gave("everything declared")
    assert everything["extra"]["service_version"] == "r1"
    assert everything["usage"] == [12, 3, 0.25]
    assert [action["name"] for action in everything["actions"]] == ["assign", "nudge"]
    assert everything["outputs"] == wire.BODY["outputs"]
    # What is left out, empty and null are one thing.
    for name in ("actions and outputs left out", "actions and outputs empty", "optional keys null"):
        assert (gave(name)["actions"], gave(name)["outputs"]) == ([], {}), name
    plain = found.seen["nothing optional"][0]
    assert '"actions"' not in plain["body"] and '"outputs"' not in plain["body"]
    # The model recorded: the one reported, else what there is of the service's id and version.
    models = {
        "everything declared": "synthetic/model-1",
        "a version and no model": "router@r1",
        "a version too long to join": "router",
        "a version without a service": "r1",
    }
    for name, model in models.items():
        assert {item["model"] for item in gave(name)["answers"]} == {model}, name
    # The evidence kept, cut at the limits the release documents.
    tools = [f"tool:{'t' * 128}"] * 2 + ["tool:look_up"]
    for name in ("evidence past its limits", "evidence past its limits, from the kit"):
        assert gave(name)["answers"][1]["evidence"] == ["r" * 500, *tools], name
    # Choices as declared, levels by score: a tie is the first of them, an even split the rest.
    assert labels("ties") == {"route": "z", "rank": "low"}
    rank = gave("everything declared")["answers"][1]
    assert rank["probabilities"] == [["low", 0.125], ["mid", 0.75], ["high", 0.125]]
    assert rank["value"] == pytest.approx(0.75 * 0.5 + 0.125 * 2)
    assert labels("a boolean as JSON has it") == {"urgent": "yes"}
    assert gave("characters nobody sees")["outputs"] == {
        "draft": "Take 01 \N{LATIN SMALL LETTER E WITH ACUTE}"
    }


@pytest.mark.parametrize(("engine", "kit"), PAIRS)
def test_each_ask_carries_its_own_key_and_a_retry_the_same(run: Run, engine: str, kit: str) -> None:
    found = run(engine, kit)

    def keys(name: str) -> list[str]:
        return [call["key"] for call in found.seen[name]]

    def ran(name: str) -> int:
        return sum(call["case"] is not None for call in found.seen[name])

    assert keys("independent draws") == [
        upstream.derive("draws", "reader", *drawn)
        for drawn in (("answer", 0, 0), ("answer", 0, 1), ("answer", 1, 0), ("check", 0, 0))
    ]
    assert sorted(keys("repeated runs")) == sorted(
        upstream.derive("repeated runs", "reader", "answer", number, 0) for number in range(3)
    )
    for name in ("turned away once", "overloaded once"):  # the retry: one key, and it ran again
        assert (len(set(keys(name))), ran(name)) == (1, 2), name
    # The same decision asked again: one key, one run of the handler, one answer.
    assert (len(set(keys("asked again"))), ran("asked again")) == (1, 1)
    assert found.gave["asked again"][0] == found.gave["asked again"][1]
    # Another request under a key that was answered is refused, and its handler not run.
    reused = "a key used for another request"
    assert (len(set(keys(reused))), ran(reused)) == (1, 1)


@pytest.mark.parametrize("engine", [RELEASED, CANDIDATE.name])
def test_every_request_sent_is_what_the_schema_says(run: Run, engine: str) -> None:
    validator = Draft202012Validator(request_schema())
    found = run(engine, CANDIDATE.name if engine == RELEASED else RELEASED)
    calls = [call for calls in found.seen.values() for call in calls]
    assert calls
    for call in calls:
        assert list(validator.iter_errors(json.loads(call["body"]))) == []


def test_both_kits_refuse_the_same_requests(sides: dict[str, wire.Side], tmp_path: Path) -> None:
    """What no engine sends: each kit answers with the same status, and runs no handler."""
    question = {"key": "q", "type": "choice", "choices": ["a", "b"]}
    good = {"questions": [question], "input": {"case": "good"}}
    action, output = {"name": "act", "effect": "read"}, {"name": "draft", "max_chars": 9}
    asks: dict[str, tuple[object, int]] = {
        "good": (good, 200),
        "a list": ([], 400),
        "no question": ({**good, "questions": []}, 400),
        "too many questions": (
            {
                **good,
                "questions": [
                    {**question, "key": str(n)} for n in range(agent_kit.MAX_QUESTIONS + 1)
                ],
            },
            400,
        ),
        "a question twice": ({**good, "questions": [question] * 2}, 400),
        "a choice twice": ({**good, "questions": [{**question, "choices": ["a", "a"]}]}, 400),
        "one choice": ({**good, "questions": [{**question, "choices": ["a"]}]}, 400),
        "no input": ({"questions": [question]}, 400),
        "too large an input": (
            {**good, "input": {"case": "x" * agent_kit.MAX_INPUT_CHARS}},
            413,
        ),
        "too large a body": ({**good, "more": "x" * agent_kit.MAX_BODY_BYTES}, 413),
        "an action without an effect": ({**good, "actions": [{"name": "act"}]}, 400),
        "an action twice": ({**good, "actions": [action] * 2}, 400),
        "too many actions": ({**good, "actions": [action] * (agent_kit.MAX_ACTIONS + 1)}, 400),
        "an output without a length": ({**good, "outputs": [{"name": "draft"}]}, 400),
        "an output twice": ({**good, "outputs": [output] * 2}, 400),
    }
    script = tmp_path / "script.json"
    script.write_text('{"good": {"answers": {"q": ["a", 1]}}}')
    for name, side in sides.items():
        with wire.served(side, tmp_path / name, "serve", str(script)) as service:
            url = f"{service.url}/decide"
            signed = {"authorization": f"Bearer {wire.TOKEN}"}
            got = {
                what: httpx.post(url, json=ask, headers=signed).status_code
                for what, (ask, _) in asks.items()
            }
            assert got == {what: status for what, (_, status) in asks.items()}, name
            assert httpx.post(url, content=b"{", headers=signed).status_code == 400, name
            assert httpx.post(url, json=good).status_code == 401, name
            assert sum(call["case"] is not None for call in service.seen()) == 1, name


def test_a_starter_answers_both_engines_alike(sides: dict[str, wire.Side], tmp_path: Path) -> None:
    """The HTTP starter as it ships, with its own copy of the kit, answering the demo agent."""
    messages = ["Please refill my lisinopril.", "I have chest pain.", "A question about my bill."]
    plan = [
        {
            "name": text,
            "agent": str(DEMO_AGENT_DIR),
            "slot": "reader",
            "input": message(text),
            "scopes": [{"name": text, "draws": ["answer"]}],
        }
        for text in messages
    ]
    gave = {}
    for name, side in sides.items():
        home = tmp_path / name
        with wire.served(CANDIDATE, home / "kit", "starter", str(wire.STARTER)) as service:
            gave[name] = wire.asked(side, service, home / "engine", plan)
    assert gave[RELEASED] == gave[CANDIDATE.name]
    answers = [
        {item["question"]: item["label"] for item in gave[RELEASED][text][0]["gave"]["answers"]}
        for text in messages
    ]
    assert answers == [
        {"request": "refill", "urgent_symptoms": "no"},
        {"request": "other", "urgent_symptoms": "yes"},
        {"request": "other", "urgent_symptoms": "no"},
    ]


# What each breaking change must be seen to break, by a case that turns on it.
CAUGHT = {
    "a new reply field is required": "nothing optional",
    "omitted actions are refused": "actions and outputs left out",
    "omitted outputs are refused": "actions and outputs left out",
    "choices are sent in another order": "ties",
    "slot and service are swapped": "everything declared",
    "draws share a key": "independent draws",
    "a new request field is required": "nothing optional",
    "declared actions are required": "nothing optional",
    "an answer's value is renamed": "nothing optional",
}


@pytest.mark.parametrize("change", [*ASK_BREAKS, *SERVE_BREAKS])
def test_a_change_the_release_cannot_live_with_is_caught(
    run: Run,
    sides: dict[str, wire.Side],
    agents: Path,
    matrix: list[wire.Wire],
    tmp_path: Path,
    change: str,
) -> None:
    """The comparison is worth something: this tree with one breaking change, made in its own
    process, against the release's other side, no longer agrees with the release alone; without the
    change, the same few cases do."""
    few = [case for case in matrix if case.name in CAUGHT.values()]
    asking = change in ASK_BREAKS
    engine, kit = (CANDIDATE.name, RELEASED) if asking else (RELEASED, CANDIDATE.name)

    def only_few(whole: wire.Exchanged) -> wire.Exchanged:
        names = [case.name for case in few]
        return wire.Exchanged(
            {name: whole.gave[name] for name in names}, {name: whole.seen[name] for name in names}
        )

    alone = only_few(run(RELEASED, RELEASED))
    assert wire.differences(alone, only_few(run(engine, kit))) == {}
    broken = wire.exchange(
        sides[engine],
        sides[kit],
        tmp_path / "broken",
        few,
        agents,
        engine_break=change if asking else None,
        kit_break=None if asking else change,
    )
    assert CAUGHT[change] in wire.differences(alone, broken)
