# SPDX-License-Identifier: Apache-2.0
"""The SMART authorization and Task target a decision retry must still be able to prove."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fastapi import Request

from mendari.core import idempotency
from mendari.core.canonical import canonical
from mendari.errors import FhirError, SmartError
from mendari.server import sessions
from mendari.server.auth import Auth
from mendari.standards.fhir import FhirAdapter, SiteCodes

SMART_DECIDE = "/api/smart/decide"
PIN_HEADER = "x-mendari-launch"
_REPLACED = (
    "this window's launch was replaced by a later one in this browser: "
    "open Mendari again from the EHR"
)


def session_of(request: Request, auth: Auth, *, fresh: bool = False) -> dict[str, Any]:
    """Resolve the launch even in open mode. A pin, if present, must name that launch.

    A key lookup, body read or another owner's write can outlive the guard's cached
    authorization. Before using the result or starting work, reopen the sealed session
    and check the current registration against the caller the guard admitted.
    """
    launch = auth.launch(request, fresh=fresh)
    if launch is None:
        raise SmartError("no SMART session: launch the app from the EHR again", 401)
    pin = request.headers.get(PIN_HEADER)
    if pin is not None and pin != launch.session.get("launch_id"):
        raise SmartError(_REPLACED, 409)
    if fresh:
        if launch.principal is not None and not launch.principal.may("launch_decide"):
            raise SmartError("this EHR is registered here to view, not to decide", 403)
        if launch != auth.launch(request):
            raise SmartError(_REPLACED, 409)
    return launch.session


@dataclass(repr=False)
class SmartWork:
    """Request-local only. A clinician's opaque id spans launches, a decision does not.

    Only the commitment enters the request fingerprint. The key's result kind records
    which exact form of the Task's subject the original EHR response proved, never a
    patient id, focus id, URL, token, cookie or EHR response.
    """

    auth: Auth
    context: str
    target: str = "omit"
    declaration: str = ""

    @classmethod
    def admit(cls, request: Request, auth: Auth, secret: bytes) -> SmartWork:
        if len(request.headers.getlist(PIN_HEADER)) > 1:
            raise SmartError("send only one X-Mendari-Launch header")
        session = session_of(request, auth)
        context = idempotency._keyed(
            secret,
            "smart-launch/1",
            sessions.read(request, sessions.SMART) or "",
            canonical([session.get(k) for k in ("launch_id", "iss", "patient", "encounter")]),
        )
        return cls(auth, context)

    def observe(
        self,
        adapter: FhirAdapter,
        focus: Mapping[str, Any],
        resource_id: str,
        patient: str,
        base: str,
        site_codes: SiteCodes | None,
    ) -> None:
        """Only references exactly recoverable from this launch and request may return."""
        kind = adapter.mapping.focus
        self.target = "omit"
        if focus.get("resourceType") != kind or focus.get("id") != resource_id:
            raise FhirError("the EHR did not return the requested focus resource")
        if not adapter.is_focus(focus, site_codes=site_codes):
            return
        relative = f"Patient/{patient}"
        subject = focus.get("subject")
        ref = subject.get("reference") if isinstance(subject, Mapping) else None
        if (kind == "Patient" and ref is None) or ref == relative:
            self.target = "relative"
        elif ref == base + relative:
            self.target = "absolute"

    def references(self, request: Request, kind: str, focus: str, target: str) -> Mapping[str, Any]:
        """The only fields FhirAdapter.to_task reads from the record."""
        session = session_of(request, self.auth)
        patient = session["patient"]
        name, _, resource_id = focus.partition("/")
        if target == "omit" or name != kind:
            return {}
        reference = f"Patient/{patient}"
        if target == "absolute":
            reference = session["iss"].rstrip("/") + "/" + reference
        return {kind: [{"id": resource_id, "subject": {"reference": reference}}]}


def smart_work(request: Request) -> SmartWork:
    """The checked launch installed by the guard, shared with the route and replayer."""
    work: SmartWork = request.state.smart_work
    return work
