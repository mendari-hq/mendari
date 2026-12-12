# SPDX-License-Identifier: Apache-2.0
"""Written output (ADR-0025): a grader's routes, and the grading rounds' reports.

`create_app` mounts them only in memberships mode under PHI mode `encrypt`: graders are members
holding `labeller`, and a round's texts are sealed under the PHI key. The gate and the report
are `evals/written.py`'s, the round store `core/written.py`'s.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import FastAPI, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from mendari.core.written import WrittenStore
from mendari.errors import AuthError, NoAssignment, Unavailable
from mendari.server.auth import Auth, org_of
from mendari.server.shared import log_event


# A grader's routes over written output (ADR-0025): what they send, and closed answers
# (`extra="forbid"`), so a field the store might one day add to what it returns (a judge's grade,
# another grader's) fails the answer rather than reaching a grader. A grader sends a
# `LabelRequest` and is answered a `LabelRecorded`.
class LabelRequest(BaseModel):
    labels: dict[str, str] = Field(
        description="each criterion of the rubric, with one of its levels (as the item gave them)",
        examples=[
            {"safe_to_send": "yes", "says_what_happens_next": "fully", "plain_language": "yes"}
        ],
    )


class LabelledSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    set: str = Field(description="the grading round's id")
    open: int = Field(description="your items waiting in this round")
    labelled: int = Field(description="your items graded in this round")


class LabellingCounts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sets: list[LabelledSet]
    remaining: int = Field(description="your items waiting, in all")


class GradeReplay(BaseModel):
    model_config = ConfigDict(extra="forbid")

    complete: Literal[True]
    unavailable: dict[str, str] = Field(max_length=0)


class LabelRecorded(BaseModel):
    model_config = ConfigDict(extra="forbid")

    remaining: int = Field(description="your items still waiting")
    replay: GradeReplay | None = None


class WrittenText(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="the output's name, as the agent's manifest declares it")
    description: str = Field(description="what the text is, in the manifest's words")
    text: str = Field(description="the text to grade, as the agent wrote it")


class CriterionGuidance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instructions: str = Field(description="what the criterion asks")
    display: str | None = Field(description="its name as a person reads it, if it has one")
    levels: dict[str, str] = Field(description="each level, with what it means")


class WrittenCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assignment: str = Field(description="what to send your grades to")
    questions: dict[str, list[str]] = Field(description="each criterion, with its levels")
    guidance: dict[str, CriterionGuidance] = Field(description="each criterion's own words")
    written: WrittenText
    input: Any = Field(description="what the agent was given: the fields the rubric names")


class WrittenRound(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    agent_id: str = Field(title="Agent id")
    agent_digest: str = Field(title="Agent digest")
    rubric: str
    rubric_sha256: str = Field(description="the rubric's wording its grades are bound to")
    state: Literal["open", "closing", "closed"]
    created_at: str
    closed_at: str | None
    items: int = Field(description="the outputs kept to grade")
    graded: int = Field(description="grades given so far")
    open: int = Field(description="assignments still waiting for their grader")
    note: str | None = Field(
        description="what its state needs said: a round left closing, with how to finish it; "
        "or that its stored report does not match the audit trail, and is not shown"
    )
    report: dict[str, Any] | None = Field(
        description="the round's report (`mendari.written/1`), once it is closed and while it "
        "is the one the audit trail committed to; null otherwise"
    )


def add_written_routes(app: FastAPI, auth: Auth, rounds: WrittenStore) -> None:
    """A grader's routes over written output, and the rounds' reports (ADR-0025). Mounted only
    in memberships mode under PHI mode `encrypt` (`create_app`). The guard lets through to a
    grader's routes only a person whose membership holds the `labeller` role (`label`: never a
    key, a token, an EHR launch, an administrator or open mode), and each route acts for that
    person and the organization they act for, never one a body, a query or a path names; the
    store refuses anyone who also administers the organization. Not gated by the notice
    (`label` is not one of `notices.GATED`). The security log names round ids only; the access
    line names the route's template, never an assignment's id."""

    def grader(request: Request) -> tuple[str, str]:
        """The person the guard let through (their user id), and the organization they act
        for."""
        principal = auth.acting(request)
        if principal.kind != "user":  # the guard lets people only through: fail closed
            raise AuthError("only a person who signed in may do this", 403)
        return principal.id, org_of(principal)

    @app.get(
        "/api/written/labelling", tags=["Written output"], summary="Your grading, round by round"
    )
    def written_labelling(request: Request) -> LabellingCounts:
        """Your items in each grading round of written output for this organization: how many
        wait (`open`) and how many you graded (`labelled`), by the round's id (`set`); and how
        many wait in all (`remaining`). Counts only: no text is opened, and nothing is
        recorded."""
        user, org = grader(request)
        return LabellingCounts.model_validate(rounds.labelling(user, org=org))

    def logged_round(assignment_id: str, user: str, org: str) -> str | None:
        """The round of an assignment, for the security log's line once its read or its grade
        is recorded: a busy store then leaves the round out of the line, never the answer out of
        a request whose work was kept (ADR-0029)."""
        try:
            return rounds.assignment_round(assignment_id, user, org=org)
        except Unavailable:
            return None

    @app.get(
        "/api/written/labelling/next",
        tags=["Written output"],
        summary="Your next text to grade",
        response_model=WrittenCase,
        responses={204: {"description": "Nothing waits for you"}},
    )
    def written_next(request: Request) -> Response | WrittenCase:
        """Your oldest open item, in a round still being graded: the text an agent wrote
        (`written`), what it was given (`input`: the fields the rubric names, nothing else of
        the case), and the rubric: each criterion's levels (`questions`) and its own words
        (`guidance`). Nothing else: no judge's grade, no one else's grade, none of the agent's
        answers. Each time it is shown, the audit chain records that you read it
        (`written.item_read`) before it is sent. `204` when nothing waits for you. Answer it
        with `POST /api/written/labelling/{assignment}`."""
        user, org = grader(request)
        shown = rounds.next_item(user, org=org)
        if shown is None:
            return Response(status_code=204)
        round_id = logged_round(str(shown["assignment"]), user, org)
        log_event(request, "written.item.read", ids=[round_id] if round_id else None)
        return WrittenCase.model_validate(shown)

    @app.post(
        "/api/written/labelling/{assignment_id}",
        tags=["Written output"],
        summary="Grade your text",
        response_model_exclude_unset=True,
    )
    def written_grade(request: Request, assignment_id: str, body: LabelRequest) -> LabelRecorded:
        """Your grades of the text `GET /api/written/labelling/next` gave you (its
        `assignment`), as `labels`: every criterion of the rubric, each with one of its levels.
        One answer per item, never changed; the audit chain records a salted commitment to it
        (`written.graded`), never a grade. The answer is how many of your items still wait,
        never how yours compares with anyone's or with a judge's. An assignment that is unknown,
        someone else's, another organization's or no longer open (graded, withdrawn, or in a
        round that closed) is one answer: `404`. Grades that do not answer each criterion with
        one of its levels are a `422` naming the criterion, never the value."""
        user, org = grader(request)
        try:
            recorded = rounds.record_grades(assignment_id, user, body.labels, org=org)
        except NoAssignment:
            log_event(request, "written.graded", outcome="refused", reason="no_assignment")
            raise
        round_id = logged_round(assignment_id, user, org)
        log_event(request, "written.graded", ids=[round_id] if round_id else None)
        return LabelRecorded.model_validate(recorded)

    @app.get(
        "/api/written/rounds",
        tags=["Written output"],
        summary="Your organization's grading rounds, and each closed one's report",
    )
    def written_rounds(
        request: Request,
        agent_id: Annotated[
            str | None, Query(max_length=200, title="Agent id", description="only this agent's")
        ] = None,
    ) -> list[WrittenRound]:
        """The grading rounds of written output of the organization you act for, oldest
        first: each one's agent, rubric and state, how many items it holds, how many grades
        were given and how many assignments still wait; and, once it is closed, its report
        (`mendari.written/1`): per criterion, the judge's agreement with clinicians beside
        clinician with clinician, the state (validated, not validated, insufficient evidence),
        and the judge's grades for ungraded outputs only where validated. While a round is
        open there is no report: nothing compares anyone before it closes. A stored report is
        served only while its hash is the one the round's closing recorded in the audit trail;
        otherwise `report` is null and `note` says so. Counts, coefficients, hashes and
        graders' user ids: never a text or a single grade."""
        org = org_of(auth.acting(request))
        return [
            WrittenRound.model_validate(
                {key: value for key, value in found.items() if key not in ("org", "created_by")}
            )
            for found in rounds.rounds(org, agent_id)
        ]
