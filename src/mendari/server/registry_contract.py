# SPDX-License-Identifier: Apache-2.0
"""The optional registry's administrative retry contract in the engine's OpenAPI."""

from __future__ import annotations

from typing import Any

from mendari.server.idempotency import ROUTES

Schema = dict[str, Any]
_TEXT = {"type": "string"}
_OPTIONAL = {"type": ["string", "null"]}
_ERRORS = {
    400: "Supply one valid Idempotency-Key header.",
    401: "A current signed-in session is required.",
    403: "The current person is not allowed to perform or read this operation.",
    404: "The requested object is absent or belongs to another organization.",
    409: "A business conflict is terminal. Retry only with Retry-After while a key is busy.",
    410: "The committed result cannot be verified. Reconcile it before making another request.",
    413: "The request exceeds the deployment body limit.",
    422: "Invalid request or the same key was used for a different request.",
    429: "Rate limit or issuance cap reached. Retry only with Retry-After.",
    503: "Service unavailable. Retry the same request when Retry-After is present.",
}


def _object(**fields: Any) -> Schema:
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def _fields(names: str, **extra: Any) -> Schema:
    return _object(**dict.fromkeys(names.split(), _TEXT), **extra)


def _success(kind: str) -> Schema:
    if kind == "claim_namespace":
        return _fields(
            "namespace claimed_by created_at display_name",
            status={"const": "pending"},
            decided_at={"type": "null"},
            note={"type": "null"},
            publisher_type={"const": "community"},
            listed={"const": False},
            keys={"type": "array", "maxItems": 0},
        )
    if kind == "add_publisher_key":
        return _fields("namespace key_id")
    if kind == "mint_publisher_token":
        return _fields(
            "id namespace org owner name created_at expires_at",
            revoked_at={"type": "null"},
            revoked_by={"type": "null"},
            last_used_day={"type": "null"},
        )
    if kind == "decide_namespace":
        return _fields(
            "namespace org claimed_by created_at decided_by decided_at note",
            status={"enum": ["approved", "refused"]},
        )
    if kind == "set_publisher_type":
        return _fields(
            "namespace", publisher_type={"enum": ["community", "verified", "institutional"]}
        )
    if kind == "decide_site":
        return _fields("id org name decided_at note", status={"enum": ["verified", "refused"]})
    if kind in ("register_site", "add_site_key", "revoke_site_key"):
        key = _fields(
            "key_id created_at added_by", revoked_at=_OPTIONAL, compromised={"type": "boolean"}
        )
        return _fields(
            "id name created_at created_by status",
            decided_at=_OPTIONAL,
            note=_OPTIONAL,
            closed_at=_OPTIONAL,
            keys={"type": "array", "items": key},
        )
    if kind in ("review_version", "recall_version", "delete_version"):
        return _fields(
            "id name version digest archive_sha256 published_at",
            checked={"type": "object"},
            claimed={"type": "object"},
            yank={"type": ["object", "null"]},
            deleted={"type": ["object", "null"]},
        )
    raise ValueError("a registry administration operation needs its own response projection")


def _body(kind: str) -> Schema:
    schema = _success(kind)
    fields = schema["properties"]
    mint = kind == "mint_publisher_token"
    omitted = _object(token={"const": "shown_once"}) if mint else _object()
    fields["replay"] = _object(complete={"const": not mint}, unavailable=omitted)
    if mint:
        fields["token"] = {"type": "string", "description": "Shown only in the initial response."}
        schema["oneOf"] = [{"required": ["token"]}, {"required": ["replay"]}]
    return schema


def describe(schema: Schema) -> None:
    """Only mounted, enabled /api/registry writes. Never add these to /registry/v1."""
    for (method, path), route in ROUTES.items():
        if not route.registry or path not in schema["paths"]:
            continue
        op = schema["paths"][path][method.lower()]
        parameters = op.setdefault("parameters", [])
        if not any(p.get("name", "").lower() == "idempotency-key" for p in parameters):
            parameters.append(
                {
                    "in": "header",
                    "name": "Idempotency-Key",
                    "required": False,
                    "schema": {"type": "string", "minLength": 1, "maxLength": 255},
                    "description": "Reuse one printable ASCII key per write for up to one day.",
                }
            )
        parameters.append(
            {
                "in": "header",
                "name": "X-Mendari-Principal",
                "required": False,
                "schema": {"type": "string"},
                "description": (
                    "With a key, pin this attempt to the opaque person id from /api/auth/me. "
                    "A changed session identity returns 409. This grants no permission."
                ),
            }
        )
        responses = op["responses"]
        success = responses[str(route.status)]
        success.setdefault("headers", {})["Idempotent-Replayed"] = {
            "description": "Present on a replay for this person and organization.",
            "schema": {"type": "string", "enum": ["true"]},
        }
        kind = route.result_kind.removeprefix("registry.")
        success["description"] = f"A retry returns {route.reason}."
        if route.status != 204:
            success["content"]["application/json"]["schema"] = _body(kind)
        if kind == "mint_publisher_token":
            success["description"] += (
                " Revoke a lost token by id before minting another with a fresh key."
            )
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
