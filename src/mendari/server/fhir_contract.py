# SPDX-License-Identifier: Apache-2.0
"""OpenAPI for the FHIR decision routes, including the two distinct replay envelopes."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from mendari.core.idempotency import Why
from mendari.server.shared import DecisionAnswer

MEDIA = "application/fhir+json"


class FhirParameters(BaseModel):
    """Supply agent and data (a Bundle), plus optional version and focus parameters."""

    model_config = ConfigDict(extra="allow")
    resourceType: Literal["Parameters"]
    parameter: list[dict[str, Any]] = Field(min_length=2, max_length=4)


class FhirTask(BaseModel):
    model_config = ConfigDict(extra="allow")

    resourceType: Literal["Task"]
    identifier: list[dict[str, str]]
    description: str


class ReplayFields(BaseModel):
    complete: bool
    unavailable: dict[str, Why]


class _FhirAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: DecisionAnswer
    notice: dict[str, str]
    receipt: dict[str, Any]


class FhirDecision(_FhirAnswer):
    """The decision and proposed work item, with a pending or full inclusion receipt."""

    task: FhirTask


class FhirDecisionReplay(_FhirAnswer):
    """The original decision without a new salt. A Task that cannot be targeted is omitted."""

    task: FhirTask | None = None
    replay: ReplayFields


class FhirCollection(BaseModel):
    """GuidanceResponse, RequestGroup, proposed Task, Parameters and creation Provenance.
    An OperationOutcome reports findings and any unavailable material.
    """

    resourceType: Literal["Bundle"]
    type: Literal["collection"]
    timestamp: str
    entry: list[dict[str, Any]] = Field(min_length=4)


class DecisionError(BaseModel):
    resourceType: Literal["OperationOutcome"]
    issue: list[dict[str, Any]] = Field(min_length=1)


_ERRORS = {
    "400": "Invalid key, request or FHIR structure.",
    "401": "Authentication is required.",
    "403": "This caller cannot decide here.",
    "404": "Unknown agent, version or decision link.",
    "406": "The requested representation is unavailable.",
    "409": "A live owner sends Retry-After. Without it, reconcile before another request.",
    "410": "The original content was erased or the recorded result cannot be verified.",
    "413": "The request exceeded the body limit.",
    "415": "The request must contain FHIR R4 JSON.",
    "422": "The key belongs to a different request or the input cannot be mapped.",
    "503": "Retry with the same key only when Retry-After is present.",
}


def _receipt_headers(parameters: list[dict[str, Any]]) -> None:
    parameters.extend(
        [
            {
                "in": "header",
                "name": "Mendari-Answer-Salt",
                "description": "32 random bytes, unpadded base64url. Reuse on retries.",
                "schema": {"type": "string", "minLength": 43, "maxLength": 43},
            },
            {
                "in": "header",
                "name": "Prefer",
                "description": "Wait for an inclusion receipt.",
                "schema": {"type": "string", "example": "wait=1"},
            },
        ]
    )


class SmartDecisionError(BaseModel):
    """A JSON refusal, including validation failures that list fields."""

    detail: str | list[dict[str, Any]]
    error: str | None = None
    request_id: str | None = None


def describe_smart(operation: dict[str, Any]) -> None:
    """SMART uses the nested JSON answer and ordinary JSON errors on this route."""
    fields = operation["parameters"]
    _receipt_headers(fields)
    fields.append(
        {
            "in": "header",
            "name": "X-Mendari-Launch",
            "required": False,
            "description": "Pin the launch_id from /api/smart/session across every attempt.",
            "schema": {"type": "string"},
        }
    )
    responses = operation["responses"]
    errors = {
        "400": "Invalid key, duplicate launch pin, invalid answer salt or malformed request.",
        "401": "No live SMART session. Open the app from the EHR again.",
        "403": "The launch cannot decide here or the focus belongs to another patient.",
        "404": "Unknown agent.",
        "408": "The request took too long to arrive.",
        "409": "With Retry-After, another attempt is running. Otherwise the launch was "
        "replaced or the reserved work changed. Reconcile before deciding again.",
        "410": _ERRORS["410"],
        "413": _ERRORS["413"],
        "422": "Different request or launch under this key, invalid input or unreadable focus.",
        "503": _ERRORS["503"],
    }
    if "429" in responses:
        errors["429"] = "The rate limit was reached."
    for status, description in errors.items():
        error: dict[str, Any] = {
            "description": description,
            "content": {"application/json": {"schema": SmartDecisionError.model_json_schema()}},
        }
        if status in ("409", "429", "503"):
            error["headers"] = {
                "Retry-After": {
                    "description": "Seconds to wait before retrying with the same key and launch.",
                    "schema": {"type": "integer"},
                }
            }
        responses[status] = error


def describe(operation: dict[str, Any], *, bundle: bool) -> None:
    """Declare both accepted request media and the actual response media, errors included."""
    parameters = operation.setdefault("parameters", [])
    if not any(p["name"].lower() == "idempotency-key" for p in parameters):
        parameters.append(
            {
                "in": "header",
                "name": "Idempotency-Key",
                "required": False,
                "description": "Reuse this key for the same caller and request for one day.",
                "schema": {"type": "string", "minLength": 1, "maxLength": 255},
            }
        )
    if not bundle:
        _receipt_headers(parameters)
    body = operation["requestBody"]["content"]
    if bundle:
        body["application/json"]["schema"] = FhirParameters.model_json_schema()
    body[MEDIA] = body["application/json"]
    responses = operation["responses"]
    ok = responses["200"]
    replayed = {
        "description": "This answer is from the original commit.",
        "schema": {"type": "string", "enum": ["true"]},
    }
    ok.setdefault("headers", {})["Idempotent-Replayed"] = replayed
    if bundle:
        ok["content"][MEDIA] = ok["content"].pop("application/json")
    errors = dict(_ERRORS)
    if "429" in responses:
        errors["429"] = "The rate limit was reached."
    for status, description in errors.items():
        error: dict[str, Any] = {
            "description": description,
            "content": {MEDIA: {"schema": DecisionError.model_json_schema()}},
        }
        if status in ("409", "429", "503"):
            error["headers"] = {
                "Retry-After": {
                    "description": "Seconds to wait before a retry.",
                    "schema": {"type": "integer"},
                }
            }
        if status == "409" and bundle:
            error["headers"]["Idempotent-Replayed"] = replayed
            error["description"] += " A replay without a safe Task names the committed decision."
        responses[status] = error
