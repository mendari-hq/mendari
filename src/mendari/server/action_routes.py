# SPDX-License-Identifier: Apache-2.0
"""An action's release, start and receipt (ADR-0037, sections 4 and 5).

- **Release tokens.** An answer that releases a declared action carries `release`, a
  `mendari.release/1` token addressed to the caller (`with_tokens`), where the deployment has a
  release key (`MENDARI_RELEASE_KEY`); every declared action says how it is checked once
  released (`check`: `online` or `offline`, `policy.check_of`). The keys a runner checks
  tokens with are published at `GET /.well-known/mendari-release-keys`.
- **`POST /api/actions/{action_id}/start`**: an action whose check is `online` (one whose
  effect cannot be undone: sent to someone, or placed) is started with Mendari before it runs,
  once, its stops read under the chain's lock: `action.started`. With tokens on it takes the
  token, which must be for the caller; with tokens off, the action's decision's id.
- **`POST /api/actions/{action_id}/receipt`**: what the start did (`done`, `failed`, `unknown`),
  from its runner, or `unknown` from an administrator for a runner that never reported:
  `action.effected`. No free text, and no external reference: an order number can name a
  patient.

An offline action takes neither: it runs within its token's lifetime with no call back, and the
runner's own system deduplicates it by the action's id. Mendari authorizes and records; it runs
no action.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from mendari import release_format
from mendari.core import actions, clock, idempotency, tenancy
from mendari.core.audit import AuditStore
from mendari.core.db import read_back
from mendari.core.decision import Decision, release_gov
from mendari.core.releases import KEY_SET_MAX_AGE_S, Released, Releases
from mendari.errors import AgentNotFoundError, AuthError, TokenRefused, Unavailable
from mendari.release_format import ReleaseRefused
from mendari.server.shared import principal_of

KEY_SET_PATH = "/.well-known/mendari-release-keys"


class StartRequest(BaseModel):
    """What a start sends: the action's release token where tokens are on, else the id of the
    decision the action is of."""

    token: str | None = Field(
        default=None,
        min_length=1,
        max_length=release_format.MAX_TOKEN_BYTES,
        description="the action's release token, as its answer carried it (`release`): "
        "required where this deployment signs tokens",
    )
    decision_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="the action's decision: required where tokens are off; with a token, it "
        "must be the token's",
    )


class ReceiptRequest(BaseModel):
    """What a receipt sends: the start, its decision, and the outcome. Nothing else: no free
    text, no external reference."""

    decision_id: str = Field(min_length=1, max_length=100)
    start_id: str = Field(min_length=1, max_length=100)
    outcome: Literal["done", "failed", "unknown"] = Field(
        description="`done` or `failed`, from the start's runner; `unknown` from it, or from an "
        "administrator of the action's organization for a start whose runner never reported"
    )


def with_tokens(
    releases: Releases | None,
    request: Request,
    *,
    decision_id: str,
    items: Sequence[dict[str, Any]],
    arguments: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    released_at: Callable[[str], Released | None],
) -> None:
    """Give each released, declared action of an answer (`items`) its release token, in place,
    addressed to the caller: `arguments` gives an item's arguments, `released_at` where it was
    released (None: no token). Nothing when tokens are off."""
    if releases is None:
        return
    principal = principal_of(request)
    org = tenancy.current() or tenancy.DEFAULT_ORG
    for item in items:
        if item.get("disposition") != "released" or "check" not in item:
            continue
        place = released_at(str(item["id"]))
        if place is None:
            continue
        item["release"] = releases.token(
            place,
            audience=principal.id,
            org=org,
            action_id=str(item["id"]),
            decision_id=decision_id,
            name=str(item["name"]),
            effect=str(item["effect"]),
            arguments=arguments(item),
        )


def decided_with_tokens(
    releases: Releases | None,
    request: Request,
    store: AuditStore | None,
    answer: dict[str, Any],
    *,
    gov: str | None,
) -> None:
    """A decision's answer (`/decide`), its released actions given their tokens, in place: each
    from its proposal's place on the chain, read once the record committed (one read, only
    where tokens are on and an action was released, tried again while the store is busy as a
    read that answers kept work is, `read_back`), and the risk approval it was decided under
    (`gov`) where automation released it (`release_gov`, as `/actions` names it).

    The decision is recorded by then, so a read that still fails never holds its answer back
    (ADR-0039, point 5): each released action is answered with `release: null`, its token not
    issued, and the caller asks for it again (`/actions`), as after a replay's `not_replayed`."""
    listed = answer.get("actions")
    if releases is None or store is None or not isinstance(listed, list):
        return
    tokened = [item for item in listed if item.get("disposition") == "released" and "check" in item]
    if not tokened:
        return
    try:
        points = read_back(lambda: store.release_points(str(answer["id"])))
    except Unavailable:
        for item in tokened:
            item["release"] = None  # not issued: ask for the action again for a fresh one
        return
    reasons = {str(item.get("id")): item.get("reason") for item in listed}

    def released_at(action_id: str) -> Released | None:
        found = points.get(action_id)
        if found is None:
            return None
        return Released(gov=release_gov(reasons.get(action_id), gov), **found)

    with_tokens(
        releases,
        request,
        decision_id=str(answer["id"]),
        items=listed,
        arguments=lambda item: item.get("arguments") or {},
        released_at=released_at,
    )


def asked_with_token(
    releases: Releases | None,
    request: Request,
    found: dict[str, Any],
    place: Mapping[str, Any] | None,
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
    """An action's answer (`/actions`, `Decision.ask_action`'s, `check` set) with its release
    token where it is released (`place`, kept apart from the answer) and tokens are on."""
    if place is not None:
        released = Released(**place)
        with_tokens(
            releases,
            request,
            decision_id=str(found["decision_id"]),
            items=[found],
            arguments=lambda _item: arguments,
            released_at=lambda _id: released,
        )
    return found


def add_action_routes(
    app: FastAPI,
    store: AuditStore,
    *,
    decision_for: Callable[[str], Decision],
    releases: Releases | None,
) -> None:
    """Mount the start, the receipt and the key set. `decision_for` is `server/serving.py`'s;
    `releases` the deployment's release key (None: tokens are off)."""

    @app.get(KEY_SET_PATH, tags=["Decisions"], summary="The keys that sign release tokens")
    def release_keys() -> JSONResponse:
        """The keys this deployment signs release tokens with (`mendari.release-keys/1`): its
        current key, its next key once announced, and its previous keys for 30 days, each with
        the introduction, signed by the key before, that brought it in. A runner pins a key on
        first use and follows introductions only. Cacheable for 60 s. `404` where tokens are
        off."""
        if releases is None:
            raise HTTPException(404, "release tokens are off on this deployment")
        return JSONResponse(
            releases.published(clock.utc_now().date()),
            headers={"Cache-Control": f"public, max-age={KEY_SET_MAX_AGE_S}"},
        )

    @app.post(
        "/api/actions/{action_id}/start",
        tags=["Decisions"],
        summary="Start an online action",
    )
    def start_action(action_id: str, body: StartRequest, request: Request) -> dict[str, Any]:
        """Start an action whose `check` is `online` (an effect that cannot be undone: a
        `contact`, an `order`), right before running it, and only once. Its stops are read now,
        under the chain's lock: an action automation released is not started while a hold, a
        revoked registry approval or a risk approval no longer in force covers it (`409`,
        `not_automated`), nor while another version of the agent serves than the one that
        decided (`agent_changed`); a person's release stands. An action checked `offline` takes
        no start (`409`, `offline`), nor one not released (`not_released`); a second start is
        `409` `started`, naming the first (`start_id`), whatever the stops say now.

        Where this deployment signs release tokens, send the action's token (`token`): it must
        be for you (else `403`), for this action and live (else `422`, with the verifier's
        `reason`). Where tokens are off, send the action's decision (`decision_id`). Then run
        the action, and report what it did (`POST …/receipt`)."""
        principal = principal_of(request)
        decision_id = body.decision_id
        if releases is not None:
            claims = _checked(releases, body.token, principal.id)
            org = tenancy.current() or tenancy.DEFAULT_ORG
            if (
                claims["sub"] != action_id
                or claims["org"] != org
                or (decision_id is not None and decision_id != claims["dec"])
            ):
                raise TokenRefused("the release token is for another action", "other_action")
            decision_id = str(claims["dec"])
        if decision_id is None:
            raise HTTPException(422, "a start names its action's decision (decision_id)")
        made = store.decision_agent(decision_id)
        if made is None:
            raise AgentNotFoundError("no such action")
        agent_id, digest = made
        return decision_for(agent_id).start_action(
            decision_id,
            action_id,
            digest=digest,
            runner=principal.id,
            start_id=_drawn("start"),
        )

    @app.post(
        "/api/actions/{action_id}/receipt",
        tags=["Decisions"],
        summary="Report what a started action did",
    )
    def receipt(action_id: str, body: ReceiptRequest, request: Request) -> dict[str, Any]:
        """Report what a started action did: `done`, `failed` or `unknown`. The start's runner
        reports it; an administrator of the action's organization may record `unknown` for a
        start whose runner never reported. The same receipt again is answered as the first
        (`repeated: true`); after a runner's `done` or `failed`, another outcome is `409`
        (`receipt_given`); after an `unknown`, the runner's `done` or `failed` is still taken.
        A start unknown here is `404`; a caller who may not report it, `403`."""
        principal = principal_of(request)
        return store.record_receipt(
            body.decision_id,
            action_id,
            start_id=body.start_id,
            outcome=body.outcome,
            reporter=principal.id,
            administrator=principal.may("admin"),
            receipt_id=_drawn("receipt"),
        )


def _checked(releases: Releases, token: str | None, audience: str) -> dict[str, Any]:
    """A start's token, checked: this deployment's, for `audience`, live now."""
    if token is None:
        raise TokenRefused("a start takes the action's release token (`token`)", "missing")
    try:
        return releases.checked(token, audience=audience, now=clock.epoch_s())
    except ReleaseRefused as refused:
        if refused.code == "audience":
            raise AuthError("this release token is for another principal", 403) from None
        raise TokenRefused(f"the release token is refused ({refused.code})", refused.code) from None


def _drawn(result_kind: str) -> str:
    """A start's or a receipt's id, drawn once for the request: its key's, where it has ids."""
    claim = idempotency.claimed(result_kind)
    return claim.ids[0] if claim is not None and claim.ids else actions.new_id()
