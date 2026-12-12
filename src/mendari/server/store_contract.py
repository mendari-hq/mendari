# SPDX-License-Identifier: Apache-2.0
"""Public response fields for keyed agent-store administration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mendari.server.idempotency import Route

Schema = dict[str, Any]
_TEXT = {"type": "string"}
_NULL = {"type": "null"}
_LIST = {"type": "array", "items": _TEXT}
_ERRORS = {
    400: "Supply a single valid Idempotency-Key and at most one organization pin.",
    401: "Sign in first.",
    403: "The current person lacks permission for this operation.",
    404: "This organization does not have the requested object.",
    409: "The session, organization or store state changed. Retry only with Retry-After.",
    410: "The committed result cannot be verified. Check the store before making another request.",
    413: "The request exceeds the body limit.",
    422: "Invalid request or this key was used for another request.",
    429: "Rate limit reached. Retry the same request after Retry-After.",
    503: "Service unavailable. Retry the same request only with Retry-After.",
}


def _object(**fields: Any) -> Schema:
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def _answer(kind: str) -> Schema:
    if kind == "store_key.added":
        return _object(key_id=_TEXT, added_by=_TEXT, added_at=_TEXT, revoked_at=_NULL)
    if kind == "store_key.revoked":
        return _object(key_id=_TEXT, revoked_at=_TEXT)
    if kind == "store_version.withdrawn":
        return _object(org=_TEXT, digest=_TEXT, state={"const": "withdrawn"}, state_at=_TEXT)
    retirement = _TEXT if kind == "store_version.retired" else _NULL
    return _object(
        id=_TEXT,
        agent_id=_TEXT,
        digest=_TEXT,
        version=_TEXT,
        authors=_LIST,
        approver=_TEXT,
        reports=_LIST,
        reference=_TEXT,
        note={"type": ["string", "null"]},
        automate={"type": "boolean"},
        created_at=_TEXT,
        retired_at=retirement,
        retired_by=retirement,
    )


def describe(operation: Schema, route: Route, permission: str) -> None:
    """These operations always require a person acting for an organization."""
    operation["security"] = [{"session": []}]
    operation["description"] += (
        f"\n\n**Needs** a signed-in person with the `{permission}` permission in this organization."
    )
    for header, field in (("X-Mendari-Org", "org"), ("X-Mendari-Principal", "id")):
        operation["parameters"].append(
            {
                "name": header,
                "in": "header",
                "required": False,
                "schema": _TEXT,
                "description": (
                    f"Pin retries to `{field}` from `/api/auth/me`. A change returns 409."
                ),
            }
        )
    responses = operation["responses"]
    success = responses[str(route.status)]
    success["description"] = f"A retry returns {route.reason}. Read the store for current state."
    schema = _answer(route.result_kind)
    schema["properties"]["replay"] = _object(complete={"const": True}, unavailable=_object())
    success["content"]["application/json"]["schema"] = schema
    for status, description in _ERRORS.items():
        error: Schema = {
            "description": description,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["detail", "request_id"],
                        "properties": {
                            "detail": {"type": ["string", "array"]},
                            "request_id": _TEXT,
                            "error": _TEXT,
                        },
                    }
                }
            },
        }
        if status in (409, 429, 503):
            error["headers"] = {
                "Retry-After": {
                    "description": "Seconds to wait when a retry is possible.",
                    "schema": {"type": "integer"},
                }
            }
        responses[str(status)] = error
