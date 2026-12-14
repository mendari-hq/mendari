# SPDX-License-Identifier: Apache-2.0
"""Public request and response fields for keyed agent store writes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from mendari.evals import _job_steps

if TYPE_CHECKING:
    from mendari.server.idempotency import Route

Schema = dict[str, Any]
_TEXT = {"type": "string"}
_NULL = {"type": "null"}
_LIST = {"type": "array", "items": _TEXT}
_COUNT = {"type": "integer", "minimum": 0}
_ERRORS = {
    400: "Supply a single valid Idempotency-Key and at most one organization pin.",
    401: "Sign in first.",
    403: "The current person lacks permission for this operation.",
    404: "This organization does not have the requested object.",
    409: "The session, organization or store state changed. Retry only with Retry-After.",
    410: "The committed result cannot be verified. Check the store before making another request.",
    413: "The request exceeds the body limit.",
    422: "Invalid request or this key was used for another request.",
    429: "Rate limit or daily quota reached. Retry only with Retry-After.",
    503: "Service unavailable. Retry the same request only with Retry-After.",
}


def _object(**fields: Any) -> Schema:
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def _test_results() -> Schema:
    """Exactly one of a fresh run, the author's receipt, or a reader's receipt."""
    counts = {"passed": _COUNT, "failed": _COUNT}
    result = {"digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}, **counts}
    verdict = {"passed": {"type": "boolean"}, "failures": _LIST}
    own = _object(name=_TEXT, **verdict)
    proposed = _object(
        case=_TEXT,
        state={"const": "accepted"},
        expect=_object(recommendation={"type": ["string", "null"]}),
        **verdict,
    )
    reviewed = _object(**counts, cases={"type": "array", "items": proposed})
    fresh = _object(
        **result,
        cases={"type": "array", "items": own},
        proposed={"oneOf": [_NULL, reviewed]},
    )
    missing = {"const": "not_kept"}
    receipts = []
    for reader in (False, True):
        unavailable = {"cases": missing}
        if reader:
            unavailable["proposed.cases"] = missing
        receipts.append(
            _object(
                **result,
                proposed=_object(**counts) if reader else _NULL,
                replay=_object(complete={"const": False}, unavailable=_object(**unavailable)),
            )
        )
    return {"oneOf": [fresh, *receipts]}


def _draft(source: str) -> Schema:
    """Both responses describe creation, even after withdrawal or promotion."""
    copied = _object(id=_TEXT, version=_TEXT, digest=_TEXT)
    file = _object(path=_TEXT, sha256=_TEXT, size=_COUNT)
    problem = _object(kind=_TEXT, file=_TEXT, place=_TEXT, text=_TEXT)
    origin = {}
    if source == "hub":
        origin["pulled"] = _object(
            format={"const": "mendari.origin/1"},
            registry=_TEXT,
            namespace=_TEXT,
            publisher_type={"type": ["string", "null"]},
            key_id=_TEXT,
            archive_sha256=_TEXT,
            digest=_TEXT,
            pulled_at=_TEXT,
            yank=_NULL,
            accepted={"enum": [True, None]},
        )
    return _object(
        digest=_TEXT,
        agent_id=_TEXT,
        version=_TEXT,
        state={"const": "draft"},
        valid={"type": "boolean"},
        source={"const": source},
        parent_digest=_TEXT if source == "edit" else _NULL,
        copied_from=copied if source == "copy" else _NULL,
        created_by=_TEXT,
        created_at=_TEXT,
        state_at=_TEXT,
        files={"type": "array", "items": file},
        validation={"type": "array", "items": problem},
        checks=_object(
            phi=_object(files=_COUNT, findings=_COUNT),
            datasets={"type": "array", "items": {"type": "object"}},
        ),
        **origin,
    )


def _answer(kind: str) -> Schema:
    if kind in ("store_dataset.created", "store_dataset.improvement"):
        build = kind == "store_dataset.improvement"
        schema = _object(
            id=_TEXT,
            name=_TEXT,
            state={"const": "ready"},
            created_at=_TEXT,
            kind={"const": "improvement" if build else "upload"},
            agent_id=_TEXT,
            digest=_TEXT,
            sha256=_TEXT,
            cases=_COUNT,
            sealed={"type": "boolean"},
            report={"type": "object"},
            created_by=_TEXT,
        )
        if build:
            schema["properties"]["skipped"] = _COUNT
            schema["required"].append("skipped")
        return schema
    if kind in ("store_job.created", _job_steps.KIND):
        job = _object(
            id=_TEXT,
            digest=_TEXT,
            dataset={"oneOf": [_object(id=_TEXT), _object(name=_TEXT)]},
            dataset_sha256=_TEXT,
            config=_object(variants={"type": "object", "additionalProperties": _TEXT}),
            state={"const": "queued"},
            done={"const": 0},
            total=_COUNT,
            report_id=_NULL,
            error=_NULL,
            created_by=_TEXT,
            created_at=_TEXT,
            finished_at=_NULL,
        )
        fields = job["properties"]
        fields["agent"] = _TEXT
        if kind == _job_steps.KIND:
            nullable = {"type": ["string", "null"]}
            # Jobs created by older versions can have extra dataset metadata.
            fields.update(
                dataset={
                    "type": "object",
                    "properties": {"name": _TEXT, "id": _TEXT},
                    "oneOf": [{"required": ["name"]}, {"required": ["id"]}],
                },
                state={"enum": ["queued", "running", "failed", "done"]},
                done=_COUNT,
                report_id=nullable,
                error=nullable,
                finished_at=nullable,
                held={"const": True},
                held_s=_COUNT,
                short_s=_COUNT,
                lost=_COUNT,
                retry_after=_COUNT,
                detail=_TEXT,
            )
        return job
    if kind == "store_dataset.proposal":
        return _object(
            dataset=_TEXT,
            case=_TEXT,
            digest=_TEXT,
            state={"type": "string", "enum": ["accepted", "dismissed"]},
        )
    if kind == "store_upload.begun":
        return _object(upload=_TEXT, size=_COUNT, sha256=_TEXT, created_at=_TEXT)
    if kind == "store_upload.part":
        return _object(upload=_TEXT, part=_COUNT, received=_COUNT)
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
    if route.result_kind in ("store_dataset.proposal", "store_dataset.improvement"):
        operation["description"] += " Reading the result also requires `read_input`."
    if route.result_kind == _job_steps.KIND:
        operation["parameters"].append(
            {
                "name": _job_steps.PAUSE_HEADER,
                "in": "header",
                "required": False,
                "schema": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "description": (
                    "Pin a keyed payment confirmation to the pause shown to the caller. "
                    "A later pause requires a new confirmation."
                ),
            }
        )
        operation["description"] += (
            " Reviewed inputs require `read_input` on each attempt. A keyed advance returns "
            "the same progress, wait or refusal even after the job moves on. Choose a fresh "
            "key for the next step. Never confirm repayment automatically."
        )
    if route.result_kind == "store_job.created":
        operation["description"] += (
            " Improvement jobs require read_input on replay too. A retry returns the original "
            "queued answer. Read the job by id to see current progress."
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
    if route.store_source == "upload" or route.result_kind == "store_upload.part":
        binary = {"schema": {"type": "string", "format": "binary"}}
        operation["requestBody"] = {
            "description": "Resend the exact bytes of the archive or part with the original key.",
            "required": True,
            "content": {"application/octet-stream": binary, "application/gzip": binary},
        }
    tests = route.result_kind == "store_version.tests/1"
    if tests:
        schema = _test_results()
    else:
        source = "upload" if route.store_source == "complete" else route.store_source
        schema = _draft(source) if source else _answer(route.result_kind)
        schema["properties"]["replay"] = _object(complete={"const": True}, unavailable=_object())
    success["content"]["application/json"]["schema"] = schema
    errors = dict(_ERRORS)
    if tests:
        errors[409] = (
            "The run is in progress, its reservation changed or its original inputs are "
            "unavailable. Retry only with Retry-After. Review usage if paid_again is true."
        )
    if route.store_source == "hub":
        errors[404] = "The registry does not list this agent or version, or it was deleted."
        errors[409] = (
            "The session, organization, selection or store changed, the version was recalled, "
            "or a new publisher key requires confirmation. Retry only with Retry-After."
        )
        errors[502] = "The registry could not be reached or did not return a usable response."
    for status, description in errors.items():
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
        if tests and status in (403, 404, 409, 429, 503):
            error["content"]["application/json"]["schema"]["properties"]["paid_again"] = {
                "const": True,
                "description": "A new attempt can incur charges again. No automatic retry.",
            }
        if status == 422 and (
            route.store_source is not None or route.result_kind == "store_dataset.created"
        ):
            error["content"]["application/json"]["schema"]["properties"]["phi"] = {
                "type": "object",
                "description": "Detector report with kinds, file names and locations only.",
            }
        if status == 409 and route.store_source == "hub":
            error["content"]["application/json"]["schema"]["properties"]["key_changed"] = _object(
                namespace=_TEXT, key_id=_TEXT, pinned=_LIST
            )
        if status in (409, 429, 503):
            error["headers"] = {
                "Retry-After": {
                    "description": "Seconds to wait when a retry is possible.",
                    "schema": {"type": "integer"},
                }
            }
        if status in (429, 503) and route.result_kind == _job_steps.KIND:
            error["headers"].update(success["headers"])
            error["headers"]["Mendari-Job-Step"] = {
                "schema": {"const": "settled"},
                "description": (
                    "This refusal completed one step. Retry-After, if present, is the wait "
                    "before a new step. A paid pause requires explicit confirmation."
                ),
            }
            error["content"]["application/json"]["schema"]["properties"].update(
                paid_again={"const": True},
                pause={"type": "string", "pattern": "^[0-9a-f]{64}$"},
                retry_after=_COUNT,
                replay=schema["properties"]["replay"],
            )
        responses[str(status)] = error
