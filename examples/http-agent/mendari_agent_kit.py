# SPDX-License-Identifier: Apache-2.0
"""The agent kit: put any model, framework or service behind Mendari's agent contract.

Mendari POSTs each decision's questions and input to an agent (`providers/agent.py`,
`request_body`) and accepts only answers that pass `validate_response`. This module owns both
sides of that contract for the agent's author, so a handler only has to answer:

    from mendari.agent_kit import Case, create_app, respond

    def handler(case: Case) -> dict:
        text = case.text()
        urgent = "chest pain" in text
        return respond(case, {
            "request": ("refill", 0.95) if "refill" in text else ("other", 0.6),
            "urgent_symptoms": {"yes": 0.9, "no": 0.1} if urgent else ("no", 0.95),
        })

    app = create_app(handler, title="My agent", service_version="1.0.0")

`create_app` serves `POST /decide` (bearer token from `AGENT_TOKEN`) and `GET /health`; run it
with any ASGI server (`uvicorn module:app`). The handler gets a parsed, checked `Case` and
returns what `respond` builds; it may be a plain or an `async` function.

Mendari sends each call an `Idempotency-Key` derived from the decision, its slot and its run
(ADR-0037, section 3): the same call asked again (a retry, the record's, another instance taking
over a crashed one's decision) carries the same key. `/decide` answers a key it has answered
before from that first answer, and a key whose first call is still running once that one ends,
so the handler runs once for it in this process (`Deduplicated`: the last `KEPT_KEYS` keys, for
`KEPT_S`). A service run as several processes deduplicates across them with a store of its own.

An agent whose manifest declares actions (spec §13) gets them in `case.actions` and may propose
some with its answers: `respond(case, answers, actions=[("assign_queue", {"queue": "refill"})])`.
Proposing is asking: Mendari answers each with `released`, `held` or `blocked`, and runs none.
The code that runs a tool calls `authorize` right before, and runs it only when
`authorize(...).released`.

An agent whose manifest asks it to write (spec §15: a draft reply, a summary) gets what is asked
in `case.outputs` and returns the texts with its answers:
`respond(case, answers, outputs={"reply_draft": "Thank you for your message. ..."})`.

It depends only on the standard library and FastAPI, so a starter can carry a copy of this file
(`mendari_agent_kit.py`) and deploy on its own. It never logs a request's input.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

__all__ = [
    "Action",
    "AgentError",
    "Authorization",
    "Case",
    "Output",
    "Question",
    "authorize",
    "create_app",
    "respond",
]

# The engine's limits (providers/agent.py and providers/base.py; tests/test_agent_kit.py checks
# they agree): an answer outside them would be refused there, so it is refused here first.
MAX_QUESTIONS = 64
MAX_INPUT_CHARS = 100_000
MAX_BODY_BYTES = 1_000_000
MAX_RESPONSE_BYTES = 65_536
MAX_RATIONALE_CHARS = 500
MAX_TOOL_CALLS = 64
MAX_TOOL_NAME_CHARS = 128
MAX_CALL_TOKENS = 10_000_000
MAX_CALL_COST_USD = 1_000.0
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:/-]{0,127}$")
# Proposed actions (spec section 13.6; the engine's `core/actions.py`).
MAX_ACTIONS = 16
MAX_ARGUMENT_CHARS = 16_000
MAX_ARGUMENT_DEPTH = 8
ACTION_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}\Z")
# Written outputs (spec section 15.2; the engine's `core/spec.py`).
MAX_OUTPUTS = 8
MAX_OUTPUT_CHARS = 8_000
# The upstream keys `/decide` answers again from their first answer (ADR-0037, section 3): how
# many, and for how long, in seconds (longer than Mendari's longest lease, 287 s).
KEPT_KEYS = 1024
KEPT_S = 900.0
MAX_KEY_CHARS = 255
# How long a request's body may take to arrive, in seconds: the longest an engine waits for an
# agent's answer (`timeout_seconds`, 120 s at most). A body still arriving after that is no
# engine's call (the engine has given up on it), and a client that sends a byte at a time holds
# the service no longer.
BODY_S = 120.0
# Where `authorize` asks, and with what key: the Mendari that made the decision.
URL_ENV = "MENDARI_URL"
KEY_ENV = "MENDARI_KEY"


class AgentError(Exception):
    """A request the agent will not answer, or an answer it cannot give: `status` is the HTTP
    status `create_app` returns and `message` its error text, so neither may hold case text."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class Question:
    """One question Mendari asks: answer it with one of `choices`."""

    key: str
    type: str  # "choice", "boolean" (choices yes/no) or "score" (ordered `levels`)
    instructions: str
    choices: tuple[str, ...]
    criteria: dict[str, str]  # each choice's criterion, written for people
    levels: dict[str, Any] | None = None  # a score question's {choice: {score, criterion}}


@dataclass(frozen=True)
class Action:
    """One action the agent's manifest declares (spec §13): what the agent may propose."""

    name: str
    description: str
    effect: str  # "read", "draft", "write", "contact" or "order"
    schema: dict[str, Any] | None = None  # a JSON Schema for its arguments, when it has one


@dataclass(frozen=True)
class Output:
    """One text the agent's manifest asks it to write (spec §15): a draft reply, a summary."""

    name: str
    description: str  # what to write, in the manifest's words
    max_chars: int  # a longer text is refused


@dataclass(frozen=True)
class Case:
    """One decision's request, parsed and checked (`Case.parse`)."""

    agent_id: str | None  # the agent's id in Mendari (`agent_id`)
    slot: str | None
    service_id: str | None  # the name the manifest gives this service
    questions: tuple[Question, ...]
    input: dict[str, Any]  # only the fields the manifest's `state_fields` send
    instructions: str | None  # the manifest's `system_prompt` and `instructions`, joined
    actions: tuple[Action, ...] = ()  # what the agent may propose; none unless declared
    outputs: tuple[Output, ...] = ()  # what the agent is asked to write; none unless declared

    @classmethod
    def parse(cls, body: Any) -> Case:
        """The request body as a `Case`; `AgentError` (400, or 413 for a large input) if it is
        not one Mendari would send."""
        if not isinstance(body, dict):
            raise AgentError(400, "the request is not a JSON object")
        items = body.get("questions")
        if not isinstance(items, list) or not 0 < len(items) <= MAX_QUESTIONS:
            raise AgentError(400, f"questions: 1 to {MAX_QUESTIONS} expected")
        questions = []
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("key"), str):
                raise AgentError(400, "each question needs a key")
            choices = item.get("choices")
            if (
                not isinstance(choices, list)
                or len(choices) < 2
                or not all(isinstance(choice, str) and choice for choice in choices)
                or len(set(choices)) != len(choices)
            ):
                raise AgentError(400, f"question {item['key']!r}: at least two distinct choices")
            questions.append(_question(item, choices))
        if len({question.key for question in questions}) != len(questions):
            raise AgentError(400, "question keys repeat")
        if not isinstance(body.get("input"), dict):
            raise AgentError(400, "input: an object expected")
        if len(json.dumps(body["input"])) > MAX_INPUT_CHARS:
            raise AgentError(413, "input too large")
        said = [
            body[name].strip()
            for name in ("system_prompt", "instructions")
            if isinstance(body.get(name), str) and body[name].strip()
        ]
        return cls(
            agent_id=_text(body.get("agent_id")),
            slot=_text(body.get("slot")),
            service_id=_text(body.get("service_id")),
            questions=tuple(questions),
            input=body["input"],
            instructions="\n\n".join(said) or None,
            actions=_actions(body.get("actions")),
            outputs=_outputs(body.get("outputs")),
        )

    def action(self, name: str) -> Action:
        """The declared action called `name` (`KeyError` if the manifest declares none)."""
        for action in self.actions:
            if action.name == name:
                return action
        raise KeyError(name)

    def question(self, key: str) -> Question:
        """The question asked under `key` (`KeyError` if it was not asked)."""
        for question in self.questions:
            if question.key == key:
                return question
        raise KeyError(key)

    def text(self) -> str:
        """Every string in the input, joined by new lines and lower-cased: for keyword rules."""
        return "\n".join(_strings(self.input)).lower()


Probabilities = Mapping[str, float]
Answer = Probabilities | tuple[str, float]


def respond(
    case: Case,
    answers: Mapping[str, Answer],
    *,
    rationales: Mapping[str, str] | None = None,
    model: str | None = None,
    service_version: str | None = None,
    usage: Mapping[str, Any] | None = None,
    tool_calls: Sequence[str | Mapping[str, Any]] | None = None,
    actions: Sequence[tuple[str, Mapping[str, Any]] | Mapping[str, Any]] | None = None,
    outputs: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The response body for `case`, which Mendari's `validate_response` accepts by construction.

    `answers` has one entry per question asked, and no other, each either
    - `{choice: probability}`: weights over the choices (a choice left out weighs 0, a negative
      weight counts as 0), normalized to sum to 1; the answer is the most probable choice; or
    - `(choice, confidence)`: the confidence at least uniform chance (1 / number of choices)
      and at most 1.
    `rationales` (optional, per question) are kept as evidence, cut to 500 characters, so they
    should never repeat personal details from the case. `usage` is `{input_tokens,
    output_tokens, cost_usd?}`; `tool_calls` are names or objects with a `name`.

    `actions` are the actions the agent proposes (spec §13.6), each `(name, arguments)` or
    `{"name": ..., "arguments": ...}`, among those the case offers (`case.actions`). Proposing
    is asking: never run a proposed action that writes, contacts a patient or orders before
    Mendari releases it. The kit checks the name and the limits, not the action's schema:
    Mendari does, and blocks an action whose arguments do not match.

    `outputs` are the texts the agent wrote (spec §15.2), by name, among those the case asks for
    (`case.outputs`), each no longer than its `max_chars`. One left out, or blank, is no output.

    An answer that cannot be given raises `AgentError` (502), which `create_app` returns, so
    Mendari fails closed: the case goes to a person.
    """
    asked = {question.key for question in case.questions}
    if set(answers) - asked:
        raise AgentError(502, "the agent answered a question it was not asked")
    body: dict[str, Any] = {"answers": {}}
    for question in case.questions:
        if question.key not in answers:
            raise AgentError(502, f"the agent left {question.key!r} unanswered")
        item = _answer(question, answers[question.key])
        rationale = (rationales or {}).get(question.key)
        if isinstance(rationale, str) and rationale.strip():
            item["rationale"] = " ".join(rationale.split())[:MAX_RATIONALE_CHARS]
        body["answers"][question.key] = item
    for name, value in (("model", model), ("service_version", service_version)):
        if value is not None:
            if not isinstance(value, str) or "://" in value or not ID_PATTERN.fullmatch(value):
                raise AgentError(502, f"the agent's {name} is not a valid id")
            body[name] = value
    if usage is not None:
        body["usage"] = _usage(usage)
    if tool_calls:
        body["tool_calls"] = _tool_calls(tool_calls)
    if actions:
        body["actions"] = _proposed(case, actions)
    if outputs:
        body["outputs"] = _written(case, outputs)
    try:
        size = len(json.dumps(body, allow_nan=False).encode())
    except (TypeError, ValueError):
        raise AgentError(502, "the agent's answer is not plain JSON") from None
    if size > MAX_RESPONSE_BYTES:
        raise AgentError(502, "the agent's answer is larger than Mendari accepts")
    return body


@dataclass(frozen=True)
class Authorization:
    """Mendari's answer about one action for one decision (`authorize`)."""

    disposition: str  # "released", "held", "blocked" or "denied"
    reason: str  # a code; "unreachable" when Mendari could not be asked
    action_id: str | None = None

    @property
    def released(self) -> bool:
        """Whether the action may be run. Anything else, a failure to ask included, is no."""
        return self.disposition == "released"


def _monotonic() -> float:
    return time.monotonic()


_UNREACHABLE = Authorization("blocked", "unreachable")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follow no redirect: a redirected question is one that was not answered."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def authorize(
    agent: str,
    decision_id: str,
    name: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    url: str | None = None,
    key: str | None = None,
    timeout_s: float = 10.0,
) -> Authorization:
    """Ask Mendari whether action `name` may be run with `arguments` for decision
    `decision_id` of `agent` (its id, `namespace/name`): `POST {url}/api/agents/{agent}/actions`.
    For the code that runs a tool, called right before it runs: run it only when the answer is
    `released`. Asking again for the same action is safe: Mendari answers how it stands and
    records nothing new, so this is also how a held action is found released after its review.

    `url` is Mendari's address (default: `MENDARI_URL`) and `key` an API key that may decide
    (default: `MENDARI_KEY`), sent as a bearer token. It never raises for a failure to ask: no
    address, an address that is not https (but this machine's), a timeout, any status but 200
    or an answer without a disposition is `Authorization("blocked", "unreachable")`. It fails
    closed: an action nobody could authorize is not run."""
    base = (url if url is not None else os.environ.get(URL_ENV, "")).strip().rstrip("/")
    token = (key if key is not None else os.environ.get(KEY_ENV, "")).strip()
    try:
        parts = urllib.parse.urlsplit(base)
        host = parts.hostname
    except ValueError:
        return _UNREACHABLE
    local = host in ("localhost", "127.0.0.1", "::1")
    if not base or not host or parts.scheme not in ("https", "http"):
        return _UNREACHABLE
    if parts.scheme == "http" and not local:
        return _UNREACHABLE
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9-]*", agent):
        return _UNREACHABLE
    try:
        sent = json.dumps(
            {"decision_id": decision_id, "name": name, "arguments": dict(arguments or {})},
            allow_nan=False,
        ).encode()
    except (TypeError, ValueError):
        return _UNREACHABLE
    headers = {"content-type": "application/json", "accept": "application/json"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        f"{base}/api/agents/{agent}/actions", data=sent, headers=headers, method="POST"
    )
    try:
        # Never redirected: the key goes to the address that was set, and nowhere else.
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout_s) as answer:
            if answer.status != 200:
                return _UNREACHABLE
            # The body within `timeout_s` in all, not each read, and no more than a disposition
            # needs: a host that sends a byte at a time is unreachable once the time is past.
            deadline = _monotonic() + timeout_s
            body = bytearray()
            while part := answer.read1(MAX_RESPONSE_BYTES + 1 - len(body)):
                body += part
                if len(body) > MAX_RESPONSE_BYTES or _monotonic() > deadline:
                    return _UNREACHABLE
            found = json.loads(bytes(body))
    except (OSError, ValueError, urllib.error.URLError):  # a timeout and a refusal are OSErrors
        return _UNREACHABLE
    if not isinstance(found, dict):
        return _UNREACHABLE
    disposition, reason = found.get("disposition"), found.get("reason")
    if disposition not in ("released", "held", "blocked", "denied") or not isinstance(reason, str):
        return _UNREACHABLE
    action_id = found.get("id")
    return Authorization(disposition, reason, action_id if isinstance(action_id, str) else None)


Handler = Callable[[Case], dict[str, Any] | Awaitable[dict[str, Any]]]


class Deduplicated:
    """The answers `/decide` gave, by the call's `Idempotency-Key`: at most `size` keys, each for
    `kept_s` seconds. A key is held with a digest of its body, so another body under a key that
    was answered is refused (`422`) rather than answered with another call's answer. Only
    successes are kept: a call that failed is run again when it is asked again."""

    def __init__(self, size: int = KEPT_KEYS, kept_s: float = KEPT_S) -> None:
        self.size, self.kept_s = size, kept_s
        self._kept: OrderedDict[str, tuple[str, float, asyncio.Future[dict[str, Any]]]]
        self._kept = OrderedDict()

    def _forget_old(self, now: float) -> None:
        """The oldest keys forgotten, past their time or past `size`: never one still running."""
        for key, (_, until, future) in list(self._kept.items()):
            if until > now and len(self._kept) <= self.size:
                return
            if future.done():
                del self._kept[key]

    async def once(
        self, key: str, body: bytes, run: Callable[[], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        """The answer for `key`: its first one, awaited if it is still running, or `run()`'s.
        An `AgentError(422)` when the key came with another body."""
        digest = hashlib.sha256(body).hexdigest()
        now = _monotonic()
        self._forget_old(now)
        found = self._kept.get(key)
        if found is not None:
            if found[0] != digest:
                raise AgentError(422, "this idempotency key was used for another request")
            try:
                return await asyncio.shield(found[2])
            except Exception:  # the first failed: this one runs, under the same key
                if self._kept.get(key) is found:
                    self._kept.pop(key)
                return await self.once(key, body, run)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._kept[key] = (digest, now + self.kept_s, future)
        try:
            result = await run()
        except BaseException as error:
            if self._kept.get(key, (None, None, None))[2] is future:
                self._kept.pop(key)
            future.set_exception(error if isinstance(error, Exception) else AgentError(502, ""))
            future.exception()  # read here: nobody else may wait for it
            raise
        future.set_result(result)
        return result


def create_app(
    handler: Handler,
    *,
    title: str = "Mendari agent",
    service_version: str | None = None,
) -> FastAPI:
    """An HTTP service for `handler`: `POST /decide` and `GET /health`.

    `/decide` needs `Authorization: Bearer <AGENT_TOKEN>` (Mendari sends its
    `MENDARI_AGENT_TOKEN`); with `AGENT_TOKEN` unset every request is refused (401) unless
    `AGENT_ALLOW_OPEN=1`, for local development only. The body becomes a `Case`, the handler's
    return value (`respond(...)`) the response. An `AgentError` returns its status and message;
    any other exception returns 502 naming only the exception's type, never its message, which
    may hold case text or a credential.
    """
    app = FastAPI(title=title, docs_url=None, redoc_url=None, openapi_url=None)
    # An `async def` handler runs on the event loop; a plain one in a worker thread, so a
    # blocking model call never stalls the server.
    is_async = inspect.iscoroutinefunction(handler) or inspect.iscoroutinefunction(
        type(handler).__call__
    )

    answered = Deduplicated()

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "service_version": service_version}

    async def run(case: Case) -> dict[str, Any]:
        if is_async:
            result: Any = await handler(case)  # type: ignore[misc]
        else:
            result = await run_in_threadpool(handler, case)
            if inspect.isawaitable(result):
                result = await result
        if not isinstance(result, dict):
            raise AgentError(502, "the agent returned no answer")
        return result

    @app.post("/decide")
    async def decide(request: Request) -> JSONResponse:
        if not _authorized(request.headers.get("authorization")):
            return _error(401, "unauthorized")
        try:
            raw = await _bounded_body(request)
        except TimeoutError:
            return _error(408, f"the request did not arrive within {BODY_S:g} s")
        if raw is None:
            return _error(413, "the request is too large")
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):  # nested past the parser's depth too
            return _error(400, "the request is not JSON")
        try:
            case = Case.parse(body)
            key = request.headers.get("idempotency-key", "").strip()
            if key and len(key) <= MAX_KEY_CHARS and key.isascii() and key.isprintable():
                return JSONResponse(await answered.once(key, raw, lambda: run(case)))
            return JSONResponse(await run(case))
        except AgentError as error:
            return _error(error.status, error.message)
        except Exception as error:  # its message may hold case text or a credential
            return _error(502, f"the agent could not answer ({type(error).__name__})")

    return app


# -- helpers --------------------------------------------------------------------------------------


def _authorized(header: str | None, environ: Mapping[str, str] = os.environ) -> bool:
    token = environ.get("AGENT_TOKEN", "").strip()
    if not token:
        return environ.get("AGENT_ALLOW_OPEN", "") == "1"
    scheme, _, given = (header or "").partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(
        given.strip().encode(), token.encode()
    )


async def _bounded_body(request: Request) -> bytes | None:
    """The request's body, or None once it is larger than `MAX_BODY_BYTES`: read as it arrives
    and never held past the limit (a declared length over it is refused before any is read).
    A `TimeoutError` once it has taken longer than `BODY_S` to arrive, each part waited for no
    longer than what is left, so a client that sends a byte at a time, or stops, holds nothing."""
    declared = request.headers.get("content-length", "")
    if declared.isdecimal() and int(declared) > MAX_BODY_BYTES:
        return None
    deadline = _monotonic() + BODY_S
    parts = aiter(request.stream())
    body = bytearray()
    while True:
        left = deadline - _monotonic()
        if left <= 0:
            raise TimeoutError
        try:
            async with asyncio.timeout(left):  # in this task: no task of its own for each part
                chunk = await anext(parts)
        except StopAsyncIteration:
            return bytes(body)
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            return None


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _question(item: dict[str, Any], choices: list[str]) -> Question:
    criteria = item.get("criteria")
    levels = item.get("levels")
    return Question(
        key=item["key"],
        type=_text(item.get("type")) or "choice",
        instructions=_text(item.get("instructions")) or "",
        choices=tuple(choices),
        criteria=(
            {label: text for label, text in criteria.items() if isinstance(text, str)}
            if isinstance(criteria, dict)
            else {}
        ),
        levels=levels if isinstance(levels, dict) else None,
    )


def _actions(items: Any) -> tuple[Action, ...]:
    """The request's declared actions; none when the key is absent (the manifest declares
    none). One that is not as Mendari sends it is `AgentError` (400)."""
    if items is None:
        return ()
    if not isinstance(items, list) or len(items) > MAX_ACTIONS:
        raise AgentError(400, f"actions: at most {MAX_ACTIONS} expected")
    found = []
    for item in items:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not ACTION_NAME.match(item["name"])
            or not isinstance(item.get("effect"), str)
        ):
            raise AgentError(400, "each action needs a name and an effect")
        schema = item.get("schema")
        found.append(
            Action(
                name=item["name"],
                description=_text(item.get("description")) or "",
                effect=item["effect"],
                schema=schema if isinstance(schema, dict) else None,
            )
        )
    if len({action.name for action in found}) != len(found):
        raise AgentError(400, "action names repeat")
    return tuple(found)


def _outputs(items: Any) -> tuple[Output, ...]:
    """The texts the request asks for; none when the key is absent. One that is not as Mendari
    sends it is `AgentError` (400)."""
    if items is None:
        return ()
    if not isinstance(items, list) or len(items) > MAX_OUTPUTS:
        raise AgentError(400, f"outputs: at most {MAX_OUTPUTS} expected")
    found = []
    for item in items:
        limit = item.get("max_chars") if isinstance(item, dict) else None
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not ACTION_NAME.match(item["name"])
            or isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= MAX_OUTPUT_CHARS
        ):
            raise AgentError(400, "each output needs a name and a max_chars")
        found.append(Output(item["name"], _text(item.get("description")) or "", limit))
    if len({output.name for output in found}) != len(found):
        raise AgentError(400, "output names repeat")
    return tuple(found)


def _written(case: Case, outputs: Mapping[str, str]) -> dict[str, str]:
    """The written texts as the response carries them (`AgentError` 502 otherwise, which never
    repeats a text)."""
    if not isinstance(outputs, Mapping):
        raise AgentError(502, "outputs: {name: text} expected")
    asked = {output.name: output for output in case.outputs}
    written = {}
    for name, text in outputs.items():
        if not isinstance(name, str) or name not in asked:
            raise AgentError(502, "the agent wrote an output the case does not ask for")
        if not isinstance(text, str):
            raise AgentError(502, f"the output {name!r} is not text")
        if len(text) > asked[name].max_chars:
            raise AgentError(502, f"the output {name!r} is longer than its max_chars")
        written[name] = text
    return written


def _proposed(
    case: Case, actions: Sequence[tuple[str, Mapping[str, Any]] | Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """The proposed actions as the response carries them, each within the contract's limits
    (`AgentError` 502 otherwise, which never names an argument's value)."""
    if isinstance(actions, str | Mapping) or len(actions) > MAX_ACTIONS:
        raise AgentError(502, f"actions: at most {MAX_ACTIONS}, each (name, arguments)")
    offered = {action.name for action in case.actions}
    shown = []
    for action in actions:
        if isinstance(action, Mapping):
            if not {"name"} <= set(action) <= {"name", "arguments"}:
                raise AgentError(502, "an action is {name, arguments}")
            name, arguments = action["name"], action.get("arguments", {})
        elif isinstance(action, tuple | list) and len(action) == 2:
            name, arguments = action
        else:
            raise AgentError(502, "each action is (name, arguments) or {name, arguments}")
        if not isinstance(name, str) or name not in offered:
            raise AgentError(502, "the agent proposed an action the case does not offer")
        if not isinstance(arguments, Mapping):
            raise AgentError(502, f"the arguments of {name!r} are not an object")
        if _depth(arguments) > MAX_ARGUMENT_DEPTH:
            raise AgentError(502, f"the arguments of {name!r} nest too deep")
        try:
            size = len(
                json.dumps(arguments, sort_keys=True, separators=(",", ":"), allow_nan=False)
            )
        except (TypeError, ValueError):
            raise AgentError(502, f"the arguments of {name!r} are not plain JSON") from None
        if size > MAX_ARGUMENT_CHARS:
            raise AgentError(502, f"the arguments of {name!r} are larger than Mendari accepts")
        shown.append({"name": name, "arguments": dict(arguments)})
    return shown


def _depth(value: Any) -> int:
    """How deep objects and lists nest in `value` (without recursion), stopping once it is past
    the limit; an object with a key that is not text counts as past it."""
    deepest = 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, Mapping):
            if not all(isinstance(key, str) for key in item):
                return MAX_ARGUMENT_DEPTH + 1
            children: Any = item.values()
        elif isinstance(item, list | tuple):
            children = item
        else:
            continue
        deepest = max(deepest, depth)
        if deepest > MAX_ARGUMENT_DEPTH:
            return deepest
        stack.extend((child, depth + 1) for child in children)
    return deepest


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


def _number(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _answer(question: Question, given: Any) -> dict[str, Any]:
    key = question.key
    if isinstance(given, Mapping):
        if set(given) - set(question.choices):
            raise AgentError(502, f"the answer to {key!r} weighs a label that is not a choice")
        weights = {}
        for choice in question.choices:
            weight = _number(given.get(choice, 0.0))
            if weight is None:
                raise AgentError(502, f"the answer to {key!r} has a malformed probability")
            weights[choice] = max(0.0, weight)
        total = sum(weights.values())
        if total <= 0 or not math.isfinite(total):
            raise AgentError(502, f"the answer to {key!r} has no probability mass")
        probabilities = {choice: round(w / total, 6) for choice, w in weights.items()}
        value = max(question.choices, key=lambda choice: probabilities[choice])
        return {"value": value, "probabilities": probabilities}
    if isinstance(given, tuple | list) and len(given) == 2:
        label, confidence = given[0], _number(given[1])
        if not isinstance(label, str) or label not in question.choices:
            raise AgentError(502, f"the answer to {key!r} is not one of its choices")
        if confidence is None or not 1.0 / len(question.choices) <= confidence <= 1.0:
            raise AgentError(
                502, f"the answer to {key!r} needs a confidence from uniform chance to 1"
            )
        return {"value": label, "confidence": confidence}
    raise AgentError(
        502, f"the answer to {key!r} is neither probabilities nor (choice, confidence)"
    )


def _usage(usage: Mapping[str, Any]) -> dict[str, Any]:
    tokens = [usage.get("input_tokens", 0), usage.get("output_tokens", 0)]
    if (
        not all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in tokens)
        or sum(tokens) > MAX_CALL_TOKENS
    ):
        raise AgentError(502, "the agent's usage is malformed")
    shown: dict[str, Any] = {"input_tokens": tokens[0], "output_tokens": tokens[1]}
    if usage.get("cost_usd") is not None:
        cost = _number(usage["cost_usd"])
        if cost is None or not 0 <= cost <= MAX_CALL_COST_USD:
            raise AgentError(502, "the agent's cost is malformed")
        shown["cost_usd"] = cost
    return shown


def _tool_calls(calls: Sequence[str | Mapping[str, Any]]) -> list[Any]:
    if isinstance(calls, str) or len(calls) > MAX_TOOL_CALLS:
        raise AgentError(502, f"tool_calls: at most {MAX_TOOL_CALLS}")
    shown: list[Any] = []
    for call in calls:
        if isinstance(call, str) and call.strip():
            shown.append(call.strip()[:MAX_TOOL_NAME_CHARS])
        elif isinstance(call, Mapping):
            shown.append(dict(call))
        else:
            raise AgentError(502, "each tool call is a name or an object")
    return shown
