# SPDX-License-Identifier: Apache-2.0
"""One side of the agent protocol, run by filename in the interpreter of the Mendari under test
(`python -I agent_wire_driver.py ...`, `tests/support/agent_wire.py`): that interpreter's
`mendari` is the release it has installed, or the current tree's, and this file imports nothing
else but the standard library and what `mendari` itself depends on.

- `serve SCRIPT [BREAK]`: the agent kit's own service (`agent_kit.create_app`) on a free loopback
  port, which it prints. Its handler looks the case up in SCRIPT (a JSON file, case -> reply) by
  the input's `case`. `GET /seen` gives each call it received, in order: its idempotency key, its
  body, and the `Case` its handler was given (null when the handler did not run for it).
- `starter FOLDER`: the same for a starter (`examples/<name>`), with its own handler and the copy
  of the kit it carries.
- `ask PLAN [BREAK]`: the `agent` provider, asking the service the environment names
  (`MENDARI_AGENT_URL`) each question set PLAN lists. One JSON list on standard output: for each
  case, what every ask gave, its answers or the `ProviderError`'s code.

`BREAK` names one of `BREAKS`: a change to this side that the other side's release cannot live
with, made here and nowhere else, so that the comparison is seen to fail for it."""

from __future__ import annotations

import contextvars
import dataclasses
import json
import os
import socket
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

ENTRY: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("entry", default=None)

# -- a breaking change, made on purpose ----------------------------------------------------------


def _reply_must_have(name: str) -> None:
    """The provider refuses a reply without the top-level key `name`."""
    from mendari.errors import ProviderError
    from mendari.providers import agent

    validate = agent.validate_response

    def strict(raw: Any, *args: Any, **kwargs: Any) -> Any:
        if not isinstance(raw, dict) or name not in raw:
            raise ProviderError("invalid_response", f"{name} is required")
        return validate(raw, *args, **kwargs)

    agent.validate_response = strict


def _request_becomes(change: Callable[[dict[str, Any]], None]) -> None:
    """The provider sends a body `change` has changed."""
    from mendari.providers import agent

    build = agent.request_body

    def changed(*args: Any, **kwargs: Any) -> dict[str, Any]:
        body = build(*args, **kwargs)
        change(body)
        return body

    agent.request_body = changed


def _sorted_choices(body: dict[str, Any]) -> None:
    for question in body["questions"]:
        question["choices"] = sorted(question["choices"])


def _swapped_identity(body: dict[str, Any]) -> None:
    body["slot"], body["service_id"] = body["service_id"], body["slot"]


def _one_draw() -> None:
    """Every ask of a scope sends the key of its first."""
    from mendari.providers import agent, upstream

    def first(slot: str) -> str:
        scope = upstream._SCOPE.get()
        return upstream.derive(scope.name if scope else "none", slot, "answer", 0, 0)

    agent.upstream_key = first


def _request_must_have(name: str) -> None:
    """The kit refuses a request without the top-level key `name`."""
    from mendari import agent_kit

    parse = agent_kit.Case.parse

    def strict(body: Any) -> Any:
        if not isinstance(body, dict) or name not in body:
            raise agent_kit.AgentError(400, f"{name} is required")
        return parse(body)

    agent_kit.Case.parse = strict  # type: ignore[method-assign]


def _renamed_value() -> None:
    """The kit answers under `choice`, no longer under `value`."""
    from mendari import agent_kit

    respond = agent_kit.respond

    def renamed(*args: Any, **kwargs: Any) -> dict[str, Any]:
        body = respond(*args, **kwargs)
        for answer in body["answers"].values():
            answer["choice"] = answer.pop("value")
        return body

    agent_kit.respond = renamed


ASK_BREAKS: dict[str, Callable[[], None]] = {
    "a new reply field is required": lambda: _reply_must_have("attestation"),
    "omitted actions are refused": lambda: _reply_must_have("actions"),
    "omitted outputs are refused": lambda: _reply_must_have("outputs"),
    "choices are sent in another order": lambda: _request_becomes(_sorted_choices),
    "slot and service are swapped": lambda: _request_becomes(_swapped_identity),
    "draws share a key": _one_draw,
}
SERVE_BREAKS: dict[str, Callable[[], None]] = {
    "a new request field is required": lambda: _request_must_have("tenant"),
    "declared actions are required": lambda: _request_must_have("actions"),
    "an answer's value is renamed": _renamed_value,
}

# -- the service ---------------------------------------------------------------------------------


class Scripted:
    """The handler: answers a case as the script says, with the kit's own `respond` or, to be a
    service the kit does not hold to the contract, with a body as it is."""

    def __init__(self, script: Mapping[str, Any]) -> None:
        self.script = script
        self.asked: Counter[str] = Counter()

    def __call__(self, case: Any) -> dict[str, Any]:
        from mendari import agent_kit

        entry = ENTRY.get()
        assert entry is not None
        entry["case"] = dataclasses.asdict(case)
        name = case.input["case"]
        self.asked[name] += 1
        reply = self.script[name]
        if "first" in reply and self.asked[name] == 1:
            reply = reply["first"]
        time.sleep(reply.get("sleep", 0))
        if "status" in reply:
            raise agent_kit.AgentError(reply["status"], "scripted")
        if "raises" in reply:
            raise RuntimeError(reply["raises"])
        if "raw" in reply:
            body: dict[str, Any] = reply["raw"]
            return body
        return agent_kit.respond(case, reply["answers"], **reply.get("with", {}))


class Seen:
    """The service, with each call to `/decide` noted as it arrives."""

    def __init__(self, app: Any) -> None:
        self.app, self.calls = app, list[dict[str, Any]]()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"] not in ("/seen", "/decide"):
            await self.app(scope, receive, send)
            return
        if scope["path"] == "/seen":
            from starlette.responses import JSONResponse

            shown = [{**call, "body": call["body"].decode()} for call in self.calls]
            await JSONResponse(shown)(scope, receive, send)
            return
        headers = dict(scope["headers"])
        entry: dict[str, Any] = {
            "key": headers.get(b"idempotency-key", b"").decode(),
            "body": bytearray(),
            "case": None,
        }
        self.calls.append(entry)

        async def noted() -> Any:
            message = await receive()
            entry["body"] += message.get("body", b"")
            return message

        token = ENTRY.set(entry)
        try:
            await self.app(scope, noted, send)
        finally:
            ENTRY.reset(token)


def _serve(app: Any) -> None:
    import uvicorn

    listening = socket.create_server(("127.0.0.1", 0))
    print(listening.getsockname()[1], flush=True)
    config = uvicorn.Config(Seen(app), log_level="warning", access_log=False)
    uvicorn.Server(config).run(sockets=[listening])


def serve(script: str) -> None:
    from mendari import agent_kit

    handler = Scripted(json.loads(Path(script).read_text()))
    _serve(agent_kit.create_app(handler, service_version="r1"))


def starter(folder: str) -> None:
    sys.path.insert(0, folder)
    import agent  # the starter's own
    import mendari_agent_kit  # the copy it carries

    def noted(case: Any) -> Any:
        entry = ENTRY.get()
        assert entry is not None
        entry["case"] = dataclasses.asdict(case)
        return agent.handler(case)

    _serve(mendari_agent_kit.create_app(noted, service_version=agent.SERVICE_VERSION))


# -- the engine's side ---------------------------------------------------------------------------


def _shown(output: Any) -> dict[str, Any]:
    """What a decision reads of a provider's output. Distributions as pairs: their order too."""
    return {
        "answers": [
            {
                "question": key,
                "label": answer.label,
                "confidence": answer.confidence,
                "probabilities": list(answer.probabilities.items()),
                "value": answer.value,
                "evidence": list(answer.evidence),
                "model": answer.provider.model,
            }
            for key, answer in output.answers.items()
        ],
        "usage": [output.input_tokens, output.output_tokens, output.cost_usd],
        "extra": output.extra,
        "failures": output.failures,
        "canned": output.canned,
        "caps": [cap.kind for cap in output.signals.caps],
        "actions": [
            {
                "name": item.name,
                "arguments": item.arguments,
                "slot": item.slot,
                "refused": item.refused,
                "disputed": item.disputed,
            }
            for item in output.actions
        ],
        "outputs": output.outputs,
    }


def ask(plan: str) -> None:
    from mendari import load_agent
    from mendari.errors import ProviderError
    from mendari.providers import build_provider, upstream

    providers: dict[tuple[str, str], Any] = {}
    token = os.environ["MENDARI_AGENT_TOKEN"]
    results = []
    for case in json.loads(Path(plan).read_text()):
        at = (case["agent"], case["slot"])
        if at not in providers:
            providers[at] = build_provider(load_agent(Path(case["agent"])), case["slot"])
        provider = providers[at]

        def once(inputs: Any, provider: Any = provider) -> dict[str, Any]:
            try:
                return {"gave": _shown(provider.answer(inputs))}
            except ProviderError as error:
                return {"error": error.code}

        os.environ["MENDARI_AGENT_TOKEN"] = case.get("token", token)
        asks = []
        for scope in case["scopes"]:  # each one decision: the same name, the same keys again
            with upstream.scoped(scope["name"]):
                for draw in scope["draws"]:
                    inputs = {**case["input"], **scope.get("input", {})}
                    if draw == "answer":
                        asks.append(once(inputs))
                    elif draw == "check":
                        with upstream.checking():
                            asks.append(once(inputs))
                    else:
                        with upstream.running(int(draw)):
                            asks.append(once(inputs))
        results.append({"name": case["name"], "asks": asks})
    print(json.dumps(results, allow_nan=False))


def main(argv: list[str]) -> None:
    command, target, *broken = argv
    for name in broken:
        {**ASK_BREAKS, **SERVE_BREAKS}[name]()
    {"serve": serve, "starter": starter, "ask": ask}[command](target)


if __name__ == "__main__":
    main(sys.argv[1:])
