# SPDX-License-Identifier: Apache-2.0
"""What one reserved synchronous evaluation may run (ADR-0037).

The wire fingerprint finds the original request even after a promotion. The
second commitment is checked only for work still to do, before any case.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from functools import partial
from typing import Any

from fastapi import HTTPException

from mendari import __version__
from mendari.core import idempotency
from mendari.core.audit import AuditStore
from mendari.core.canonical import canonical
from mendari.core.connections import ConnectionRefused, ConnectionStore
from mendari.core.db import CLIENT_MARGIN_S, READ_BACK_S
from mendari.core.decision import RECORD_FIRST_S, Decision
from mendari.core.idempotency import Claim, ClaimFenced, KeyRow
from mendari.errors import MendariError, Unavailable
from mendari.evals.harness import Dataset
from mendari.providers import deadline
from mendari.providers.agent import ENDPOINT_ENV
from mendari.providers.http import ALLOWED_ORIGINS_ENV
from mendari.providers.llm import BASE_URL_ENV, LlmProvider

PATH = "/api/agents/{namespace}/{name}/evals"
# The whole request has one budget. Reserve the last 30 s for the save,
# then time for a last write of usage, commit recovery and the client.
WORK_S = 240.0
SAVE_S = 30.0
LEASE_S = WORK_S + SAVE_S + RECORD_FIRST_S + READ_BACK_S + CLIENT_MARGIN_S
_DIGEST = re.compile(r"[0-9a-f]{64}")
_CHANGED = (
    "The reserved evaluation's inputs or configuration changed. Check its history "
    "and reconcile earlier calls before starting a new evaluation."
)


class EvaluationLeaseLost(MendariError):
    """There is no committed answer or live owner after this attempt lost its lease."""

    def __init__(self, paid: bool) -> None:
        self.paid_again = paid
        warning = " Model calls may be paid for again." if paid else ""
        super().__init__(
            "The evaluation lost its reservation. Check History before retrying." + warning
        )


def valid(row: KeyRow) -> bool:
    """A run id, then the input commitment, then the event and report references."""
    if row.parts != 1 or not row.ids:
        return False
    try:
        run = uuid.UUID(row.ids[0])
    except ValueError:
        return False
    if (
        str(run) != row.ids[0]
        or run.version != 4
        or any(not _DIGEST.fullmatch(value) for value in row.ids[1:])
    ):
        return False
    if row.state == "committed":
        return (
            row.result_kind == idempotency.EVALUATION_BOUND
            and row.status == 200
            and len(row.ids) == 4
        )
    if row.state not in ("reserved", "released") or row.status is not None:
        return False
    if row.result_kind == "evaluation":
        return row.state == "reserved" and len(row.ids) == 1
    return row.result_kind == idempotency.EVALUATION_BOUND and len(row.ids) == 2


@contextmanager
def resolving(claim: Claim | None) -> Iterator[None]:
    """An unavailable original dataset or version cannot silently select another."""
    try:
        yield
    except Unavailable:
        raise
    except (MendariError, OSError):
        if claim is not None and len(claim.ids) > 1:
            raise HTTPException(409, _CHANGED) from None
        raise


def bind(
    claim: Claim,
    store: AuditStore,
    decision: Decision,
    promotion: str | None,
    dataset: Dataset,
    baseline: dict[str, Any] | None,
    connections: ConnectionStore | None,
) -> None:
    """Use the very snapshot that was committed, including the sealed connection revision."""
    agent = decision.agent
    connection = None
    services = decision.agent_providers()
    if services and connections is not None:
        try:
            connection, selected = connections.for_decision(claim.scope.org, agent.id)
        except ConnectionRefused:
            raise HTTPException(409, _CHANGED) from None
        for service in services:
            service.use_connection(partial(selected, claim.scope.org))
    leaves = [leaf for provider in decision.providers.values() for leaf in provider.leaves()]
    settings = [ALLOWED_ORIGINS_ENV] if decision.is_remote else []
    if connection is None and any(not service.settings.endpoint for service in services):
        settings.append(ENDPOINT_ENV)
    if any(isinstance(leaf, LlmProvider) for leaf in leaves):
        settings.append(BASE_URL_ENV)

    def endpoints() -> list[str]:
        return [os.environ.get(name, "").strip() for name in settings]

    selected_endpoints = endpoints()
    work = idempotency._keyed(
        idempotency.derived_key(store.phi.hash_key),
        "evaluation-work/1",
        claim.scope.org,
        claim.scope.principal,
        claim.key_hash,
        claim.fingerprint,
        claim.ids[0],
        __version__,
        agent.id,
        agent.version,
        agent.digest,
        agent.origin,
        promotion or "",
        dataset.name,
        dataset.sha256,
        canonical([dataset.limit, len(dataset.records)]),
        canonical([asdict(info) for info in decision.provider_info.values()]),
        canonical([asdict(leaf.info) for leaf in leaves]),
        canonical(decision.deadline_s),
        canonical(selected_endpoints),
        canonical(connection),
        canonical(baseline),
    )
    if len(claim.ids) > 1:
        if claim.ids[1] != work:
            raise HTTPException(409, _CHANGED)
    else:
        if not claim.keys.bind_evaluation(claim, work):
            claim.fenced = True
            raise ClaimFenced("the evaluation reservation changed")
        claim.ids = (*claim.ids, work)
    claim.committed_kind = idempotency.EVALUATION_BOUND
    if settings:
        claim.evaluation_current = lambda: endpoints() == selected_endpoints
    claim.upstream = True  # a retry must retain this binding even on an early refusal


def prepare(claim: Claim, row: KeyRow, started: float) -> None:
    """No takeover gets longer than the lease or the key's remaining lifetime."""
    left = (min(row.lease_until, row.expires_at) - row.now) / 1000
    claim.evaluation_deadline = min(started + WORK_S, deadline.now() + left - (LEASE_S - WORK_S))
    claim.upstream = len(row.ids) > 1
