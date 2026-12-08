# SPDX-License-Identifier: Apache-2.0
"""What the server's route modules share.

Who is asking, as a route sees them: `principal_of` (who the guard let through), `acting_as`
(who a review, a rating or an approval is recorded for) and `input_reader` (who may see inputs
kept encrypted); the security log's line for what they did (`log_event`) and for the kept
inputs a reader was shown (`logged_reads_for`); and whether they see the deployment's own views
(`runs_deployment_for`). The parameters routes name alike (`AgentId`, `AgentFilter`,
`JsonBody`). The notice every JSON decide answer carries (`NOTICE`) and the header a refusal
for want of its acknowledgement carries (`NOTICE_HEADER`). And facts of the deployment that
several parts read: the one agent a release bundles (`DEMO_AGENT`), where the agent registry is
mounted (`REGISTRY_PREFIX`), the routes that are mounted (`mounted_routes`), a deployment's
hold as an organization sees it (`operators_hold`). And what the answers that matter most
always hold, for the API's document (`DecisionAnswer`, `TrailRecord`, `PendingByAgent`).

It imports no route module and nothing of `server/app.py`, so each of them may import it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Annotated, Any, Protocol

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict

from mendari import notices
from mendari.core.phi import PhiPolicy
from mendari.core.spec import Outcome, Priority
from mendari.errors import WorkflowRunRefused
from mendari.server import security_log
from mendari.server.auth import OPEN, Auth, Principal

DEMO_AGENT = "mendari/portal-message-agent"  # the one agent a release bundles
JsonBody = Annotated[dict[str, Any], Body()]
# The agent a request names by `agent_id`, titled for the API description.
AgentId = Annotated[str, Query(title="Agent id")]
AgentFilter = Annotated[str | None, Query(title="Agent id")]
# Declared for the API reference only (as text, never bool): `links` and `shadow_mode` read the
# request itself so repeated query parameters and headers follow one rule (ADR-0030).
AfterQuery = Annotated[
    list[str] | None,
    Query(
        description="Id of an earlier decision in the same workflow run (repeatable, or send "
        "`X-Mendari-After`, comma-separated; at most 16). Links this decision into that run and "
        "caps automation when a decision it follows through `after` (those it names, those they "
        "name, and so on) waits for a person, was blocked, or used another version of the "
        "agent; a decision of the run it does not follow caps nothing."
    ),
]
ShadowQuery = Annotated[
    str | None,
    Query(
        description="Run in shadow mode (`1`, `true`, `yes`, `on`, `t`, `y`) or live (`0`, "
        "`false`, `no`, `off`, `f`, `n`); also accepted in `X-Mendari-Shadow`. Any other value "
        "is a 422; any yes wins."
    ),
]
REGISTRY_PREFIX = "/registry/"  # where the agent registry is mounted (LP-19d; auth.py's rule)

# Every route that decides a caller's input, and whether it takes `after` and shadow mode
# (ADR-0030): equals `limits._DECIDES` plus the CDS hook.
DECIDES: dict[tuple[str, str], bool] = {
    ("POST", "/api/agents/{namespace}/{name}/decide"): True,
    ("POST", "/api/agents/{namespace}/{name}/fhir/decide"): True,
    ("POST", "/fhir/$decide"): True,
    ("POST", "/api/smart/decide"): False,
    ("POST", "/cds-services/{service_id}"): False,
}
# Routes that run an agent or call its service, but decide no caller's input (paired with
# `DECIDES` against `MODEL_WORK` in `tests/test_capacity.py`).
NOT_CALLERS: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/agents/{namespace}/{name}/evals"),
        ("POST", "/api/store/jobs/{job_id}/advance"),
        ("POST", "/api/store/versions/{digest}/tests"),
        ("GET", "/api/store/versions/{digest}/proposed-tests"),
        ("POST", "/api/connections/{namespace}/{name}/check"),
    }
)
_SHADOW_YES = frozenset({"1", "true", "yes", "on", "t", "y"})
_SHADOW_NO = frozenset({"0", "false", "no", "off", "f", "n"})


def links(request: Request) -> list[str]:
    """Every `after` query value, then every `X-Mendari-After` header line split on commas
    (ADR-0030). Empty values are kept so `workflow_runs.named` refuses them instead of reading
    them as no link."""
    values = list(request.query_params.getlist("after"))
    for line in request.headers.getlist("x-mendari-after"):
        values.extend(line.split(","))
    return values


def shadow_mode(request: Request) -> bool:
    """Whether this request asks for shadow mode, reading every `shadow` query value and every
    `X-Mendari-Shadow` header value (header lines split on commas per RFC 9110 §5.3 so a proxy
    folding duplicate lines still works; each value stripped and lowercased). Any unrecognised or
    empty value is a 422 (`WorkflowRunRefused`), never echoed; any yes wins over a no."""
    values = list(request.query_params.getlist("shadow"))
    for line in request.headers.getlist("x-mendari-shadow"):
        values.extend(line.split(","))
    shadow = False
    for raw in values:
        value = raw.strip().lower()
        if value in _SHADOW_YES:
            shadow = True
        elif value not in _SHADOW_NO:
            raise WorkflowRunRefused(
                "shadow must be one of true, false, 1, 0, yes, no, on, off, t, f, y, n"
            )
    return shadow


def refuse_links(request: Request) -> None:
    """For a route in `DECIDES` that takes neither `after` nor shadow mode: refuse with 422
    before anything is decided when any `after`, a shadow yes, or an invalid shadow value is
    sent. A shadow no proceeds as before."""
    shadow = shadow_mode(request)
    if links(request) or shadow:
        raise WorkflowRunRefused(
            "this route does not take after or shadow mode; use "
            "/api/agents/{namespace}/{name}/decide, /api/agents/{namespace}/{name}/fhir/decide, "
            "or /fhir/$decide"
        )


# A name the client gives in open mode (reviewer, reporter, approver): it is chained for good, so
# an identifier ("sandbox-nurse", an email), never a sentence.
NAME_ID = re.compile(r"[^\s\x00-\x1f\x7f-\x9f]{1,100}")


def acting_as(request: Request, claimed: str | None, field: str = "reviewer") -> str | None:
    """Who a review, rating or approval is recorded for: with sign-in on, the signed-in person or
    API key as the chain names them (`Principal.actor`), whatever the request body says; in open
    mode, the name the client gives, which must be an identifier: no spaces, at most 100
    characters (`422` otherwise)."""
    principal = getattr(request.state, "principal", None)
    if principal is not None and principal.kind != "open":
        return str(principal.actor)
    if claimed is not None and not NAME_ID.fullmatch(claimed):
        raise HTTPException(
            422, f"{field} must be an identifier: no spaces, at most 100 characters"
        )
    return claimed


def shown_to_reader(item: Mapping[str, Any]) -> bool:
    """Whether `reveal_inputs` showed a reader an item's stored input, what its record holds
    itself, or one of its notes, which it chains as an `input.read` (`input_read`)."""
    return item.get("input_read") is True


# What every JSON decide answer carries (mendari.notices), and the header a refusal for want of
# an acknowledgement carries instead of a sign-in challenge.
NOTICE = {"notice": notices.notice()}
NOTICE_HEADER = "Mendari-Notice-Required"


def principal_of(request: Request) -> Principal:
    """Who the guard let through (`open mode` when sign-in is off)."""
    principal: Principal = getattr(request.state, "principal", None) or OPEN
    return principal


def input_reader(request: Request) -> str | None:
    """Who may see inputs kept encrypted (PHI mode `encrypt`): a signed-in person or key whose
    role may read them. Without sign-in there is no one to log the read against, so no one."""
    principal = getattr(request.state, "principal", None)
    if principal is None or principal.kind == "open" or not principal.may("read_input"):
        return None
    return str(principal.actor)


def log_event(request: Request, name: str, **fields: Any) -> None:
    """A security log line for something the request's principal did (server/security_log.py)."""
    principal = principal_of(request)
    security_log.event(name, actor=principal.id, org=principal.org, **fields)


def mounted_routes(app: FastAPI) -> list[tuple[str, str]]:
    """(method, path) of every route the app serves."""
    return [
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods or ()
    ]


def operators_hold(hold: Mapping[str, Any]) -> dict[str, Any]:
    """A hold of the deployment's (set from the command line, for every organization) as an
    organization sees it in memberships mode: what it covers and since when; the operator's
    reason and name are the operator's (ADR-0008)."""
    return {key: hold[key] for key in ("id", "org", "agent_id", "agent_digest", "set_at")}


# What the answers that matter most always hold. A route that answers one names its model
# in `responses` only: the document then says which fields are always there, and the route still
# answers the whole of what it holds, as it did (its agent's and its state's own keys beside
# these: a model here takes any other key). Every such answer of the contract test is held to
# its model (`tests/test_openapi_contract.py`).


class DecidedBy(BaseModel):
    id: str
    version: str
    digest: str


class DecisionAnswer(BaseModel):
    """What a decision's answer always holds (`DecisionResult.to_dict`). Beside these: `notice`,
    and what its agent and its state add (`actions`, `outputs`, `written`, `workflow_run`,
    `held_from`, `promotion`, `shadow`), and, on a replay of a keyed request (ADR-0037), `replay`:
    `complete`, and what it leaves out, by field, with why (`unavailable`)."""

    model_config = ConfigDict(extra="allow")

    id: str
    created_at: str
    agent: DecidedBy
    outcome: Outcome
    recommendation: str | None
    priority: Priority
    confidence: float | None
    answers: dict[str, Any]
    reasons: list[str]
    errors: dict[str, str]
    latency_ms: float
    input_hash: str
    input_issues: list[dict[str, str]]


class TrailRecord(BaseModel):
    """What a decision always holds as the audit trail answers it: one decision, an item of
    the list, an item of the review queue. Beside these: its events (one decision), its ratings
    (a list), and `outputs` and `actions` where it holds any."""

    model_config = ConfigDict(extra="allow")

    id: str
    created_at: str
    agent_id: str
    agent_version: str
    agent_digest: str | None
    outcome: Outcome
    recommendation: str | None
    priority: Priority
    confidence: float | None
    review_status: str
    final_label: str | None
    reviewer: str | None
    resolved_at: str | None
    record: dict[str, Any]


class PendingByAgent(BaseModel):
    """An agent's decisions that await a review, counted, and how many of them at each
    priority above routine."""

    agent_id: str
    pending: int
    stat: int
    asap: int
    urgent: int


class LoggedReads(Protocol):
    """What `logged_reads_for` returns, as the routes that show a reader a kept input or a
    note take it: the security log's line for the decisions whose input or notes were shown."""

    def __call__(
        self, request: Request, items: list[dict[str, Any]], id_key: str = "id"
    ) -> None: ...


def logged_reads_for(phi: PhiPolicy) -> LoggedReads:
    """`logged_reads`, for the routes that show a reader a decision's kept input or its
    notes. `phi` is the deployment's PHI policy."""

    def logged_reads(request: Request, items: list[dict[str, Any]], id_key: str = "id") -> None:
        """Under PHI mode `hash` or `encrypt`, a security log line for the decisions whose kept
        input or notes a reader was shown (their ids and how many), as the chain has an
        `input.read` for each (`AuditStore.reveal_inputs`)."""
        if phi.mode == "off" or input_reader(request) is None:
            return
        # One per decision, as the chain has one `input.read` (a feedback list has an item per
        # rating).
        shown = list(dict.fromkeys(str(item[id_key]) for item in items if shown_to_reader(item)))
        if shown:
            log_event(request, "phi.inputs.read", ids=shown, count=len(shown))

    return logged_reads


def runs_deployment_for(auth: Auth) -> Callable[[Request], bool]:
    """`runs_deployment`, for the routes that show the deployment's own views."""

    def runs_deployment(request: Request) -> bool:
        """Whether the caller sees the deployment's own views (the whole chain's verification,
        the deployment records), beyond what each route's permission asks. In open mode, and
        in claims mode without an operator organization, everyone the route lets in, as before.
        Otherwise only who operates the deployment: in memberships mode an administrator,
        signed in as a person, of the organization `MENDARI_OPERATOR_ORG` names (`operate`;
        nobody, without the setting), and in claims mode with the setting, that organization's
        callers."""
        principal = auth.acting(request)
        if principal.kind == "open":
            return True
        if auth.memberships:
            return principal.may("operate")
        return auth.operates(principal.org)

    return runs_deployment
