# SPDX-License-Identifier: Apache-2.0
"""Deciding: an agent's `decide`, `fhir/decide` and `actions` routes, and CDS Hooks.

- `add_decide_routes`: run an agent on one input, as JSON or from FHIR R4 resources, and
  authorize an action for a decision already recorded.
- `add_cds_routes`: CDS Hooks discovery, a service's call and its cards' feedback.

The FHIR operation `$decide` is with the rest of `/fhir` (`server/fhir_routes.py`), and an
EHR's launch with SMART's (`server/smart_routes.py`).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field

from mendari.core import actions, tenancy
from mendari.core.agent import Agent
from mendari.core.audit import AuditStore
from mendari.core.decision import Decision, DecisionResult
from mendari.core.idempotency import KeyRow, Replay
from mendari.core.releases import Releases
from mendari.errors import (
    AgentNotFoundError,
    AuthError,
    ReviewError,
    StoreBusy,
    Unavailable,
    UnknownCard,
    WritesRefused,
)
from mendari.server import security_log
from mendari.server.action_routes import asked_with_token, decided_with_tokens
from mendari.server.asgi import on_a_thread
from mendari.server.auth import Principal
from mendari.server.cds_clients import CdsRegistry, fhir_server_allowed
from mendari.server.cds_replay import Hook
from mendari.server.errors import log_busy
from mendari.server.fhir_contract import FhirDecision, FhirDecisionReplay
from mendari.server.fhir_replay import FhirDecisions, original_work
from mendari.server.limits import DailyCap, Limiter
from mendari.server.log_routes import LogAnswers, answering_of
from mendari.server.shared import (
    NOTICE,
    AfterQuery,
    DecisionAnswer,
    JsonBody,
    ShadowQuery,
    links,
    principal_of,
    refuse_links,
    shadow_mode,
)
from mendari.standards import cds_hooks
from mendari.standards.ehr_declarations import EhrDeclarations
from mendari.standards.smart import Registration, SmartSettings, registration


class ActionRequest(BaseModel):
    """One action to authorize for a decision already recorded: the decision's id, the action's
    name as the agent's manifest declares it, and its arguments."""

    decision_id: str = Field(min_length=1, max_length=100)
    name: str = Field(
        pattern=actions.NAME_PATTERN,
        description="the action, as the agent's manifest declares it",
        examples=["assign_queue"],
    )
    arguments: dict[str, Any] = Field(
        default={},
        description="the arguments the action would be run with: checked against the action's "
        f"schema, at most {actions.MAX_ARGUMENT_CHARS:,} characters as JSON; kept as inputs "
        "are, never in the audit chain, which keeps their hash",
    )


def add_decide_routes(
    app: FastAPI,
    *,
    agent_or_404: Callable[[str], Agent],
    decision_for: Callable[[str], Decision],
    store: AuditStore | None = None,
    releases: Releases | None = None,
    log: LogAnswers,
) -> None:
    """Mount an agent's decide routes. `agent_or_404` and `decision_for` are
    `server/serving.py`'s: a served agent, and its Decision. `releases` signs a released
    action's token (ADR-0037, section 4; None: tokens are off), from where `store` chained it.
    `log` gives each answer its receipt (ADR-0039, point 5: `server/log_routes.py`)."""

    @app.post(
        "/api/agents/{namespace}/{name}/decide",
        tags=["Decisions"],
        summary="Make a decision",
        responses={200: {"model": DecisionAnswer}},
    )
    async def decide(
        request: Request,
        namespace: str,
        name: str,
        payload: JsonBody,
        after: AfterQuery = None,
        shadow: ShadowQuery = None,
    ) -> dict[str, Any]:
        """Run the agent on one input (its `input_schema`; see `GET …/examples` for synthetic ones).

        Every decision is recorded in the audit trail and ends as `AUTO`, `HUMAN_REVIEW`,
        `ABSTAIN` or `BLOCK`. **An input that fails the agent's schema is not an HTTP error:** it
        is a recorded decision with `outcome: BLOCK` and the reason in `reasons`, so check
        `outcome`, not only the status code.

        Pass `?after=<id>` (repeatable) or header `X-Mendari-After: <id>, ...` (at most 16) to
        link this decision into the workflow run of those earlier decisions (ADR-0030): any
        decision it follows through `after` (those it names, those they name, and so on) that
        waits for a person, was blocked, or was made by another version of the agent lowers
        automation to a person; a decision of the run it does not follow caps nothing. An empty,
        malformed or over-limit `after` or a full workflow run (200 decisions) is `422`; an
        unknown, other-organization or other-agent id is `404`; ids from two runs or mixing
        shadow and live is `409` — all before the organization's quota or any provider runs.
        Read the whole workflow run at `GET /api/workflow-runs/{decision_id}`.

        Pass `?shadow=true` or header `X-Mendari-Shadow: 1` to evaluate in shadow mode: automation
        is held for clinician comparison while recording what the agent would have automated.

        The answer is complete, with each answer's `evidence`; the audit record keeps it only as
        the PHI mode allows (`GET /api/audit/{id}`). `input_hash` is `hmac-sha256:<key id>:<hex>`
        where the deployment has an input hash key (always with PHI), else `sha256:<hex>`.

        A text is handed only to a person (ADR-0027). Where an agent whose manifest declares
        written outputs (spec §15) wrote one, `written` says where each stands, by name: `held`
        when the decision waits for a person, and then `outputs` carries the text as that
        person's draft (the review queue keeps it for them); `not_released` with an automated
        or a blocked decision, which returns none of what the agent wrote and keeps none.

        Where this deployment signs release tokens, each released action carries its token
        (`release`, ADR-0037), signed once the decision is recorded. A database busy then never
        holds the answer back: that action's `release` is `null`, its token not issued, and
        asking for the action again (`POST …/actions`, the same name and arguments) gives a
        fresh one, as after a replay's `not_replayed`.

        The answer's `receipt` proves it was logged (ADR-0039; docs/spec/log.md section 9): pending,
        with the answer's salt, until a signed head covers its leaf (`GET` its `url` then);
        `Prefer: wait=<1 to 5>` waits that long at most for the full one. Send your own salt as
        `Mendari-Answer-Salt` (32 random bytes, base64url, no padding; anything else is `400`):
        with it, `answer_sha256` in the receipt's payload proves this answer, bytes as received."""

        def decided_now() -> tuple[dict[str, Any], DecisionResult]:
            answering = answering_of(request, outputs=True)
            after_ids = links(request)
            is_shadow = shadow_mode(request)
            decided = decision_for(f"{namespace}/{name}").decide(
                payload, shadow=is_shadow, after=after_ids, answering=answering
            )
            drafts = decided.drafts()
            answer = decided.to_dict()
            decided_with_tokens(releases, request, store, answer, gov=decided.approval_id)
            return {**answer, **({"outputs": drafts} if drafts else {}), **NOTICE}, decided

        # The decision on a thread of the pool, as a blocking route runs; its receipt after it,
        # on the event loop, where a wait for the log holds no thread (`LogAnswers`).
        body, decided = await on_a_thread(decided_now)
        return {**body, "receipt": await log.receipt_member(request, decided)}

    @app.post(
        "/api/agents/{namespace}/{name}/fhir/decide",
        tags=["FHIR and CDS Hooks"],
        summary="Make a decision from FHIR",
        responses={200: {"model": FhirDecision | FhirDecisionReplay}},
    )
    async def decide_fhir(
        request: Request,
        namespace: str,
        name: str,
        payload: JsonBody,
        after: AfterQuery = None,
        shadow: ShadowQuery = None,
    ) -> dict[str, Any]:
        """Decide from FHIR R4 resources: a Bundle, one resource, or a CDS Hooks prefetch object.
        The agent's `fhir/mapping.yaml` maps them onto its input. Returns the decision and a FHIR
        `Task` for the work queue.

        Inputs first pass a structural R4 check in every mode: an unknown element or resource
        type, an element of the wrong JSON type, or a primitive without its format is a `400`
        OperationOutcome (issue code `structure` or `value`). A complex element R4 requires, a
        code outside an R4 required value set, and US Core 6.1.0's rules are checked under
        `fhir_validation` (`/api/health`): `warn` records them in `decision.input_issues`,
        `enforce` blocks. An error on this route is an `OperationOutcome`. For FHIR out as well,
        use `POST /fhir/$decide`.

        Pass `?after=<id>` or header `X-Mendari-After` (at most 16) to link into an existing
        workflow run (`422` malformed/empty/full, `404` unknown/other org/other agent, `409` two
        runs or shadow/live mix), and `?shadow=true` or `X-Mendari-Shadow: 1` for shadow mode;
        read the workflow run at `GET /api/workflow-runs/{decision_id}`.

        A note whose data does not decode, or that is only a link (`url`), cannot be read: the
        decision is ABSTAIN with the reason (`undecodable`, `not_fetched`). This route never reads
        a link, so a reference the record does not hold is `not_fetched` too (spec §9.4).
        `decision.data_coverage` says what the mapping looked for and found, as counts and the
        agent's own codes.

        The answer's `receipt`, `Prefer: wait` and `Mendari-Answer-Salt` are as `…/decide`'s: the
        answer's `decision` is what `answer_sha256` commits to.

        Send the same `Idempotency-Key` and input to recover the original proposal for one day.
        A replay carries the receipt without a salt. Check `replay.unavailable` before using it.
        When the original mapping or target cannot be recovered, `task` is absent."""

        def decided_now() -> tuple[DecisionResult, dict[str, Any]]:
            answering = answering_of(request, outputs=False)
            after_ids = links(request)
            is_shadow = shadow_mode(request)
            with original_work():
                return decision_for(f"{namespace}/{name}").decide_fhir(
                    payload, shadow=is_shadow, after=after_ids, answering=answering
                )

        result, task = await on_a_thread(decided_now)
        receipt = await log.receipt_member(request, result)
        return {"decision": result.to_dict(), "task": task, **NOTICE, "receipt": receipt}

    @app.post(
        "/api/agents/{namespace}/{name}/actions",
        tags=["Decisions"],
        summary="Authorize an action",
    )
    def authorize_action(
        request: Request, namespace: str, name: str, body: ActionRequest
    ) -> dict[str, Any]:
        """Ask whether one action the agent declares may be run, with these arguments, for a
        decision already recorded. Mendari authorizes and records; it runs nothing: run the
        action yourself, and only when `disposition` is `released`.

        `disposition` is `released`, `held` (it waits for the decision's reviewer: ask again
        later), `blocked` or `denied` (a reviewer refused it), with a `reason` code. **A blocked
        action is not an HTTP error**, as a `BLOCK` decision is not: check `disposition`, not
        only the status code. The gate is the one that judged the actions the agent proposed
        with its answer: an effect that reads or drafts is released with any decision that is
        not `BLOCK`; one that writes or contacts a patient only with an `AUTO` decision, or
        once the decision's reviewer confirms it; an order never without a person, nor an
        action that writes or contacts a patient with arguments that can hold free text
        (anything but a menu of listed values: a string that is not enumerated, a number that
        is neither listed nor an integer in a short range, a list, or no schema). An action
        the agent's manifest does not
        declare, or whose arguments do not match its schema, is blocked.

        **Asking again is safe.** The same action with the same arguments for the same
        decision answers how it stands now, with `repeated: true`, and records nothing new: so
        this is the check to make right before running a tool, and how a caller holding a held
        action learns that a reviewer released it. A new action is recorded in the audit trail
        (`action.proposed`) with who asked; the trail keeps the arguments' hash, never the
        arguments, which are kept as the decision's input is. One asked for while the decision
        waits for review is held, and its review releases it only by naming it
        (`release_actions`): the reviewer may have read the decision before you asked.

        A declared action says how it is checked once released (`check`): `online` (a `contact`
        or an `order`, which cannot be undone) is started with `POST /api/actions/{id}/start`
        right before it runs, and its outcome reported; `offline` runs with no call back. Where
        this deployment signs release tokens, a released action carries its token (`release`,
        `mendari.release/1`, for you only, live a minute at most): asking again makes a fresh
        one, judged against the stops as they stand then.

        A decision that is unknown, another organization's or another agent's is a `404`."""
        agent_id = f"{namespace}/{name}"
        agent_or_404(agent_id)
        problem = actions.shape_problem(body.name, body.arguments)
        if problem is not None:
            raise HTTPException(422, problem)
        found, place = decision_for(agent_id).ask_action(
            body.decision_id, body.name, body.arguments
        )
        return {**asked_with_token(releases, request, found, place, body.arguments), **NOTICE}


def add_cds_routes(
    app: FastAPI,
    store: AuditStore,
    *,
    fhir: FhirDecisions,
    secret: bytes,
    lease_s: float,
    served_here: Callable[[], dict[str, Agent]],
    decision_for: Callable[[str], Decision],
    cds: CdsRegistry | None,
    declarations: EhrDeclarations | None,
    limiter: Limiter,
    cap: DailyCap | None,
    ehrs: Mapping[str, Registration],
    smart_options: SmartSettings | None,
) -> None:
    """Mount the CDS Hooks routes. `cds` holds the registered CDS clients (None: none),
    `declarations` what each registered EHR does not offer; `limiter` and `cap` count each
    order a request decides; `ehrs` and `smart_options` say where a card may link to an EHR
    launch."""
    # A request with more orders than the decide limit's burst could never be admitted: with
    # limits on, the burst is also the most one request may decide.
    most_orders = cds_hooks.MAX_ORDERS
    if limiter.mode == "on":
        most_orders = min(most_orders, limiter.rates["decide"].burst)

    @app.get(
        "/cds-services",
        tags=["FHIR and CDS Hooks"],
        summary="CDS Hooks discovery",
    )
    def cds_discovery() -> dict[str, Any]:
        """The CDS Hooks services this deployment offers (one per agent that declares a hook).
        With sign-in on, a key or token scoped to deciding reads it, and so does a registered CDS
        client's own signed token (`MENDARI_CDS_CLIENTS`), whose `aud` is this URL."""
        return cds_hooks.discovery(served_here().values())

    @app.post(
        "/cds-services/{service_id}",
        tags=["FHIR and CDS Hooks"],
        summary="Call a CDS Hooks service",
        response_model=dict[str, Any],
    )
    def cds_invoke(service_id: str, request: JsonBody, http: Request) -> dict[str, Any] | Response:
        """A CDS Hooks request (context and prefetch) → cards with the decision and its reasons.
        An order hook decides each draft order the agent is about, at most 50 a request: each
        counts as one decision against the rate limit and the principal's daily cap. A
        registered CDS client calls with its own signed token (RS384 or ES384, `aud` this
        service's URL, a `jti` used once); the `fhirServer` it sends must be one it registered,
        else `403` before anything is fetched or decided.

        Reuse one Idempotency-Key with the same request for up to 24 hours. Sign each
        attempt afresh. Without the header a valid hookInstance UUID identifies a retry
        for this caller and service. Refreshed prefetch and fhirAuthorization are ignored
        on a completed derived retry. Changed context starts unkeyed work. A completed
        replay returns Idempotent-Replayed and the original cards in order. A partial
        200 has a warning for undecided orders. Retry with the same request to resume
        them. A card whose original Task cannot be verified has no suggestion.

        A prefetch key left out, or sent empty, is read from `fhirServer` (an allow-listed one
        only); with no `fhirServer` the request is a `412`. A null value is "no data" and is not
        read. A structure error in what was sent is a `400`. When a key cannot be read (a failed
        read, an OperationOutcome, a value that is not a resource, a resource or search page
        that is not R4), the hook still answers `200`: the decision is ABSTAIN with the key and a
        fixed reason, it is recorded with its `data_coverage` record, and its card says so. An
        agent also reads, from that `fhirServer` only and under its base, what a link the
        record does not hold points to (a note's Binary, a followed reference): at most 50 notes
        and 50 followed references a decision and 100 reads a request, inside the decision's
        deadline, each read once a request; a link it does not read abstains the same way. A
        prefetch key of a type the site declared that `fhirServer` does not offer
        (`MENDARI_EHR_DECLARATIONS`) is not read for an agent that may read its list without it:
        the decision records the declaration, and never automates."""
        refuse_links(http)
        agent = next(
            (
                p
                for p in served_here().values()
                if p.manifest.cds_hooks is not None and cds_hooks.service_id(p) == service_id
            ),
            None,
        )
        if agent is None:
            raise AgentNotFoundError(f"no CDS service {service_id!r}")
        caller = principal_of(http)
        if caller.kind == "cds":
            # A CDS client's token (LP-23b): its `fhirServer` must be one it registered, before
            # anything is charged, fetched or decided.
            registered = None if cds is None else cds.client(caller.id.removeprefix("cds:"))
            if registered is None or not fhir_server_allowed(registered, request.get("fhirServer")):
                security_log.event(
                    "auth.permission.refused",
                    outcome="refused",
                    reason="cds_fhir_server_not_registered",
                    actor=caller.id,
                    org=caller.org,
                )
                raise AuthError("the fhirServer is not one registered for this CDS client", 403)

        def charge(decisions: int) -> None:
            """The guard counted the request as one decision against the rate limit; the rest
            are counted here, all or none, before any is made (a refusal decides nothing). Then,
            once the rate limit admits them, all of them against the principal's daily cap."""
            principal = principal_of(http)
            if decisions > 1 and limiter.on:
                over = limiter.hit("decide", principal.id, cost=decisions - 1)
                if over is not None:
                    raise over
            if cap is not None and principal.kind != "open":
                capped = cap.check(principal.id, principal.org, cost=decisions)
                if capped is not None:
                    raise capped

        links = card_links(caller, request.get("fhirServer"))
        # What the request's FHIR server does not offer, as the site declared it for the
        # organization this call acts for (MENDARI_EHR_DECLARATIONS).
        org = tenancy.current() or tenancy.DEFAULT_ORG
        declared = (
            None if declarations is None else declarations.for_base(request.get("fhirServer"), org)
        )
        return Hook(
            routes=fhir,
            secret=secret,
            lease_s=lease_s,
            most=most_orders,
            charge=charge,
            stopped=stopped_part_way,
            decision_for=decision_for,
            agent=agent,
            links=links,
            declared=declared,
            http=http,
            body=request,
        ).invoke()

    def stopped_part_way(stopped: Unavailable) -> None:
        """An order hook stopped after it recorded some of its orders, which it answers with
        their cards (`cds_hooks.invoke`): the security log says what stopped it, as the answer
        to it does (a busy store, with the wait and a decision not recorded; a store that no
        longer takes this engine's writes, with its code: `fenced`, a newer release migrated
        it), and that the request was answered with part of its work done (`store.partial`)."""
        if isinstance(stopped, StoreBusy):
            log_busy(stopped)
            reason: str = stopped.wait
        elif isinstance(stopped, WritesRefused):
            reason = stopped.code
        else:
            reason = type(stopped).__name__
        security_log.event("store.partial", outcome="error", reason=reason)

    def card_links(caller: Principal, fhir_server: object) -> cds_hooks.CardLinks:
        """Where this request's cards may link (LP-23f): the audit view under
        `MENDARI_PUBLIC_URL`, read on each request as the FHIR base is, and the agent's SMART
        launch only when SMART is on and the request's `fhirServer` is registered for launches
        (`MENDARI_SMART_EHRS`) to the caller's own organization."""
        public = os.environ.get("MENDARI_PUBLIC_URL", "").strip().rstrip("/") or None
        if public is None or urlsplit(public).scheme not in ("http", "https"):
            return cds_hooks.CardLinks()
        found = (
            registration(ehrs, fhir_server)
            if smart_options is not None and isinstance(fhir_server, str)
            else None
        )
        org = caller.org if caller.org is not None else tenancy.DEFAULT_ORG
        return cds_hooks.CardLinks(public_url=public, launch=found is not None and found.org == org)

    def feedback_agent(service_id: str) -> Agent | None:
        return next(
            (
                p
                for p in served_here().values()
                if p.manifest.cds_hooks is not None and cds_hooks.service_id(p) == service_id
            ),
            None,
        )

    def feedback_replay(service_id: str, content: bytes, key: KeyRow) -> Replay | None:
        agent = feedback_agent(service_id)
        if agent is None:
            raise HTTPException(404, "no such CDS service")
        try:
            body = cds_hooks.CardFeedback.model_validate_json(content)
            return store.replay_card_feedback(
                key, agent.id, service_id, [item.chained() for item in body.feedback]
            )
        except UnknownCard as missing:
            raise HTTPException(404, str(missing)) from None
        except (ReviewError, ValueError):
            return None

    app.state.card_feedback_replay = feedback_replay

    @app.post(
        "/cds-services/{service_id}/feedback",
        tags=["FHIR and CDS Hooks"],
        summary="Feedback on a CDS Hooks service's cards",
    )
    def cds_feedback(service_id: str, body: cds_hooks.CardFeedback) -> dict[str, Any]:
        """CDS Hooks 2.0 feedback: what the clinician did with each card (1 to 50), accepted with
        the suggestion taken or overridden, with one of the reasons the card offered or none,
        and when. Each is chained on the card's decision as `card.feedback`, codes and ids only:
        `userComment` is never kept. All or nothing: a suggestion or reason the card did not
        offer is a `422`; a card that is not a decision of this service's agent in your
        organization, or, with sign-in on (and for a CDS client's token), not one you asked
        for, is one `404` for them all, and nothing is recorded. Not counted against the daily
        cap: it decides nothing. A repeated outcome at the same UTC instant
        on the same card counts once. Changed codes at that instant refuse
        the batch with 409. An optional Idempotency-Key also binds the full
        request and recovers its original recorded count."""
        agent = feedback_agent(service_id)
        if agent is None:  # an agent with no hook makes no card
            raise AgentNotFoundError(f"no CDS service {service_id!r}")
        items = [item.chained() for item in body.feedback]
        recorded = store.record_card_feedback(agent.id, service_id, items)
        return {"recorded": len(recorded)}
