# SPDX-License-Identifier: Apache-2.0
"""What was said of a decision once it was made: what really happened, a rating, the ratings
as a list and as a dataset to evaluate with, and the decision statistics.

The review queue and its resolution are mounted before the audit routes, in `server/app.py`:
`ReviewRequest` stays there (the API reference names its schema by its module where the
registry's own `ReviewRequest` is served too), and its routes with it. `_NOTE`, which
describes a review's note as well as a rating's, is here.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field, model_validator

from mendari.core import clock
from mendari.core.agent import Agent
from mendari.core.audit import SYSTEM_ID, AuditStore
from mendari.core.phi import PhiPolicy
from mendari.evals import figures
from mendari.evals.feedback import feedback_dataset, reviewed_dataset
from mendari.server.shared import (
    AgentFilter,
    LoggedReads,
    acting_as,
    input_reader,
    log_event,
    principal_of,
)

# A review's or a rating's note (core/audit.py, "notes"), as the API reference describes it.
_NOTE = (
    "free text, kept apart from the audit chain (which keeps a commitment to it) and readable "
    "as inputs are; refused with 422 under PHI mode hash, which keeps no free text"
)


class OutcomeRecorded(BaseModel):
    id: str
    final_label: str
    recorded_by: str
    replay: dict[str, Any] | None = None


class OutcomeRequest(BaseModel):
    final_label: str = Field(
        min_length=1, max_length=200, description="one of the labels of the decision's question"
    )
    source: str = Field(
        min_length=1,
        max_length=100,
        pattern=SYSTEM_ID.pattern,
        description='the system that observed it, as an identifier (e.g. "ehr", "mendari"), '
        "never free text: it is chained and exported",
        examples=["ehr"],
    )


class ExpectedAnswer(BaseModel):
    question: str = Field(min_length=1, max_length=200)
    label: str = Field(min_length=1, max_length=200)


class FeedbackRequest(BaseModel):
    rating: Literal["up", "down"]
    reporter: str | None = Field(
        default=None,
        max_length=200,
        description="open mode: who rates, an identifier (no spaces, at most 100 characters); "
        "with sign-in on, the rating is recorded for whoever is signed in",
    )
    note: str | None = Field(default=None, max_length=1000, description=_NOTE)
    # On a thumbs-down, what the answer to one of the decision's questions should have been.
    expected: ExpectedAnswer | None = None

    @model_validator(mode="after")
    def _right_answer_only_when_wrong(self) -> FeedbackRequest:
        if self.expected is not None and self.rating != "down":
            raise ValueError("only a thumbs-down carries the right answer (expected)")
        return self


def add_feedback_routes(
    app: FastAPI,
    store: AuditStore,
    *,
    agent_or_404: Callable[[str], Agent],
    question_labels: Callable[[str, str], list[str] | None],
    logged_reads: LoggedReads,
    phi: PhiPolicy,
) -> None:
    """Mount the outcome, feedback and statistics routes. `question_labels` gives an
    installed agent's labels for a question; `logged_reads` logs the decisions whose kept
    notes a reader was shown; `phi` is the deployment's PHI policy (outside mode `off`, an
    export of kept inputs is logged as a read of them)."""

    @app.post(
        "/api/audit/{decision_id}/outcome",
        tags=["Review and feedback"],
        summary="Record what really happened",
        response_model=OutcomeRecorded,
        response_model_exclude_none=True,
        openapi_extra={
            "parameters": [
                {
                    "in": "header",
                    "name": "Idempotency-Key",
                    "required": False,
                    "schema": {"type": "string", "minLength": 1, "maxLength": 255},
                }
            ]
        },
        responses={200: {"headers": {"Idempotent-Replayed": {"schema": {"type": "string"}}}}},
    )
    def record_outcome(decision_id: str, request: OutcomeRequest, http: Request) -> dict[str, Any]:
        """Record what really happened, from a downstream system (e.g. where the message was
        really handled), for monitoring: one of the labels of the decision's question, kept as
        its `observed_label` beside a reviewer's `final_label`, which it never changes. `409`
        refuses a decision still awaiting review (resolve its review first), an unknown decision
        or another organization's, and a label that is not one of its question's (or a decision
        whose labels this deployment does not know). `source` names that system as an
        identifier (anything else, like a label over 200 characters, is the body's `422`); who
        recorded it is the caller (the signed-in person or API key), whatever the body says.
        Supply an Idempotency-Key to receive the original observation after a lost response.
        A correction needs a new key. Reuse with a different request returns 422."""
        recorded_by = principal_of(http).actor
        store.record_outcome(
            decision_id,
            final_label=request.final_label,
            source=request.source,
            recorded_by=recorded_by,
            labels=question_labels,
        )
        return {"id": decision_id, "final_label": request.final_label, "recorded_by": recorded_by}

    @app.post(
        "/api/audit/{decision_id}/feedback",
        tags=["Review and feedback"],
        summary="Rate a decision",
    )
    def give_feedback(decision_id: str, request: FeedbackRequest, http: Request) -> dict[str, Any]:
        """Thumbs up or down, and on a thumbs-down the right answer, with an optional note (kept
        apart from the audit chain)."""
        return store.record_feedback(
            decision_id,
            rating=request.rating,
            reporter=acting_as(http, request.reporter, "reporter"),
            note=request.note,
            expected=request.expected.model_dump() if request.expected else None,
        )

    @app.get(
        "/api/feedback",
        tags=["Review and feedback"],
        summary="List feedback",
    )
    def list_feedback(
        request: Request,
        agent_id: AgentFilter = None,
        rating: Literal["up", "down"] | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Ratings, newest first; each note as `GET /api/audit/{decision_id}` shows notes."""
        ratings = store.feedback(
            agent_id=agent_id,
            rating=rating,
            limit=min(max(limit, 0), 500),
            reader=input_reader(request),
        )
        logged_reads(request, ratings, id_key="decision_id")
        return ratings

    @app.get(
        "/api/agents/{namespace}/{name}/feedback/export",
        tags=["Review and feedback"],
        summary="Export feedback as a dataset",
    )
    def export_feedback(
        request: Request,
        namespace: str,
        name: str,
        source: Literal["ratings", "reviews", "overrides"] = "ratings",
        rating: Literal["up", "down"] | None = None,
    ) -> Response:
        """What people said about an agent's decisions, as JSONL for evaluation, the newest 1,000:
        rated decisions (`source=ratings`, thumbs `rating`, down unless given), decisions a
        reviewer resolved or an outcome was recorded for (`source=reviews`), or only cases where
        a clinician overrode the agent (`source=overrides`). `x-mendari-skipped` counts the ones
        stored without their input. Each record says it was exported (`attributes.exported_by`):
        a site's cases, which no agent archive holds."""
        agent = agent_or_404(f"{namespace}/{name}")
        if source in ("reviews", "overrides"):
            if rating is not None:
                raise HTTPException(422, f"rating filters ratings: leave it out with {source}")
            records, skipped = reviewed_dataset(
                store,
                agent_id=agent.id,
                reader=input_reader(request),
                only_overrides=(source == "overrides"),
            )
            stem = "overrides" if source == "overrides" else "reviewed"
            filename = f"{name}-{stem}.jsonl"
        else:
            rating = rating or "down"
            records, skipped = feedback_dataset(
                store, agent_id=agent.id, rating=rating, reader=input_reader(request)
            )
            filename = f"{name}-feedback-{rating}.jsonl"
        log_event(request, "export.feedback", ids=[agent.id], count=len(records))
        if phi.mode != "off" and input_reader(request) is not None and records:
            shown = [str(record["attributes"]["decision_id"]) for record in records]
            log_event(request, "phi.inputs.read", ids=shown, count=len(shown))
        body = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
        return Response(
            body,
            media_type="application/x-ndjson",
            headers={
                "content-disposition": f'attachment; filename="{filename}"',
                # Decisions stored with audit.store_input=hash have no text to export.
                "x-mendari-skipped": str(skipped),
            },
        )

    @app.get(
        "/api/stats",
        tags=["Audit"],
        summary="Decision statistics",
    )
    def stats(agent_id: AgentFilter = None) -> dict[str, Any]:
        """Counts by outcome, the review backlog, override rate, latency and cost; and the
        overview's periods (`periods`: the last 7 and 30 days and all time, each with the one
        before), their shares of cases as figures."""
        counts = store.stats(agent_id)
        return {**counts, "periods": figures.periods(counts["daily"], clock.today())}
