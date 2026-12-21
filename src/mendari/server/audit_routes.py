# SPDX-License-Identifier: Apache-2.0
"""The audit trail and its exports: `/api/audit` and what is under it, and `/api/usage`.

The decisions and each one's events; the signed daily checkpoint and the chain's verification;
the trail and an organization's administrative events, as lists and as FHIR NDJSON; a
decision's kept input, erased on request; and an organization's usage ledger, which is mounted
among them. What really happened, ratings and the statistics are `server/feedback_routes.py`'s;
the scheduled checkpoint is `server/scheduled_routes.py`'s.
"""

from __future__ import annotations

import base64
import json
import re
import threading
from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
from typing import Annotated, Any, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from mendari.core import checkpoint, clock, tenancy
from mendari.core.audit import ADMINISTRATIVE_KINDS, OFF_DECISION_KINDS, AuditStore, usage_totals
from mendari.core.checkpoint import key_id, public_text
from mendari.server.auth import Auth, scope_of
from mendari.server.shared import (
    AgentFilter,
    LoggedReads,
    TrailRecord,
    input_reader,
    log_event,
    principal_of,
)
from mendari.standards import audit_fhir
from mendari.standards.search import encode_cursor
from mendari.standards.search import stored as stored_instant

# How long one instance reuses the newest signed checkpoint it read (`/api/audit/checkpoint`).
CHECKPOINT_SECONDS = 60.0


class EraseRequest(BaseModel):
    reason: Literal["request", "error"]


# What a memberships-mode server answers for the whole chain's verification (ADR-0008).
OPERATORS_CHAIN = (
    "the whole audit chain is the operator's: `mendari audit verify` on the server's database; "
    "your organization's own events are at /api/audit/administrative"
)
_HASH = re.compile(r"[0-9a-f]{64}")
# The furthest a list's `offset` reaches: past any trail, and within a 64-bit integer, which a
# larger value overflowed in the database driver (a 500).
MAX_OFFSET = 2**31


def administrative_cursor(text: str | None) -> tuple[str, str] | None:
    """An `after` of the administrative list (`{subject, hash}`, as `encode_cursor` wrote it),
    or a `400`, the same for anything else, as the store answers one not of the list."""
    if text is None:
        return None
    key = None
    if len(text) <= 1000:  # one of this list's is a few hundred characters
        try:
            key = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
        except (ValueError, RecursionError):  # binascii and Unicode errors are ValueErrors
            key = None
    if not (
        isinstance(key, dict)
        and set(key) == {"subject", "hash"}
        and isinstance(key["subject"], str)
        and 0 < len(key["subject"]) <= 200
        and isinstance(key["hash"], str)
        and _HASH.fullmatch(key["hash"])
    ):
        raise HTTPException(400, "not a cursor of this list")
    return key["subject"], key["hash"]


def administrative_kinds(asked: list[str] | None, org: str | None) -> list[str]:
    """The kinds asked for (`kind`), each one the list holds: an organization's
    (`ADMINISTRATIVE_KINDS`), or, in open mode, every kind on no decision; else a `400`."""
    known = set(ADMINISTRATIVE_KINDS) if org is not None else set(OFF_DECISION_KINDS)
    unknown = sorted(set(asked or ()) - known)
    if unknown:
        raise HTTPException(400, "not an administrative event kind")
    return list(dict.fromkeys(asked or ()))


def chain_subject(subject: str | None) -> str | None:
    """A `subject` query value: a chain id of at most 200 printable characters, else a `400`."""
    if subject is not None and not (0 < len(subject) <= 200 and subject.isprintable()):
        raise HTTPException(400, "subject is a chain id, such as key:<id>")
    return subject


def instant(name: str, value: str | None) -> str | None:
    """A `since` / `until` query value as stored (UTC, to the millisecond), or a `400`: an
    instant with its offset, never a bare date or a local time."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            return stored_instant(parsed)
    except (ValueError, OverflowError):  # not an instant, or past datetime's range in UTC
        pass
    raise HTTPException(400, f"{name} is an instant with its offset: 2026-10-01T00:00:00Z")


_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def export_bound(name: str, value: str | None) -> str | None:
    """An audit export's `since` / `until`: a UTC day (`2026-09-01`), or an instant with its
    offset, as stored (`instant`); else a `400`. The store compares them as text with its UTC
    times, so an unchecked value with another offset cut the window hours off, and one that
    is no time at all exported nothing, both silently."""
    if value is None:
        return None
    if _DAY.fullmatch(value):
        try:
            date.fromisoformat(value)
        except ValueError:
            pass
        else:
            return value
    try:
        return instant(name, value)
    except HTTPException:
        raise HTTPException(
            400, f"{name} is a UTC day (2026-10-01) or an instant with its offset"
        ) from None


def newest_signed_for(
    store: AuditStore, checkpoint_signer: Ed25519PrivateKey | None
) -> Callable[[], dict[str, Any] | None]:
    """`newest_signed`, which `/api/audit/checkpoint` publishes and the System checks read
    (`server/system_routes.py`). `checkpoint_signer` is the deployment's key (None: none)."""

    def newest_signed() -> dict[str, Any] | None:
        """The newest statement this deployment's key signed for the day it is filed under, up
        to today: the one `/api/audit/checkpoint` publishes and the System checks call signed.
        A stored one that does not verify (someone with the database put it there) is never
        it. None without a key or such a statement."""
        if checkpoint_signer is None:
            return None
        public = checkpoint_signer.public_key()
        rows = store.statements(until=clock.today().isoformat())
        return next(
            (
                row["statement"]
                for row in rows
                if checkpoint.problem(row["statement"], public) is None
                and row["statement"]["date"] == row["day"]
            ),
            None,
        )

    return newest_signed


def add_audit_routes(
    app: FastAPI,
    auth: Auth,
    store: AuditStore,
    *,
    checkpoint_signer: Ed25519PrivateKey | None,
    newest_signed: Callable[[], dict[str, Any] | None],
    published: dict[str, Any],
    store_lock: threading.Lock,
    runs_deployment: Callable[[Request], bool],
    logged_reads: LoggedReads,
) -> None:
    """Mount the audit routes. `newest_signed` is `newest_signed_for`'s, and `published` the
    newest signed statement this instance read, kept `CHECKPOINT_SECONDS`: `create_app` makes
    it, the scheduled checkpoint clears it when it signs, and it is read and set under
    `store_lock` (`server/serving.py`'s). `runs_deployment` says whether a caller sees the
    whole chain's verification, and `logged_reads` logs the decisions whose kept input a
    reader was shown."""

    @app.get(
        "/api/audit",
        tags=["Audit"],
        summary="List decisions",
        responses={200: {"model": list[TrailRecord]}},
    )
    def audit_log(
        agent_id: AgentFilter = None,
        outcome: str | None = None,
        review_status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """The audit trail, newest first, with filters and `limit`/`offset` paging. Outside PHI
        mode `off`, no input: a reader opens one decision (`/api/audit/{id}`), chained."""
        listed = store.query(
            agent_id=agent_id,
            outcome=outcome,
            review_status=review_status,
            limit=min(max(limit, 0), 500),
            offset=min(max(offset, 0), MAX_OFFSET),
        )
        return store.withhold_inputs(listed)

    # Before `/api/audit/{decision_id}`, which would take its name for a decision's id.

    @app.get(
        "/api/audit/checkpoint",
        tags=["Audit"],
        summary="The signed daily checkpoint",
        responses={404: {"description": "No key is set here, or nothing is signed yet"}},
    )
    def signed_checkpoint() -> dict[str, Any]:
        """The newest signed daily checkpoint (LP-21k): the audit chain's head on a day, signed
        with this deployment's Ed25519 key, and that key's public half. Keep a copy of this
        answer anywhere: `mendari audit verify --against <copy> --public-key <key>` later shows
        whether the chain was rewritten from before it. Take the public key from where the operator
        publishes it, not only from here. Public: a hash and a day, never a position or a
        count. Only a statement this key signed for the day it is filed under, up to today, is
        published. Not found until the operator sets the key and a statement is signed with it."""
        if checkpoint_signer is None:
            raise HTTPException(404, "no checkpoint is signed here: no key is set")
        public = checkpoint_signer.public_key()
        now = clock.monotonic()
        with store_lock:
            stale = now - published["at"] > CHECKPOINT_SECONDS
            statement = published["statement"]
        if stale:
            found = newest_signed()
            with store_lock:
                published.update(at=now, statement=found)
                statement = found
        if statement is None:
            raise HTTPException(404, "no checkpoint is signed with this key yet")
        return {
            "statement": statement,
            "public_key": public_text(public),
            "key_id": key_id(public),
        }

    @app.get(
        "/api/audit/verify",
        tags=["Audit"],
        summary="Verify the audit chain",
    )
    def verify(request: Request) -> dict[str, Any]:
        """Recompute the hash chain over every event; `ok: false` means the trail was altered.
        In memberships mode the whole chain is the operator's (ADR-0008): it answers to an
        administrator of the organization that operates the deployment
        (`MENDARI_OPERATOR_ORG`), and is a `404` for everyone else, who verify it from the
        command line (`mendari audit verify`). `POST /api/system/audit/verify` does the same
        and keeps when it was done."""
        if not runs_deployment(request):
            raise HTTPException(404, OPERATORS_CHAIN)
        return store.verify()

    @app.get(
        "/api/audit/export/fhir",
        tags=["FHIR and CDS Hooks"],
        summary="Export the audit trail as FHIR",
    )
    def export_audit_fhir(
        request: Request,
        agent_id: AgentFilter = None,
        since: str | None = None,
        until: str | None = None,
    ) -> StreamingResponse:
        """The audit trail as FHIR NDJSON (AuditEvent and Provenance, ids and codes only),
        streamed in chain order; `since` / `until` bound the event time: a UTC day (`2026-09-01`)
        or an instant with its offset, else a `400`."""
        since, until = export_bound("since", since), export_bound("until", until)
        log_event(request, "export.audit")  # its filters are query values: not logged
        org = scope_of(auth.acting(request))  # resolved before the stream starts

        def stream() -> Iterator[str]:
            after = 0
            while True:
                # Re-enter tenancy per page rather than across `yield`: Starlette iterates a
                # sync generator in a threadpool where each step runs in its own Context copy.
                with tenancy.acting_for(org):
                    page = store.events(
                        agent_id=agent_id, since=since, until=until, after_seq=after, long=True
                    )
                if not page:
                    break
                for resource in audit_fhir.resources(page):
                    yield json.dumps(resource, separators=(",", ":")) + "\n"
                after = page[-1]["seq"]

        return StreamingResponse(stream(), media_type="application/fhir+ndjson")

    @app.get(
        "/api/usage",
        tags=["Evaluation and monitoring"],
        summary="Your organization's remote calls and their cost",
    )
    def usage(request: Request, days: Annotated[int, Query(ge=1, le=366)] = 30) -> dict[str, Any]:
        """The usage ledger (LP-21g) of your organization over the last `days` local days, today
        included (1 to 366; 30): its remote model calls (an LLM, an agent) by day, provider type and
        purpose (`decision` or `evaluation`), with how many were priced, their tokens and their
        cost, `null` (unknown) unless every call was priced, never a partial sum; and `totals`
        over those days by provider type and purpose, the same way. In open mode, every
        organization's rows, each naming its own. Administrators only."""
        org = scope_of(auth.acting(request))
        until = clock.today()
        since = until - timedelta(days=days - 1)
        rows = store.usage_ledger(org, since=since.isoformat(), until=until.isoformat())
        return {
            "since": since.isoformat(),
            "until": until.isoformat(),
            "rows": rows,
            "totals": usage_totals(rows),
        }

    @app.get(
        "/api/audit/administrative",
        tags=["Audit"],
        summary="Your organization's administrative events",
    )
    def administrative_events(
        request: Request,
        kind: Annotated[list[str] | None, Query()] = None,
        subject: str | None = None,
        since: str | None = None,
        until: str | None = None,
        after: str | None = None,
        limit: int = 100,
        order: Literal["asc", "desc"] = "asc",
    ) -> dict[str, Any]:
        """The chained events of what your organization owns, oldest first: its keys, clients,
        automation approvals and holds, evaluation reports, its record, memberships,
        invitations and requests to join (ADR-0008). Each is `{subject, event, payload,
        created_at, hash}`: the event's chain id, its kind, what was chained, when, and its
        hash, which `mendari audit verify` checks. Never its place in the deployment's chain,
        nor another organization's events, nor the deployment's own (the operator's).

        `kind` (repeatable) and `subject` (a chain id, `key:<id>`) narrow it; `since` and
        `until` are instants with their offset; `limit` is 1 to 500 (100). `order=desc` lists
        newest first. `next`, when there is more, is the `after` of the next page, in the same
        order."""
        org = scope_of(auth.acting(request))
        try:
            page = store.administrative_events(
                org,
                after=administrative_cursor(after),
                kinds=administrative_kinds(kind, org),
                subject=chain_subject(subject),
                since=instant("since", since),
                until=instant("until", until),
                limit=min(max(limit, 1), 500),
                newest_first=order == "desc",
            )
        except ValueError as error:  # a cursor of no event of this list, whatever the reason
            raise HTTPException(400, str(error)) from None
        following = None
        if page.after is not None:
            following = encode_cursor(dict(zip(("subject", "hash"), page.after, strict=True)))
        return {"items": page.rows, "next": following}

    @app.get(
        "/api/audit/administrative/export/fhir",
        tags=["FHIR and CDS Hooks"],
        summary="Export your organization's administrative events as FHIR",
    )
    def export_administrative_fhir(
        request: Request,
        kind: Annotated[list[str] | None, Query()] = None,
        since: str | None = None,
        until: str | None = None,
    ) -> StreamingResponse:
        """Your organization's administrative events as FHIR NDJSON AuditEvents, ids and codes
        only (never a key's or client's name, a hold's reason or an approval's reference),
        streamed in chain order; `kind`, `since` and `until` as for the list."""
        org = scope_of(auth.acting(request))  # resolved before the stream starts
        kinds = administrative_kinds(kind, org)
        bounds = {"since": instant("since", since), "until": instant("until", until)}
        log_event(request, "export.audit.administrative")  # its filters are query values
        lines = (
            json.dumps(resource, separators=(",", ":")) + "\n"
            for resource in audit_fhir.administrative_resources(
                store.iter_administrative_events(org, kinds=kinds, **bounds)
            )
        )
        return StreamingResponse(lines, media_type="application/fhir+ndjson")

    @app.get(
        "/api/audit/{decision_id}",
        tags=["Audit"],
        summary="Get a decision",
        responses={200: {"model": TrailRecord}},
    )
    def audit_record(request: Request, decision_id: str) -> dict[str, Any]:
        """One decision with every event recorded on it. An event with a note has `note_status`
        (`open`, `sealed`, `erased`, `unreadable` for one this deployment cannot open, or
        `missing`) and `note`, its text when open: notes are read as inputs are, so under PHI
        mode `encrypt` only by reviewers and admins, and each read is chained (`input.read`). A
        decision that held text the agent wrote for a person has `outputs`: each text's `name`,
        its `state` (`held`, then `released` or `withheld` once reviewed) and its `text`, read
        as a note is.

        The record keeps no value of the input outside PHI mode `off`: under `hash` (or for a
        agent that keeps only the hash) its answers' `evidence` is empty; under `encrypt` the
        evidence is sealed with the input and comes back with it, or, where this deployment
        cannot open them, `input_status` is `unreadable` and neither does. An input issue names its
        resource by type and position (`Patient (entry 2)`), never by its id. A decision that
        started a workflow run others joined carries `followed_by`, the count of decisions that
        joined it."""
        record = store.get(decision_id, reader=input_reader(request), followers=True)
        if record is None:
            raise HTTPException(404, f"unknown decision {decision_id}")
        logged_reads(request, [record])
        return record

    @app.get(
        "/api/workflow-runs/{decision_id}",
        tags=["Decisions"],
        summary="Read a workflow run",
        responses={404: {"description": "Unknown decision, or another organization's"}},
    )
    def workflow_run(decision_id: str) -> dict[str, Any]:
        """Read a workflow run from any decision in it (ADR-0030): its decisions in order (never
        before one they follow, ties broken by time and id), with ids and states only (no inputs,
        no records, no written text). Past 400 decisions, returns the earliest 400 with
        `truncated: true`. Scoped to your organization; a scoped credential reads workflow runs
        through FHIR (`GET /fhir/Task?group-identifier=`)."""
        found = store.workflow_run(decision_id)
        if found is None:
            raise HTTPException(404, f"unknown decision {decision_id}")
        return found

    @app.get(
        "/api/audit/{decision_id}/fhir",
        tags=["FHIR and CDS Hooks"],
        summary="A decision's audit trail as FHIR",
    )
    def audit_record_fhir(decision_id: str) -> JSONResponse:
        """One decision's audit trail as a FHIR `collection` Bundle."""
        record = store.item(decision_id)
        if record is None:
            raise HTTPException(404, f"unknown decision {decision_id}")
        bundle = audit_fhir.decision_bundle(record)
        return JSONResponse(bundle, media_type="application/fhir+json")

    @app.post(
        "/api/audit/{decision_id}/erase",
        tags=["Audit"],
        summary="Erase a decision's kept input",
    )
    def erase_input(request: Request, decision_id: str, body: EraseRequest) -> dict[str, Any]:
        """On request (`reason`: `request`, or `error` for one recorded by mistake), delete what
        a decision keeps apart from the chain: its encrypted input and evidence, and its notes.
        The record and the chain stay, so `/api/audit/verify` still passes; each erasure is
        chained (`input.erased`, `note.erased`). **If the decision still waits for its review,
        the actions and the drafts it holds can then never be released**: nobody can read them,
        confirming the label denies the actions (`text_erased`), and each draft is withheld.
        Backups, the database's history and earlier exports still hold it. A decision recorded
        under PHI mode `off` holds its input in its chained record, and an older record its
        evidence: nothing erases those without breaking the chain, so `still_in_chain` says they
        remain (and a `422` when nothing else is kept)."""
        if store.item(decision_id) is None:
            raise HTTPException(404, f"unknown decision {decision_id}")
        principal = principal_of(request)
        erased = store.erase_input(decision_id, erased_by=principal.actor, reason=body.reason)
        log_event(request, "input.erased", ids=[decision_id], reason=body.reason)
        return erased
