# SPDX-License-Identifier: Apache-2.0
"""Authorization and answer projections shared by registry administration and its retries."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException, Request

from mendari.core.db import Session
from mendari.core.idempotency import KeyRow, Replay
from mendari.errors import HubError
from mendari.hub import admin_history as history
from mendari.hub import archive
from mendari.hub.registry import RegistryStore, ReviewRequest
from mendari.server.auth import Auth, Principal, org_of

_QUEUE_FIELDS = (
    "id",
    "name",
    "version",
    "digest",
    "archive_sha256",
    "published_at",
    "checked",
    "claimed",
    "yank",
    "deleted",
)
# What a claim's holder sees of it: never the organization (their own) or a column added later.
_CLAIM_FIELDS = ("namespace", "status", "claimed_by", "created_at", "decided_at", "note")


def _request_object(content: bytes) -> dict[str, Any] | None:
    """Only a matching, previously accepted JSON object can rebuild an answer."""
    try:
        body = json.loads(content)
    except (ValueError, RecursionError):
        return None
    return body if isinstance(body, dict) else None


def _site_shown(site: dict[str, Any]) -> dict[str, Any]:
    """A site as its organization's administrators see it: never its organization (their own)
    nor a key's PEM (the dashboard shows ids)."""
    return {
        **{k: site[k] for k in ("id", "name", "status", "created_at", "created_by", "decided_at")},
        "note": site.get("note"),
        "closed_at": site.get("closed_at"),
        "keys": [
            {k: key[k] for k in ("key_id", "created_at", "added_by", "revoked_at", "compromised")}
            for key in site["keys"]
        ],
    }


def version_shown(version: dict[str, Any], *, card: bool = False) -> dict[str, Any]:
    """A version as a reviewer is shown it: what the registry checked apart from what its
    publisher claims (ADR-0012) and, read on its own (`card`), the card the registry
    rendered (never an uploaded one: `_version_row`)."""
    fields = (*_QUEUE_FIELDS, "card_markdown") if card else _QUEUE_FIELDS
    return {field: version.get(field) for field in fields}


def initial_claim(made: dict[str, Any], display: str) -> dict[str, Any]:
    return {
        **{field: made[field] for field in _CLAIM_FIELDS},
        "display_name": " ".join(display.split()) or made["namespace"],
        "publisher_type": "community",
        "listed": False,
        "keys": [],
    }


def site_decision(decided: dict[str, Any]) -> dict[str, Any]:
    return {k: decided[k] for k in ("id", "org", "name", "status", "decided_at", "note")}


@dataclass(frozen=True)
class RegistryReplies:
    auth: Auth
    registry: RegistryStore

    def person(self, request: Request) -> tuple[Principal, str]:
        """Who the guard let through, and the organization they act for. The guard lets only a
        signed-in person with `keys` reach these routes; anyone else is refused here too,
        never served."""
        principal = self.auth.acting(request)
        if principal.kind != "user" or not principal.may("keys"):
            raise HTTPException(403, "only a person who signed in may do this")
        return principal, org_of(principal)

    def held(self, org: str, namespace: str) -> dict[str, Any]:
        """`org`'s claim on `namespace`, one that was not refused. A namespace that does not
        exist, has no claim or is another organization's: one answer. Neither names the
        namespace, which a token's request sends in its body (ADR-0031, section 3)."""
        found = self.registry.claims(org=org, namespace=namespace)
        if not found:
            raise HTTPException(404, "this organization has no such namespace")
        if found[0]["status"] == "refused":
            raise HTTPException(409, "this organization's claim on the namespace was refused")
        return found[0]

    def reviewer(self, request: Request) -> Principal:
        principal = self.auth.acting(request)
        if (
            principal.kind != "user"
            or self.auth.review_org is None
            or principal.org != self.auth.review_org
            or "registry_reviewer" not in principal.roles
            or not principal.may("registry_review")
        ):
            raise HTTPException(403, "only a reviewer of this registry may do this")
        return principal

    def not_theirs(self, principal: Principal, namespace: str) -> None:
        """A reviewer never acts on a namespace whose claim they filed themselves: not its
        decision, and not what the registry then shows as checked (its publisher type, a
        version's review) or does to its versions. Another reviewer does."""
        found = self.registry.claims(namespace=namespace)
        if found and found[0]["claimed_by"] == principal.id:
            raise HTTPException(403, "another reviewer acts on a namespace you claimed")

    def other_site(self, principal: Principal, site_id: str) -> None:
        with self.registry._db.session(exclusive=False) as db:
            site = db.one("SELECT org, created_by FROM hub_sites WHERE id = ?", (site_id,))
        if site is None:
            raise HTTPException(404, "no such site")
        if site["created_by"] == principal.id:
            raise HTTPException(403, "another reviewer decides a site you registered")
        if site["org"] == principal.org:
            raise HTTPException(403, "a reviewer does not decide their own organization's site")

    def __call__(
        self, request: Request, params: dict[str, Any], content: bytes, row: KeyRow
    ) -> Replay | None:
        """The middleware already matched the fingerprint, route, status, kind and scope.
        Check the same live authority as the endpoint before following a result reference."""
        if row.route.startswith("POST /api/registry/review/"):
            principal = self.reviewer(request)
            if "namespace" in params:
                self.not_theirs(principal, params["namespace"])
            if "site_id" in params:
                self.other_site(principal, params["site_id"])
        else:
            principal, _ = self.person(request)
        if row.org != principal.org or row.principal != principal.id:
            return None
        try:
            op = row.result_kind.removeprefix("registry.")
            body = _request_object(content) if content and row.status != 204 else {}
            if body is None:
                return None
            if op in ("mint_publisher_token", "add_publisher_key"):
                self.held(
                    row.org,
                    body["namespace"] if op == "mint_publisher_token" else params["namespace"],
                )
            with self.registry._db.snapshot() as db:
                return _answer(db, op, row, params, body)
        except (history.Missing, KeyError, TypeError, ValueError, HubError):
            return None


def _answer(
    db: Session, op: str, row: KeyRow, params: dict[str, Any], body: dict[str, Any]
) -> Replay | None:
    ids, actor, org = row.ids, row.principal, row.org
    if op == "claim_namespace":
        at = history.event(db, ids, actor, "namespace.claimed")
        claim = history.claim(db, at, org, body["name"])
        return Replay(initial_claim(claim, body.get("display_name", "")))
    if op == "add_publisher_key":
        namespace = params["namespace"]
        key_id = archive.key_id(archive.load_public_key(body["public_pem"].encode()))
        if ids != (key_id,) or not db.one(
            "SELECT k.key_id FROM hub_keys k JOIN hub_claims c ON c.namespace = k.namespace "
            "WHERE k.namespace = ? AND k.key_id = ? AND c.org = ?",
            (namespace, key_id, org),
        ):
            return None
        return Replay({"namespace": namespace, "key_id": key_id})
    if op == "mint_publisher_token":
        at = history.event(db, ids, actor, "token.issued")
        token = history.issued(db, at, org, body["namespace"])
        # One owner may issue several tokens in the same namespace. The name
        # and expiry must belong to this request even if a reference was damaged.
        history.require(token["name"] == " ".join(body["name"].split()))
        if "days" in body:
            from mendari.server.registry_routes import PublisherTokenRequest

            days = PublisherTokenRequest.model_validate(body).days
            created = datetime.fromisoformat(token["created_at"])
            expires = datetime.fromisoformat(token["expires_at"])
            history.require(expires - created == timedelta(days=days))
        return Replay(token, {"token": "shown_once"})
    if op == "revoke_publisher_token":
        if ids != (params["token_id"],) or not db.one(
            "SELECT id FROM hub_publisher_tokens WHERE id = ? AND org = ? "
            "AND revoked_at IS NOT NULL",
            (ids[0], org),
        ):
            return None
        return Replay({})
    if op == "decide_namespace":
        at = history.event(
            db,
            ids,
            actor,
            "namespace.approved" if body["decision"] == "approve" else "namespace.refused",
        )
        return Replay(history.claim(db, at, org, params["namespace"]))
    if op == "set_publisher_type":
        if ids != (params["namespace"],) or not db.one(
            "SELECT name FROM hub_namespaces WHERE name = ?", ids
        ):
            return None
        return Replay({"namespace": ids[0], "publisher_type": body["publisher_type"]})
    if op in ("register_site", "decide_site", "add_site_key", "revoke_site_key"):
        kind = {
            "register_site": "site.registered",
            "decide_site": "site.verified" if body.get("decision") == "approve" else "site.refused",
            "add_site_key": "site.key_added",
            "revoke_site_key": "site.key_revoked",
        }[op]
        at = history.event(db, ids, actor, kind)
        if op == "revoke_site_key" and at.payload.get("key_id") != params["key_id"]:
            return None
        if op == "add_site_key" and at.payload.get("key_id") != archive.key_id(
            archive.load_public_key(body["public_pem"].encode())
        ):
            return None
        site_id = at.payload["site"] if op == "register_site" else params["site_id"]
        site = history.site(db, at, site_id, org, reviewer=op == "decide_site")
        if op == "register_site":
            history.require(site["name"] == " ".join(body["name"].split()))
        return Replay(site_decision(site) if op == "decide_site" else _site_shown(site))
    if op in ("review_version", "recall_version", "delete_version"):
        kind = {
            "review_version": "agent.reviewed",
            "recall_version": "agent.recalled",
            "delete_version": "agent.deleted",
        }[op]
        at = history.event(db, ids, actor, kind)
        if op == "review_version":
            review = ReviewRequest.model_validate(body)
            history.require(
                at.payload["risk_level"] == review.risk_level and at.payload["note"] == review.note
            )
        found = history.version(db, at, params["namespace"], params["name"], params["version"])
        return Replay(version_shown(found))
    return None
