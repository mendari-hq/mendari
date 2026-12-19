# SPDX-License-Identifier: Apache-2.0
"""An organization's agent store, its authors' routes (LP-20f, ADR-0016 Proposed).

Mounted only with `MENDARI_AGENT_STORE=on` in memberships mode, once the store's prerequisites
are met (`create_app`). The guard lets through only a person who signed in and holds `author`
(the reserved role `agent_author`, which an administrator gives, themself included): never a
key, a client, an EHR launch or open mode. The authors' keys are managed by the organization's
administrators (`keys`, people only). Every route acts for the organization the guard let the
person through for (`org_of`), never one a body, a query or a path names: another
organization's version, key or upload answers as one that does not exist (`404`).

For an upload the store checks the archive size, signature by a trusted author, names and
expansion. Every upload, copy or edit passes the PHI detector before file staging. A refusal
answers `422` with kinds, files, lines and counts, never a matched value. The store loads the
agent on the bounded engine, checks its namespace and records validation and dataset checks
with the version. A keyed request reserves its version id before any of this work.

No draft is served: no decide route reads the store (LP-20h adds promotion). The security log
names ids, digests and counts only; the access line names the route's template."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import replace
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.concurrency import run_in_threadpool

from mendari.core import idempotency, store_admin, upload_lease
from mendari.core.agent import MANIFEST, Agent
from mendari.core.agent_store import (
    DRAFT,
    AgentStore,
    PhiRejected,
    StorageFull,
    StoreError,
    answer_words,
)
from mendari.core.audit import _sha
from mendari.core.db import repeatable
from mendari.core.decision import CallBudget, Decision, DecisionResult
from mendari.errors import (
    EvaluationCut,
    EvaluationUnrecorded,
    HubError,
    JobCaseUnfinished,
    JobPaused,
    JobWaiting,
    MendariError,
    StoreBusy,
    Unavailable,
    job_held,
    job_short,
    job_waits,
)
from mendari.evals import _job_steps
from mendari.evals.harness import REQUEST_PATIENCE_S, counted, not_cut_short, usage_of
from mendari.providers.base import Patience, measuring
from mendari.server import security_log, store_tests
from mendari.server.auth import Auth, org_of
from mendari.server.errors import (
    identified,
    log_busy,
    log_cut,
    log_job,
    log_waiting,
    provider_s,
    retry_headers,
)
from mendari.server.limits import DEFAULT_RATES, Rate

TAG = "Agent store"
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
MAX_EDITED_FILES = 20
MAX_TEST_CASES = store_admin.MAX_TEST_CASES
_TOP_LEVEL_ID = re.compile(r"^id:[^\n]*$", re.MULTILINE)
# How soon a call that found a job's slice held by another call is told to ask again
# (`advance_job`; re-check 6, R6-1): the time the `store` rate limit takes to give one write back
# at its default, 240 an hour, so 15 s (`server/limits.py`). A caller that waits what it is told
# then has one write of its allowance in use at any moment, the advance it just sent, however
# long the slice is held: for as long as one call can hold a slice at the most (its claim, which
# covers the slice's whole request: `store_jobs.SLICE_REQUEST_S`), and beyond.
HELD_RETRY_S = math.ceil(DEFAULT_RATES["store"].interval_ms / 1000)


def held_retry_s(rate: Rate) -> int:
    """The same for a deployment's own `store` limit (`rate`): its interval where it admits
    fewer writes an hour, so that waiting is within that limit too, and never under the
    default's. Each advance takes the chain's lock for its first look at the job, and a held
    slice is not asked for more often because a limit was raised."""
    return max(HELD_RETRY_S, math.ceil(rate.interval_ms / 1000))


class UploadRequest(BaseModel):
    size: int = Field(gt=0, description="the archive's size in bytes")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$", description="the archive's SHA-256, hex")


class CopyRequest(BaseModel):
    agent: str = Field(
        title="Agent", description="the id of an agent this deployment serves from disk"
    )
    name: str = Field(description="the copy's name: its id is <your organization>/<name>")


class EditedFile(BaseModel):
    path: str = Field(max_length=512)
    content: str = Field(max_length=2 * 1024 * 1024)


class EditRequest(BaseModel):
    files: list[EditedFile] = Field(min_length=1, max_length=MAX_EDITED_FILES)


class DatasetRequest(BaseModel):
    name: str = Field(description="its name: lower-case letters, digits and hyphens")
    version: str = Field(description="the digest of the version it is checked against")
    content: str | None = Field(default=None, description="the JSON Lines, under the body limit")
    upload: str | None = Field(default=None, description="or an upload finished in parts")


class JobRequest(BaseModel):
    version: str | None = Field(default=None, description="a store version's digest")
    agent: str | None = Field(
        default=None, title="Agent", description="or an agent served here: the current one"
    )
    dataset: dict[str, str] = Field(
        description='a dataset the agent declares, `{"name": "test"}`, or yours, `{"id": ...}`'
    )
    variants: dict[str, str] | None = Field(default=None, description="slot -> variant")


class AdvanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pay_again: StrictBool = Field(
        default=False,
        description=(
            "true: confirm paying again for a case an earlier slice dropped part-way, "
            "or cases a save could not keep"
        ),
    )


class ImprovementRequest(BaseModel):
    version: str = Field(description="the digest of the draft the dataset is checked against")
    limit: int = Field(default=1000, ge=1, le=5000, description="the newest corrections at most")


class ProposalDecision(BaseModel):
    accept: bool = Field(description="true: run it with the version's tests; false: dismiss it")


class PromotionRequest(BaseModel):
    version: str = Field(description="the digest of the version to serve")
    reports: list[str] = Field(min_length=1, max_length=20, description="evaluation report ids")
    reference: str = Field(max_length=500, description="where the sign-off is recorded")
    note: str | None = Field(default=None, max_length=2000)
    automate: bool = Field(default=False, description="whether it is meant to automate")


class KeyRequest(BaseModel):
    public_pem: str = Field(max_length=4096, description="an Ed25519 public key, PEM")


class _CapacityRefusal(HTTPException):
    """The organization can make room for the same staged upload."""


def _refused(error: StoreError | HubError) -> HTTPException:
    if isinstance(error, StorageFull):
        return _CapacityRefusal(error.status, str(error))
    return HTTPException(getattr(error, "status", 422), str(error))


def _listed(row: Mapping[str, Any]) -> dict[str, Any]:
    """A version as a list shows it."""
    return {
        "digest": row["digest"],
        "agent_id": row["agent_id"],
        "version": row["version"],
        "state": row["state"],
        "valid": not row["validation"],
        "source": row["source"],
        "parent_digest": row["parent_digest"],
        "copied_from": row["copied_from"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "state_at": row["state_at"],
        # A version added from a registry (`source` `hub`): where it came from and what was
        # checked when it was (the registry, the namespace, the signing key, when).
        **({"pulled": row["pulled"]} if row.get("pulled") else {}),
    }


def _detail(row: Mapping[str, Any]) -> dict[str, Any]:
    """A version as its own read shows it: its files (paths, hashes, sizes), what the validation
    and the dataset checks found."""
    return {**_listed(row), "files": row["files"], "validation": row["validation"],
            "checks": row["checks"]}  # fmt: skip


def _renamed(manifest: bytes, agent_id: str) -> bytes:
    """A manifest with its top-level `id` replaced; nothing else of it changes."""
    text = manifest.decode("utf-8")
    if not _TOP_LEVEL_ID.search(text):
        raise HTTPException(422, "the agent's manifest has no top-level id to rename")
    return _TOP_LEVEL_ID.sub(f"id: {agent_id}", text, count=1).encode("utf-8")


def add_store_routes(
    app: FastAPI,
    auth: Auth,
    store: AgentStore,
    *,
    served: Callable[[], Mapping[str, Agent]],
    claimed: Callable[[str, str], bool] | None = None,
    deadline_s: float | None = None,
    test_budget: CallBudget | None = None,
    jobs: Any = None,
    limits: Callable[[], Mapping[str, int]] = dict,
    on_promotion: Callable[[], None] = lambda: None,
    held_wait_s: int = HELD_RETRY_S,
) -> None:
    """Mount the store's routes. `served`: the agents this deployment serves from disk (what a
    copy is made from); `claimed(org, namespace)`: whether an approved registry claim lets
    `org` use another namespace than its id (with the registry mounted); `held_wait_s`: the
    seconds a call that found a job's slice held is told to wait (`held_retry_s`, of the
    deployment's own `store` rate limit)."""

    def person(request: Request) -> tuple[str, str]:
        """Who the guard let through, by id, and the organization they act for."""
        principal = auth.acting(request)
        if principal.kind != "user":  # the guard lets people only through: fail closed
            raise HTTPException(403, "only a person who signed in may do this")
        return principal.id, org_of(principal)

    def admitted(
        org: str,
        by: str,
        files: Mapping[str, bytes],
        *,
        source: str,
        parent: str | None = None,
        copied_from: Mapping[str, str] | None = None,
        expect_digest: str | None = None,
        author_key: str | None = None,
        original_manifest: bytes | None = None,
        expect_version: tuple[str, str] | None = None,
        lease: upload_lease.Lease | None = None,
    ) -> JSONResponse:
        """Every check a new version passes, then the version as the uploader may see it."""
        try:
            made = store.admit(
                org,
                files,
                by=by,
                source=source,
                parent=parent,
                copied_from=copied_from,
                claimed=claimed,
                expect_digest=expect_digest,
                author_key=author_key,
                original_manifest=original_manifest,
                expect_version=expect_version,
                lease=lease,
            )
        except PhiRejected as error:
            security_log.event(
                "store.version.refused",
                outcome="refused",
                reason="phi",
                actor=by,
                org=org,
                count=len(error.report["findings"]),
            )
            return JSONResponse(
                identified({"detail": error.said, "phi": error.report}), status_code=422
            )
        except StoreError as error:
            security_log.event(
                "store.version.refused", outcome="refused", reason="checks", actor=by, org=org
            )
            raise _refused(error) from None
        security_log.event("store.version.created", actor=by, org=org, ids=[made.digest])
        # The version as its transaction wrote it: no read after the commit, which a busy store
        # would refuse after the version was kept (ADR-0029).
        return JSONResponse(_detail(made.row), status_code=201)

    def replay_version(
        request: Request, source: str, key: idempotency.KeyRow
    ) -> idempotency.Replay | None:
        person(request)
        if source == "complete":
            if upload_lease.refused(key):
                return idempotency.Replay(
                    {"detail": "The original archive was refused. Begin a new upload."}
                )
            source = "upload"
        row = store.replay_version(key, source)
        return idempotency.Replay(_detail(row)) if row is not None else None

    app.state.store_version_replay = replay_version

    def owned(org: str, digest: str, *, states: tuple[str, ...] | None = None) -> dict[str, Any]:
        try:
            row = store.version(org, digest)
        except StoreError as error:
            raise _refused(error) from None
        if states is not None and row["state"] not in states:
            raise HTTPException(409, f"version {digest} is {row['state']}")
        return row

    @app.get(
        "/api/store/agents",
        tags=[TAG],
        summary="Your organization's agents in the store",
        name="store_agents",
    )
    def store_agents(request: Request) -> list[dict[str, Any]]:
        """The agents in the store of the organization you act for, each with its versions,
        newest first: state, whether it validated, where it came from, who made it and when."""
        _, org = person(request)
        lineages: dict[str, list[dict[str, Any]]] = {}
        for row in store.versions(org):
            lineages.setdefault(row["agent_id"], []).append(_listed(row))
        return [{"agent_id": agent_id, "versions": found} for agent_id, found in lineages.items()]

    @app.get(
        "/api/store/agents/{namespace}/{name}",
        tags=[TAG],
        summary="One agent's versions in the store",
        name="store_agent",
    )
    def store_agent(request: Request, namespace: str, name: str) -> dict[str, Any]:
        """One agent of your organization's store, its versions newest first, each with its
        files, validation and dataset checks. An unknown agent and another organization's are
        one `404`."""
        _, org = person(request)
        found = store.versions(org, f"{namespace}/{name}")
        if not found:
            raise HTTPException(404, "no such agent in this organization's store")
        return {"agent_id": f"{namespace}/{name}", "versions": [_detail(row) for row in found]}

    @app.get("/api/store/versions/{digest}", tags=[TAG], summary="One version, with its card")
    def store_version(request: Request, digest: str) -> dict[str, Any]:
        """One version of your organization's store: its files, validation, dataset checks and
        its Decision Card, rendered here from its files (nothing uploaded about it is shown)."""
        _, org = person(request)
        row = owned(org, digest)
        try:
            card = store.card(org, digest)
        except StoreError as error:
            raise _refused(error) from None
        return {**_detail(row), "card_markdown": card}

    @app.get("/api/store/versions/{digest}/file", tags=[TAG], summary="One text file of a version")
    def store_version_file(request: Request, digest: str, path: str) -> dict[str, Any]:
        """A text file of a version of your organization's store, for its editor (LP-20j): the
        manifest, policy, rules, wording or tests. Not a withdrawn version's, not a file that is not
        UTF-8 text, and at most 1 MiB. Nothing is recorded."""
        _, org = person(request)
        owned(org, digest, states=(DRAFT, "promoted", "retired"))
        try:
            files = store.files(org, digest)
        except StoreError as error:
            raise _refused(error) from None
        data = files.get(path)
        if data is None:
            raise HTTPException(404, "no such file in this version")
        if len(data) > 1024 * 1024:
            raise HTTPException(413, "a file of more than 1 MiB is not edited here")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(422, "not a text file") from None
        return {"digest": digest, "path": path, "text": text}

    @app.post("/api/store/versions", status_code=201, tags=[TAG], summary="Upload a small archive")
    async def upload_archive(request: Request) -> JSONResponse:
        """A signed agent archive (`mendari archive build`) in one request, under the body limit;
        a larger one goes in parts (`/api/store/uploads`). It must be signed by one of your
        organization's author keys. Answers the new version (`201`), or a refusal naming the
        check."""
        by, org = person(request)
        body = await request.body()
        return await run_in_threadpool(checked_archive, org, by, body)

    def checked_archive(
        org: str, by: str, data: bytes, lease: upload_lease.Lease | None = None
    ) -> JSONResponse:
        from mendari import settings
        from mendari.hub import archive

        limit = settings.store_max_archive_bytes()
        if len(data) > limit:
            raise HTTPException(413, f"an archive is at most {limit} bytes")
        trusted = store.trusted(org)
        if not trusted:
            raise HTTPException(
                422, "this organization has no author key: an administrator registers one"
            )
        try:
            verified = archive.verify(data, trusted)
            archive.refuse_site_cases(verified.files)
        except HubError as error:
            security_log.event(
                "store.version.refused", outcome="refused", reason="archive", actor=by, org=org
            )
            raise _refused(error) from None
        return admitted(
            org,
            by,
            verified.files,
            source="upload",
            expect_digest=str(verified.manifest.get("digest")),
            author_key=verified.key_id,
            lease=lease,
        )

    @app.post("/api/store/uploads", status_code=201, tags=[TAG], summary="Begin an archive")
    def begin_upload(request: Request, body: UploadRequest) -> dict[str, Any]:
        """Begin an archive sent in parts: its size and SHA-256. At most three under way at
        once; one left for a day is dropped."""
        by, org = person(request)
        try:
            return store.begin_upload(org, by=by, size=body.size, sha256=body.sha256)
        except StoreError as error:
            raise _refused(error) from None

    @app.put("/api/store/uploads/{upload_id}/parts/{n}", tags=[TAG], summary="Send one part")
    async def upload_part(request: Request, upload_id: str, n: int) -> dict[str, Any]:
        """Part `n` (from 0) of an archive under way, the raw bytes, under the body limit. A part
        sent again replaces it; parts past the declared size are refused."""
        _, org = person(request)
        body = await request.body()
        try:
            return await run_in_threadpool(store.add_part, org, upload_id, n, body)
        except StoreError as error:
            raise _refused(error) from None

    @app.post(
        "/api/store/uploads/{upload_id}/complete",
        status_code=201,
        tags=[TAG],
        summary="Finish an archive and check it",
    )
    def finish_upload(request: Request, upload_id: str) -> JSONResponse:
        """Join the parts, check their size and SHA-256, then the archive as
        `POST /api/store/versions` checks one. The upload is gone once its archive was checked,
        whatever the check found; a busy store that keeps the version from being made leaves it
        whole, to be finished again."""
        by, org = person(request)
        try:
            store.refuse_before_adding(org)
        except StoreError as error:
            raise _refused(error) from None
        return consume(
            org,
            upload_id,
            store_admin.CREATED,
            lambda data, lease: checked_archive(org, by, data, lease),
        )

    def upload_target(org: str, upload_id: str) -> str:
        return upload_lease.target(store.store, org, upload_id)

    def dataset_target(org: str, raw: bytes) -> str:
        try:
            body = DatasetRequest.model_validate(json.loads(raw))
        except (ValueError, RecursionError):
            return _sha(["store-dataset/1", "invalid"])
        if body.upload is not None:
            return upload_target(org, body.upload)
        # Exact inline contents are in the request fingerprint.
        return _sha(["store-dataset/1", "inline", body.name, body.version])

    app.state.upload_target = upload_target
    app.state.dataset_target = dataset_target

    def consume(
        org: str,
        upload_id: str,
        kind: str,
        make: Callable[[bytes, upload_lease.Lease], JSONResponse],
    ) -> JSONResponse:
        """Either consumer must own the upload until the one guarded publication."""
        claim = idempotency.claimed(kind)
        try:
            lease = store.claim_upload(org, upload_id, claim)
        except StoreError as error:
            raise _refused(error) from None
        try:
            try:
                data = store.uploaded(org, upload_id)
                answer = make(data, lease)
            except (HTTPException, StoreError) as error:
                refusal = _refused(error) if isinstance(error, StoreError) else error
                if isinstance(refusal, _CapacityRefusal) or refusal.status_code not in (
                    404,
                    409,
                    413,
                    422,
                ):
                    lease.release()
                else:
                    lease.reject(claim, refusal.status_code)
                    finished(org, upload_id)
                raise refusal from None
            if answer.status_code != 201:
                # A detector returns a report only to the first caller.
                lease.reject(claim, answer.status_code)
        except StoreBusy:
            # A busy transaction committed nothing. Never release an uncertain
            # write, or an upload someone else already took over.
            if claim is None or not claim.unconfirmed:
                lease.release()
            raise
        finished(org, upload_id)
        return answer

    def finished(org: str, upload_id: str) -> None:
        """Cleanup is optional after the durable consumption marker."""
        with suppress(Unavailable):
            store.finish_upload(org, upload_id)

    def copy_target(org: str, body: CopyRequest) -> tuple[Agent | None, str, str]:
        source = served().get(body.agent)
        target = f"{org}/{body.name}"
        resolved = None if source is None else (source.id, source.version, source.digest)
        return source, target, _sha(["store-copy/1", resolved, target])

    def reserve_copy(org: str, raw: bytes) -> str:
        """Resolve from installed metadata only, when reserving a new request."""
        try:
            body = CopyRequest.model_validate(json.loads(raw))
        except (ValueError, RecursionError):
            # Leave validation and its ordinary sanitized 422 to FastAPI.
            return _sha(["store-copy/1", "invalid"])
        return copy_target(org, body)[2]

    app.state.store_copy_target = reserve_copy

    @app.post(
        "/api/store/copies",
        status_code=201,
        tags=[TAG],
        summary="Copy an agent into a draft",
        name="copy_agent",
    )
    def copy_agent(request: Request, body: CopyRequest) -> JSONResponse:
        """A draft of an agent this deployment serves from disk, renamed `<your organization>/
        <name>` (a store agent never takes a bundled agent's id) and recording what it was
        copied from (id, version, digest). It runs on the engine for agents the deployment does
        not own, so an agent whose patterns that engine cannot run is refused, saying why."""
        from mendari.hub.archive import agent_files

        by, org = person(request)
        if not NAME.fullmatch(body.name):
            raise HTTPException(422, "a name is lower-case letters, digits and hyphens")
        source, target, pin = copy_target(org, body)
        claim = idempotency.claimed("store_version.created")
        if claim is not None and claim.ids[1] != pin:
            raise HTTPException(
                409,
                "The served source changed. Check the agent store and the current source "
                "before starting a new copy.",
            )
        if source is None:
            raise HTTPException(404, "no such agent served here to copy")
        try:
            files = {
                path.relative_to(source.root).as_posix(): path.read_bytes()
                for path in agent_files(source.root)
            }
            original = files[MANIFEST]
            files[MANIFEST] = _renamed(original, target)
        except (OSError, KeyError, UnicodeDecodeError):
            raise HTTPException(
                409, "The served files changed. Check the source before copying."
            ) from None
        copied = {"id": source.id, "version": source.version, "digest": source.digest}
        return admitted(
            org,
            by,
            files,
            source="copy",
            copied_from=copied,
            original_manifest=original,
            expect_version=(target, source.version),
        )

    @app.post(
        "/api/store/versions/{digest}/edits",
        status_code=201,
        tags=[TAG],
        summary="Edit text files into a new draft",
    )
    def edit_version(request: Request, digest: str, body: EditRequest) -> JSONResponse:
        """A new draft whose parent is this version, with these text files replaced (the
        manifest, policy, rules, wording, tests). Only files the version has, that are UTF-8 text
        and not a calibration: a calibration is fitted and uploaded. The version itself never
        changes."""
        by, org = person(request)
        owned(org, digest, states=(DRAFT, "promoted", "retired"))
        try:
            files = store.files(org, digest)
            agent = store.load(org, digest)
        except StoreError as error:
            raise _refused(error) from None
        trained = _trained_files(agent)
        for at, edited in enumerate(body.files):
            # By where each is in the request: an error does not repeat a value.
            if edited.path not in files:
                raise HTTPException(422, f"files[{at}]: not a file of this version")
            if edited.path in trained:
                raise HTTPException(422, f"files[{at}]: a trained file is not edited here")
            try:
                files[edited.path].decode("utf-8")
            except UnicodeDecodeError:
                raise HTTPException(422, f"files[{at}]: not a text file") from None
            files[edited.path] = edited.content.encode("utf-8")
        if _trained_paths(files.get(MANIFEST, b"")) != trained:
            raise HTTPException(422, "an edit does not change which files are trained")
        return admitted(org, by, files, source="edit", parent=digest)

    @app.post(store_tests.PATH, tags=[TAG], summary="Run a draft's tests", response_model=None)
    def test_version(request: Request, digest: str) -> dict[str, Any] | JSONResponse:
        """Run the version's behaviour tests on the engine it runs on, as `mendari test` does
        (its own, and those `mendari probe` found): each case's name, whether it passed and why
        not. The reviewers' corrections accepted as tests run too, shown apart, for someone who
        may read inputs, each case chained as their read of its decision's input; for anyone else
        they are left out (`proposed` is null).

        Use a fresh Idempotency-Key for each measurement. A committed retry returns
        the original counts with case arrays omitted as `not_kept`. Proposed counts
        require input access on both requests. Keyed work has four minutes in all.
        An interrupted attempt can start over and incur charges again. Review usage
        before retrying a refusal with `paid_again` or without Retry-After."""
        from mendari.evals.behaviour_tests import every_case, run_behaviour_tests

        acting = auth.acting(request)
        _, org = person(request)
        claim = idempotency.claimed(store_admin.TESTS)
        if claim is not None:
            try:
                return store_tests.run(
                    store,
                    claim,
                    digest,
                    acting,
                    request.state.member_session["membership"],
                    deadline_s=deadline_s,
                    budget=test_budget,
                    limit=MAX_TEST_CASES,
                )
            except StoreError as error:
                if claim.evaluation_paid:
                    return JSONResponse(
                        identified(
                            {
                                "detail": f"{error.said} {store_tests.PAID_WARNING}",
                                "paid_again": True,
                            }
                        ),
                        error.status,
                    )
                raise _refused(error) from None
        reader = acting.actor if acting.may("read_input") else None
        owned(org, digest, states=(DRAFT, "promoted", "retired"))
        try:
            agent = store.load(org, digest)
            cases = every_case(agent)
            if len(cases) > MAX_TEST_CASES:
                raise HTTPException(422, f"a version has at most {MAX_TEST_CASES} tests here")
            # A request, which a platform may end: it waits for its model account about two
            # windows in all (`harness.REQUEST_PATIENCE_S`), as an evaluation's does. In all:
            # one patience for its behaviour tests and for each run of its accepted proposals.
            patience = Patience(REQUEST_PATIENCE_S)
            outcomes = run_behaviour_tests(
                Decision(agent, origin_cap=False, deadline_s=deadline_s), patience=patience
            )
        except StoreError as error:
            raise _refused(error) from None
        except Unavailable:
            raise
        except MendariError as error:
            raise HTTPException(422, f"the tests cannot run: {answer_words(error)}") from None
        accepted: list[dict[str, Any]] = []
        if reader is not None:
            try:
                sources = {
                    dataset
                    for (dataset, _), state in store.proposals(org, digest).items()
                    if state == "accepted"
                }
                for dataset_id in sorted(sources):
                    accepted.extend(
                        proposed_results(
                            org,
                            digest,
                            dataset_id,
                            reader=reader,
                            only_accepted=True,
                            patience=patience,
                        )
                    )
                # A later dataset may have run while an earlier source was removed.
                if len(sources) > 1:
                    for dataset_id in sources:
                        store.checked_dataset(org, dataset_id)
            except StoreError as error:
                raise _refused(error) from None
        return store_tests.results_body(digest, outcomes, accepted if reader is not None else None)

    @app.delete("/api/store/versions/{digest}", tags=[TAG], summary="Withdraw a draft")
    def withdraw_version(request: Request, digest: str) -> dict[str, Any]:
        """Withdraw a draft of your organization's store: its row and events stay, its files are
        freed 30 days later."""
        by, org = person(request)
        # The scoped draft check shares the locked opening with the retry key.
        try:
            moved = store.withdraw(org, digest, by=by)
        except StoreError as error:
            raise _refused(error) from None
        security_log.event("store.version.withdrawn", actor=by, org=org, ids=[digest])
        return moved

    # -- datasets, jobs and the comparison (LP-20g) -------------------------------------------

    @app.get("/api/store/datasets", tags=[TAG], summary="Your organization's datasets")
    def store_datasets(request: Request) -> list[dict[str, Any]]:
        """The datasets of the organization you act for, newest first, each with its check
        report (ids and counts). Never a case."""
        _, org = person(request)
        return store.datasets(org)

    @app.post("/api/store/datasets", status_code=201, tags=[TAG], summary="Upload a dataset")
    def add_dataset(request: Request, body: DatasetRequest) -> JSONResponse:
        """A labelled dataset (JSON Lines) for your organization's jobs, as `content` or an
        upload finished in parts (`upload`), checked against a version: the PHI detector (`422`
        with kinds, files and lines) and the dataset checks (kept and shown; a schema or label
        problem refuses it). Kept sealed under the deployment's PHI policy."""
        by, org = person(request)
        if (body.content is None) == (body.upload is None):
            raise HTTPException(422, "send the dataset as content or as an upload, not both")
        upload = None if body.upload is None else str(body.upload)
        try:
            # The day's quota before the parts are joined: an upload refused today stays for
            # tomorrow.
            store.refuse_over_dataset_quota(org)
        except StoreError as error:
            raise _refused(error) from None

        def make(raw: bytes, lease: upload_lease.Lease | None = None) -> JSONResponse:
            try:
                made = store.add_dataset(
                    org, raw, by=by, name=body.name, digest=body.version, lease=lease
                )
            except PhiRejected as error:
                security_log.event(
                    "store.dataset.refused",
                    outcome="refused",
                    reason="phi",
                    actor=by,
                    org=org,
                    count=len(error.report["findings"]),
                )
                return JSONResponse(
                    identified({"detail": error.said, "phi": error.report}), status_code=422
                )
            except StoreError as error:
                raise _refused(error) from None
            security_log.event("store.dataset.created", actor=by, org=org, ids=[made["id"]])
            return JSONResponse(made, status_code=201)

        if upload is not None:
            return consume(org, upload, store_admin.DATASET, make)
        return make(str(body.content).encode("utf-8"))

    @app.get("/api/store/datasets/{dataset_id}", tags=[TAG], summary="One dataset")
    def store_dataset(request: Request, dataset_id: str) -> dict[str, Any]:
        """One of your organization's datasets and its check report. Never a case."""
        _, org = person(request)
        try:
            return store.dataset(org, dataset_id)
        except StoreError as error:
            raise _refused(error) from None

    def with_jobs() -> Any:
        if jobs is None:
            raise HTTPException(404, "evaluation jobs are not served here")
        return jobs

    def job_target(org: str, raw: bytes) -> str:
        """Choose immutable references before reserving, without reading any case bodies."""
        try:
            body = JobRequest.model_validate(json.loads(raw))
            if body.agent is not None:
                target = served().get(body.agent)
                named = {"agent": body.agent, "digest": target.digest if target else None}
            else:
                named = {"digest": body.version}
            metadata = None
            if "id" in body.dataset:
                row = store.dataset(org, body.dataset["id"])
                metadata = row["sha256"], int(row["cases"]), row["kind"] == "improvement"
            return store_admin.job_target(named, body.dataset, body.variants, metadata)
        except (ValueError, RecursionError, StoreError):
            # The route returns the usual validation or lookup error. A retry
            # cannot silently select a different build or a newly created dataset.
            return _sha(["store-job-target/1", "missing"])

    app.state.store_job_target = job_target

    @app.get("/api/store/jobs", tags=[TAG], summary="Your organization's evaluation jobs")
    def store_jobs(request: Request) -> list[dict[str, Any]]:
        """The jobs of the organization you act for, newest first: what each runs, on which
        dataset (by its SHA-256), its state and progress as counts."""
        _, org = person(request)
        return with_jobs().jobs(org)

    @app.post("/api/store/jobs", status_code=201, tags=[TAG], summary="Make an evaluation job")
    def make_job(request: Request, body: JobRequest) -> dict[str, Any]:
        """A job evaluating a version of your store (`version`) or an agent served here (`agent`,
        the current one a draft is compared with) on a dataset. Local variants unless named; a
        remote one needs your organization's evaluation quota set and runs on 200 cases at
        most. It runs when `…/advance` is called, a slice at a time. On the improvement dataset it
        needs the permission to read inputs. Chained."""
        by, org = person(request)
        if improvement(org, body.dataset):
            case_reader(request, "a job on the improvement dataset")
        try:
            made = with_jobs().create(
                org,
                by=by,
                digest=body.version,
                agent=body.agent,
                dataset=body.dataset,
                variants=body.variants,
                limits=limits(),
            )
        except StoreError as error:
            raise _refused(error) from None
        except Unavailable:
            raise
        except MendariError as error:
            raise HTTPException(422, answer_words(error, "the job cannot be made")) from None
        security_log.event("store.job.created", actor=by, org=org, ids=[made["id"]])
        return dict(made)

    @app.get("/api/store/jobs/{job_id}", tags=[TAG], summary="One job's progress")
    def store_job(request: Request, job_id: str) -> dict[str, Any]:
        """One of your organization's jobs: its state, progress as counts, and its report's id
        once done."""
        _, org = person(request)
        try:
            return dict(with_jobs().job(org, job_id))
        except StoreError as error:
            raise _refused(error) from None

    def refusal_body(error: Unavailable, pause: str) -> dict[str, Any]:
        code = error.error if isinstance(error, JobPaused) else type(error).__name__
        body: dict[str, Any] = {"error": code, "detail": str(error)}
        if isinstance(error, JobWaiting):
            body["retry_after"] = provider_s(error.turned.named_s)
        if getattr(error, "paid_again", False):
            body["paid_again"] = True
            if pause != "-":
                body["pause"] = pause
        return body

    def step_replay(
        request: Request, job_id: str, key: idempotency.KeyRow
    ) -> idempotency.Replay | None:
        by, org = person(request)
        if (by, org) != (key.principal, key.org):
            return None
        if _job_steps.needs_reader(key):
            case_reader(request, "running a job on the improvement dataset")
        answer = with_jobs().replay_step(key, job_id)
        if answer is None:
            return None
        shown, error, wait, pause = answer
        if error is not None:
            return _job_steps.StepReplay(refusal_body(error, pause), wait=wait)
        return idempotency.Replay(step_body(shown, wait, replay=True))

    app.state.store_step_replay = step_replay
    app.state.store_step_target = lambda org, job_id: with_jobs().step_target(org, job_id)

    @app.post(_job_steps.PATH, tags=[TAG], summary="Run a job's next slice")
    def advance_job(request: Request, job_id: str, body: AdvanceRequest | None = None) -> Any:
        """Run up to about 20 seconds of new cases. Reuse one Idempotency-Key with the
        same body to recover this step. A new key asks for the next step. An unkeyed
        resend can advance again once a slice is saved. The last slice writes its report
        with its ledger (chained `eval.recorded`). On the improvement dataset it needs the
        permission to read inputs, and each case decided is chained as your read of its
        decision's input. At this deployment's model account's rate limit the job goes at the
        account's pace. When the provider turned a case's first call away, nothing was paid for
        that case and the answer says the seconds to wait before advancing again
        (`retry_after`, with the words for a person in `detail`): beside the job's progress, a
        `200`, where this slice kept cases; `429` `JobWaiting`, with a `Retry-After` too, where
        it kept none. Advanced before that time, the job's next call is turned away again.
        `429` `JobCaseUnfinished`, with no `Retry-After` and `"paid_again": true`, when the job
        dropped a case it had paid calls for: advanced again it pays for them again, so do it
        only when you mean to (ADR-0029). A slice ended early in any other way (its own time, a
        busy database, a stop, connections all in use, a host short of resources, a daily count,
        this deployment's egress or account) keeps every case it decided whole and drops only
        the one it was deciding: its refusal carries no `Retry-After` and `"paid_again": true`
        where that case had calls paid for (or a save could not keep the cases it paid for), and
        advancing again pays for them again; `JobCaseUnfinished` is a `503` where the slice's
        own time ran out part-way through a case. Once any slice drops paid calls, the job
        remembers that refusal and refuses every later advance without `{"pay_again": true}`
        (including a held caller's own follow-up, a second window, or a resend) with the same
        status, error code, words, `"paid_again": true`, and no `Retry-After`, deciding nothing
        until an advance sends `{"pay_again": true}`. Where another call holds the job's slice
        (the same job advanced from two places, or a call whose answer never came while its
        slice still runs), this one does nothing and says so beside the job's progress, a `200`:
        `held`, `held_s` (how long that call's claim still runs, in whole seconds rounded up: a
        slice's claim covers its whole time and is never renewed, so the slice is free by then
        at the latest), `retry_after` (15 s: the time the agent store's rate limit takes to give
        one write back at its default, more where this deployment sets it lower), and the words
        for a person in `detail`. Waiting that out costs none of your allowance of the agent
        store's writes, however long the slice is held; advanced at once again, the answer is
        the same. A call whose own slice lost the job to another call says so the same way, with
        `lost`, the cases it decided and could not keep; a call whose slice had not the time for
        one case starts none and answers `short_s`, `retry_after` and `detail`, and so does one
        whose time ran out while its next case waited for the database, beside the cases it
        kept."""
        by, org = person(request)
        asked = body or AdvanceRequest()
        key = idempotency.claimed(_job_steps.KIND)
        step = None
        pause = request.headers.get(_job_steps.PAUSE_HEADER)
        if pause is not None and (key is None or not asked.pay_again):
            raise HTTPException(422, "a pause identifier needs a keyed payment confirmation")
        if key is not None:
            principal = auth.acting(request)
            membership = getattr(request.state, "member_session", {}).get("membership")
            if not membership or (key.scope.org, key.scope.principal) != (org, by):
                raise HTTPException(403, "this step needs an active membership")

            def authorized(roles: frozenset[str], reviewed: bool) -> bool:
                current = replace(principal, roles=roles)
                return current.may("author") and (not reviewed or current.may("read_input"))

            step = _job_steps.Step(
                key,
                membership,
                authorized,
                lambda error: int(retry_headers(error).get("Retry-After", "0")),
                held_wait_s,
                expected_pause=pause,
            )
        try:
            # Explicit authorization is required even when the key previously
            # bound a reviewed source whose current classification has changed.
            reader = ""
            if (key and key.bound and _job_steps.needs_reader(key.bound)) or improvement(
                org, with_jobs().job(org, job_id).get("dataset")
            ):
                reader = case_reader(request, "running a job on the improvement dataset")
            with repeatable():
                job = dict(
                    with_jobs().advance(
                        org, job_id, reader=reader, pay_again=asked.pay_again, step=step
                    )
                )
        except StoreError as error:
            raise _refused(error) from None
        except Unavailable as error:
            settled = None if step is None else step.refusal
            if step is None or not step.claim.committed or settled is not error:
                raise
            if isinstance(error, StoreBusy):
                log_busy(error)
            elif isinstance(error, EvaluationCut):
                log_cut(error)
            elif isinstance(error, JobWaiting | JobCaseUnfinished):
                log_job(error)
            # A committed refusal is the answer to this step. Its wait is
            # strictly for the next one, even after a lost response.
            headers = {"Mendari-Job-Step": "settled"}
            if step.wait:
                headers.update({"Retry-After": str(step.wait), "Cache-Control": "no-store"})
            return JSONResponse(
                identified(refusal_body(settled, step.pause)), settled.status, headers=headers
            )
        return step_body(job, held_wait_s)

    def step_body(job: dict[str, Any], held_wait_s: int, *, replay: bool = False) -> dict[str, Any]:
        # A slice its model account's rate limit ended, with cases kept: the provider's own
        # time beside the job's progress, in whole seconds and in the words `JobWaiting` says
        # (`errors.job_waits`), as that refusal's body carries them, so that a caller waits it
        # out and its next advance is not turned away for nothing.
        turned = job.pop("turned", None)
        if turned is not None:
            job["retry_after"] = provider_s(turned.named_s)
            job["detail"] = job_waits(turned, done=job["done"], total=job["total"])
            if not replay:
                log_waiting(job["retry_after"])
        # Another call holds the job's slice: said beside the job's progress with the seconds to
        # wait before asking again, so that no caller's loop sends its next advance at once
        # (`JobStore._left_to`; re-check 6, R6-1), and how long that call's claim still runs, in
        # whole seconds rounded up: a claim covers its slice's whole request and is never
        # renewed, so the slice is free by then at the latest, and a caller waits no longer
        # (re-check 7, R7-1). What this call did is said as it was: nothing, from its first look,
        # or the cases its own slice decided and lost to that call (`lost`; re-check 7, n1).
        claim_s = job.pop("held_s", None)
        lost = job.get("lost")
        if claim_s is not None:
            job["held"] = True
            job["held_s"] = math.ceil(claim_s)
            job["retry_after"] = held_wait_s
        if (claim_s is not None or lost is not None) and job["state"] in ("queued", "running"):
            job["detail"] = job_held(
                done=job["done"],
                total=job["total"],
                claim_s=claim_s,
                again_s=held_wait_s,
                lost=lost,
            )
        # A slice that had not the time for one case (re-check 7, R7-1), or whose time ran out
        # as its next case waited for the database, before any call of that case was made
        # (`ran_out`, after the cases it kept: re-check 8, R8-1): nothing of that case was done,
        # and the next advance, after the same wait, goes on.
        case_s = job.get("short_s")
        ran_out, kept_now = bool(job.pop("ran_out", False)), int(job.pop("kept_now", 0))
        if case_s is not None:
            job["short_s"] = math.ceil(case_s)
            job["retry_after"] = held_wait_s
            job["detail"] = job_short(
                done=job["done"],
                total=job["total"],
                case_s=case_s,
                again_s=held_wait_s,
                ran_out=ran_out,
                kept=kept_now,
            )
        return job

    @app.get("/api/store/comparisons", tags=[TAG], summary="Draft against current")
    def store_comparison(request: Request, draft: str, current: str) -> dict[str, Any]:
        """Two finished jobs of your organization on the same dataset, paired on the same
        cases: each side's figures as k of n with exact intervals, each difference with the
        exact McNemar test, Holm-adjusted, the Brier difference with a paired bootstrap, and the
        cases that changed by your dataset's ids. A figure on too few cases says "insufficient
        evidence". On the improvement dataset it needs the permission to read inputs: which
        cases changed is read from them. Nothing is recorded."""
        from mendari.evals.store_jobs import compare_jobs

        _, org = person(request)
        try:
            if any(
                improvement(org, with_jobs().job(org, job).get("dataset"))
                for job in (draft, current)
            ):
                case_reader(request, "comparing jobs on the improvement dataset")
            return compare_jobs(with_jobs(), org, draft, current)
        except StoreError as error:
            raise _refused(error) from None
        except Unavailable:
            raise
        except MendariError as error:
            raise HTTPException(422, answer_words(error, "the jobs cannot be compared")) from None

    # -- the improvement dataset and proposed tests (LP-20i) ---------------------------------

    def case_reader(request: Request, doing: str) -> str:
        """Who reads patients' inputs by running a version over the improvement dataset: what
        the version decides of each case is a function of its input that the version's author
        chose (an edit rewrites its rules), so running it reads the inputs. Only someone who may
        read inputs does (I2, E18), as building the dataset needs, and the run chains each read
        for them (`chain_input_reads`). 403 for anyone else."""
        principal = auth.acting(request)
        if not principal.may("read_input"):
            raise HTTPException(
                403, f"{doing} reads patients' inputs: it needs the permission to read them"
            )
        return principal.actor

    def improvement(org: str, dataset: Mapping[str, Any] | None) -> bool:
        """Whether a job's dataset (`{"id": ...}` of the store, or `{"name": ...}` an agent
        declares) is an improvement dataset: reviewed decisions' inputs."""
        if not dataset or "id" not in dataset:
            return False
        try:
            return store.dataset_kind(org, str(dataset["id"])) == "improvement"
        except StoreError:
            return False  # the job's own lookup refuses it, with why

    def proposed_results(
        org: str,
        digest: str,
        dataset_id: str,
        *,
        reader: str,
        only_accepted: bool = False,
        patience: Patience | None = None,
    ) -> list[dict[str, Any]]:
        """Each case of an improvement dataset as a behaviour test of the version: its case id,
        what it expects (the reviewer's label of the primary question), whether the version
        decides it, and what the authors decided of it. Never its input, though what the version
        decides of it is read from it: each case decided is chained as `reader`'s read of that
        decision's input. `patience` is the request's, when this run is one of several it
        makes (a draft's tests); alone, the request's whole patience is this run's."""
        agent = store.load(org, digest)
        decision = Decision(agent, origin_cap=False, deadline_s=deadline_s)
        decided = store.proposals(org, digest)
        primary = agent.manifest.policy.primary
        results = []
        made: list[DecisionResult] = []
        # A run (`providers.base.Run`, ADR-0029, point 4): whether a case passes is a figure
        # about the version, and a call the deployment stopped would fail it, or pass it, by
        # nothing the version did. Cut short, nothing is answered of it; nobody waits on one of
        # its cases, so it waits its model account out as an evaluation's request does.
        checked = store.checked_dataset(org, dataset_id)
        if checked.kind != "improvement":
            raise StoreError("proposed tests require reviewer corrections", 409)
        attempted: list[str] = []
        try:
            with measuring(waits=True, patience=patience or Patience(REQUEST_PATIENCE_S)) as run:
                for record in checked.records:
                    case = str(record.get("id"))
                    state = decided.get((dataset_id, case), "proposed")
                    if only_accepted and state != "accepted":
                        continue
                    if run.cut_short() is not None:
                        break
                    wanted = (record.get("labels") or {}).get(primary)
                    checked = store.refresh_dataset(org, dataset_id, checked)
                    attempted.append(case)
                    result = decision.decide(record["input"])
                    made.append(result)
                    results.append(store_tests.proposed_case(case, state, wanted, result))
        finally:
            # Every attempted case is an authorized read, even if no figure can be shown.
            try:
                with repeatable():
                    chained = store.store.chain_input_reads(org, attempted, reader=reader)
                    if chained != len(attempted):
                        raise StoreError(
                            "the proposed tests' input reads could not be verified", 409
                        )
            finally:
                # Proposals have no report write to carry usage. Settle each
                # attempted run once, including an interrupted or denied one.
                unkept = counted(store.store, usage_of(made))
                if unkept:
                    # A denial during the loop or the final source check must
                    # not hide a usage failure. Preserve any earlier run cut.
                    not_cut_short(run, None, {}, work="tests", more_calls=unkept)
                    raise EvaluationUnrecorded(
                        "statement", calls_unkept=unkept, work="tests"
                    ) from None
        store.refresh_dataset(org, dataset_id, checked)
        not_cut_short(run, None, {}, work="tests")
        return results

    def improvement_target(org: str, raw: bytes) -> str:
        try:
            body = ImprovementRequest.model_validate(json.loads(raw))
            return store.improvement_selection(org, body.version, body.limit)[1]
        except (ValueError, RecursionError, StoreError):
            return _sha(["review-selection/1", "unavailable"])

    app.state.improvement_target = improvement_target

    @app.post(
        "/api/store/agents/{namespace}/{name}/improvement",
        status_code=201,
        tags=[TAG],
        summary="Build the improvement dataset from reviewers' corrections",
    )
    def build_improvement(
        request: Request, namespace: str, name: str, body: ImprovementRequest
    ) -> JSONResponse:
        """A dataset of your organization's decisions of this agent (and of the agent it was
        copied from) that a reviewer resolved: each one's input and final label, with where the
        label came from (the decision, the reviewer by id, when, whether they overrode it). Needs
        `author` and the permission to read inputs: it reads patients' inputs, each read chained.
        Kept sealed in your organization's store; it can be a job's dataset and offers the draft
        proposed tests, and is never downloadable. Chained with counts only."""
        from mendari.evals.corrections import corrections_dataset, jsonl

        principal = auth.acting(request)
        by, org = person(request)
        if not principal.may("read_input"):
            raise HTTPException(
                403, "building it reads patients' inputs: it needs the permission to read them"
            )
        agent_id = f"{namespace}/{name}"
        row = owned(org, body.version)
        if row["agent_id"] != agent_id:
            raise HTTPException(422, "that version is not one of this agent's")
        try:
            store.refuse_over_dataset_quota(org)
            claim = idempotency.claimed(store_admin.IMPROVEMENT)
            if claim is None:
                sources = store.improvement_agent_ids(org, body.version)
            else:
                sources, stamp = store.improvement_selection(org, body.version, body.limit)
                if len(claim.ids) != 3 or claim.ids[1] != stamp:
                    raise StoreError("the selection changed since this request began", 409)
            records, skipped = corrections_dataset(
                store.store, org=org, agent_ids=sources, limit=body.limit, reader=principal.actor
            )
            if not records and claim is not None:
                # Empty builds have no publication-time check. A change to the
                # pinned selection is still a conflict on the very first reply.
                _, latest = store.improvement_selection(org, body.version, body.limit)
                if latest != claim.ids[1]:
                    raise StoreError("the selection changed since this request began", 409)
        except StoreError as error:
            raise _refused(error) from None
        if not records:
            raise HTTPException(422, f"no reviewer's correction to build from ({skipped} skipped)")
        try:
            made = store.add_dataset(
                org, jsonl(records), by=by, name="improvement", digest=body.version,
                kind="improvement", selection_limit=body.limit, skipped=skipped,
            )  # fmt: skip
        except StoreError as error:
            raise _refused(error) from None
        security_log.event(
            "store.dataset.created", actor=by, org=org, ids=[made["id"]], count=len(records)
        )
        return JSONResponse({**made, "skipped": skipped}, status_code=201)

    @app.get(
        "/api/store/versions/{digest}/proposed-tests",
        tags=[TAG],
        summary="The reviewers' corrections as proposed tests",
    )
    def proposed_tests(request: Request, digest: str, dataset: str) -> dict[str, Any]:
        """Each case of an improvement dataset run against this version as a behaviour test:
        its case id, the label it expects, whether the version decides it, and whether you
        accepted or dismissed it. Never its input; but what a version decides of a case is a
        function of its input, so this needs the permission to read inputs, and each case is
        chained as your read of its decision's input. They stay beside the version, never in its
        files."""
        reader = case_reader(request, "running a version over the improvement dataset")
        _, org = person(request)
        owned(org, digest, states=(DRAFT, "promoted", "retired"))
        try:
            if store.dataset_kind(org, dataset) != "improvement":
                raise HTTPException(422, "proposed tests come from an improvement dataset")
            results = proposed_results(org, digest, dataset, reader=reader)
        except StoreError as error:
            raise _refused(error) from None
        return {
            "digest": digest,
            "dataset": dataset,
            "passed": sum(r["passed"] for r in results),
            "failed": sum(not r["passed"] for r in results),
            "cases": results,
        }

    @app.post(
        "/api/store/versions/{digest}/proposed-tests/{dataset_id}/{case_id}",
        tags=[TAG],
        summary="Accept or dismiss a proposed test",
    )
    def decide_proposed_test(
        request: Request, digest: str, dataset_id: str, case_id: str, body: ProposalDecision
    ) -> dict[str, Any]:
        """Accept a proposed test (it runs with the version's own tests, shown apart) or dismiss
        it. Needs the permission to read inputs, as the proposed tests do. Chained, naming the
        dataset and the case, never an input."""
        case_reader(request, "deciding a proposed test")
        by, org = person(request)
        owned(org, digest, states=(DRAFT, "promoted", "retired"))
        try:
            return store.decide_proposal(
                org, digest, dataset_id, case_id, by=by, accept=body.accept
            )
        except StoreError as error:
            raise _refused(error) from None

    # -- promotion (LP-20h) -------------------------------------------------------------------

    def promotion_actor(request: Request) -> tuple[str, str]:
        claim = idempotency.claimed()
        if claim is not None:
            request.state.promotion_owner = claim.owner
        return person(request)

    def replay_admin(request: Request, key: idempotency.KeyRow) -> idempotency.Replay | None:
        person(request)
        if key.result_kind == store_admin.DATASET and upload_lease.refused(key):
            return idempotency.Replay(
                {"detail": "The original dataset upload was refused. Begin a new upload."}
            )
        if key.result_kind == store_admin.TESTS:
            try:
                return store_tests.replay(
                    store, key, auth.acting(request), request.state.member_session["membership"]
                )
            except StoreError as error:
                raise _refused(error) from None
        if key.result_kind == store_admin.PROPOSAL:
            case_reader(request, "deciding a proposed test")
        if key.result_kind == store_admin.IMPROVEMENT:
            case_reader(request, "building an improvement dataset")
        if key.result_kind == store_admin.JOB and key.ids[3:4] == ("reviewed",):
            case_reader(request, "a job on the improvement dataset")
        answer = store.replay_admin(key)
        # A lost COMMIT reply can skip the handler's cache invalidation. Refresh
        # only for our own verified commit, never for a resend or a losing guard.
        if answer is not None and getattr(request.state, "promotion_owner", None) == key.claim:
            on_promotion()
        return answer

    app.state.store_admin_replay = replay_admin

    @app.get("/api/store/promotions", tags=[TAG], summary="Promotions, and what may be promoted")
    def store_promotions(request: Request) -> dict[str, Any]:
        """For `governance` and administrators: the organization's promotions (in force and
        retired) and the versions that may be promoted (validated, not withdrawn), each
        with its authors and the reports of its finished jobs."""
        principal_id, org = person(request)
        finished: dict[str, list[str]] = {}
        for job in jobs.jobs(org) if jobs is not None else []:
            if job["state"] == "done" and "agent" not in job:
                finished.setdefault(str(job["digest"]), []).append(str(job["report_id"]))
        candidates = [
            {
                **_listed(row),
                "authors": store.authors(org, row["digest"]),
                "reports": finished.get(row["digest"], []),
                "may_promote": principal_id not in store.authors(org, row["digest"]),
            }
            for row in store.versions(org)
            if row["state"] in (DRAFT, "retired") and not row["validation"]
        ]
        return {"promotions": store.promotions(org), "versions": candidates}

    @app.post("/api/store/promotions", status_code=201, tags=[TAG], summary="Promote a version")
    def promote_version(request: Request, body: PromotionRequest) -> dict[str, Any]:
        """Serve a validated version of your organization's store to your organization, on the
        evaluation reports named (each one of this version's), with a reference and a note.
        Refused when you made it or any version it was made from. The promoted version of the
        same agent before it is retired. At risk levels 2 and 3 it still automates only with the
        automation approval of its digest. Chained `store_version.promoted`."""
        by, org = promotion_actor(request)
        try:
            made = store.promote(
                org,
                body.version,
                approver=by,
                reports=body.reports,
                reference=body.reference,
                note=body.note,
                automate=body.automate,
                served_ids=served(),
            )
        except StoreError as error:
            raise _refused(error) from None
        on_promotion()
        security_log.event("store.version.promoted", actor=by, org=org, ids=[made["id"]])
        return made

    @app.post(
        "/api/store/promotions/{promotion_id}/retire",
        tags=[TAG],
        summary="Withdraw a promotion",
    )
    def retire_promotion(request: Request, promotion_id: str) -> dict[str, Any]:
        """Stop serving a promoted version: the organization is served no version of that agent
        until another is promoted. A store agent's recall. Chained `store_version.retired`."""
        by, org = promotion_actor(request)
        try:
            retired = store.retire(org, promotion_id, by=by)
        except StoreError as error:
            raise _refused(error) from None
        on_promotion()
        security_log.event("store.version.retired", actor=by, org=org, ids=[promotion_id])
        return retired

    @app.get("/api/store/keys", tags=[TAG], summary="Your organization's author keys")
    def store_keys(request: Request) -> list[dict[str, Any]]:
        """The author keys of the organization you act for: id, who added it and when, and
        when revoked. Administrators only."""
        _, org = person(request)
        return store.keys(org)

    @app.post("/api/store/keys", status_code=201, tags=[TAG], summary="Register an author key")
    def add_store_key(request: Request, body: KeyRequest) -> dict[str, Any]:
        """Register an author's Ed25519 public key (PEM): an upload must be signed by one of
        your organization's keys that is not revoked. Chained `store_key.added`."""
        by, org = person(request)
        try:
            made = store.add_key(org, body.public_pem, by=by)
        except StoreError as error:
            raise _refused(error) from None
        security_log.event("admin.store_key.added", actor=by, org=org, ids=[made["key_id"]])
        return made

    @app.delete("/api/store/keys/{key_id}", tags=[TAG], summary="Revoke an author key")
    def revoke_store_key(request: Request, key_id: str) -> dict[str, Any]:
        """Revoke one of your organization's author keys: no upload signed by it is taken from
        now on. Chained `store_key.revoked`."""
        by, org = person(request)
        try:
            revoked = store.revoke_key(org, key_id, by=by)
        except StoreError as error:
            raise _refused(error) from None
        security_log.event("admin.store_key.revoked", actor=by, org=org, ids=[key_id])
        return revoked


def _trained_files(agent: Agent) -> set[str]:
    """The files an agent's variants and composite members name as trained (a calibration):
    fitted again and uploaded, never edited on the server."""
    found: set[str] = set()
    for slot in agent.manifest.providers.values():
        for variant in slot.variants.values():
            configs = [variant.model_extra or {}]
            members = configs[0].get("members")
            if isinstance(members, dict):
                configs += [m for m in members.values() if isinstance(m, dict)]
            for config in configs:
                if isinstance(config.get("calibration"), str):
                    found.add(config["calibration"])
    return found


def _trained_paths(manifest: bytes) -> set[str]:
    """The trained files an edited manifest names (as `_trained_files` reads a loaded agent's),
    so an edit cannot point a variant's calibration at a file it rewrites in the same request."""
    import yaml

    try:
        data = yaml.safe_load(manifest.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError, RecursionError, ValueError):
        return set()
    found: set[str] = set()
    slots = data.get("providers") if isinstance(data, dict) else None
    for slot in slots.values() if isinstance(slots, dict) else []:
        variants = slot.get("variants") if isinstance(slot, dict) else None
        for variant in variants.values() if isinstance(variants, dict) else []:
            if not isinstance(variant, dict):
                continue
            configs = [variant]
            members = variant.get("members")
            if isinstance(members, dict):
                configs += [m for m in members.values() if isinstance(m, dict)]
            for config in configs:
                if isinstance(config.get("calibration"), str):
                    found.add(config["calibration"])
    return found
