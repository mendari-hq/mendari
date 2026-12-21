# SPDX-License-Identifier: Apache-2.0
"""`mendari mcp`: governed decisions as tools for other AI agents (Model Context Protocol, stdio).

An assistant or agent framework that speaks MCP starts `mendari mcp` and calls Mendari as tools.
Each `decide` call runs the named agent under its own policy, exactly as the REST API does: the
input is checked against the agent's schema, the risk level caps automation, holds and registry
approvals in the database apply, an agent from a registry is held while that registry recalls
it or has not been read for recalls (read in the background, as a running server reads it:
`server/recalls.py`), and the decision is written to the audit trail (`--db`). So a
general-purpose agent that reaches a clinical decision gets a governed outcome, never a raw
model answer.

The tools:

- `list_agents`: the agents served here, with their questions, labels and risk levels.
- `decide`: one decision by one agent: outcome, recommendation, priority, confidence, reasons,
  and each action the agent proposed with what may be done with it.
- `authorize_action`: whether one action an agent declares may be run for a decision made here
  (spec §13.8): released, held, blocked or denied. Mendari runs nothing.
- `review_queue`: the decisions waiting for a person, most urgent first (ids and outcomes only,
  never the input).
- `verify_audit`: whether the audit trail's hash chain is intact.

The transport is MCP's stdio: one JSON-RPC 2.0 message per line on stdin and stdout. Nothing else
is written to stdout; diagnostics go to stderr. No message ends the session (`serve`): each line
is read as UTF-8 on its own, each answer is written as JSON in ASCII alone, which every standard
output takes, and an error never repeats a name the caller wrote (an argument's, a tool's, a
method's): it says what is taken.
"""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Callable, Iterable, Mapping
from typing import IO, Any

from mendari import __version__
from mendari.core import actions, tenancy, workflow_runs
from mendari.core.agent import Agent
from mendari.core.audit import AuditStore
from mendari.core.decision import Decision, DecisionResult
from mendari.core.registry import discover, resolve_agent
from mendari.errors import MendariError
from mendari.server.erasures import guard_for
from mendari.server.recalls import RecallWatch

# The protocol revisions this server speaks, newest first. A client asking for one of them gets
# it; any other request is answered with the newest (the client then decides whether to go on).
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_QUEUE = 100
# What a review-queue item may show a tool caller: never the input, its record or a reviewer.
QUEUE_FIELDS = ("id", "agent_id", "agent_version", "outcome", "recommendation", "priority",
                "confidence", "created_at")  # fmt: skip

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602
INTERNAL_ERROR = -32603

INSTRUCTIONS = (
    "Mendari governs healthcare AI agents. Call list_agents to see what can decide here, then "
    "decide with an agent's id and an input matching its schema. Treat the outcome as binding: "
    "AUTO may be acted on; HUMAN_REVIEW means a person must decide (do not act on the "
    "recommendation alone); ABSTAIN means no recommendation; BLOCK means the input was refused. "
    "Before any tool call that writes to a record, contacts a patient or places an order, call "
    "authorize_action with the decision's id, and act only on released. "
    "Synthetic data only: this is a research preview and not a medical device."
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_agents",
        "title": "List governed agents",
        "description": "The agents this Mendari serves: id, version, risk level, primary question, "
        "and each question's allowed answers.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "decide",
        "title": "Governed decision",
        "description": "Run one agent on one input under its policy. Returns the outcome (AUTO, "
        "HUMAN_REVIEW, ABSTAIN or BLOCK), the recommendation, priority, confidence and the "
        "reasons, and records the decision in the audit trail. Pass optional after (ids of "
        "earlier decisions in the same workflow run, at most 16) to link into that run and cap "
        "automation whenever a decision it follows through after (those it names, those they "
        "name, and so on) waits for a person, was blocked, or used another version of the "
        "agent; a decision of the run it does not follow caps nothing.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "description": "the agent's id, e.g. ns/name"},
                "input": {"type": "object", "description": "the input, per the agent's schema"},
                "after": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": workflow_runs.MAX_AFTER,
                    "description": "ids of earlier decisions in the same workflow run (at most "
                    "16); an empty array links nothing",
                },
            },
            "required": ["agent", "input"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
    {
        "name": "authorize_action",
        "title": "Authorize an action",
        "description": "Ask whether one action an agent declares may be run for a decision made "
        "here. Returns released, held (it waits for the decision's reviewer), blocked or denied, "
        "and records the request in the audit trail. Mendari runs nothing: run the action "
        "yourself, and only when it is released.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "description": "the agent's id, e.g. ns/name"},
                "decision": {"type": "string", "description": "the decision's id, from decide"},
                "action": {"type": "string", "description": "the action, as the agent declares it"},
                "arguments": {
                    "type": "object",
                    "description": "the arguments the action would be run with",
                },
            },
            "required": ["agent", "decision", "action"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "review_queue",
        "title": "Review queue",
        "description": "Decisions waiting for a person, most urgent first: ids, outcomes and "
        "recommendations only, never the input.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "description": "only this agent's decisions"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_QUEUE, "default": 20},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "verify_audit",
        "title": "Verify the audit trail",
        "description": "Check the audit trail's hash chain end to end.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
]


class ToolError(MendariError):
    """A tool call that cannot be done as asked: returned to the caller as a tool error."""


class McpServer:
    """The protocol, independent of the transport: `handle` takes one message, gives the answer."""

    def __init__(self, store: AuditStore, recalls: RecallWatch | None = None):
        """`recalls` reads the recalls of the registries the agents decided here came from; by
        default as a running server reads them, in the background."""
        self.store = store
        self.recalls = RecallWatch(()) if recalls is None else recalls
        self._erasures = guard_for(store)  # None without a recovery journal (ADR-0042)
        self._decisions: dict[str, Decision] = {}
        self._tools: dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]] = {
            "list_agents": self._list_agents,
            "decide": self._decide,
            "authorize_action": self._authorize_action,
            "review_queue": self._review_queue,
            "verify_audit": self._verify_audit,
        }

    # -- JSON-RPC ------------------------------------------------------------------------------

    def handle(self, message: Any) -> dict[str, Any] | None:
        """The answer to one message; None for a notification (or an answer sent to us)."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, INVALID_REQUEST, "not a JSON-RPC 2.0 message")
        method, ident = message.get("method"), message.get("id")
        if not isinstance(method, str):
            return (
                None
                if "result" in message or "error" in message
                else _error(_repeated(ident), INVALID_REQUEST, "no method")
            )
        if "id" not in message:  # a notification (notifications/initialized, cancelled, ...)
            return None
        if not _is_id(ident):
            # JSON-RPC 2.0: an id is a string, a number or null, never repeated back otherwise.
            return _error(None, INVALID_REQUEST, "id must be a string or a number")
        params = message.get("params")
        params = {} if params is None else params
        if not isinstance(params, dict):
            return _error(ident, INVALID_PARAMS, "params must be an object")
        if method == "initialize":
            return _result(ident, self._initialize(params))
        if method == "ping":
            return _result(ident, {})
        if method == "tools/list":
            return _result(ident, {"tools": TOOLS})
        if method == "tools/call":
            return self._call(ident, params)
        return _error(ident, METHOD_NOT_FOUND, "unknown method")

    def _initialize(self, params: Mapping[str, Any]) -> dict[str, Any]:
        asked = params.get("protocolVersion")
        version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "mendari", "title": "Mendari", "version": __version__},
            "instructions": INSTRUCTIONS,
        }

    def _call(self, ident: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        name, arguments = params.get("name"), params.get("arguments")
        arguments = {} if arguments is None else arguments
        tool = self._tools.get(name) if isinstance(name, str) else None
        if tool is None:
            return _error(ident, INVALID_PARAMS, "unknown tool: tools/list names them")
        if not isinstance(arguments, dict):
            return _error(ident, INVALID_PARAMS, "arguments must be an object")
        try:
            if self._erasures is not None:
                self._erasures.require()
            content = tool(arguments)
        except MendariError as error:  # the caller's to correct: a tool error, not a crash
            return _result(ident, _content({"error": str(error)}, is_error=True))
        return _result(ident, _content(content))

    # -- tools ---------------------------------------------------------------------------------

    def _list_agents(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        _no_arguments(arguments)
        agents = [_describe(agent) for agent in sorted(discover().agents, key=lambda p: p.id)]
        return {"agents": agents}

    def _decide(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        _only(arguments, ("after", "agent", "input"))
        agent, payload, after = (
            arguments.get("agent"),
            arguments.get("input"),
            arguments.get("after"),
        )
        if not isinstance(agent, str) or not agent:
            raise ToolError("agent: give an agent's id (list_agents shows them)")
        if not isinstance(payload, dict):
            raise ToolError("input: give an object matching the agent's input schema")
        if "after" in arguments:
            if not isinstance(after, list) or not all(isinstance(item, str) for item in after):
                raise ToolError("after: give a list of decision ids")
            if len(after) > workflow_runs.MAX_AFTER:
                raise ToolError(
                    f"after names {len(after)} decisions, more than {workflow_runs.MAX_AFTER}"
                )
        return _shown(self._decision(agent).decide(payload, after=after or ()))

    def _authorize_action(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Whether one declared action may be run for a recorded decision, by the gate the REST
        route asks (`Decision.authorize_action`): asking again for the same action answers how
        it stands and records nothing new."""
        _only(arguments, ("action", "agent", "arguments", "decision"))
        agent, decision = arguments.get("agent"), arguments.get("decision")
        name, given = arguments.get("action"), arguments.get("arguments", {})
        if not isinstance(agent, str) or not agent:
            raise ToolError("agent: give an agent's id (list_agents shows them)")
        if not isinstance(decision, str) or not decision:
            raise ToolError("decision: give the id of a decision made here (decide returns it)")
        problem = actions.shape_problem(name, given)
        if problem is not None:
            raise ToolError(f"action: {problem}")
        return self._decision(agent).authorize_action(decision, str(name), given)

    def _review_queue(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        _only(arguments, ("agent", "limit"))
        agent, limit = arguments.get("agent"), arguments.get("limit", 20)
        if agent is not None and not isinstance(agent, str):
            raise ToolError("agent: an agent's id")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_QUEUE:
            raise ToolError(f"limit: a whole number from 1 to {MAX_QUEUE}")
        # The queue's rows alone: `pending_reviews` also opens what was kept, never shown here.
        items = self.store.query(agent_id=agent, review_status="pending", limit=limit)
        return {"pending": [{key: item.get(key) for key in QUEUE_FIELDS} for item in items]}

    def _verify_audit(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        _no_arguments(arguments)
        found = self.store.verify()
        return {"ok": bool(found["ok"]), "events": found["events"], "head": found.get("head")}

    def _decision(self, agent_id: str) -> Decision:
        if agent_id not in self._decisions:
            agent = resolve_agent(agent_id)
            store = self.store

            def held(agent: Agent) -> str | None:
                hold = store.hold_for(agent.id, agent.digest, tenancy.DEFAULT_ORG)
                return None if hold is None else f"hold {hold['id']}"

            def approved(agent: Agent) -> bool:
                found = store.registry_approval(agent.id, agent.digest, in_org=tenancy.DEFAULT_ORG)
                return found is not None

            self._decisions[agent_id] = Decision(
                agent,
                store=store,
                hold_source=held,
                origin_approval=approved,
                recall_source=self.recalls.held,
            )
        return self._decisions[agent_id]


def _describe(agent: Agent) -> dict[str, Any]:
    m = agent.manifest
    described: dict[str, Any] = {
        "id": agent.id,
        "version": agent.version,
        "name": m.name,
        "summary": m.summary,
        "risk_level": int(m.risk.level),
        "primary": m.policy.primary,
        "questions": {
            key: {"instructions": question.instructions, "labels": list(question.labels)}
            for key, question in m.questions.items()
        },
    }
    if m.actions:  # what it may ask to have done (spec §13): authorize_action takes these names
        described["actions"] = [
            {"name": name, "description": spec.description, "effect": spec.effect.value}
            for name, spec in m.actions.items()
        ]
    return described


def _shown(result: DecisionResult) -> dict[str, Any]:
    proposed = {} if result.actions is None else {"actions": [a.to_dict() for a in result.actions]}
    run = {} if result.workflow_run is None else {"workflow_run": result.workflow_run.to_dict()}
    return {
        **proposed,
        **run,
        "id": result.id,
        "agent": result.agent_id,
        "version": result.agent_version,
        "outcome": result.outcome.value,
        "recommendation": result.recommendation,
        "priority": result.priority.value,
        "confidence": result.confidence,
        "answers": {
            key: {"label": answer.label, "confidence": answer.confidence}
            for key, answer in result.answers.items()
        },
        "reasons": list(result.reasons),
        "fallback": result.fallback,
        "errors": dict(result.errors),
    }


def _only(arguments: Mapping[str, Any], allowed: tuple[str, ...]) -> None:
    """Refuse an argument the tool does not take, saying which it takes: never the name sent,
    which is the caller's text (it may be anything a JSON string holds)."""
    if not set(arguments) <= set(allowed):
        takes = _listed(allowed) if allowed else "none"
        raise ToolError(f"an argument this tool does not take: it takes {takes}")


def _listed(names: tuple[str, ...]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _no_arguments(arguments: Mapping[str, Any]) -> None:
    _only(arguments, ())


def _content(data: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    text = json.dumps(data, ensure_ascii=False, sort_keys=True)
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": data,
        "isError": is_error,
    }


def _result(ident: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def _error(ident: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


def _not_json(constant: str) -> Any:
    """`NaN`, `Infinity` and `-Infinity`, which Python's parser takes and JSON does not."""
    raise ValueError(f"{constant} is not JSON")


def _is_id(ident: Any) -> bool:
    """Whether `ident` is what JSON-RPC 2.0 takes for an id: a string, a number or null. A
    number that is not finite (`1e999` is read as one) is none: JSON has no word for it."""
    if isinstance(ident, bool):
        return False
    if isinstance(ident, float):
        return math.isfinite(ident)
    return isinstance(ident, str | int | None)


def _repeated(ident: Any) -> Any:
    """The id an answer repeats: the message's when it is one (`_is_id`), else none. Anything
    else is never written back: it may be nested as deep as the parser reads."""
    return ident if _is_id(ident) else None


def _written(answer: Mapping[str, Any]) -> str:
    """One answer as the line `serve` writes: JSON in ASCII alone, so that whatever standard
    output is, it takes it. Half a character (a lone surrogate, which a JSON string can hold
    and no UTF-8 text can) is written as its escape, as the message that held it was. An
    answer JSON has no word for (a number that is not finite, a value that is not JSON's) is
    an internal error under the message's id, its type on standard error."""
    try:
        return json.dumps(answer, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError) as error:
        print(f"mendari mcp: internal error ({type(error).__name__})", file=sys.stderr)
        failed = _error(_repeated(answer.get("id")), INTERNAL_ERROR, "internal error")
        return json.dumps(failed, ensure_ascii=True, separators=(",", ":"))


def _answer(server: McpServer, line: str | bytes) -> dict[str, Any] | None:
    """The answer to one line, whatever it holds: nothing in a line ends the session."""
    try:
        text = line.decode("utf-8") if isinstance(line, bytes) else line
        message = json.loads(text, parse_constant=_not_json)
    except (ValueError, RecursionError):
        # Not JSON (JSON between systems is UTF-8: a line that is not, is not JSON), and also
        # JSON no answer could repeat: nested past the interpreter's recursion limit, an
        # integer past its digit limit, `NaN` or `Infinity`. Each is this one message's parse
        # error, never the end of the session.
        return _error(None, PARSE_ERROR, "not JSON")
    try:
        return server.handle(message)
    except Exception as error:  # never let one message end the session
        # The type only: an exception's message may quote the input (case text).
        print(f"mendari mcp: internal error ({type(error).__name__})", file=sys.stderr)
        ident = message.get("id") if isinstance(message, dict) else None
        return _error(_repeated(ident), INTERNAL_ERROR, "internal error")


def serve(server: McpServer, reader: Iterable[str | bytes], writer: IO[str]) -> None:
    """MCP's stdio transport: one JSON message per line in, one per line out, until EOF. A
    line is text, or bytes read as UTF-8 (`mendari mcp` hands over its standard input's bytes,
    so that a line that is not UTF-8 is that message's parse error, not the end of reading)."""
    for line in reader:
        if not line.strip():
            continue
        answer = _answer(server, line)
        if answer is not None:
            writer.write(_written(answer) + "\n")
            writer.flush()
